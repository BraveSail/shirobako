"""Test the pinned yt-dlp + bgutil path without live credentials or network access."""
import base64
import io
import json
from urllib.parse import urlsplit

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube.pot._registry import _pot_memory_cache
from yt_dlp.networking import Response

from parsehub.provider_api import youtube_pot as pot
from parsehub.provider_api import youtube_sabr as sabr
from parsehub.provider_api.youtube_diagnostics import error_detail

VIDEO = "qs4j3lmp0tQ"
TOKEN = base64.urlsafe_b64encode(b"fixture-secret-token-1234").decode()
VERSION = "2.20261210.10.00"
PLAYER_JS = "https://www.youtube.com/s/player/abcdef12/player_ias.vflset/en_US/base.js"


def config(client):
    cfg = {"INNERTUBE_CONTEXT": {"client": {"clientName": client, "clientVersion": VERSION,
                                             "visitorData": "fixture-visitor"}},
           "INNERTUBE_CLIENT_VERSION": VERSION, "PLAYER_JS_URL": PLAYER_JS, "STS": 12345,
           "WEB_PLAYER_CONTEXT_CONFIGS": {"WEB_PLAYER_CONTEXT_CONFIG_ID_KEVLAR_WATCH": {
               "serializedExperimentFlags": "html5_generate_content_po_token=true"}}}
    return f"ytcfg.set({json.dumps(cfg)});"


@pytest.fixture
def playback(monkeypatch):
    # Production launches a fresh worker per download. Isolate yt-dlp’s process cache here too.
    monkeypatch.setitem(_pot_memory_cache.value, "cache", None)
    calls = []
    player = {"videoDetails": {"videoId": VIDEO, "lengthSeconds": "25"},
              "playabilityStatus": {"status": "OK"},
              "streamingData": {"serverAbrStreamingUrl": "https://r.googlevideo.com/videoplayback?sig=secret",
                                "adaptiveFormats": [{"itag": 399}]}}
    bodies = {"/": config("MWEB"), "/youtubei/v1/player": player, "/ping": {"version": "2.0.2"},
              "/get_pot": {"poToken": TOKEN}}

    def respond(self, req):
        path = urlsplit(req.url).path or "/"
        calls.append((path, req))
        body = bodies[path]
        if isinstance(body, Exception):
            raise body
        data = body if isinstance(body, str) else json.dumps(body)
        return Response(io.BytesIO(data.encode()), req.url, {"Content-Type": "application/json"}, status=200)

    monkeypatch.setattr(YoutubeDL, "urlopen", respond)
    return calls, bodies


def resolve(diagnostics, timing):
    return pot.get_sabr_player(VIDEO, config("WEB"), {"SID": "cookie-secret"}, None, diagnostics, timing)


def test_resolve_uses_mweb_gvs_callback_and_local_provider(playback):
    calls, _ = playback
    diagnostics, timing = {}, {}
    result = resolve(diagnostics, timing)
    assert [path for path, _ in calls] == ["/", "/youtubei/v1/player", "/ping", "/get_pot"]
    request = json.loads(calls[1][1].data)
    assert request["context"]["client"]["clientName"] == "MWEB" and request["videoId"] == VIDEO
    assert request["playbackContext"]["adPlaybackContext"]
    local = calls[-1][1]
    assert local.proxies == {"all": None} and "cookie-secret" not in str(local.data)
    assert json.loads(local.data)["content_binding"] == VIDEO
    player, token, version, ua = result
    assert token == TOKEN and version == VERSION and ua
    assert json.dumps(player["streamingData"]["adaptiveFormats"]) == '[{"itag": 399}]'
    assert not diagnostics and timing["po_ms"] >= 0 and timing["ad_wait_ms"] == 0


@pytest.mark.parametrize(("route", "client"), [("/youtubei/v1/player", "MWEB"), ("/get_pot", "BGUTIL")])
def test_failed_request_is_terminal_and_redacted(playback, route, client):
    calls, bodies = playback
    bodies[route] = TimeoutError("secret")
    diagnostics, timing = {}, {}
    result = sabr._resolve_player(VIDEO, config("WEB"), {}, None, diagnostics, timing)
    assert not result or not result[1]
    assert [path for path, _ in calls].count(route) == 1 and calls[-1][0] == route
    assert f"POST {route} [{client}]  TimeoutError" in error_detail(diagnostics)
    assert "secret" not in json.dumps((diagnostics, timing))
