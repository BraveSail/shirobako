"""The bot's cancellable worker. Calls yt_dlp as a library, not its CLI."""
import json
import sys
from typing import Any

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError as YtDlpError
from yt_dlp.utils import download_range_func

from ..errors import ParseError
from .youtube_native import LIVE_FORMAT, VIDEO_ID, VOD_FORMAT, LibraryLog, _probe, add_session, library_options


def download(payload: dict[str, Any]) -> str:
    video_id = payload["id"]
    seconds = payload["live_seconds"]
    if not isinstance(video_id, str) or not VIDEO_ID.fullmatch(video_id) or seconds not in (0, 15):
        return "unavailable"
    log = LibraryLog()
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
    try:
        with YoutubeDL(options) as ydl:
            add_session(ydl, payload.get("cookie"))
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=True)
    except (YtDlpError, ValueError, OSError):
        info = None
    if mismatch:
        return "not-live" if seconds else "unavailable"
    if log.refused or not info or info.get("id") != video_id:
        return "unavailable"
    return "ok"


def main() -> int:
    try:
        payload = json.loads(sys.stdin.buffer.read(64 * 1024 + 1))
        if payload["action"] == "probe" and VIDEO_ID.fullmatch(payload["id"]):
            reply = {"kind": "ok", "metadata": _probe(payload["id"], payload.get("cookie"), payload.get("proxy"))}
        elif payload["action"] == "download":
            reply = {"kind": download(payload)}
        else:
            reply = {"kind": "unavailable"}
    except (TypeError, KeyError, ValueError, OSError, YtDlpError, ParseError):
        reply = {"kind": "unavailable"}
    print(json.dumps(reply), flush=True)
    return int(reply["kind"] != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
