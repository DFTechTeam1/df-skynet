import json
import httpx
from static.variables.chat_assistant import SAFETY_MARGIN_PRECENTAGE
from httpx import USE_CLIENT_DEFAULT, HTTPError, HTTPStatusError, Response, TimeoutException
from typing import Any, Optional, Union
from schemas.format.openrouter import ChatAssistantResponse, PromptGuardrailResponse
from services.api_caller import APICaller
from apps.secret import OPENROUTER_BASE_URL
from error import ServiceError
from log import logging

caller = APICaller(base_url=OPENROUTER_BASE_URL, timeout=120)


def provider_error_message(body: Any) -> Optional[str]:
    raw = ((body.get("error") or {}).get("metadata") or {}).get("raw") if isinstance(body, dict) else None
    message = ((raw or {}).get("error") or {}).get("message") if isinstance(raw, dict) else None
    return message if isinstance(message, str) and message.strip() else None


def max_token_model(context_length: int, max_completion_tokens: int) -> float:
    if SAFETY_MARGIN_PRECENTAGE < 0 or SAFETY_MARGIN_PRECENTAGE > 1:
        raise ServiceError(message="chat_assistant_safety_margin_invalid", context={"value": SAFETY_MARGIN_PRECENTAGE})
    return (context_length - max_completion_tokens) * SAFETY_MARGIN_PRECENTAGE


async def call_chat_completions(
    api_key: str,
    messages: list[dict[str, Any]],
    model: str,
    user_id: int,
    response_format: Union[ChatAssistantResponse, PromptGuardrailResponse],
    timeout: Any = USE_CLIENT_DEFAULT,
    max_completion_tokens: Optional[int] = None,
) -> Response:

    payload = {
        "model": model,
        "messages": messages,
        "response_format": response_format.response_format(),
        "provider": {"require_parameters": True},
    }

    if max_completion_tokens:
        payload["max_completion_tokens"] = max_completion_tokens

    response = None
    try:
        response = await caller.openrouter(
            "POST",
            "/chat/completions",
            user_id=user_id,
            headers={"Authorization": f"Bearer {api_key}"},
            json=payload,
            timeout=timeout,
        )
    except HTTPError as e:
        code = getattr(getattr(e, "response", None), "status_code", 502)
        response = Response(
            status_code=code,
            json={
                "error": {
                    "message": str(e) or type(e).__name__,
                    "code": code,
                    "metadata": {"provider_name": "openrouter"},
                }
            },
            request=getattr(e, "_request", None) or httpx.Request("POST", f"{OPENROUTER_BASE_URL}/chat/completions"),
        )
    finally:
        if response is not None:
            try:
                body = response.json()
            except ValueError:
                body = None
            if isinstance(body, dict):
                try:
                    body["error"]["metadata"]["raw"] = json.loads(body["error"]["metadata"]["raw"])
                except (ValueError, KeyError, TypeError):
                    pass
                for choice in body.get("choices") or []:
                    try:
                        choice["message"]["content"] = json.loads(choice["message"]["content"])
                    except (ValueError, KeyError, TypeError):
                        pass
                response = Response(response.status_code, json=body, request=response.request)
    return response
