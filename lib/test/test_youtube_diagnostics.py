"""Exercise the worker JSON boundary and user-facing failures without network access."""
import asyncio
import io
import json
import sys
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from requests.exceptions import ConnectTimeout, ReadTimeout
from yt_dlp import YoutubeDL
from yt_dlp.networking.common import Request, Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError as YtDlpError

from parsehub.errors import DownloadRefused
from parsehub.provider_api import youtube_native as native
from parsehub.provider_api import youtube_native_worker as worker

VIDEO = "qs4j3lmp0tQ"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"
PLAYER = "https://www.youtube.com/youtubei/v1/player?key=secret"
MEDIA = "https://media.invalid/videoplayback?sig=secret"


@pytest.fixture
def logs(monkeypatch):
    lines = []
    logger = Mock()
    logger.bind.return_value.info.side_effect = lambda fmt, *args: lines.append(fmt.format(*args))
    monkeypatch.setattr(native, "logger", logger)
    monkeypatch.setattr(native.shutil, "which", lambda name: "/fixture/ffprobe" if name == "ffprobe" else None)
    return lines


def run_in_process(monkeypatch, extract, send):
    """Keep real worker.main, JSON transport and parent validation. Replace only I/O."""
    class OfflineDL(YoutubeDL):
        def urlopen(self, request):
            return send(request)

        def extract_info(self, url, *, download):
            assert download and url == WATCH
            return extract(self)

    async def dispatch(*args, data, **kwargs):
        assert args[-1] == "parsehub.provider_api.youtube_native_worker"
        out = io.StringIO()
        with monkeypatch.context() as patch, redirect_stdout(out):
            patch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(data)))
            status = worker.main()
        assert "secret" not in out.getvalue()
        return status, out.getvalue().encode(), b"secret stderr"

    monkeypatch.setattr(worker, "YoutubeDL", OfflineDL)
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


def deny(request):
    raise HTTPError(Response(io.BytesIO(), request.url, {}, status=403, reason="secret"))


def test_three_denied_player_requests_reach_log_and_notice(monkeypatch, tmp_path, logs):
    def extract(ydl):
        for client in ("7", "56", "1"):
            headers = {"X-YouTube-Client-Name": client, "Authorization": "secret"}
            with pytest.raises(HTTPError):
                ydl.urlopen(Request(PLAYER, data=b"secret", headers=headers))
        raise YtDlpError("No video formats found: secret")

    run_in_process(monkeypatch, extract, deny)
    reason = refused(tmp_path)
    assert len(logs) == 1 and "outcome=unavailable" in logs[0]
    for text in (reason, logs[0]):
        assert text.count("HTTP 403") == 3 and "secret" not in text
        for client in ("TVHTML5", "WEB_EMBEDDED_PLAYER", "WEB"):
            assert f"POST /youtubei/v1/player [{client}]" in text


@pytest.mark.parametrize("phase", ["open", "read"])
def test_network_timeout_identifies_request_and_phase(monkeypatch, tmp_path, logs, phase):
    def send(request):
        if phase == "open":
            raise TransportError(cause=ConnectTimeout("secret"))
        response = Response(io.BytesIO(), request.url, {})
        response.read = Mock(side_effect=TransportError(cause=ReadTimeout("secret")))
        return response

    def extract(ydl):
        with pytest.raises(TransportError):
            ydl.urlopen(Request(MEDIA)).read(1024)
        raise YtDlpError("secret: unable to download")

    run_in_process(monkeypatch, extract, send)
    reason = refused(tmp_path)
    for text in (reason, logs[0]):
        assert "GET /videoplayback" in text and "secret" not in text
        assert ("读取响应体 ReadTimeout" if phase == "read" else "ConnectTimeout") in text
        assert "整体超时" not in text


@pytest.mark.parametrize("field", range(6))
def test_parent_rejects_untrusted_worker_fields(monkeypatch, tmp_path, logs, field):
    safe = ["GET", "/watch", "", "open", 429, 250]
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


def test_recovered_request_does_not_mark_success_as_failed(monkeypatch, tmp_path, logs):
    def extract(ydl):
        with pytest.raises(HTTPError):
            ydl.urlopen(Request(PLAYER))
        return {"id": VIDEO, "live_status": "not_live"}

    run_in_process(monkeypatch, extract, deny)
    result = asyncio.run(native._worker(tmp_path, 120, action="download", id=VIDEO, live_seconds=0))
    assert result == {"kind": "ok"}
    assert "outcome=ok" in logs[0]
    assert "HTTP 403" not in logs[0] and "secret" not in logs[0]
