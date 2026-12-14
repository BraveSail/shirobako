"""Prepare Telegram thumbnails and aspect-matched YouTube covers for rich video uploads."""

from __future__ import annotations

import asyncio
import hashlib
import io
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from parsehub.types import AniRef, LivePhotoRef, Platform, VideoFile, VideoRef
from parsehub.utils import http
from PIL import Image, ImageOps

from core import bs, pl_cfg
from log import logger
from utils.helpers import to_list

if TYPE_CHECKING:
    from parsehub.types import AnyMediaRef

    from services.media import ProcessedMedia

logger = logger.bind(name="VideoCover")

#: Telegram 缩略图上限: 边长 320、体积 200 KB
_MAX_EDGE = 320
_MAX_BYTES = 200 * 1024
_QUALITY_LADDER = (85, 75, 65, 55, 45)


def _cover_dir() -> Path:
    """封面缓存目录 (与下载目录同级, 便于整体清理)。"""
    path = Path(bs.download_dir) / ".covers"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_path(url: str) -> Path:
    return _cover_dir() / f"{hashlib.sha256(url.encode('utf-8')).hexdigest()[:20]}.jpg"


def shrink_to_thumbnail(data: bytes) -> bytes | None:
    """把图片字节压成 Telegram 缩略图 (≤320px, <200KB JPEG); 不是图片就返回 None。"""
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.thumbnail((_MAX_EDGE, _MAX_EDGE))
            for quality in _QUALITY_LADDER:
                buffer = io.BytesIO()
                img.save(buffer, "JPEG", quality=quality, optimize=True)
                if buffer.tell() < _MAX_BYTES:
                    return buffer.getvalue()
            return None
    except Exception as e:
        logger.debug(f"封面压缩失败: {e}")
        return None


async def fetch_video_thumb(
    url: str,
    *,
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
) -> Path | None:
    """下载并缓存一张封面; 失败返回 None (调用方静默降级, 不能因为封面发不出消息)。"""
    if not url:
        return None
    target = _cache_path(url)
    if target.is_file() and target.stat().st_size > 0:
        return target

    try:
        async with http.AsyncClient(proxy=proxy, timeout=30, follow_redirects=True) as client:
            response = await client.get(url, headers=headers)
        if response.status_code != 200:
            logger.debug(f"封面下载失败: status={response.status_code} url={url[:90]}")
            return None
        thumb = shrink_to_thumbnail(response.content)
        if thumb is None:
            return None
        # 先写临时文件再改名, 避免并发下读到半个文件
        temp = target.with_suffix(".tmp")
        temp.write_bytes(thumb)
        temp.replace(target)
        logger.debug(f"封面已缓存: {len(thumb)} 字节 url={url[:80]}")
        return target
    except Exception as e:
        logger.debug(f"封面下载异常: {type(e).__name__} {e} url={url[:80]}")
        return None


@dataclass(frozen=True)
class VideoCover:
    """Bot API accepts a separate photo. MTProto also needs the thumbnail on the document."""

    thumb: Path | None = None
    photo: Path | None = None


def _save_jpeg(image: Image.Image, target: Path, *, limit: int | None = None) -> None:
    # Parallel requests for the same video must not truncate one another's uploads.
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        temp = Path(out.name)
        try:
            for quality in _QUALITY_LADDER:
                out.seek(0)
                out.truncate()
                image.save(out, "JPEG", quality=quality, optimize=True)
                if limit is None or out.tell() < limit:
                    break
            else:
                raise ValueError("Oversized YouTube thumbnail")
            out.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)


def _render_youtube(data: bytes, width: int, height: int, photo: Path, thumb: Path) -> None:
    with Image.open(io.BytesIO(data)) as source:
        if source.width * source.height > 16_000_000:
            raise ValueError("Oversized YouTube cover")
        image = ImageOps.exif_transpose(source).convert("RGB")
    # Fit the complete artwork into the actual video frame, including 4:3 and square clips.
    edge = min(1920, max(image.size))
    scale = edge / max(width, height)
    frame = (max(1, round(width * scale)), max(1, round(height * scale)))
    fitted = ImageOps.pad(image, frame, method=Image.Resampling.LANCZOS, color="black")
    _save_jpeg(fitted, photo)
    fitted.thumbnail((_MAX_EDGE, _MAX_EDGE), Image.Resampling.LANCZOS)
    _save_jpeg(fitted, thumb, limit=_MAX_BYTES)


async def _youtube_cover(url: str, fallback: str, width: int, height: int, *, proxy: str | None) -> VideoCover:
    if width <= 0 or height <= 0:
        return VideoCover()
    for candidate in dict.fromkeys((url, fallback)):
        if not candidate:
            continue
        try:
            photo = _cache_path(f"yt-cover-v1:{width}x{height}:{candidate}")
            thumb = photo.with_name(f"{photo.stem}-thumb.jpg")
            if not (photo.is_file() and thumb.is_file()):
                async with http.AsyncClient(proxy=proxy, timeout=6, follow_redirects=False) as client:
                    response = await client.get(candidate)
                if response.status_code != 200:
                    logger.debug("YouTube cover HTTP {}", response.status_code)
                    continue
                await asyncio.to_thread(_render_youtube, response.content, width, height, photo, thumb)
            return VideoCover(thumb=thumb, photo=photo)
        except Exception as exc:
            # Signed thumbnail URLs must stay out of the log. A missing image cannot block playback.
            logger.debug("YouTube cover unavailable: {}", type(exc).__name__)
    return VideoCover()


async def prepare_video_thumbs(
    media_refs: Iterable[AnyMediaRef],
    *,
    platform: Platform | None = None,
    processed_list: list[ProcessedMedia] | None = None,
    fallback_thumbnail: str = "",
    proxy: str | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, Path | VideoCover]:
    """给视频类媒体准备封面文件。

    封面走与媒体下载同一个代理 (平台的 downloader proxy), 免得同一条消息里
    视频能下、封面下不来。返回 ``{封面地址: 本地文件}``, 拿不到的条目缺席。
    """
    if proxy is None and platform is not None:
        proxy = pl_cfg.roll_downloader_proxy(platform.id)
    refs = list(media_refs)
    if platform == Platform.YOUTUBE and processed_list:
        # YT posts contain photos only. A video has one source, even if split for upload.
        for ref, processed in zip(refs, processed_list, strict=False):
            source = processed.source
            if isinstance(ref, VideoRef) and isinstance(source, VideoFile):
                url = str(ref.thumb_url or "")
                return {url: await _youtube_cover(url, fallback_thumbnail, source.width, source.height, proxy=proxy)}
        return {}
    wanted: list[str] = []
    for ref in to_list(refs):
        if not isinstance(ref, VideoRef | LivePhotoRef | AniRef):
            continue
        url = str(getattr(ref, "thumb_url", "") or "")
        if url and url not in wanted:
            wanted.append(url)
    if not wanted:
        return {}

    results = await asyncio.gather(
        *(fetch_video_thumb(url, proxy=proxy, headers=headers) for url in wanted)
    )
    return {url: path for url, path in zip(wanted, results, strict=True) if path is not None}


__all__ = ["VideoCover", "fetch_video_thumb", "prepare_video_thumbs", "shrink_to_thumbnail"]
