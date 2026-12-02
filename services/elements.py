from pathlib import PurePosixPath
from typing import Any
from fastapi import Request, status
from httpx import TimeoutException
from starlette.datastructures import UploadFile
from apps.secret import UDIN_API_KEY, UDIN_BASE_URL
from error import BaseError, DataValidationError
from log import logging
from services.api_caller import APICaller

UPLOAD_MIME_TYPES = {"image/jpeg", "image/png"}
UPLOAD_EXTENSIONS = {".jpg", ".jpeg", ".png"}
UPLOAD_TIMEOUT = 10


async def read_element_images(request: Request, required: bool) -> list[tuple[str, UploadFile]]:
    """The files of a multipart request, checked to be JPG/JPEG/PNG images.

    Raises:
        DataValidationError: `element_upload_no_files` when `required` and none were sent,
            `element_upload_image_only` when one is not an image.
    """
    form = await request.form()
    files = [(key, value) for key, value in form.multi_items() if not isinstance(value, str)]
    if required and not files:
        raise DataValidationError(message="element_upload_no_files")
    for key, file in files:
        extension = PurePosixPath(file.filename or "").suffix.lower()
        if file.content_type not in UPLOAD_MIME_TYPES or extension not in UPLOAD_EXTENSIONS:
            field = key.replace("[", ".").replace("]", "")
            raise DataValidationError(message="element_upload_image_only", error={field: ["element_upload_image_only"]})
    return files


async def upload_element_images(
    files: list[tuple[str, UploadFile]], project_uid: str, project_name: str, user_id: int, tag: str
) -> list[dict[str, Any]]:
    """Send `files` to Udin and return what it stored: a list of `{name, path, md5, size}`.

    Raises:
        BaseError: 504 `element_upload_timeout` on timeout, or Udin's own status with `upload_failed`.
    """
    try:
        async with APICaller(
            base_url=UDIN_BASE_URL, headers={"X-API-Key": UDIN_API_KEY}, timeout=UPLOAD_TIMEOUT
        ) as caller:
            upstream = await caller.udin(
                "POST",
                f"/engine/storage/upload-files/{project_uid}",
                user_id=user_id,
                params={"project_name": project_name},
                files=[(key, (file.filename, file.file, file.content_type)) for key, file in files],
            )
    except TimeoutException:
        logging.error(f"[{tag}] user={user_id} udin timed out")
        raise BaseError(status_code=status.HTTP_504_GATEWAY_TIMEOUT, message="element_upload_timeout")

    try:
        body: dict[str, Any] = upstream.json() if upstream.content else {}
    except ValueError:
        body = {}
    if upstream.is_error:
        logging.warning(f"[{tag}] user={user_id} udin rejected status={upstream.status_code} error={body.get('error')}")
        raise BaseError(status_code=upstream.status_code, message="upload_failed", error=body.get("error"))
    return body.get("data") or []
