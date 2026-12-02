from datetime import datetime
from typing import Optional
from uuid import uuid4
from sqlmodel import Column, Field, Relationship, SQLModel
from sqlalchemy import CHAR, DateTime, Enum, ForeignKey, String
from sqlalchemy.dialects.mysql import BIGINT, LONGTEXT
from enums.elements import ELEMENT_TYPE_ICON_COLOR, ElementTypes
from utils import local_time


class DfEngineElements(SQLModel, table=True):
    __tablename__ = "df_engine_elements"  # type: ignore

    id: int = Field(default=None, sa_column=Column(BIGINT(unsigned=True), primary_key=True, autoincrement=True))
    uid: str = Field(default_factory=lambda: str(uuid4()), sa_column=Column(CHAR(36), nullable=False, unique=True))
    created_at: datetime = Field(default_factory=local_time, sa_column=Column(DateTime, nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    type: ElementTypes = Field(sa_column=Column(Enum(ElementTypes, name="element_types"), nullable=False))
    name: str = Field(sa_column=Column(String(255), nullable=False))
    description: Optional[str] = Field(default=None, sa_column=Column(LONGTEXT, nullable=True))
    task_id: Optional[int] = Field(
        default=None,
        sa_column=Column(BIGINT(unsigned=True), ForeignKey("project_tasks.id", ondelete="SET NULL"), nullable=True),
    )
    song_id: Optional[int] = Field(
        default=None,
        sa_column=Column(
            BIGINT(unsigned=True), ForeignKey("project_song_lists.id", ondelete="SET NULL"), nullable=True
        ),
    )
    project_id: int = Field(sa_column=Column(BIGINT(unsigned=True), ForeignKey("projects.id"), nullable=False))
    created_by: Optional[int] = Field(
        default=None, sa_column=Column(BIGINT(unsigned=True), ForeignKey("users.id"), nullable=True)
    )
    updated_by: Optional[int] = Field(
        default=None, sa_column=Column(BIGINT(unsigned=True), ForeignKey("users.id"), nullable=True)
    )

    created_by_user: Optional["Users"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineElements.created_by]"}
    )
    updated_by_user: Optional["Users"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineElements.updated_by]"}
    )

    uploads: list["DfEngineElementUploads"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"order_by": "DfEngineElementUploads.id", "passive_deletes": True}
    )

    @property
    def map_icon_color(self) -> dict[str, str]:
        return ELEMENT_TYPE_ICON_COLOR[self.type]
