import os
import sys
import asyncio
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parents[1]))
from log import logging
from apps.secret import BASE_URL, LOGIN_URL, ERP_EMAIL, ERP_PASSWORD
from services.api_caller import APICaller
from services.slack_message import send_slack_message


async def login() -> dict[str, Any]:
    async with APICaller(base_url=LOGIN_URL) as caller:
        response = await caller.call("POST", "/auth/login", json={"email": ERP_EMAIL, "password": ERP_PASSWORD})
        return response.json()


async def sync_openrouter_model() -> dict[str, Any]:
    response = await login()
    header = {"Authorization": f"Bearer {(response.get('data') or {}).get('access_token', None)}"}
    async with APICaller(base_url=BASE_URL, headers=header) as caller:
        response = await caller.call("POST", "/models")
        return response.json()


def notify(title: str, detail: str) -> None:
    send_slack_message(title, [detail], [f"df-engine • cronjob sync_models • {os.getenv('ENV_TYPE', 'dev')}"])


if __name__ == "__main__":
    try:
        result = asyncio.run(sync_openrouter_model())
    except Exception as error:
        notify("Model sync failed", f"*Error:* {error!r}")
        raise  # keep the traceback in the cron log
    logging.info(f"sync models done message={result.get('message')!r}")
    notify("Model sync succeeded", f"*Result:* {result.get('message')}")
