"""Only fixed names, HTTP codes and bounded timings can reach logs or Telegram."""
from typing import Any

_ERRORS = ("ConnectTimeout", "ReadTimeout", "ReadTimeoutError", "ConnectTimeoutError", "TimeoutError",
           "Timeout", "ConnectionResetError", "ConnectionRefusedError", "RemoteDisconnected", "gaierror",
           "ProxyError", "CertificateVerifyError", "SSLError", "IncompleteRead", "TransportError",
           "ConnectionError", "RequestError", "OSError", "AbortError", "ECONNRESET", "ETIMEDOUT",
           "ConnectionRefused", "ConnectionClosed", "SocketError", "StreamError")
_REASONS = {
    "login": "需要登录或验证会话", "mismatch": "视频 ID 或直播状态已变化",
    "invalid": "视频或会话参数无效", "refused": "播放器报告访问受限",
    "sabr": "googlevideo SABR 取流失败", "mux": "SABR 音视频合并失败",
    "watch": "获取 YouTube 播放页失败", "drm": "视频受 DRM 保护",
    "player": "未能取得 YouTube MWEB 播放响应",
    "po-token": "未能取得本次 SABR 播放所需的 PO Token",
    "rejected": "googlevideo SABR 流保护验证被拒绝（状态 3）",
    "runtime": "缺少 Bun 或 SABR 下载组件", "no-source": "播放页未提供可用的 SABR 流",
    "no-client": "播放页缺少播放器版本", "prepare": "SABR 播放地址准备失败",
    "no-tracks": "SABR 没有符合要求的音视频双轨", "empty": "SABR 返回了空轨道",
    "short": "直播已中断，音视频共同覆盖不足 15 秒", "stream": "SABR 媒体流中断",
    "proxy": "SABR 下载需要 HTTP 或 HTTPS 代理，未改用直连",
}


def request_error(exc: BaseException) -> str | int:
    name = "RequestError"
    for _ in range(6):
        code = getattr(getattr(exc, "response", None), "status_code", None)
        if type(code) is int and 400 <= code <= 599:
            return code
        if type(exc).__name__ in _ERRORS and name in ("RequestError", "TransportError", "ConnectionError"):
            name = type(exc).__name__
        cause = getattr(exc, "cause", None) or exc.__cause__
        if not isinstance(cause, BaseException):
            break
        exc = cause
    return name


def error_detail(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    reason = data.get("reason")
    lines = [_REASONS[reason]] if isinstance(reason, str) and reason in _REASONS else []
    rejection = data.get("rejection")
    if reason == "rejected" and isinstance(rejection, list) and len(rejection) == 3:
        first, position, count = rejection
        if (type(first) is int and first in (1, 2, 3) and type(position) is int and 0 <= position <= 86_400_000
                and type(count) is int and 1 <= count <= 1_000_000):
            lines.append(f"POST /videoplayback [SABR]  第 {count} 次请求，"
                         f"媒体进度 {position / 1000:.3f} 秒，初始状态 {first}")
    events = data.get("requests")
    if isinstance(events, list):
        for event in events[-6:]:
            if not isinstance(event, list) or len(event) != 6:
                continue
            method, route, client, phase, error, ms = event
            if ((method, route, client) not in (("GET", "/watch", "WEB"), ("POST", "/videoplayback", "SABR"),
                                                     ("GET", "/", "MWEB"), ("GET", "/s/player", "MWEB"),
                                                     ("POST", "/youtubei/v1/next", "WEB"),
                                                     ("POST", "/youtubei/v1/player", "MWEB"),
                                                     ("GET", "/ping", "BGUTIL"), ("POST", "/get_pot", "BGUTIL"))
                    or phase not in ("open", "read") or type(ms) is not int or not 0 <= ms <= 1_000_000):
                continue
            if type(error) is int and 300 <= error <= 599:
                error = f"HTTP {error}"
            elif error not in _ERRORS:
                continue
            step = "读取响应体 " if phase == "read" else ""
            lines.append(f"{method} {route} [{client}]  {step}{error}  {ms / 1000:.2f}s")
    return "\n".join(lines)
