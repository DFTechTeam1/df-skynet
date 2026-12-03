import traceback
from typing import Optional
from uuid import UUID
from fastapi import status, Path, Query
from fastapi_controller import controller
from sqlalchemy.exc import IntegrityError
from apps.controller.core import CoreDependencies
from schemas.response import Response
from schemas.payload.prompt_template import PromptTemplatePayload
from services.mysql.model import DfEnginePromptTemplates, DfEnginePromptTemplateReferences
from services.redis import get_json, set_json, delete_pattern, CacheKeys
from services.mysql import query
from log import logging
from utils import local_time
from error import ServiceError, BaseError, DataConflictError, DataNotFoundError
from utils.serializer import serialize
from services.prompt_template import PromptTemplateService


prompt_template_service = PromptTemplateService()


class PromptTemplatesController(CoreDependencies):
    @controller.get(
        "/prompt-management/{uid}",
        summary="Detail of a prompt template.",
        description=(
            "Returns one prompt template's full details, active or inactive — the same "
            "information shown for it in the list, including who created and last updated "
            "it and what the current user is allowed to do with it."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Prompt Template Management"],
        response_model=Response,
    )
    async def prompt_template_with_uid_to_fetch_detail_template(
        self,
        uid: UUID = Path(
            ...,
            description="Template UID",
            examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"],
        ),
    ) -> Response:
        response = Response()
        cache_key = CacheKeys()
        try:
            prompt_template_global_cache_key = cache_key.prompt_templates()
            cached_prompt_template_global = await get_json(self.redis, prompt_template_global_cache_key)
            if cached_prompt_template_global:
                template = None
                for record in cached_prompt_template_global:
                    if record["uid"] == str(uid):
                        template = record

                if not template:
                    raise DataNotFoundError(message="prompt_template_not_found")

                logging.info(f"user={self.user['user_id']} fetched prompt template uid={uid} source=list_cache")
                response.data = template
                return response

            prompt_template_detail_cache_key = cache_key.prompt_template_detail(uid)
            cached_prompt_template_detail = await get_json(self.redis, prompt_template_detail_cache_key)
            if cached_prompt_template_detail:
                logging.info(f"user={self.user['user_id']} fetched prompt template uid={uid} source=detail_cache")
                response.data = cached_prompt_template_detail
                return response

            result = await query(
                db=self.db,
                table=DfEnginePromptTemplates,
                options=prompt_template_service.options(),
                filters=(DfEnginePromptTemplates.uid == str(uid),),  # type: ignore
                fetch_one=True,
            )

            if result is None:
                raise DataNotFoundError(message="prompt_template_not_found")

            serialized_record = serialize(result)
            formatted_response = prompt_template_service.format(serialized_record)
            await set_json(self.redis, prompt_template_detail_cache_key, formatted_response)

            logging.info(f"user={self.user['user_id']} fetched prompt template uid={uid} source=db")
            response.data = formatted_response
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.get(
        "/prompt-management",
        summary="List or search prompt templates.",
        description=(
            "Returns every prompt template, newest first, including inactive ones so "
            "they can be reactivated here. Pass `name` to search by template name. Each "
            "template shows who created and last updated it, and what the current user "
            "is allowed to do with it."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Prompt Template Management"],
        response_model=Response,
    )
    async def prompt_template_to_fetch_templates(
        self,
        name: Optional[str] = Query(
            default=None,
            min_length=1,
            description="Search text to filter templates by name (case-insensitive, partial match). Omit to list all.",
            examples=["system-learning"],
        ),
    ) -> Response:
        response = Response()
        cache_key = CacheKeys()
        try:
            prompt_template_global_cache_key = cache_key.prompt_templates()
            cached_prompt_template_global = await get_json(self.redis, prompt_template_global_cache_key)
            if cached_prompt_template_global:
                logging.info(
                    f"user={self.user['user_id']} listed prompt templates source=cache "
                    f"name={name!r} count={len(cached_prompt_template_global)}"
                )
                response.data = cached_prompt_template_global
                return response

            results = await query(
                db=self.db,
                table=DfEnginePromptTemplates,
                options=prompt_template_service.options(),
                filters=(DfEnginePromptTemplates.name.ilike(f"%{name}%"),) if name else None,  # type: ignore
                order_by=(DfEnginePromptTemplates.created_at.desc(),),  # type: ignore
            )

            records = [prompt_template_service.format(record) for record in serialize(results)]
            await set_json(self.redis, prompt_template_global_cache_key, records)
            logging.info(
                f"user={self.user['user_id']} listed prompt templates source=db name={name!r} count={len(records)}"
            )
            response.data = records
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.post(
        "/prompt-management",
        summary="Create a prompt template.",
        description=(
            "Creates a reusable prompt template holding text that can later be wired to a "
            "feature and used as its base prompt. Template names must be unique, though "
            "the actual prompt text can be reused across templates (e.g. cloning one under "
            "a new name). Returns the full, up-to-date template list."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Prompt Template Management"],
        response_model=Response,
    )
    async def prompt_template_to_create_template(self, schema: PromptTemplatePayload) -> Response:
        response = Response()
        cache_key = CacheKeys()
        try:
            prompt_template = DfEnginePromptTemplates(
                name=schema.name,
                description=schema.description,
                is_active=schema.is_active,
                prompt=prompt_template_service.format_prompt(schema.prompt, schema.template_references),
                created_by=int(self.user["user_id"]),
            )
            reference_ids = await prompt_template_service.resolve_reference_ids(self.db, schema.template_references)
            self.db.add(prompt_template)
            try:
                await self.db.flush()
            except IntegrityError:
                raise DataConflictError(message="prompt_template_already_exists")

            for reference_id in reference_ids:
                self.db.add(
                    DfEnginePromptTemplateReferences(main_template_id=prompt_template.id, reference_id=reference_id)
                )
            await self.db.flush()
            # Capture before expire(): reading expired attributes would lazy-load outside a greenlet.
            new_uid = prompt_template.uid
            logging.info(
                f"user={self.user['user_id']} created prompt template uid={new_uid} "
                f"name={prompt_template.name!r} is_active={prompt_template.is_active}"
            )
            self.db.expire(prompt_template)

            new_record = prompt_template_service.format(
                serialize(
                    await query(
                        db=self.db,
                        table=DfEnginePromptTemplates,
                        options=prompt_template_service.options(),
                        filters=(DfEnginePromptTemplates.uid == str(new_uid),),  # type: ignore
                        fetch_one=True,
                    )
                )
            )
            await set_json(
                self.redis,
                cache_key.prompt_template_detail(new_uid),  # type: ignore
                new_record,
            )

            prompt_template_global_cache_key = cache_key.prompt_templates()
            cached_prompt_template_global = await get_json(self.redis, prompt_template_global_cache_key)
            if cached_prompt_template_global is not None:
                records = [new_record, *cached_prompt_template_global]
                logging.info(
                    f"user={self.user['user_id']} appended prompt template uid={new_uid} "
                    f"to list cache count={len(records)}"
                )
            else:
                records = await prompt_template_service.rebuild_response(self.db, self.user["user_id"])

            await set_json(self.redis, prompt_template_global_cache_key, records)
            response.data = records
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.patch(
        "/prompt-management/{uid}",
        summary="Update a prompt template.",
        description=(
            "Replaces a prompt template's full details. Template names must remain "
            "unique. Deactivating a template keeps it in the list, just flagged as "
            "inactive, without breaking its link to any feature it's wired to. Returns "
            "the full, up-to-date template list."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Prompt Template Management"],
        response_model=Response,
    )
    async def prompt_template_to_update_template(
        self,
        schema: PromptTemplatePayload,
        uid: UUID = Path(
            ...,
            description="Template UID.",
            examples=["8d96ff4e-5c35-4329-bd5d-827e2c68599d"],
        ),
    ) -> Response:
        response = Response()
        cache_key = CacheKeys()
        try:
            template = await query(
                db=self.db,
                table=DfEnginePromptTemplates,
                options=prompt_template_service.options(),
                filters=(DfEnginePromptTemplates.uid == str(uid),),  # type: ignore
                fetch_one=True,
            )
            if template is None:
                raise DataNotFoundError(message="prompt_template_not_found")

            reference_ids = await prompt_template_service.resolve_reference_ids(
                self.db, schema.template_references, own_uid=uid
            )
            existing = {ref.reference_id: ref for ref in template.template_references}
            for reference_id, ref in existing.items():
                if reference_id not in reference_ids:
                    template.template_references.remove(ref)
            for reference_id in reference_ids:
                if reference_id not in existing:
                    template.template_references.append(
                        DfEnginePromptTemplateReferences(main_template_id=template.id, reference_id=reference_id)
                    )

            template.name = schema.name
            template.description = schema.description
            template.is_active = schema.is_active
            template.prompt = prompt_template_service.format_prompt(schema.prompt, schema.template_references)
            template.updated_by = int(self.user["user_id"])
            template.updated_at = local_time()

            try:
                await self.db.flush()
            except IntegrityError:
                raise DataConflictError(message="prompt_template_already_exists")

            logging.info(
                f"user={self.user['user_id']} updated prompt template uid={template.uid} "
                f"name={template.name!r} is_active={template.is_active}"
            )

            await delete_pattern(self.redis, cache_key.get_menu_pattern())
            self.db.expire(template)
            updated_template = prompt_template_service.format(
                serialize(
                    await query(
                        db=self.db,
                        table=DfEnginePromptTemplates,
                        options=prompt_template_service.options(),
                        filters=(DfEnginePromptTemplates.uid == str(uid),),  # type: ignore
                        fetch_one=True,
                    )
                )
            )

            # Other templates may reference this one (name shown in their record), so rebuild everything.
            await delete_pattern(self.redis, cache_key.prompt_template_pattern())
            records = await prompt_template_service.rebuild_response(self.db, self.user["user_id"])
            await set_json(self.redis, cache_key.prompt_template_detail(uid), updated_template)
            await set_json(self.redis, cache_key.prompt_templates(), records)
            response.data = records

        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response

    @controller.delete(
        "/prompt-management/{uid}",
        summary="Delete a prompt template.",
        description=(
            "Permanently deletes a prompt template. Blocked if it's still wired to a "
            "feature — unlink it there first. Returns the full, up-to-date list of "
            "remaining templates."
        ),
        status_code=status.HTTP_200_OK,
        tags=["Prompt Template Management"],
        response_model=Response,
    )
    async def prompt_template_to_delete_template(
        self,
        uid: UUID = Path(
            ...,
            description="Template UID.",
            examples=[
                "8d96ff4e-5c35-4329-bd5d-827e2c68599d",
                "5048ee4d-8259-4c2e-a9a1-1eee369ab0c1",
            ],
        ),
    ) -> Response:
        response = Response()
        cache_key = CacheKeys()
        try:
            template = await query(
                db=self.db,
                table=DfEnginePromptTemplates,
                options=prompt_template_service.options(),
                filters=(DfEnginePromptTemplates.uid == str(uid),),  # type: ignore
                fetch_one=True,
            )
            if template is None:
                raise DataNotFoundError(message="prompt_template_not_found")

            formatted_template = prompt_template_service.format(serialize(template))
            if formatted_template.get("action", {}).get("can_delete", False) is False:
                raise DataConflictError(message="prompt_template_in_use")

            await self.db.delete(template)
            await self.db.flush()

            logging.info(
                f"user={self.user['user_id']} deleted prompt template uid={template.uid} name={template.name!r}"
            )

            # Cascade removed relations on templates that referenced this one, so rebuild everything.
            await delete_pattern(self.redis, cache_key.prompt_template_pattern())
            await delete_pattern(self.redis, cache_key.get_menu_pattern())
            records = await prompt_template_service.rebuild_response(self.db, self.user["user_id"])
            await set_json(self.redis, cache_key.prompt_templates(), records)
            response.data = records
        except BaseError:
            raise
        except Exception:
            logging.error(traceback.format_exc())
            raise ServiceError()
        return response
