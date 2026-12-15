"""Exercise the installed yt-dlp extractor and bgutil plugin with only HTTP replaced."""
import base64
import io
import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit
from urllib.request import Request

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube.pot._registry import _pot_memory_cache
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError, IncompleteRead

from parsehub.provider_api import youtube_sabr as sabr
from parsehub.provider_api.youtube_diagnostics import error_detail

VIDEO = "qs4j3lmp0tQ"
TOKEN = base64.urlsafe_b64encode(b"fixture-secret-token-1234").decode()
VERSION = "2.20261210.10.00"
PLAYER_JS = "https://www.youtube.com/s/player/abcdef12/player_ias.vflset/en_US/base.js"
ABR = "https://r.googlevideo.com/videoplayback?sig=secret"
LOGIN = "LOGIN_INFO=login-secret; SAPISID=cookie-secret; SIDCC=old-secret"
SYNC = "12457890123456789012||"
VISITOR = "watch-visitor"
NEXT = "/youtubei/v1/next"
PLAYER = "/youtubei/v1/player"
ROUTES = ["/watch", "/", PLAYER, "/ping", "/get_pot"]


def config(client, logged_in, video_binding):
    cfg = {
        "INNERTUBE_CONTEXT": {"client": {
            "clientName": client, "clientVersion": VERSION, "userAgent": f"fixture-{client}",
            "visitorData": VISITOR if client == "WEB" else "mobile-visitor",
        }},
        "INNERTUBE_CLIENT_VERSION": VERSION, "PLAYER_JS_URL": PLAYER_JS, "STS": 12345,
        "LOGGED_IN": logged_in,
        "WEB_PLAYER_CONTEXT_CONFIGS": {"WEB_PLAYER_CONTEXT_CONFIG_ID_KEVLAR_WATCH": {
            "serializedExperimentFlags": f"html5_generate_content_po_token={str(video_binding).lower()}"}},
    }
    if logged_in:
        cfg.update(DATASYNC_ID=SYNC, SESSION_INDEX="0")
    return f"ytcfg.set({json.dumps(cfg)});"


@pytest.fixture
def playback(monkeypatch):
    # Production launches a fresh worker per download. Isolate yt-dlp's in-process cache here too.
    monkeypatch.setitem(_pot_memory_cache.value, "cache", None)
    watch = {"videoDetails": {"videoId": VIDEO, "lengthSeconds": "25"}, "playabilityStatus": {"status": "OK"}}
    player = {
        **watch,
        "streamingData": {"serverAbrStreamingUrl": ABR, "adaptiveFormats": [
            {"itag": 399, "url": "https://example.invalid/fallback?sig=secret"},
            {"itag": 140, "signatureCipher": "secret", "cipher": "secret"},
        ]},
        "playerConfig": {"mediaCommonConfig": {"mediaUstreamerRequestConfig": {
            "videoPlaybackUstreamerConfig": "AA=="}}},
    }
    initial = {"contents": {"fixture": True}}
    bodies = {NEXT: initial, PLAYER: player, "/ping": {"version": "2.0.2"}, "/get_pot": {"poToken": TOKEN}}
    calls, jars, cookies, requests = [], [], {}, {}
    diagnostics, timing = {}, {}

    def respond(self, req):
        path = urlsplit(req.url).path or "/"
        calls.append(path)
        jars.append(self.cookiejar)
        cookies[path] = self.cookiejar.get_cookie_header(req.url) or ""
        requests[path] = req
        body = bodies[path]
        if isinstance(body, Exception):
            raise body
        if isinstance(body, Response):
            return body
        data = body if isinstance(body, str) else json.dumps(body)
        headers = {"Content-Type": "text/html" if isinstance(body, str) else "application/json"}
        if path == "/watch":
            headers["Set-Cookie"] = "SIDCC=rotated-secret; Domain=.youtube.com; Path=/; Secure"
        response = Response(io.BytesIO(data.encode()), req.url, headers, status=200)
        # A fake transport must also implement the real HTTP handler's Set-Cookie side effect.
        self.cookiejar.extract_cookies(SimpleNamespace(info=lambda: response.headers), Request(req.url))
        return response

    monkeypatch.setattr(YoutubeDL, "urlopen", respond)

    def prepare(*, logged_in=True, video_binding=True, missing_data=False):
        # Only MWEB's flag should determine the GVS binding. WEB intentionally disagrees.
        html = config("WEB", logged_in, not video_binding) + f"\nvar ytInitialPlayerResponse = {json.dumps(watch)};"
        if not missing_data:
            html += f"\nvar ytInitialData = {json.dumps(initial)};"
        bodies.setdefault("/watch", html)
        bodies.setdefault("/", config("MWEB", logged_in, video_binding))
        result = sabr._prepare(VIDEO, LOGIN if logged_in else None, diagnostics,
                               live_seconds=0, timing=timing, stack=stack)
        if isinstance(result, str):
            return result
        prepared, session.refresh = result
        return prepared

    with ExitStack() as stack:
        session = SimpleNamespace(prepare=prepare, calls=calls, jars=jars, cookies=cookies, requests=requests,
                                  bodies=bodies, watch=watch, diagnostics=diagnostics, timing=timing)
        yield session


@pytest.mark.parametrize(("logged_in", "video_binding", "binding"), [
    (True, True, VIDEO), (False, True, VIDEO), (True, False, SYNC), (False, False, VISITOR),
])
def test_single_yt_dlp_session_through_gvs(playback, logged_in, video_binding, binding):
    result = playback.prepare(logged_in=logged_in, video_binding=video_binding)
    assert playback.calls == ROUTES
    assert all(jar is playback.jars[0] for jar in playback.jars)
    assert ("SIDCC=old-secret" in playback.cookies["/watch"]) == logged_in
    for path in ("/", PLAYER):
        assert "SIDCC=rotated-secret" in playback.cookies[path] and "old-secret" not in playback.cookies[path]
    req = playback.requests[PLAYER]
    request = json.loads(req.data)
    assert request["context"]["client"]["clientName"] == "MWEB" and request["videoId"] == VIDEO
    assert request["playbackContext"]["adPlaybackContext"]
    assert bool(req.headers.get("Authorization")) == logged_in
    assert req.headers["X-Goog-Visitor-Id"] == VISITOR
    for path in ("/ping", "/get_pot"):
        local = playback.requests[path]
        assert local.proxies == {"all": None} and not playback.cookies[path]
        assert "Authorization" not in local.headers and "Cookie" not in local.headers
        assert "secret" not in str(local.data)
    assert json.loads(playback.requests["/get_pot"].data)["content_binding"] == binding
    assert result["poToken"] == TOKEN and result["url"] == ABR and result["version"] == VERSION
    assert result["ua"] == req.headers["User-Agent"] == "fixture-MWEB"
    assert list(result["formats"]) == [{"itag": 399}, {"itag": 140}]
    assert not any(value in json.dumps(result) for value in ("cookie-secret", "rotated-secret", SYNC, VISITOR))
    assert not playback.diagnostics and playback.timing["po_ms"] >= 0 and playback.timing["ad_wait_ms"] == 0


@pytest.mark.parametrize(("logged_in", "video_binding", "binding"), [
    (True, True, VIDEO), (False, True, VIDEO), (True, False, SYNC), (False, False, VISITOR),
])
def test_pending_refresh_reuses_mweb_session_and_binding(playback, logged_in, video_binding, binding):
    prepared = playback.prepare(logged_in=logged_in, video_binding=video_binding)
    assert prepared["poToken"] == TOKEN
    first = json.loads(playback.requests["/get_pot"].data)
    assert first["bypass_cache"] is False and first["content_binding"] == binding
    for index in (1, 2):
        fresh = base64.urlsafe_b64encode(f"new-secret-token-{index}".encode()).decode()
        playback.bodies["/get_pot"] = {"poToken": fresh}
        assert playback.refresh() == fresh
        assert playback.calls == ROUTES + ["/get_pot"] * index
        assert all(jar is playback.jars[0] for jar in playback.jars)
        request = playback.requests["/get_pot"]
        assert json.loads(request.data) == {**first, "bypass_cache": True}
        assert request.proxies == {"all": None} and not playback.cookies["/get_pot"]
        assert "Cookie" not in request.headers and "Authorization" not in request.headers
        assert not playback.diagnostics
        assert fresh not in json.dumps(playback.timing)


@pytest.mark.parametrize("failure", ["TimeoutError", "HTTP 403"])
def test_failed_refresh_is_terminal_and_redacted(playback, failure, capsys):
    assert playback.prepare()["poToken"] == TOKEN
    response = Response(io.BytesIO(b"secret"), "http://127.0.0.1:4416/get_pot?key=secret", {}, status=403)
    playback.bodies["/get_pot"] = HTTPError(response) if failure == "HTTP 403" else TimeoutError("secret")
    assert playback.refresh() is None
    assert playback.calls == [*ROUTES, "/get_pot"]
    detail = error_detail(playback.diagnostics)
    assert f"POST /get_pot [BGUTIL]  {failure}" in detail
    report = json.dumps((playback.diagnostics, playback.timing, detail, capsys.readouterr()))
    assert not any(secret in report for secret in ("secret", SYNC, VISITOR, TOKEN))


def test_missing_refresh_token_never_falls_back_to_the_cached_token(playback):
    assert playback.prepare()["poToken"] == TOKEN
    playback.bodies["/get_pot"] = {"poToken": ""}
    assert playback.refresh() is None
    assert playback.calls == [*ROUTES, "/get_pot"]


def test_missing_initial_data_fetched_in_same_session(playback):
    result = playback.prepare(missing_data=True)
    assert playback.calls == ["/watch", NEXT, *ROUTES[1:]]
    assert playback.requests[NEXT].method == "POST" and json.loads(playback.requests[NEXT].data)["videoId"] == VIDEO
    assert "SIDCC=rotated-secret" in playback.cookies[NEXT]
    assert result["poToken"] == TOKEN and not playback.diagnostics


@pytest.mark.parametrize(("route", "client"), [
    ("/watch", "WEB"), (NEXT, "WEB"), ("/", "MWEB"), (PLAYER, "MWEB"), ("/ping", "BGUTIL"), ("/get_pot", "BGUTIL"),
])
def test_failed_request_is_terminal_and_redacted(playback, route, client):
    playback.bodies[route] = TimeoutError("secret")
    assert playback.prepare(missing_data=route == NEXT) == "unavailable"
    expected = ["/watch", NEXT] if route == NEXT else ROUTES[:ROUTES.index(route) + 1]
    assert playback.calls == expected
    method = "GET" if route in ("/watch", "/", "/ping") else "POST"
    detail = error_detail(playback.diagnostics)
    assert f"{method} {route} [{client}]" in detail and "TimeoutError" in detail
    assert "secret" not in json.dumps((playback.diagnostics, playback.timing, detail))


def test_watch_refusal_stops_before_next_or_mobile_client(playback):
    playback.watch["playabilityStatus"] = {"status": "LOGIN_REQUIRED", "reason": "secret"}
    assert playback.prepare(missing_data=True) == "unavailable"
    assert playback.calls == ["/watch"] and playback.diagnostics["reason"] == "login"
    assert "secret" not in json.dumps((playback.diagnostics, playback.timing))


def test_player_http_refusal_stops_before_token_request(playback):
    response = Response(io.BytesIO(b"secret"), "https://m.youtube.com/youtubei/v1/player?key=secret", {}, status=403)
    playback.bodies[PLAYER] = HTTPError(response)
    assert playback.prepare() == "unavailable" and playback.calls == ROUTES[:3]
    assert playback.diagnostics["reason"] == "player"
    assert "POST /youtubei/v1/player [MWEB]  HTTP 403" in error_detail(playback.diagnostics)
    assert "secret" not in json.dumps((playback.diagnostics, playback.timing))


def test_watch_body_read_failure_stops_before_next(playback):
    response = Response(io.BytesIO(b"secret"), "https://www.youtube.com/watch?v=secret", {})
    response.read = Mock(side_effect=IncompleteRead(6, 12))
    playback.bodies["/watch"] = response
    assert playback.prepare() == "unavailable" and playback.calls == ["/watch"]
    assert playback.diagnostics["reason"] == "watch"
    assert playback.diagnostics["requests"][0][:5] == ["GET", "/watch", "WEB", "read", "IncompleteRead"]
    assert "secret" not in json.dumps((playback.diagnostics, playback.timing))


@pytest.mark.parametrize("solved", [True, False])
def test_player_js_uses_the_same_session_and_only_the_selected_url(monkeypatch, playback, solved):
    from yt_dlp.extractor.youtube.jsc._director import JsChallengeRequestDirector

    from parsehub.provider_api import youtube_pot as pot

    url = ABR + "&n=fixture&key=keep%2Bme"
    playback.bodies[PLAYER]["streamingData"]["serverAbrStreamingUrl"] = url
    # yt-dlp selects the TV script variant for this player ID in the pinned version.
    script_path = "/s/player/abcdef12/tv-player-ias.vflset/tv-player-ias.js"
    playback.bodies[script_path] = "/* fixture */"

    def solve(director, requests):
        request, = requests
        assert request.video_id == VIDEO and request.input.challenges == ["fixture"]
        assert request.input.player_url == "https://www.youtube.com" + script_path
        ie = next(iter(director.providers.values())).ie
        assert ie._load_player(VIDEO, request.input.player_url) == "/* fixture */"
        results = {"fixture": "resolved"} if solved else {}
        return [(request, SimpleNamespace(type=pot.yt.JsChallengeType.N, output=SimpleNamespace(results=results)))]

    monkeypatch.setattr(JsChallengeRequestDirector, "bulk_solve", solve)
    result = playback.prepare()
    assert playback.calls == [*ROUTES, script_path]
    assert len({id(jar) for jar in playback.jars}) == 1
    assert "SIDCC=rotated-secret" in playback.cookies[script_path]
    if solved:
        assert result["url"] == ABR + "&n=resolved&key=keep%2Bme"
    else:
        assert result == "unavailable" and playback.diagnostics["reason"] == "prepare"


@pytest.mark.parametrize("fail", [False, True])
def test_pending_round_trip_over_private_pipes(playback, monkeypatch, tmp_path, fail):
    monkeypatch.chdir(tmp_path)

    def encoded(value):
        return base64.urlsafe_b64encode(value.encode()).decode()

    playback.bodies["/get_pot"] = {"poToken": encoded("initial-fixture")}
    data = playback.prepare()
    data.update(url="https://fixture.googlevideo.com/videoplayback?sig=secret", formats=[
        {"itag": 399, "mimeType": 'video/mp4; codecs="av01"', "qualityLabel": "1080p", "height": 1080},
        {"itag": 140, "mimeType": 'audio/mp4; codecs="mp4a"', "audioQuality": "AUDIO_QUALITY_MEDIUM"},
    ])
    responses = iter(["replacement-one", "replacement-two"])

    def refresh():
        playback.bodies["/get_pot"] = TimeoutError("secret") if fail else {"poToken": encoded(next(responses))}
        return playback.refresh()

    run = sabr._run_bun(
        ["bun", "--preload", str(sabr._HELPER.parent / "fixtures/pending.mjs"), str(sabr._HELPER)],
        input=json.dumps(data).encode(), refresh=refresh, timing=playback.timing,
    )
    assert run.returncode != 0
    reply = json.loads(run.stdout)
    assert b"secret" not in run.stdout and b"replacement" not in run.stdout
    if fail:
        assert reply["kind"] == "po-token"
        assert playback.calls == [*ROUTES, "/get_pot"]
        assert playback.diagnostics["requests"][0][:3] == ["POST", "/get_pot", "BGUTIL"]
    else:
        assert reply["kind"] == "rejected" and reply["sabr_requests"] == 4
        assert playback.calls == [*ROUTES, "/get_pot", "/get_pot"]
        assert playback.timing["po_refreshes"] == 2
