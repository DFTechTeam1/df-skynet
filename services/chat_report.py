import calendar
import smtplib
from collections import defaultdict
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr
from io import BytesIO
from typing import Any
from jinja2 import Environment, FileSystemLoader, select_autoescape
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import case, column, func, select, table
from sqlalchemy.ext.asyncio import AsyncSession
from schemas.payload.feature_management import FeatureTypes
from log import logging
from utils import get_project_root, local_time
from static.variables.chat_assistant import PARAMS_INSTRUCTION, PREVIOUS_SUMMARY_PREFIX
from services.mysql.model import (
    DfEngineBubbleCompacts,
    DfEngineChatAssistants,
    DfEngineChatSessions,
    DfEngineFeaturePromptMappings,
    DfEngineFeatures,
    DfEngineModelOptions,
    DfEnginePromptTemplates,
    Employees,
    Projects,
    Users,
)

# The mail credentials live in the ERP `settings` table (key/value rows), the receivers in the env
MAIL_KEYS = ("email_host", "email_port", "username", "password", "sender_email", "sender_name")
SETTINGS = table("settings", column("key"), column("value"))
ROLES = table("roles", column("id"), column("name"))
MODEL_ROLES = table("model_has_roles", column("role_id"), column("model_id"))
CHAT_REPORT_SUBJECT = "Dfactory AI Chat Assistant - Monthly Usage & Cost Report ({month_name} {year})"
CHAT_REPORT_FILENAME = "chat-assistant-report-{year}-{month:02d}.xlsx"
EXCEL_CELL_MAX_CHARS = 32000
TOP_PROJECTS = 5
_env = Environment(
    loader=FileSystemLoader(get_project_root() / "static" / "html"),
    autoescape=select_autoescape(["html"]),
)

CHAT = DfEngineChatAssistants
SESSION = DfEngineChatSessions
COMPACT = DfEngineBubbleCompacts


def month_range(year: int, month: int) -> tuple[datetime, datetime]:
    return datetime(year, month, 1), datetime(year + month // 12, month % 12 + 1, 1)


def cell(value: Any) -> Any:
    """Excel cells hold at most 32,767 characters; longer text is cut."""
    return value[:EXCEL_CELL_MAX_CHARS] if isinstance(value, str) else value


class ChatReportService:
    """Collects the chat assistants of one month, grouped per project and per person, with the active templates."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def mail_settings(self) -> dict[str, str]:
        """The mail credentials from the `settings` table; empty when any of them is missing."""
        rows = (
            await self.db.execute(select(SETTINGS.c.key, SETTINGS.c.value).where(SETTINGS.c.key.in_(MAIL_KEYS)))
        ).all()
        found = {k: v for k, v in rows if v}
        return found if all(k in found for k in MAIL_KEYS) else {}

    async def collect(self, year: int, month: int) -> dict[str, Any]:
        """Every chat with a message sent in the month: what was spent and answered in that month, even when the chat
        was started earlier. Also the active prompt templates."""
        start, end = month_range(year, month)
        person = func.coalesce(Employees.nickname, Employees.name, Users.username, Users.email)
        root_user_ids = (
            select(MODEL_ROLES.c.model_id)
            .join(ROLES, ROLES.c.id == MODEL_ROLES.c.role_id)
            .where(ROLES.c.name == "root")
        )
        in_month = (CHAT.sent_at >= start, CHAT.sent_at < end)  # type: ignore
        # ponytail: compacts have no date column, so every compact of the session counts, not just this month's
        compact_cost = (
            select(func.coalesce(func.sum(COMPACT.cost), 0))
            .where(COMPACT.session_id == SESSION.id)  # type: ignore
            .scalar_subquery()
        )
        not_system = case((CHAT.role != "system", 1), else_=0)
        sessions = (
            (
                await self.db.execute(
                    select(
                        SESSION.id,
                        SESSION.topic,
                        SESSION.created_at,
                        Projects.name.label("project"),  # type: ignore
                        person.label("person"),
                        func.sum(not_system).label("messages"),
                        (func.sum(CHAT.cost) + compact_cost).label("cost"),
                        func.sum(case((CHAT.has_generation_prompt.is_(True), 1), else_=0)).label("prompts"),
                    )
                    .join(CHAT, CHAT.session_id == SESSION.id)
                    .join(Projects, Projects.id == SESSION.project_id)
                    .join(Users, Users.id == SESSION.created_by)
                    .join(Employees, Employees.id == Users.employee_id)  # users that aren't employees are left out
                    .where(*in_month, Users.id.not_in(root_user_ids))
                    .group_by(SESSION.id, Projects.name, person)
                    .order_by(Projects.name, person, SESSION.created_at)
                )
            )
            .mappings()
            .all()
        )
        if not sessions:
            return {"sessions": [], "templates": [], "system": {}, "messages": []}

        ids = [s["id"] for s in sessions]
        # The templates the chats are answered with: the worker reads the active ones on every message
        T = DfEnginePromptTemplates
        templates = (
            (
                await self.db.execute(
                    select(T.name, T.prompt, T.created_at, T.updated_at, DfEngineFeatures.type.label("feature"))  # type: ignore
                    .join(DfEngineFeaturePromptMappings, DfEngineFeaturePromptMappings.template_id == T.id)  # type: ignore
                    .join(DfEngineFeatures, DfEngineFeatures.id == DfEngineFeaturePromptMappings.feature_id)  # type: ignore
                    .where(
                        DfEngineFeatures.type.in_([FeatureTypes.chat_assistant, FeatureTypes.enhance_prompt]),  # type: ignore
                        DfEngineFeatures.is_active.is_(True),  # type: ignore
                        T.is_active.is_(True),  # type: ignore
                    )
                    .order_by(DfEngineFeatures.type, DfEngineFeaturePromptMappings.id)
                )
            )
            .mappings()
            .all()
        )
        # The system rows saved with each chat: the instruction first, then the prompt templates it was given
        system: dict[int, list[str]] = defaultdict(list)
        for sid, text in (
            await self.db.execute(
                select(CHAT.session_id, CHAT.content)
                .where(
                    CHAT.session_id.in_(ids),  # type: ignore
                    CHAT.role == "system",
                    ~CHAT.content.startswith(PARAMS_START, autoescape=True),  # type: ignore
                    ~CHAT.content.startswith(PREVIOUS_SUMMARY_PREFIX, autoescape=True),  # type: ignore
                )
                .order_by(CHAT.id)
            )
        ).all():
            system[sid].append(text)
        messages = (
            (
                await self.db.execute(
                    select(
                        CHAT.session_id, CHAT.role, CHAT.content, CHAT.sent_at, DfEngineModelOptions.name.label("model")
                    )  # type: ignore
                    .outerjoin(DfEngineModelOptions, DfEngineModelOptions.id == CHAT.model_id)  # type: ignore
                    .where(CHAT.session_id.in_(ids), CHAT.role.in_(["user", "assistant"]), *in_month)  # type: ignore
                    .order_by(CHAT.session_id, CHAT.id)
                )
            )
            .mappings()
            .all()
        )
        return {
            "sessions": [dict(s) for s in sessions],
            "templates": [dict(t) for t in templates],
            "system": dict(system),
            "messages": [dict(m) for m in messages],
        }


def num(value: Any) -> float:
    return float(value or 0)


def summarize(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per project x person, in the order of `sessions`."""
    rows: dict[tuple[str, str], dict[str, Any]] = {}
    for s in sessions:
        r = rows.setdefault(
            (s["project"], s["person"]),
            {"project": s["project"], "person": s["person"], "sessions": 0, "messages": 0, "prompts": 0, "cost": 0.0},
        )
        r["sessions"] += 1
        for k in ("messages", "prompts"):
            r[k] += int(num(s[k]))
        r["cost"] += num(s["cost"])
    return list(rows.values())


PARAMS_START = PARAMS_INSTRUCTION.strip().split("\n")[0]


def session_prompts(data: dict[str, Any]) -> dict[int, str]:
    """Per chat, the prompt templates it was given: its system rows after the first one (the chat assistant
    instruction, which can change), each text once. `collect` already left out the params and summary rows."""
    out = {}
    for s in data["sessions"]:
        out[s["id"]] = "\n\n---\n\n".join(dict.fromkeys(data["system"].get(s["id"], [])[1:]))
    return out


def sheet_name(name: str, taken: set[str]) -> str:
    """Excel sheet names: at most 31 characters, none of []:*?/\\, and unique."""
    base = "".join("-" if c in "[]:*?/\\" else c for c in name)[:28] or "Template"
    out, n = base, 2
    while out.lower() in taken:
        out, n = f"{base} {n}", n + 1
    taken.add(out.lower())
    return out


HEAD_FILL = PatternFill("solid", fgColor="1E3A5F")
BAND_FILL = PatternFill("solid", fgColor="F1F5F9")
MONEY, INT, PCT, DATE = '"$"#,##0.0000', "#,##0", "0.0%", "yyyy-mm-dd hh:mm"


def write_table(
    ws: Any,
    top: int,
    header: list[str],
    rows: list[list[Any]],
    formats: dict[int, str],
    widths: list[int],
    wrap: set[int] = frozenset(),
) -> None:  # type: ignore
    """A styled table starting at row `top`: dark header, banded rows, number formats per column index (0-based)."""
    for i, h in enumerate(header, 1):
        c = ws.cell(row=top, column=i, value=h)
        c.font, c.fill = Font(bold=True, color="FFFFFF"), HEAD_FILL
        c.alignment = Alignment(vertical="center", wrap_text=True)
    for r, row in enumerate(rows, top + 1):
        for i, v in enumerate(row):
            c = ws.cell(row=r, column=i + 1, value=cell(v))
            c.alignment = Alignment(vertical="top", wrap_text=i in wrap)
            if i in formats:
                c.number_format = formats[i]
            if (r - top) % 2 == 0:
                c.fill = BAND_FILL
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.auto_filter.ref = f"A{top}:{get_column_letter(len(header))}{top + max(len(rows), 1)}"
    ws.freeze_panes = ws.cell(row=top + 1, column=1)


def build_workbook(year: int, month: int, data: dict[str, Any]) -> bytes:
    sessions = data["sessions"]
    rows = summarize(sessions)
    prompts = session_prompts(data)
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"  # type: ignore
    ws.sheet_view.showGridLines = False  # type: ignore
    ws["A1"] = f"Chat Assistant Report - {calendar.month_name[month]} {year}"
    ws["A1"].font = Font(size=16, bold=True, color="1E3A5F")
    ws["A2"] = (
        f"Activity from {year}-{month:02d}-01 to {month_range(year, month)[1] - timedelta(days=1):%Y-%m-%d} - generated {local_time():%Y-%m-%d %H:%M}"
    )
    ws["A2"].font = Font(italic=True, color="64748B")
    kpis = [
        ("Projects", len({r["project"] for r in rows}), INT),
        ("People", len({r["person"] for r in rows}), INT),
        ("Sessions", sum(r["sessions"] for r in rows), INT),
        ("Messages", sum(r["messages"] for r in rows), INT),
        ("Prompts generated", sum(r["prompts"] for r in rows), INT),
        ("Cost (USD)", sum(r["cost"] for r in rows), MONEY),
    ]
    for i, (label, value, fmt) in enumerate(kpis, 1):
        head = ws.cell(row=4, column=i, value=label)
        head.font, head.fill = Font(bold=True, color="FFFFFF"), HEAD_FILL
        head.alignment = Alignment(wrap_text=True, vertical="center")
        c = ws.cell(row=5, column=i, value=value)
        c.font, c.number_format = Font(bold=True, size=12), fmt
        c.alignment = Alignment(horizontal="left")
    write_table(
        ws,
        8,
        ["Project", "Person", "Sessions", "Messages", "Prompts generated", "Cost (USD)"],
        [[r["project"], r["person"], r["sessions"], r["messages"], r["prompts"], r["cost"]] for r in rows],
        {2: INT, 3: INT, 4: INT, 5: MONEY},
        [32, 30, 14, 14, 18, 16],
    )
    ws.freeze_panes = None
    total = 9 + len(rows)
    ws.cell(row=total, column=1, value="Total").font = Font(bold=True)
    for col in range(3, 7):
        letter = get_column_letter(col)
        c = ws.cell(row=total, column=col, value=f"=SUM({letter}9:{letter}{total - 1})")
        c.font, c.number_format = Font(bold=True), MONEY if col == 6 else INT

    write_table(
        wb.create_sheet("Prompt Templates"),
        1,
        ["Feature", "Prompt template", "Prompt"],
        [[t["feature"], t["name"], t["prompt"]] for t in data["templates"]],
        {},
        [20, 32, 110],
        wrap={2},
    )
    write_table(
        wb.create_sheet("Sessions"),
        1,
        ["Project", "Person", "Topic", "Created", "Prompt templates used"],
        [[s["project"], s["person"], s["topic"], s["created_at"], prompts[s["id"]]] for s in sessions],
        {3: DATE},
        [28, 26, 36, 17, 110],
        wrap={4},
    )
    # One sheet per person: their chats, each with its user and assistant messages
    taken = {"summary", "prompt templates", "sessions"}
    messages: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for m in data["messages"]:
        messages[m["session_id"]].append(m)
    people: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for s in sessions:
        people[s["person"]].append(s)
    for person, chats in people.items():
        wp = wb.create_sheet(sheet_name(person, taken))
        wp["A1"] = person
        wp["A1"].font = Font(bold=True, size=14, color="1E3A5F")
        for i, h in enumerate(["Role", "Message", "Sent", "Model"], 1):
            c = wp.cell(row=3, column=i, value=h)
            c.font, c.fill = Font(bold=True, color="FFFFFF"), HEAD_FILL
        row = 4
        for s in chats:
            c = wp.cell(row=row, column=1, value=f"{s['project']} - {s['topic']} ({s['created_at']:%Y-%m-%d})")
            for col in range(1, 5):
                wp.cell(row=row, column=col).fill = BAND_FILL
            c.font = Font(bold=True)
            row += 1
            for m in messages[s["id"]]:
                wp.cell(row=row, column=1, value=m["role"].capitalize())
                wp.cell(row=row, column=2, value=cell(m["content"])).alignment = Alignment(
                    wrap_text=True, vertical="top"
                )
                wp.cell(row=row, column=3, value=m["sent_at"]).number_format = DATE
                wp.cell(row=row, column=4, value=m.get("model"))  # user rows have no model
                wp.cell(row=row, column=1).alignment = Alignment(vertical="top")
                row += 1
        for letter, w in (("A", 14), ("B", 110), ("C", 17), ("D", 30)):
            wp.column_dimensions[letter].width = w
        wp.freeze_panes = "A4"
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def build_html(year: int, month: int, rows: list[dict[str, Any]], templates: list[dict[str, Any]]) -> str:
    """Renders chat_report.html. `rows` are the project x person rows of `services.chat_report.summarize`, `templates`
    the active templates (`data["templates"]`)."""
    projects: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"sessions": 0, "messages": 0, "prompts": 0, "cost": 0.0, "people": []}
    )
    for r in rows:
        p = projects[r["project"]]
        p["people"].append(r)
        for k in ("sessions", "messages", "prompts", "cost"):
            p[k] += r[k]
    edited = [
        t
        for t in templates
        if any(d and (d.year, d.month) == (year, month) for d in (t["created_at"], t["updated_at"]))
    ]
    kpis = [
        ("Projects", len(projects)),
        ("People", len({r["person"] for r in rows})),
        ("Sessions", sum(r["sessions"] for r in rows)),
        ("Messages", f"{sum(r['messages'] for r in rows):,}"),
        ("Prompts generated", sum(r["prompts"] for r in rows)),
        ("Cost (USD)", f"${sum(r['cost'] for r in rows):,.2f}"),
        ("Avg cost / session", f"${(sum(r['cost'] for r in rows) / max(sum(r['sessions'] for r in rows), 1)):,.3f}"),
        ("Templates edited", len(edited)),
    ]
    # The rest of the projects is one line
    ranked = sorted(projects.items(), key=lambda kv: kv[1]["cost"], reverse=True)
    other = ranked[TOP_PROJECTS:]
    return _env.get_template("chat_report.html").render(
        period=f"{calendar.month_name[month]} {year}",
        kpis=[{"label": k, "value": v} for k, v in kpis],
        projects=[{"name": n, **p} for n, p in ranked[:TOP_PROJECTS]],
        other={
            "count": len(other),
            **{k: sum(p[k] for _, p in other) for k in ("sessions", "messages", "prompts", "cost")},
        }
        if other
        else None,
        templates=[{**t, "changed": t in edited} for t in templates],
    )


def build_report(year: int, month: int, data: dict[str, Any]) -> tuple[str, bytes]:
    """The HTML body and the Excel file of one month."""
    return build_html(year, month, summarize(data["sessions"]), data["templates"]), build_workbook(year, month, data)


def send_report_email(
    year: int, month: int, recipients: list[str], mail: dict[str, str], html: str, xlsx: bytes
) -> bool:
    """Runs as a background task: a failure is logged, never raised; the result says whether it was sent.
    `mail` is `ChatReportService.mail_settings`."""
    try:
        msg = EmailMessage()
        msg["Subject"] = CHAT_REPORT_SUBJECT.format(year=year, month_name=calendar.month_name[month])
        msg["From"] = formataddr((mail["sender_name"], mail["sender_email"]))
        msg["To"] = ", ".join(recipients)
        msg.set_content("Your email client does not show HTML. The report is attached.")
        msg.add_alternative(html, subtype="html")
        msg.add_attachment(
            xlsx,
            maintype="application",
            subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            filename=CHAT_REPORT_FILENAME.format(year=year, month=month),
        )
        port = int(mail["email_port"])
        # ponytail: 465 = implicit TLS, anything else is STARTTLS
        if port == 465:
            smtp = smtplib.SMTP_SSL(mail["email_host"], port, timeout=30)
        else:
            smtp = smtplib.SMTP(mail["email_host"], port, timeout=30)
        with smtp:
            if port != 465:
                smtp.starttls()
            smtp.login(mail["username"], mail["password"])
            smtp.send_message(msg)
        logging.info(f"chat report sent {year}-{month:02d} to {len(recipients)} recipient(s)")
        return True
    except Exception:
        logging.exception(f"chat report email failed {year}-{month:02d}")
        return False
