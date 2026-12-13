"""Fetch YouTube metadata and bounded video through the yt_dlp library API."""

import asyncio
import json
import math
import os
import re
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable
from http.cookiejar import Cookie
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns
from typing import Any

from loguru import logger
from yt_dlp import YoutubeDL
from yt_dlp.globals import plugin_dirs

from ..errors import DownloadError, DownloadRefused, ParseError
from ..types.callback import ProgressUnit
from ..types.media_file import VideoFile
from .youtube_diagnostics import error_detail

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
REFUSAL = re.compile(
    r"HTTP (?:Error )?(?:403|429)\b|sign.in to confirm|not a bot|"
    r"requested format is not available|no (?:video )?formats (?:found|available)|"
    r"private video|not available in your country|geo.restricted|rate.limit|too many requests",
    re.IGNORECASE,
)
_META = ("id", "title", "description", "channel", "channel_id", "channel_url", "uploader", "uploader_id",
         "uploader_url", "thumbnail", "duration", "view_count", "like_count", "timestamp", "release_timestamp",
         "upload_date", "live_status", "width", "height")
VOD_FORMAT = "bv*[height<=1080]+ba/b[height<=1080]"
LIVE_FORMAT = "best[protocol^=m3u8][height<=1080]"
DOWNLOAD_SIZE_FILE = "expected-bytes"
_CAPTURE_MEDIA = re.compile(r"capture(?:\.f[^.]+)?\.(?:mp4|webm|mkv|mov|m4a|opus|aac|ogg|ts)(?:\.part)?\Z")
_PROGRESS_INTERVAL = 0.75


class LibraryLog:
    """Native library diagnostics can contain signed URLs. Retain no raw text."""

    refused = False

    def debug(self, _message: str) -> None:
        return None

    def warning(self, message: str) -> None:
        if REFUSAL.search(message):
            self.refused = True

    error = warning


def library_options(proxy: str | None, log: LibraryLog) -> dict[str, Any]:
    plugin_dirs.value = []
    runtimes = next(({name: {}} for name in ("bun", "node") if shutil.which(name)), {})
    return {
        "proxy": proxy or "", "noplaylist": True, "quiet": True, "logger": log, "cachedir": False,
        "socket_timeout": 8, "retries": 0, "extractor_retries": 0, "fragment_retries": 0,
        "skip_unavailable_fragments": False, "live_from_start": False, "check_formats": False,
        "js_runtimes": runtimes, "remote_components": set(),
    }


def add_session(ydl: YoutubeDL, cookie: str | None) -> None:
    if not cookie:
        return
    try:
        jar = SimpleCookie(cookie)
    except CookieError:
        raise ValueError("invalid YouTube session") from None
    if not jar:
        raise ValueError("invalid YouTube session")
    for name, value in jar.items():
        if any(char in value.value for char in "\r\n\t"):
            raise ValueError("invalid YouTube session")
        ydl.cookiejar.set_cookie(Cookie(0, name, value.value, None, False, ".youtube.com", True, True, "/",
                                       True, True, None, True, None, None, {}, False))


def _probe(
    video_id: str, cookie: str | None, proxy: str | None, *, timing: dict[str, float] | None = None,
    defer_formats: bool = True,
) -> dict[str, Any]:
    setup_start = monotonic_ns()
    log = LibraryLog()
    with YoutubeDL(library_options(proxy, log) | {"ignore_no_formats_error": True}) as ydl:
        # library_options disables external plugin discovery before importing the extractor.
        from .youtube_probe import install_timed_extractor

        add_session(ydl, cookie)
        ie = install_timed_extractor(ydl, timing if timing is not None else {}, defer_formats=defer_formats, log=log)
        extract_start = monotonic_ns()
        if timing is not None:
            timing["library_setup_ms"] = (extract_start - setup_start) / 1_000_000
        try:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
        finally:
            if timing is not None:
                timing["extract_call_ms"] = (monotonic_ns() - extract_start) / 1_000_000
    if not info or info.get("id") != video_id:
        raise ParseError("YouTube 没有返回该视频的元数据。")
    upcoming = info.get("live_status") == "is_upcoming"
    deferred = ie is not None and ie.deferred_id == video_id
    if upcoming:
        if not info.get("title") or ie is None or ie.upcoming_id != video_id:
            raise ParseError("YouTube 未返回可确认的预定直播信息。")
    elif deferred:
        if not info.get("title") or info.get("live_status") not in ("not_live", "was_live", "is_live"):
            raise ParseError("YouTube 未返回完整的视频元数据。")
        if info.get("live_status") != "is_live" and not (info.get("duration") or 0) > 0:
            raise ParseError("YouTube 未返回视频时长。")
    elif not info.get("formats"):
        raise ParseError("YouTube 未向当前会话提供可用媒体。")
    # Do not put signed URLs, session headers, or proofs in the bot's cache.
    metadata = {key: info.get(key) for key in _META}
    if deferred or upcoming:
        # No selected media yet; do not confuse storyboard dimensions with video dimensions.
        metadata.update(width=None, height=None)
    return metadata


async def probe_standard_video(video_id: str, *, cookie: str | None, proxy: str | None) -> dict[str, Any]:
    if not VIDEO_ID.fullmatch(video_id):
        raise ParseError("无效的 YouTube 视频 ID。")
    with TemporaryDirectory(prefix="youtube-info-") as work:
        try:
            result = await _worker(Path(work), 22, action="probe", id=video_id, cookie=cookie, proxy=proxy)
        except DownloadError:
            raise ParseError("读取 YouTube 信息失败或超时。") from None
        info = result.get("metadata")
        if not isinstance(info, dict) or info.get("id") != video_id:
            raise ParseError("YouTube 未返回可解析的视频或直播。")
        return info


class _WorkerTimeout(DownloadError):
    pass


async def _run(
    *args: str, cwd: Path, timeout: int, env: dict[str, str] | None = None, data: bytes | None = None,
) -> tuple[int, bytes, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, start_new_session=os.name == "posix",
            stdin=asyncio.subprocess.PIPE if data is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        raise DownloadError("YouTube 下载进程不可用。") from None
    pending = asyncio.create_task(proc.communicate(data))
    try:
        out, err = await asyncio.wait_for(asyncio.shield(pending), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            elif proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(pending, 3)
        except TimeoutError:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise _WorkerTimeout(f"YouTube 进程超时（{timeout} 秒）。") from None
    assert proc.returncode is not None
    return proc.returncode, out or b"", err or b""


async def _worker(folder: Path, timeout: int, **request: Any) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "LANG", "LC_ALL",
    }}
    home = str(folder)
    env.update(PARSEHUB_DUMP_RAW="0", HOME=home, XDG_CACHE_HOME=home, XDG_CONFIG_HOME=home)
    start = monotonic_ns()
    request["_dispatch_ns"] = start
    outcome = "interrupted"
    detail = ""
    timing: Any = {}
    try:
        code, out, _ = await _run(
            sys.executable, "-B", "-m", "parsehub.provider_api.youtube_native_worker",
            cwd=folder, timeout=timeout, env=env, data=json.dumps(request).encode(),
        )
        outcome = "invalid_reply"
        try:
            result = json.loads(out)
        except ValueError:
            return {}
        if not isinstance(result, dict) or (code and result.get("kind") == "ok"):
            return {}
        timing = result.pop("timing", {})
        kind = result.get("kind")
        if kind in ("ok", "not-live", "unavailable"):
            outcome = kind
        result.pop("detail", None)
        diagnostics = result.pop("diagnostics", None)
        if outcome == "unavailable" and (detail := error_detail(diagnostics)):
            result["detail"] = detail
        return result
    except _WorkerTimeout:
        outcome = "worker_timeout"
        detail = f"timeout={timeout}s"
        raise
    finally:
        # Fixed names and finite numbers only: never log raw worker stderr, payload,
        # player responses, JS challenges, media URLs or credentials.
        fields = []
        if isinstance(timing, dict):
            for key in ("worker_start_ms", "worker_total_ms", "operation_ms", "library_setup_ms", "extract_call_ms",
                        "initial_ms", "webpage_ms", "initial_data_ms", "player_ms", "formats_ms", "ejs_ms",
                        "manifest_ms", "deferred", "sabr_ms", "sabr_video_itag", "sabr_audio_itag"):
                value = timing.get(key)
                if type(value) in (int, float) and 0 <= value <= 1_000_000:
                    fields.append(f"{key}={value:.3f}".rstrip("0").rstrip("."))
        if detail:
            fields.append(detail.replace("\n", " | "))
        action = request.get("action")
        logger.bind(name="YouTube").info(
            "youtube_worker_timing action={} outcome={} parent_ms={:.3f} {}",
            action if action in ("probe", "download") else "unknown", outcome,
            (monotonic_ns() - start) / 1_000_000, " ".join(fields),
        )


def _check_tracks(out: bytes, target: int, *, live: bool) -> tuple[int, int, int]:
    try:
        doc = json.loads(out)
        duration = float(doc["format"]["duration"])
        video = next(x for x in doc["streams"] if x["codec_type"] == "video")
        audio = next(x for x in doc["streams"] if x["codec_type"] == "audio")
        width, height = int(video["width"]), int(video["height"])
        tolerance = min(1.5 if live else 2, target * 0.2)
        if width <= 0 or height <= 0 or not math.isfinite(duration) or abs(duration - target) > tolerance:
            raise ValueError
        for track in (video, audio):
            packets = [(float(p["pts_time"]), float(p.get("duration_time", 0))) for p in doc["packets"]
                       if p["stream_index"] == track["index"] and p.get("pts_time") not in (None, "N/A")
                       and p.get("duration_time") != "N/A"]
            if not packets or max(t + d for t, d in packets) - min(t for t, _ in packets) < target - tolerance:
                raise ValueError
            end = min(t for t, _ in packets)
            for pts, length in sorted(packets):
                if not math.isfinite(pts) or not math.isfinite(length) or pts - end > 0.75:
                    raise ValueError
                end = max(end, pts + length)
    except (ValueError, KeyError, StopIteration, TypeError):
        raise DownloadError("YouTube 下载文件不完整或缺少音视频轨道。") from None
    return width, height, round(duration)


def _downloaded_bytes(folder: Path) -> int:
    # yt-dlp names separate tracks capture.f<ID>.*. FFmpeg can also write a
    # single capture.*. During a rename or merge, count the same data only once.
    files: dict[str, int] = {}
    for path in folder.glob("capture.*"):
        if not _CAPTURE_MEDIA.fullmatch(path.name):
            continue
        name = path.name.removesuffix(".part")
        try:
            files[name] = max(files.get(name, 0), path.stat().st_size)
        except FileNotFoundError:
            continue
    tracks = sum(size for name, size in files.items() if name.startswith("capture.f"))
    combined = max((size for name, size in files.items() if not name.startswith("capture.f")), default=0)
    return max(tracks, combined)


async def _download_worker(
    folder: Path, timeout: int, progress: Callable[[int, int, ProgressUnit], Awaitable[None]] | None, **request: Any,
) -> tuple[dict[str, Any], int]:
    if progress is None:
        return await _worker(folder, timeout, **request), 0

    task = asyncio.create_task(_worker(folder, timeout, report_size=True, **request))
    current = 0
    total = 0
    try:
        while not (await asyncio.wait({task}, timeout=_PROGRESS_INTERVAL))[0]:
            size = _downloaded_bytes(folder)
            if size <= current:
                continue
            current = size
            if not total:
                try:
                    total = int((folder / DOWNLOAD_SIZE_FILE).read_text(encoding="ascii"))
                except (OSError, ValueError):
                    pass
            await progress(current, total if total >= current else 0, "bytes")
        return task.result(), current
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def download_standard_video(
    video_id: str, *, output_dir: Path, expected_duration: int, live_seconds: int,
    cookie: str | None, proxy: str | None,
    progress: Callable[[int, int, ProgressUnit], Awaitable[None]] | None = None,
) -> VideoFile:
    if not VIDEO_ID.fullmatch(video_id) or live_seconds not in {0, 15} or (not live_seconds and expected_duration <= 0):
        raise DownloadError("无效的 YouTube 视频或直播信息。")
    watch = f"https://www.youtube.com/watch?v={video_id}"
    probe = shutil.which("ffprobe")
    if not probe:
        raise DownloadError("无法验证 YouTube 下载文件：缺少 ffprobe。")
    # A project-owned Python worker imports the library. A process boundary is
    # needed to cancel/reap the library and its FFmpeg descendants together.
    with TemporaryDirectory(prefix=".youtube-", dir=output_dir) as work:
        folder = Path(work)
        limit = 32 if live_seconds else 120
        try:
            info, downloaded = await _download_worker(
                folder, limit, progress, action="download", id=video_id,
                live_seconds=live_seconds, cookie=cookie, proxy=proxy,
            )
        except _WorkerTimeout:
            raise DownloadRefused(f"YouTube 下载进程整体超时（{limit} 秒）。", source_url=watch) from None
        except DownloadError:
            raise DownloadRefused("YouTube 下载未完成，未自动重试。", source_url=watch) from None
        if info.get("kind") != "ok":
            kind = info.get("kind")
            why = {"not-live":"直播已结束或尚未开始，没有下载回放。",
                 "unavailable":"YouTube 未向当前会话提供可下载的媒体。"}.get(
                     kind if isinstance(kind, str) else "", "YouTube 下载未完成，未自动重试。")
            if kind == "unavailable" and info.get("detail"):
                why = f"YouTube 下载失败\n{info['detail']}"
            raise DownloadRefused(why, source_url=watch)
        clips = [p for p in folder.glob("capture.*") if p.suffix in {".mp4", ".webm", ".mkv", ".mov"}]
        if len(clips) != 1 or clips[0].is_symlink() or not clips[0].is_file() or not clips[0].stat().st_size:
            raise DownloadError("YouTube 下载未生成成品。")
        clip = clips[0]
        code, out, err = await _run(probe, "-v", "error", "-show_packets", "-show_entries",
            "format=duration:stream=index,codec_type,width,height:packet=stream_index,pts_time,duration_time",
            "-of", "json", str(clip), cwd=folder, timeout=20)
        width, height, duration = _check_tracks(
            out if code == 0 and not err else b"", live_seconds or expected_duration, live=bool(live_seconds),
        )
        dst = output_dir / ("video" + clip.suffix)
        try:
            os.link(clip, dst)  # Atomic publication; refuses to replace an existing file.
        except OSError:
            raise DownloadError("无法发布 YouTube 下载文件。") from None
    if progress is not None:
        size = max(downloaded, dst.stat().st_size)
        await progress(size, size, "bytes")
    return VideoFile(path=str(dst), width=width, height=height, duration=duration)
