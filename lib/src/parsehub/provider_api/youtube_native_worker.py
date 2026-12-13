"""One bounded YouTube SABR operation. Only sanitized diagnostics cross stdout."""
import json
import sys
from time import monotonic_ns
from typing import Any

from .youtube_native import VIDEO_ID
from .youtube_sabr import download_sabr


def main() -> int:
    started = monotonic_ns()
    timing: dict[str, float] = {}
    diagnostics: dict[str, Any] = {}
    kind = "unavailable"
    try:
        raw = sys.stdin.buffer.read(64 * 1024 + 1)
        payload = json.loads(raw)
        if (len(raw) > 64 * 1024 or not isinstance(payload, dict) or payload.get("action") != "download"
                or not isinstance(payload.get("id"), str) or not VIDEO_ID.fullmatch(payload["id"])
                or type(payload.get("live_seconds")) is not int or payload["live_seconds"] not in (0, 15)
                or any(payload.get(k) is not None and not isinstance(payload[k], str) for k in ("proxy", "cookie"))):
            raise ValueError("invalid worker input")
        dispatch = payload.get("_dispatch_ns")
        if type(dispatch) is int and 0 < dispatch <= started:
            timing["worker_start_ms"] = (started - dispatch) / 1_000_000
        kind = download_sabr(payload, diagnostics, timing)
    except (TypeError, KeyError, ValueError, OSError):
        diagnostics["reason"] = "invalid"
    timing["worker_total_ms"] = (monotonic_ns() - started) / 1_000_000
    reply = {"kind": kind, "timing": timing}
    if kind == "unavailable":
        reply["diagnostics"] = diagnostics
    print(json.dumps(reply), flush=True)
    return int(kind != "ok")


if __name__ == "__main__":
    raise SystemExit(main())
