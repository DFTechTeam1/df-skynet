from datetime import datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import uuid4
from sqlmodel import Column, Field, Relationship, SQLModel
from sqlalchemy import CHAR, DECIMAL, Boolean, DateTime, ForeignKey, Integer, String, Text, and_, event, false
from sqlalchemy.dialects.mysql import BIGINT, DOUBLE
from sqlalchemy.orm import foreign
from services.mysql.model.df_engine_api_key_snapshots import DfEngineApiKeySnapshots
from services.mysql.model.df_engine_api_keys import DfEngineApiKeys
from services.token_estimate import completion_token_accuracy, estimate_completion_token
from services.mysql import fill_exchange_rate
from utils import local_time


class DfEngineChatAssistants(SQLModel, table=True):
    __tablename__ = "df_engine_chat_assistants"  # type: ignore

    id: int = Field(default=None, sa_column=Column(BIGINT(unsigned=True), primary_key=True, autoincrement=True))
    uid: str = Field(default_factory=lambda: str(uuid4()), sa_column=Column(CHAR(36), nullable=False, unique=True))
    sent_at: datetime = Field(default_factory=local_time, sa_column=Column(DateTime, nullable=False))
    session_id: int = Field(
        sa_column=Column(BIGINT(unsigned=True), ForeignKey("df_engine_chat_sessions.id"), nullable=False)
    )
    content: str = Field(sa_column=Column(Text(length=4294967295), nullable=False))
    role: str = Field(sa_column=Column(String(255), nullable=False))  # system, assistant, user
    model_id: Optional[int] = Field(
        default=None,
        sa_column=Column(BIGINT(unsigned=True), ForeignKey("df_engine_model_options.id"), nullable=True),
    )
    status_code: Optional[int] = Field(default=200, sa_column=Column(Integer, nullable=True))
    total_tokens: int = Field(default=0, sa_column=Column(BIGINT(unsigned=True), nullable=False, server_default="0"))
    cached_tokens: int = Field(default=0, sa_column=Column(BIGINT(unsigned=True), nullable=False, server_default="0"))
    cost: Decimal = Field(default=Decimal("0"), sa_column=Column(DECIMAL(12, 6), nullable=False, server_default="0"))
    exchange_rate: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(20, 8), nullable=False, server_default="0")
    )
    has_generation_prompt: bool = Field(
        default=False, sa_column=Column(Boolean, nullable=False, server_default=false())
    )
    will_generate_prompt: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    created_by: Optional[int] = Field(
        default=None, sa_column=Column(BIGINT(unsigned=True), ForeignKey("users.id"), nullable=True)
    )
    apikeyable_id: Optional[int] = Field(default=None, sa_column=Column(BIGINT(unsigned=True), nullable=True))
    apikeyable_type: Optional[str] = Field(default=None, sa_column=Column(String(255), nullable=True))
    reply_to_id: Optional[int] = Field(
        default=None,
        sa_column=Column(BIGINT(unsigned=True), ForeignKey("df_engine_chat_assistants.id"), nullable=True, unique=True),
    )
    answer_started_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    prompt_tokens: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    estimated_completion_token: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    actual_completion_token: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    accuracy_completion_token: float = Field(
        default=0, sa_column=Column(DECIMAL(12, 6, asdecimal=False), nullable=False, server_default="0")
    )

    duration_ms: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(12, 6), nullable=False, server_default="0")
    )

    chat_sessions: Optional["DfEngineChatSessions"] = Relationship(back_populates="chat_assistants")  # type: ignore
    created_by_user: Optional["Users"] = Relationship()  # type: ignore
    chat_references: list["DfEngineChatReferences"] = Relationship()  # type: ignore
    model_option: Optional["DfEngineModelOptions"] = Relationship(back_populates="chat_assistants")  # type: ignore
    api_key: Optional["DfEngineApiKeys"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": lambda: and_(  # type: ignore
                foreign(DfEngineChatAssistants.apikeyable_id) == DfEngineApiKeys.id,  # type: ignore
                DfEngineChatAssistants.apikeyable_type == DfEngineApiKeys.__name__,  # type: ignore
            ),
            "viewonly": True,
            "uselist": False,
        }
    )
    api_key_snapshot: Optional["DfEngineApiKeySnapshots"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": lambda: and_(  # type: ignore
                foreign(DfEngineChatAssistants.apikeyable_id) == DfEngineApiKeySnapshots.id,  # type: ignore
                DfEngineChatAssistants.apikeyable_type == DfEngineApiKeySnapshots.__name__,  # type: ignore
            ),
            "viewonly": True,
            "uselist": False,
        }
    )

    def compute_estimated_completion_token(self) -> None:
        counted = self.role in ("user", "assistant")
        self.estimated_completion_token = estimate_completion_token(self.content or "") if counted else 0

    def sync_actual_completion_token(self) -> None:
        # Only the assistant has a real count (from the response usage); user/system rows count as their estimate
        if self.role != "assistant":
            self.actual_completion_token = self.estimated_completion_token

    def compute_accuracy_completion_token(self) -> None:
        self.accuracy_completion_token = completion_token_accuracy(
            self.estimated_completion_token, self.actual_completion_token or 0
        )

    def reset_prompt_tokens(self) -> None:
        if self.role in ("user", "system"):
            self.prompt_tokens = 0

    @property
    def apikeyable(self) -> Optional[Any]:
        return self.api_key if self.apikeyable_type == DfEngineApiKeys.__name__ else self.api_key_snapshot


@event.listens_for(DfEngineChatAssistants, "before_insert")
@event.listens_for(DfEngineChatAssistants, "before_update")
def _set_token_columns(_mapper: Any, _connection: Any, target: DfEngineChatAssistants) -> None:
    target.reset_prompt_tokens()
    target.compute_estimated_completion_token()
    target.sync_actual_completion_token()
    target.compute_accuracy_completion_token()


@event.listens_for(DfEngineChatAssistants, "before_insert")
@event.listens_for(DfEngineChatAssistants, "before_update")
def _set_exchange_rate(mapper: Any, connection: Any, target: DfEngineChatAssistants) -> None:
    fill_exchange_rate(mapper, connection, target)
