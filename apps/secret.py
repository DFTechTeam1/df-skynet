import os
import sys
from pathlib import Path
from urllib.parse import quote_plus

from dotenv import load_dotenv

sys.path.append(str(Path(__file__).resolve().parents[1]))
from utils import get_project_root

PROJECT_DIR = get_project_root()
DEFAULT_ENV_FILE = PROJECT_DIR / "env" / ".env.development"
env_file = Path(os.getenv("ENV_FILE", DEFAULT_ENV_FILE))

if not env_file.exists():
    raise FileNotFoundError(f"Environment file not found: {env_file}")

load_dotenv(dotenv_path=env_file, override=True)

DB_USERNAME = quote_plus(os.getenv("DB_USERNAME", ""))
DB_PASSWORD = quote_plus(os.getenv("DB_PASSWORD", ""))
DB_NAME = quote_plus(os.getenv("DB_NAME", ""))
DB_HOST = os.getenv("DB_HOST", "")
DB_PORT = os.getenv("DB_PORT", "")
DB_SYNC_URL = f"mysql+pymysql://{DB_USERNAME}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
DB_ASYNC_URL = f"mysql+aiomysql://{DB_USERNAME}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
JWT_PUBLIC_KEY = os.getenv("JWT_PUBLIC_KEY", "")
JWT_ISSUER = os.getenv("JWT_ISSUER", "")
JWT_AUDIENCE = os.getenv("JWT_AUDIENCE", "")
ERP_EMAIL = os.getenv("ERP_EMAIL", "")
ERP_PASSWORD = os.getenv("ERP_PASSWORD", "")
INTERNAL_SERVICE_SECRET = os.getenv("INTERNAL_SERVICE_SECRET", "")
LOGIN_URL = os.getenv("LOGIN_URL", "")
BASE_URL = os.getenv("BASE_URL", "")
CORS_ALLOWED_ORIGINS = [o.strip() for o in os.getenv("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip()]
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_MANAGEMENT_KEY = os.getenv("OPENROUTER_MANAGEMENT_KEY", "")
OPENROUTER_BASE_URL = os.getenv("OPENROUTER_BASE_URL", "")
UDIN_BASE_URL = os.getenv("UDIN_BASE_URL", "")
UDIN_API_KEY = os.getenv("UDIN_API_KEY", "")
REDIS_HOST = os.getenv("REDIS_HOST", "")
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))
REDIS_PASSWORD = os.getenv("REDIS_PASSWORD", "")
REDIS_PASSWORD_URL = quote_plus(REDIS_PASSWORD)
CELERY_BROKER_URL = f"redis://:{REDIS_PASSWORD_URL}@{REDIS_HOST}:{REDIS_PORT}/1"
CELERY_RESULT_BACKEND = f"redis://:{REDIS_PASSWORD_URL}@{REDIS_HOST}:{REDIS_PORT}/2"
RABBITMQ_HOST = os.getenv("RABBITMQ_HOST", "localhost")
RABBITMQ_PORT = int(os.getenv("RABBITMQ_PORT", "5672"))
RABBITMQ_USER = os.getenv("RABBITMQ_USER", "")
RABBITMQ_PASSWORD = os.getenv("RABBITMQ_PASSWORD", "")
RABBITMQ_VHOST = os.getenv("RABBITMQ_VHOST", "/")
RABBITMQ_URL = (
    f"amqp://{quote_plus(RABBITMQ_USER)}:{quote_plus(RABBITMQ_PASSWORD)}"
    f"@{RABBITMQ_HOST}:{RABBITMQ_PORT}/{quote_plus(RABBITMQ_VHOST)}"
)
PUSHER_APP_ID = os.getenv("PUSHER_APP_ID", "")
PUSHER_APP_KEY = os.getenv("PUSHER_APP_KEY", "")
PUSHER_APP_SECRET = os.getenv("PUSHER_APP_SECRET", "")
PUSHER_APP_CLUSTER = os.getenv("PUSHER_APP_CLUSTER", "")
ALGOLIA_APP_ID = os.getenv("ALGOLIA_APP_ID", "")
ALGOLIA_SEARCH_API_KEY = os.getenv("ALGOLIA_SEARCH_API_KEY", "")
ALGOLIA_WRITE_API_KEY = os.getenv("ALGOLIA_WRITE_API_KEY", "")
TARGET_CHAT_ASSISTANT_EMAILS = [
    e.strip() for e in os.getenv("TARGET_CHAT_ASSISTANT_EMAILS", "").split(",") if e.strip()
]
