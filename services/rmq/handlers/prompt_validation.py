import asyncio
import json
from typing import Any
from sqlalchemy import update
from apps.secret import DB_ASYNC_URL
from middlewares.lang import resolve_message
from schemas.format.openrouter import PromptGuardrailResponse
from services.chat_assistants import call_chat_completions, provider_error_message
from services.mysql import get_usd_rate, make_session
from services.mysql.model import DfEngineApiKeys, DfEngineChatAssistants, DfEngineGuardrailValidations
from services.pusher import send_chat_assistant, send_chat_insertion
from services.slack_message import notify_chat_failed


async def run_prompt_guardrail(payload: dict[str, Any]) -> bool:
    # Call the guardrail model through OpenRouter
    response = await call_chat_completions(
        api_key=payload["api_key"]["key"],
        messages=payload["prompt_validations"],
        model=payload["model"]["model_id"],
        user_id=payload["user_id"],
        response_format=PromptGuardrailResponse,
    )

    message = None  # text saved on the guardrail row; None lets from_call store "Success" or the provider's error
    refusal_text = None  # text shown to the user in the chat when the prompt is blocked
    body = response.json()

    is_validation_success = True

    if "error" in body:
        # The check itself failed: block the prompt (fail closed). The guardrail row keeps the provider's real error.
        refusal_text = provider_error_message(body) or resolve_message(
            "prompt_guardrail_provider_error", payload["lang"]
        )
        is_validation_success = False
    elif rejection := PromptGuardrailResponse.model_construct(
        **body["choices"][0]["message"]["content"]
    ).rejection_key():
        # The check worked and the model rejected the prompt (nsfw, prompt injection, not-a-chat)
        refusal_text = resolve_message(rejection, payload["lang"])
        message = refusal_text
        is_validation_success = False

    async with make_session(DB_ASYNC_URL)() as db:
        # Save the call in df_engine_guardrail_validations (tokens, cost and status come from the response)
        guardrail = DfEngineGuardrailValidations.from_call(
            payload=json.loads(response.request.content),  # the full request sent to OpenRouter
            response=body,
            status_code=response.status_code,
            message=message,
            sourceable_id=payload["chat_id"],
            sourceable_type=DfEngineChatAssistants.__name__,
            apikeyable_id=payload["api_key"]["id"],
            apikeyable_type=DfEngineApiKeys.__name__,
            model_id=payload["model"]["id"],
            created_by=payload["user_id"],
            exchange_rate=await db.run_sync(get_usd_rate),
        )
        db.add(guardrail)
        chat_assistant = None
        if not is_validation_success:
            chat_assistant = DfEngineChatAssistants(
                session_id=payload["session_id"],
                role="assistant",
                model_id=payload["model"]["id"],
                apikeyable_id=payload["api_key"]["id"],
                apikeyable_type=DfEngineApiKeys.__name__,
                content=refusal_text,
                status_code=400,
                total_tokens=guardrail.total_tokens,
                cached_tokens=guardrail.cached_tokens,
                prompt_tokens=(body.get("usage") or {}).get("prompt_tokens", 0),
                actual_completion_token=guardrail.completion_tokens,
                cost=guardrail.cost,
                exchange_rate=guardrail.exchange_rate,
                reply_to_id=payload["chat_id"],
            )
            db.add(chat_assistant)

            # Mark the user's own message as failed too (status 400)
            await db.execute(
                update(DfEngineChatAssistants)
                .where(DfEngineChatAssistants.id == payload["chat_id"])
                .values(status_code=400)
            )

        # Commit everything above in one transaction
        await db.commit()

    # Tell the FE over Pusher only after the commit, so the rows exist when it looks for them:
    # the user's message is saved, and the reply failed (show the refusal)
    if chat_assistant:
        send_chat_insertion("success", payload["session_uid"], payload.get("chat_uid"))
        send_chat_assistant("failed", payload["session_uid"], chat_assistant.uid)
        await asyncio.to_thread(notify_chat_failed, payload, refusal_text, "blocked by guardrail")

    # The caller continues to the chat assistant only when this is True
    return is_validation_success
