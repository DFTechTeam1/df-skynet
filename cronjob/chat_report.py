import os
import sys
import asyncio
import calendar
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))
from apps.secret import DB_ASYNC_URL, TARGET_CHAT_ASSISTANT_EMAILS
from log import logging
from services.chat_report import ChatReportService, build_report, send_report_email, summarize
from services.mysql import engine, make_session
from services.slack_message import send_slack_message
from utils import local_time


def count(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}".replace("persons", "people")


async def run() -> tuple[str, list[str]]:
    """Returns the Slack title and section blocks for how this run ended."""
    now = local_time()
    year, month = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    if len(sys.argv) == 3:
        year, month = int(sys.argv[1]), int(sys.argv[2])
    period = f"*Period:* {calendar.month_name[month]} {year}"
    async with make_session(DB_ASYNC_URL)() as db:
        service = ChatReportService(db)
        data = await service.collect(year, month)
        mail = await service.mail_settings()
    await engine(DB_ASYNC_URL).dispose()  # close the pool before the loop ends
    if not data["sessions"]:
        logging.info(f"chat report {year}-{month:02d}: no data, nothing sent")
        return "Chat report skipped", [period, "No chat activity that month, nothing sent."]
    if not (mail and TARGET_CHAT_ASSISTANT_EMAILS):
        logging.error("chat report not sent: mail settings or TARGET_CHAT_ASSISTANT_EMAILS missing")
        checks = (("mail settings", mail), ("TARGET_CHAT_ASSISTANT_EMAILS", TARGET_CHAT_ASSISTANT_EMAILS))
        missing = [name for name, value in checks if not value]
        return "Chat report not sent", [period, f"*Missing:* {', '.join(missing)}"]
    rows = summarize(data["sessions"])
    sessions, messages = sum(r["sessions"] for r in rows), sum(r["messages"] for r in rows)
    prompts, cost = sum(r["prompts"] for r in rows), sum(r["cost"] for r in rows)
    projects, people = len({r["project"] for r in rows}), len({r["person"] for r in rows})
    totals = "\n".join(
        (
            f"• {count(sessions, 'chat session')} in {count(projects, 'project')} by {count(people, 'person')}",
            f"• {count(messages, 'message')}, {count(prompts, 'prompt')} generated",
            f"• Cost: ${cost:,.2f}",
        )
    )
    sent = send_report_email(year, month, TARGET_CHAT_ASSISTANT_EMAILS, mail, *build_report(year, month, data))
    recipients = f"Sent to {count(len(TARGET_CHAT_ASSISTANT_EMAILS), 'recipient')}."
    if not sent:
        return "Chat report failed", [period, totals, "The email could not be sent, see the cron log."]
    return "Chat report sent", [period, totals, recipients]


def notify(title: str, sections: list[str]) -> None:
    send_slack_message(title, sections, [f"df-engine • cronjob chat_report • {os.getenv('ENV_TYPE', 'dev')}"])


if __name__ == "__main__":
    try:
        title, sections = asyncio.run(run())
    except Exception as error:
        notify("Chat report failed", [f"*Error:* {error!r}"])
        raise  # keep the traceback in the cron log
    notify(title, sections)
