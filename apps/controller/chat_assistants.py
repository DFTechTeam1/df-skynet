import json
import re
import traceback
from pprint import pprint
from typing import Any, Optional
from uuid import UUID, uuid4
from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import load_only, selectinload
from fastapi import Depends, Form, Path, Query, Request, status
from fastapi_controller import controller
from error import ServiceError, BaseError, DataNotFoundError, DataValidationError
from apps.controller.core import CoreDependencies
from apps.dependency.rate_limitter import rate_limit
from error import AuthorizationError, BaseError, ServiceError
from log import logging
from schemas.payload.feature_management import FeatureTypes
from schemas.format.openrouter import ChatAssistantResponse, PromptGuardrailResponse
from schemas.payload.chat_assistants import ContinueSessionPayload, CreateNewSessionPayload, UpdateSessionPayload
from middlewares.lang import current_lang
from services.pusher import send_chat_insertion
from services.rmq.publisher import publish_message
from static.variables.chat_assistant import (
    PROMPT_VALIDATION_INSTRUCTION,
    GENERATE_PROMPT_INSTRUCTION,
    CHAT_ASSISTANT_INSTRUCTION,
    COMPACT_PRE,
    COMPACT_QUEUE_NAME,
)
from schemas.response import PaginationResponse, Response
from schemas.format.chat_assistants import (
    ChatAttachment,
    ChatMessage,
    ChatSession,
    ProjectChatSession,
)
from schemas.format.openrouter import Attachment, Message, is_video
from schemas.payload.admin_settings import ChatAssistantSettings
from services.chat_transcript import build_transcript
from services.compacting import build_params_prompt, check_transfer_allowed
from services.rmq.handlers.compact_bubble import get_latest_compact
from utils import local_time
from utils.formatter import format_udin_url, format_user_employees
from services.mysql import query
from services.mysql.model.df_engine_generations import GenerationKinds
from services.mysql.model.df_engine_upload_files import UploadFileTypes
from services.mysql.model import (
    DfEngineModelOptions,
    PROJECT_STATUS_ONGOING,
    Projects,
    DfEngineMenus,
    DfEngineFeatures,
    DfEngineFeaturePromptMappings,
    DfEnginePromptTemplates,
    DfEngineProjectSettings,
    DfEngineSettings,
    ProjectPersonInCharges,
    Employees,
    DfEngineApiKeys,
    DfEngineChatAssistants,
    DfEngineAttachments,
    DfEngineChatReferences,
    DfEngineChatSessions,
    DfEngineGenerations,
    DfEngineGuardrailValidations,
    TransferTeamMembers,
    Users,
    DfEngineUploadFiles,
    DfEngineGenerationResults,
)


CHAT_GUARDRAIL_TYPES = ["prompt_injection", "nfsw", "chat_assistant"]
TRANSFER_KNOWLEDGE_SINGLE_CALL_MAX_TOKENS = 300_000
TRANSFER_KNOWLEDGE_CHUNK_TOKENS = 25_000
TRANSFER_KNOWLEDGE_MAX_CHUNKS = 15
TRANSFER_KNOWLEDGE_MAX_MESSAGE_CHARS = 6_000
TRANSFER_KNOWLEDGE_TIMEOUT_SECONDS = 240


class ChatAssistantsController(CoreDependencies):
    @controller.get(
        "/projects/{project_uid}/chat-assistants/{menu_uid}",
        summary="List chat sessions.",
        description=(
            "Returns the current user's own chat sessions for a project and menu, newest activity first. Paginated via `page` and `itemsPerPage`. Use `topic` to search by topic (case-insensitive, matches anywhere). Use `archieved` to filter: omit for all sessions, `true` for archived only, `false` for non-archived only. Each item carries an `action` object telling the client what it can do (e.g. `can_set_archieve`)."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_project_uid_and_menu_uid_to_get_list_sessions(
        self,
        project_uid: UUID = Path(...),
        menu_uid: UUID = Path(...),
        archieved: Optional[bool] = Query(
            default=None,
            description="Omit for all sessions, true for archived only, false for non-archived only.",
        ),
        page: int = Query(default=1, ge=1, description="1-indexed page number to fetch."),
        itemsPerPage: int = Query(default=20, ge=1, le=100, description="Number of records to return per page."),
        topic: Optional[str] = Query(
            default=None,
            description="Search by topic: case-insensitive, matches anywhere in the topic. Omit or leave blank for all.",
        ),
    ) -> Response:
        response = Response()
        try:
            filters = [
                DfEngineChatSessions.project_id
                == select(Projects.id).where(Projects.uid == str(project_uid)).scalar_subquery(),  # type: ignore
                DfEngineChatSessions.menu_id
                == select(DfEngineMenus.id).where(DfEngineMenus.uid == str(menu_uid)).scalar_subquery(),  # type: ignore
                DfEngineChatSessions.created_by == self.user["user_id"],
            ]
            if archieved is not None:
                filters.append(
                    DfEngineChatSessions.archieved_at.is_not(None)  # type: ignore
                    if archieved
                    else DfEngineChatSessions.archieved_at.is_(None)  # type: ignore
                )
            if topic and topic.strip():
                filters.append(DfEngineChatSessions.topic.icontains(topic.strip(), autoescape=True))  # type: ignore

            total_data = (
                await self.chat_session_repo.get_chat_session(
                    columns=(func.count(DfEngineChatSessions.id),),  # type: ignore
                    filters=tuple(filters),
                )
                or 0
            )

            sessions = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.topic,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.updated_at,
                    DfEngineChatSessions.archieved_at,
                ),
                filters=tuple(filters),
                order_by=(DfEngineChatSessions.created_at.desc(),),  # type: ignore
                limit=itemsPerPage,
                offset=(page - 1) * itemsPerPage,
                fetch_one=False,
                raise_if_null=False,
            )
            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([row["id"] for row in sessions])
            response.data = PaginationResponse(
                paginated=[
                    ChatSession.format({**row, **stats.get(row["id"], {})}, chat_assistant_settings).model_dump()
                    for row in sessions
                ],
                totalData=total_data,
            )
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/chat-assistant-sessions/{project_uid}",
        summary="Get everyone chat sessions.",
        description=(
            "Only for users with the `root` role; anyone else gets 403. Returns every user's chat sessions in the "
            "project, across all menus and archived ones included, newest first. Paginated via `page` and "
            "`itemsPerPage`. Use `nickname` to search by the creator's employee nickname: "
            "case-insensitive, matches anywhere. Omit or leave blank for all. An unknown project returns an empty "
            "list. Open a session with the chat session detail endpoint."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_project_uid_to_get_list_all_user_sessions(
        self,
        project_uid: UUID = Path(...),
        nickname: Optional[str] = Query(default=None, description="Search by the session creator's nickname."),
        page: int = Query(default=1, ge=1, description="1-indexed page number to fetch."),
        itemsPerPage: int = Query(default=20, ge=1, le=100, description="Number of records to return per page."),
    ) -> Response:
        response = Response()
        try:
            if "root" not in self.user["roles"]:
                raise AuthorizationError()

            filters = [
                DfEngineChatSessions.project_id
                == select(Projects.id).where(Projects.uid == str(project_uid)).scalar_subquery()  # type: ignore
            ]
            if nickname and nickname.strip():
                keyword = nickname.strip()
                filters.append(
                    DfEngineChatSessions.created_by.in_(  # type: ignore
                        select(Employees.user_id).where(  # type: ignore
                            Employees.nickname.icontains(keyword, autoescape=True)  # type: ignore
                        )
                    )
                )

            total_data = (
                await self.chat_session_repo.get_chat_session(
                    columns=(func.count(DfEngineChatSessions.id),),  # type: ignore
                    filters=tuple(filters),
                )
                or 0
            )
            sessions = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.topic,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.updated_at,
                    DfEngineChatSessions.archieved_at,
                    DfEngineChatSessions.created_by,
                    Users.image,
                    Employees.nickname,
                ),
                joins=(
                    (Users, Users.id == DfEngineChatSessions.created_by),
                    (Employees, Employees.user_id == Users.id, True),
                ),
                filters=tuple(filters),
                order_by=(DfEngineChatSessions.created_at.desc(), DfEngineChatSessions.id.desc()),  # type: ignore
                limit=itemsPerPage,
                offset=(page - 1) * itemsPerPage,
                fetch_one=False,
                raise_if_null=False,
            )

            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([row["id"] for row in sessions])

            paginated = []
            for row in sessions:
                creator = format_user_employees(
                    {"id": row["created_by"], "image": row["image"], "employees": {"nickname": row["nickname"]}}
                )
                session = ProjectChatSession.format(
                    {**row, **stats.get(row["id"], {}), "creator": creator}, chat_assistant_settings
                )
                is_owner = row["created_by"] == self.user["user_id"]
                session.action.can_update = is_owner
                session.action.can_set_archieve = session.action.can_set_archieve and is_owner
                session.action.can_transfer_knowledge = session.action.can_transfer_knowledge and is_owner
                session.action.can_send_attachment = session.action.can_send_attachment and is_owner
                paginated.append(session.model_dump())

            response.data = PaginationResponse(paginated=paginated, totalData=total_data)
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/projects/{project_uid}/chat-assistants/new",
        summary="Create a new chat session.",
        description=(
            "Starts a chat session from the first user message, for a menu of the project. The system prompt comes from the `chat_assistant` feature. The project must be ongoing with a lead PIC and an available API key, and still within its cost limit. Optional image or video attachments (uploaded or generated) are linked to the message, and the message is queued for prompt guardrail checks. Returns the new session `uid`. Rate limited per user and IP; beyond the limit it answers 429."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
        dependencies=[
            Depends(
                rate_limit(
                    times=5, seconds=60, message="chat_session_rate_limit_exceeded", context={"times": 5, "seconds": 60}
                )
            )
        ],
    )
    async def chat_assistants_with_project_uid_and_menu_uid_to_create_new_session(
        self,
        schema: CreateNewSessionPayload,
        project_uid: UUID = Path(...),
    ) -> Response:
        response = Response()
        limit_api_key = None
        assistant_model = None
        prompt_guardrails = None
        global_project_settings = None
        project_setting = None
        project_api_key = None
        prompt_validations = []
        uploaded_files = None
        generated_results = None
        attachment_errors = None
        chat_assistant_settings = None
        log_prefix = f"[chat-assistant:new] user={self.user['user_id']} project={project_uid} menu={schema.menu_uid}"

        try:
            logging.info(f"{log_prefix} creating new chat session")

            # Load admin settings (assistant model, guardrails, global class limits, chat limits)
            admin_settings = await self.admin_repo.get_setting(
                filters=(
                    DfEngineSettings.key.in_(  # type: ignore
                        ["assistant_model", "prompt_guardrails", "project_class_limitations", "chat_assistant_settings"]
                    ),
                ),
                fetch_one=False,
            )
            for setting in admin_settings:
                if setting["key"] == "assistant_model":
                    assistant_model = setting["value"]
                if setting["key"] == "prompt_guardrails":
                    prompt_guardrails = setting["value"]
                if setting["key"] == "project_class_limitations":
                    global_project_settings = setting["value"]
                if setting["key"] == "chat_assistant_settings":
                    chat_assistant_settings = setting["value"]

            # Assistant model must be configured
            if not assistant_model:
                logging.warning(f"{log_prefix} assistant_model is not configured in admin settings")
                raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

            # Load project with its PICs, their main API keys, and approved transfers
            project = await self.project_repo.get_project(
                filters=(Projects.uid == str(project_uid),),
                columns=(Projects,),
                options=(
                    load_only(Projects.id, Projects.status, Projects.project_class_id),  # type: ignore
                    selectinload(Projects.project_setting).load_only(  # type: ignore
                        DfEngineProjectSettings.token_usage_limit,  # type: ignore
                        DfEngineProjectSettings.token_limit_threshold,  # type: ignore
                    ),
                    selectinload(Projects.project_person_in_charges)  # type: ignore
                    .load_only(
                        ProjectPersonInCharges.pic_id,  # type: ignore
                        ProjectPersonInCharges.is_lead,  # type: ignore
                    )
                    .selectinload(ProjectPersonInCharges.pic)  # type: ignore
                    .load_only(Employees.boss_id, Employees.nickname)  # type: ignore
                    .selectinload(
                        Employees.api_keys.and_(DfEngineApiKeys.is_main.is_(True))  # type: ignore
                    )
                    .load_only(
                        DfEngineApiKeys.employee_id,  # type: ignore
                        DfEngineApiKeys.key,  # type: ignore
                    ),
                    selectinload(
                        Projects.transfer_team_members.and_(TransferTeamMembers.status == 2)  # type: ignore
                    ).load_only(
                        TransferTeamMembers.employee_id,  # type: ignore
                        TransferTeamMembers.requested_by,  # type: ignore
                    ),
                ),
            )

            logging.info(
                f"{log_prefix} project loaded: id={project['id']} status={project['status']} "
                f"class_id={project['project_class_id']} "
                f"pics={len(project['project_person_in_charges'])} "
                f"approved_transfers={len(project['transfer_team_members'])}"
            )

            # Project must have a class (drives the token limit)
            if not project["project_class_id"]:
                logging.warning(f"{log_prefix} project has no project class")
                raise DataValidationError(message="project_class_not_assigned")

            # Project must be ongoing
            if project["status"] != PROJECT_STATUS_ONGOING:
                logging.warning(f"{log_prefix} project status={project['status']} is not ongoing")
                raise DataValidationError(
                    message="project_action_requires_ongoing",
                    context={"action": "Chat assistant"},
                )

            # Project must have at least one PIC
            if not project["project_person_in_charges"]:
                logging.warning(f"{log_prefix} project has no PIC")
                raise DataValidationError(message="project_pic_not_assigned")

            # Project must have exactly one lead
            project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
            if not project_leads:
                logging.warning(f"{log_prefix} project has no lead PIC")
                raise DataValidationError(message="project_lead_not_assigned")

            if len(project_leads) > 1:
                logging.warning(
                    f"{log_prefix} project has {len(project_leads)} leads: "
                    f"pic_ids={[lead['pic_id'] for lead in project_leads]}"
                )
                raise DataValidationError(
                    message="project_lead_multiple",
                    context={"total_lead": len(project_leads)},
                )

            # Lead must have exactly one main API key
            project_lead = project_leads[0]
            lead_pic = project_lead["pic"]
            if not lead_pic["api_keys"]:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
                )
                raise DataValidationError(
                    message="project_lead_api_key_not_found",
                    context={"nickname": lead_pic["nickname"]},
                )

            if len(lead_pic["api_keys"]) > 1:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
                    f"{len(lead_pic['api_keys'])} main API keys"
                )
                raise DataValidationError(
                    message="project_lead_api_key_multiple",
                    context={"nickname": lead_pic["nickname"], "total_key": len(lead_pic["api_keys"])},
                )

            # Main API key per PIC, keyed by employee id
            pic_api_keys = {
                pic["pic_id"]: pic["pic"]["api_keys"][0]
                for pic in project["project_person_in_charges"]
                if pic["pic"]["api_keys"]
            }
            lead_api_key = lead_pic["api_keys"][0]
            logging.info(
                f"{log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
                f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
            )

            # Token limit: project setting first, else the global limit of the project class
            project_setting = project["project_setting"]
            if project_setting:
                limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
                limit_source = "project_setting"
            else:
                if not global_project_settings:
                    logging.warning(f"{log_prefix} no project setting and no global project class limitations")
                    raise DataValidationError(message="global_project_setting_not_configured")
                for setting in global_project_settings:
                    if setting["id"] == project["project_class_id"]:
                        limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                        break
                else:
                    logging.warning(f"{log_prefix} no global limit for project_class_id={project['project_class_id']}")
                    raise DataValidationError(message="project_class_limitation_not_found")
                limit_source = f"global_class_{project['project_class_id']}"
            logging.info(f"{log_prefix} token limit={limit_api_key} source={limit_source}")

            # Get Menu (sessions belong to a menu; the system prompt is static, from the chat_assistant feature)
            menu = await self.menu_repo.get_menu(
                filters=(DfEngineMenus.uid == str(schema.menu_uid),),
                columns=(DfEngineMenus,),
                options=(load_only(DfEngineMenus.id),),  # type: ignore
            )
            feature = await query(
                db=self.db,
                table=DfEngineFeatures,
                filters=(
                    DfEngineFeatures.type == FeatureTypes.chat_assistant,
                    DfEngineFeatures.is_active.is_(True),  # type: ignore
                ),
                options=(
                    selectinload(DfEngineFeatures.df_engine_feature_prompt_mappings).selectinload(  # type: ignore
                        DfEngineFeaturePromptMappings.df_engine_prompt_templates  # type: ignore
                    ),
                ),
                fetch_one=True,
            )
            if feature is None:
                logging.warning(f"{log_prefix} no active feature of type chat_assistant")
                raise DataNotFoundError(message="chat_assistant_feature_not_configured")
            prompts = [
                mapping.df_engine_prompt_templates.prompt
                for mapping in sorted(feature.df_engine_feature_prompt_mappings, key=lambda m: m.id)
                if mapping.df_engine_prompt_templates.is_active
            ]

            # Load the current user with their employee
            get_user = await self.user_repo.get_user(
                filters=(Users.id == self.user["user_id"],),
                columns=(Users,),
                options=(
                    load_only(Users.id),  # type: ignore
                    selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
                ),
            )

            # User must be registered as an employee
            if not get_user["employees"]:
                logging.warning(f"{log_prefix} user has no linked employee")
                raise DataValidationError(message="employee_not_found")

            employee_id = get_user["employees"]["id"]
            boss_id = get_user["employees"]["boss_id"]

            # Own key: the user is a PIC on this project (e.g. PM or Director)
            key_source = "own"
            project_api_key = pic_api_keys.get(employee_id)

            # Transferred: the user was moved into this project, so use the requester's key
            if not project_api_key:
                requested_by_map = {
                    member["employee_id"]: member["requested_by"] for member in project["transfer_team_members"]
                }
                if employee_id in requested_by_map:
                    project_api_key = pic_api_keys.get(requested_by_map[employee_id])
                    key_source = f"transfer_requester_{requested_by_map[employee_id]}"

            # Boss: use the user's direct boss's key
            if not project_api_key and boss_id:
                project_api_key = pic_api_keys.get(boss_id)
                key_source = f"boss_{boss_id}"

            # Lead: use the project lead's key as the final fallback
            if not project_api_key:
                project_api_key = lead_api_key
                key_source = f"lead_{lead_pic['id']}"

            logging.info(
                f"{log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
                f"source={key_source} key_owner={project_api_key['employee_id']}"
            )

            # Chat cost already spent on this project
            chat_cost = await self.chat_assistant_repo.get_chat_assistant(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineChatAssistants.cost), 0).label("total_cost"),
                ),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            chat_spent = chat_cost["total_cost"] if chat_cost else 0

            # Generation cost already spent on this project
            generation_cost = await self.generation_repo.get_generation(
                columns=(
                    DfEngineGenerations.project_id,
                    func.coalesce(func.sum(DfEngineGenerations.cost), 0).label("total_cost"),
                ),
                filters=(DfEngineGenerations.project_id == project["id"],),
                group_by=(DfEngineGenerations.project_id,),
                raise_if_null=False,
            )
            generation_spent = generation_cost["total_cost"] if generation_cost else 0

            # Guardrail cost already spent on this project (a validation belongs to a chat message, which belongs to a session)
            guardrail_cost = await self.guardrail_validation_repo.get_guardrail_validation(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0).label("total_cost"),
                ),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),
                ),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            guardrail_spent = guardrail_cost["total_cost"] if guardrail_cost else 0

            total_spent = chat_spent + generation_spent + guardrail_spent
            logging.info(
                f"{log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
                f"guardrail={guardrail_spent} total={total_spent}"
            )

            # Project must still be within its cost limit
            if total_spent > limit_api_key:
                logging.warning(
                    f"{log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
                )
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "chat assistant",
                        "spent": f"${total_spent:.2f}",
                        "limit": f"${limit_api_key:.2f}",
                    },
                )

            # Keep only the guardrail types this chat should validate against
            if prompt_guardrails:
                for prompt in prompt_guardrails:
                    if prompt["type"] in CHAT_GUARDRAIL_TYPES:
                        prompt_validations.append(prompt)

            logging.info(f"{log_prefix} guardrails to validate: {[prompt['type'] for prompt in prompt_validations]}")

            # Get attachment uid
            if schema.attachments:
                uploaded_files = [str(a.file_uid) for a in schema.attachments if a.type == "upload"]
                generated_results = [str(a.file_uid) for a in schema.attachments if a.type == "generated"]

            #  Get uploaded files
            if uploaded_files:
                uploaded_files = await self.uploaded_file_repo.get_uploaded_file(
                    filters=(
                        DfEngineUploadFiles.uid.in_(uploaded_files),  # type: ignore
                        DfEngineUploadFiles.type.in_([UploadFileTypes.image, UploadFileTypes.video]),  # type: ignore
                    ),
                    raise_if_null=False,
                    fetch_one=False,
                )

            # Get generated results
            if generated_results:
                generated_results = await self.generation_result_repo.get_generation_file(
                    joins=(DfEngineGenerationResults.generation,),  # type: ignore
                    filters=(
                        DfEngineGenerationResults.uid.in_(generated_results),  # type: ignore
                        DfEngineGenerations.kind.in_(  # type: ignore
                            [GenerationKinds.image, GenerationKinds.image_edit, GenerationKinds.video]
                        ),
                    ),
                    raise_if_null=False,
                    fetch_one=False,
                )

            # Every attachment the client sent must exist; report each missing one by its own index.
            found = {
                "upload": {f["uid"] for f in uploaded_files or []},  # type: ignore
                "generated": {f["uid"] for f in generated_results or []},  # type: ignore
            }
            attachment_errors = {
                f"attachments.{idx}": [
                    "uploaded_file_not_found" if a.type == "upload" else "generation_result_not_found"
                ]
                for idx, a in enumerate(schema.attachments)
                if str(a.file_uid) not in found[a.type]
            }
            if attachment_errors:
                logging.warning(f"{log_prefix} attachments not found: {list(attachment_errors)}")
                raise DataNotFoundError(message="file_not_found", error=attachment_errors)

            # Merge both sources into one list; `type` keeps them distinguishable.
            user_attachments = [
                {**f, "type": attachment_type, "path": format_udin_url(f["path"])}  # type: ignore
                for attachment_type, files in (("upload", uploaded_files), ("generated", generated_results))
                for f in files or []
            ]

            # A video needs a model that reads video; a model that doesn't list its modalities is let through
            if any(is_video(a["path"]) for a in user_attachments):
                model_option = await self.model_option_repo.get_model(
                    columns=(DfEngineModelOptions.id, DfEngineModelOptions.architecture),
                    filters=(DfEngineModelOptions.id == assistant_model["id"],),  # type: ignore
                    raise_if_null=False,
                )
                modalities = ((model_option or {}).get("architecture") or {}).get("input_modalities")
                if modalities and "video" not in modalities:
                    logging.warning(f"{log_prefix} assistant model can't read video: modalities={modalities}")
                    raise DataValidationError(message="chat_assistant_video_not_supported")

            # The first message is held to the chat's file limit too (the payload already drops repeated files)
            max_unique_attachments = ChatAssistantSettings(**(chat_assistant_settings or {})).max_unique_attachments
            if len(user_attachments) > max_unique_attachments:
                logging.warning(
                    f"{log_prefix} attachment limit reached: {len(user_attachments)}/{max_unique_attachments}"
                )
                raise DataValidationError(
                    message="chat_assistant_attachment_limit_reached",
                    context={"max": max_unique_attachments, "used": 0, "remaining": max_unique_attachments},
                )

            # Insert New Session
            # The title is plain text: file tags are left out of it (unless nothing else is written)
            content = " ".join(re.sub(r"<refer to [^>]*>", "", schema.content).split()) or " ".join(
                schema.content.split()
            )
            new_session = DfEngineChatSessions(
                topic=content[:50] + ("..." if len(content) > 50 else ""),
                menu_id=menu["id"],
                project_id=project["id"],
                created_by=self.user["user_id"],
                params=schema.params,
            )
            try:
                self.db.add(new_session)
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert the session\n{traceback.format_exc()}")
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_session_create_failed"
                )
            session_uid = new_session.uid
            logging.info(f"{log_prefix} session created: uid={session_uid}")

            # Insert Chat Messages
            # One ordered list of system prompts: stored in DB (for replay) and sent to the model.
            system_texts = [CHAT_ASSISTANT_INSTRUCTION.strip(), *prompts]

            system_chats = [
                DfEngineChatAssistants(
                    session_id=new_session.id,
                    role="system",
                    model_id=assistant_model["id"],
                    apikeyable_id=project_api_key["id"],
                    apikeyable_type=DfEngineApiKeys.__name__,
                    content=text,
                )
                for text in system_texts
            ]

            user_chat = DfEngineChatAssistants(
                session_id=new_session.id,
                role="user",
                model_id=assistant_model["id"],
                apikeyable_id=project_api_key["id"],
                apikeyable_type=DfEngineApiKeys.__name__,
                created_by=self.user["user_id"],
                content=schema.content,
            )
            try:
                self.db.add_all([*system_chats, user_chat])
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert chat rows\n{traceback.format_exc()}")
                send_chat_insertion("failed", str(new_session.uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )

            # Insert User Attachments
            if user_attachments:
                try:
                    attachments = [
                        DfEngineAttachments(
                            sourceable_id=attachment["id"],
                            sourceable_type=(
                                DfEngineUploadFiles.__name__
                                if attachment["type"] == "upload"
                                else DfEngineGenerationResults.__name__
                            ),
                        )
                        for attachment in user_attachments
                    ]
                    self.db.add_all(attachments)
                    await self.db.flush()
                    self.db.add_all(
                        [DfEngineChatReferences(chat_id=user_chat.id, attachment_id=att.id) for att in attachments]
                    )
                    await self.db.flush()
                except Exception:
                    logging.error(f"{log_prefix} could not save attachments\n{traceback.format_exc()}")
                    send_chat_insertion("failed", str(new_session.uid))
                    raise ServiceError(
                        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                    )

            logging.info(
                f"{log_prefix} chat saved: system={len(system_chats)} user_chat_id={user_chat.id} "
                f"attachments={len(user_attachments)}"
            )

            user_message = Message.build(
                "user",
                schema.content,
                [Attachment(uid=a["uid"], url=a["path"], source=a["type"]) for a in user_attachments],
            ).to_payload()
            guardrail_messages = []
            if prompt_validations:
                guardrail_messages = [
                    Message.build("system", text).to_payload()
                    for text in (PROMPT_VALIDATION_INSTRUCTION.strip(), *(v["instruction"] for v in prompt_validations))
                ]
                guardrail_messages.append(user_message)

            content_messages = [Message.build("system", text).to_payload() for text in system_texts]
            if schema.params:
                content_messages.append(Message.build("system", build_params_prompt(schema.params)).to_payload())
            content_messages.append(user_message)

            consumer_payload = {
                "lang": current_lang.get(),
                "prompt_validations": guardrail_messages,
                "chat_assistants": content_messages,
                "model": assistant_model,
                "api_key": project_api_key,
                "project_id": project["id"],
                "menu_id": menu["id"],
                "session_id": new_session.id,
                "session_uid": session_uid,
                "sourceable": DfEngineChatSessions.__name__,
                "chat_id": user_chat.id,
                "chat_uid": user_chat.uid,
                "user_id": self.user["user_id"],
                "attachments": [
                    {
                        "uid": a["uid"],
                        "id": a["id"],
                        "sourceable_type": (
                            DfEngineUploadFiles if a["type"] == "upload" else DfEngineGenerationResults
                        ).__name__,
                    }
                    for a in user_attachments
                ],
            }

            await self.db.commit()
            send_chat_insertion("success", str(new_session.uid), user_chat.uid)
            await publish_message(consumer_payload)
            response.data = new_session.uid
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/chat-assistants/{session_uid}",
        summary="Get chat session detail.",
        description=(
            "Returns a chat session together with its conversation: only messages whose role is `user` or "
            "`assistant` (system prompts are hidden), oldest first. Each message carries its `attachments` "
            "(uploaded files or generated results referenced by that message). Archived sessions can still be "
            "read. Only the session's creator or a user with the `root` role can access it: an unknown session "
            "returns not found, and anyone else gets 403."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_get_session_detail(self, session_uid: UUID = Path(...)) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions,),
                options=(
                    load_only(DfEngineChatSessions.created_by),  # type: ignore
                    selectinload(
                        DfEngineChatSessions.chat_assistants.and_(  # type: ignore
                            DfEngineChatAssistants.role.in_(["user", "assistant"])  # type: ignore
                        )
                    ).options(
                        load_only(
                            DfEngineChatAssistants.uid,  # type: ignore
                            DfEngineChatAssistants.role,  # type: ignore
                            DfEngineChatAssistants.created_by,  # type: ignore
                            DfEngineChatAssistants.content,  # type: ignore
                            DfEngineChatAssistants.has_generation_prompt,  # type: ignore
                            DfEngineChatAssistants.sent_at,  # type: ignore
                            DfEngineChatAssistants.will_generate_prompt,  # type: ignore
                            DfEngineChatAssistants.status_code,  # type: ignore
                        ),
                        selectinload(DfEngineChatAssistants.created_by_user)  # type: ignore
                        .load_only(Users.image)  # type: ignore
                        .selectinload(Users.employees)  # type: ignore
                        .load_only(Employees.nickname),  # type: ignore
                        selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                        .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                        .options(
                            selectinload(DfEngineAttachments.upload_file),  # type: ignore
                            selectinload(DfEngineAttachments.generation_result),  # type: ignore
                        ),
                    ),
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"] and "root" not in self.user["roles"]:  # type: ignore
                raise AuthorizationError(message="chat_assistant_not_owner")

            response.data = [ChatMessage.format(message).model_dump() for message in session["chat_assistants"]]
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/chat-assistants/{session_uid}/messages/{chat_uid}",
        summary="Get one chat message.",
        description=(
            "Returns a single message of a chat session, for example the assistant reply a `chat-response` push announced with its `cid`. The reply can be a normal answer or a refusal / failure text, so the push tells whether it succeeded. Only the session's creator can read it: an unknown session or message returns not found, and another user's session returns 403."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_and_chat_uid_to_get_message(
        self, session_uid: UUID = Path(...), chat_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions.id, DfEngineChatSessions.created_by),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                logging.warning(
                    f"[chat-assistant:message] user={self.user['user_id']} tried to read "
                    f"session={session_uid} owned by user={session['created_by']}"
                )
                raise AuthorizationError(message="chat_assistant_not_owner")

            message = await self.chat_assistant_repo.get_chat_assistant(
                columns=(DfEngineChatAssistants,),
                options=(
                    load_only(
                        DfEngineChatAssistants.uid,  # type: ignore
                        DfEngineChatAssistants.role,  # type: ignore
                        DfEngineChatAssistants.created_by,  # type: ignore
                        DfEngineChatAssistants.content,  # type: ignore
                        DfEngineChatAssistants.has_generation_prompt,  # type: ignore
                        DfEngineChatAssistants.sent_at,  # type: ignore
                        DfEngineChatAssistants.will_generate_prompt,  # type: ignore
                        DfEngineChatAssistants.status_code,  # type: ignore
                    ),
                    selectinload(DfEngineChatAssistants.created_by_user)  # type: ignore
                    .load_only(Users.image)  # type: ignore
                    .selectinload(Users.employees)  # type: ignore
                    .load_only(Employees.nickname),  # type: ignore
                    selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                    .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                    .options(
                        selectinload(DfEngineAttachments.upload_file),  # type: ignore
                        selectinload(DfEngineAttachments.generation_result),  # type: ignore
                    ),
                ),
                filters=(
                    DfEngineChatAssistants.uid == str(chat_uid),  # type: ignore
                    DfEngineChatAssistants.session_id == session["id"],  # type: ignore
                    DfEngineChatAssistants.role.in_(["user", "assistant"]),  # type: ignore
                ),
                context={"uid": str(chat_uid)},
            )
            response.data = ChatMessage.format(message).model_dump()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/chat-assistants/{session_uid}",
        summary="Update chat session topic.",
        description=(
            "Renames the session topic. Allowed whether or not the session is archived. Only the session's creator can update it: an unknown session returns not found, and another user's session returns 403. Newlines and repeated spaces in the topic are collapsed into one line. Returns the updated session."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_update_topic(
        self, schema: UpdateSessionPayload, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.created_by,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.archieved_at,
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                raise AuthorizationError(message="chat_session_update_not_owner")

            # allowed whether archived or not
            updated_at = local_time()
            await self.db.execute(
                update(DfEngineChatSessions)
                .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                .values(topic=schema.topic, updated_at=updated_at)
            )
            await self.db.flush()
            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([session["id"]])
            response.data = ChatSession.format(
                {**session, **stats.get(session["id"], {}), "topic": schema.topic, "updated_at": updated_at},
                chat_assistant_settings,
            ).model_dump()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/chat-assistants/{session_uid}",
        summary="Continue chat session.",
        description=(
            "Sends a new message into an existing chat session. The assistant sees the whole conversation so far (earlier replies and images included), so the user can build on the earlier context. When the assistant has asked whether to write the prompt now and the user says yes, send that answer with `generate_prompt` set to true: the assistant then writes the final prompt from the whole chat, including the attached images. This only works while such a question is waiting; otherwise the request is refused. The message is queued like in a new session: prompt guardrails run first when they are active, then the assistant answers, and a `chat-response` push announces the reply. Only the session's creator can do this; an archived session, or one that already holds the maximum number of messages, is rejected. Returns the uid of the message that was stored."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_continue_chat_session(
        self, schema: ContinueSessionPayload, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        limit_api_key = None
        assistant_model = None
        prompt_guardrails = None
        global_project_settings = None
        chat_assistant_settings = None
        project_setting = None
        project_api_key = None
        prompt_validations = []
        uploaded_files = None
        generated_results = None
        attachment_errors = None
        log_prefix = f"[chat-assistant:continue] user={self.user['user_id']} session={session_uid}"
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions,),
                options=(
                    load_only(
                        DfEngineChatSessions.id,  # type: ignore
                        DfEngineChatSessions.uid,  # type: ignore
                        DfEngineChatSessions.created_by,  # type: ignore
                        DfEngineChatSessions.archieved_at,  # type: ignore
                        DfEngineChatSessions.is_compacting,  # type: ignore
                        DfEngineChatSessions.params,  # type: ignore
                        DfEngineChatSessions.project_id,  # type: ignore
                        DfEngineChatSessions.menu_id,  # type: ignore
                    ),
                    selectinload(DfEngineChatSessions.chat_assistants).options(  # type: ignore
                        load_only(
                            DfEngineChatAssistants.id,  # type: ignore
                            DfEngineChatAssistants.role,  # type: ignore
                            DfEngineChatAssistants.content,  # type: ignore
                            DfEngineChatAssistants.status_code,  # type: ignore
                            DfEngineChatAssistants.will_generate_prompt,  # type: ignore
                            DfEngineChatAssistants.estimated_completion_token,  # type: ignore
                        ),
                        selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                        .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                        .options(
                            selectinload(DfEngineAttachments.upload_file),  # type: ignore
                            selectinload(DfEngineAttachments.generation_result),  # type: ignore
                        ),
                    ),
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                logging.warning(f"{log_prefix} not the creator (owner={session['created_by']})")
                raise AuthorizationError(message="chat_assistant_not_owner")
            if session["archieved_at"]:
                raise DataValidationError(message="chat_assistant_archived")
            if session["is_compacting"]:
                logging.warning(f"{log_prefix} chat is being compacted")
                raise DataValidationError(message="chat_assistant_compacting_in_progress")

            history_rows = session["chat_assistants"]

            # "Yes, write the prompt" only answers a question the assistant asked and nobody answered yet
            if schema.generate_prompt and not any(
                row["role"] == "assistant" and (row["status_code"] or 200) == 200 and row["will_generate_prompt"]
                for row in history_rows
            ):
                logging.warning(f"{log_prefix} generate_prompt without a waiting question")
                raise DataValidationError(message="chat_assistant_not_generatable")

            # Same project / key / cost checks as a new session, on every message
            # Load admin settings (assistant model, guardrails, global class limits, chat limits)
            admin_settings = await self.admin_repo.get_setting(
                filters=(
                    DfEngineSettings.key.in_(  # type: ignore
                        ["assistant_model", "prompt_guardrails", "project_class_limitations", "chat_assistant_settings"]
                    ),
                ),
                fetch_one=False,
            )
            for setting in admin_settings:
                if setting["key"] == "assistant_model":
                    assistant_model = setting["value"]
                if setting["key"] == "prompt_guardrails":
                    prompt_guardrails = setting["value"]
                if setting["key"] == "project_class_limitations":
                    global_project_settings = setting["value"]
                if setting["key"] == "chat_assistant_settings":
                    chat_assistant_settings = setting["value"]

            # Assistant model must be configured
            if not assistant_model:
                logging.warning(f"{log_prefix} assistant_model is not configured in admin settings")
                raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

            # Chat limits must be configured (admin settings: max messages and max distinct files per chat)
            if not chat_assistant_settings:
                logging.warning(f"{log_prefix} chat_assistant_settings is not configured in admin settings")
                raise DataValidationError(message="chat_assistant_settings_not_configured")

            # A chat holds a limited number of successful messages (the user's and the assistant's; failed ones and
            # system prompts are not counted)
            max_chat_messages = chat_assistant_settings["max_chat_messages"]
            total_messages = sum(
                1 for row in history_rows if row["role"] in ("user", "assistant") and (row["status_code"] or 200) == 200
            )
            if total_messages >= max_chat_messages:
                logging.warning(f"{log_prefix} message limit reached: {total_messages}/{max_chat_messages}")
                raise DataValidationError(message="chat_assistant_limit_reached", context={"max": max_chat_messages})

            # Load project with its PICs, their main API keys, and approved transfers
            project = await self.project_repo.get_project(
                filters=(Projects.id == session["project_id"],),
                columns=(Projects,),
                options=(
                    load_only(Projects.id, Projects.status, Projects.project_class_id),  # type: ignore
                    selectinload(Projects.project_setting).load_only(  # type: ignore
                        DfEngineProjectSettings.token_usage_limit,  # type: ignore
                        DfEngineProjectSettings.token_limit_threshold,  # type: ignore
                    ),
                    selectinload(Projects.project_person_in_charges)  # type: ignore
                    .load_only(
                        ProjectPersonInCharges.pic_id,  # type: ignore
                        ProjectPersonInCharges.is_lead,  # type: ignore
                    )
                    .selectinload(ProjectPersonInCharges.pic)  # type: ignore
                    .load_only(Employees.boss_id, Employees.nickname)  # type: ignore
                    .selectinload(
                        Employees.api_keys.and_(DfEngineApiKeys.is_main.is_(True))  # type: ignore
                    )
                    .load_only(
                        DfEngineApiKeys.employee_id,  # type: ignore
                        DfEngineApiKeys.key,  # type: ignore
                    ),
                    selectinload(
                        Projects.transfer_team_members.and_(TransferTeamMembers.status == 2)  # type: ignore
                    ).load_only(
                        TransferTeamMembers.employee_id,  # type: ignore
                        TransferTeamMembers.requested_by,  # type: ignore
                    ),
                ),
            )

            logging.info(
                f"{log_prefix} project loaded: id={project['id']} status={project['status']} "
                f"class_id={project['project_class_id']} "
                f"pics={len(project['project_person_in_charges'])} "
                f"approved_transfers={len(project['transfer_team_members'])}"
            )

            # Project must have a class (drives the token limit)
            if not project["project_class_id"]:
                logging.warning(f"{log_prefix} project has no project class")
                raise DataValidationError(message="project_class_not_assigned")

            # Project must be ongoing
            if project["status"] != PROJECT_STATUS_ONGOING:
                logging.warning(f"{log_prefix} project status={project['status']} is not ongoing")
                raise DataValidationError(
                    message="project_action_requires_ongoing",
                    context={"action": "Chat assistant"},
                )

            # Project must have at least one PIC
            if not project["project_person_in_charges"]:
                logging.warning(f"{log_prefix} project has no PIC")
                raise DataValidationError(message="project_pic_not_assigned")

            # Project must have exactly one lead
            project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
            if not project_leads:
                logging.warning(f"{log_prefix} project has no lead PIC")
                raise DataValidationError(message="project_lead_not_assigned")

            if len(project_leads) > 1:
                logging.warning(
                    f"{log_prefix} project has {len(project_leads)} leads: "
                    f"pic_ids={[lead['pic_id'] for lead in project_leads]}"
                )
                raise DataValidationError(
                    message="project_lead_multiple",
                    context={"total_lead": len(project_leads)},
                )

            # Lead must have exactly one main API key
            project_lead = project_leads[0]
            lead_pic = project_lead["pic"]
            if not lead_pic["api_keys"]:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
                )
                raise DataValidationError(
                    message="project_lead_api_key_not_found",
                    context={"nickname": lead_pic["nickname"]},
                )

            if len(lead_pic["api_keys"]) > 1:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
                    f"{len(lead_pic['api_keys'])} main API keys"
                )
                raise DataValidationError(
                    message="project_lead_api_key_multiple",
                    context={"nickname": lead_pic["nickname"], "total_key": len(lead_pic["api_keys"])},
                )

            # Main API key per PIC, keyed by employee id
            pic_api_keys = {
                pic["pic_id"]: pic["pic"]["api_keys"][0]
                for pic in project["project_person_in_charges"]
                if pic["pic"]["api_keys"]
            }
            lead_api_key = lead_pic["api_keys"][0]
            logging.info(
                f"{log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
                f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
            )

            # Token limit: project setting first, else the global limit of the project class
            project_setting = project["project_setting"]
            if project_setting:
                limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
                limit_source = "project_setting"
            else:
                if not global_project_settings:
                    logging.warning(f"{log_prefix} no project setting and no global project class limitations")
                    raise DataValidationError(message="global_project_setting_not_configured")
                for setting in global_project_settings:
                    if setting["id"] == project["project_class_id"]:
                        limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                        break
                else:
                    logging.warning(f"{log_prefix} no global limit for project_class_id={project['project_class_id']}")
                    raise DataValidationError(message="project_class_limitation_not_found")
                limit_source = f"global_class_{project['project_class_id']}"
            logging.info(f"{log_prefix} token limit={limit_api_key} source={limit_source}")

            # Load the current user with their employee
            get_user = await self.user_repo.get_user(
                filters=(Users.id == self.user["user_id"],),
                columns=(Users,),
                options=(
                    load_only(Users.id),  # type: ignore
                    selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
                ),
            )

            # User must be registered as an employee
            if not get_user["employees"]:
                logging.warning(f"{log_prefix} user has no linked employee")
                raise DataValidationError(message="employee_not_found")

            employee_id = get_user["employees"]["id"]
            boss_id = get_user["employees"]["boss_id"]

            # Own key: the user is a PIC on this project (e.g. PM or Director)
            key_source = "own"
            project_api_key = pic_api_keys.get(employee_id)

            # Transferred: the user was moved into this project, so use the requester's key
            if not project_api_key:
                requested_by_map = {
                    member["employee_id"]: member["requested_by"] for member in project["transfer_team_members"]
                }
                if employee_id in requested_by_map:
                    project_api_key = pic_api_keys.get(requested_by_map[employee_id])
                    key_source = f"transfer_requester_{requested_by_map[employee_id]}"

            # Boss: use the user's direct boss's key
            if not project_api_key and boss_id:
                project_api_key = pic_api_keys.get(boss_id)
                key_source = f"boss_{boss_id}"

            # Lead: use the project lead's key as the final fallback
            if not project_api_key:
                project_api_key = lead_api_key
                key_source = f"lead_{lead_pic['id']}"

            logging.info(
                f"{log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
                f"source={key_source} key_owner={project_api_key['employee_id']}"
            )

            # Chat cost already spent on this project
            chat_cost = await self.chat_assistant_repo.get_chat_assistant(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineChatAssistants.cost), 0).label("total_cost"),
                ),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            chat_spent = chat_cost["total_cost"] if chat_cost else 0

            # Generation cost already spent on this project
            generation_cost = await self.generation_repo.get_generation(
                columns=(
                    DfEngineGenerations.project_id,
                    func.coalesce(func.sum(DfEngineGenerations.cost), 0).label("total_cost"),
                ),
                filters=(DfEngineGenerations.project_id == project["id"],),
                group_by=(DfEngineGenerations.project_id,),
                raise_if_null=False,
            )
            generation_spent = generation_cost["total_cost"] if generation_cost else 0

            # Guardrail cost already spent on this project (a validation belongs to a chat message, which belongs to a session)
            guardrail_cost = await self.guardrail_validation_repo.get_guardrail_validation(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0).label("total_cost"),
                ),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),
                ),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            guardrail_spent = guardrail_cost["total_cost"] if guardrail_cost else 0

            total_spent = chat_spent + generation_spent + guardrail_spent
            logging.info(
                f"{log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
                f"guardrail={guardrail_spent} total={total_spent}"
            )

            # Project must still be within its cost limit
            if total_spent > limit_api_key:
                logging.warning(
                    f"{log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
                )
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "chat assistant",
                        "spent": f"${total_spent:.2f}",
                        "limit": f"${limit_api_key:.2f}",
                    },
                )

            # Keep only the guardrail types this chat should validate against
            if prompt_guardrails:
                for prompt in prompt_guardrails:
                    if prompt["type"] in CHAT_GUARDRAIL_TYPES:
                        prompt_validations.append(prompt)

            logging.info(f"{log_prefix} guardrails to validate: {[prompt['type'] for prompt in prompt_validations]}")

            # Get attachment uid
            if schema.attachments:
                uploaded_files = [str(a.file_uid) for a in schema.attachments if a.type == "upload"]
                generated_results = [str(a.file_uid) for a in schema.attachments if a.type == "generated"]

            #  Get uploaded files
            if uploaded_files:
                uploaded_files = await self.uploaded_file_repo.get_uploaded_file(
                    filters=(
                        DfEngineUploadFiles.uid.in_(uploaded_files),  # type: ignore
                        DfEngineUploadFiles.type.in_([UploadFileTypes.image, UploadFileTypes.video]),  # type: ignore
                    ),
                    raise_if_null=False,
                    fetch_one=False,
                )

            # Get generated results
            if generated_results:
                generated_results = await self.generation_result_repo.get_generation_file(
                    joins=(DfEngineGenerationResults.generation,),  # type: ignore
                    filters=(
                        DfEngineGenerationResults.uid.in_(generated_results),  # type: ignore
                        DfEngineGenerations.kind.in_(  # type: ignore
                            [GenerationKinds.image, GenerationKinds.image_edit, GenerationKinds.video]
                        ),
                    ),
                    raise_if_null=False,
                    fetch_one=False,
                )

            # Every attachment the client sent must exist; report each missing one by its own index.
            found = {
                "upload": {f["uid"] for f in uploaded_files or []},  # type: ignore
                "generated": {f["uid"] for f in generated_results or []},  # type: ignore
            }
            attachment_errors = {
                f"attachments.{idx}": [
                    "uploaded_file_not_found" if a.type == "upload" else "generation_result_not_found"
                ]
                for idx, a in enumerate(schema.attachments)
                if str(a.file_uid) not in found[a.type]
            }
            if attachment_errors:
                logging.warning(f"{log_prefix} attachments not found: {list(attachment_errors)}")
                raise DataNotFoundError(message="file_not_found", error=attachment_errors)

            # Merge both sources into one list; `type` keeps them distinguishable.
            user_attachments = [
                {**f, "type": attachment_type, "path": format_udin_url(f["path"])}  # type: ignore
                for attachment_type, files in (("upload", uploaded_files), ("generated", generated_results))
                for f in files or []
            ]

            # A video needs a model that reads video; a model that doesn't list its modalities is let through
            if any(is_video(a["path"]) for a in user_attachments):
                model_option = await self.model_option_repo.get_model(
                    columns=(DfEngineModelOptions.id, DfEngineModelOptions.architecture),
                    filters=(DfEngineModelOptions.id == assistant_model["id"],),  # type: ignore
                    raise_if_null=False,
                )
                modalities = ((model_option or {}).get("architecture") or {}).get("input_modalities")
                if modalities and "video" not in modalities:
                    logging.warning(f"{log_prefix} assistant model can't read video: modalities={modalities}")
                    raise DataValidationError(message="chat_assistant_video_not_supported")

            # A chat may reference a limited number of distinct files; a file used before does not count twice
            sourceable_types = {"upload": DfEngineUploadFiles.__name__, "generated": DfEngineGenerationResults.__name__}
            used_files = {
                (ref["attachment"]["sourceable_type"], ref["attachment"]["sourceable_id"])
                for row in history_rows
                for ref in row["chat_references"]
            }
            chat_files = used_files | {(sourceable_types[a["type"]], a["id"]) for a in user_attachments}
            max_unique_attachments = chat_assistant_settings["max_unique_attachments"]
            # Only new files are limited: a chat already over a lowered limit can still send text or reuse its files
            if chat_files - used_files and len(chat_files) > max_unique_attachments:
                logging.warning(f"{log_prefix} attachment limit reached: {len(chat_files)}/{max_unique_attachments}")
                remaining = max(max_unique_attachments - len(used_files), 0)
                raise DataValidationError(
                    message=f"chat_assistant_attachment_limit_{'reached' if remaining else 'full'}",
                    context={"max": max_unique_attachments, "used": len(used_files), "remaining": remaining},
                )

            # The chat keeps one params value; a message that sends different ones replaces it
            params_changed = bool(schema.params) and schema.params != session["params"]
            # Guidelines for the prompt: the enhance_prompt templates, kept as system messages of this chat
            guidelines = []
            if schema.generate_prompt:
                feature = await query(
                    db=self.db,
                    table=DfEngineFeatures,
                    filters=(
                        DfEngineFeatures.type == FeatureTypes.enhance_prompt,
                        DfEngineFeatures.is_active.is_(True),  # type: ignore
                    ),
                    options=(
                        selectinload(DfEngineFeatures.df_engine_feature_prompt_mappings).selectinload(  # type: ignore
                            DfEngineFeaturePromptMappings.df_engine_prompt_templates  # type: ignore
                        ),
                    ),
                    fetch_one=True,
                )
                if feature is None:
                    logging.warning(f"{log_prefix} no active feature of type enhance_prompt")
                    raise DataNotFoundError(message="enhance_prompt_feature_not_configured")
                guidelines = [
                    mapping.df_engine_prompt_templates.prompt
                    for mapping in sorted(feature.df_engine_feature_prompt_mappings, key=lambda m: m.id)
                    if mapping.df_engine_prompt_templates.is_active
                ]

            new_system_chats = [
                DfEngineChatAssistants(
                    session_id=session["id"],
                    role="system",
                    model_id=assistant_model["id"],
                    apikeyable_id=project_api_key["id"],
                    apikeyable_type=DfEngineApiKeys.__name__,
                    content=text,
                )
                for text in guidelines
            ]
            user_chat = DfEngineChatAssistants(
                session_id=session["id"],
                role="user",
                model_id=assistant_model["id"],
                apikeyable_id=project_api_key["id"],
                apikeyable_type=DfEngineApiKeys.__name__,
                created_by=self.user["user_id"],
                content=schema.content,
            )
            try:
                self.db.add_all([*new_system_chats, user_chat])
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert chat rows\n{traceback.format_exc()}")
                send_chat_insertion("failed", str(session_uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )
            user_chat_uid = user_chat.uid

            try:
                if user_attachments:
                    attachments = [
                        DfEngineAttachments(sourceable_id=a["id"], sourceable_type=sourceable_types[a["type"]])
                        for a in user_attachments
                    ]
                    self.db.add_all(attachments)
                    await self.db.flush()
                    self.db.add_all(
                        [DfEngineChatReferences(chat_id=user_chat.id, attachment_id=att.id) for att in attachments]
                    )
                await self.db.execute(
                    update(DfEngineChatSessions)
                    .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                    .values(updated_at=local_time(), **({"params": schema.params} if params_changed else {}))
                )
                await self.db.flush()
            except Exception:
                logging.error(
                    f"{log_prefix} could not save attachments or update the session\n{traceback.format_exc()}"
                )
                send_chat_insertion("failed", str(session_uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )

            logging.info(
                f"{log_prefix} message saved: chat_id={user_chat.id} history_rows={len(history_rows)} "
                f"attachments={len(user_attachments)} new_system={len(new_system_chats)} params_changed={params_changed}"
            )

            user_message = Message.build(
                "user",
                schema.content,
                [Attachment(uid=a["uid"], url=a["path"], source=a["type"]) for a in user_attachments],
            ).to_payload()
            guardrail_messages = []
            if prompt_validations:
                guardrail_messages = [
                    Message.build("system", text).to_payload()
                    for text in (PROMPT_VALIDATION_INSTRUCTION.strip(), *(v["instruction"] for v in prompt_validations))
                ]
                guardrail_messages.append(user_message)

            # Only the new message goes here. The worker adds the system prompts (including the ones saved above),
            # the latest summary and the rows written after it.
            content_messages = [
                user_message,
                *(
                    [Message.build("user", GENERATE_PROMPT_INSTRUCTION.strip()).to_payload()]
                    if schema.generate_prompt
                    else []
                ),
            ]

            rmq_message = {
                "lang": current_lang.get(),
                "user_id": self.user["user_id"],
                "prompt_validations": guardrail_messages,
                "chat_assistants": content_messages,
                "api_key": project_api_key,
                "model": assistant_model,
                "project_id": project["id"],
                "menu_id": session["menu_id"],
                "session_id": session["id"],
                "session_uid": str(session_uid),
                "chat_id": user_chat.id,
                "chat_uid": user_chat.uid,
                "generate_prompt": schema.generate_prompt,
                "attachments": [
                    {"uid": a["uid"], "id": a["id"], "sourceable_type": sourceable_types[a["type"]]}
                    for a in user_attachments
                ],
            }
            await self.db.commit()
            send_chat_insertion("success", str(session_uid), user_chat_uid)
            # PRE compaction first; the compact consumer hands the message over to the chat queue afterwards
            await publish_message({**rmq_message, "compact_type": COMPACT_PRE}, COMPACT_QUEUE_NAME)
            response.data = user_chat_uid
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/chat-assistants/{session_uid}/set-archieve",
        summary="Archieve or unarchieve chat session.",
        description=(
            "Toggles the session archive state: sets `archieved_at` to now when it is empty, and clears it when it is already filled. Only the session's creator can do this: an unknown session returns not found, and another user's session returns 403. Returns the updated session, where `action.can_set_archieve` reflects the new state."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_archieve_chat_session(
        self, session_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(
                    DfEngineChatSessions.id,
                    DfEngineChatSessions.uid,
                    DfEngineChatSessions.topic,
                    DfEngineChatSessions.created_by,
                    DfEngineChatSessions.created_at,
                    DfEngineChatSessions.updated_at,
                    DfEngineChatSessions.archieved_at,
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                raise AuthorizationError(message="chat_session_archieve_not_owner")

            new_archieved_at = None if session["archieved_at"] else local_time()
            await self.db.execute(
                update(DfEngineChatSessions)
                .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                .values(archieved_at=new_archieved_at)
            )
            await self.db.flush()
            setting = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),  # type: ignore
                raise_if_null=False,
            )
            chat_assistant_settings = ChatAssistantSettings(**((setting or {}).get("value") or {}))
            stats = await self.chat_assistant_repo.get_session_stats([session["id"]])
            response.data = ChatSession.format(
                {**session, **stats.get(session["id"], {}), "archieved_at": new_archieved_at}, chat_assistant_settings
            ).model_dump()
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/chat-assistants/{session_uid}/resend/{chat_uid}",
        summary="Resend a chat message.",
        description=(
            "Sends a user message that did not get an answer again. `chat_uid` is the user message whose `action.can_resend` is true (its status code is not 200: blocked by the guardrail, or the assistant failed). The failed message and its error reply stay in the chat; a new copy of the message (same text and files) is stored and queued like in a new session, and the assistant sees the conversation as it was right before the failed message. Prompt guardrails run first when they are active, then the assistant answers, and a `chat-response` push announces the reply. Only the session's creator can do this; an archived session, or one that already holds the maximum number of messages, is rejected. Returns the uid of the new message."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_resend_chat_inside_chat_session(
        self, session_uid: UUID = Path(...), chat_uid: UUID = Path(...)
    ) -> Response:
        response = Response()
        limit_api_key = None
        assistant_model = None
        prompt_guardrails = None
        global_project_settings = None
        chat_assistant_settings = None
        project_setting = None
        project_api_key = None
        prompt_validations = []
        log_prefix = f"[chat-assistant:resend] user={self.user['user_id']} session={session_uid} chat={chat_uid}"
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions,),
                options=(
                    load_only(
                        DfEngineChatSessions.id,  # type: ignore
                        DfEngineChatSessions.uid,  # type: ignore
                        DfEngineChatSessions.created_by,  # type: ignore
                        DfEngineChatSessions.archieved_at,  # type: ignore
                        DfEngineChatSessions.is_compacting,  # type: ignore
                        DfEngineChatSessions.project_id,  # type: ignore
                        DfEngineChatSessions.menu_id,  # type: ignore
                    ),
                    selectinload(DfEngineChatSessions.chat_assistants).options(  # type: ignore
                        load_only(
                            DfEngineChatAssistants.id,  # type: ignore
                            DfEngineChatAssistants.uid,  # type: ignore
                            DfEngineChatAssistants.role,  # type: ignore
                            DfEngineChatAssistants.content,  # type: ignore
                            DfEngineChatAssistants.status_code,  # type: ignore
                        ),
                        selectinload(DfEngineChatAssistants.chat_references)  # type: ignore
                        .selectinload(DfEngineChatReferences.attachment)  # type: ignore
                        .options(
                            selectinload(DfEngineAttachments.upload_file),  # type: ignore
                            selectinload(DfEngineAttachments.generation_result),  # type: ignore
                        ),
                    ),
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                logging.warning(f"{log_prefix} not the creator (owner={session['created_by']})")
                raise AuthorizationError(message="chat_assistant_not_owner")
            if session["archieved_at"]:
                raise DataValidationError(message="chat_assistant_archived")
            if session["is_compacting"]:
                logging.warning(f"{log_prefix} chat is being compacted")
                raise DataValidationError(message="chat_assistant_compacting_in_progress")

            history_rows = session["chat_assistants"]

            # The message to resend: a user message of this chat that did not get an answer
            target = next((row for row in history_rows if row["uid"] == str(chat_uid)), None)
            if target is None:
                raise DataNotFoundError(message="chat_assistant_not_found")
            if target["role"] != "user" or (target["status_code"] or 200) == 200:
                logging.warning(
                    f"{log_prefix} not resendable: role={target['role']} status_code={target['status_code']}"
                )
                raise DataValidationError(message="chat_assistant_not_resendable")

            # Same project / key / cost checks as a new session, on every message
            # Load admin settings (assistant model, guardrails, global class limits, chat limits)
            admin_settings = await self.admin_repo.get_setting(
                filters=(
                    DfEngineSettings.key.in_(  # type: ignore
                        ["assistant_model", "prompt_guardrails", "project_class_limitations", "chat_assistant_settings"]
                    ),
                ),
                fetch_one=False,
            )
            for setting in admin_settings:
                if setting["key"] == "assistant_model":
                    assistant_model = setting["value"]
                if setting["key"] == "prompt_guardrails":
                    prompt_guardrails = setting["value"]
                if setting["key"] == "project_class_limitations":
                    global_project_settings = setting["value"]
                if setting["key"] == "chat_assistant_settings":
                    chat_assistant_settings = setting["value"]

            # Assistant model must be configured
            if not assistant_model:
                logging.warning(f"{log_prefix} assistant_model is not configured in admin settings")
                raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

            # Chat limits must be configured (admin settings: max messages and max distinct files per chat)
            if not chat_assistant_settings:
                logging.warning(f"{log_prefix} chat_assistant_settings is not configured in admin settings")
                raise DataValidationError(message="chat_assistant_settings_not_configured")

            # A chat holds a limited number of successful messages (the user's and the assistant's; failed ones and
            # system prompts are not counted)
            max_chat_messages = chat_assistant_settings["max_chat_messages"]
            total_messages = sum(
                1 for row in history_rows if row["role"] in ("user", "assistant") and (row["status_code"] or 200) == 200
            )
            if total_messages >= max_chat_messages:
                logging.warning(f"{log_prefix} message limit reached: {total_messages}/{max_chat_messages}")
                raise DataValidationError(message="chat_assistant_limit_reached", context={"max": max_chat_messages})

            # Load project with its PICs, their main API keys, and approved transfers
            project = await self.project_repo.get_project(
                filters=(Projects.id == session["project_id"],),
                columns=(Projects,),
                options=(
                    load_only(Projects.id, Projects.status, Projects.project_class_id),  # type: ignore
                    selectinload(Projects.project_setting).load_only(  # type: ignore
                        DfEngineProjectSettings.token_usage_limit,  # type: ignore
                        DfEngineProjectSettings.token_limit_threshold,  # type: ignore
                    ),
                    selectinload(Projects.project_person_in_charges)  # type: ignore
                    .load_only(
                        ProjectPersonInCharges.pic_id,  # type: ignore
                        ProjectPersonInCharges.is_lead,  # type: ignore
                    )
                    .selectinload(ProjectPersonInCharges.pic)  # type: ignore
                    .load_only(Employees.boss_id, Employees.nickname)  # type: ignore
                    .selectinload(
                        Employees.api_keys.and_(DfEngineApiKeys.is_main.is_(True))  # type: ignore
                    )
                    .load_only(
                        DfEngineApiKeys.employee_id,  # type: ignore
                        DfEngineApiKeys.key,  # type: ignore
                    ),
                    selectinload(
                        Projects.transfer_team_members.and_(TransferTeamMembers.status == 2)  # type: ignore
                    ).load_only(
                        TransferTeamMembers.employee_id,  # type: ignore
                        TransferTeamMembers.requested_by,  # type: ignore
                    ),
                ),
            )

            logging.info(
                f"{log_prefix} project loaded: id={project['id']} status={project['status']} "
                f"class_id={project['project_class_id']} "
                f"pics={len(project['project_person_in_charges'])} "
                f"approved_transfers={len(project['transfer_team_members'])}"
            )

            # Project must have a class (drives the token limit)
            if not project["project_class_id"]:
                logging.warning(f"{log_prefix} project has no project class")
                raise DataValidationError(message="project_class_not_assigned")

            # Project must be ongoing
            if project["status"] != PROJECT_STATUS_ONGOING:
                logging.warning(f"{log_prefix} project status={project['status']} is not ongoing")
                raise DataValidationError(
                    message="project_action_requires_ongoing",
                    context={"action": "Chat assistant"},
                )

            # Project must have at least one PIC
            if not project["project_person_in_charges"]:
                logging.warning(f"{log_prefix} project has no PIC")
                raise DataValidationError(message="project_pic_not_assigned")

            # Project must have exactly one lead
            project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
            if not project_leads:
                logging.warning(f"{log_prefix} project has no lead PIC")
                raise DataValidationError(message="project_lead_not_assigned")

            if len(project_leads) > 1:
                logging.warning(
                    f"{log_prefix} project has {len(project_leads)} leads: "
                    f"pic_ids={[lead['pic_id'] for lead in project_leads]}"
                )
                raise DataValidationError(
                    message="project_lead_multiple",
                    context={"total_lead": len(project_leads)},
                )

            # Lead must have exactly one main API key
            project_lead = project_leads[0]
            lead_pic = project_lead["pic"]
            if not lead_pic["api_keys"]:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
                )
                raise DataValidationError(
                    message="project_lead_api_key_not_found",
                    context={"nickname": lead_pic["nickname"]},
                )

            if len(lead_pic["api_keys"]) > 1:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
                    f"{len(lead_pic['api_keys'])} main API keys"
                )
                raise DataValidationError(
                    message="project_lead_api_key_multiple",
                    context={"nickname": lead_pic["nickname"], "total_key": len(lead_pic["api_keys"])},
                )

            # Main API key per PIC, keyed by employee id
            pic_api_keys = {
                pic["pic_id"]: pic["pic"]["api_keys"][0]
                for pic in project["project_person_in_charges"]
                if pic["pic"]["api_keys"]
            }
            lead_api_key = lead_pic["api_keys"][0]
            logging.info(
                f"{log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
                f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
            )

            # Token limit: project setting first, else the global limit of the project class
            project_setting = project["project_setting"]
            if project_setting:
                limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
                limit_source = "project_setting"
            else:
                if not global_project_settings:
                    logging.warning(f"{log_prefix} no project setting and no global project class limitations")
                    raise DataValidationError(message="global_project_setting_not_configured")
                for setting in global_project_settings:
                    if setting["id"] == project["project_class_id"]:
                        limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                        break
                else:
                    logging.warning(f"{log_prefix} no global limit for project_class_id={project['project_class_id']}")
                    raise DataValidationError(message="project_class_limitation_not_found")
                limit_source = f"global_class_{project['project_class_id']}"
            logging.info(f"{log_prefix} token limit={limit_api_key} source={limit_source}")

            # Load the current user with their employee
            get_user = await self.user_repo.get_user(
                filters=(Users.id == self.user["user_id"],),
                columns=(Users,),
                options=(
                    load_only(Users.id),  # type: ignore
                    selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
                ),
            )

            # User must be registered as an employee
            if not get_user["employees"]:
                logging.warning(f"{log_prefix} user has no linked employee")
                raise DataValidationError(message="employee_not_found")

            employee_id = get_user["employees"]["id"]
            boss_id = get_user["employees"]["boss_id"]

            # Own key: the user is a PIC on this project (e.g. PM or Director)
            key_source = "own"
            project_api_key = pic_api_keys.get(employee_id)

            # Transferred: the user was moved into this project, so use the requester's key
            if not project_api_key:
                requested_by_map = {
                    member["employee_id"]: member["requested_by"] for member in project["transfer_team_members"]
                }
                if employee_id in requested_by_map:
                    project_api_key = pic_api_keys.get(requested_by_map[employee_id])
                    key_source = f"transfer_requester_{requested_by_map[employee_id]}"

            # Boss: use the user's direct boss's key
            if not project_api_key and boss_id:
                project_api_key = pic_api_keys.get(boss_id)
                key_source = f"boss_{boss_id}"

            # Lead: use the project lead's key as the final fallback
            if not project_api_key:
                project_api_key = lead_api_key
                key_source = f"lead_{lead_pic['id']}"

            logging.info(
                f"{log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
                f"source={key_source} key_owner={project_api_key['employee_id']}"
            )

            # Chat cost already spent on this project
            chat_cost = await self.chat_assistant_repo.get_chat_assistant(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineChatAssistants.cost), 0).label("total_cost"),
                ),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            chat_spent = chat_cost["total_cost"] if chat_cost else 0

            # Generation cost already spent on this project
            generation_cost = await self.generation_repo.get_generation(
                columns=(
                    DfEngineGenerations.project_id,
                    func.coalesce(func.sum(DfEngineGenerations.cost), 0).label("total_cost"),
                ),
                filters=(DfEngineGenerations.project_id == project["id"],),
                group_by=(DfEngineGenerations.project_id,),
                raise_if_null=False,
            )
            generation_spent = generation_cost["total_cost"] if generation_cost else 0

            # Guardrail cost already spent on this project (a validation belongs to a chat message, which belongs to a session)
            guardrail_cost = await self.guardrail_validation_repo.get_guardrail_validation(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0).label("total_cost"),
                ),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),
                ),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            guardrail_spent = guardrail_cost["total_cost"] if guardrail_cost else 0

            total_spent = chat_spent + generation_spent + guardrail_spent
            logging.info(
                f"{log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
                f"guardrail={guardrail_spent} total={total_spent}"
            )

            # Project must still be within its cost limit
            if total_spent > limit_api_key:
                logging.warning(
                    f"{log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
                )
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "chat assistant",
                        "spent": f"${total_spent:.2f}",
                        "limit": f"${limit_api_key:.2f}",
                    },
                )

            # Keep only the guardrail types this chat should validate against
            if prompt_guardrails:
                for prompt in prompt_guardrails:
                    if prompt["type"] in CHAT_GUARDRAIL_TYPES:
                        prompt_validations.append(prompt)

            logging.info(f"{log_prefix} guardrails to validate: {[prompt['type'] for prompt in prompt_validations]}")

            # The files of the failed message are already part of this chat, so the file limit does not change.
            # The model sees the conversation as it was right before the failed message (later messages are left out).
            rows_before = [row for row in history_rows if row["id"] < target["id"]]
            target_files = [ChatAttachment.format(ref["attachment"]) for ref in target["chat_references"]]

            # A video needs a model that reads video; a model that doesn't list its modalities is let through
            if any(is_video(file.path) for file in target_files):
                model_option = await self.model_option_repo.get_model(
                    columns=(DfEngineModelOptions.id, DfEngineModelOptions.architecture),
                    filters=(DfEngineModelOptions.id == assistant_model["id"],),  # type: ignore
                    raise_if_null=False,
                )
                modalities = ((model_option or {}).get("architecture") or {}).get("input_modalities")
                if modalities and "video" not in modalities:
                    logging.warning(f"{log_prefix} assistant model can't read video: modalities={modalities}")
                    raise DataValidationError(message="chat_assistant_video_not_supported")

            # A new copy of the message goes at the end of the chat; the failed one and its error reply stay as they are
            user_chat = DfEngineChatAssistants(
                session_id=session["id"],
                role="user",
                model_id=assistant_model["id"],
                apikeyable_id=project_api_key["id"],
                apikeyable_type=DfEngineApiKeys.__name__,
                created_by=self.user["user_id"],
                content=target["content"],
            )
            try:
                self.db.add_all([user_chat])
                await self.db.flush()
            except Exception:
                logging.error(f"{log_prefix} could not insert chat rows\n{traceback.format_exc()}")
                send_chat_insertion("failed", str(session_uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )
            user_chat_uid = user_chat.uid

            try:
                if target["chat_references"]:
                    attachments = [
                        DfEngineAttachments(
                            sourceable_id=ref["attachment"]["sourceable_id"],
                            sourceable_type=ref["attachment"]["sourceable_type"],
                        )
                        for ref in target["chat_references"]
                    ]
                    self.db.add_all(attachments)
                    await self.db.flush()
                    self.db.add_all(
                        [DfEngineChatReferences(chat_id=user_chat.id, attachment_id=att.id) for att in attachments]
                    )
                await self.db.execute(
                    update(DfEngineChatSessions)
                    .where(DfEngineChatSessions.id == session["id"])  # type: ignore
                    .values(updated_at=local_time())
                )
                await self.db.flush()
            except Exception:
                logging.error(
                    f"{log_prefix} could not save attachments or update the session\n{traceback.format_exc()}"
                )
                send_chat_insertion("failed", str(session_uid))
                raise ServiceError(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed"
                )

            logging.info(
                f"{log_prefix} message saved: chat_id={user_chat.id} resent_chat_id={target['id']} "
                f"history_rows={len(rows_before)} attachments={len(target_files)}"
            )

            user_message = Message.build(
                "user",
                target["content"],
                [Attachment(uid=a.uid, url=a.path, source=a.type) for a in target_files],  # type: ignore
            ).to_payload()
            guardrail_messages = []
            if prompt_validations:
                guardrail_messages = [
                    Message.build("system", text).to_payload()
                    for text in (PROMPT_VALIDATION_INSTRUCTION.strip(), *(v["instruction"] for v in prompt_validations))
                ]
                guardrail_messages.append(user_message)

            content_messages = [user_message]

            rmq_message = {
                "lang": current_lang.get(),
                "user_id": self.user["user_id"],
                "prompt_validations": guardrail_messages,
                "chat_assistants": content_messages,
                "api_key": project_api_key,
                "model": assistant_model,
                "project_id": project["id"],
                "menu_id": session["menu_id"],
                "session_id": session["id"],
                "session_uid": str(session_uid),
                "chat_id": user_chat.id,
                "chat_uid": user_chat.uid,
                "attachments": [
                    {
                        "uid": ((ref["attachment"]["upload_file"] or ref["attachment"]["generation_result"])["uid"]),
                        "id": ref["attachment"]["sourceable_id"],
                        "sourceable_type": ref["attachment"]["sourceable_type"],
                    }
                    for ref in target["chat_references"]
                ],
            }
            await self.db.commit()
            send_chat_insertion("success", str(session_uid), user_chat_uid)
            # PRE compaction first; the compact consumer hands the message over to the chat queue afterwards
            await publish_message({**rmq_message, "compact_type": COMPACT_PRE}, COMPACT_QUEUE_NAME)
            response.data = user_chat_uid
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/chat-assistants/{session_uid}/transfer-knowledge",
        summary="Transfer a chat's knowledge into a new session.",
        description=(
            "Starts a new chat session that carries on from this one, for a chat that is close to its message limit. It only opens once the chat holds at least 80% of the maximum number of messages; before that it answers 422 with `current_total_message`, `minimum_allowed_total_message` and `max_total_message`. The assistant summarises the conversation (in one call when it fits the model, otherwise in several), and the summary is stored as a system message of the new session, so the new chat starts from it. The new session also keeps this chat's system prompts and settings. Prompt guardrails are not run. Returns the new session `uid` right away; a `chat-response` push on the new session announces when the summary is ready (or that it failed, in which case the new session is archived). Only the session's creator can do this."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Chat Assistants"],
        response_model=Response,
    )
    async def chat_assistants_with_session_uid_to_transfer_knowledge(self, session_uid: UUID = Path(...)) -> Response:
        response = Response()
        limit_api_key = None
        assistant_model = None
        global_project_settings = None
        project_setting = None
        project_api_key = None
        log_prefix = f"[chat-assistant:transfer] user={self.user['user_id']} session={session_uid}"
        try:
            session = await self.chat_session_repo.get_chat_session(
                columns=(DfEngineChatSessions,),
                options=(
                    load_only(
                        DfEngineChatSessions.id,  # type: ignore
                        DfEngineChatSessions.uid,  # type: ignore
                        DfEngineChatSessions.topic,  # type: ignore
                        DfEngineChatSessions.created_by,  # type: ignore
                        DfEngineChatSessions.project_id,  # type: ignore
                        DfEngineChatSessions.menu_id,  # type: ignore
                        DfEngineChatSessions.is_compacting,  # type: ignore
                    ),
                    selectinload(DfEngineChatSessions.chat_assistants).options(  # type: ignore
                        load_only(
                            DfEngineChatAssistants.id,  # type: ignore
                            DfEngineChatAssistants.role,  # type: ignore
                            DfEngineChatAssistants.content,  # type: ignore
                            DfEngineChatAssistants.status_code,  # type: ignore
                        ),
                    ),
                ),
                filters=(DfEngineChatSessions.uid == str(session_uid),),
                context={"uid": str(session_uid)},
            )
            if session["created_by"] != self.user["user_id"]:  # type: ignore
                logging.warning(f"{log_prefix} not the creator (owner={session['created_by']})")
                raise AuthorizationError(message="chat_assistant_not_owner")

            # An archived chat can still be transferred
            history_rows = session["chat_assistants"]

            # Guards: the chat must be full (successful messages) and its latest summary must be ready
            chat_assistant_settings = await self.admin_repo.get_setting(
                filters=(DfEngineSettings.key == "chat_assistant_settings",),
                raise_if_null=False,
            )
            if not chat_assistant_settings or not chat_assistant_settings["value"]:
                logging.warning(f"{log_prefix} chat_assistant_settings is not configured in admin settings")
                raise DataValidationError(message="chat_assistant_settings_not_configured")
            total_success = sum(
                1 for row in history_rows if row["role"] in ("user", "assistant") and (row["status_code"] or 200) == 200
            )
            check_transfer_allowed(
                total_success=total_success,
                max_messages=chat_assistant_settings["value"]["max_chat_messages"],
                is_compacting=session["is_compacting"],
                has_summary=await get_latest_compact(self.db, session["id"]) is not None,
            )

            # Same project / key / cost checks as continue (no guardrail: a transfer never runs one)
            # Load admin settings (assistant model, global class limits)
            admin_settings = await self.admin_repo.get_setting(
                filters=(
                    DfEngineSettings.key.in_(  # type: ignore
                        ["assistant_model", "project_class_limitations"]
                    ),
                ),
                fetch_one=False,
            )
            for setting in admin_settings:
                if setting["key"] == "assistant_model":
                    assistant_model = setting["value"]
                if setting["key"] == "project_class_limitations":
                    global_project_settings = setting["value"]

            # Assistant model must be configured
            if not assistant_model:
                logging.warning(f"{log_prefix} assistant_model is not configured in admin settings")
                raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

            # Load project with its PICs, their main API keys, and approved transfers
            project = await self.project_repo.get_project(
                filters=(Projects.id == session["project_id"],),
                columns=(Projects,),
                options=(
                    load_only(Projects.id, Projects.status, Projects.project_class_id),  # type: ignore
                    selectinload(Projects.project_setting).load_only(  # type: ignore
                        DfEngineProjectSettings.token_usage_limit,  # type: ignore
                        DfEngineProjectSettings.token_limit_threshold,  # type: ignore
                    ),
                    selectinload(Projects.project_person_in_charges)  # type: ignore
                    .load_only(
                        ProjectPersonInCharges.pic_id,  # type: ignore
                        ProjectPersonInCharges.is_lead,  # type: ignore
                    )
                    .selectinload(ProjectPersonInCharges.pic)  # type: ignore
                    .load_only(Employees.boss_id, Employees.nickname)  # type: ignore
                    .selectinload(
                        Employees.api_keys.and_(DfEngineApiKeys.is_main.is_(True))  # type: ignore
                    )
                    .load_only(
                        DfEngineApiKeys.employee_id,  # type: ignore
                        DfEngineApiKeys.key,  # type: ignore
                    ),
                    selectinload(
                        Projects.transfer_team_members.and_(TransferTeamMembers.status == 2)  # type: ignore
                    ).load_only(
                        TransferTeamMembers.employee_id,  # type: ignore
                        TransferTeamMembers.requested_by,  # type: ignore
                    ),
                ),
            )

            logging.info(
                f"{log_prefix} project loaded: id={project['id']} status={project['status']} "
                f"class_id={project['project_class_id']} "
                f"pics={len(project['project_person_in_charges'])} "
                f"approved_transfers={len(project['transfer_team_members'])}"
            )

            # Project must have a class (drives the token limit)
            if not project["project_class_id"]:
                logging.warning(f"{log_prefix} project has no project class")
                raise DataValidationError(message="project_class_not_assigned")

            # Project must be ongoing
            if project["status"] != PROJECT_STATUS_ONGOING:
                logging.warning(f"{log_prefix} project status={project['status']} is not ongoing")
                raise DataValidationError(
                    message="project_action_requires_ongoing",
                    context={"action": "Chat assistant"},
                )

            # Project must have at least one PIC
            if not project["project_person_in_charges"]:
                logging.warning(f"{log_prefix} project has no PIC")
                raise DataValidationError(message="project_pic_not_assigned")

            # Project must have exactly one lead
            project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
            if not project_leads:
                logging.warning(f"{log_prefix} project has no lead PIC")
                raise DataValidationError(message="project_lead_not_assigned")

            if len(project_leads) > 1:
                logging.warning(
                    f"{log_prefix} project has {len(project_leads)} leads: "
                    f"pic_ids={[lead['pic_id'] for lead in project_leads]}"
                )
                raise DataValidationError(
                    message="project_lead_multiple",
                    context={"total_lead": len(project_leads)},
                )

            # Lead must have exactly one main API key
            project_lead = project_leads[0]
            lead_pic = project_lead["pic"]
            if not lead_pic["api_keys"]:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
                )
                raise DataValidationError(
                    message="project_lead_api_key_not_found",
                    context={"nickname": lead_pic["nickname"]},
                )

            if len(lead_pic["api_keys"]) > 1:
                logging.warning(
                    f"{log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
                    f"{len(lead_pic['api_keys'])} main API keys"
                )
                raise DataValidationError(
                    message="project_lead_api_key_multiple",
                    context={"nickname": lead_pic["nickname"], "total_key": len(lead_pic["api_keys"])},
                )

            # Main API key per PIC, keyed by employee id
            pic_api_keys = {
                pic["pic_id"]: pic["pic"]["api_keys"][0]
                for pic in project["project_person_in_charges"]
                if pic["pic"]["api_keys"]
            }
            lead_api_key = lead_pic["api_keys"][0]
            logging.info(
                f"{log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
                f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
            )

            # Token limit: project setting first, else the global limit of the project class
            project_setting = project["project_setting"]
            if project_setting:
                limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
                limit_source = "project_setting"
            else:
                if not global_project_settings:
                    logging.warning(f"{log_prefix} no project setting and no global project class limitations")
                    raise DataValidationError(message="global_project_setting_not_configured")
                for setting in global_project_settings:
                    if setting["id"] == project["project_class_id"]:
                        limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                        break
                else:
                    logging.warning(f"{log_prefix} no global limit for project_class_id={project['project_class_id']}")
                    raise DataValidationError(message="project_class_limitation_not_found")
                limit_source = f"global_class_{project['project_class_id']}"
            logging.info(f"{log_prefix} token limit={limit_api_key} source={limit_source}")

            # There must be something to summarise: at least one answered message
            transcript_blocks = build_transcript(history_rows, TRANSFER_KNOWLEDGE_MAX_MESSAGE_CHARS)
            if not transcript_blocks:
                raise DataValidationError(message="chat_assistant_nothing_to_transfer")

            # Load the current user with their employee
            get_user = await self.user_repo.get_user(
                filters=(Users.id == self.user["user_id"],),
                columns=(Users,),
                options=(
                    load_only(Users.id),  # type: ignore
                    selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
                ),
            )

            # User must be registered as an employee
            if not get_user["employees"]:
                logging.warning(f"{log_prefix} user has no linked employee")
                raise DataValidationError(message="employee_not_found")

            employee_id = get_user["employees"]["id"]
            boss_id = get_user["employees"]["boss_id"]

            # Own key: the user is a PIC on this project (e.g. PM or Director)
            key_source = "own"
            project_api_key = pic_api_keys.get(employee_id)

            # Transferred: the user was moved into this project, so use the requester's key
            if not project_api_key:
                requested_by_map = {
                    member["employee_id"]: member["requested_by"] for member in project["transfer_team_members"]
                }
                if employee_id in requested_by_map:
                    project_api_key = pic_api_keys.get(requested_by_map[employee_id])
                    key_source = f"transfer_requester_{requested_by_map[employee_id]}"

            # Boss: use the user's direct boss's key
            if not project_api_key and boss_id:
                project_api_key = pic_api_keys.get(boss_id)
                key_source = f"boss_{boss_id}"

            # Lead: use the project lead's key as the final fallback
            if not project_api_key:
                project_api_key = lead_api_key
                key_source = f"lead_{lead_pic['id']}"

            logging.info(
                f"{log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
                f"source={key_source} key_owner={project_api_key['employee_id']}"
            )

            # Chat cost already spent on this project
            chat_cost = await self.chat_assistant_repo.get_chat_assistant(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineChatAssistants.cost), 0).label("total_cost"),
                ),
                joins=((DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            chat_spent = chat_cost["total_cost"] if chat_cost else 0

            # Generation cost already spent on this project
            generation_cost = await self.generation_repo.get_generation(
                columns=(
                    DfEngineGenerations.project_id,
                    func.coalesce(func.sum(DfEngineGenerations.cost), 0).label("total_cost"),
                ),
                filters=(DfEngineGenerations.project_id == project["id"],),
                group_by=(DfEngineGenerations.project_id,),
                raise_if_null=False,
            )
            generation_spent = generation_cost["total_cost"] if generation_cost else 0

            # Guardrail cost already spent on this project (a validation belongs to a chat message, which belongs to a session)
            guardrail_cost = await self.guardrail_validation_repo.get_guardrail_validation(
                columns=(
                    DfEngineChatSessions.project_id,
                    func.coalesce(func.sum(DfEngineGuardrailValidations.cost), 0).label("total_cost"),
                ),
                joins=(
                    (
                        DfEngineChatAssistants,
                        and_(
                            DfEngineChatAssistants.id == DfEngineGuardrailValidations.sourceable_id,  # type: ignore
                            DfEngineGuardrailValidations.sourceable_type == DfEngineChatAssistants.__name__,  # type: ignore
                        ),
                    ),
                    (DfEngineChatSessions, DfEngineChatSessions.id == DfEngineChatAssistants.session_id),
                ),
                filters=(DfEngineChatSessions.project_id == project["id"],),
                group_by=(DfEngineChatSessions.project_id,),
                raise_if_null=False,
            )
            guardrail_spent = guardrail_cost["total_cost"] if guardrail_cost else 0

            total_spent = chat_spent + generation_spent + guardrail_spent
            logging.info(
                f"{log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
                f"guardrail={guardrail_spent} total={total_spent}"
            )

            # Project must still be within its cost limit
            if total_spent > limit_api_key:
                logging.warning(
                    f"{log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
                )
                raise DataValidationError(
                    message="project_cost_limit_exceeded",
                    context={
                        "action": "chat assistant",
                        "spent": f"${total_spent:.2f}",
                        "limit": f"${limit_api_key:.2f}",
                    },
                )

            # Create the new session: same project, menu, feature and topic
            new_session = DfEngineChatSessions(
                topic=session["topic"],
                menu_id=session["menu_id"],
                project_id=session["project_id"],
                created_by=self.user["user_id"],
            )
            self.db.add(new_session)
            await self.db.flush()
            new_session_uid = new_session.uid
            logging.info(f"{log_prefix} new session created: uid={new_session_uid}")

            # The new chat keeps the old one's system prompts (rules, feature prompts, params), in order
            system_chats = [
                DfEngineChatAssistants(
                    session_id=new_session.id,
                    role="system",
                    model_id=assistant_model["id"],
                    apikeyable_id=project_api_key["id"],
                    apikeyable_type=DfEngineApiKeys.__name__,
                    content=row["content"],
                )
                for row in history_rows
                if row["role"] == "system"
            ]
            self.db.add_all(system_chats)
            await self.db.flush()

            rmq_message = {
                "type": "transfer_knowledge",
                "lang": current_lang.get(),
                "user_id": self.user["user_id"],
                "api_key": project_api_key,
                "model": assistant_model,
                "project_id": project["id"],
                "menu_id": session["menu_id"],
                "session_id": new_session.id,
                "session_uid": new_session_uid,
                "from_session_uid": str(session_uid),
                "transcript_blocks": transcript_blocks,
                "single_call_max_tokens": TRANSFER_KNOWLEDGE_SINGLE_CALL_MAX_TOKENS,
                "chunk_tokens": TRANSFER_KNOWLEDGE_CHUNK_TOKENS,
                "max_chunks": TRANSFER_KNOWLEDGE_MAX_CHUNKS,
                "timeout_seconds": TRANSFER_KNOWLEDGE_TIMEOUT_SECONDS,
            }
            await self.db.commit()
            await publish_message(rmq_message)
            response.data = new_session_uid
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response
