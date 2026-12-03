from contextvars import ContextVar
from middlewares.lang.en.admin_settings import AdminSettingsMessage as _EnAdminSettings
from middlewares.lang.en.api_keys import ApiKeysMessage as _EnApiKeys
from middlewares.lang.en.authentications import AuthenticationsMessage as _EnAuthentications
from middlewares.lang.en.chat_assistants import ChatAssistantsMessage as _EnChatAssistants
from middlewares.lang.en.elements import ElementsMessage as _EnElements
from middlewares.lang.en.employees import EmployeesMessage as _EnEmployees
from middlewares.lang.en.features import FeaturesMessage as _EnFeatures
from middlewares.lang.en.files import FilesMessage as _EnFiles
from middlewares.lang.en.folders import FoldersMessage as _EnFolders
from middlewares.lang.en.generations import GenerationsMessage as _EnGenerations
from middlewares.lang.en.guardrails import GuardrailsMessage as _EnGuardrails
from middlewares.lang.en.menus import MenusMessage as _EnMenus
from middlewares.lang.en.model_options import ModelOptionsMessage as _EnModelOptions
from middlewares.lang.en.projects import ProjectsMessage as _EnProjects
from middlewares.lang.en.prompt_templates import PromptTemplatesMessage as _EnPromptTemplates
from middlewares.lang.en.systems import SystemsMessage as _EnSystems
from middlewares.lang.en.users import UsersMessage as _EnUsers
from middlewares.lang.id.admin_settings import AdminSettingsMessage as _IdAdminSettings
from middlewares.lang.id.api_keys import ApiKeysMessage as _IdApiKeys
from middlewares.lang.id.authentications import AuthenticationsMessage as _IdAuthentications
from middlewares.lang.id.chat_assistants import ChatAssistantsMessage as _IdChatAssistants
from middlewares.lang.id.elements import ElementsMessage as _IdElements
from middlewares.lang.id.employees import EmployeesMessage as _IdEmployees
from middlewares.lang.id.features import FeaturesMessage as _IdFeatures
from middlewares.lang.id.files import FilesMessage as _IdFiles
from middlewares.lang.id.folders import FoldersMessage as _IdFolders
from middlewares.lang.id.generations import GenerationsMessage as _IdGenerations
from middlewares.lang.id.guardrails import GuardrailsMessage as _IdGuardrails
from middlewares.lang.id.menus import MenusMessage as _IdMenus
from middlewares.lang.id.model_options import ModelOptionsMessage as _IdModelOptions
from middlewares.lang.id.projects import ProjectsMessage as _IdProjects
from middlewares.lang.id.prompt_templates import PromptTemplatesMessage as _IdPromptTemplates
from middlewares.lang.id.systems import SystemsMessage as _IdSystems
from middlewares.lang.id.users import UsersMessage as _IdUsers

DEFAULT_LANG = "en"
SUPPORTED_LANGUAGES = {"id", "en"}
current_lang: ContextVar[str] = ContextVar("current_lang", default=DEFAULT_LANG)

MESSAGES: dict[str, dict[str, str]] = {
    "en": {
        **_EnAdminSettings().message,
        **_EnApiKeys().message,
        **_EnAuthentications().message,
        **_EnChatAssistants().message,
        **_EnElements().message,
        **_EnEmployees().message,
        **_EnFeatures().message,
        **_EnFiles().message,
        **_EnFolders().message,
        **_EnGenerations().message,
        **_EnGuardrails().message,
        **_EnMenus().message,
        **_EnModelOptions().message,
        **_EnProjects().message,
        **_EnPromptTemplates().message,
        **_EnSystems().message,
        **_EnUsers().message,
    },
    "id": {
        **_IdAdminSettings().message,
        **_IdApiKeys().message,
        **_IdAuthentications().message,
        **_IdChatAssistants().message,
        **_IdElements().message,
        **_IdEmployees().message,
        **_IdFeatures().message,
        **_IdFiles().message,
        **_IdFolders().message,
        **_IdGenerations().message,
        **_IdGuardrails().message,
        **_IdMenus().message,
        **_IdModelOptions().message,
        **_IdProjects().message,
        **_IdPromptTemplates().message,
        **_IdSystems().message,
        **_IdUsers().message,
    },
}


def resolve_message(key: str, lang: str = DEFAULT_LANG) -> str:
    """Translate a message key using `lang`, falling back to English, then the raw key."""
    localized = MESSAGES.get(lang, MESSAGES[DEFAULT_LANG])
    return localized.get(key, MESSAGES[DEFAULT_LANG].get(key, key))
