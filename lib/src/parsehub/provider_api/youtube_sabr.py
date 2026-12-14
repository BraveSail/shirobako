"""Resolve a fresh watch-page SABR source inside the cancellable worker."""
import asyncio
import json
import re
import shutil
import subprocess
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from time import monotonic_ns
from typing import Any
from urllib.parse import urlsplit

from . import youtube_video as video
from .youtube_diagnostics import request_error

_HELPER = Path(__file__).resolve().parents[4] / "tools/yt-sabr/sabr.mjs"
_VERSION = re.compile(r'"INNERTUBE_CLIENT_VERSION"\s*:\s*"([\d.]{1,48})"')


def _failed(diagnostics: dict, reason: str) -> str:
    diagnostics["reason"] = reason
    return "unavailable"


def _check_player(data: dict, video_id: str, live_seconds: int, diagnostics: dict) -> str | None:
    state = (data.get("playabilityStatus") or {}).get("status")
    if live_seconds and state == "LIVE_STREAM_OFFLINE":
        return "not-live"
    if state != "OK":
        return _failed(diagnostics, "login" if state == "LOGIN_REQUIRED" else "refused")
    details = data.get("videoDetails") or {}
    if details.get("videoId") != video_id:
        return _failed(diagnostics, "mismatch")
    if details.get("isUpcoming") or video._is_live(data) != bool(live_seconds):
        return "not-live" if live_seconds else _failed(diagnostics, "mismatch")
    streaming = data.get("streamingData") or {}
    if streaming.get("licenseInfos") or any(f.get("drmFamilies") for f in streaming.get("adaptiveFormats") or []):
        return _failed(diagnostics, "drm")
    if not video.extract_sabr_source(data):
        return _failed(diagnostics, "no-source")
    if not live_seconds and video.parse_player_response(data, video_id=video_id).duration <= 0:
        return _failed(diagnostics, "mismatch")
    return None


def _resolve_player(video_id: str, html: str, cookies: dict[str, str], proxy: str | None,
                    diagnostics: dict, timing: dict) -> tuple[dict, str, str, str] | None:
    # Keep yt-dlp and provider imports out of the bot and metadata paths.
    start = monotonic_ns()
    try:
        from .youtube_pot import get_sabr_player

        return get_sabr_player(video_id, html, cookies, proxy, diagnostics, timing)
    except Exception:
        # Raw extractor errors may contain the challenge, credentials or token.
        return None
    finally:
        timing["player_ms"] = (monotonic_ns() - start) / 1_000_000


async def _prepare(video_id: str, cookie: str | None, diagnostics: dict, *,
                   live_seconds: int = 0, proxy: str | None = None, timing: dict | None = None) -> dict | str:
    start = monotonic_ns()
    try:
        if proxy:
            address = urlsplit(proxy)
            if address.scheme not in ("http", "https") or not address.hostname:
                return _failed(diagnostics, "proxy")
        jar = SimpleCookie(cookie) if cookie else {}
        if cookie and not jar:
            return _failed(diagnostics, "invalid")
        cookies = {k: m.value for k, m in jar.items()}
        data, html = await video._fetch_watch_page(video_id, proxy=proxy, cookie=cookies or None, timeout=8)
    except CookieError:
        return _failed(diagnostics, "invalid")
    except (video.http.HTTPError, video.YoutubeVideoError) as exc:
        code = re.fullmatch(r"watch 页返回 HTTP (\d{3})", str(exc))
        error = int(code[1]) if code else request_error(exc)
        phase = "read" if error in ("ReadTimeout", "ReadTimeoutError", "IncompleteRead") else "open"
        diagnostics["requests"] = [["GET", "/watch", "WEB", phase, error,
                                    (monotonic_ns() - start) // 1_000_000]]
        return _failed(diagnostics, "watch")

    if failure := _check_player(data, video_id, live_seconds, diagnostics):
        return failure
    if not _VERSION.search(html):
        return _failed(diagnostics, "no-client")

    result = await asyncio.to_thread(_resolve_player, video_id, html, cookies, proxy, diagnostics,
                                     timing if timing is not None else {})
    if result is None:
        events = diagnostics.get("requests") or []
        return _failed(diagnostics, "po-token" if events and events[-1][2] == "BGUTIL" else "player")
    player, token, version, ua = result
    if failure := _check_player(player, video_id, live_seconds, diagnostics):
        return failure
    if not token:
        return _failed(diagnostics, "po-token")
    info = video.parse_player_response(player, video_id=video_id)
    await video._prepare_stream_urls(info, player, html=html, proxy=proxy)
    source = info.sabr
    if not source or source.needs_nsig:
        return _failed(diagnostics, "prepare")
    return {"id": video_id, "poToken": token, "url": source.abr_url, "config": source.ustreamer_config,
            "formats": source.adaptive_formats, "liveSeconds": live_seconds, "proxy": proxy,
            "clientName": 2, "version": version, "ua": ua}


def _stream_error(reply: dict, diagnostics: dict) -> str:
    kind = reply.get("kind")
    if kind in ("http", "timeout", "network", "stream"):
        error = reply.get("status") if kind == "http" else reply.get("error")
        phase = "read" if kind == "stream" else "open"
        diagnostics["requests"] = [["POST", "/videoplayback", "SABR", phase, error, reply.get("ms")]]
    if kind == "rejected":
        diagnostics["rejection"] = [reply.get("sps_first"), reply.get("sps_at_ms"), reply.get("sabr_requests")]
    if kind in ("po-token", "rejected", "no-tracks", "short", "mismatch", "empty", "stream"):
        return _failed(diagnostics, kind)
    return _failed(diagnostics, "sabr")


def download_sabr(payload: dict[str, Any], diagnostics: dict, timing: dict) -> str:
    """Only SABR may fetch media. The parent owns deadlines and temporary files."""
    seconds = payload["live_seconds"]
    timing["live_seconds"] = seconds
    start = monotonic_ns()
    try:
        if not shutil.which("bun") or not _HELPER.is_file():
            return _failed(diagnostics, "runtime")
        prepared = asyncio.run(_prepare(payload["id"], payload.get("cookie"), diagnostics,
                                       live_seconds=seconds, proxy=payload.get("proxy"), timing=timing))
        if not isinstance(prepared, dict):
            return prepared

        # Proxy and signed metadata stay on stdin. Bun and FFmpeg inherit the worker process group.
        run = subprocess.run(["bun", str(_HELPER)], input=json.dumps(prepared).encode(),
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False)
        reply = json.loads(run.stdout)
        if not isinstance(reply, dict):
            return _failed(diagnostics, "sabr")
        for key in ("sps_first", "sps_last", "sps_changes", "sps_at_ms", "media_ms", "sabr_requests"):
            value = reply.get(key)
            if type(value) is int and 0 <= value <= 86_400_000:
                timing[key] = value
        if run.returncode or reply.get("kind") != "ok":
            return _stream_error(reply, diagnostics)

        if seconds:
            overlap = reply.get("overlapMs")
            if type(overlap) is not int or overlap < seconds * 1000:
                return _failed(diagnostics, "short")
            audio_offset_ms = reply.get("audioOffsetMs")
            if type(audio_offset_ms) is not int:
                return _failed(diagnostics, "sabr")
            timing["overlap_ms"] = overlap
        else:
            audio_offset_ms = 0
        # FFmpeg rebases each input independently. Seek only the earlier track
        # to the common live start, keeping keyframe preroll for stream copy.
        mux = subprocess.run([
            "ffmpeg", "-nostdin", "-v", "error", "-n",
            *(["-ss", f"{audio_offset_ms}ms"] if audio_offset_ms > 0 else []),
            "-protocol_whitelist", "file", "-i", "capture.f1.mp4.part",
            *(["-ss", f"{-audio_offset_ms}ms"] if audio_offset_ms < 0 else []),
            "-protocol_whitelist", "file", "-i", "capture.f2.m4a.part",
            "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
            *(["-t", str(seconds)] if seconds else []), "-movflags", "+faststart", "capture.mp4",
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
