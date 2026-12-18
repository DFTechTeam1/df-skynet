from types import SimpleNamespace
import httpx
import pytest
from seeder import model as seeder
from seeder.model import DEFAULT_MODELS, pick_default


def _models(*pairs):
    return [SimpleNamespace(name=name, model_id=model_id) for name, model_id in pairs]


def test_default_follows_list_order_not_row_order():
    names = DEFAULT_MODELS["assistant_model"][1]
    rows = _models(("Anthropic: Claude Haiku 5.5", "a/haiku-5.5"), ("Anthropic: Claude Sonnet 4.5", "a/sonnet-4.5"))
    assert pick_default(rows, names).model_id == "a/sonnet-4.5"
    assert pick_default(rows[:1], names).model_id == "a/haiku-5.5"


def test_unknown_models_are_never_picked():
    names = DEFAULT_MODELS["assistant_model"][1]
    assert pick_default(_models(("OpenAI: GPT", "openai/gpt")), names) is None
    assert pick_default([], names) is None


def test_default_image_prefers_gemini_flash_image_then_any_gemini():
    names = DEFAULT_MODELS["image_model"][1]
    rows = _models(("Google: Gemini Pro", "google/gemini-pro"), ("Google: Gemini 2.5 Flash Image", "google/flash-img"))
    assert pick_default(rows, names).model_id == "google/flash-img"
    assert pick_default(rows[:1], names).model_id == "google/gemini-pro"
    assert pick_default(_models(("OpenAI: GPT Image", "openai/gpt-image")), names) is None


def test_default_video_prefers_alibaba_then_seedance():
    names = DEFAULT_MODELS["video_model"][1]
    rows = _models(("ByteDance: Seedance 1", "bytedance/seedance-1"), ("Alibaba: Wan 2.6", "alibaba/wan-2.6"))
    assert pick_default(rows, names).model_id == "alibaba/wan-2.6"
    assert pick_default(rows[:1], names).model_id == "bytedance/seedance-1"


@pytest.mark.asyncio
async def test_an_unreachable_api_does_not_stop_the_seeder(monkeypatch):
    """The sync raising a connection error must fall through to seeding from the models already in the DB."""

    class Reached(Exception):
        pass

    sessions = []

    class Db:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    async def sync_models():
        raise httpx.ConnectError("name resolution")

    async def query(**kwargs):
        if sessions:
            raise Reached  # got past the sync, into the enabling step
        return None

    monkeypatch.setattr(seeder, "sync_models", sync_models)
    monkeypatch.setattr(seeder, "query", query)
    monkeypatch.setattr(seeder, "make_session", lambda url: Db)
    monkeypatch.setattr(seeder.logging, "warning", lambda message: sessions.append(message))
    with pytest.raises(Reached):
        await seeder.seed()
    assert "sync failed" in sessions[0]
