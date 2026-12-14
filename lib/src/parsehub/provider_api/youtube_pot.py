"""Resolve a matched MWEB player response and media token inside the worker."""
from __future__ import annotations

import json
import re
from http.cookiejar import Cookie
from time import monotonic_ns, time
from urllib.parse import urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.extractor.youtube import _video as yt
from yt_dlp_plugins.extractor.getpot_bgutil_http import BgUtilHTTPPTP

from .youtube_diagnostics import request_error

_PROVIDER = BgUtilHTTPPTP.DEFAULT_BASE_URL
_ROUTES = {f"{_PROVIDER}/ping": ("GET", "/ping"), f"{_PROVIDER}/get_pot": ("POST", "/get_pot")}


class _Quiet:
    # Provider diagnostics can include entire responses and the raw token.
    def debug(self, message: str) -> None:
        pass

    info = warning = error = debug


class _ProviderSession(YoutubeDL):
    def __init__(self, proxy: str | None):
        self.failure = None
        self.requested_player = False
        super().__init__({
            "quiet": True, "logger": _Quiet(), "cachedir": False, "proxy": proxy or "",
            "socket_timeout": 8, "skip_download": True, "retries": 0, "extractor_retries": 0,
            "js_runtimes": {"bun": {}}, "remote_components": set(),
            # yt-dlp can append other clients for live or restricted responses.
            "extractor_args": {"youtube": {
                "player_client": ["mweb", "-android", "-web_embedded", "-web_creator"],
                "use_ad_playback_context": ["true"],
            }},
        }, auto_init=False)

    def _route(self, req):
        local = _ROUTES.get(req.url)
        if local and req.method == local[0] and req.proxies == {"all": None}:
            return *local, "BGUTIL"
        url = urlsplit(req.url)
        if url.scheme == "https" and url.netloc in ("m.youtube.com", "www.youtube.com"):
            if req.method == "GET" and url.path in ("", "/"):
                return "GET", "/", "MWEB"
            if req.method == "GET" and url.path.startswith("/s/player/"):
                return "GET", "/s/player", "MWEB"
            if req.method == "POST" and url.path == "/youtubei/v1/player" and not self.requested_player:
                if json.loads(req.data)["context"]["client"]["clientName"] == "MWEB":
                    self.requested_player = True
                    return "POST", "/youtubei/v1/player", "MWEB"
        raise ValueError("Unexpected playback request")

    def urlopen(self, req):
        if self.failure:
            raise ValueError("Previous playback request failed")
        route = self._route(req)
        start = monotonic_ns()
        try:
            return super().urlopen(req)
        except Exception as exc:
            code = getattr(exc, "status", None) or request_error(exc)
            self.failure = [*route, "open", code, (monotonic_ns() - start) // 1_000_000]
            raise


def get_sabr_player(video_id: str, html: str, cookies: dict[str, str], proxy: str | None,
                    diagnostics: dict, timing: dict) -> tuple[dict, str, str, str] | None:
    """Use the GVS callback attached by yt-dlp to this exact player response."""
    with _ProviderSession(proxy) as ydl:
        for name, value in cookies.items():
            ydl.cookiejar.set_cookie(Cookie(0, name, value, None, False, ".youtube.com", True, True,
                                           "/", True, True, None, True, None, None, {}, False))
        ie = YoutubeIE(ydl)
        ie.initialize()
        cfg = ie.extract_ytcfg(video_id, html)
        premium = ie._is_premium_subscriber(ie.extract_yt_initial_data(video_id, html, fatal=False))
        try:
            responses, urls = ie._extract_player_responses(["mweb"], video_id, html, "web", cfg, premium)
            for player in responses:
                sd = player.get("streamingData") or {}
                if sd.get(yt.STREAMING_DATA_CLIENT_NAME) != "mweb":
                    continue
                client = sd[yt.STREAMING_DATA_INNERTUBE_CONTEXT]["client"]
                version = client.get("clientVersion")
                if client.get("clientName") != "MWEB" or not re.fullmatch(r"[\d.]{1,48}", version or ""):
                    return None
                ua = ie._get_default_ytcfg("mweb")["INNERTUBE_CONTEXT"]["client"]["userAgent"]
                if urls.get("mweb"):
                    player["assets"] = {"js": urls["mweb"]}
                # yt-dlp annotates formats with private functions, never serialize them to Bun.
                for fmt in sd.get("adaptiveFormats") or []:
                    for key in list(fmt):
                        if key.startswith("__yt_dlp_"):
                            del fmt[key]
                token = ""
                if ((player.get("playabilityStatus") or {}).get("status") == "OK"
                        and (player.get("videoDetails") or {}).get("videoId") == video_id
                        and sd.get("serverAbrStreamingUrl")):
                    available = sd.get(yt.STREAMING_DATA_AVAILABLE_AT_TIMESTAMP)
                    if isinstance(available, (int, float)):
                        timing["ad_wait_ms"] = max(0, round((available - time()) * 1000))
                    start = monotonic_ns()
                    try:
                        token = sd[yt.STREAMING_DATA_FETCH_GVS_PO_TOKEN](required=True)
                    finally:
                        timing["po_ms"] = (monotonic_ns() - start) / 1_000_000
                if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,4096}={0,2}", token):
                    token = ""
                return player, token, version, ua
        finally:
            if ydl.failure:
                diagnostics["requests"] = [ydl.failure]
    return None
