from uuid import uuid4
import pytest
from services.mysql.factory.df_engine_feature_prompt_mappings import DfEngineFeaturePromptMappingsFactory
from services.mysql.factory.df_engine_features import DfEngineFeaturesFactory
from services.mysql.factory.df_engine_prompt_templates import DfEnginePromptTemplatesFactory
from services.repository.features import FeatureRepository


def _feature(feature_type, is_active=True):
    return DfEngineFeaturesFactory.create(
        type=feature_type, is_active=is_active, created_by=None, df_engine_feature_prompt_mapping=None
    )


def _wire(feature, prompt, is_active=True):
    template = DfEnginePromptTemplatesFactory.create(prompt=prompt, is_active=is_active, created_by=None)
    DfEngineFeaturePromptMappingsFactory.create(df_engine_features=feature, df_engine_prompt_templates=template)
    return template


@pytest.mark.asyncio
async def test_active_prompts_come_back_in_wiring_order_and_skip_inactive_templates(db_session):
    kind = f"test_{uuid4().hex}"  # a type nothing else uses, so rows already in the database cannot leak in
    feature = _feature(kind)
    _wire(feature, "first")
    _wire(feature, "switched off", is_active=False)
    _wire(feature, "second")
    assert await FeatureRepository(db_session).get_active_prompts(kind) == ["first", "second"]


@pytest.mark.asyncio
async def test_an_inactive_feature_an_unknown_type_and_a_feature_without_templates_give_nothing(db_session):
    repo = FeatureRepository(db_session)
    off, empty, other = (f"test_{uuid4().hex}" for _ in range(3))
    _wire(_feature(off, is_active=False), "never sent")
    _feature(empty)
    _wire(_feature(other), "belongs to another type")
    assert await repo.get_active_prompts(off) == []
    assert await repo.get_active_prompts(empty) == []
    assert await repo.get_active_prompts(f"test_{uuid4().hex}") == []


@pytest.mark.asyncio
async def test_an_edited_template_is_read_with_its_new_text_on_the_next_call(db_session):
    from sqlalchemy import update
    from services.mysql.model import DfEnginePromptTemplates

    kind = f"test_{uuid4().hex}"
    template = _wire(_feature(kind), "old text")
    repo = FeatureRepository(db_session)
    assert await repo.get_active_prompts(kind) == ["old text"]
    await db_session.execute(
        update(DfEnginePromptTemplates).where(DfEnginePromptTemplates.id == template.id).values(prompt="new text")  # type: ignore
    )
    await db_session.commit()
    assert await repo.get_active_prompts(kind) == ["new text"]
