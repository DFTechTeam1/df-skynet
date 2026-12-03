"""`handle_chat_assistant` against fakes: the OpenRouter call, the DB session and the push."""

import json
from types import SimpleNamespace
import pytest
from services.mysql.model import DfEngineAttachments, DfEngineChatAssistants, DfEngineChatReferences
from services.openrouter import GENERATE_PROMPT_INSTRUCTION
from services.rmq import consumer


def _reply(**flags):
    body = {"content": "answer", "attachments": [], "will_generate_prompt": False, "has_generation_prompt": False}
    body.update(flags)
    return json.dumps(body)


class FakeResult:
    status_code = 200

    def __init__(self, content):
        self.content = content

    def json(self):
        return {"choices": [{"message": {"content": self.content}}], "usage": {"total_tokens": 3, "cost": 0.5}}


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


@pytest.fixture
def run(monkeypatch):
    pushes = []
    db = FakeDb()

    async def not_replayed(payload):
        return False

    monkeypatch.setattr(consumer, "replay_if_done", not_replayed)
    monkeypatch.setattr(consumer, "make_session", lambda url: db)
    monkeypatch.setattr(consumer, "send_chat_assistant", lambda *args: pushes.append(args))
    monkeypatch.setattr(consumer, "send_chat_insertion", lambda *args: None)

    async def no_max_check(payload):
        """The max-messages check runs its own queries on the fake db; these tests count the handler's statements."""

    monkeypatch.setattr(consumer, "notify_if_max_reached", no_max_check)

    async def go(content, **payload):
        async def call(**kwargs):
            if isinstance(content, Exception):
                raise content
            return FakeResult(content)

        monkeypatch.setattr(consumer, "call_chat_assistant", call)
        base = {
            "content": [],
            "api_key": {"id": 1, "key": "k"},
            "model": {"id": 2, "model_id": "m"},
            "user_id": 3,
            "lang": "en",
            "session_id": 4,
            "session_uid": "s-uid",
            "chat_id": 5,
        }
        await consumer.handle_chat_assistant({**base, **payload})
        return SimpleNamespace(db=db, pushes=pushes, reply=db.added[0])

    return go


@pytest.mark.asyncio
async def test_a_plain_reply_is_stored_without_flags(run):
    out = await run(_reply())
    assert out.reply.will_generate_prompt is False and out.reply.has_generation_prompt is False
    assert out.db.statements == [] and out.pushes[0][0] == "success"


@pytest.mark.asyncio
async def test_a_reply_that_asks_is_stored_as_waiting(run):
    out = await run(_reply(will_generate_prompt=True))
    assert out.reply.will_generate_prompt is True and out.reply.has_generation_prompt is False


@pytest.mark.asyncio
async def test_a_written_prompt_is_never_also_waiting(run):
    out = await run(_reply(will_generate_prompt=True, has_generation_prompt=True), generate_prompt=True)
    assert out.reply.will_generate_prompt is False and out.reply.has_generation_prompt is True
    assert out.reply.content == "answer"


@pytest.mark.asyncio
async def test_a_prompt_written_without_a_yes_becomes_the_question(run):
    """The model wrote the prompt in a normal turn: the text is dropped, the reply asks first, no files are attached."""
    files = [{"uid": "u7", "id": 7, "sourceable_type": "DfEngineUploadFiles"}]
    out = await run(_reply(has_generation_prompt=True, content="SCENE: ..."), all_attachments=files)
    assert out.reply.has_generation_prompt is False and out.reply.will_generate_prompt is True
    assert "SCENE" not in out.reply.content and out.reply.content == consumer.resolve_message(
        "chat_assistant_confirm_generate_prompt", "en"
    )
    assert [type(r) for r in out.db.added].count(DfEngineChatReferences) == 0


@pytest.mark.asyncio
async def test_a_written_prompt_keeps_only_the_files_it_uses(run):
    files = [
        {"uid": "u7", "id": 7, "sourceable_type": "DfEngineUploadFiles"},
        {"uid": "u8", "id": 8, "sourceable_type": "DfEngineUploadFiles"},
    ]
    out = await run(
        _reply(has_generation_prompt=True, content="as in <refer to u8>"), generate_prompt=True, all_attachments=files
    )
    assert len(out.db.statements) == 1  # only the flag clearing
    assert out.reply.content == "as in <refer to u8>"
    assert [type(r) for r in out.db.added].count(DfEngineChatReferences) == 1
    assert [type(r) for r in out.db.added].count(DfEngineAttachments) == 1


@pytest.mark.asyncio
async def test_a_failed_normal_message_is_marked_failed(run):
    out = await run("not json at all", attachments=[{"uid": "u1", "id": 1, "sourceable_type": "DfEngineUploadFiles"}])
    assert out.pushes[0][0] == "failed" and out.db.statements[0]["status_code"] == 502
    assert [type(r) for r in out.db.added].count(DfEngineChatReferences) == 1


@pytest.mark.asyncio
async def test_a_redelivered_message_is_skipped(monkeypatch):
    async def replayed(payload):
        return True

    monkeypatch.setattr(consumer, "replay_if_done", replayed)
    await consumer.handle_chat_assistant({})


@pytest.mark.asyncio
async def test_a_failed_yes_marks_the_user_bubble_failed_and_stores_the_error_reply(run):
    """The provider call raises: the user's message gets the failure status, an error reply is stored, a failed push goes out."""
    out = await run(consumer.ServiceError(), generate_prompt=True)
    assert out.pushes[0][0] == "failed"
    assert out.reply.status_code == 500 and out.reply.will_generate_prompt is False
    assert len(out.db.statements) == 1
    assert out.db.statements[0]["status_code"] == 500 and out.db.statements[0]["id_1"] == 5


@pytest.mark.asyncio
async def test_a_reply_with_files_always_names_them_in_its_text(run):
    """The model forgot the tags: they are appended, once per file, inside a written prompt's block."""
    files = [
        {"uid": "u7", "id": 7, "sourceable_type": "DfEngineUploadFiles"},
        {"uid": "u8", "id": 8, "sourceable_type": "DfEngineUploadFiles"},
        {"uid": "u7", "id": 7, "sourceable_type": "DfEngineUploadFiles"},
    ]
    out = await run(
        _reply(has_generation_prompt=True, content="```\nSCENE\n```"), generate_prompt=True, attachments=files
    )
    assert out.reply.content == "```\nSCENE\n<refer to u7> <refer to u8>\n```"


FILES = [
    {"uid": "u7", "id": 7, "sourceable_type": "DfEngineUploadFiles"},
    {"uid": "u8", "id": 8, "sourceable_type": "DfEngineUploadFiles"},
]


@pytest.mark.asyncio
async def test_only_the_missing_tags_are_added(run):
    out = await run(_reply(content="see <refer to u7> here"), attachments=FILES)
    assert out.reply.content == "see <refer to u7> here <refer to u8>"


@pytest.mark.asyncio
async def test_a_text_that_names_every_file_is_not_changed(run):
    out = await run(_reply(content="<refer to u7> and <refer to u8>"), attachments=FILES)
    assert out.reply.content == "<refer to u7> and <refer to u8>"


@pytest.mark.asyncio
async def test_the_error_reply_names_the_failed_messages_files_too(run):
    out = await run(consumer.ServiceError(), attachments=FILES)
    assert out.reply.content.endswith(" <refer to u7> <refer to u8>")


@pytest.mark.asyncio
async def test_a_reply_without_files_is_left_alone(run):
    out = await run(_reply(content="plain"))
    assert out.reply.content == "plain"


@pytest.mark.asyncio
async def test_a_provider_error_is_shown_as_openrouter_wrote_it(run):
    body = {
        "error": {"message": "Provider returned error", "metadata": {"raw": "video is not supported"}},
        "user_id": "x",
    }
    out = await run(consumer.ServiceError(context={"upstream_body": json.dumps(body)}))
    assert out.reply.content == "Provider returned error: video is not supported"


@pytest.mark.parametrize(
    "body, expected",
    [
        ({"error": {"message": "No credits"}}, "No credits"),
        ({"choices": [{"error": {"message": "Upstream died"}}]}, "Upstream died"),
        ('{"error": {"message": "From text"}}', "From text"),
        ({"error": {"message": "Failed", "metadata": {"raw": '{"message":"too big"}'}}}, "Failed: too big"),
        ({"error": {"message": "Failed", "metadata": {"raw": '{"error":{"message":"bad"}}'}}}, "Failed: bad"),
        ({"error": {"metadata": {"raw": "plain text"}}}, "plain text"),
        ("<html>Bad gateway</html>", None),
        ({"error": {"message": None}}, None),
        ({"error": {"message": "   "}}, None),
        ({"error": {"message": ""}}, None),
        ({"error": {"code": 400}}, None),
        ("", None),
        ({"choices": []}, None),
        (None, None),
    ],
)
def test_openrouter_error_reads_only_the_provider_text(body, expected):
    assert consumer.openrouter_error(body) == expected


@pytest.mark.asyncio
async def test_an_error_without_a_provider_body_keeps_the_generic_text(run):
    out = await run(consumer.ServiceError())
    assert out.reply.content == consumer.resolve_message("chat_assistant_failed", "en")


@pytest.mark.asyncio
async def test_a_200_with_an_error_body_stores_its_message(run, monkeypatch):
    monkeypatch.setattr(FakeResult, "json", lambda self: {"error": {"message": "Model overloaded"}})
    out = await run("unused")
    assert out.reply.content == "Model overloaded" and out.reply.status_code == 502


THREE = [{"uid": f"u{i}", "id": i, "sourceable_type": "DfEngineUploadFiles"} for i in (1, 2, 3)]
TAGS = "<refer to u1> <refer to u2> <refer to u3>"


@pytest.mark.parametrize(
    "content, in_prompt, expected",
    [
        ("here are bla bla", False, f"here are bla bla {TAGS}"),
        ("intro\n```\nSCENE\n```\nbye", True, f"intro\n```\nSCENE\n{TAGS}\n```\nbye"),
        ("```\nx\n```", False, f"```\nx\n```\n\n{TAGS}"),
        ("no fence", True, f"no fence {TAGS}"),
        # near misses are repaired in place, not appended again
        (
            "<refer to u1 and < Refer  To U2 > and <refer to u3>",
            False,
            "<refer to u1> and <refer to u2> and <refer to u3>",
        ),
        # u1 is not satisfied by the tag of a longer uid
        (
            "<refer to u10> <refer to u2> <refer to u3>",
            False,
            "<refer to u10> <refer to u2> <refer to u3> <refer to u1>",
        ),
    ],
)
def test_with_reference_tags(content, in_prompt, expected):
    assert consumer.with_reference_tags(content, THREE, in_prompt=in_prompt) == expected


def test_a_tag_outside_the_prompt_block_does_not_count():
    out = consumer.with_reference_tags("uses <refer to u1>\n```\nSCENE\n```", THREE[:1], in_prompt=True)
    assert out == "uses <refer to u1>\n```\nSCENE\n<refer to u1>\n```"


def _listed(*uids):
    return [{"uid": uid, "source": "upload", "url": "https://x/a.png"} for uid in uids]


@pytest.mark.asyncio
async def test_a_file_the_model_only_lists_gets_a_tag_and_a_reference_but_an_invented_one_does_not(run):
    out = await run(_reply(content="plain", attachments=_listed("u2", "made-up")), all_attachments=THREE)
    assert out.reply.content == "plain <refer to u2>"
    assert [type(r) for r in out.db.added].count(DfEngineChatReferences) == 1


@pytest.mark.asyncio
async def test_an_earlier_file_the_model_tags_gets_a_reference(run):
    out = await run(_reply(content="as in <refer to u3>"), attachments=THREE[:1], all_attachments=THREE)
    assert out.reply.content == "as in <refer to u3> <refer to u1>"
    assert [type(r) for r in out.db.added].count(DfEngineChatReferences) == 2


@pytest.mark.asyncio
async def test_the_files_of_a_replaced_prompt_are_ignored(run):
    out = await run(_reply(has_generation_prompt=True, attachments=_listed("u2")), all_attachments=THREE)
    assert "<refer to" not in out.reply.content


@pytest.mark.asyncio
async def test_a_normal_message_never_touches_the_waiting_flags(run):
    out = await run(_reply(will_generate_prompt=True))
    assert out.db.statements == []


def test_a_written_prompt_is_not_forced_to_use_every_file():
    assert "use only the files I asked" in GENERATE_PROMPT_INSTRUCTION


@pytest.mark.asyncio
async def test_a_failed_message_is_announced_again_so_the_client_reloads_it(run, monkeypatch):
    insertions = []
    monkeypatch.setattr(consumer, "send_chat_insertion", lambda *args: insertions.append(args))
    await run(_reply(), chat_uid="c-uid")
    assert insertions == []
    await run("not json at all", chat_uid="c-uid")
    assert insertions == [("success", "s-uid", "c-uid")]
