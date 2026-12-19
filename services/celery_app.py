from celery import Celery
from celery.schedules import crontab
from apps.secret import CELERY_BROKER_URL, CELERY_RESULT_BACKEND


# Task names. Use these in `@celery_app.task(name=...)` so routing and beat can't drift from the decorators.
IMAGE_GENERATION = "df_engine.image_generation"
VIDEO_GENERATION = "df_engine.video_generation"
UDIN_UPLOADER = "df_engine.udin_uploader"
UDIN_SWEEP = "df_engine.udin_sweep"
THUMBNAIL = "df_engine.thumbnail"
GENERATION_REAPER = "df_engine.generation_reaper"
CHAT_REAPER = "df_engine.chat_reaper"
COMPACT_REAPER = "df_engine.compact_reaper"
TOKEN_HEARTBEAT = "df_engine.token_heartbeat"
SEARCH_UPSERT = "df_engine.search_upsert"
SEARCH_DELETE = "df_engine.search_delete"
SEARCH_BACKFILL = "df_engine.search_backfill"
TEMP_COMPRESSED_SWEEP = "df_engine.temp_compressed_sweep"

TASK_ROUTES = {
    IMAGE_GENERATION: {"queue": "image_generation"},
    VIDEO_GENERATION: {"queue": "video_generation"},
    UDIN_UPLOADER: {"queue": "udin_uploads"},
    UDIN_SWEEP: {"queue": "udin_uploads"},
    THUMBNAIL: {"queue": "thumbnail"},
    GENERATION_REAPER: {"queue": "udin_uploads"},
    CHAT_REAPER: {"queue": "udin_uploads"},
    COMPACT_REAPER: {"queue": "udin_uploads"},
    TOKEN_HEARTBEAT: {"queue": "udin_uploads"},
    SEARCH_UPSERT: {"queue": "search_sync"},
    SEARCH_DELETE: {"queue": "search_sync"},
    SEARCH_BACKFILL: {"queue": "search_sync"},
    TEMP_COMPRESSED_SWEEP: {"queue": "udin_uploads"},
}

BEAT_SCHEDULE = {
    "udin-sweep-every-5-minutes": {"task": UDIN_SWEEP, "schedule": 300.0},
    "generation-reaper-every-5-minutes": {"task": GENERATION_REAPER, "schedule": 300.0},
    "chat-reaper-every-5-minutes": {"task": CHAT_REAPER, "schedule": 300.0},
    "compact-reaper-every-30-seconds": {"task": COMPACT_REAPER, "schedule": 30.0},
    "token-heartbeat-every-30-minutes": {"task": TOKEN_HEARTBEAT, "schedule": 1800.0},
    "search-backfill-hourly": {"task": SEARCH_BACKFILL, "schedule": 3600.0},
    "temp-compressed-sweep-monday-midnight": {
        "task": TEMP_COMPRESSED_SWEEP,
        "schedule": crontab(hour=0, minute=0, day_of_week=1),
    },
}

celery_app = Celery(
    "df_engine",
    broker=CELERY_BROKER_URL,
    backend=CELERY_RESULT_BACKEND,
    include=[
        "services.tasks.image_generation",
        "services.tasks.video_generation",
        "services.tasks.udin_uploader",
        "services.tasks.udin_sweep",
        "services.tasks.generation_reaper",
        "services.tasks.chat_reaper",
        "services.tasks.compact_reaper",
        "services.tasks.token_heartbeat",
        "services.tasks.search_sync",
        "services.tasks.thumbnail",
        "services.tasks.temp_compressed_sweep",
    ],
)

celery_app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    broker_transport_options={"visibility_timeout": 600},
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="Asia/Jakarta",
    enable_utc=True,
    task_routes=TASK_ROUTES,
    beat_schedule=BEAT_SCHEDULE,
)
