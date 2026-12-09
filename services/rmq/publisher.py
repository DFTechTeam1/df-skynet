import json
from asyncio import Lock
from typing import Any, Optional
from uuid import uuid4
from aio_pika import DeliveryMode, Message, connect_robust
from aio_pika.abc import AbstractChannel, AbstractRobustConnection
from fastapi import status
from apps.secret import RABBITMQ_URL
from error import ServiceError
from log import logging
from static.variables.chat_assistant import CHAT_QUEUE_NAME, COMPACT_QUEUE_NAME

QUEUE_NAMES = (CHAT_QUEUE_NAME, COMPACT_QUEUE_NAME)


def failed_queue_name(queue_name: str) -> str:
    """Where a message goes once it is out of retries, e.g. chat_assistant_queue.failed."""
    return f"{queue_name}.failed"


connection: Optional[AbstractRobustConnection] = None
channel: Optional[AbstractChannel] = None
lock = Lock()


def build_message(payload: dict[str, Any], retry: int = 0) -> Message:
    return Message(
        body=json.dumps(payload, default=str).encode(),
        content_type="application/json",
        delivery_mode=DeliveryMode.PERSISTENT,
        headers={"x-retry": retry},
    )


async def get_channel() -> AbstractChannel:
    global connection, channel
    async with lock:
        if connection is None or connection.is_closed:
            connection = await connect_robust(url=RABBITMQ_URL, timeout=10)
            channel = None
        if channel is None or channel.is_closed:
            channel = await connection.channel()
            for queue_name in QUEUE_NAMES:
                await channel.declare_queue(queue_name, durable=True)
        return channel


async def publish_message(payload: dict[str, Any], queue_name: str = CHAT_QUEUE_NAME) -> None:
    try:
        payload.setdefault("message_id", str(uuid4()))
        channel = await get_channel()
        await channel.default_exchange.publish(build_message(payload), routing_key=queue_name)
    except Exception as exc:
        logging.exception("failed to publish to %s", queue_name)
        raise ServiceError(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, message="chat_queue_unavailable") from exc
