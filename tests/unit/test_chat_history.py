from schemas.format.openrouter import Attachment, Message
from schemas.format.chat_assistants import build_history


def _ref(uid):
    return {"attachment": {"upload_file": {"uid": uid, "name": "n", "path": f"{uid}.png"}, "generation_result": None}}


def _row(role, content, status_code=200, refs=()):
    return {"role": role, "content": content, "status_code": status_code, "chat_references": [_ref(u) for u in refs]}


def test_system_first_then_turns_in_order():
    rows = [
        _row("system", "base"),
        _row("user", "hi A", refs=["A"]),
        _row("assistant", "reply 1"),
        _row("system", "params"),
        _row("user", "again"),
    ]
    out = build_history(rows)
    assert [m["role"] for m in out] == ["system", "system", "user", "assistant", "user"]
    assert out[0]["content"][0]["text"] == "base" and out[1]["content"][0]["text"] == "params"
    assert out[3]["content"] == [{"type": "text", "text": "reply 1"}]


def test_history_files_go_as_markers_only():
    rows = [_row("user", "look A", refs=["A"]), _row("assistant", "see", refs=["A", "B.mp4"])]
    out = build_history(rows)
    for message in out:
        assert all(p["type"] == "text" for p in message["content"])
        assert message["content"][1]["text"].startswith("[uid=A url=")
        assert message["content"][1]["text"].endswith("source=upload]")


def test_failed_reply_and_blocked_message_are_skipped():
    rows = [
        _row("user", "bad", status_code=400),
        _row("assistant", "refused", status_code=400),
        _row("user", "good"),
        _row("assistant", "ok"),
        _row("assistant", "failed", status_code=502),
    ]
    out = build_history(rows)
    assert [m["content"][0]["text"] for m in out] == ["good", "ok"]


def test_null_status_code_counts_as_ok():
    assert len(build_history([_row("user", "x", status_code=None)])) == 1


def test_videos_are_sent_as_video_url_and_images_as_image_url():
    files = [Attachment(uid=n, url=f"https://x/videos/{n}", source="upload") for n in ("a%20b.mp4", "c.MOV", "d.png")]
    parts = Message.build("user", "hi", files).to_payload()["content"]
    media = [p for p in parts if p["type"] != "text"]
    assert [p["type"] for p in media] == ["video_url", "video_url", "image_url"]
    assert media[0]["video_url"] == {"url": "https://x/videos/a%20b.mp4"}


def test_audio_is_sent_as_audio_url():
    files = [Attachment(uid=n, url=f"https://x/others/{n}", source="upload") for n in ("a.mp3", "b.png")]
    media = [p for p in Message.build("user", "hi", files).to_payload()["content"] if p["type"] != "text"]
    assert media == [
        {"type": "audio_url", "audio_url": {"url": "https://x/others/a.mp3"}},
        {"type": "image_url", "image_url": {"url": "https://x/others/b.png"}},
    ]


def test_unsupported_media_names_the_missing_modality():
    from schemas.format.openrouter import unsupported_media

    urls = ["https://x/a.mp3", "https://x/b.mp4", "https://x/c.png"]
    assert unsupported_media(urls, ["text", "image", "video"]) == "audio"
    assert unsupported_media(urls, ["text", "image", "audio"]) == "video"
    assert unsupported_media(urls, ["text", "image", "video", "audio"]) is None
    assert unsupported_media(urls, None) is None
