import os
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from fastapi_controller import register_controllers_to_app
from starlette.middleware.cors import CORSMiddleware
from apps.controller.systems import SystemsController  # noqa
from apps.controller.features import FeaturesController  # noqa
from apps.controller.prompt_templates import PromptTemplatesController  # noqa
from apps.controller.user_preferences import UserPreferencesController  # noqa
from apps.controller.menus import MenusController  # noqa
from apps.controller.api_keys import ApiKeysController  # noqa
from apps.controller.api_logs import ApiLogsController  # noqa
from apps.controller.model_options import ModelOptionsController  # noqa
from apps.controller.admin_settings import AdminSettingsController  # noqa
from apps.controller.files import FilesController  # noqa
from apps.controller.generations import GenerationsController  # noqa
from apps.controller.chat_assistants import ChatAssistantsController  # noqa
from apps.controller.elements import ElementsController  # noqa
from apps.controller.core import CoreDependencies, PlainDependencies
from config.openapi import scalar_config
from error.register import register_exception_handlers
from middlewares.language import LanguageMiddleware
from apps.secret import CORS_ALLOWED_ORIGINS
from services.frame_reference_color import FRAME_COLOR_DIR
from services.image_compress import TEMP_COMPRESSED_DIR
from services.thumbnail import THUMBNAIL_DIR

app = FastAPI(title="DF-Skynet", version="1.0", docs_url=None, redoc_url=None)


app.openapi = lambda: scalar_config(app)
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=CORS_ALLOWED_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(LanguageMiddleware)
os.makedirs(FRAME_COLOR_DIR, exist_ok=True)
os.makedirs(THUMBNAIL_DIR, exist_ok=True)
os.makedirs(TEMP_COMPRESSED_DIR, exist_ok=True)

app.mount("/api/storages/frame_reference_colors", StaticFiles(directory=FRAME_COLOR_DIR), name="frame_reference_colors")
app.mount("/api/storages/thumbnail", StaticFiles(directory=THUMBNAIL_DIR), name="thumbnail")
app.mount("/api/storages/temp-compressed", StaticFiles(directory=TEMP_COMPRESSED_DIR), name="temp_compressed")

register_exception_handlers(app)
register_controllers_to_app(app, CoreDependencies)
register_controllers_to_app(app, PlainDependencies)
