"""Retry one explicitly rejected local photo without rewriting any other media."""
from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from pyrogram import raw
from pyrogram.errors import BadRequest
from pyrogram.file_id import FileId, FileType, ThumbnailSource

from log import logger
from utils.photo_fallback import encode_photo

if TYPE_CHECKING:
    from pyrogram import Client


_PHOTO_ERROR = re.compile(
    r"\b(?:PHOTO_(?:INVALID_DIMENSIONS|EXT_INVALID|CONTENT_TYPE_INVALID|INVALID|SAVE_FILE_INVALID|TOO_LARGE|TOO_BIG)"
    r"|IMAGE_PROCESS_FAILED|invalid photo dimensions|photo is too (?:big|large))\b",
    re.IGNORECASE,
)
_SIZE_ERROR = re.compile(r"\b(?:FILE_TOO_BIG|file is too (?:big|large)|request entity too large)\b", re.IGNORECASE)


def photo_rejected(code: int, reason: str, *, photos_only: bool) -> bool:
    """A timeout, permission error or invalid cached reference is never a reason to re-encode."""
    if photos_only and code == 413:
        return True
    return code == 400 and bool(_PHOTO_ERROR.search(reason) or (photos_only and _SIZE_ERROR.search(reason)))


def photo_rpc_rejected(error: Exception) -> bool:
    return isinstance(error, BadRequest) and photo_rejected(error.CODE, str(error), photos_only=True)


@asynccontextmanager
async def photo_replacement(source: Path) -> AsyncIterator[Path]:
    """Keep the retry local to this upload and clean it even on cancellation."""
    logger.info("Telegram 拒绝原图，准备高质量兼容版本")
    with TemporaryDirectory(prefix="photo-retry-") as folder:
        yield await encode_photo(source, Path(folder))


async def upload_photo[T](source, send: Callable[..., Awaitable[T]]) -> T:
    """Scope the retry to UploadMedia, before sending or editing any message."""
    try:
        return await send(source)
    except BadRequest as exc:
        if not photo_rpc_rejected(exc):
            raise
        if not isinstance(source, (str, Path)) or not Path(source).is_file():
            raise
    async with photo_replacement(Path(source)) as replacement:
        return await send(str(replacement))


async def upload_photo_id(cli: Client, source: str) -> str:
    """Upload an individual photo and retain the largest size returned by Telegram."""
    async def send(path: str):
        return await cli.invoke(raw.functions.messages.UploadMedia(
            peer=raw.types.InputPeerSelf(),
            media=raw.types.InputMediaUploadedPhoto(file=await cli.save_file(path)),
        ))

    photo = (await upload_photo(source, send)).photo
    sizes = getattr(photo, "sizes", None) or ()
    biggest = max(sizes, key=lambda s: getattr(s, "w", 0) * getattr(s, "h", 0), default=None)
    return FileId(
        file_type=FileType.PHOTO,
        dc_id=photo.dc_id,
        media_id=photo.id,
        access_hash=photo.access_hash,
        file_reference=photo.file_reference,
        thumbnail_source=ThumbnailSource.THUMBNAIL,
        thumbnail_file_type=FileType.PHOTO,
        thumbnail_size=getattr(biggest, "type", "") or "",
        volume_id=0,
        local_id=0,
    ).encode()
