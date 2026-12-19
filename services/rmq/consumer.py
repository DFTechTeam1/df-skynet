import json
import asyncio
import signal
import sys
from typing import Any, Awaitable, Callable
from aio_pika import connect_robust
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage
from apps.secret import RABBITMQ_URL
from log import logging
from apps.secret import DB_ASYNC_URL
from services.image_compress import remove_temp_files
from services.mysql import make_session
from services.pusher import send_max_conversation_reached
from services.rmq.handlers.chat_assistant import already_answered, run_chat_assistant
from services.rmq.handlers.chat_failed import mark_chat_failed
from services.rmq.handlers.compact_bubble import mark_dead_if_full
from services.rmq.handlers.compact_queue import handle_compact, queue_post_compact
from services.rmq.handlers.prompt_validation import run_prompt_guardrail
from services.rmq.publisher import build_message, failed_queue_name
from static.variables.chat_assistant import (
    CHAT_CONSUMER_PREFETCH,
    CHAT_QUEUE_NAME,
    COMPACT_CONSUMER_PREFETCH,
    COMPACT_QUEUE_NAME,
)

MAX_RETRIES = 3

Handler = Callable[[dict[str, Any]], Awaitable[None]]
OnDead = Callable[[dict[str, Any], Exception], Awaitable[None]]


async def consume(
    queue_name: str, handler: Handler, prefetch: int, on_dead: OnDead | None = None, max_retries: int = MAX_RETRIES
) -> None:
    # Listen to the queue and give every message to `handler`, at most `prefetch` at a time,
    # retrying a failed message up to `max_retries` times. On SIGTERM (a deploy or restart) stop taking new
    # messages and let the ones in flight finish, so a paid model call is not thrown away.
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    connection = await connect_robust(url=RABBITMQ_URL)
    async with connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=prefetch)
        queue = await channel.declare_queue(queue_name, durable=True)
        await channel.declare_queue(failed_queue_name(queue_name), durable=True)
        in_flight: set[asyncio.Task[Any]] = set()

        async def on_message(message: AbstractIncomingMessage) -> None:
            task = asyncio.current_task()
            in_flight.add(task)  # type: ignore
            try:
                await process(channel, message, queue_name, handler, on_dead, max_retries)
            finally:
                in_flight.discard(task)  # type: ignore

        consumer_tag = await queue.consume(on_message)
        logging.info("consuming %s (parallel=%s, max_retries=%s)", queue_name, prefetch, max_retries)
        await stop.wait()
        logging.info("stopping %s: finishing %s message(s) in flight", queue_name, len(in_flight))
        await queue.cancel(consumer_tag)
        await asyncio.gather(*in_flight, return_exceptions=True)


async def process(
    channel: AbstractChannel,
    message: AbstractIncomingMessage,
    queue_name: str,
    handler: Handler,
    on_dead: OnDead | None,
    max_retries: int = MAX_RETRIES,
) -> None:
    # Run the handler for one message. A failed message is republished to the same queue with x-retry + 1
    # (after a 1s/2s/4s pause), or sent to that queue's failed queue once it is out of retries.
    async with message.process(requeue=True):
        header_retry = message.headers.get("x-retry", 0)
        retry = header_retry if isinstance(header_retry, int) else 0
        payload = json.loads(message.body)
        try:
            await handler(payload)
        except Exception as exc:
            logging.exception("queue message failed on %s (retry %s/%s)", queue_name, retry, max_retries)
            if retry < max_retries:
                await asyncio.sleep(2**retry)
                await channel.default_exchange.publish(build_message(payload, retry + 1), routing_key=queue_name)
            else:
                await dead_letter(channel, queue_name, payload, retry, exc, on_dead)


async def dead_letter(
    channel: AbstractChannel,
    queue_name: str,
    payload: dict[str, Any],
    retry: int,
    exc: Exception,
    on_dead: OnDead | None,
) -> None:
    # Out of retries: tell on_dead (its own errors are only logged), then park the message in the failed queue
    if on_dead:
        try:
            await on_dead(payload, exc)
        except Exception:
            logging.exception("on_dead hook failed")
    await channel.default_exchange.publish(build_message(payload, retry), routing_key=failed_queue_name(queue_name))


async def is_chat_full(session_id: int) -> bool:
    async with make_session(DB_ASYNC_URL)() as db:
        return await mark_dead_if_full(db, session_id)


async def dispatch_chat(payload: dict[str, Any]) -> None:
    await answer_message(payload)
    # Finished (answered, rejected or skipped): the smaller image copies are no longer needed. A failure raises before
    # this line on purpose, the retry still needs them; `mark_chat_failed` removes them once the retries are used up.
    remove_temp_files(payload.get("temp_files"))


async def answer_message(payload: dict[str, Any]) -> None:
    # A message that already has a reply (redelivered after its worker saved the reply but before the ack) is done
    if await already_answered(payload["chat_id"]):
        logging.info("chat message already answered, skipping chat_id=%s", payload["chat_id"])
        return

    if payload.get("prompt_validations"):
        is_prompt_allowed = await run_prompt_guardrail(payload)

        if not is_prompt_allowed:
            return

    if payload.get("chat_assistants"):
        reply_id = await run_chat_assistant(payload)
        if reply_id:
            # The last allowed reply: the chat is dead from here, only transfer knowledge may compact it, so no POST
            if await is_chat_full(payload["session_id"]):
                send_max_conversation_reached(payload["session_uid"])
                return
            # POST: fold the answer into the summary, on the compact queue
            await queue_post_compact(payload, reply_id)


# name: (queue, handler, prefetch, what to do when a message gives up after all retries)
CONSUMERS: dict[str, tuple[str, Handler, int, OnDead]] = {
    "chat": (CHAT_QUEUE_NAME, dispatch_chat, CHAT_CONSUMER_PREFETCH, mark_chat_failed),
    "compact": (COMPACT_QUEUE_NAME, handle_compact, COMPACT_CONSUMER_PREFETCH, mark_chat_failed),
}

if __name__ == "__main__":
    name = sys.argv[1] if len(sys.argv) > 1 else "chat"
    if name not in CONSUMERS:
        raise SystemExit(f"unknown consumer '{name}', use one of: {', '.join(CONSUMERS)}")
    queue_name, handler, prefetch, on_dead = CONSUMERS[name]
    asyncio.run(consume(queue_name, handler, prefetch, on_dead))
