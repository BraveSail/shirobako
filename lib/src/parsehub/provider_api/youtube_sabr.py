"""Resolve a fresh watch-page SABR source inside the cancellable worker."""
import json
import shutil
import subprocess
from collections.abc import Callable
from contextlib import ExitStack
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
             stack: ExitStack, live_seconds: int = 0, proxy: str | None = None,
             timing: dict | None = None) -> tuple[dict, Callable[[], str | None]] | str:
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

        return prepare_playback(video_id, cookies, proxy, live_seconds, diagnostics, timing, stack=stack)
    except Exception:
        # Never forward raw extractor errors or authentication material.
        return _failed(diagnostics, "player")
    finally:
        timing["player_ms"] = max(0, (monotonic_ns() - start) / 1_000_000 - timing.get("watch_ms", 0))


def _run_bun(args: list[str], *, input: bytes, refresh: Callable[[], str | None],
             timing: dict) -> subprocess.CompletedProcess[bytes]:
    """One private, line-framed exchange per pending response. No tokens in argv or logs."""
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(input + b"\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline(8192)
                if line != b"pending\n":
                    break
                token = refresh()
                if not token:
                    proc.kill()
                    return subprocess.CompletedProcess(args, 1, b'{"kind":"po-token"}')
                timing["po_refreshes"] = timing.get("po_refreshes", 0) + 1
                proc.stdin.write(token.encode("ascii") + b"\n")
                proc.stdin.flush()
            if not line.endswith(b"\n"):
                raise ValueError("invalid SABR response")
            proc.stdin.close()
            return subprocess.CompletedProcess(args, proc.wait(), line)
        finally:
            if proc.poll() is None:
                proc.kill()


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
        with ExitStack() as stack:
            playback = _prepare(
                payload["id"], payload.get("cookie"), diagnostics,
                stack=stack, live_seconds=seconds, proxy=payload.get("proxy"), timing=timing,
            )
            if isinstance(playback, str):
                return playback
            prepared, refresh = playback
            timing["po_refreshes"] = 0
            run = _run_bun(["bun", str(_HELPER)], input=json.dumps(prepared).encode(),
                           refresh=refresh, timing=timing)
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
