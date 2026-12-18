from services.celery_app import TOKEN_HEARTBEAT, celery_app
from services.pusher import broadcast_token


@celery_app.task(name=TOKEN_HEARTBEAT)
def token_heartbeat() -> None:
    """Every 30 minutes: pushes the remaining OpenRouter credit, so the FE shows a fresh value even when no
    generation or chat reply has triggered a broadcast for a while."""
    broadcast_token()
