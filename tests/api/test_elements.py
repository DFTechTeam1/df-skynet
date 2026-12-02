import pytest
import pytest_asyncio
from uuid import uuid4
from sqlalchemy import delete, select
from enums.elements import ElementTypes
from middlewares.lang import resolve_message
from services.mysql.factory.df_engine_elements import DfEngineElementsFactory
from services.mysql.model import DfEngineElements, DfEngineElementUploads, EntertainmentTaskSongs, ProjectSongLists
from services.mysql.model.entertainment_task_songs import SONG_STATUS_ON_PROGRESS
from tests.conftest import _FakeUdinCaller
from tests.generation_fixtures import make_song  # noqa: F401  (fixture)

PREFIX = "test-element-"


@pytest_asyncio.fixture(autouse=True)
async def clean_elements(db_session):
    yield
    await db_session.execute(delete(DfEngineElements).where(DfEngineElements.name.like(f"{PREFIX}%")))  # type: ignore
    await db_session.commit()


def _payload(**kw):
    return {"name": f"{PREFIX}{uuid4().hex[:6]}", "type": "character", **kw}


@pytest_asyncio.fixture
async def element(db_session, project_task, user_id):
    row = DfEngineElementsFactory(
        name=f"{PREFIX}{uuid4().hex[:6]}",
        project_id=project_task.project_id,
        task_id=project_task.id,
        created_by=int(user_id),
    )
    return row


@pytest.mark.asyncio
async def test_create_then_fetch_detail_and_list(authed_client, project_task, db_session):
    resp = await authed_client.call("POST", f"/api/tasks/{project_task.uid}/elements", data=_payload())
    uid = resp.json()["data"]["uid"]  # create returns the full element

    row = (await db_session.execute(select(DfEngineElements).where(DfEngineElements.uid == uid))).scalars().first()
    assert row.task_id == project_task.id and row.song_id is None and row.project_id == project_task.project_id

    detail = (await authed_client.call("GET", f"/api/elements/{uid}")).json()["data"]
    assert detail["uid"] == uid and detail["icon"] and detail["color"] and detail["action"]["can_update"] is True

    listed = (await authed_client.call("GET", f"/api/tasks/{project_task.uid}/elements?search={PREFIX}")).json()["data"]
    assert uid in [item["uid"] for item in listed["paginated"]]
    assert listed["totalData"] >= 1


@pytest.mark.asyncio
async def test_create_on_a_song_task_sets_song_id_not_task_id(authed_client, make_song, db_session):
    song = await make_song(SONG_STATUS_ON_PROGRESS)
    resp = await authed_client.call("POST", f"/api/tasks/{song.uid}/elements", data=_payload())
    row = (
        (await db_session.execute(select(DfEngineElements).where(DfEngineElements.uid == resp.json()["data"]["uid"])))
        .scalars()
        .first()
    )
    assert row.song_id == song.id and row.task_id is None


@pytest.mark.asyncio
async def test_invalid_type_is_rejected(authed_client, project_task):
    resp = await authed_client.call(
        "POST", f"/api/tasks/{project_task.uid}/elements", data=_payload(type="nope"), raise_for_status=False
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_changes_only_the_fields_sent(authed_client, element):
    resp = await authed_client.call("PATCH", f"/api/elements/{element.uid}", json={"type": "style"})
    assert resp.status_code == 200
    detail = (await authed_client.call("GET", f"/api/elements/{element.uid}")).json()["data"]
    assert detail["type"] == ElementTypes.style and detail["name"] == element.name
    assert detail["updater"] is not None


@pytest.mark.asyncio
async def test_unknown_element_is_404(authed_client):
    resp = await authed_client.call("GET", f"/api/elements/{uuid4()}", raise_for_status=False)
    assert resp.status_code == 404
    assert resp.json()["message"] == resolve_message("element_not_found", "en")


@pytest.mark.asyncio
async def test_delete_removes_the_element(authed_client, element, db_session):
    await authed_client.call("DELETE", f"/api/elements/{element.uid}")
    gone = (await db_session.execute(select(DfEngineElements).where(DfEngineElements.uid == element.uid))).first()
    assert gone is None


@pytest.mark.asyncio
async def test_deleting_the_song_keeps_the_element_with_song_id_null(authed_client, make_song, db_session, user_id):
    song = await make_song(SONG_STATUS_ON_PROGRESS)
    row = DfEngineElementsFactory(
        name=f"{PREFIX}{uuid4().hex[:6]}", project_id=song.project_id, song_id=song.id, created_by=int(user_id)
    )
    await db_session.execute(
        delete(EntertainmentTaskSongs).where(EntertainmentTaskSongs.project_song_list_id == song.id)
    )  # type: ignore
    await db_session.execute(delete(ProjectSongLists).where(ProjectSongLists.id == song.id))  # type: ignore
    await db_session.commit()

    db_session.expire_all()
    kept = (await db_session.execute(select(DfEngineElements).where(DfEngineElements.uid == row.uid))).scalars().first()
    assert kept is not None and kept.song_id is None


@pytest.mark.asyncio
async def test_types_lists_every_element_type_with_icon_and_color(authed_client):
    data = (await authed_client.call("GET", "/api/elements/types")).json()["data"]
    assert [item["type"] for item in data] == [t.value for t in ElementTypes]
    assert all(item["icon"] and item["color"] for item in data)


@pytest.fixture
def udin(mock_udin, monkeypatch):
    """The shared Udin fake, also applied to the Elements controller."""
    monkeypatch.setattr("services.elements.APICaller", _FakeUdinCaller)
    return mock_udin


def _png(name="a.png"):
    return {"images[0]": (name, b"\x89PNG", "image/png")}


@pytest.mark.asyncio
async def test_upload_adds_images_to_the_element(authed_client, element, udin, db_session):
    udin.set("upload-files", 200, {"data": [{"name": "a.png", "path": "storage/x/a.png", "md5": "m", "size": 4}]})
    resp = await authed_client.call("POST", f"/api/elements/{element.uid}/uploads", files=_png())

    images = resp.json()["data"]["images"]
    assert [(i["name"], i["source"]) for i in images] == [("a.png", "upload")]
    rows = (
        (
            await db_session.execute(
                select(DfEngineElementUploads).where(DfEngineElementUploads.element_id == element.id)
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    detail = (await authed_client.call("GET", f"/api/elements/{element.uid}")).json()["data"]
    assert len(detail["images"]) == 1


@pytest.mark.asyncio
async def test_upload_without_files_is_refused(authed_client, element, udin):
    resp = await authed_client.call("POST", f"/api/elements/{element.uid}/uploads", raise_for_status=False)
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("element_upload_no_files", "en")


@pytest.mark.asyncio
async def test_upload_of_a_non_image_is_refused(authed_client, element, udin):
    resp = await authed_client.call(
        "POST",
        f"/api/elements/{element.uid}/uploads",
        files={"images[0]": ("a.pdf", b"x", "application/pdf")},
        raise_for_status=False,
    )
    assert resp.status_code == 422
    assert resp.json()["message"] == resolve_message("element_upload_image_only", "en")
    assert list(resp.json()["error"]) == ["images.0"]
    assert udin.calls == []


@pytest.mark.asyncio
async def test_deleting_the_element_removes_its_files_from_udin_and_its_upload_rows(
    authed_client, element, udin, db_session
):
    udin.set("upload-files", 200, {"data": [{"name": "a.png", "path": "storage/x/a.png", "size": 4}]})
    await authed_client.call("POST", f"/api/elements/{element.uid}/uploads", files=_png())
    await authed_client.call("DELETE", f"/api/elements/{element.uid}")
    assert any("delete-files" in path and body == {"sources": ["storage/x/a.png"]} for _, path, body in udin.calls)
    left = (
        await db_session.execute(select(DfEngineElementUploads).where(DfEngineElementUploads.element_id == element.id))
    ).first()
    assert left is None


@pytest.mark.asyncio
async def test_element_is_kept_when_udin_refuses_to_delete_its_files(authed_client, element, udin, db_session):
    udin.set("upload-files", 200, {"data": [{"name": "a.png", "path": "storage/x/a.png", "size": 4}]})
    await authed_client.call("POST", f"/api/elements/{element.uid}/uploads", files=_png())
    udin.set("delete-files", 500, {"error": {"sources": ["boom"]}})

    resp = await authed_client.call("DELETE", f"/api/elements/{element.uid}", raise_for_status=False)
    assert resp.status_code == 500
    kept = (await db_session.execute(select(DfEngineElements).where(DfEngineElements.uid == element.uid))).first()
    assert kept is not None


@pytest.mark.asyncio
async def test_create_with_images_uploads_them_in_the_same_request(authed_client, project_task, udin, db_session):
    udin.set("upload-files", 200, {"data": [{"name": "a.png", "path": "storage/x/a.png", "md5": "m", "size": 4}]})
    resp = await authed_client.call("POST", f"/api/tasks/{project_task.uid}/elements", data=_payload(), files=_png())
    images = resp.json()["data"]["images"]
    assert [(i["name"], i["source"]) for i in images] == [("a.png", "upload")]


@pytest.mark.asyncio
async def test_create_with_a_non_image_creates_nothing(authed_client, project_task, udin, db_session):
    name = f"{PREFIX}{uuid4().hex[:6]}"
    resp = await authed_client.call(
        "POST",
        f"/api/tasks/{project_task.uid}/elements",
        data={"name": name, "type": "object"},
        files={"images[0]": ("a.pdf", b"x", "application/pdf")},
        raise_for_status=False,
    )
    assert resp.status_code == 422
    row = (await db_session.execute(select(DfEngineElements).where(DfEngineElements.name == name))).first()
    assert row is None
    assert udin.calls == []
