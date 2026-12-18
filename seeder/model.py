import asyncio
import json
import sys
import traceback
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))  # lets `python seeder/<name>.py` find project packages

from httpx import HTTPError
from sqlalchemy import and_, update
from sqlalchemy.orm import load_only

from apps.secret import BASE_URL, DB_ASYNC_URL, ERP_EMAIL, ERP_PASSWORD, LOGIN_URL
from log import logging
from services.api_caller import APICaller
from services.mysql import engine, make_session, query
from services.mysql.model import DfEngineModelOptions, DfEngineSettings
from services.mysql.model.df_engine_model_options import ModelUsageTypes
from services.redis import CacheKeys, client as redis_client, delete_pattern
from utils import local_time

SETTING_CODE = "admin_setting"
LOG_PREFIX = "seeder=model"
DEFAULT_MODELS = {
    "assistant_model": (
        ModelUsageTypes.text,
        ["Claude Sonnet 4.5", "Claude Sonnet 5.5", "Claude Haiku 5.5"],
    ),
    "image_model": (
        ModelUsageTypes.image,
        ["Gemini 2.5 Flash Image", "Gemini 3.1 Flash Image", "Flash Image", "Gemini"],
    ),
    "video_model": (
        ModelUsageTypes.video,
        ["Alibaba", "Wan", "Seedance"],
    ),
}
CACHE_PATTERN_METHODS = (
    "models_pattern",
    "model_pagination_pattern",
    "setting_global",
    "setting_detail_pattern",
    "setting_project_pattern",
    "setting_pattern",
)


async def sync_models() -> bool:
    """Log in, then hit POST /models so df_engine_model_options mirrors the OpenRouter catalog."""
    if not (LOGIN_URL and ERP_EMAIL and ERP_PASSWORD):
        logging.warning(f"{LOG_PREFIX} sync skipped, LOGIN_URL / ERP_EMAIL / ERP_PASSWORD not set; using models in DB")
        return False
    async with APICaller() as api:
        login = await api.call(
            "POST",
            f"{LOGIN_URL}/auth/login",
            json={"email": ERP_EMAIL, "password": ERP_PASSWORD, "remember_me": False},
            headers={"Accept": "application/json"},
            raise_for_status=False,
        )
    if login.is_error:
        logging.warning(f"{LOG_PREFIX} login failed {login.status_code}; using models already in DB")
        return False
    token = login.json()["data"]["access_token"]
    async with APICaller(base_url=BASE_URL, headers={"Authorization": f"Bearer {token}"}) as api:
        response = await api.call("POST", "/models", raise_for_status=False)
    if response.is_error:
        logging.warning(f"{LOG_PREFIX} sync failed {response.status_code}: {response.text}; using models already in DB")
        return False
    return True


def pick_default(models: list, names: list):
    """The model matching the earliest name in `names`, or None."""
    for name in names:
        for model in models:
            if name.lower() in f"{model.name} {model.model_id}".lower():
                return model
    return None


def build_model_ref(model) -> dict:
    """Same shape POST /setting stores (apps/controller/admin_settings.py)."""
    return {
        "id": model.id,
        "uid": model.uid,
        "model_id": model.model_id,
        "name": model.name,
        "top_provider": model.top_provider,
    }


def enable_models(models: list) -> int:
    """Enable every model that isn't yet; returns how many were switched on."""
    disabled = [model for model in models if not model.is_enabled]
    for model in disabled:
        model.is_enabled = True
    return len(disabled)


def parse_json_dict(raw: str | None) -> dict:
    """A stored setting value as a dict; anything else (empty, null, old string shape) is {}."""
    value = json.loads(raw) if raw else None
    return value if isinstance(value, dict) else {}


async def fetch_setting(session, key: str):
    return await query(
        db=session,
        table=DfEngineSettings,
        filters=(DfEngineSettings.code == SETTING_CODE, DfEngineSettings.key == key),
        fetch_one=True,
    )


async def has_any_model(session) -> bool:
    row = await query(
        db=session, table=DfEngineModelOptions, options=(load_only(DfEngineModelOptions.id),), fetch_one=True
    )
    return row is not None


async def fetch_available_models(session, model_type: ModelUsageTypes) -> list:
    return await query(
        db=session,
        table=DfEngineModelOptions,
        filters=(
            DfEngineModelOptions.type == model_type,
            DfEngineModelOptions.deleted_at.is_(None),  # type: ignore
            DfEngineModelOptions.is_available.is_(True),  # type: ignore
            DfEngineModelOptions.name.not_like("%(batch)%"),  # type: ignore  # batch variants aren't for interactive use
        ),
        order_by=(DfEngineModelOptions.name,),  # type: ignore
    )


async def ensure_models_synced() -> None:
    """Fill df_engine_model_options from OpenRouter when it is empty. A failed sync is not fatal."""
    async with make_session(DB_ASYNC_URL)() as session:
        models_exist = await has_any_model(session)
    if models_exist:
        logging.info(f"{LOG_PREFIX} sync skipped, models already in DB")
        return
    try:
        synced = await sync_models()
    except HTTPError as error:
        # unreachable host or timeout: same fallback as a failed login / sync response
        logging.warning(f"{LOG_PREFIX} sync failed ({error!r}), check LOGIN_URL / BASE_URL; using models already in DB")
        return
    if not synced:
        return
    async with make_session(DB_ASYNC_URL)() as session:
        if not await has_any_model(session):
            logging.warning(
                f"{LOG_PREFIX} sync returned OK but df_engine_model_options is still empty, "
                "check OPENROUTER_API_KEY / df_engine_external_api_calls"
            )


async def seed_default_model(session, key: str, models: list, names: list) -> int:
    """Save the first available model of `names` as setting `key` and enable it; null when none is available.

    A saved choice stays while its model is still available and enabled. Returns models enabled."""
    setting = await fetch_setting(session, key)
    saved_id = parse_json_dict(setting.value if setting else None).get("id")
    saved_model = next((model for model in models if model.id == saved_id and model.is_enabled), None)
    chosen = saved_model or pick_default(models, names)

    enabled_count = 0
    if chosen is None:
        logging.warning(f"{LOG_PREFIX} no available model matches {names}, {key}=null")
    else:
        enabled_count = enable_models([chosen])

    new_value = json.dumps(build_model_ref(chosen) if chosen else None)
    if setting is None:
        session.add(DfEngineSettings(key=key, value=new_value, code=SETTING_CODE))
    elif setting.value != new_value:
        setting.value, setting.updated_at = new_value, local_time()
    return enabled_count


async def mark_main_models(session) -> None:
    """The model saved per kind is the main one of that kind, and only an enabled model can be."""
    await session.flush()
    for key, (model_type, _) in DEFAULT_MODELS.items():
        setting = await fetch_setting(session, key)
        saved_id = parse_json_dict(setting.value if setting else None).get("id")
        is_main = (
            and_(DfEngineModelOptions.id == saved_id, DfEngineModelOptions.is_enabled.is_(True))
            if saved_id is not None
            else False
        )
        await session.execute(
            update(DfEngineModelOptions)
            .where(DfEngineModelOptions.type == model_type)  # type: ignore
            .values(is_main=is_main)  # type: ignore
        )


async def clear_caches() -> None:
    redis, cache_keys = redis_client(), CacheKeys()
    for method_name in CACHE_PATTERN_METHODS:
        await delete_pattern(redis, getattr(cache_keys, method_name)())


async def seed() -> None:
    await ensure_models_synced()

    enabled_count = 0
    async with make_session(DB_ASYNC_URL)() as session:
        for key, (model_type, names) in DEFAULT_MODELS.items():
            models = await fetch_available_models(session, model_type)
            enabled_count += await seed_default_model(session, key, models, names)

        await mark_main_models(session)
        await session.commit()

    await clear_caches()
    logging.info(f"{LOG_PREFIX} done, enabled={enabled_count}")


async def main() -> None:
    try:
        await seed()
    except Exception:
        logging.error(traceback.format_exc())
        raise
    finally:
        await engine(DB_ASYNC_URL).dispose()


if __name__ == "__main__":
    asyncio.run(main())
