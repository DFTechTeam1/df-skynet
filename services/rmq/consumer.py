import json
import asyncio
from typing import Any, Awaitable, Callable, Optional
from aio_pika import connect_robust
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage
from apps.secret import RABBITMQ_URL
from log import logging
from services.rmq.handlers.chat_assistant import run_chat_assistant
from services.rmq.handlers.prompt_validation import run_prompt_guardrail
from services.rmq.publisher import FAILED_QUEUE_NAME, QUEUE_NAME, build_message

MAX_PARALLEL = 2
MAX_RETRIES = 3

Handler = Callable[[dict[str, Any]], Awaitable[None]]
OnDead = Callable[[dict[str, Any], Exception], Awaitable[None]]


async def consume(
    handler: Handler, on_dead: OnDead | None = None, prefetch: int = MAX_PARALLEL, max_retries: int = MAX_RETRIES
) -> None:
    # Listen to the queue and give every message to `handler`, at most `prefetch` at a time,
    # retrying a failed message up to `max_retries` times
    connection = await connect_robust(url=RABBITMQ_URL)
    async with connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=prefetch)
        queue = await channel.declare_queue(QUEUE_NAME, durable=True)
        await channel.declare_queue(FAILED_QUEUE_NAME, durable=True)

        async def on_message(message: AbstractIncomingMessage) -> None:
            await process(channel, message, handler, on_dead, max_retries)

        await queue.consume(on_message)
        logging.info("consuming %s (parallel=%s, max_retries=%s)", QUEUE_NAME, prefetch, max_retries)
        await asyncio.Future()


async def process(
    channel: AbstractChannel,
    message: AbstractIncomingMessage,
    handler: Handler,
    on_dead: OnDead | None,
    max_retries: int = MAX_RETRIES,
) -> None:
    # Run the handler for one message. A failed message is republished with x-retry + 1 (after a 1s/2s/4s pause),
    # or sent to the failed queue once it is out of retries.
    async with message.process(requeue=True):
        header_retry = message.headers.get("x-retry", 0)
        retry = header_retry if isinstance(header_retry, int) else 0
        payload = json.loads(message.body)
        try:
            await handler(payload)
        except Exception as exc:
            logging.exception("queue message failed (retry %s/%s)", retry, max_retries)
            if retry < max_retries:
                await asyncio.sleep(2**retry)
                await channel.default_exchange.publish(build_message(payload, retry + 1), routing_key=QUEUE_NAME)
            else:
                await dead_letter(channel, payload, retry, exc, on_dead)


async def dead_letter(
    channel: AbstractChannel, payload: dict[str, Any], retry: int, exc: Exception, on_dead: OnDead | None
) -> None:
    # Out of retries: tell on_dead (its own errors are only logged), then park the message in the failed queue
    if on_dead:
        try:
            await on_dead(payload, exc)
        except Exception:
            logging.exception("on_dead hook failed")
    await channel.default_exchange.publish(build_message(payload, retry), routing_key=FAILED_QUEUE_NAME)


async def dispatch(payload: dict[str, Any]) -> None:
    if payload.get("prompt_validations"):
        is_prompt_allowed = await run_prompt_guardrail(payload)

        if not is_prompt_allowed:
            return

    if payload.get("chat_assistants"):
        await run_chat_assistant(payload)


if __name__ == "__main__":
    asyncio.run(consume(dispatch))
