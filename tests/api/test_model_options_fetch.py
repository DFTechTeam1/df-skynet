import pytest
from uuid import uuid4
from services.mysql.factory.df_engine_model_options import DfEngineModelOptionsFactory
from services.redis import client as redis_client, CacheKeys

URL = "/api/models"


@pytest.mark.asyncio
async def test_fetch_excludes_unavailable_models(authed_client):
    """200 OK; a row flagged is_available=False never shows up, even matched by search."""
    prefix = f"Unavail{uuid4().hex[:8]}"
    visible = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-visible", type="text", is_available=True, is_enabled=False, is_main=False
    )
    hidden = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-hidden", type="text", is_available=False, is_enabled=False, is_main=False
    )

    resp = await authed_client.call("GET", URL, params={"search": prefix})
    names = [item["name"] for item in resp.json()["data"]["paginated"]]
    assert visible.name in names
    assert hidden.name not in names


@pytest.mark.asyncio
async def test_fetch_filter_by_type(authed_client):
    """200 OK; `type` restricts results to that one usage type only."""
    prefix = f"TypeFilter{uuid4().hex[:8]}"
    text_row = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-text",
        type="text",
        is_available=True,
        is_enabled=False,
        is_main=False,
        default_parameters={"temperature": 0.7},
        architecture={"input_modalities": ["text"], "output_modalities": ["text"]},
        supported_parameters=["structured_outputs"],
    )
    image_row = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-image", type="image", is_available=True, is_enabled=False, is_main=False
    )

    resp = await authed_client.call("GET", URL, params={"search": prefix, "type": "text"})
    names = [item["name"] for item in resp.json()["data"]["paginated"]]
    assert text_row.name in names
    assert image_row.name not in names


@pytest.mark.asyncio
async def test_fetch_search_is_a_substring_match(authed_client):
    """200 OK; `search` matches anywhere in the name, not just a starts-with prefix."""
    prefix = f"Search{uuid4().hex[:8]}"
    matching = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-one", type="text", is_available=True, is_enabled=False, is_main=False
    )
    mid_string = DfEngineModelOptionsFactory.create(
        name=f"other-{prefix}", type="text", is_available=True, is_enabled=False, is_main=False
    )

    resp = await authed_client.call("GET", URL, params={"search": prefix})
    names = [item["name"] for item in resp.json()["data"]["paginated"]]
    assert matching.name in names
    assert mid_string.name in names


@pytest.mark.asyncio
async def test_fetch_filter_by_is_enabled(authed_client):
    """200 OK; `is_enabled=true` restricts to enabled rows; `false` applies no filter."""
    prefix = f"EnabledFilter{uuid4().hex[:8]}"
    enabled_row = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-on", type="text", is_available=True, is_enabled=True, is_main=False
    )
    disabled_row = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-off", type="text", is_available=True, is_enabled=False, is_main=False
    )

    enabled_resp = await authed_client.call("GET", URL, params={"search": prefix, "is_enabled": True})
    enabled_names = [item["name"] for item in enabled_resp.json()["data"]["paginated"]]
    assert enabled_row.name in enabled_names
    assert disabled_row.name not in enabled_names

    disabled_resp = await authed_client.call("GET", URL, params={"search": prefix, "is_enabled": False})
    disabled_names = [item["name"] for item in disabled_resp.json()["data"]["paginated"]]
    assert disabled_row.name in disabled_names
    assert enabled_row.name in disabled_names


@pytest.mark.asyncio
async def test_fetch_no_is_enabled_filter_returns_both(authed_client):
    """200 OK; omitting `is_enabled` includes both enabled and disabled rows."""
    prefix = f"NoFilter{uuid4().hex[:8]}"
    enabled_row = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-on", type="text", is_available=True, is_enabled=True, is_main=False
    )
    disabled_row = DfEngineModelOptionsFactory.create(
        name=f"{prefix}-off", type="text", is_available=True, is_enabled=False, is_main=False
    )

    resp = await authed_client.call("GET", URL, params={"search": prefix})
    names = [item["name"] for item in resp.json()["data"]["paginated"]]
    assert enabled_row.name in names
    assert disabled_row.name in names


@pytest.mark.asyncio
async def test_response_shape_keeps_id_and_uid(authed_client):
    """200 OK; `id` and `uid` are both exposed, dates are formatted strings."""
    row = DfEngineModelOptionsFactory.create(type="text", is_available=True, is_enabled=False, is_main=False)

    resp = await authed_client.call("GET", URL, params={"search": row.name})
    item = resp.json()["data"]["paginated"][0]
    assert item["id"] == row.id
    assert item["uid"] == row.uid
    assert isinstance(item["last_sync_at"], str)


@pytest.mark.asyncio
async def test_pagination_shape_and_total_data(authed_client):
    """200 OK; `totalData` reflects the full filtered count, `paginated` respects `itemsPerPage`."""
    prefix = f"Page{uuid4().hex[:8]}"
    DfEngineModelOptionsFactory.create(
        name=f"{prefix}-a", type="text", is_available=True, is_enabled=False, is_main=False
    )
    DfEngineModelOptionsFactory.create(
        name=f"{prefix}-b", type="text", is_available=True, is_enabled=False, is_main=False
    )

    resp = await authed_client.call("GET", URL, params={"search": prefix, "itemsPerPage": 1, "page": 1})
    body = resp.json()["data"]
    assert body["totalData"] == 2
    assert len(body["paginated"]) == 1

    page_two = await authed_client.call("GET", URL, params={"search": prefix, "itemsPerPage": 1, "page": 2})
    assert len(page_two.json()["data"]["paginated"]) == 1
    assert page_two.json()["data"]["paginated"][0]["name"] != resp.json()["data"]["paginated"][0]["name"]


@pytest.mark.asyncio
async def test_action_flags_available_enabled_not_main(authed_client):
    """200 OK; an available, enabled, non-main model can be toggled and set main,
    but not deleted (it's enabled) and not recovered (it's not deleted)."""
    row = DfEngineModelOptionsFactory.create(type="text", is_available=True, is_enabled=True, is_main=False)

    resp = await authed_client.call("GET", URL, params={"search": row.name})
    item = resp.json()["data"]["paginated"][0]
    assert item["action"] == {
        "can_enable_disable": True,
        "can_set_as_main": True,
        "can_delete": False,
        "can_recover": False,
    }


@pytest.mark.asyncio
async def test_action_flags_already_main_can_set_main_again(authed_client):
    """200 OK; a usage type can have more than one main model, so a model
    that's already main still shows can_set_as_main=True (setting it again is
    an idempotent no-op)."""
    row = DfEngineModelOptionsFactory.create(type="text", is_available=True, is_enabled=True, is_main=True)

    resp = await authed_client.call("GET", URL, params={"search": row.name})
    item = resp.json()["data"]["paginated"][0]
    assert item["action"] == {
        "can_enable_disable": True,
        "can_set_as_main": True,
        "can_delete": False,
        "can_recover": False,
    }


@pytest.mark.asyncio
async def test_action_flags_disabled_cannot_set_main(authed_client):
    """200 OK; a disabled, available, non-main model shows can_set_as_main=False
    but can_delete=True (eligible for soft-delete)."""
    row = DfEngineModelOptionsFactory.create(type="text", is_available=True, is_enabled=False, is_main=False)

    resp = await authed_client.call("GET", URL, params={"search": row.name})
    item = resp.json()["data"]["paginated"][0]
    assert item["action"] == {
        "can_enable_disable": True,
        "can_set_as_main": False,
        "can_delete": True,
        "can_recover": False,
    }


@pytest.mark.asyncio
async def test_requires_auth(client):
    """401 when the request carries no bearer token."""
    resp = await client.call("GET", URL, raise_for_status=False)
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_list_response_is_cached_with_a_ttl(authed_client):
    """200 OK; a GET populates the model_management list cache, keyed by every filter/page dimension, with an expiry."""
    prefix = f"Cache{uuid4().hex[:8]}"
    DfEngineModelOptionsFactory.create(name=prefix, type="text", is_available=True, is_enabled=False, is_main=False)
    redis = redis_client()

    resp = await authed_client.call("GET", URL, params={"search": prefix})
    assert resp.status_code == 200
    key = CacheKeys().model_pagination_refactored(page=1, itemsPerPage=500, search=prefix)
    assert await redis.exists(key)
    assert await redis.ttl(key) > 0


# ---- models whose name or model id contains free, batch or beta are never listed ------------------------------------


def _make(prefix, label, **extra):
    return DfEngineModelOptionsFactory.create(
        name=f"{prefix}-{label}", is_available=True, is_enabled=False, is_main=False, **{"type": "text", **extra}
    )


@pytest.mark.asyncio
async def test_models_with_free_batch_or_beta_in_the_name_are_hidden_for_every_type(authed_client):
    """Any case, every type: only the plain model of each type comes back."""
    prefix = f"Hide{uuid4().hex[:8]}"
    plain = [_make(prefix, f"plain-{kind}", type=kind) for kind in ("text", "image", "video")]
    for kind in ("text", "image", "video"):
        for word in ("Free", "BATCH", "beta", "fReE"):
            _make(prefix, f"{word}-{kind}", type=kind)

    resp = await authed_client.call("GET", URL, params={"search": prefix})
    data = resp.json()["data"]
    assert sorted(item["name"] for item in data["paginated"]) == sorted(row.name for row in plain)
    assert data["totalData"] == 3


@pytest.mark.asyncio
async def test_models_with_a_hidden_word_in_the_model_id_are_hidden_too(authed_client):
    prefix = f"HideId{uuid4().hex[:8]}"
    plain = _make(prefix, "plain", model_id=f"vendor/{prefix}-plain")
    _make(prefix, "a", model_id=f"vendor/{prefix}-a:free")
    _make(prefix, "b", model_id=f"vendor/{prefix}-b-BATCH")
    _make(prefix, "c", model_id=f"vendor/{prefix}-c-beta")

    resp = await authed_client.call("GET", URL, params={"search": prefix})
    assert [item["name"] for item in resp.json()["data"]["paginated"]] == [plain.name]


@pytest.mark.asyncio
async def test_hidden_models_do_not_shorten_a_page_or_inflate_the_total(authed_client):
    """The rule runs in SQL: the count and the pages only see the visible models."""
    prefix = f"HidePage{uuid4().hex[:8]}"
    visible = [_make(prefix, f"model-{n}") for n in range(3)]
    for word in ("free", "batch", "beta"):
        _make(prefix, f"{word}-model")

    first = (await authed_client.call("GET", URL, params={"search": prefix, "page": 1, "itemsPerPage": 2})).json()[
        "data"
    ]
    second = (await authed_client.call("GET", URL, params={"search": prefix, "page": 2, "itemsPerPage": 2})).json()[
        "data"
    ]
    assert first["totalData"] == second["totalData"] == 3
    assert [len(first["paginated"]), len(second["paginated"])] == [2, 1]
    assert sorted(item["name"] for item in first["paginated"] + second["paginated"]) == sorted(r.name for r in visible)


@pytest.mark.asyncio
async def test_a_hidden_model_can_still_be_read_by_uid(authed_client):
    """Only the list hides them: detail, enable, main and the rest keep working on every stored model."""
    prefix = f"HideDetail{uuid4().hex[:8]}"
    row = _make(prefix, "free")
    resp = await authed_client.call("GET", f"{URL}/{row.uid}")
    assert resp.status_code == 200 and resp.json()["data"]["name"] == row.name


@pytest.mark.asyncio
async def test_the_list_cache_key_carries_the_hidden_words():
    """A page cached before the list started hiding these models can never be served: the key differs."""
    key = CacheKeys().model_pagination_refactored(page=1, itemsPerPage=500)
    assert key.endswith(":hidden=free,batch,beta")
