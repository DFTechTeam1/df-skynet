"""`run_chat_assistant` against fakes: the OpenRouter call, the DB session and the push."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from services.mysql.model import DfEngineAttachments, DfEngineChatAssistants, DfEngineChatReferences
from services.rmq.handlers import chat_assistant as worker


def _reply(**flags):
    body = {"content": "answer", "attachments": [], "will_generate_prompt": False, "has_generation_prompt": False}
    body.update(flags)
    return body


class FakeResult:
    status_code = 200

    def __init__(self, body):
        self.body = body

    def json(self):
        return self.body


class FakeDb:
    def __init__(self):
        self.added, self.statements, self.committed = [], [], False

    def add(self, row):
        row.id = 100
        self.added.append(row)

    def add_all(self, rows):
        for i, row in enumerate(rows):
            row.id = 200 + i
        self.added.extend(rows)

    async def flush(self):
        return None

    async def commit(self):
        self.committed = True

    async def execute(self, statement):
        self.statements.append(statement.compile().params)
        return SimpleNamespace(rowcount=1)  # the answer claim: this run is the first

    async def run_sync(self, fn):
        return 1

    def __call__(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


FILES = [{"uid": "u7", "id": 7, "sourceable_type": "DfEngineUploadFiles"}]


@pytest.fixture
def run(monkeypatch):
    pushes, insertions = [], []
    db = FakeDb()

    async def no_history(db, payload):
        return []

    monkeypatch.setattr(worker, "make_session", lambda url: db)
    monkeypatch.setattr(worker, "build_chat_messages", no_history)

    async def first_run(db, chat_id):
        return True

    monkeypatch.setattr(worker, "claim_answer", first_run)  # the claim has its own tests below
    monkeypatch.setattr(worker, "send_chat_assistant", lambda *args: pushes.append(args))
    monkeypatch.setattr(worker, "send_chat_insertion", lambda *args: insertions.append(args))

    async def go(content, body=None, **payload):
        """`content` is the parsed reply of the model; `body` replaces the whole response body."""

        async def call(**kwargs):
            return FakeResult(
                body or {"choices": [{"message": {"content": content}}], "usage": {"total_tokens": 3, "cost": 0.5}}
            )

        monkeypatch.setattr(worker, "call_chat_completions", call)
        base = {
            "chat_assistants": [],
            "api_key": {"id": 1, "key": "k"},
            "model": {"id": 2, "model_id": "m", "top_provider": {"context_length": 1000, "max_completion_tokens": 100}},
            "user_id": 3,
            "lang": "en",
            "session_id": 4,
            "session_uid": "s-uid",
            "chat_id": 5,
        }
        reply_id = await worker.run_chat_assistant({**base, **payload})
        return SimpleNamespace(db=db, pushes=pushes, insertions=insertions, reply=db.added[0], reply_id=reply_id)

    return go


def test_the_output_cap_is_what_is_left_of_the_context():
    assert worker.max_completion_tokens_of({"context_length": 1000, "max_completion_tokens": 100}) is not None
    assert worker.max_completion_tokens_of({}) is None
    assert worker.max_completion_tokens_of(None) is None


@pytest.mark.asyncio
async def test_a_plain_reply_is_stored_without_flags(run):
    out = await run(_reply())
    assert out.reply.will_generate_prompt is False and out.reply.has_generation_prompt is False
    assert out.reply.content == "answer" and out.reply_id == 100
    assert out.db.statements[-1].get("total_cost_1") is not None  # the session cost is updated
    assert out.pushes[0][0] == "success" and out.insertions == []


@pytest.mark.asyncio
async def test_a_reply_that_asks_is_stored_as_waiting(run):
    out = await run(_reply(will_generate_prompt=True))
    assert out.reply.will_generate_prompt is True and out.reply.has_generation_prompt is False


@pytest.mark.asyncio
async def test_a_written_prompt_is_never_also_waiting(run):
    out = await run(_reply(will_generate_prompt=True, has_generation_prompt=True), generate_prompt=True)
    assert out.reply.will_generate_prompt is False and out.reply.has_generation_prompt is True
    assert len(out.db.statements) == 2  # clears the waiting flag, then the session cost


@pytest.mark.asyncio
async def test_a_yes_announces_its_own_message_so_the_client_reloads_the_chat(run):
    out = await run(_reply(has_generation_prompt=True), generate_prompt=True, chat_uid="yes-uid")
    assert out.insertions == [("success", "s-uid", "yes-uid")]
    assert out.pushes == [("success", "s-uid", out.reply.uid)]


@pytest.mark.asyncio
async def test_a_normal_message_announces_nothing(run):
    out = await run(_reply(), chat_uid="c-uid")
    assert out.insertions == []


@pytest.mark.asyncio
async def test_a_prompt_written_without_a_yes_becomes_the_question(run):
    out = await run(_reply(has_generation_prompt=True, content="SCENE: ..."))
    assert out.reply.has_generation_prompt is False and out.reply.will_generate_prompt is True
    assert out.reply.content == worker.resolve_message("chat_assistant_confirm_generate_prompt", "en")


@pytest.mark.asyncio
async def test_the_files_of_the_message_are_linked_to_the_reply(run):
    out = await run(_reply(), attachments=FILES)
    types = [type(r) for r in out.db.added]
    assert types.count(DfEngineAttachments) == 1 and types.count(DfEngineChatReferences) == 1


class RowsDb:
    """Answers the file lookups of `find_missing_files` and remembers every uid it was asked for."""

    def __init__(self, files):
        self.files, self.asked = files, []

    async def execute(self, statement):
        asked = list(statement.compile().params.values())[0]
        self.asked.append(asked)
        table = str(statement.get_final_froms()[0])
        return SimpleNamespace(all=lambda: [(i, u) for t, i, u in self.files if t == table and u in asked])


UPLOAD, RESULT = "df_engine_upload_files", "df_engine_generation_results"
A, B, C = ("11111111-1111-1111-1111-11111111111%d" % n for n in (1, 2, 3))


@pytest.mark.asyncio
async def test_only_the_uids_missing_from_the_linked_files_are_looked_up():
    db = RowsDb([(UPLOAD, 7, A), (RESULT, 9, B)])
    content = f"<refer to {A.upper()}> <refer to {B}> <refer to {B}> <refer to {C}>"
    found = await worker.find_missing_files(db, content, {A})
    assert found == [{"id": 9, "uid": B, "sourceable_type": "DfEngineGenerationResults"}]
    assert all(set(asked) == {B, C} for asked in db.asked)  # A is linked: not asked again


@pytest.mark.asyncio
async def test_no_query_when_there_is_no_tag_or_every_tag_is_linked():
    db = RowsDb([])
    assert await worker.find_missing_files(db, "no tags here", set()) == []
    assert await worker.find_missing_files(db, f"<refer to {A}> <refer to {A}>", {A}) == []
    assert db.asked == []


@pytest.mark.asyncio
async def test_the_files_a_reply_names_are_linked_after_the_messages_own(run, monkeypatch):
    async def missing(db, content, linked_uids):
        assert content == f"image1 = <refer to {B}>" and linked_uids == {"u7"}
        return [{"uid": B, "id": 9, "sourceable_type": "DfEngineGenerationResults"}]

    monkeypatch.setattr(worker, "find_missing_files", missing)
    out = await run(_reply(content=f"image1 = <refer to {B}>"), attachments=FILES)
    linked = [(r.sourceable_id, r.sourceable_type) for r in out.db.added if isinstance(r, DfEngineAttachments)]
    assert linked == [(7, "DfEngineUploadFiles"), (9, "DfEngineGenerationResults")]


@pytest.mark.asyncio
async def test_an_unreadable_reply_is_marked_failed(run):
    out = await run("not json at all", attachments=FILES)
    assert out.pushes[0][0] == "failed" and out.reply_id is None
    assert out.reply.status_code == 502
    assert out.reply.content == worker.resolve_message("chat_assistant_failed", "en")
    assert out.db.statements[0]["status_code"] == 502  # the user's own message is marked failed too
    assert out.insertions == [("success", "s-uid", None)]


@pytest.mark.asyncio
async def test_a_provider_error_is_shown_as_openrouter_wrote_it(run):
    body = {"error": {"message": "x", "metadata": {"raw": {"error": {"message": "video is not supported"}}}}}
    out = await run(None, body=body, chat_uid="c-uid")
    assert out.reply.content == "video is not supported" and out.reply.status_code == 400
    assert out.insertions == [("success", "s-uid", "c-uid")]


@pytest.mark.asyncio
async def test_a_flat_raw_message_beats_the_generic_one(run):
    body = {"error": {"message": "Provider returned error", "metadata": {"raw": {"message": "image exceeds 5 MB"}}}}
    out = await run(None, body=body, chat_uid="c-uid")
    assert out.reply.content == "image exceeds 5 MB"


@pytest.mark.asyncio
async def test_a_failed_message_does_not_use_up_the_yes(run):
    out = await run(None, body={"error": {"message": "boom"}}, generate_prompt=True)
    assert out.pushes[0][0] == "failed"
    assert len(out.db.statements) == 2  # the user's message status and the session cost, no flag clearing


def _claim(rowcount):
    db = FakeDb()

    async def execute(statement):
        db.statements.append(statement.compile().params)
        return SimpleNamespace(rowcount=rowcount)

    db.execute = execute
    return db


@pytest.mark.asyncio
async def test_the_first_run_claims_the_message_and_a_redelivery_does_not():
    first = _claim(1)
    assert await worker.claim_answer(first, 5) is True
    assert first.statements[0]["id_1"] == 5 and first.committed
    assert await worker.claim_answer(_claim(0), 5) is False  # answer_started_at was already set


@pytest.mark.asyncio
async def test_a_message_started_before_and_never_answered_is_failed_not_sent_again(monkeypatch):
    failed = []
    model_call = AsyncMock()
    db = FakeDb()

    async def no_history(db, payload):
        return []

    async def taken(db, chat_id):
        return False

    async def fail(payload, exc):
        failed.append(payload["chat_id"])

    monkeypatch.setattr(worker, "make_session", lambda url: db)
    monkeypatch.setattr(worker, "build_chat_messages", no_history)
    monkeypatch.setattr(worker, "claim_answer", taken)
    monkeypatch.setattr(worker, "mark_chat_failed", fail)
    monkeypatch.setattr(worker, "call_chat_completions", model_call)
    assert await worker.run_chat_assistant({"chat_id": 5, "session_id": 4}) is None
    assert failed == [5]
    model_call.assert_not_awaited()  # no second (paid) model call


@pytest.mark.asyncio
async def test_a_run_that_raises_gives_the_message_back_for_the_normal_retry(monkeypatch):
    released = []
    db = FakeDb()

    async def no_history(db, payload):
        return []

    async def first_run(db, chat_id):
        return True

    async def boom(payload, messages):
        raise RuntimeError("openrouter down")

    async def release(chat_id):
        released.append(chat_id)

    monkeypatch.setattr(worker, "make_session", lambda url: db)
    monkeypatch.setattr(worker, "build_chat_messages", no_history)
    monkeypatch.setattr(worker, "claim_answer", first_run)
    monkeypatch.setattr(worker, "answer_chat", boom)
    monkeypatch.setattr(worker, "release_answer", release)
    with pytest.raises(RuntimeError):
        await worker.run_chat_assistant({"chat_id": 5, "session_id": 4})
    assert released == [5]


@pytest.mark.asyncio
async def test_a_second_reply_for_the_same_message_is_dropped(run, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    async def duplicate():
        raise IntegrityError("INSERT", {}, Exception("Duplicate entry '5' for key 'uq_chat_assistants_reply_to_id'"))

    out_db = FakeDb()
    monkeypatch.setattr(worker, "make_session", lambda url: out_db)
    out_db.flush = duplicate

    async def rollback():
        out_db.rolled_back = True

    out_db.rollback = rollback

    async def call(**kwargs):
        return FakeResult({"choices": [{"message": {"content": _reply()}}], "usage": {}})

    async def no_history(db, payload):
        return []

    async def first_run(db, chat_id):
        return True

    monkeypatch.setattr(worker, "call_chat_completions", call)
    monkeypatch.setattr(worker, "build_chat_messages", no_history)
    monkeypatch.setattr(worker, "claim_answer", first_run)
    payload = {
        "chat_assistants": [],
        "api_key": {"id": 1, "key": "k"},
        "model": {"id": 2, "model_id": "m", "top_provider": {}},
        "user_id": 3,
        "lang": "en",
        "session_id": 4,
        "session_uid": "s",
        "chat_id": 5,
    }
    assert await worker.run_chat_assistant(payload) is None
    assert out_db.rolled_back and not out_db.committed  # the first reply stands, nothing is pushed twice
