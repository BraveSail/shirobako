"""Exercise SABR-only dispatch with a fresh watch page and isolated subprocesses."""
import io
import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube.pot._registry import _pot_memory_cache
from yt_dlp.networking import Response

from parsehub.provider_api import youtube_pot as pot
from parsehub.provider_api import youtube_sabr as sabr
from parsehub.provider_api.youtube_diagnostics import error_detail

VIDEO = "qs4j3lmp0tQ"
SOURCE = "https://r.googlevideo.com/videoplayback?sig=secret"
PROXY = "http://user:proxy-secret@proxy.invalid:8080"


@pytest.fixture
def session(monkeypatch, tmp_path):
    page = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"videoId": VIDEO, "title": "fixture", "lengthSeconds": "25"},
        "streamingData": {
            "serverAbrStreamingUrl": SOURCE, "adaptiveFormats": [{"itag": 399}, {"itag": 140}],
            # The presence of an alternative must never enable non-SABR downloads.
            "formats": [{"itag": 18, "url": "https://cdn.invalid/watch?sig=secret"}],
            "hlsManifestUrl": "https://cdn.invalid/live?sig=secret",
        },
        "playerConfig": {"mediaCommonConfig": {"mediaUstreamerRequestConfig": {
            "videoPlaybackUstreamerConfig": "AA=="}}},
    }
    helper = tmp_path / "sabr.mjs"
    helper.touch()
    monkeypatch.setitem(_pot_memory_cache.value, "cache", None)
    watch = Mock(return_value=page)
    player = Mock(return_value=page)
    credentials = SimpleNamespace(token="fixture-token-secret", version="2.20261210.10.00", ua="fixture-ua")
    prepare = Mock(wraps=pot._resolve_abr)

    def respond(self, req):
        path = urlsplit(req.url).path or "/"
        if path in ("/watch", "/"):
            client = "WEB" if path == "/watch" else "MWEB"
            cfg = {
                "INNERTUBE_CONTEXT": {"client": {"clientName": client, "clientVersion": credentials.version,
                                                 "userAgent": credentials.ua, "visitorData": "fixture"}},
                "PLAYER_JS_URL": "https://www.youtube.com/s/player/abcdef12/player_ias.vflset/en_US/base.js",
                "STS": 12345,
            }
            data = f"ytcfg.set({json.dumps(cfg)});"
            if path == "/watch":
                body = watch(self.cookiejar.get_cookie_header(req.url), self.params["proxy"])
                data += f"\nvar ytInitialPlayerResponse = {json.dumps(body)};"
                data += '\nvar ytInitialData = {"contents":{"fixture":true}};'
        elif path == "/youtubei/v1/player":
            body = player(json.loads(req.data)["videoId"], self.params["proxy"])
            if body is None:
                raise TimeoutError("fixture-secret")
            data = json.dumps(body)
        elif path == "/ping":
            data = '{"version":"2.0.2"}'
        elif path == "/get_pot":
            data = json.dumps({"poToken": credentials.token})
        else:
            raise AssertionError("unexpected request")
        return Response(io.BytesIO(data.encode()), req.url, {}, status=200)

    run = Mock(side_effect=AssertionError("unexpected subprocess or fallback"))
    monkeypatch.setattr(sabr, "_HELPER", helper)
    monkeypatch.setattr(sabr, "shutil", SimpleNamespace(which=lambda _: "bun"))
    monkeypatch.setattr(YoutubeDL, "urlopen", respond)
    monkeypatch.setattr(pot, "_resolve_abr", prepare)
    monkeypatch.setattr(sabr, "_run_bun", run)
    monkeypatch.setattr(sabr, "subprocess", SimpleNamespace(run=run, PIPE=-1, DEVNULL=-3))
    return SimpleNamespace(page=page, watch=watch, player=player, prepare=prepare, run=run, helper=helper,
                           credentials=credentials)


def execute(session, seconds=0, proxy=PROXY):
    diagnostics, timing = {}, {}
    payload = {"id": VIDEO, "live_seconds": seconds, "cookie": "SID=cookie-secret", "proxy": proxy}
    status = sabr.download_sabr(payload, diagnostics, timing)
    assert status in ("ok", "not-live", "unavailable")
    assert timing["live_seconds"] == seconds and timing["sabr_ms"] >= 0
    assert "secret" not in json.dumps((diagnostics, timing))
    for call in session.run.call_args_list:
        assert "secret" not in str(call.args)
    return status, diagnostics, timing


def set_live(session):
    session.page["videoDetails"].update(isLive=True, isLiveContent=True, lengthSeconds="0")


def reply(kind="ok", **fields):
    data = {"kind": kind, "video": 399, "audio": 140, "extra": "secret", **fields}
    return SimpleNamespace(returncode=int(kind != "ok"), stdout=json.dumps(data).encode())


@pytest.mark.parametrize("mode", ["vod", "replay", "live"])
@pytest.mark.parametrize("proxy", [None, PROXY, "https://proxy.invalid:8443"])
def test_fresh_session_and_proxy_follow_the_entire_download(session, mode, proxy):
    seconds = 15 if mode == "live" else 0
    if seconds:
        set_live(session)
    elif mode == "replay":
        # A completed live broadcast with a positive duration is a normal VOD.
        session.page["videoDetails"]["isLiveContent"] = True
    session.run.side_effect = [reply(overlapMs=16000, audioOffsetMs=976), SimpleNamespace(returncode=0)]
    status, diagnostics, timing = execute(session, seconds, proxy)
    assert status == "ok" and not diagnostics
    session.watch.assert_called_once()
    assert "SID=cookie-secret" in session.watch.call_args.args[0]
    assert session.watch.call_args.args[1] == (proxy or "")
    session.player.assert_called_once_with(VIDEO, proxy or "")
    session.prepare.assert_called_once()
    bun, mux = session.run.call_args_list
    assert bun.args[0] == ["bun", str(session.helper)]
    data = json.loads(bun.kwargs["input"])
    assert "cookie-secret" not in str(data)
    assert data["clientName"] == 2 and data["poToken"] == "fixture-token-secret" and data["ua"] == "fixture-ua"
    assert data["id"] == VIDEO and data["url"] == SOURCE and data["proxy"] == proxy
    assert data["liveSeconds"] == seconds and data["version"] == "2.20261210.10.00"
    assert data["config"] == "AA==" and data["formats"] == session.page["streamingData"]["adaptiveFormats"]
    assert "cdn.invalid" not in str(data)
    args = mux.args[0]
    assert args[0] == "ffmpeg" and args[-1] == "capture.mp4"
    assert "0:v:0" in args and "1:a:0" in args
    assert [args[i + 1] for i, key in enumerate(args) if key == "-protocol_whitelist"] == ["file", "file"]
    if seconds:
        assert args[args.index("-t") + 1] == "15" and timing["overlap_ms"] == 16000
        assert args.index("-ss") < args.index("-i") and args[args.index("-ss") + 1] == "976ms"
    else:
        assert "-ss" not in args and "-t" not in args and "overlap_ms" not in timing
    assert timing["sabr_video_itag"] == 399 and timing["sabr_audio_itag"] == 140


@pytest.mark.parametrize("now", [True, None])
def test_scheduled_end_time_does_not_stop_a_live_broadcast(session, now):
    set_live(session)
    session.page["microformat"] = {"playerMicroformatRenderer": {
        "liveBroadcastDetails": {"isLiveNow": now, "endTimestamp": "2099-12-13T19:30:00Z"}}}
    session.run.side_effect = [reply(overlapMs=16000, audioOffsetMs=0), SimpleNamespace(returncode=0)]
    assert execute(session, 15)[0] == "ok"


@pytest.mark.parametrize("change", ["replay", "upcoming", "offline", "ended"])
def test_live_clip_never_turns_into_a_replay(session, change):
    session.page["videoDetails"]["isLiveContent"] = True
    if change == "upcoming":
        session.page["videoDetails"].update(isUpcoming=True, lengthSeconds="0")
    if change == "ended":
        set_live(session)
        session.page["microformat"] = {"playerMicroformatRenderer": {
            "liveBroadcastDetails": {"endTimestamp": "2020-12-13T12:00:00Z"}}}
    if change == "offline":
        session.page["playabilityStatus"]["status"] = "LIVE_STREAM_OFFLINE"
    assert execute(session, 15)[0] == "not-live"
    session.prepare.assert_not_called()
    session.run.assert_not_called()


@pytest.mark.parametrize(("change", "reason"), [
    ("login", "login"), ("drm", "drm"), ("track-drm", "drm"), ("wrong-id", "mismatch"),
    ("upcoming", "mismatch"), ("live", "mismatch"), ("zero", "mismatch"),
    ("no-client", "no-client"), ("unresolved", "prepare"),
])
def test_unusable_sources_are_terminal_even_with_direct_urls(session, change, reason):
    page = session.page
    if change == "login":
        page["playabilityStatus"]["status"] = "LOGIN_REQUIRED"
    elif change == "drm":
        page["streamingData"]["licenseInfos"] = [{}]
    elif change == "track-drm":
        page["streamingData"]["adaptiveFormats"][0]["drmFamilies"] = ["fixture"]
    elif change == "wrong-id":
        page["videoDetails"]["videoId"] = "ABCDEFGHIJK"
    elif change == "upcoming":
        page["videoDetails"]["isUpcoming"] = True
    elif change == "live":
        set_live(session)
    elif change == "zero":
        page["videoDetails"]["lengthSeconds"] = "0"
    elif change == "no-client":
        session.credentials.version = "invalid"
    elif change == "unresolved":
        session.prepare.side_effect = pot._StopPlayback("prepare")
    status, diagnostics, _ = execute(session)
    assert status == "unavailable" and diagnostics["reason"] == reason
    assert error_detail(diagnostics)
    session.run.assert_not_called()


@pytest.mark.parametrize("seconds", [0, 15])
@pytest.mark.parametrize("missing", ["serverAbrStreamingUrl", "adaptiveFormats", "playerConfig"])
def test_missing_sabr_data_never_uses_direct_formats_or_hls(session, seconds, missing):
    if seconds:
        set_live(session)
    if missing == "playerConfig":
        del session.page[missing]
    else:
        del session.page["streamingData"][missing]
    status, diagnostics, _ = execute(session, seconds)
    assert status == "unavailable" and diagnostics["reason"] == "no-source"
    session.prepare.assert_not_called()
    session.run.assert_not_called()


@pytest.mark.parametrize("missing", ["bun", "helper", "proxy"])
def test_unsupported_environment_never_connects_directly(monkeypatch, session, missing):
    proxy = PROXY
    if missing == "bun":
        monkeypatch.setattr(sabr.shutil, "which", lambda _: None)
    elif missing == "helper":
        session.helper.unlink()
    else:
        proxy = "socks5://user:secret@proxy.invalid:1080"
    status, diagnostics, _ = execute(session, 15, proxy)
    assert status == "unavailable" and diagnostics["reason"] == ("proxy" if missing == "proxy" else "runtime")
    session.watch.assert_not_called()
    session.run.assert_not_called()


@pytest.mark.parametrize("overlap", [None, False, 14999, "16000", 15000.5])
def test_live_requires_confirmed_overlap_before_mux(session, overlap):
    set_live(session)
    session.run.side_effect = [reply(overlapMs=overlap)]
    status, diagnostics, _ = execute(session, 15)
    assert status == "unavailable" and diagnostics["reason"] == "short"
    session.run.assert_called_once()


@pytest.mark.parametrize("fields", [{}, {"audioOffsetMs": False}, {"audioOffsetMs": "976"}, {"audioOffsetMs": 1.5}])
def test_live_requires_valid_track_offset_before_mux(session, fields):
    set_live(session)
    session.run.side_effect = [reply(overlapMs=16000, **fields)]
    status, diagnostics, _ = execute(session, 15)
    assert status == "unavailable" and diagnostics["reason"] == "sabr"
    session.run.assert_called_once()


@pytest.mark.parametrize("seconds", [0, 15])
@pytest.mark.parametrize(("kind", "detail"), [
    ("rejected", "状态 3"), ("http", "POST /videoplayback [SABR]  HTTP 403  5.40s"),
    ("no-tracks", "双轨"), ("empty", "空轨道"), ("mux", "合并失败"),
])
def test_media_failure_never_starts_a_second_backend(session, seconds, kind, detail):
    if seconds:
        set_live(session)
    session.run.side_effect = (
        [reply(overlapMs=15000, audioOffsetMs=0), SimpleNamespace(returncode=1)] if kind == "mux"
        else [reply(kind, status=403, ms=5400)]
    )
    status, diagnostics, _ = execute(session, seconds)
    assert status == "unavailable" and detail in error_detail(diagnostics)
    assert session.run.call_count == (2 if kind == "mux" else 1)
    session.watch.assert_called_once()


@pytest.mark.parametrize(("change", "reason"), [
    ("wrong-id", "mismatch"), ("wrong-mode", "mismatch"), ("restricted", "login"),
    ("drm", "drm"), ("no-token", "po-token"), ("no-player", "player"), ("no-source", "no-source"),
])
def test_mweb_response_is_checked_independently(session, change, reason):
    player = deepcopy(session.page)
    if change == "wrong-id":
        player["videoDetails"]["videoId"] = "ABCDEFGHIJK"
    elif change == "wrong-mode":
        player["videoDetails"]["isLive"] = True
    elif change == "restricted":
        player["playabilityStatus"]["status"] = "LOGIN_REQUIRED"
    elif change == "drm":
        player["streamingData"]["licenseInfos"] = [{}]
    elif change == "no-source":
        del player["streamingData"]["serverAbrStreamingUrl"]
    if change == "no-token":
        session.credentials.token = ""
    session.player.return_value = None if change == "no-player" else player
    status, diagnostics, _ = execute(session)
    assert status == "unavailable" and diagnostics["reason"] == reason
    session.player.assert_called_once()
    session.prepare.assert_not_called()
    session.run.assert_not_called()


def test_mweb_token_is_never_paired_with_web_stream(session):
    player = deepcopy(session.page)
    player["streamingData"]["serverAbrStreamingUrl"] = SOURCE + "&client=mweb"
    session.player.return_value = player
    session.credentials.version = "2.0"
    session.credentials.ua = "mweb-ua"
    session.run.side_effect = [reply("rejected", sps_first=2, sps_last=3, sps_changes=1, sps_at_ms=60769,
                                     media_ms=60769, sabr_requests=5, token="secret")]
    status, diagnostics, timing = execute(session)
    assert status == "unavailable" and diagnostics["reason"] == "rejected"
    session.run.assert_called_once()
    data = json.loads(session.run.call_args.kwargs["input"])
    assert data["url"].endswith("&client=mweb") and data["poToken"] == "fixture-token-secret"
    assert data["version"] == "2.0" and data["ua"] == "mweb-ua"
    assert timing["sps_first"] == 2 and timing["sps_last"] == 3 and timing["sps_changes"] == 1
    assert timing["sps_at_ms"] == timing["media_ms"] == 60769 and timing["sabr_requests"] == 5
    assert "第 5 次请求，媒体进度 60.769 秒，初始状态 2" in error_detail(diagnostics)
