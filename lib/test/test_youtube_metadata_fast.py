"""Metadata fast path; no YouTube requests or credentials outside fixtures."""
import asyncio
import json
from http.cookiejar import CookieJar
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from yt_dlp.extractor.youtube import YoutubeIE

from parsehub.errors import ParseError
from parsehub.provider_api import youtube_native as native

VIDEO = "3JDi959eXcY"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO


def player(status="OK", video_id=VIDEO, **streaming):
    return {"playabilityStatus": {"status": status},
            "videoDetails": {"videoId": video_id, "title": "title"},
            "streamingData": streaming}


@pytest.fixture
def boundary(monkeypatch):
    """Mock only the yt-dlp network/extraction boundary."""
    state = SimpleNamespace(status="not_live", duration=20, players=[player()], formats=[],
                            full_calls=0, options=None, ie=None, cookies=None, response_id=VIDEO)

    def full(ie, *_args, **_kwargs):
        state.full_calls += 1
        if hasattr(ie, "_jsc_director"):
            ie._jsc_director.bulk_solve([])
        yield from state.formats
        yield {}

    monkeypatch.setattr(YoutubeIE, "_extract_formats_and_subtitles", full)

    class FakeDL:
        def __init__(self, options):
            state.options = options
            self.cookiejar = CookieJar()
            self.ie = None

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def add_info_extractor(self, ie):
            self.ie = state.ie = ie
            ie._jsc_director = SimpleNamespace(bulk_solve=lambda _: [])

        def extract_info(self, url, *, download, **kwargs):
            assert url == WATCH and download is False
            state.cookies = {(c.name, c.value, c.domain) for c in self.cookiejar}
            if self.ie:
                *formats, _ = self.ie._extract_formats_and_subtitles(
                    VIDEO, state.players, "https://example.invalid/player.js?secret=fixture",
                    state.status, state.duration)
            else:
                *formats, _ = full(None)
            return {"id": state.response_id, "title": "title", "description": "complete body", "channel": "author",
                    "duration": state.duration, "live_status": state.status, "view_count": 12, "like_count": 3,
                    "timestamp": 1234, "uploader_id": "@author", "thumbnail": "https://i.ytimg.com/vi/fixture/hq.jpg",
                    "formats": formats, "width": 999, "height": 999,
                    "url": "https://example.invalid/?signature=fixture", "http_headers": {"Cookie": "secret"}}

    monkeypatch.setattr(native, "YoutubeDL", FakeDL)
    return state


@pytest.mark.parametrize("status,duration", [("not_live", 20), ("was_live", 20), ("is_live", None)])
def test_metadata_does_not_wait_for_media_formats(boundary, status, duration):
    boundary.status, boundary.duration = status, duration
    info = native._probe(VIDEO, "LOGIN_INFO=fixture-only", "http://127.0.0.1:8090")
    assert boundary.full_calls == 0
    assert info["id"] == VIDEO and info["live_status"] == status
    assert info["title"] == "title" and info["description"] == "complete body" and info["channel"] == "author"
    assert info["duration"] == duration and info["view_count"] == 12 and info["like_count"] == 3
    assert info["timestamp"] == 1234 and info["uploader_id"] == "@author"
    assert info["width"] is None and info["height"] is None
    assert set(info) == set(native._META)
    assert "signature=fixture" not in json.dumps(info) and "fixture-only" not in json.dumps(info)
    assert boundary.cookies == {("LOGIN_INFO", "fixture-only", ".youtube.com")}
    assert boundary.options["proxy"] == "http://127.0.0.1:8090"
    assert boundary.options["cachedir"] is False and boundary.options["remote_components"] == set()


@pytest.mark.parametrize("status,duration,players", [
    ("not_live", 20, [player("LOGIN_REQUIRED")]),
    ("not_live", 20, [player("UNPLAYABLE")]),
    ("not_live", 20, [player(video_id="ABCDEFGHIJK")]),
    ("not_live", 20, [player(licenseInfos=[{}])]),
    ("not_live", None, [player()]),
    (None, 20, [player()]),
    ("is_upcoming", None, [player()]),
    ("post_live", 20, [player()]),
])
def test_uncertain_or_restricted_metadata_keeps_existing_validation(boundary, status, duration, players):
    boundary.status, boundary.duration, boundary.players = status, duration, players
    with pytest.raises(ParseError):
        native._probe(VIDEO, None, None)
    assert boundary.full_calls == 1


def test_full_fallback_preserves_selected_dimensions(boundary):
    boundary.players = [player("LOGIN_REQUIRED")]
    boundary.formats = [{"url": "https://example.invalid/media", "vcodec": "h264"}]
    info = native._probe(VIDEO, None, None)
    assert boundary.full_calls == 1 and info["width"] == 999 and info["height"] == 999


def test_wrong_final_id_is_not_accepted(boundary):
    boundary.response_id = "ABCDEFGHIJK"
    with pytest.raises(ParseError):
        native._probe(VIDEO, None, None)


def test_timing_reports_only_fixed_numeric_fields(monkeypatch, tmp_path):
    capture = []
    runner = AsyncMock(return_value=(0, json.dumps({"kind": "ok", "metadata": {"id": VIDEO},
        "timing": {"initial_ms": 4, "ejs_ms": 0, "formats_ms": 1, "deferred": 1,
                   "worker_import_ms": "cookie=secret", "evil": 7,
                   "worker_total_ms": float("inf")}}).encode(), b"raw secret"))
    monkeypatch.setattr(native, "_run", runner)
    monkeypatch.setenv("YOUTUBE_COOKIE", "environment-secret")
    # Library logging is disabled by default; enable the exact module just for this test.
    from loguru import logger
    logger.enable(native.__name__)
    sink = logger.add(lambda message: capture.append(str(message)), format="{message}")
    try:
        result = asyncio.run(native._worker(tmp_path, 22, action="probe", id=VIDEO, cookie="secret", proxy="secret"))
    finally:
        logger.remove(sink)
        logger.disable(native.__name__)
    assert result == {"kind": "ok", "metadata": {"id": VIDEO}}
    args, kwargs = runner.await_args
    assert not any("secret" in arg for arg in args)
    assert "YOUTUBE_COOKIE" not in kwargs["env"]
    assert kwargs["env"]["HOME"] == kwargs["env"]["XDG_CACHE_HOME"] == str(tmp_path)
    payload = json.loads(kwargs["data"])
    assert payload["cookie"] == "secret" and payload["proxy"] == "secret"
    assert type(payload["_dispatch_ns"]) is int
    assert len(capture) == 1 and "youtube_worker_timing" in capture[0]
    assert "initial_ms=4" in capture[0] and "ejs_ms=0" in capture[0]
    assert "secret" not in capture[0] and "evil" not in capture[0] and "inf" not in capture[0]


def test_full_probe_records_ejs_and_keeps_formats(boundary):
    boundary.formats = [{"url": "https://example.invalid/media", "vcodec": "h264"}]
    timing = {}
    info = native._probe(VIDEO, None, None, timing=timing, defer_formats=False)
    assert boundary.full_calls == 1 and info["width"] == 999
    assert timing["deferred"] == 0
    assert 0 <= timing["ejs_ms"] <= timing["formats_ms"]


def test_unknown_yt_dlp_version_uses_stock_extractor(monkeypatch, boundary):
    from parsehub.provider_api import youtube_probe
    monkeypatch.setattr(youtube_probe, "__version__", "other")
    with pytest.raises(ParseError):
        native._probe(VIDEO, None, None)
    assert boundary.ie is None and boundary.full_calls == 1


@pytest.mark.parametrize("status,seconds,expected", [("is_live", 15, "ok"), ("was_live", 15, "not-live"),
    ("not_live", 0, "ok"), ("was_live", 0, "ok"), ("is_live", 0, "unavailable"), ("post_live", 15, "not-live")])
def test_timed_download_still_uses_native_formats_and_state_guard(monkeypatch, status, seconds, expected):
    from parsehub.provider_api import youtube_native_worker as worker
    calls = []

    def full(_ie, *_args):
        calls.append("full")
        yield {"url": "https://example.invalid/media"}
        yield {}

    monkeypatch.setattr(YoutubeIE, "_extract_formats_and_subtitles", full)

    class FakeDL:
        def __init__(self, options):
            self.options = options
            self.cookiejar = CookieJar()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def add_info_extractor(self, ie):
            self.ie = ie
            ie._jsc_director = SimpleNamespace(bulk_solve=lambda _: [])

        def extract_info(self, url, *, download):
            assert download is True and url == WATCH and self.ie.defer_formats is False
            assert self.options["format"] == (native.LIVE_FORMAT if seconds else native.VOD_FORMAT)
            assert self.options["live_from_start"] is False and self.options["retries"] == 0
            assert not self.options["skip_unavailable_fragments"]
            assert self.options["proxy"] == "http://127.0.0.1:8090"
            assert {(c.name, c.value, c.domain) for c in self.cookiejar} == {
                ("LOGIN_INFO", "fixture-only", ".youtube.com"),
            }
            *formats, _ = self.ie._extract_formats_and_subtitles(VIDEO, [player()], None, status, 20)
            assert formats
            info = {"id": VIDEO, "live_status": status}
            if self.options["match_filter"](info, incomplete=False):
                return None
            if seconds:
                (section,) = list(self.options["download_ranges"](info, self))
                assert (section["start_time"], section["end_time"]) == (0, 15)
            else:
                assert "download_ranges" not in self.options
            return info

    monkeypatch.setattr(worker, "YoutubeDL", FakeDL)
    timing = {}
    assert worker.download({"id": VIDEO, "live_seconds": seconds, "cookie": "LOGIN_INFO=fixture-only",
                            "proxy": "http://127.0.0.1:8090"}, timing=timing) == expected
    assert calls == ["full"] and timing["deferred"] == 0
