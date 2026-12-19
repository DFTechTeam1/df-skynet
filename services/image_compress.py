import asyncio
import os
import tempfile
from pathlib import Path
from uuid import uuid4
from typing import Any, Iterable, Optional
import httpx
import pyvips
from apps.secret import BASE_URL, UDIN_API_KEY
from log import logging
from static.variables.image_compress import (
    COMPRESSIBLE_SUFFIXES,
    DOWNLOAD_TIMEOUT_SECONDS,
    MAX_PARALLEL_COMPRESSIONS,
    MAX_SEND_BYTES,
    QUALITY,
    TEMP_DIR_NAME,
)
from utils import get_project_root
from utils.formatter import format_udin_url

TEMP_COMPRESSED_DIR = str(get_project_root() / "storages" / TEMP_DIR_NAME)
_slots = asyncio.Semaphore(MAX_PARALLEL_COMPRESSIONS)


def public_url(filename: str) -> str:
    return f"{BASE_URL.rstrip('/')}/storages/{TEMP_DIR_NAME}/{filename}"


def compress(source: str, target: str) -> None:
    """Same width, height and extension as `source`, only a smaller file. PNG is quantized to a lossy 8-bit palette
    (lossless when libimagequant is missing), the other formats just get a lower quality."""
    image = pyvips.Image.new_from_file(source).autorot()  # strip would drop the EXIF orientation
    if target.lower().endswith(".png"):
        try:
            image.write_to_file(target, compression=9, palette=True, Q=QUALITY, strip=True)
        except pyvips.Error:
            image.write_to_file(target, compression=9, strip=True)
    elif target.lower().endswith(".webp"):
        image.write_to_file(target, Q=QUALITY, strip=True)
    else:
        image.write_to_file(target, Q=QUALITY, optimize_coding=True, interlace=True, strip=True)


def _download(url: str, target: str) -> None:
    with httpx.stream("GET", url, headers={"X-API-Key": UDIN_API_KEY}, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        response.raise_for_status()
        with open(target, "wb") as file:
            for chunk in response.iter_bytes():
                file.write(chunk)


def _make_copy(file: dict[str, Any], filename: str) -> bool:
    """Downloads the native original and writes the smaller copy. False when the copy is not smaller."""
    suffix = Path(filename).suffix
    target = Path(TEMP_COMPRESSED_DIR) / filename
    partial = Path(TEMP_COMPRESSED_DIR) / f"{uuid4().hex}-{filename}"  # keeps the extension: pyvips picks the format
    os.makedirs(TEMP_COMPRESSED_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory() as workdir:
        source = os.path.join(workdir, "source" + suffix)
        _download(format_udin_url(file["path"]), source)
        try:
            compress(source, str(partial))
            if partial.stat().st_size >= os.path.getsize(source):
                partial.unlink()
                return False
            os.replace(partial, target)  # atomic: a half-written copy is never served
        finally:
            partial.unlink(missing_ok=True)
    logging.info(f"compressed {file['uid']}: {file['size']} -> {target.stat().st_size} bytes")
    return True


async def media_url(file: dict[str, Any], temp_files: list[str]) -> str:
    """The URL the provider should download for `file` (a row with `uid`, `path`, `size`): the file itself, or a smaller
    copy when it is too big. A copy is recorded in `temp_files` so whoever finishes the request can delete it."""
    suffix = Path(file["path"]).suffix.lower()
    if file["size"] <= MAX_SEND_BYTES or suffix not in COMPRESSIBLE_SUFFIXES:
        return format_udin_url(file["path"])
    filename = f"{file['uid']}{suffix}"
    try:
        if not (Path(TEMP_COMPRESSED_DIR) / filename).exists():
            async with _slots:
                if not await asyncio.to_thread(_make_copy, file, filename):
                    return format_udin_url(file["path"])
    except Exception:
        logging.exception(f"image compression failed uid={file['uid']}, sending the original")
        return format_udin_url(file["path"])
    if filename not in temp_files:
        temp_files.append(filename)
    return public_url(filename)


def remove_temp_files(names: Optional[Iterable[str]]) -> None:
    """Deletes the copies recorded by `media_url`. Never raises."""
    for name in names or []:
        try:
            (Path(TEMP_COMPRESSED_DIR) / Path(name).name).unlink(missing_ok=True)
        except OSError:
            logging.exception(f"failed to remove temp compressed file {name}")
