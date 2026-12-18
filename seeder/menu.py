import asyncio
import sys
import traceback
from collections import Counter
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

from sqlalchemy import delete, select, update
from sqlalchemy.orm import load_only

from apps.secret import DB_ASYNC_URL
from log import logging
from services.mysql import engine, make_session, query
from services.mysql.model import (
    DfEngineChatSessions,
    DfEngineFeaturePromptMappings,
    DfEngineFeatures,
    DfEngineGenerations,
    DfEngineMenuFeatureMappings,
    DfEngineMenus,
    DfEnginePromptTemplates,
    Users,
)
from services.redis import client as redis_client, delete_pattern
from utils import local_time

FORMULAS = Path(__file__).resolve().parents[1] / "docs" / "formulas"
SEED = [
    (None, "chat_assistant", "chatbot"),
    ("Gen", "generate_image", "image-led-fullgen"),
    ("Gen", "enhance_prompt", "enhance-led-full"),
    ("Gen", "generate_video", "video-led-fullgen"),
    ("Storyboard", "generate_keyframe", "image-story-fullgen"),
    ("Storyboard", "generate_motion", "video-story-fullgen"),
    ("Elements", "generate_element_character", "image-asset-character"),
    ("Elements", "generate_element_object", "image-asset-object"),
    ("Elements", "generate_element_environment", "image-asset-environment"),
    ("Elements", "generate_element_style", "image-asset-style"),
]

CACHE_PATTERNS = ("menu_management:*", "feature_management:*", "prompt_template:*", "menus:features:*")

MENU_ICONS = {
    "Gen": "mdi-creation",
    "Storyboard": "mdi-movie-open",
    "Elements": "mdi-shape",
}


async def is_referenced(session, reference_columns, row_id) -> bool:
    for column in reference_columns:
        if (await session.execute(select(column).where(column == row_id).limit(1))).first():
            return True
    return False


async def delete_or_deactivate(session, label: str, row, report: dict, reference_columns=()) -> None:
    """Delete `row`, or only deactivate it while something in `reference_columns` still points at it."""
    if reference_columns and await is_referenced(session, reference_columns, row.id):
        if row.is_active:
            row.is_active = False
            session.add(row)
        report["deactivated"].append(f"{label}:{row.name}")
    else:
        await session.delete(row)
        report["deleted"].append(f"{label}:{row.name}")


async def prune(session, menu_names: set, template_names: set, feature_ids: set) -> dict:
    """Make SEED the only source of menus/features/templates: delete everything else together with its mappings.
    Features are matched by id, so an extra row sharing a seeded `type` is deleted too. A menu is only kept (deactivated)
    while a chat session sits in it. Generations survive but lose their menu/feature link (both columns are nullable)."""
    report = {"deleted": [], "deactivated": []}

    for feature in [f for f in await query(db=session, table=DfEngineFeatures) if f.id not in feature_ids]:
        await session.execute(
            delete(DfEngineMenuFeatureMappings).where(DfEngineMenuFeatureMappings.feature_id == feature.id)
        )
        await session.execute(
            delete(DfEngineFeaturePromptMappings).where(DfEngineFeaturePromptMappings.feature_id == feature.id)
        )
        await session.execute(
            update(DfEngineGenerations).where(DfEngineGenerations.feature_id == feature.id).values(feature_id=None)
        )
        await delete_or_deactivate(session, "feature", feature, report)
    await session.flush()

    for menu in [m for m in await query(db=session, table=DfEngineMenus) if m.name not in menu_names]:
        await session.execute(delete(DfEngineMenuFeatureMappings).where(DfEngineMenuFeatureMappings.menu_id == menu.id))
        await session.execute(
            update(DfEngineGenerations).where(DfEngineGenerations.menu_id == menu.id).values(menu_id=None)
        )
        await delete_or_deactivate(session, "menu", menu, report, (DfEngineChatSessions.menu_id,))
    await session.flush()

    for template in [t for t in await query(db=session, table=DfEnginePromptTemplates) if t.name not in template_names]:
        await session.execute(
            delete(DfEngineFeaturePromptMappings).where(DfEngineFeaturePromptMappings.template_id == template.id)
        )
        await delete_or_deactivate(session, "template", template, report)
    return report


async def upsert(session, table, filters, values, actor_id: int, now, stats: Counter):
    """Create the row matching `filters`, or update only the fields of `values` that changed."""
    row = await query(db=session, table=table, filters=filters, fetch_one=True)
    if row is None:
        row = table(created_by=actor_id, **values) if hasattr(table, "created_by") else table(**values)
        session.add(row)
        await session.flush()
        stats["created"] += 1
        return row

    changed = {field: value for field, value in values.items() if getattr(row, field) != value}
    if changed:
        for field, value in changed.items():
            setattr(row, field, value)
        if hasattr(row, "updated_by"):
            row.updated_by, row.updated_at = actor_id, now
        stats["updated"] += 1
    return row


async def upsert_feature_mapping(session, table, feature_id: int, values: dict, actor_id: int, now, stats: Counter):
    """The feature's single mapping row in `table`: updated in place when it exists, created otherwise."""
    existing = await query(
        db=session,
        table=table,
        options=(load_only(table.id),),
        filters=(table.feature_id == feature_id,),
        fetch_one=True,
    )
    row_filter = (table.id == existing.id,) if existing else (table.id == -1,)
    return await upsert(session, table, row_filter, {"feature_id": feature_id, **values}, actor_id, now, stats)


async def seed() -> None:
    async with make_session(DB_ASYNC_URL)() as session:
        actor = await query(
            db=session,
            table=Users,
            options=(load_only(Users.id),),
            order_by=(Users.id,),
            fetch_one=True,  # type: ignore
        )
        if not actor:
            logging.error("seeder=menu aborted, users table is empty")
            return
        now = local_time()
        stats: Counter = Counter()

        async def save(table, filters, values):
            return await upsert(session, table, filters, values, actor.id, now, stats)

        menu_by_name, template_by_name, feature_ids = {}, {}, set()
        for menu_name, feature_type, template_name in SEED:
            if menu_name and menu_name not in menu_by_name:
                menu_by_name[menu_name] = await save(
                    DfEngineMenus,
                    (DfEngineMenus.name == menu_name,),
                    {"name": menu_name, "icon": MENU_ICONS[menu_name], "is_active": True},
                )
            if template_name not in template_by_name:
                template_by_name[template_name] = await save(
                    DfEnginePromptTemplates,
                    (DfEnginePromptTemplates.name == template_name,),
                    {
                        "name": template_name,
                        "prompt": (FORMULAS / f"{template_name}.md").read_text(encoding="utf-8"),
                        "is_active": True,
                    },
                )

            feature = await save(
                DfEngineFeatures,
                (DfEngineFeatures.name == feature_type,),
                {"name": feature_type, "type": feature_type, "is_active": True},
            )
            feature_ids.add(feature.id)

            menu_mapping_id = -1  # a menu-less feature keeps no menu link at all
            if menu_name:
                menu_mapping = await upsert_feature_mapping(
                    session,
                    DfEngineMenuFeatureMappings,
                    feature.id,
                    {"menu_id": menu_by_name[menu_name].id},
                    actor.id,
                    now,
                    stats,
                )
                menu_mapping_id = menu_mapping.id
            await session.execute(
                delete(DfEngineMenuFeatureMappings).where(
                    DfEngineMenuFeatureMappings.feature_id == feature.id,
                    DfEngineMenuFeatureMappings.id != menu_mapping_id,
                )
            )

            prompt_mapping = await upsert_feature_mapping(
                session,
                DfEngineFeaturePromptMappings,
                feature.id,
                {"template_id": template_by_name[template_name].id},
                actor.id,
                now,
                stats,
            )
            await session.execute(
                delete(DfEngineFeaturePromptMappings).where(
                    DfEngineFeaturePromptMappings.feature_id == feature.id,
                    DfEngineFeaturePromptMappings.id != prompt_mapping.id,
                )
            )

        removed = await prune(session, set(menu_by_name), set(template_by_name), feature_ids)
        await session.commit()

        redis = redis_client()
        for pattern in CACHE_PATTERNS:
            await delete_pattern(redis, pattern)
        logging.info(f"seeder=menu done, created={stats['created']} updated={stats['updated']} {removed}")


async def main() -> None:
    try:
        await seed()
    except Exception:
        logging.error(traceback.format_exc())
        raise
    finally:
        await engine(DB_ASYNC_URL).dispose()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())
