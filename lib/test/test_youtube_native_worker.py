"""SABR subprocess isolation, cancellation and dual-track publication checks."""
import asyncio
import json
import sys
from unittest.mock import AsyncMock

import pytest
from loguru import logger

from parsehub.errors import DownloadError
from parsehub.provider_api import youtube_native

VIDEO = "3JDi959eXcY"


def test_worker_keeps_credentials_on_stdin_and_logs_only_allowed_metrics(monkeypatch, tmp_path):
    timing = {"sabr_ms": 4, "sabr_video_itag": 399, "sabr_audio_itag": 140,
              "worker_start_ms": "cookie=secret", "evil": 7, "worker_total_ms": float("inf")}
    reply = json.dumps({"kind": "ok", "timing": timing}).encode()
    runner = AsyncMock(return_value=(0, reply, b"raw secret"))
    monkeypatch.setattr(youtube_native, "_run", runner)
    monkeypatch.setenv("YOUTUBE_COOKIE", "environment-secret")
    capture = []
    logger.enable(youtube_native.__name__)
    sink = logger.add(lambda message: capture.append(str(message)), format="{message}")
    try:
        result = asyncio.run(youtube_native._worker(
            tmp_path, 32, action="download", id=VIDEO, live_seconds=15, cookie="secret", proxy="secret"))
    finally:
        logger.remove(sink)
        logger.disable(youtube_native.__name__)
    assert result == {"kind": "ok"}
    args, kwargs = runner.await_args
    assert not any("secret" in arg for arg in args)
    assert "YOUTUBE_COOKIE" not in kwargs["env"]
    assert kwargs["env"]["HOME"] == kwargs["env"]["XDG_CACHE_HOME"] == str(tmp_path)
    assert kwargs["env"]["PARSEHUB_DUMP_RAW"] == "0"
    payload = json.loads(kwargs["data"])
    assert payload["cookie"] == "secret" and payload["proxy"] == "secret"
    assert payload["live_seconds"] == 15 and type(payload["_dispatch_ns"]) is int
    assert len(capture) == 1 and "youtube_worker_timing" in capture[0]
    assert "sabr_ms=4" in capture[0] and "sabr_video_itag=399" in capture[0] and "sabr_audio_itag=140" in capture[0]
    assert "secret" not in capture[0] and "evil" not in capture[0] and "inf" not in capture[0]


@pytest.mark.parametrize(("code", "reply"), [(0, b"bad JSON"), (0, b"[]"), (1, b'{"kind":"ok"}')])
def test_worker_does_not_publish_invalid_or_contradictory_replies(monkeypatch, tmp_path, code, reply):
    runner = AsyncMock(return_value=(code, reply, b"secret stderr"))
    monkeypatch.setattr(youtube_native, "_run", runner)
    result = asyncio.run(youtube_native._worker(tmp_path, 32, action="download", id=VIDEO, live_seconds=15))
    assert result.get("kind") != "ok"
    runner.assert_awaited_once()


def test_cancel_reaps_the_native_worker(monkeypatch, tmp_path):
    async def scenario():
        started = asyncio.Event()
        original = asyncio.create_subprocess_exec
        processes = []

        async def capture(*args, **kwargs):
            proc = await original(*args, **kwargs)
            processes.append(proc)
            started.set()
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
        task = asyncio.create_task(youtube_native._run(
            sys.executable, "-c", "import threading; threading.Event().wait()", cwd=tmp_path, timeout=15,
        ))
        try:
            await asyncio.wait_for(started.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            (proc,) = processes
            assert proc.returncode is not None
        finally:
            for proc in processes:
                if proc.returncode is None:
                    proc.kill()
                    await asyncio.wait_for(proc.wait(), 3)

    asyncio.run(scenario())


def test_full_container_duration_does_not_hide_a_short_live_audio_track():
    packet = {"pts_time": "0", "duration_time": "15"}
    doc = {"format": {"duration": "15"}, "streams": [
        {"index": 0, "codec_type": "video", "width": 1920, "height": 1080},
        {"index": 1, "codec_type": "audio"},
    ], "packets": [{**packet, "stream_index": 0}, {**packet, "stream_index": 1}]}
    assert youtube_native._check_tracks(json.dumps(doc).encode(), 15, live=True) == (1920, 1080, 15)
    doc["packets"][1]["duration_time"] = "0.576"
    with pytest.raises(DownloadError, match="不完整"):
        youtube_native._check_tracks(json.dumps(doc).encode(), 15, live=True)
    doc["packets"][1]["duration_time"] = "1"
    doc["packets"].append({"stream_index": 1, "pts_time": "14", "duration_time": "1"})
    with pytest.raises(DownloadError, match="不完整"):
        youtube_native._check_tracks(json.dumps(doc).encode(), 15, live=True)
