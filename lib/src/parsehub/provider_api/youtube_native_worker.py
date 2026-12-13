"""Cancellable YouTube worker for googlevideo and the yt-dlp library."""
import json
import sys
from contextlib import suppress
from pathlib import Path
from time import monotonic_ns
from typing import Any

from yt_dlp import YoutubeDL
from yt_dlp.postprocessor import PostProcessor
from yt_dlp.utils import DownloadError as YtDlpError
from yt_dlp.utils import download_range_func

from ..errors import ParseError
from .youtube_diagnostics import failure_reason, trace_requests
from .youtube_native import (
    DOWNLOAD_SIZE_FILE,
    LIVE_FORMAT,
    VIDEO_ID,
    VOD_FORMAT,
    LibraryLog,
    _probe,
    add_session,
    library_options,
)


class _ReportDownloadSize(PostProcessor):
    def run(self, info):
        formats = info.get("requested_formats") or [info]
        sizes = [item.get("filesize") or item.get("filesize_approx") for item in formats]
        if all(type(size) is int and size > 0 for size in sizes):
            with suppress(OSError):
                Path(DOWNLOAD_SIZE_FILE).write_text(str(sum(sizes)), encoding="ascii")
        return [], info


def download(
    payload: dict[str, Any], *, timing: dict[str, float] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> str:
    video_id = payload["id"]
    seconds = payload["live_seconds"]
    if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id) or seconds not in (0, 15):
        return "unavailable"
    log = LibraryLog()
    failure = ""
    mismatch = False

    def match(info: dict[str, Any], *, incomplete: bool = False) -> str | None:
        nonlocal mismatch
        if log.refused:
            return "Provider declined this session"
        if incomplete:
            return None
        state = info.get("live_status")
        wrong_mode = bool(seconds) != (state == "is_live") or state in {"is_upcoming", "post_live"}
        if info.get("id") != video_id or wrong_mode:
            mismatch = True
            return "YouTube video identity or live state changed"
        return None

    options = library_options(payload.get("proxy"), log) | {
        "format": LIVE_FORMAT if seconds else VOD_FORMAT,
        "hls_use_mpegts": False, "outtmpl": "capture.%(ext)s",
        "overwrites": False, "continuedl": False, "match_filter": match,
    }
    if seconds:
        options["download_ranges"] = download_range_func([], [(0, seconds)])
    else:
        options.update(format_sort=["res", "vcodec:av01"], format_sort_force=True)
    setup_start = monotonic_ns()
    try:
        with YoutubeDL(options) as ydl:
            if diagnostics is not None:
                trace_requests(ydl, diagnostics)
            add_session(ydl, payload.get("cookie"))
            if not seconds and payload.get("report_size"):
                ydl.add_post_processor(_ReportDownloadSize(), when="before_dl")
            if timing is not None:
                from .youtube_probe import install_timed_extractor

                install_timed_extractor(ydl, timing, defer_formats=False, log=log)
            extract_start = monotonic_ns()
            if timing is not None:
                timing["library_setup_ms"] = (extract_start - setup_start) / 1_000_000
            try:
                info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
            finally:
                if timing is not None:
                    timing["extract_call_ms"] = (monotonic_ns() - extract_start) / 1_000_000
    except (YtDlpError, ValueError, OSError) as exc:
        failure = failure_reason(exc)
        info = None
    if diagnostics is not None:
        if mismatch or (info and info.get("id") != video_id):
            diagnostics["reason"] = "mismatch"
        elif failure or log.refused or not info:
            diagnostics["reason"] = failure or ("refused" if log.refused else "empty")
    if mismatch:
        return "not-live" if seconds else "unavailable"
    if log.refused or not info or info.get("id") != video_id:
        return "unavailable"
    return "ok"


def main() -> int:
    # Parent and worker share the monotonic clock on supported Python/OS versions.
    # This includes interpreter/package import, not merely the OS spawn syscall.
    started = monotonic_ns()
    timing: dict[str, float] = {}
    operation_started = started
    reply: dict[str, Any]
    try:
        payload = json.loads(sys.stdin.buffer.read(64 * 1024 + 1))
        if not isinstance(payload, dict):
            raise ValueError("invalid worker input")
        dispatch = payload.get("_dispatch_ns")
        if type(dispatch) is int and 0 < dispatch <= started:
            timing["worker_start_ms"] = (started - dispatch) / 1_000_000
        operation_started = monotonic_ns()
        if payload["action"] == "probe" and VIDEO_ID.fullmatch(payload["id"]):
            reply = {"kind": "ok", "metadata": _probe(
                payload["id"], payload.get("cookie"), payload.get("proxy"), timing=timing)}
        elif payload["action"] == "download":
            diagnostics: dict[str, Any] = {}
            from .youtube_sabr import download_vod

            if not isinstance(payload.get("id"), str) or not VIDEO_ID.fullmatch(payload["id"]):
                raise ValueError("invalid video ID")
            kind = download_vod(payload, diagnostics, timing)
            if kind is None:
                kind = download(payload, timing=timing, diagnostics=diagnostics)
            reply = {"kind": kind}
            if reply["kind"] == "unavailable":
                reply["diagnostics"] = diagnostics
        else:
            reply = {"kind": "unavailable"}
    except (TypeError, KeyError, ValueError, OSError, YtDlpError, ParseError):
        reply = {"kind": "unavailable"}
    timing["operation_ms"] = (monotonic_ns() - operation_started) / 1_000_000
    timing["worker_total_ms"] = (monotonic_ns() - started) / 1_000_000
    reply["timing"] = timing
    print(json.dumps(reply), flush=True)
    return int(reply["kind"] != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
