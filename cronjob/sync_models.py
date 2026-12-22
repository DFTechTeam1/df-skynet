import os
import sys
import time
import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from httpx import HTTPStatusError

sys.path.append(str(Path(__file__).resolve().parents[1]))
from log import logging
from apps.secret import BASE_URL, LOGIN_URL, ERP_EMAIL, ERP_PASSWORD
from services.api_caller import APICaller
from services.slack_message import send_slack_message

MODEL_TYPES = ("text", "video", "image")


async def login() -> dict[str, Any]:
    async with APICaller(base_url=LOGIN_URL) as caller:
        response = await caller.call("POST", "/auth/login", json={"email": ERP_EMAIL, "password": ERP_PASSWORD})
        return response.json()


async def count_models(caller: APICaller) -> str:
    """One bullet per model type, e.g. "• Text models: 12 (3 enabled)"; a failure here never fails the sync."""
    parts = []
    try:
        for model_type in MODEL_TYPES:
            totals = []
            for params in ({}, {"is_enabled": "true"}):
                response = await caller.call("GET", "/models", params={"type": model_type, "itemsPerPage": 1, **params})
                totals.append(response.json()["data"]["totalData"])
            parts.append(f"• {model_type.title()} models: {totals[0]:,} ({totals[1]:,} enabled)")
    except Exception:
        logging.exception("sync models: could not count models")
        return "• Model counts are unavailable right now."
    return "\n".join(parts)


async def sync_openrouter_model() -> tuple[dict[str, Any], str]:
    response = await login()
    header = {"Authorization": f"Bearer {(response.get('data') or {}).get('access_token', None)}"}
    async with APICaller(base_url=BASE_URL, headers=header) as caller:
        response = await caller.call("POST", "/models")
        return response.json(), await count_models(caller)


def notify(title: str, sections: list[str]) -> None:
    send_slack_message(title, sections, [f"df-engine • cronjob sync_models • {os.getenv('ENV_TYPE', 'dev')}"])


def describe(error: Exception) -> str:
    if isinstance(error, HTTPStatusError):  # which call failed and what the server said
        request, response = error.request, error.response
        return f"{request.method} {request.url.path} returned {response.status_code}: {response.text[:200]}"
    return repr(error)


if __name__ == "__main__":
    started = time.monotonic()
    host = urlparse(BASE_URL).netloc
    try:
        result, counts = asyncio.run(sync_openrouter_model())
    except Exception as error:
        notify("Model sync failed", [f"*Target:* {host}\n*Error:* {describe(error)}"])
        raise  # keep the traceback in the cron log
    seconds = time.monotonic() - started
    logging.info(f"sync models done message={result.get('message')!r} counts={counts!r}")
    notify("Model sync succeeded", [f"Model list refreshed from OpenRouter in {seconds:.1f}s.", counts])
