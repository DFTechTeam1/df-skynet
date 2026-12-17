from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import uuid4
from sqlmodel import Column, Field, Relationship, SQLModel
from sqlalchemy import CHAR, DECIMAL, JSON, Boolean, DateTime, ForeignKey, String, false, text
from sqlalchemy.dialects.mysql import BIGINT, SMALLINT
from utils import local_time


class DfEngineChatSessions(SQLModel, table=True):
    __tablename__ = "df_engine_chat_sessions"  # type: ignore

    id: int = Field(default=None, sa_column=Column(BIGINT(unsigned=True), primary_key=True, autoincrement=True))
    created_at: datetime = Field(default_factory=local_time, sa_column=Column(DateTime, nullable=False))
    updated_at: datetime = Field(default_factory=local_time, sa_column=Column(DateTime, nullable=False))
    archieved_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    uid: str = Field(default_factory=lambda: str(uuid4()), sa_column=Column(CHAR(36), nullable=False, unique=True))
    topic: str = Field(sa_column=Column(String(255), nullable=False))
    menu_id: int = Field(sa_column=Column(BIGINT(unsigned=True), ForeignKey("df_engine_menus.id"), nullable=False))
    project_id: int = Field(sa_column=Column(BIGINT(unsigned=True), ForeignKey("projects.id"), nullable=False))
    created_by: int = Field(sa_column=Column(BIGINT(unsigned=True), ForeignKey("users.id"), nullable=False))
    total_cost: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(12, 6), nullable=False, server_default="0")
    )
    latest_counted_row: Optional[int] = Field(default=None, sa_column=Column(BIGINT(unsigned=True), nullable=True))
    params: dict[str, Any] = Field(
        default_factory=dict, sa_column=Column(JSON, nullable=False, server_default=text("(JSON_OBJECT())"))
    )
    is_compacting: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    is_dead: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    compacting_started_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    compact_fail_count: int = Field(
        default=0, sa_column=Column(SMALLINT(unsigned=True), nullable=False, server_default="0")
    )
    compact_next_attempt_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))

    chat_assistants: list["DfEngineChatAssistants"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"order_by": "DfEngineChatAssistants.id"}, back_populates="chat_sessions"
    )
