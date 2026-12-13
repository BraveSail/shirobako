"""Keep only bounded, allow-listed failures from a single yt-dlp download."""
from contextlib import suppress
from time import monotonic_ns
from typing import Any
from urllib.parse import urlsplit

from yt_dlp.networking.exceptions import HTTPError

_CLIENTS = {
    "1": "WEB", "2": "MWEB", "3": "ANDROID", "5": "IOS", "7": "TVHTML5", "28": "ANDROID_VR",
    "56": "WEB_EMBEDDED_PLAYER", "62": "WEB_CREATOR", "67": "WEB_REMIX", "75": "TVHTML5_SIMPLY",
    "92": "IOS_PRODUCER", "101": "VISIONOS",
}
_ROUTES = ("/youtubei/v1/player", "/youtubei/v1/next", "/watch", "/embed/", "/s/player/",
           "/iframe_api", "/api/manifest/", "/videoplayback", "/tv")
_ERRORS = ("ConnectTimeout", "ReadTimeout", "ReadTimeoutError", "ConnectTimeoutError", "TimeoutError",
           "Timeout", "ConnectionResetError", "ConnectionRefusedError", "RemoteDisconnected", "gaierror",
           "ProxyError", "CertificateVerifyError", "SSLError", "IncompleteRead", "TransportError",
           "ConnectionError", "RequestError", "OSError")
_REASONS = {
    "formats": "没有可用的音视频格式", "selection": "没有符合要求的音视频格式",
    "login": "需要登录或验证会话", "private": "私享视频", "region": "当前地区不可用",
    "mismatch": "视频 ID 或直播状态已变化", "invalid": "视频或会话参数无效",
    "io": "本地文件操作失败", "library": "yt-dlp 下载失败", "refused": "播放器报告访问受限",
    "sabr": "googlevideo SABR 取流失败", "mux": "SABR 音视频合并失败",
    "watch": "获取 YouTube 播放页失败", "drm": "视频受 DRM 保护",
    "rejected": "googlevideo SABR 流保护验证被拒绝（状态 3）",
    "empty": "没有返回视频信息",
}
_LIMIT = 6


def failure_reason(exc: Exception) -> str:
    if isinstance(exc, ValueError):
        return "invalid"
    if isinstance(exc, OSError):
        return "io"
    # Never forward the string itself. It can contain signed URLs or session data.
    message = str(exc).lower()
    for fragment, reason in (("requested format is not available", "selection"), ("no video formats", "formats"),
                             ("no formats", "formats"), ("sign in", "login"), ("private video", "private"),
                             ("not available in your country", "region")):
        if fragment in message:
            return reason
    return "library"


def request_error(exc: BaseException) -> str | int:
    name = "RequestError"
    for _ in range(6):
        if isinstance(exc, HTTPError):
            return exc.status
        if type(exc).__name__ in _ERRORS and name in ("RequestError", "TransportError", "ConnectionError"):
            name = type(exc).__name__
        cause = getattr(exc, "cause", None) or exc.__cause__
        if not isinstance(cause, BaseException):
            break
        exc = cause
    return name


def trace_requests(ydl: Any, diagnostics: dict[str, Any]) -> None:
    """Observe request and response failures. Never change retry or selection decisions."""
    original = ydl.urlopen
    events = diagnostics["requests"] = []

    def urlopen(request):
        start = monotonic_ns()

        def record(phase, exc):
            with suppress(Exception):
                path = urlsplit(getattr(request, "url", request)).path
                route = next((p for p in _ROUTES if path == p or (p.endswith("/") and path.startswith(p))), "other")
                client = _CLIENTS.get(getattr(request, "headers", {}).get("X-YouTube-Client-Name"), "")
                method = getattr(request, "method", "GET")
                elapsed = (monotonic_ns() - start) // 1_000_000
                events.append([method if method in ("GET", "POST", "HEAD") else "?", route, client,
                               phase, request_error(exc), elapsed])
                del events[:-_LIMIT]

        try:
            response = original(request)
        except Exception as exc:
            record("open", exc)
            raise
        # yt-dlp streams responses. A 200 at open does not rule out a read timeout.
        read = response.read

        def traced_read(*args, **kwargs):
            try:
                return read(*args, **kwargs)
            except Exception as exc:
                record("read", exc)
                raise

        response.read = traced_read
        return response

    ydl.urlopen = urlopen


def error_detail(data: Any) -> str:
    """Validate the worker JSON again before it can reach logs or Telegram."""
    if not isinstance(data, dict):
        return ""
    reason = data.get("reason")
    lines = [_REASONS[reason]] if isinstance(reason, str) and reason in _REASONS else []
    events = data.get("requests")
    if isinstance(events, list):
        for event in events[-_LIMIT:]:
            if not isinstance(event, list) or len(event) != 6:
                continue
            method, route, client, phase, error, ms = event
            if (method not in ("GET", "POST", "HEAD", "?") or route not in (*_ROUTES, "other")
                    or (client not in ("", "SABR") and client not in _CLIENTS.values()) or phase not in ("open", "read")
                    or type(ms) is not int or not 0 <= ms <= 1_000_000):
                continue
            if type(error) is int and 400 <= error <= 599:
                error = f"HTTP {error}"
            elif error not in _ERRORS:
                continue
            label = f" [{client}]" if client else ""
            step = "读取响应体 " if phase == "read" else ""
            lines.append(f"{method} {route}{label}  {step}{error}  {ms / 1000:.2f}s")
    return "\n".join(lines)
