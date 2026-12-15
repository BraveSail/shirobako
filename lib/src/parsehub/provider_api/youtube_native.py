"""Run and validate isolated googlevideo SABR downloads."""

import asyncio
import json
import math
import os
import re
import shutil
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns, time
from typing import Any

from loguru import logger

from ..errors import DownloadError, DownloadRefused
from ..types.callback import ProgressUnit
from ..types.media_file import VideoFile
from .youtube_diagnostics import error_detail

VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
DOWNLOAD_SIZE_FILE = "expected-bytes"
_CAPTURE_MEDIA = re.compile(r"capture(?:\.f[^.]+)?\.(?:mp4|webm|mkv|mov|m4a|opus|aac|ogg|ts)(?:\.part)?\Z")
_PROGRESS_INTERVAL = 0.75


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
    env.update(PARSEHUB_DUMP_RAW="0", YTDLP_NO_PLUGINS="1", HOME=home, XDG_CACHE_HOME=home, XDG_CONFIG_HOME=home)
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
        last = ""
        try:
            age = time() - (folder / "sabr-request").stat().st_mtime
            if 0 <= age <= timeout + 5:
                last = f"\n最近一次 POST /videoplayback [SABR] 发起于 {age:.2f} 秒前。"
                detail += last
        except OSError:
            pass
        raise _WorkerTimeout(f"YouTube 下载进程整体超时（{timeout} 秒）。{last}") from None
    finally:
        # Fixed names and finite numbers only: never log raw worker stderr, payload,
        # player responses, JS challenges, media URLs or credentials.
        fields = []
        if isinstance(timing, dict):
            for key in ("worker_start_ms", "worker_total_ms", "sabr_ms", "sabr_video_itag",
                        "sabr_audio_itag", "live_seconds", "overlap_ms", "watch_ms", "player_ms", "po_ms", "ad_wait_ms",
                        "po_refreshes", "po_refresh_ms", "sps_first", "sps_last", "sps_changes", "sps_at_ms",
                        "media_ms", "sabr_requests"):
                value = timing.get(key)
                limit = 86_400_000 if key in ("media_ms", "sps_at_ms") else 1_000_000
                if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= limit:
                    fields.append(f"{key}={value:.3f}".rstrip("0").rstrip("."))
        if detail:
            fields.append(detail.replace("\n", " | "))
        action = request.get("action")
        logger.bind(name="YouTube").info(
            "youtube_worker_timing action={} outcome={} parent_ms={:.3f} {}",
            action if action == "download" else "unknown", outcome,
            (monotonic_ns() - start) / 1_000_000, " ".join(fields),
        )


def _check_tracks(out: bytes, target: int, *, live: bool) -> tuple[int, int, int]:
    try:
        doc = json.loads(out)
        duration = float(doc["format"]["duration"])
        video = next(x for x in doc["streams"] if x["codec_type"] == "video")
        audio = next(x for x in doc["streams"] if x["codec_type"] == "audio")
        width, height = int(video["width"]), int(video["height"])
        tolerance = min(0.25 if live else 2, target * 0.2)
        if width <= 0 or height <= 0 or not math.isfinite(duration) or abs(duration - target) > tolerance:
            raise ValueError
        spans = []
        for track in (video, audio):
            packets = [(float(p["pts_time"]), float(p.get("duration_time", 0))) for p in doc["packets"]
                       if p["stream_index"] == track["index"] and p.get("pts_time") not in (None, "N/A")
                       and p.get("duration_time") != "N/A"]
            if not packets or max(t + d for t, d in packets) - min(t for t, _ in packets) < target - tolerance:
                raise ValueError
            end = min(t for t, _ in packets)
            spans.append((end, max(t + d for t, d in packets)))
            for pts, length in sorted(packets):
                if not math.isfinite(pts) or not math.isfinite(length) or pts - end > 0.75:
                    raise ValueError
                end = max(end, pts + length)
        if live and min(b for _, b in spans) - max(a for a, _ in spans) < target - tolerance:
            raise ValueError
    except (ValueError, KeyError, StopIteration, TypeError):
        raise DownloadError("YouTube 下载文件不完整或缺少音视频轨道。") from None
    return width, height, round(duration)


def _downloaded_bytes(folder: Path) -> int:
    # During a mux, count the separate SABR tracks or the result, never both.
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
    # Cancel the SABR worker, Bun and FFmpeg as one process group.
    with TemporaryDirectory(prefix=".youtube-", dir=output_dir) as work:
        folder = Path(work)
        limit = 32 if live_seconds else 120
        try:
            info, downloaded = await _download_worker(
                folder, limit, progress, action="download", id=video_id,
                live_seconds=live_seconds, cookie=cookie, proxy=proxy,
            )
        except _WorkerTimeout as exc:
            raise DownloadRefused(str(exc), source_url=watch) from None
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
            raise DownloadRefused("SABR 未生成完整文件。", source_url=watch)
        clip = clips[0]
        code, out, err = await _run(probe, "-v", "error", "-show_packets", "-show_entries",
            "format=duration:stream=index,codec_type,width,height:packet=stream_index,pts_time,duration_time",
            "-of", "json", str(clip), cwd=folder, timeout=20)
        try:
            width, height, duration = _check_tracks(
                out if code == 0 and not err else b"", live_seconds or expected_duration, live=bool(live_seconds),
            )
        except DownloadError:
            raise DownloadRefused("SABR 下载文件不完整或缺少音视频轨道。", source_url=watch) from None
        dst = output_dir / ("video" + clip.suffix)
        try:
            os.link(clip, dst)  # Atomic publication; refuses to replace an existing file.
        except OSError:
            raise DownloadError("无法发布 YouTube 下载文件。") from None
    if progress is not None:
        size = max(downloaded, dst.stat().st_size)
        await progress(size, size, "bytes")
    return VideoFile(path=str(dst), width=width, height=height, duration=duration)
