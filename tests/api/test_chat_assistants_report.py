from io import BytesIO
import pytest
from openpyxl import load_workbook
from services.chat_report import build_workbook
from tests.helpers import make_chat_session

URL = "/api/chat-assistants/reports/monthly"


@pytest.mark.asyncio
async def test_report_without_data_is_200_and_sends_nothing(authed_client, monkeypatch):
    sent = []
    monkeypatch.setattr("apps.controller.chat_assistants.send_report_email", lambda *a: sent.append(a))
    res = await authed_client.call("POST", URL, json={"year": 2001, "month": 1})
    assert res.status_code == 200 and res.json()["data"] == {"sent": False, "sessions": 0}
    assert sent == []


@pytest.mark.asyncio
async def test_report_with_data_is_200_and_queues_the_email(authed_client, chat_ctx, user_id, monkeypatch):
    sent = []
    monkeypatch.setattr("apps.controller.chat_assistants.send_report_email", lambda *a: sent.append(a))
    monkeypatch.setattr("apps.controller.chat_assistants.TARGET_CHAT_ASSISTANT_EMAILS", ["a@b.co"])

    async def mail_settings(self):
        return {"email_host": "h"}

    monkeypatch.setattr("services.chat_report.ChatReportService.mail_settings", mail_settings)
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi"), ("assistant", "yo")])
    res = await authed_client.call(
        "POST", URL, json={"year": session.created_at.year, "month": session.created_at.month}
    )
    data = res.json()["data"]
    assert res.status_code == 200 and data["sent"] is True and data["sessions"] >= 1
    assert len(sent) == 1 and sent[0][2] == ["a@b.co"]


@pytest.mark.asyncio
async def test_report_without_mail_config_is_200_and_sends_nothing(authed_client, chat_ctx, user_id, monkeypatch):
    sent = []
    monkeypatch.setattr("apps.controller.chat_assistants.send_report_email", lambda *a: sent.append(a))
    monkeypatch.setattr("apps.controller.chat_assistants.TARGET_CHAT_ASSISTANT_EMAILS", [])
    session, _ = make_chat_session(chat_ctx, user_id, [("user", "hi")])
    res = await authed_client.call(
        "POST", URL, json={"year": session.created_at.year, "month": session.created_at.month}
    )
    assert res.status_code == 200 and res.json()["data"]["sent"] is False and sent == []


@pytest.mark.asyncio
async def test_report_rejects_a_bad_month(authed_client):
    res = await authed_client.call("POST", URL, json={"year": 2026, "month": 13}, raise_for_status=False)
    assert res.status_code == 422


def test_workbook_lists_templates_sessions_and_a_sheet_per_person():
    from datetime import datetime
    from services.chat_report import build_report

    d = datetime(2026, 12, 10)
    base = {
        "uid": "u",
        "topic": "t",
        "created_at": d,
        "archieved_at": None,
        "is_dead": False,
        "project": "P",
        "menu": "m",
        "messages": 2,
        "prompts": 0,
        "cost": 1.0,
    }
    data = {
        "sessions": [{**base, "id": 1, "person": "Ann"}, {**base, "id": 2, "person": "Bob", "topic": "t2"}],
        "templates": [
            {
                "id": 1,
                "name": "New A",
                "prompt": "new text",
                "created_at": d,
                "updated_at": d,
                "feature": "chat_assistant",
            }
        ],
        "system": {1: ["instruction", "template one"], 2: ["instruction v2", "template one", "template two"]},
        "messages": [
            {"session_id": 1, "role": "user", "content": "hi", "sent_at": d},
            {"session_id": 1, "role": "assistant", "content": "x" * 40000, "sent_at": d},
        ],
    }
    html, xlsx = build_report(2026, 12, data)
    wb = load_workbook(BytesIO(xlsx))
    assert wb.sheetnames == ["Summary", "Prompt Templates", "Sessions", "Ann", "Bob"]
    assert [c.value for c in wb["Summary"][9]][:3] == ["P", "Ann", 1]
    assert [c.value for c in wb["Prompt Templates"][2]] == ["chat_assistant", "New A", "new text"]
    assert [c.value for c in wb["Sessions"][1]] == ["Project", "Person", "Topic", "Created", "Prompt templates used"]
    assert wb["Sessions"]["E2"].value == "template one"  # the instruction is not a template
    assert wb["Sessions"]["E3"].value == "template one\n\n---\n\ntemplate two"
    rows = [[c.value for c in r] for r in wb["Ann"].iter_rows(min_row=4)]
    assert rows[0][0].startswith("P - t") and [r[0] for r in rows[1:]] == ["User", "Assistant"]
    assert len(rows[2][1]) == 32000
    assert "NEW / EDITED" in html and "December 2026" in html and "max-width:620px" in html


def test_email_lists_only_the_five_costliest_projects():
    from services.chat_report import build_html

    rows = [
        {"project": f"Proj{i}", "person": "A", "sessions": 1, "messages": 2, "prompts": 0, "cost": float(i)}
        for i in range(8)
    ]
    html = build_html(2026, 12, rows, [])
    assert all(f"Proj{i}" in html for i in range(3, 8)) and not any(f"Proj{i}" in html for i in range(3))
    assert "Other projects (3)" in html
