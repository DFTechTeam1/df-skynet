import asyncio
import json
import sys
import traceback
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))  # lets `python seeder/<name>.py` find project packages

from sqlalchemy.orm import load_only

from apps.secret import DB_ASYNC_URL
from log import logging
from seeder.guardrails import DEFAULT_VALIDATIONS
from services.mysql import engine, make_session, query
from services.mysql.factory import DfEngineSettingsFactory
from services.mysql.model import DfEngineSettings, ProjectClasses
from services.redis import CacheKeys, client as redis_client

SETTING_CODE = "admin_setting"


DEFAULT_CLASS_LIMITS = {
    "token_usage_limit": 10,
    "compose_input_max_chars": 2000,
    "storyboard_prompt_chars": 2000,
    "max_scene_per_storyboard": 10,
    "max_shot_per_scene": 100,
    "token_limit_threshold": 0.8,
}


def project_class_config(project_classes: list[ProjectClasses]) -> list[dict]:
    return [
        {"id": project_class.id, "name": project_class.name, "color": project_class.color, **DEFAULT_CLASS_LIMITS}
        for project_class in project_classes
    ]


def validation_config() -> list[dict]:
    return [
        {"type": validation_type, "instruction": instruction}
        for validation_type, instruction in DEFAULT_VALIDATIONS.items()
    ]


def reconcile_guardrails(current: list | None) -> list[dict]:
    """Keep exactly the seeded guardrail types: drop unknown types and legacy fields (e.g. `threshold`),
    add missing types, keep the admin's saved instruction for types that already exist."""
    saved_by_type = {
        rule["type"]: rule
        for rule in current or []
        if isinstance(rule, dict) and rule.get("type") in DEFAULT_VALIDATIONS
    }
    return [
        {
            "type": validation_type,
            "instruction": (saved_by_type.get(validation_type) or {}).get("instruction") or default_instruction,
        }
        for validation_type, default_instruction in DEFAULT_VALIDATIONS.items()
    ]


def reconcile_class_limits(current: list | None, project_classes: list[ProjectClasses]) -> list[dict]:
    """One entry per existing project class: drop entries of classes that no longer exist, add missing ones,
    keep saved values for known fields and drop unknown fields."""
    saved_by_id = {entry["id"]: entry for entry in current or [] if isinstance(entry, dict) and "id" in entry}
    reconciled = []
    for default in project_class_config(project_classes):
        saved = saved_by_id.get(default["id"]) or {}
        reconciled.append(
            {
                **default,
                **{field: value for field, value in saved.items() if field in default},
                "name": default["name"],
                "color": default["color"],
            }
        )
    return reconciled


def default_settings(project_classes: list[ProjectClasses]) -> dict:
    return {
        "folder_depth_limit": 2,
        "chat_assistant_settings": {"max_chat_messages": 500, "max_unique_attachments": 50},
        "project_class_limitations": project_class_config(project_classes),
        "assistant_model": None,
        "image_model": None,
        "video_model": None,
        "prompt_guardrails": validation_config(),
    }


def reconcile_setting(key: str, saved_value: str | None, defaults: dict, project_classes: list[ProjectClasses]):
    """The value `key` should hold: the saved one repaired to the current shape, or its default when empty."""
    try:
        current = json.loads(saved_value) if saved_value else None
    except ValueError:
        current = None
    if key == "prompt_guardrails":
        valid = reconcile_guardrails(current)
    elif key == "project_class_limitations":
        valid = reconcile_class_limits(current, project_classes)
    elif key == "chat_assistant_settings":
        valid = {field: (current or {}).get(field, default) for field, default in defaults[key].items()}
    else:
        valid = current if saved_value else defaults[key]
    return current, valid


async def seed() -> None:
    async with make_session(DB_ASYNC_URL)() as session:
        project_classes = await query(
            db=session,
            table=ProjectClasses,
            options=(load_only(ProjectClasses.id, ProjectClasses.name, ProjectClasses.color),),
        )
        if not project_classes:
            logging.error(f"seeder={SETTING_CODE} aborted, project_classes table is empty")
            return

        defaults = default_settings(project_classes)
        rows = await query(db=session, table=DfEngineSettings, filters=(DfEngineSettings.code == SETTING_CODE,))
        row_by_key = {row.key: row for row in rows}

        deleted_keys = [key for key in row_by_key if key not in defaults]
        for key in deleted_keys:
            await session.delete(row_by_key[key])

        fixed_keys = []
        for key, row in row_by_key.items():
            if key not in defaults:
                continue
            current, valid = reconcile_setting(key, row.value, defaults, project_classes)
            if valid != current:
                row.value = json.dumps(valid)
                session.add(row)
                fixed_keys.append(key)

        await session.commit()

    missing = {key: value for key, value in defaults.items() if key not in row_by_key}
    for key, value in missing.items():
        DfEngineSettingsFactory.create(key=key, value=json.dumps(value), code=SETTING_CODE)

    if missing or deleted_keys or fixed_keys:
        cache_keys = CacheKeys()
        await redis_client().delete(cache_keys.setting_global(), cache_keys.setting_global_refactored())
    logging.info(
        f"seeder={SETTING_CODE} inserted={len(missing)} fixed={fixed_keys} deleted={deleted_keys} "
        f"valid={len(defaults) - len(missing) - len(fixed_keys)}"
    )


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
