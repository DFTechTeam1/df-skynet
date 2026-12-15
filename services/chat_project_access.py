from dataclasses import dataclass
from typing import Any, Optional
from sqlalchemy import and_, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload
from error import DataValidationError
from log import logging
from services.mysql.model import (
    PROJECT_STATUS_ONGOING,
    DfEngineApiKeys,
    DfEngineChatAssistants,
    DfEngineChatSessions,
    DfEngineGenerations,
    DfEngineGuardrailValidations,
    DfEngineProjectSettings,
    Employees,
    ProjectPersonInCharges,
    Projects,
    TransferTeamMembers,
    Users,
)
from services.mysql.model import DfEngineSettings
from services.repository.admin_settings import AdminSettingRepository
from services.repository.bubble_compacts import BubbleCompactRepository
from services.repository.chat_assistants import ChatAssistantRepository
from services.repository.generations import GenerationRepository
from services.repository.guardrail_validations import GuardrailValidationRepository
from services.repository.projects import ProjectRepository
from services.repository.users import UserRepository


async def load_admin_settings(
    admin_repo: AdminSettingRepository, keys: list[str], raise_if_null: bool = True
) -> dict[str, Any]:
    """The admin settings stored under `keys`, as {key: value}; a key that is not stored is left out. With
    `raise_if_null` (the default) none stored at all is a not-found error."""
    rows = await admin_repo.get_setting(
        filters=(DfEngineSettings.key.in_(keys),),  # type: ignore
        fetch_one=False,
        raise_if_null=raise_if_null,
    )
    return {row["key"]: row["value"] for row in rows or []}


@dataclass
class ProjectAccess:
    """What a chat message needs from its project: which API key pays for it and how much the project may still spend."""

    project: dict[str, Any]
    api_key: dict[str, Any]
    limit: float


class ProjectChatAccess:
    """Decides whether a user may spend on a project with the chat assistant, and with whose API key. Used by every
    chat endpoint that makes a model call (continue, transfer knowledge; create and resend can adopt it too)."""

    def __init__(self, db: AsyncSession, user_id: int, log_prefix: str) -> None:
        self.user_id = user_id
        self.log_prefix = log_prefix
        self.project_repo = ProjectRepository(db)
        self.user_repo = UserRepository(db)
        self.chat_assistant_repo = ChatAssistantRepository(db)
        self.generation_repo = GenerationRepository(db)
        self.guardrail_validation_repo = GuardrailValidationRepository(db)
        self.bubble_compact_repo = BubbleCompactRepository(db)

    async def resolve(self, project_id: int, global_project_settings: Optional[list[dict[str, Any]]]) -> ProjectAccess:
        """The project, the API key to bill and the spending limit, or the same validation errors a new session gives:
        no class, not ongoing, no lead or PIC, no key, over its cost limit."""
        project = await self._load_project(project_id)
        self._check_project(project)
        lead_pic, lead_api_key, pic_api_keys = self._resolve_lead(project)
        limit, limit_source = self._token_limit(project, global_project_settings)
        api_key = await self._resolve_api_key(project, lead_pic, lead_api_key, pic_api_keys)
        await self._check_cost_limit(project, limit, limit_source)
        return ProjectAccess(project=project, api_key=api_key, limit=limit)

    async def _load_project(self, project_id: int) -> dict[str, Any]:
        # Load project with its PICs, their main API keys, and approved transfers
        project = await self.project_repo.get_project(
            filters=(Projects.id == project_id,),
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
            f"{self.log_prefix} project loaded: id={project['id']} status={project['status']} "
            f"class_id={project['project_class_id']} "
            f"pics={len(project['project_person_in_charges'])} "
            f"approved_transfers={len(project['transfer_team_members'])}"
        )
        return project

    def _check_project(self, project: dict[str, Any]) -> None:
        # Project must have a class (drives the token limit)
        if not project["project_class_id"]:
            logging.warning(f"{self.log_prefix} project has no project class")
            raise DataValidationError(message="project_class_not_assigned")

        # Project must be ongoing
        if project["status"] != PROJECT_STATUS_ONGOING:
            logging.warning(f"{self.log_prefix} project status={project['status']} is not ongoing")
            raise DataValidationError(
                message="project_action_requires_ongoing",
                context={"action": "Chat assistant"},
            )

        # Project must have at least one PIC
        if not project["project_person_in_charges"]:
            logging.warning(f"{self.log_prefix} project has no PIC")
            raise DataValidationError(message="project_pic_not_assigned")

    def _resolve_lead(
        self, project: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any], dict[int, dict[str, Any]]]:
        # Project must have exactly one lead
        project_leads = [pic for pic in project["project_person_in_charges"] if pic["is_lead"]]
        if not project_leads:
            logging.warning(f"{self.log_prefix} project has no lead PIC")
            raise DataValidationError(message="project_lead_not_assigned")

        if len(project_leads) > 1:
            logging.warning(
                f"{self.log_prefix} project has {len(project_leads)} leads: "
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
                f"{self.log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has no main API key"
            )
            raise DataValidationError(
                message="project_lead_api_key_not_found",
                context={"nickname": lead_pic["nickname"]},
            )

        if len(lead_pic["api_keys"]) > 1:
            logging.warning(
                f"{self.log_prefix} lead pic_id={lead_pic['id']} ({lead_pic['nickname']}) has "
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
            f"{self.log_prefix} lead resolved: pic_id={lead_pic['id']} ({lead_pic['nickname']}) "
            f"lead_key_owner={lead_api_key['employee_id']} pics_with_key={list(pic_api_keys.keys())}"
        )
        return lead_pic, lead_api_key, pic_api_keys

    def _token_limit(
        self, project: dict[str, Any], global_project_settings: Optional[list[dict[str, Any]]]
    ) -> tuple[float, str]:
        # Token limit: project setting first, else the global limit of the project class
        project_setting = project["project_setting"]
        if project_setting:
            limit_api_key = project_setting["token_usage_limit"] * project_setting["token_limit_threshold"]
            limit_source = "project_setting"
        else:
            if not global_project_settings:
                logging.warning(f"{self.log_prefix} no project setting and no global project class limitations")
                raise DataValidationError(message="global_project_setting_not_configured")
            for setting in global_project_settings:
                if setting["id"] == project["project_class_id"]:
                    limit_api_key = setting["token_usage_limit"] * setting["token_limit_threshold"]
                    break
            else:
                logging.warning(f"{self.log_prefix} no global limit for project_class_id={project['project_class_id']}")
                raise DataValidationError(message="project_class_limitation_not_found")
            limit_source = f"global_class_{project['project_class_id']}"
        logging.info(f"{self.log_prefix} token limit={limit_api_key} source={limit_source}")
        return limit_api_key, limit_source

    async def _resolve_api_key(
        self,
        project: dict[str, Any],
        lead_pic: dict[str, Any],
        lead_api_key: dict[str, Any],
        pic_api_keys: dict[int, dict[str, Any]],
    ) -> dict[str, Any]:
        # Load the current user with their employee
        get_user = await self.user_repo.get_user(
            filters=(Users.id == self.user_id,),
            columns=(Users,),
            options=(
                load_only(Users.id),  # type: ignore
                selectinload(Users.employees).load_only(Employees.boss_id),  # type: ignore
            ),
        )

        # User must be registered as an employee
        if not get_user["employees"]:
            logging.warning(f"{self.log_prefix} user has no linked employee")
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
            f"{self.log_prefix} api key resolved: employee_id={employee_id} boss_id={boss_id} "
            f"source={key_source} key_owner={project_api_key['employee_id']}"
        )
        return project_api_key

    async def _check_cost_limit(self, project: dict[str, Any], limit_api_key: float, limit_source: str) -> None:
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

        # Summaries (compaction) cost money too
        compact_spent = await self.bubble_compact_repo.get_project_compact_cost(project["id"])

        total_spent = chat_spent + generation_spent + guardrail_spent + compact_spent
        logging.info(
            f"{self.log_prefix} cost spent on project: chat={chat_spent} generation={generation_spent} "
            f"guardrail={guardrail_spent} compact={compact_spent} total={total_spent}"
        )

        # Project must still be within its cost limit
        if total_spent > limit_api_key:
            logging.warning(
                f"{self.log_prefix} cost limit exceeded: spent={total_spent} limit={limit_api_key} source={limit_source}"
            )
            raise DataValidationError(
                message="project_cost_limit_exceeded",
                context={
                    "action": "chat assistant",
                    "spent": f"${total_spent:.2f}",
                    "limit": f"${limit_api_key:.2f}",
                },
            )
