"""Native worker behavior, no calls to YouTube or the yt-dlp executable."""
import asyncio
import json
import sys
from http.cookiejar import CookieJar

import pytest
from yt_dlp import YoutubeDL

from parsehub.errors import DownloadError
from parsehub.provider_api import youtube_native, youtube_native_worker

VIDEO = "3JDi959eXcY"


@pytest.mark.parametrize(("av1_height", "selection"), [(720, "avc"), (1080, "av1"), (1440, "avc")])
def test_vod_prefers_resolution_then_av1_within_the_cap(monkeypatch, av1_height, selection):
    url = "https://example.invalid/media.mp4"
    formats = [
        {"format_id": "avc", "vcodec": "avc1.640028", "acodec": "mp4a.40.2",
         "width": 1920, "height": 1080, "url": url, "source_preference": 5},
        {"format_id": "av1", "vcodec": "av01.0.08M.08", "acodec": "none",
         "width": av1_height * 16 // 9, "height": av1_height, "url": url},
        {"format_id": "audio", "vcodec": "none", "acodec": "mp4a.40.2", "url": url},
    ]

    class Native(YoutubeDL):
        def extract_info(self, url, *, download):
            info = self.process_video_result(
                {"id": VIDEO, "title": "fixture", "live_status": "not_live", "formats": formats},
                download=False,
            )
            assert info["format_id"] == ("av1+audio" if selection == "av1" else "avc")
            return info

    monkeypatch.setattr(youtube_native_worker, "YoutubeDL", Native)
    assert youtube_native_worker.download({"id": VIDEO, "live_seconds": 0}) == "ok"


@pytest.mark.parametrize(("sizes", "expected"), [([{"filesize": 600}, {"filesize_approx": 100}], "700"),
                                                ([{"filesize": 600}, {}], None)])
def test_download_estimate_requires_sizes_for_all_tracks(monkeypatch, tmp_path, sizes, expected):
    monkeypatch.chdir(tmp_path)
    youtube_native_worker._ReportDownloadSize().run({"requested_formats": sizes})
    path = tmp_path / youtube_native.DOWNLOAD_SIZE_FILE
    assert (path.read_text() if path.exists() else None) == expected


@pytest.mark.parametrize(("status", "live_seconds", "result"), [
    ("is_live", 15, "ok"), ("was_live", 15, "not-live"), ("is_upcoming", 15, "not-live"),
    ("not_live", 0, "ok"), ("was_live", 0, "ok"), ("is_live", 0, "unavailable"),
])
def test_native_worker_routes_live_and_refuses_replay(monkeypatch, status, live_seconds, result):
    calls = []

    class Native:
        def __init__(self, options):
            self.options = options
            self.cookiejar = CookieJar()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def extract_info(self, url, *, download):
            calls.append(url)
            assert download is True
            assert self.options["proxy"] == "http://127.0.0.1:8090"
            assert self.options["live_from_start"] is False
            assert self.options["skip_unavailable_fragments"] is False
            assert self.options["retries"] == 0
            assert {(x.name, x.value, x.domain) for x in self.cookiejar} == {
                ("LOGIN_INFO", "fixture-only", ".youtube.com"),
            }
            info = {"id": VIDEO, "live_status": status}
            assert self.options["match_filter"]({}, incomplete=True) is None
            if self.options["match_filter"](info, incomplete=False):
                return None
            if live_seconds:
                assert self.options["format"] == "best[protocol^=m3u8][height<=1080]"
                (section,) = list(self.options["download_ranges"](info, self))
                assert (section["start_time"], section["end_time"]) == (0, 15)
            else:
                assert "download_ranges" not in self.options
            return info

    monkeypatch.setattr(youtube_native_worker, "YoutubeDL", Native)
    payload = {"id": VIDEO, "live_seconds": live_seconds, "cookie": "LOGIN_INFO=fixture-only",
               "proxy": "http://127.0.0.1:8090"}
    assert youtube_native_worker.download(payload) == result
    assert calls == ["https://www.youtube.com/watch?v=" + VIDEO]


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
