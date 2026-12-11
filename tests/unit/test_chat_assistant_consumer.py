"""`run_chat_assistant` against fakes: the OpenRouter call, the DB session and the push."""

from types import SimpleNamespace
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
async def test_a_failed_message_does_not_use_up_the_yes(run):
    out = await run(None, body={"error": {"message": "boom"}}, generate_prompt=True)
    assert out.pushes[0][0] == "failed"
    assert len(out.db.statements) == 2  # the user's message status and the session cost, no flag clearing
