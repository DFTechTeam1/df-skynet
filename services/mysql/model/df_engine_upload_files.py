from datetime import datetime
from enum import StrEnum, auto
from typing import Optional
from uuid import uuid4
from sqlmodel import Column, Field, Relationship, SQLModel
from sqlalchemy import BigInteger, CHAR, DateTime, Enum, ForeignKey, String, Text
from sqlalchemy.dialects.mysql import BIGINT
from utils import local_time


class UploadFileTypes(StrEnum):
    video = auto()
    image = auto()
    folder = auto()
    audio = auto()


UPLOAD_TYPE_ICON_COLOR: dict[str, dict[str, str]] = {
    UploadFileTypes.image: {"icon": "mdi-image", "color": "blue"},
    UploadFileTypes.video: {"icon": "mdi-video", "color": "purple"},
    UploadFileTypes.folder: {"icon": "mdi-folder", "color": "amber"},
    UploadFileTypes.audio: {"icon": "mdi-music", "color": "pink"},
}

# `upload/<folder>` -> the type its files are flagged with. Add a new kind (e.g. documents) here + a migration.
UPLOAD_FOLDER_TYPES: dict[str, UploadFileTypes] = {
    "images": UploadFileTypes.image,
    "videos": UploadFileTypes.video,
    "others": UploadFileTypes.audio,
}


class DfEngineUploadFiles(SQLModel, table=True):
    __tablename__ = "df_engine_upload_files"  # type: ignore

    id: int = Field(default=None, sa_column=Column(BIGINT(unsigned=True), primary_key=True, autoincrement=True))
    created_at: datetime = Field(default_factory=local_time, sa_column=Column(DateTime, nullable=False))
    updated_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    indexed_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    uid: str = Field(default_factory=lambda: str(uuid4()), sa_column=Column(CHAR(36), nullable=False, unique=True))
    name: str = Field(sa_column=Column(String(255), nullable=False))
    type: UploadFileTypes = Field(
        default=UploadFileTypes.image, sa_column=Column(Enum(UploadFileTypes), nullable=False)
    )
    path: str = Field(sa_column=Column(Text, nullable=False))
    md5: Optional[str] = Field(default=None, sa_column=Column(String(255), nullable=True))
    size: int = Field(sa_column=Column(BigInteger, nullable=False))
    thumbnail: Optional[str] = Field(default=None, sa_column=Column(String(255), nullable=True))
    thumbnail_failed_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime, nullable=True))
    project_id: int = Field(sa_column=Column(BIGINT(unsigned=True), ForeignKey("projects.id"), nullable=False))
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
    created_by: Optional[int] = Field(
        default=None, sa_column=Column(BIGINT(unsigned=True), ForeignKey("users.id"), nullable=True)
    )
    updated_by: Optional[int] = Field(
        default=None, sa_column=Column(BIGINT(unsigned=True), ForeignKey("users.id"), nullable=True)
    )

    project: Optional["Projects"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineUploadFiles.project_id]"}
    )
    task: Optional["ProjectTasks"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineUploadFiles.task_id]"}
    )
    song: Optional["ProjectSongLists"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineUploadFiles.song_id]"}
    )
    created_by_user: Optional["Users"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineUploadFiles.created_by]"}
    )
    updated_by_user: Optional["Users"] = Relationship(  # type: ignore
        sa_relationship_kwargs={"foreign_keys": "[DfEngineUploadFiles.updated_by]"}
    )
