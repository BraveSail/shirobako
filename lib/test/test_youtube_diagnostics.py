"""Exercise the worker JSON boundary and user-facing failures without network access."""
import asyncio
import io
import json
import sys
from contextlib import ExitStack, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from parsehub.errors import DownloadRefused
from parsehub.provider_api import youtube_native as native
from parsehub.provider_api import youtube_native_worker as worker
from parsehub.provider_api import youtube_sabr as sabr

VIDEO = "qs4j3lmp0tQ"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"


@pytest.fixture
def logs(monkeypatch):
    lines = []
    logger = Mock()
    logger.bind.return_value.info.side_effect = lambda fmt, *args: lines.append(fmt.format(*args))
    monkeypatch.setattr(native, "logger", logger)
    monkeypatch.setattr(native.shutil, "which", lambda name: "/fixture/ffprobe" if name == "ffprobe" else None)
    return lines


def run_in_process(monkeypatch):
    """Exercise real worker JSON and parent validation without starting a process."""
    async def dispatch(*args, data, **kwargs):
        assert args[-1] == "parsehub.provider_api.youtube_native_worker"
        out = io.StringIO()
        with monkeypatch.context() as patch, redirect_stdout(out):
            patch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
            status = await asyncio.to_thread(worker.main)
        assert "secret" not in out.getvalue()
        return status, out.getvalue().encode(), b"secret stderr"

    monkeypatch.setattr(native, "_run", dispatch)


def refused(tmp_path, seconds=0):
    with pytest.raises(DownloadRefused) as caught:
        asyncio.run(native.download_standard_video(
            VIDEO, output_dir=tmp_path, expected_duration=20, live_seconds=seconds,
            cookie="LOGIN_INFO=secret", proxy="http://secret.invalid",
        ))
    assert caught.value.source_url == WATCH
    assert not list(tmp_path.iterdir())
    return caught.value.reason


@pytest.mark.parametrize(("reply", "expected"), [
    ({"kind": "http", "status": 403}, "HTTP 403"),
    ({"kind": "http", "status": 429}, "HTTP 429"),
    ({"kind": "network", "error": "TimeoutError"}, "TimeoutError"),
    ({"kind": "stream", "error": "ECONNRESET"}, "读取响应体 ECONNRESET"),
])
def test_sabr_failure_reaches_log_and_notice_once(monkeypatch, tmp_path, logs, reply, expected):
    run_in_process(monkeypatch)
    monkeypatch.setattr(sabr, "_HELPER", Mock(is_file=Mock(return_value=True)))
    monkeypatch.setattr(sabr.shutil, "which", lambda name: name)
    prepare = Mock(return_value=({"url": "https://cdn.invalid?sig=secret"}, Mock()))
    monkeypatch.setattr(sabr, "_prepare", prepare)
    result = SimpleNamespace(returncode=1, stdout=json.dumps(reply | {"ms": 1230, "raw": "secret"}))
    command = Mock(return_value=result)
    monkeypatch.setattr(sabr, "_run_bun", command)
    reason = refused(tmp_path)
    command.assert_called_once()
    assert len(logs) == 1 and "outcome=unavailable" in logs[0]
    for text in (reason, logs[0]):
        assert text.count("POST /videoplayback [SABR]") == 1
        assert expected in text and "1.23s" in text and "secret" not in text


@pytest.mark.parametrize("error", ["ConnectTimeout", "ReadTimeout"])
def test_watch_timeout_names_the_request_without_raw_text(monkeypatch, error):
    from yt_dlp import YoutubeDL

    exc = type(error, (Exception,), {})("secret")
    monkeypatch.setattr(YoutubeDL, "urlopen", Mock(side_effect=exc))
    diagnostics = {}
    with ExitStack() as stack:
        assert sabr._prepare(VIDEO, None, diagnostics, stack=stack) == "unavailable"
    text = native.error_detail(diagnostics)
    assert "GET /watch [WEB]" in text and error in text and "secret" not in text
    assert ("读取响应体" in text) == (error == "ReadTimeout")


@pytest.mark.parametrize("field", range(6))
def test_parent_rejects_untrusted_worker_fields(monkeypatch, tmp_path, logs, field):
    safe = ["GET", "/watch", "WEB", "open", 429, 250]
    unsafe = safe.copy()
    unsafe[field] = "secret"
    payload = {"kind": "unavailable", "detail": "secret", "timing": {"initial_ms": "secret"},
               "diagnostics": {"reason": "secret", "requests": [unsafe, safe]}}
    monkeypatch.setattr(native, "_run", AsyncMock(return_value=(1, json.dumps(payload).encode(), b"secret")))
    reason = refused(tmp_path)
    for text in (reason, logs[0]):
        assert "secret" not in text and text.count("GET /watch") == 1
        assert "HTTP 429" in text and "0.25s" in text


@pytest.mark.parametrize(("seconds", "limit"), [(0, 120), (15, 32)])
def test_worker_deadline_is_not_an_http_timeout(monkeypatch, tmp_path, logs, seconds, limit):
    process = Mock(communicate=AsyncMock(side_effect=TimeoutError), returncode=None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    monkeypatch.setattr(native.os, "killpg", Mock(), raising=False)
    reason = refused(tmp_path, seconds)
    assert "整体超时" in reason and str(limit) in reason and "HTTP" not in reason
    assert "outcome=worker_timeout" in logs[0] and f"timeout={limit}s" in logs[0]


def test_total_deadline_identifies_last_media_request_without_claiming_it_timed_out(monkeypatch, tmp_path, logs):
    async def delayed(*args, cwd, **kwargs):
        (cwd / "sabr-request").write_text("secret")
        raise native._WorkerTimeout("secret")

    monkeypatch.setattr(native, "_run", delayed)
    for text in (refused(tmp_path, 15), logs[0]):
        assert "POST /videoplayback [SABR]" in text and "秒前" in text
        assert "secret" not in text and "ReadTimeout" not in text


@pytest.mark.parametrize("payload", [
    {"action": "probe", "id": VIDEO, "live_seconds": 0},
    {"action": "download", "id": VIDEO, "live_seconds": 30},
    {"action": "download", "id": "wrong", "live_seconds": 15},
])
def test_no_legacy_probe_or_invalid_capture(monkeypatch, tmp_path, logs, payload):
    run_in_process(monkeypatch)
    backend = Mock(side_effect=AssertionError("unexpected media request"))
    monkeypatch.setattr(worker, "download_sabr", backend)
    assert asyncio.run(native._worker(tmp_path, 32, **payload))["kind"] == "unavailable"
    backend.assert_not_called()


def test_success_does_not_log_stale_failures(monkeypatch, tmp_path, logs):
    reply = {"kind": "ok", "diagnostics": {"requests": [["GET", "/watch", "WEB", "open", 403, 1]]}}
    monkeypatch.setattr(native, "_run", AsyncMock(return_value=(0, json.dumps(reply).encode(), b"secret")))
    result = asyncio.run(native._worker(tmp_path, 120, action="download", id=VIDEO, live_seconds=0))
    assert result == {"kind": "ok"}
    assert "outcome=ok" in logs[0]
    assert "HTTP 403" not in logs[0] and "secret" not in logs[0]
