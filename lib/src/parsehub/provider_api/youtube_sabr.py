"""Resolve a fresh watch-page SABR source inside the cancellable worker."""
import json
import shutil
import subprocess
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from time import monotonic_ns
from typing import Any
from urllib.parse import urlsplit

_HELPER = Path(__file__).resolve().parents[4] / "tools/yt-sabr/sabr.mjs"


def _failed(diagnostics: dict, reason: str) -> str:
    diagnostics["reason"] = reason
    return "unavailable"


def _prepare(video_id: str, cookie: str | None, diagnostics: dict, *,
             live_seconds: int = 0, proxy: str | None = None, timing: dict | None = None) -> dict | str:
    if timing is None:
        timing = {}
    try:
        if proxy:
            address = urlsplit(proxy)
            if address.scheme not in ("http", "https") or not address.hostname:
                return _failed(diagnostics, "proxy")
        jar = SimpleCookie(cookie) if cookie else {}
        if cookie and not jar:
            return _failed(diagnostics, "invalid")
        cookies = {k: m.value for k, m in jar.items()}
    except CookieError:
        return _failed(diagnostics, "invalid")
    except ValueError:
        return _failed(diagnostics, "proxy")

    # The dedicated download worker owns the blocking yt-dlp session.
    start = monotonic_ns()
    try:
        from .youtube_pot import prepare_playback

        return prepare_playback(video_id, cookies, proxy, live_seconds, diagnostics, timing)
    except Exception:
        # Never forward raw extractor errors or authentication material.
        return _failed(diagnostics, "player")
    finally:
        timing["player_ms"] = max(0, (monotonic_ns() - start) / 1_000_000 - timing.get("watch_ms", 0))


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
        prepared = _prepare(
            payload["id"], payload.get("cookie"), diagnostics,
            live_seconds=seconds, proxy=payload.get("proxy"), timing=timing,
        )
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
    except (OSError, ValueError):
        return _failed(diagnostics, "sabr")
    finally:
        timing["sabr_ms"] = (monotonic_ns() - start) / 1_000_000
