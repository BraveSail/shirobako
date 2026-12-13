"""SABR for playable VODs. Runs inside the cancellable download worker."""
import asyncio
import json
import re
import shutil
import subprocess
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from time import monotonic_ns
from typing import Any

from . import youtube_video as video
from .youtube_diagnostics import request_error

_HELPER = Path(__file__).resolve().parents[4] / "tools/yt-sabr/sabr.mjs"
_VERSION = re.compile(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([\d.]{1,48})"')


def _failed(diagnostics: dict, reason: str) -> str:
    diagnostics["reason"] = reason
    return "unavailable"


async def _prepare(video_id: str, cookie: str | None, diagnostics: dict) -> dict | str | None:
    start = monotonic_ns()
    try:
        jar = SimpleCookie(cookie) if cookie else {}
        if cookie and not jar:
            return _failed(diagnostics, "invalid")
        data, html = await video._fetch_watch_page(
            video_id, proxy=None, cookie={k: m.value for k, m in jar.items()} or None, timeout=8)
    except CookieError:
        return _failed(diagnostics, "invalid")
    except (video.http.HTTPError, video.YoutubeVideoError) as exc:
        code = re.fullmatch(r"watch 页返回 HTTP (\d{3})", str(exc))
        error = int(code[1]) if code else request_error(exc)
        diagnostics["requests"] = [["GET", "/watch", "WEB", "open", error,
                                    (monotonic_ns() - start) // 1_000_000]]
        return _failed(diagnostics, "watch")

    state = (data.get("playabilityStatus") or {}).get("status")
    if state != "OK":
        return _failed(diagnostics, "login" if state == "LOGIN_REQUIRED" else "refused")
    details = data.get("videoDetails") or {}
    if details.get("videoId") != video_id or details.get("isUpcoming") or video._is_live(data):
        return _failed(diagnostics, "mismatch")
    streaming = data.get("streamingData") or {}
    if streaming.get("licenseInfos") or any(f.get("drmFamilies") for f in streaming.get("adaptiveFormats") or []):
        return _failed(diagnostics, "drm")
    version = _VERSION.search(html)
    if not version or not video.extract_sabr_source(data):
        return None

    info = video.parse_player_response(data, video_id=video_id)
    if info.duration <= 0:
        return _failed(diagnostics, "mismatch")
    await video._prepare_stream_urls(info, data, html=html, proxy=None)
    source = info.sabr
    if not source or source.needs_nsig:
        return None
    return {"id": video_id, "url": source.abr_url, "config": source.ustreamer_config,
            "formats": source.adaptive_formats, "duration": info.duration,
            "version": version[1], "ua": video._WATCH_USER_AGENT}


def download_vod(payload: dict[str, Any], diagnostics: dict, timing: dict) -> str | None:
    """None permits the native path only before a media request has started."""
    # Keep configured proxy routing and live clipping in the existing downloader.
    if payload["live_seconds"] or payload.get("proxy") or not shutil.which("bun") or not _HELPER.is_file():
        return None
    start = monotonic_ns()
    try:
        prepared = asyncio.run(_prepare(payload["id"], payload.get("cookie"), diagnostics))
        if not isinstance(prepared, dict):
            return prepared
        # Keep signed metadata on stdin. Bun and FFmpeg inherit the worker process
        # group so the parent timeout/cancellation always reaches both children.
        run = subprocess.run(["bun", str(_HELPER)], input=json.dumps(prepared).encode(),
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        reply = json.loads(run.stdout)
        if not isinstance(reply, dict):
            return _failed(diagnostics, "sabr")
        kind = reply.get("kind")
        if kind == "no-tracks":
            return None
        if run.returncode or kind != "ok":
            if kind in ("http", "timeout", "network"):
                error = reply.get("status") if kind == "http" else (
                    "TimeoutError" if kind == "timeout" else "TransportError")
                diagnostics["requests"] = [["POST", "/videoplayback", "SABR", "open", error, reply.get("ms")]]
            return _failed(diagnostics, "rejected" if kind == "rejected" else "sabr")

        mux = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-n",
            "-protocol_whitelist", "file", "-i", "capture.f1.mp4.part",
            "-protocol_whitelist", "file", "-i", "capture.f2.m4a.part",
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", "capture.mp4",
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        if mux.returncode:
            return _failed(diagnostics, "mux")
        timing["sabr_video_itag"] = reply.get("video")
        timing["sabr_audio_itag"] = reply.get("audio")
        return "ok"
    except (OSError, ValueError, video.YoutubeVideoError, video.http.HTTPError):
        return _failed(diagnostics, "sabr")
    finally:
        timing["sabr_ms"] = (monotonic_ns() - start) / 1_000_000
