import sys
import asyncio
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))
from apps.secret import DB_ASYNC_URL, TARGET_CHAT_ASSISTANT_EMAILS
from log import logging
from services.chat_report import ChatReportService, build_report, send_report_email
from services.mysql import engine, make_session
from utils import local_time


async def run() -> None:
    now = local_time()
    year, month = (now.year - 1, 12) if now.month == 1 else (now.year, now.month - 1)
    if len(sys.argv) == 3:
        year, month = int(sys.argv[1]), int(sys.argv[2])
    async with make_session(DB_ASYNC_URL)() as db:
        service = ChatReportService(db)
        data = await service.collect(year, month)
        mail = await service.mail_settings()
    await engine(DB_ASYNC_URL).dispose()  # close the pool before the loop ends
    if not data["sessions"]:
        logging.info(f"chat report {year}-{month:02d}: no data, nothing sent")
    elif not (mail and TARGET_CHAT_ASSISTANT_EMAILS):
        logging.error("chat report not sent: mail settings or TARGET_CHAT_ASSISTANT_EMAILS missing")
    else:
        send_report_email(
            year,
            month,
            TARGET_CHAT_ASSISTANT_EMAILS,
            mail,
            *build_report(year, month, data),
        )


if __name__ == "__main__":
    asyncio.run(run())
