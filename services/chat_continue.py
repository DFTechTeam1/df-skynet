from dataclasses import dataclass
from typing import Any, Optional
from uuid import UUID
import asyncio
import traceback
from fastapi import status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload
from error import AuthorizationError, DataNotFoundError, DataValidationError, ServiceError
from log import logging
from middlewares.lang import current_lang
from schemas.format.openrouter import Attachment, Message, is_audio, is_image, is_video, unsupported_media
from schemas.payload.chat_assistants import ContinueSessionPayload
from schemas.payload.feature_management import FeatureTypes
from services.chat_project_access import ProjectAccess, ProjectChatAccess, load_admin_settings
from services.chat_limits import count_successful, is_dead_by_compaction, max_turns
from services.compacting import is_locked
from services.mysql import query
from services.mysql.model import (
    DfEngineApiKeys,
    DfEngineAttachments,
    DfEngineChatAssistants,
    DfEngineChatReferences,
    DfEngineChatSessions,
    DfEngineFeaturePromptMappings,
    DfEngineFeatures,
    DfEngineGenerationResults,
    DfEngineModelOptions,
    DfEngineUploadFiles,
)
from services.mysql.model.df_engine_generations import GenerationKinds, DfEngineGenerations
from services.mysql.model.df_engine_upload_files import UploadFileTypes
from services.slack_message import notify_chat_failed
from services.pusher import send_chat_insertion, send_max_conversation_reached
from services.repository.admin_settings import AdminSettingRepository
from services.repository.chat_sessions import ChatSessionRepository
from services.repository.generation_results import GenerationResultRepository
from services.repository.model_options import ModelOptionRepository
from services.repository.uploaded_files import UploadedFileRepository
from services.rmq.handlers.chat_failed import FAILED_STATUS_CODE
from services.rmq.handlers.compact_bubble import mark_session_dead
from services.rmq.publisher import publish_message
from static.variables.chat_assistant import (
    COMPACT_PRE,
    COMPACT_QUEUE_NAME,
    GENERATE_PROMPT_INSTRUCTION,
    PROMPT_VALIDATION_INSTRUCTION,
)
from utils import local_time
from services.image_compress import media_url, remove_temp_files

CHAT_GUARDRAIL_TYPES = ["prompt_injection", "nfsw", "chat_assistant"]
SOURCEABLE_TYPES = {"upload": DfEngineUploadFiles.__name__, "generated": DfEngineGenerationResults.__name__}


@dataclass
class ChatSettings:
    """The admin settings every message needs."""

    assistant_model: dict[str, Any]
    prompt_guardrails: Optional[list[dict[str, Any]]]
    global_project_settings: Optional[list[dict[str, Any]]]
    chat_assistant_settings: dict[str, Any]


class ContinueChatService:
    """Sends a new message into an existing chat session: checks the session, the limits, the project and its API key and
    the attachments, saves the message and queues it for the compact consumer (PRE compaction, then the answer)."""

    def __init__(self, db: AsyncSession, user_id: int, session_uid: UUID) -> None:
        self.db = db
        self.user_id = user_id
        self.session_uid = session_uid
        self.log_prefix = f"[chat-assistant:continue] user={user_id} session={session_uid}"
        self.chat_session_repo = ChatSessionRepository(db)
        self.admin_repo = AdminSettingRepository(db)
        self.uploaded_file_repo = UploadedFileRepository(db)
        self.generation_result_repo = GenerationResultRepository(db)
        self.model_option_repo = ModelOptionRepository(db)
        self.temp_files: list[str] = []  # smaller copies of big images, deleted when the answer is done

    async def run(self, schema: ContinueSessionPayload) -> str:
        """Returns the uid of the user message that was stored."""
        try:
            return await self._run(schema)
        except BaseException:
            remove_temp_files(self.temp_files)  # never queued: nobody else will delete them
            raise

    async def _run(self, schema: ContinueSessionPayload) -> str:
        await self._lock_session()
        session = await self._load_session()
        settings = await self._load_settings()
        self._check_chat_open(session, settings.chat_assistant_settings)
        history_rows = session["chat_assistants"]
        self._check_generate_prompt(schema, history_rows)

        await self._check_message_limit(session, settings.chat_assistant_settings)
        access = await ProjectChatAccess(self.db, self.user_id, self.log_prefix).resolve(
            session["project_id"], settings.global_project_settings
        )

        prompt_validations = self._guardrails_for_chat(settings.prompt_guardrails)
        user_attachments = await self._resolve_attachments(schema, settings.assistant_model)
        self._check_attachment_limit(history_rows, user_attachments, settings.chat_assistant_settings)

        guidelines = await self._guidelines(schema)
        user_chat, user_chat_uid = await self._save_message(
            schema, session, settings.assistant_model, access.api_key, user_attachments, guidelines, history_rows
        )
        message = self._queue_message(
            schema, session, settings.assistant_model, access, user_attachments, prompt_validations, user_chat
        )
        await self._publish(message, user_chat, user_chat_uid)
        return user_chat_uid

    async def _lock_session(self) -> None:
        """Holds the session row until the message is saved, so two messages sent at the same moment are checked one
        after the other: the turn limit cannot be passed by both. It is the first read of the request, so what is read
        after it is current."""
        await self.db.execute(
            select(DfEngineChatSessions.id)  # type: ignore
            .where(DfEngineChatSessions.uid == str(self.session_uid))  # type: ignore
            .with_for_update()
        )

    async def _load_session(self) -> dict[str, Any]:
        """The session with its rows, once it is known to belong to the caller and not to be archived."""
        session = await self.chat_session_repo.get_chat_session(
            columns=(DfEngineChatSessions,),
            options=(
                load_only(
                    DfEngineChatSessions.id,  # type: ignore
                    DfEngineChatSessions.uid,  # type: ignore
                    DfEngineChatSessions.created_by,  # type: ignore
                    DfEngineChatSessions.archieved_at,  # type: ignore
                    DfEngineChatSessions.is_compacting,  # type: ignore
                    DfEngineChatSessions.compact_fail_count,  # type: ignore
                    DfEngineChatSessions.compact_next_attempt_at,  # type: ignore
                    DfEngineChatSessions.is_dead,  # type: ignore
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
                        DfEngineChatAssistants.reply_to_id,  # type: ignore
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
            filters=(DfEngineChatSessions.uid == str(self.session_uid),),
            context={"uid": str(self.session_uid)},
        )
        if session["created_by"] != self.user_id:  # type: ignore
            logging.warning(f"{self.log_prefix} not the creator (owner={session['created_by']})")
            raise AuthorizationError(message="chat_assistant_not_owner")
        if session["archieved_at"]:
            raise DataValidationError(message="chat_assistant_archived")
        return session

    def _check_chat_open(self, session: dict[str, Any], chat_assistant_settings: dict[str, Any]) -> None:
        """A chat takes no message while a compaction runs, once it is dead, or while its failed compactions have it
        locked. A dead chat is either full or out of compaction retries; each has its own message."""
        # Compacting blocks the chat while a run is going; a dead worker's flag is freed by the compact reaper
        if session["is_compacting"]:
            logging.warning(f"{self.log_prefix} chat is being compacted")
            raise DataValidationError(message="chat_assistant_compacting_in_progress")
        if session["is_dead"]:
            if not is_dead_by_compaction(session["compact_fail_count"]):
                logging.warning(f"{self.log_prefix} chat is full")
                send_max_conversation_reached(str(self.session_uid))
                raise DataValidationError(
                    message="chat_assistant_limit_reached",
                    context={"max": chat_assistant_settings["max_chat_messages"]},
                )
            # Dead: the last compaction retry failed, the chat can no longer be continued
            logging.warning(f"{self.log_prefix} chat is dead after failed compactions")
            raise DataValidationError(message="chat_assistant_dead")
        # Locked: the compaction retries are used up and the wait after the last one is still running
        if is_locked(session["compact_fail_count"], session["compact_next_attempt_at"], local_time()):
            logging.warning(f"{self.log_prefix} chat is locked after failed compactions")
            raise DataValidationError(message="chat_assistant_compaction_locked")

    def _check_generate_prompt(self, schema: ContinueSessionPayload, history_rows: list[dict[str, Any]]) -> None:
        # "Yes, write the prompt" only answers a question the assistant asked and nobody answered yet
        if schema.generate_prompt and not any(
            row["role"] == "assistant" and (row["status_code"] or 200) == 200 and row["will_generate_prompt"]
            for row in history_rows
        ):
            logging.warning(f"{self.log_prefix} generate_prompt without a waiting question")
            raise DataValidationError(message="chat_assistant_not_generatable")
        # A "yes" already sent and still unanswered holds the question: a second click is refused, not queued twice.
        # A failed "yes" has its own status_code set, so the user can resend it.
        if schema.generate_prompt:
            rows = sorted(history_rows, key=lambda r: r["id"])
            asked = max(r["id"] for r in rows if r["role"] == "assistant" and r["will_generate_prompt"])
            answered = {r["reply_to_id"] for r in rows if r["role"] == "assistant"}
            if any(
                r["role"] == "user" and r["id"] > asked and (r["status_code"] or 200) == 200 and r["id"] not in answered
                for r in rows
            ):
                logging.warning(f"{self.log_prefix} generate_prompt already in progress")
                raise DataValidationError(message="chat_assistant_generate_in_progress")

    async def _load_settings(self) -> ChatSettings:
        """Admin settings: assistant model, guardrails, global class limits and chat limits. The model and the chat
        limits must be set."""
        stored = await load_admin_settings(
            self.admin_repo,
            ["assistant_model", "prompt_guardrails", "project_class_limitations", "chat_assistant_settings"],
        )
        assistant_model = stored.get("assistant_model")
        prompt_guardrails = stored.get("prompt_guardrails")
        global_project_settings = stored.get("project_class_limitations")
        chat_assistant_settings = stored.get("chat_assistant_settings")

        # Assistant model must be configured
        if not assistant_model:
            logging.warning(f"{self.log_prefix} assistant_model is not configured in admin settings")
            raise DataValidationError(message="default_model_not_configured", context={"model": "assistant"})

        # Chat limits must be configured (admin settings: max messages and max distinct files per chat)
        if not chat_assistant_settings:
            logging.warning(f"{self.log_prefix} chat_assistant_settings is not configured in admin settings")
            raise DataValidationError(message="chat_assistant_settings_not_configured")
        return ChatSettings(assistant_model, prompt_guardrails, global_project_settings, chat_assistant_settings)

    async def _check_message_limit(self, session: dict[str, Any], chat_assistant_settings: dict[str, Any]) -> None:
        """A chat holds `max_turns` successful user messages (see `services/chat_limits.py`); each one gets its reply, so
        the user's and the assistant's bubbles stay equal. A chat that is full but was never marked dead (it filled up
        before the rule existed) is marked now, so it can be transferred."""
        max_chat_messages = chat_assistant_settings["max_chat_messages"]
        total_turns = count_successful(session["chat_assistants"], "user")
        if total_turns >= max_turns(max_chat_messages):
            logging.warning(
                f"{self.log_prefix} message limit reached: {total_turns}/{max_turns(max_chat_messages)} turns"
            )
            await mark_session_dead(self.db, session["id"])
            send_max_conversation_reached(str(self.session_uid))
            raise DataValidationError(message="chat_assistant_limit_reached", context={"max": max_chat_messages})

    def _guardrails_for_chat(self, prompt_guardrails: Optional[list[dict[str, Any]]]) -> list[dict[str, Any]]:
        prompt_validations: list[dict[str, Any]] = []
        if prompt_guardrails:
            for prompt in prompt_guardrails:
                if prompt["type"] in CHAT_GUARDRAIL_TYPES:
                    prompt_validations.append(prompt)

        logging.info(f"{self.log_prefix} guardrails to validate: {[prompt['type'] for prompt in prompt_validations]}")
        return prompt_validations

    async def _resolve_attachments(
        self, schema: ContinueSessionPayload, assistant_model: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """The files the message refers to, each one checked to exist and, for a video, the model checked to read it."""
        uploaded_files = None
        generated_results = None
        # Get attachment uid
        if schema.attachments:
            uploaded_files = [str(a.file_uid) for a in schema.attachments if a.type == "upload"]
            generated_results = [str(a.file_uid) for a in schema.attachments if a.type == "generated"]

        #  Get uploaded files
        if uploaded_files:
            uploaded_files = await self.uploaded_file_repo.get_uploaded_file(
                filters=(
                    DfEngineUploadFiles.uid.in_(uploaded_files),  # type: ignore
                    DfEngineUploadFiles.type.in_([UploadFileTypes.image, UploadFileTypes.video, UploadFileTypes.audio]),  # type: ignore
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
            f"attachments.{idx}": ["uploaded_file_not_found" if a.type == "upload" else "generation_result_not_found"]
            for idx, a in enumerate(schema.attachments)
            if str(a.file_uid) not in found[a.type]
        }
        if attachment_errors:
            logging.warning(f"{self.log_prefix} attachments not found: {list(attachment_errors)}")
            raise DataNotFoundError(message="file_not_found", error=attachment_errors)

        # Merge both sources into one list; `type` keeps them distinguishable.
        user_attachments = [
            {**f, "type": attachment_type, "path": await media_url(f, self.temp_files)}  # type: ignore
            for attachment_type, files in (("upload", uploaded_files), ("generated", generated_results))
            for f in files or []
        ]

        # A video needs a model that reads video; a model that doesn't list its modalities is let through
        if any(is_video(a["path"]) or is_audio(a["path"]) or is_image(a["path"]) for a in user_attachments):
            model_option = await self.model_option_repo.get_model(
                columns=(DfEngineModelOptions.id, DfEngineModelOptions.architecture),
                filters=(DfEngineModelOptions.id == assistant_model["id"],),  # type: ignore
                raise_if_null=False,
            )
            modalities = ((model_option or {}).get("architecture") or {}).get("input_modalities")
            missing = unsupported_media([a["path"] for a in user_attachments], modalities)
            if missing:
                logging.warning(f"{self.log_prefix} assistant model can't read {missing}: modalities={modalities}")
                raise DataValidationError(
                    message=f"chat_assistant_{missing}_not_supported", context={"accepts": ", ".join(modalities)}
                )
        return user_attachments

    def _check_attachment_limit(
        self,
        history_rows: list[dict[str, Any]],
        user_attachments: list[dict[str, Any]],
        chat_assistant_settings: dict[str, Any],
    ) -> None:
        """A chat may reference a limited number of distinct files; a file used before does not count twice."""
        used_files = {
            (ref["attachment"]["sourceable_type"], ref["attachment"]["sourceable_id"])
            for row in history_rows
            for ref in row["chat_references"]
        }
        chat_files = used_files | {(SOURCEABLE_TYPES[a["type"]], a["id"]) for a in user_attachments}
        max_unique_attachments = chat_assistant_settings["max_unique_attachments"]
        # Only new files are limited: a chat already over a lowered limit can still send text or reuse its files
        if chat_files - used_files and len(chat_files) > max_unique_attachments:
            logging.warning(f"{self.log_prefix} attachment limit reached: {len(chat_files)}/{max_unique_attachments}")
            remaining = max(max_unique_attachments - len(used_files), 0)
            raise DataValidationError(
                message=f"chat_assistant_attachment_limit_{'reached' if remaining else 'full'}",
                context={"max": max_unique_attachments, "used": len(used_files), "remaining": remaining},
            )

    async def _guidelines(self, schema: ContinueSessionPayload) -> list[str]:
        """The enhance_prompt guidelines kept as system rows of this chat (only when the user said yes to the prompt)."""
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
                logging.warning(f"{self.log_prefix} no active feature of type enhance_prompt")
                raise DataNotFoundError(message="enhance_prompt_feature_not_configured")
            guidelines = [
                mapping.df_engine_prompt_templates.prompt
                for mapping in sorted(feature.df_engine_feature_prompt_mappings, key=lambda m: m.id)
                if mapping.df_engine_prompt_templates.is_active
            ]
        return guidelines

    async def _save_message(
        self,
        schema: ContinueSessionPayload,
        session: dict[str, Any],
        assistant_model: dict[str, Any],
        project_api_key: dict[str, Any],
        user_attachments: list[dict[str, Any]],
        guidelines: list[str],
        history_rows: list[dict[str, Any]],
    ) -> tuple[DfEngineChatAssistants, str]:
        """Saves the user message with its guideline rows, attachments and the session's params, in the open transaction."""
        # The chat keeps one params value; a message that sends different ones replaces it
        params_changed = bool(schema.params) and schema.params != session["params"]
        # ponytail: saved as a record only; the worker sends the live guidelines (see create session)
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
            created_by=self.user_id,
            content=schema.content,
        )
        try:
            self.db.add_all([*new_system_chats, user_chat])
            await self.db.flush()
        except Exception:
            logging.error(f"{self.log_prefix} could not insert chat rows\n{traceback.format_exc()}")
            send_chat_insertion("failed", str(self.session_uid))
            raise ServiceError(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed")
        user_chat_uid = user_chat.uid

        try:
            if user_attachments:
                attachments = [
                    DfEngineAttachments(sourceable_id=a["id"], sourceable_type=SOURCEABLE_TYPES[a["type"]])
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
                f"{self.log_prefix} could not save attachments or update the session\n{traceback.format_exc()}"
            )
            send_chat_insertion("failed", str(self.session_uid))
            raise ServiceError(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, message="chat_message_save_failed")

        logging.info(
            f"{self.log_prefix} message saved: chat_id={user_chat.id} history_rows={len(history_rows)} "
            f"attachments={len(user_attachments)} new_system={len(new_system_chats)} params_changed={params_changed}"
        )
        return user_chat, user_chat_uid

    def _queue_message(
        self,
        schema: ContinueSessionPayload,
        session: dict[str, Any],
        assistant_model: dict[str, Any],
        access: ProjectAccess,
        user_attachments: list[dict[str, Any]],
        prompt_validations: list[dict[str, Any]],
        user_chat: DfEngineChatAssistants,
    ) -> dict[str, Any]:
        """What the compact and chat consumers need to compact, check and answer the message."""
        project_api_key, project = access.api_key, access.project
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

        # Only the new message goes here. The worker adds the live system prompts (read from the templates,
        # not the rows saved above), the latest summary and the rows written after it.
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
            "user_id": self.user_id,
            "prompt_validations": guardrail_messages,
            "chat_assistants": content_messages,
            "api_key": project_api_key,
            "model": assistant_model,
            "project_id": project["id"],
            "menu_id": session["menu_id"],
            "session_id": session["id"],
            "session_uid": str(self.session_uid),
            "chat_id": user_chat.id,
            "chat_uid": user_chat.uid,
            "generate_prompt": schema.generate_prompt,
            "temp_files": self.temp_files,
            "attachments": [
                {"uid": a["uid"], "id": a["id"], "sourceable_type": SOURCEABLE_TYPES[a["type"]]}
                for a in user_attachments
            ],
        }
        return rmq_message

    async def _publish(
        self, rmq_message: dict[str, Any], user_chat: DfEngineChatAssistants, user_chat_uid: str
    ) -> None:
        """Commits the message, tells the FE, and queues it. A message that cannot be queued is failed at once, so the
        user can resend it instead of waiting for the reaper."""
        await self.db.commit()
        send_chat_insertion("success", str(self.session_uid), user_chat_uid)
        # PRE compaction first; the compact consumer hands the message over to the chat queue afterwards
        try:
            await publish_message({**rmq_message, "compact_type": COMPACT_PRE}, COMPACT_QUEUE_NAME)
        except ServiceError as exc:
            # The row is saved but never queued: fail it now so the user can resend, not wait for the reaper
            await asyncio.to_thread(notify_chat_failed, rmq_message, exc)
            await self.db.execute(
                update(DfEngineChatAssistants)
                .where(DfEngineChatAssistants.id == user_chat.id)  # type: ignore
                .values(status_code=FAILED_STATUS_CODE)
            )
            await self.db.commit()
            send_chat_insertion("success", str(self.session_uid), user_chat_uid)
            raise
