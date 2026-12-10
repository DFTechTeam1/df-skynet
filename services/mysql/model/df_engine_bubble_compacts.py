from decimal import Decimal
from typing import Any
from uuid import uuid4
from typing import Optional
from sqlmodel import Column, Field, Relationship, SQLModel
from sqlalchemy import CHAR, DECIMAL, ForeignKey, Index, and_, String, Text, event
from sqlalchemy.dialects.mysql import BIGINT, DOUBLE
from sqlalchemy.orm import foreign
from services.mysql.model.df_engine_api_key_snapshots import DfEngineApiKeySnapshots
from services.mysql.model.df_engine_api_keys import DfEngineApiKeys
from services.mysql import fill_exchange_rate
from services.token_estimate import completion_token_accuracy


class DfEngineBubbleCompacts(SQLModel, table=True):
    """The summary row that replaces the chat rows up to `latest_row_id` (role is always system)."""

    __tablename__ = "df_engine_bubble_compacts"  # type: ignore
    __table_args__ = (Index("idx_bubble_compacts_apikeyable", "apikeyable_type", "apikeyable_id"),)

    id: int = Field(default=None, sa_column=Column(BIGINT(unsigned=True), primary_key=True, autoincrement=True))
    uid: str = Field(default_factory=lambda: str(uuid4()), sa_column=Column(CHAR(36), nullable=False, unique=True))
    session_id: int = Field(sa_column=Column(BIGINT(unsigned=True), nullable=False))
    role: str = Field(default="system", sa_column=Column(String(255), nullable=False))
    content: str = Field(sa_column=Column(Text(length=4294967295), nullable=False))
    type: str = Field(sa_column=Column(String(4), nullable=False))
    triggered_by: int = Field(sa_column=Column(BIGINT(unsigned=True), nullable=False))
    latest_row_id: int = Field(sa_column=Column(BIGINT(unsigned=True), nullable=False))
    apikeyable_id: int = Field(sa_column=Column(BIGINT(unsigned=True), nullable=False))
    apikeyable_type: str = Field(sa_column=Column(String(255), nullable=False))
    model_id: int = Field(
        sa_column=Column(BIGINT(unsigned=True), ForeignKey("df_engine_model_options.id"), nullable=False)
    )
    prompt_tokens: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    estimated_completion_token: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    actual_completion_token: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    accuracy_completion_token: float = Field(default=0, sa_column=Column(DOUBLE, nullable=False, server_default="0"))
    cost: Decimal = Field(default=Decimal("0"), sa_column=Column(DECIMAL(12, 6), nullable=False, server_default="0"))
    estimated_full_history_cost: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(12, 6), nullable=False, server_default="0")
    )
    exchange_rate: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(20, 8), nullable=False, server_default="0")
    )

    duration_ms: Decimal = Field(
        default=Decimal("0"), sa_column=Column(DECIMAL(12, 6), nullable=False, server_default="0")
    )

    model_option: Optional["DfEngineModelOptions"] = Relationship()  # type: ignore
    api_key: Optional["DfEngineApiKeys"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": lambda: and_(  # type: ignore
                foreign(DfEngineBubbleCompacts.apikeyable_id) == DfEngineApiKeys.id,  # type: ignore
                DfEngineBubbleCompacts.apikeyable_type == DfEngineApiKeys.__name__,  # type: ignore
            ),
            "viewonly": True,
            "uselist": False,
        }
    )
    api_key_snapshot: Optional["DfEngineApiKeySnapshots"] = Relationship(
        sa_relationship_kwargs={
            "primaryjoin": lambda: and_(  # type: ignore
                foreign(DfEngineBubbleCompacts.apikeyable_id) == DfEngineApiKeySnapshots.id,  # type: ignore
                DfEngineBubbleCompacts.apikeyable_type == DfEngineApiKeySnapshots.__name__,  # type: ignore
            ),
            "viewonly": True,
            "uselist": False,
        }
    )

    @property
    def apikeyable(self) -> Optional[Any]:
        """The resolved `api_key`/`api_key_snapshot`, whichever `apikeyable_type` points at.
        Requires that relationship to already be loaded (e.g. via `selectinload`)."""
        return self.api_key if self.apikeyable_type == DfEngineApiKeys.__name__ else self.api_key_snapshot


@event.listens_for(DfEngineBubbleCompacts, "before_insert")
@event.listens_for(DfEngineBubbleCompacts, "before_update")
def _set_derived_columns(mapper: Any, connection: Any, target: DfEngineBubbleCompacts) -> None:
    target.accuracy_completion_token = completion_token_accuracy(
        target.estimated_completion_token, target.actual_completion_token or 0
    )
    fill_exchange_rate(mapper, connection, target)
