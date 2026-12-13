"""SABR routing runs in the private worker, after the preview and before publication."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from parsehub.provider_api import youtube_sabr as sabr
from parsehub.provider_api.youtube_diagnostics import error_detail

VIDEO = "qs4j3lmp0tQ"
SOURCE = "https://r.googlevideo.com/videoplayback?sig=secret"


def watch():
    return {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"videoId": VIDEO, "title": "fixture", "lengthSeconds": "25"},
        "streamingData": {"serverAbrStreamingUrl": SOURCE, "adaptiveFormats": [{"itag": 399}]},
        "playerConfig": {"mediaCommonConfig": {"mediaUstreamerRequestConfig": {
            "videoPlaybackUstreamerConfig": "AA=="}}},
    }


@pytest.fixture
def page(monkeypatch):
    data = watch()
    monkeypatch.setattr(sabr.video, "_fetch_watch_page", AsyncMock(return_value=(
        data, '"INNERTUBE_CLIENT_VERSION":"2.20261210.10.00"')))
    return data


@pytest.mark.parametrize("block", ["drm", "login", "wrong-id", "live", "upcoming"])
def test_refusal_or_changed_video_is_terminal(page, block):
    if block == "drm":
        page["streamingData"]["licenseInfos"] = [{}]
    elif block == "login":
        page["playabilityStatus"]["status"] = "LOGIN_REQUIRED"
    elif block == "wrong-id":
        page["videoDetails"]["videoId"] = "ABCDEFGHIJK"
    else:
        page["videoDetails"]["isLive" if block == "live" else "isUpcoming"] = True
    diagnostics = {}
    assert asyncio.run(sabr._prepare(VIDEO, None, diagnostics)) == "unavailable"
    assert error_detail(diagnostics)


def test_absent_source_allows_native_path(page):
    del page["streamingData"]["serverAbrStreamingUrl"]
    assert asyncio.run(sabr._prepare(VIDEO, None, {})) is None


@pytest.mark.parametrize("payload", [{"live_seconds": 15}, {"live_seconds": 0, "proxy": "http://proxy.invalid"}])
def test_live_and_explicit_proxy_keep_native_path(page, payload):
    assert sabr.download_vod(payload, {}, {}) is None
    sabr.video._fetch_watch_page.assert_not_awaited()


@pytest.mark.parametrize("kind", ["ok", "rejected", "http", "no-tracks", "mux"])
def test_private_pipe_and_no_second_backend_after_request(page, monkeypatch, kind, tmp_path):
    helper = tmp_path / "sabr.mjs"
    helper.touch()
    monkeypatch.setattr(sabr, "_HELPER", helper)
    monkeypatch.setattr(sabr.shutil, "which", lambda _: "bun")
    ok = kind in ("ok", "mux")
    result = {"kind": "ok" if ok else kind, "video": 399, "audio": 140, "status": 403, "ms": 5400}
    run = Mock(side_effect=[
        SimpleNamespace(returncode=int(not ok), stdout=json.dumps(result)),
        SimpleNamespace(returncode=int(kind == "mux")),
    ])
    monkeypatch.setattr(sabr.subprocess, "run", run)
    diagnostics, timing = {}, {}
    status = sabr.download_vod({"live_seconds": 0, "id": VIDEO, "cookie": "SID=private"}, diagnostics, timing)
    assert run.call_count == (2 if ok else 1)
    call = run.call_args_list[0]
    assert "secret" not in str(call.args) and "private" not in str(call.kwargs["input"])
    assert json.loads(call.kwargs["input"])["url"] == SOURCE
    assert "secret" not in str((diagnostics, timing))
    if kind == "ok":
        assert status == "ok" and timing["sabr_video_itag"] == 399
    elif kind == "no-tracks":
        assert status is None
    else:
        assert status == "unavailable"
        text = error_detail(diagnostics)
        assert {"http": "POST /videoplayback [SABR]  HTTP 403  5.40s",
                "rejected": "状态 3", "mux": "合并失败"}[kind] in text
