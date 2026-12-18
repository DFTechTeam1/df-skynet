import pytest
from uuid import uuid4
from middlewares.lang import resolve_message
from services.mysql import query
from services.mysql.model import DfEngineModelOptions
from services.mysql.factory.df_engine_model_options import DfEngineModelOptionsFactory
from tests.helpers import clear_setting_state

URL = "/api/setting"


@pytest.mark.asyncio
async def test_update_creates_settings_on_first_save(authed_client, db_session):
    """200 OK; POST inserts the settings rows when none exist yet."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"folder_depth_limit": 6})
    assert resp.status_code == 200
    assert resp.json()["data"]["folder_depth_limit"] == 6


@pytest.mark.asyncio
async def test_update_overwrites_instead_of_duplicating(authed_client, db_session):
    """200 OK; a second POST overwrites the same rows rather than creating a new set."""
    await clear_setting_state(db_session)
    await authed_client.call("POST", URL, json={"folder_depth_limit": 5})

    resp = await authed_client.call("POST", URL, json={"folder_depth_limit": 6})
    assert resp.status_code == 200

    fetch = await authed_client.call("GET", URL)
    assert fetch.json()["data"]["folder_depth_limit"] == 6


@pytest.mark.asyncio
async def test_update_accepts_enabled_available_text_model(authed_client, db_session):
    """200 OK; a type=text, enabled, available model can be saved as assistant_model.

    The client sends the model UID; it is stored and returned as {"id", "uid", "model_id", "name", "top_provider"}.
    """
    await clear_setting_state(db_session)
    model = DfEngineModelOptionsFactory.create(type="text", is_available=True, is_enabled=True, is_main=False)

    resp = await authed_client.call("POST", URL, json={"assistant_model": model.uid})
    assert resp.status_code == 200
    assert resp.json()["data"]["assistant_model"] == {
        "id": model.id,
        "uid": model.uid,
        "model_id": model.model_id,
        "name": model.name,
        "top_provider": None,
    }


@pytest.mark.asyncio
async def test_update_saves_the_models_context_window(authed_client, db_session):
    """200 OK; the model's top_provider (context window) is saved with the reference, for the chat transfer."""
    await clear_setting_state(db_session)
    window = {"is_moderated": True, "context_length": 200000, "max_completion_tokens": 64000}
    model = DfEngineModelOptionsFactory.create(
        type="text", is_available=True, is_enabled=True, is_main=False, top_provider=window
    )

    resp = await authed_client.call("POST", URL, json={"assistant_model": model.uid})
    assert resp.status_code == 200
    assert resp.json()["data"]["assistant_model"]["top_provider"] == window
    fetch = await authed_client.call("GET", URL)
    assert fetch.json()["data"]["assistant_model"]["top_provider"] == window


@pytest.mark.asyncio
async def test_update_accepts_null_assistant_model(authed_client, db_session):
    """200 OK; leaving the model blank falls back to null (engine default)."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"assistant_model": None})
    assert resp.status_code == 200
    assert resp.json()["data"]["assistant_model"] is None


@pytest.mark.asyncio
async def test_update_rejects_unknown_model_uid(authed_client, db_session):
    """404 model_option_not_found when assistant_model references no row."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"assistant_model": str(uuid4())}, raise_for_status=False)
    assert resp.status_code == 404
    assert resp.json()["message"] == resolve_message("model_option_not_found", "en")


@pytest.mark.asyncio
async def test_update_rejects_non_text_model(authed_client, db_session):
    """422 setting_engine_model_must_be_text when the model isn't a text model."""
    await clear_setting_state(db_session)
    model = DfEngineModelOptionsFactory.create(type="image", is_available=True, is_enabled=True, is_main=False)

    resp = await authed_client.call("POST", URL, json={"assistant_model": model.uid}, raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("setting_engine_model_must_be_text", "en")


@pytest.mark.asyncio
async def test_update_rejects_disabled_model(authed_client, db_session):
    """422 setting_engine_model_must_be_enabled when the model isn't enabled."""
    await clear_setting_state(db_session)
    model = DfEngineModelOptionsFactory.create(type="text", is_available=True, is_enabled=False, is_main=False)

    resp = await authed_client.call("POST", URL, json={"assistant_model": model.uid}, raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("setting_engine_model_must_be_enabled", "en")


@pytest.mark.asyncio
async def test_update_rejects_unavailable_model(authed_client, db_session):
    """422 setting_engine_model_must_be_available when the model isn't available."""
    await clear_setting_state(db_session)
    model = DfEngineModelOptionsFactory.create(type="text", is_available=False, is_enabled=True, is_main=False)

    resp = await authed_client.call("POST", URL, json={"assistant_model": model.uid}, raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("setting_engine_model_must_be_available", "en")


@pytest.mark.asyncio
async def test_update_omitted_folder_depth_limit_falls_back_to_its_default(authed_client, db_session):
    """200 OK; folder_depth_limit has a schema default, so omitting it saves 4."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={}, raise_for_status=False)
    assert resp.status_code == 200
    assert resp.json()["data"]["folder_depth_limit"] == 4


@pytest.mark.asyncio
async def test_update_rejects_unknown_project_class_id(authed_client, db_session, project_class_id):
    """404 project_class_not_found; the offending payload path is named in `error`."""
    await clear_setting_state(db_session)

    resp = await authed_client.call(
        "POST",
        URL,
        json={
            "project_class_limitations": [
                {"id": project_class_id, "compose_input_max_chars": 3},
                {"id": 999999999, "compose_input_max_chars": 5},
            ]
        },
        raise_for_status=False,
    )
    assert resp.status_code == 404
    assert resp.json()["message"] == resolve_message("project_class_not_found", "en")
    assert resp.json()["error"] == {
        "project_class_limitations.1.id": [resolve_message("project_class_not_found", "en")]
    }


@pytest.mark.asyncio
async def test_update_dedupes_project_class_limitations_keeping_the_last(authed_client, db_session, project_class_id):
    """200 OK; a repeated class id is collapsed to its last value."""
    await clear_setting_state(db_session)

    await authed_client.call(
        "POST",
        URL,
        json={
            "project_class_limitations": [
                {"id": project_class_id, "compose_input_max_chars": 10},
                {"id": project_class_id, "compose_input_max_chars": 2},
            ]
        },
    )
    body = (await authed_client.call("GET", URL)).json()["data"]
    saved = next(row for row in body["project_class_limitations"] if row["id"] == project_class_id)
    assert saved["compose_input_max_chars"] == 2


@pytest.mark.asyncio
async def test_update_leaves_unlisted_classes_at_their_current_values(authed_client, db_session, project_class_id):
    """200 OK; sending one class only touches that class — the rest keep what they had."""
    await clear_setting_state(db_session)
    await authed_client.call(
        "POST", URL, json={"project_class_limitations": [{"id": project_class_id, "compose_input_max_chars": 7}]}
    )

    # a second save for a different value on the same class; other classes untouched
    body = (await authed_client.call("GET", URL)).json()["data"]["project_class_limitations"]
    touched = next(row for row in body if row["id"] == project_class_id)
    others = [row for row in body if row["id"] != project_class_id]
    assert touched["compose_input_max_chars"] == 7
    assert touched["token_usage_limit"] == 10  # not sent -> class default
    assert others and all(row["compose_input_max_chars"] == 2000 for row in others)
    assert all(row["token_usage_limit"] == 10 for row in others)


@pytest.mark.asyncio
async def test_update_accepts_empty_project_class_limitations(authed_client, db_session):
    """200 OK; project_class_limitations is optional and defaults to leaving every class as-is."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"project_class_limitations": []}, raise_for_status=False)
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_update_token_limit_threshold_defaults_to_point_eight_per_class(
    authed_client, db_session, project_class_id
):
    """200 OK; a class entry with no token_limit_threshold gets the 0.8 default."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"project_class_limitations": [{"id": project_class_id}]})
    assert resp.status_code == 200
    entry = next(c for c in resp.json()["data"]["project_class_limitations"] if c["id"] == project_class_id)
    assert entry["token_limit_threshold"] == 0.8


@pytest.mark.asyncio
async def test_update_token_limit_threshold_round_trips_a_custom_per_class_value(
    authed_client, db_session, project_class_id
):
    """200 OK; a per-class token_limit_threshold within 0-1 is stored and returned as given."""
    await clear_setting_state(db_session)

    resp = await authed_client.call(
        "POST",
        URL,
        json={"project_class_limitations": [{"id": project_class_id, "token_limit_threshold": 0.5}]},
    )
    assert resp.status_code == 200

    body = (await authed_client.call("GET", URL)).json()["data"]
    entry = next(c for c in body["project_class_limitations"] if c["id"] == project_class_id)
    assert entry["token_limit_threshold"] == 0.5


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [-0.1, 1.5], ids=["below_zero", "above_one"])
async def test_update_rejects_out_of_range_token_limit_threshold(authed_client, db_session, project_class_id, value):
    """422 when a class's token_limit_threshold is outside the 0-1 range."""
    await clear_setting_state(db_session)

    resp = await authed_client.call(
        "POST",
        URL,
        json={"project_class_limitations": [{"id": project_class_id, "token_limit_threshold": value}]},
        raise_for_status=False,
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_folder_depth_limit_round_trips(authed_client, db_session):
    """200 OK; folder_depth_limit is saved and returned as given."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"folder_depth_limit": 6})
    assert resp.status_code == 200
    assert resp.json()["data"]["folder_depth_limit"] == 6

    fetch = await authed_client.call("GET", URL)
    assert fetch.json()["data"]["folder_depth_limit"] == 6


@pytest.mark.asyncio
async def test_update_rejects_out_of_range_folder_depth_limit(authed_client, db_session):
    """422 when folder_depth_limit is below 1."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"folder_depth_limit": 0}, raise_for_status=False)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_chat_assistant_settings_round_trips(authed_client, db_session):
    """200 OK; the chat assistant limits are saved and returned as given."""
    await clear_setting_state(db_session)
    payload = {"chat_assistant_settings": {"max_chat_messages": 120, "max_unique_attachments": 8}}

    resp = await authed_client.call("POST", URL, json=payload)
    assert resp.status_code == 200
    assert resp.json()["data"]["chat_assistant_settings"] == payload["chat_assistant_settings"]

    fetch = await authed_client.call("GET", URL)
    assert fetch.json()["data"]["chat_assistant_settings"] == payload["chat_assistant_settings"]


@pytest.mark.asyncio
async def test_update_chat_assistant_settings_default_when_omitted(authed_client, db_session):
    """200 OK; leaving the section out saves the defaults (500 messages, 50 files): the update is a full replace."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={})
    assert resp.json()["data"]["chat_assistant_settings"] == {"max_chat_messages": 500, "max_unique_attachments": 50}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["max_chat_messages", "max_unique_attachments"])
async def test_update_rejects_chat_assistant_limits_below_one(authed_client, db_session, field):
    """422 when a chat assistant limit is below 1."""
    await clear_setting_state(db_session)

    resp = await authed_client.call("POST", URL, json={"chat_assistant_settings": {field: 0}}, raise_for_status=False)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_requires_auth(client):
    """401 when the request carries no bearer token."""
    resp = await client.call("POST", URL, json={}, raise_for_status=False)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_update_guardrail_has_no_threshold(authed_client, db_session):
    """200 OK; a guardrail rule needs only type + instruction, and a legacy `threshold` key is dropped."""
    await clear_setting_state(db_session)

    rules = [{"type": "nfsw", "instruction": "x"}, {"type": "image_generation", "instruction": "y", "threshold": 0.5}]
    resp = await authed_client.call("POST", URL, json={"prompt_guardrails": rules})
    assert resp.status_code == 200
    assert resp.json()["data"]["prompt_guardrails"] == [
        {"type": "nfsw", "instruction": "x"},
        {"type": "image_generation", "instruction": "y"},
    ]


async def main_flags(db, *ids):
    await db.commit()  # end the read snapshot so the request's changes are visible
    rows = await query(db=db, table=DfEngineModelOptions, filters=(DfEngineModelOptions.id.in_(ids),))  # type: ignore
    return [r.is_main for r in sorted(rows, key=lambda r: ids.index(r.id))]


@pytest.mark.asyncio
@pytest.mark.parametrize("field, kind", [("image_model", "image"), ("video_model", "video")])
async def test_update_media_model_becomes_the_main_one_of_its_kind(authed_client, db_session, field, kind):
    """200 OK; the saved image/video model is is_main and the previous main of that kind is demoted."""
    await clear_setting_state(db_session)
    old = DfEngineModelOptionsFactory.create(type=kind, is_available=True, is_enabled=True, is_main=True)
    new = DfEngineModelOptionsFactory.create(type=kind, is_available=True, is_enabled=True, is_main=False)

    resp = await authed_client.call("POST", URL, json={field: new.uid})
    assert resp.status_code == 200
    assert resp.json()["data"][field]["uid"] == new.uid
    assert await main_flags(db_session, old.id, new.id) == [False, True]

    resp = await authed_client.call("POST", URL, json={field: None})
    assert resp.json()["data"][field] is None
    assert await main_flags(db_session, new.id) == [False]


@pytest.mark.asyncio
@pytest.mark.parametrize("field, kind, wrong", [("image_model", "image", "video"), ("video_model", "video", "text")])
async def test_update_media_model_rejects_wrong_type_disabled_unavailable(
    authed_client, db_session, field, kind, wrong
):
    """422 per case: wrong type, not enabled, not available."""
    await clear_setting_state(db_session)
    cases = {
        f"setting_{kind}_model_must_be_{kind}": dict(type=wrong, is_enabled=True, is_available=True),
        f"setting_{kind}_model_must_be_enabled": dict(type=kind, is_enabled=False, is_available=True),
        f"setting_{kind}_model_must_be_available": dict(type=kind, is_enabled=True, is_available=False),
    }
    for message, attrs in cases.items():
        model = DfEngineModelOptionsFactory.create(is_main=False, **attrs)
        resp = await authed_client.call("POST", URL, json={field: model.uid}, raise_for_status=False)
        assert resp.status_code == 422
        assert resp.json()["message"] == resolve_message(message, "en")
