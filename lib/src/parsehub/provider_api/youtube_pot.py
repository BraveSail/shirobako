"""Keep the MWEB extractor session alive through SABR stream validation."""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import ExitStack
from http.cookiejar import Cookie
from time import monotonic_ns, time
from typing import Any
from urllib.parse import parse_qs, urlsplit

from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE
from yt_dlp.extractor.youtube import _video as yt
from yt_dlp.extractor.youtube.pot.provider import PoTokenContext, PoTokenRequest
from yt_dlp.networking import Request, Response
from yt_dlp_plugins.extractor.getpot_bgutil_http import BgUtilHTTPPTP

from ..utils.helpers import to_int
from . import youtube_video as video
from .youtube_diagnostics import request_error

_PROVIDER = BgUtilHTTPPTP.DEFAULT_BASE_URL
_ROUTES = {f"{_PROVIDER}/ping": ("GET", "/ping"), f"{_PROVIDER}/get_pot": ("POST", "/get_pot")}


class _Quiet:
    # Provider diagnostics can include entire responses and the raw token.
    def debug(self, message: str) -> None:
        pass

    info = warning = error = debug


class _StopPlayback(Exception):
    """Only fixed reason codes may cross the worker boundary."""


class _ProviderSession(YoutubeDL):
    def __init__(self, video_id: str, proxy: str | None):
        self.video_id = video_id
        self.failure: list[Any] | None = None
        self.player_ua: str | None = None
        self.requested: set[tuple[str, str, str]] = set()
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

    def _route(self, req: Request) -> tuple[str, str, str]:
        local = _ROUTES.get(req.url)
        if local and req.method == local[0] and req.proxies == {"all": None}:
            return *local, "BGUTIL"
        url = urlsplit(req.url)
        if url.scheme == "https" and url.netloc in ("m.youtube.com", "www.youtube.com"):
            if req.method == "GET":
                if url.path == "/watch" and parse_qs(url.query).get("v") == [self.video_id]:
                    return "GET", "/watch", "WEB"
                if url.path in ("", "/"):
                    return "GET", "/", "MWEB"
                if url.path.startswith("/s/player/"):
                    return "GET", "/s/player", "MWEB"
            if req.method == "POST" and url.path in ("/youtubei/v1/next", "/youtubei/v1/player"):
                data = json.loads(req.data)
                client = "WEB" if url.path.endswith("/next") else "MWEB"
                if data.get("videoId") == self.video_id and data["context"]["client"]["clientName"] == client:
                    if client == "MWEB":
                        self.player_ua = req.headers.get("User-Agent")
                    return "POST", url.path, client
        raise _StopPlayback("player")

    def urlopen(self, req: Request) -> Response:
        # An extractor warning must never turn a failed request into another attempt.
        route = self._route(req)
        if self.failure or route in self.requested:
            raise _StopPlayback("player")
        self.requested.add(route)
        start = monotonic_ns()
        try:
            response = super().urlopen(req)
        except Exception as exc:
            code = getattr(exc, "status", None) or request_error(exc)
            phase = "read" if code in ("ReadTimeout", "ReadTimeoutError", "IncompleteRead") else "open"
            self.failure = [*route, phase, code, (monotonic_ns() - start) // 1_000_000]
            raise
        # Some backends return a response before the body has arrived.
        read = response.read

        def read_body(*args: Any, **kwargs: Any) -> Any:
            try:
                return read(*args, **kwargs)
            except Exception as exc:
                self.failure = [*route, "read", request_error(exc), (monotonic_ns() - start) // 1_000_000]
                raise

        response.read = read_body
        return response


def _validate(player: dict, video_id: str, live_seconds: int) -> None:
    state = (player.get("playabilityStatus") or {}).get("status")
    if live_seconds and state == "LIVE_STREAM_OFFLINE":
        raise _StopPlayback("not-live")
    if state != "OK":
        raise _StopPlayback("login" if state == "LOGIN_REQUIRED" else "refused")
    details = player.get("videoDetails") or {}
    if details.get("videoId") != video_id:
        raise _StopPlayback("mismatch")
    if details.get("isUpcoming") or video._is_live(player) != bool(live_seconds):
        raise _StopPlayback("not-live" if live_seconds else "mismatch")
    sd = player.get("streamingData") or {}
    if sd.get("licenseInfos") or any(f.get("drmFamilies") for f in sd.get("adaptiveFormats") or []):
        raise _StopPlayback("drm")
    if not live_seconds and (to_int(details.get("lengthSeconds")) or 0) <= 0:
        raise _StopPlayback("mismatch")


class _PlaybackIE(YoutubeIE):
    def __init__(self, ydl: _ProviderSession, live_seconds: int, timing: dict):
        super().__init__(ydl)
        self.live_seconds = live_seconds
        self.timing = timing

    @classmethod
    def ie_key(cls) -> str:
        # Keep the pinned extractor's configuration and provider lookup.
        return str(YoutubeIE.ie_key())

    def _extract_player_response(self, client: str, video_id: str, **kwargs: Any) -> dict:
        # Preserve the reason before yt-dlp drops an invalid client response.
        player: dict = super()._extract_player_response(client, video_id, **kwargs)
        _validate(player, video_id, self.live_seconds)
        return player

    def _download_initial_webpage(self, webpage_url: str, webpage_client: str, video_id: str) -> str:
        start = monotonic_ns()
        try:
            page: str | None = super()._download_initial_webpage(webpage_url, webpage_client, video_id)
            if not page:
                raise _StopPlayback("watch")
            # Reject explicit restrictions before yt-dlp can request another client.
            # Only the selected MWEB response must provide a SABR source.
            initial = self._search_json(self._YT_INITIAL_PLAYER_RESPONSE_RE, page, "player", video_id, fatal=False)
            if not initial:
                raise _StopPlayback("watch")
            _validate(initial, video_id, self.live_seconds)
            return page
        finally:
            self.timing["watch_ms"] = (monotonic_ns() - start) / 1_000_000


def _resolve_abr(ie: _PlaybackIE, source: video.SabrSource, video_id: str, player_url: str | None) -> str:
    url: str = source.abr_url
    if not source.needs_nsig:
        return url
    if player_url:
        # Use the same player cache, CookieJar and JS provider as yt-dlp's format extraction.
        request = yt.JsChallengeRequest(
            type=yt.JsChallengeType.N, video_id=video_id,
            input=yt.NChallengeInput(challenges=[video._param_value(url, "n")], player_url=player_url),
        )
        for _, response in ie._jsc_director.bulk_solve([request]):
            if response.type == yt.JsChallengeType.N:
                resolved: str | None = video.apply_solved_n([url], response.output.results).get(url)
                if resolved:
                    return resolved
    raise _StopPlayback("prepare")


def _valid_token(token: object) -> bool:
    return isinstance(token, str) and re.fullmatch(r"[A-Za-z0-9_-]{16,4096}={0,2}", token) is not None


class _GvsTokens:
    """Retain the exact request created by the pinned extractor, including its binding."""

    def __init__(self, director: Any, ydl: _ProviderSession, diagnostics: dict, timing: dict):
        self._director = director
        self._ydl = ydl
        self._diagnostics = diagnostics
        self._timing = timing
        self._request: PoTokenRequest | None = None

    def get_po_token(self, request: PoTokenRequest) -> str | None:
        token: str | None = self._director.get_po_token(request)
        if (token and request.context == PoTokenContext.GVS and request.internal_client_name == "mweb"
                and request.video_id == self._ydl.video_id):
            self._request = request.copy()
        return token

    def refresh(self) -> str | None:
        if self._request is None or self._ydl.failure:
            return None
        # 2026.12.12 hardcodes bypass_cache=False in YoutubeIE._fetch_po_token.
        # Reuse the native director and plugin with a copy of this playback's GVS request.
        request = self._request.copy()
        request.bypass_cache = True
        self._ydl.requested.discard(("POST", "/get_pot", "BGUTIL"))
        start = monotonic_ns()
        try:
            token: str | None = self._director.get_po_token(request)
            if not self._ydl.failure and _valid_token(token):
                return token
        except Exception:
            # The provider may embed credentials or a raw response in its exception.
            pass
        finally:
            elapsed = (monotonic_ns() - start) / 1_000_000
            self._timing["po_refresh_ms"] = self._timing.get("po_refresh_ms", 0) + elapsed
            if self._ydl.failure:
                self._diagnostics["requests"] = [self._ydl.failure]
        self._request = None
        return None


def _handoff(ie: _PlaybackIE, ydl: _ProviderSession, player: dict, player_url: str | None, proxy: str | None) -> dict:
    source = video.extract_sabr_source(player)
    if not source:
        raise _StopPlayback("no-source")
    sd = player["streamingData"]
    client = sd[yt.STREAMING_DATA_INNERTUBE_CONTEXT]["client"]
    version = client.get("clientVersion")
    if client.get("clientName") != "MWEB" or not re.fullmatch(r"[\d.]{1,48}", version or "") or not ydl.player_ua:
        raise _StopPlayback("no-client")
    available = sd.get(yt.STREAMING_DATA_AVAILABLE_AT_TIMESTAMP)
    if isinstance(available, (int, float)):
        ie.timing["ad_wait_ms"] = max(0, round((available - time()) * 1000))
    start = monotonic_ns()
    try:
        token = sd[yt.STREAMING_DATA_FETCH_GVS_PO_TOKEN](required=True)
    finally:
        ie.timing["po_ms"] = (monotonic_ns() - start) / 1_000_000
    if not _valid_token(token):
        raise _StopPlayback("po-token")
    url = _resolve_abr(ie, source, ydl.video_id, player_url)
    # Never pass yt-dlp callbacks, the CookieJar or alternative download URLs to Bun.
    formats = [{k: v for k, v in fmt.items() if not k.startswith("__yt_dlp_")
                and k not in ("url", "signatureCipher", "cipher")} for fmt in source.adaptive_formats]
    return {"id": ydl.video_id, "poToken": token, "url": url, "config": source.ustreamer_config,
            "formats": formats, "liveSeconds": ie.live_seconds, "proxy": proxy,
            "clientName": 2, "version": version, "ua": ydl.player_ua}


def prepare_playback(video_id: str, cookies: dict[str, str], proxy: str | None, live_seconds: int,
                     diagnostics: dict, timing: dict, *,
                     stack: ExitStack) -> tuple[dict, Callable[[], str | None]] | str:
    """Only the owning worker may request a new token for this session."""
    ydl = stack.enter_context(_ProviderSession(video_id, proxy))
    for name, value in cookies.items():
        ydl.cookiejar.set_cookie(Cookie(0, name, value, None, False, ".youtube.com", True, True,
                                       "/", True, True, None, True, None, None, {}, False))
    ie = _PlaybackIE(ydl, live_seconds, timing)
    ie.initialize()
    url = f"https://www.youtube.com/watch?v={video_id}"
    reason = "player"
    try:
        *_, responses, urls = ie._initial_extract(url, {}, url, ie._webpage_client, video_id)
        for player in responses:
            sd = player.get("streamingData") or {}
            if sd.get(yt.STREAMING_DATA_CLIENT_NAME) == "mweb":
                # Adapt only this one extractor instance for its initial GVS request.
                director = ie._pot_director
                tokens = _GvsTokens(director, ydl, diagnostics, timing)
                ie._pot_director = tokens
                try:
                    result = _handoff(ie, ydl, player, urls.get("mweb"), proxy)
                finally:
                    ie._pot_director = director
                if not ydl.failure:
                    return result, tokens.refresh
    except _StopPlayback as exc:
        reason = exc.args[0]
    except Exception:
        # Upstream exceptions can contain raw headers, signed URLs or provider tokens.
        if not ydl.failure:
            raise
    if ydl.failure:
        diagnostics["requests"] = [ydl.failure]
        reason = {"/watch": "watch", "/ping": "po-token", "/get_pot": "po-token",
                  "/s/player": "prepare"}.get(ydl.failure[1], "player")
    if reason == "not-live":
        return reason
    diagnostics["reason"] = reason
    return "unavailable"
