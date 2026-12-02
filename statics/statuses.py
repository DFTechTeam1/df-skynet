"""Status codes shared by many endpoints. Defined next to their models; import them from here."""

from services.mysql.model.entertainment_task_songs import (
    SONG_STATUS_ACTIVE,
    SONG_STATUS_COMPLETED,
    SONG_STATUS_ON_FIRST_REVIEW,
    SONG_STATUS_ON_LAST_REVIEW,
    SONG_STATUS_ON_PROGRESS,
    SONG_STATUS_REVISE,
)
from services.mysql.model.project_tasks import TASK_STATUS_COMPLETED, TASK_STATUS_ONGOING
from services.mysql.model.projects import PROJECT_STATUS_ONGOING

__all__ = [
    "PROJECT_STATUS_ONGOING",
    "TASK_STATUS_ONGOING",
    "TASK_STATUS_COMPLETED",
    "SONG_STATUS_ACTIVE",
    "SONG_STATUS_ON_PROGRESS",
    "SONG_STATUS_REVISE",
    "SONG_STATUS_ON_FIRST_REVIEW",
    "SONG_STATUS_ON_LAST_REVIEW",
    "SONG_STATUS_COMPLETED",
]
