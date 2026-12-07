"""Native YouTube integration: metadata, route, and visibility contracts."""
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from parsehub.parsers.parser import youtube
from parsehub.provider_api import youtube_native, youtube_video
from parsehub.provider_api.youtube_video import SabrSource, SelectedStreams, YoutubeVideo
from parsehub.types import VideoFile
from parsehub.utils.helpers import SecretCookie

VIDEO = '3JDi959eXcY'
WATCH = 'https://www.youtube.com/watch?v=' + VIDEO


def test_runtime_parser_has_no_sabr_download_method():
    assert not hasattr(youtube.YtbVideoParseResult, '_download_via_sabr')


@pytest.mark.parametrize("live", [False, True])
def test_download_reports_real_bytes_before_worker_finishes(monkeypatch, tmp_path, live):
    async def scenario():
        updates = asyncio.Queue()
        reported = []

        async def report(current, total, unit, marker, *, live_mode):
            assert marker == "callback arg" and live_mode == live and unit == "bytes"
            reported.append((current, total))
            updates.put_nowait((current, total))

        async def worker(folder, timeout, **request):
            assert request["report_size"] and request["live_seconds"] == (15 if live else 0)
            video = folder / ("capture.mp4.part" if live else "capture.f399.mp4.part")
            if not live:
                (folder / youtube_native.DOWNLOAD_SIZE_FILE).write_text("1000")
                (folder / "capture.f399.mp4.part-Frag2").write_bytes(b"x" * 900)
            video.write_bytes(b"x" * 230)
            assert await asyncio.wait_for(updates.get(), 2) == (230, 0 if live else 1000)
            if live:
                video.write_bytes(b"x" * 470)
            else:
                video.rename(folder / "capture.f399.mp4")
                (folder / "capture.f140.m4a.part").write_bytes(b"x" * 240)
            assert await asyncio.wait_for(updates.get(), 2) == (470, 0 if live else 1000)
            for path in folder.glob("capture.*"):
                path.unlink()
            (folder / "capture.mp4").write_bytes(b"x" * 1000)
            return {"kind": "ok"}

        monkeypatch.setattr(youtube_native, "_worker", worker)
        monkeypatch.setattr(youtube_native, "_PROGRESS_INTERVAL", 0.01)
        monkeypatch.setattr(youtube_native.shutil, "which", lambda _name: "/fixture/ffprobe")
        monkeypatch.setattr(youtube_native, "_run", AsyncMock(return_value=(0, b"fixture", b"")))
        monkeypatch.setattr(youtube_native, "_check_tracks", lambda *_a, **_kw: (1920, 1080, 15))
        result = youtube.YtbVideoParseResult(
            info=YoutubeVideo(video_id=VIDEO, title="fixture", duration=15, is_live=live),
            selected=SelectedStreams(WATCH, None, 1920, 1080, 15),
        )
        download = await result._do_download(
            output_dir=tmp_path, callback=report, callback_args=("callback arg",),
            callback_kwargs={"live_mode": live},
        )
        assert Path(download.media.path).stat().st_size == 1000
        assert reported == [(230, 0 if live else 1000), (470, 0 if live else 1000), (1000, 1000)]

    asyncio.run(scenario())


@pytest.mark.parametrize('live', [False, True])
def test_routes_both_video_modes_to_the_library(monkeypatch, tmp_path, live):
    # A stale metadata cache can still carry the legacy field; that cannot
    # select the removed backend in either mode.
    value = YoutubeVideo(video_id=VIDEO,title='fixture',duration=0 if live else 20,is_live=live,
                         sabr=SabrSource('https://unused.invalid','unused',()))
    result = youtube.YtbVideoParseResult(info=value,
        selected=SelectedStreams(WATCH,None,1920,1080,value.duration),cookie='LOGIN_INFO=fixture-only')
    dest = tmp_path/'video.mp4'
    native = AsyncMock(return_value=VideoFile(path=str(dest),width=1920,height=1080,duration=15 if live else 20))
    monkeypatch.setattr(youtube,'download_standard_video',native,raising=False)
    if hasattr(youtube.YtbVideoParseResult,'_download_via_sabr'):
        monkeypatch.setattr(youtube.YtbVideoParseResult,'_download_via_sabr',
                            AsyncMock(side_effect=AssertionError('legacy download selected')))
    got = asyncio.run(result._do_download(output_dir=tmp_path, proxy='http://127.0.0.1:8080'))
    assert Path(got.media.path) == dest
    native.assert_awaited_once_with(VIDEO,output_dir=tmp_path,expected_duration=value.duration,
        live_seconds=15 if live else 0,cookie='LOGIN_INFO=fixture-only',proxy='http://127.0.0.1:8080',progress=None)


def test_parser_reads_watch_metadata_without_calling_yt_dlp_or_preparing_streams(monkeypatch):
    watch = AsyncMock(return_value=({
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"videoId": VIDEO, "title": "watch fixture", "author": "author",
                         "shortDescription": "published description", "isLive": True},
        "streamingData": {"formats": [{"url": "https://example.invalid/media?signature=fixture"}]},
    }, ""))
    unexpected = AsyncMock(side_effect=AssertionError("media preparation during parse"))
    monkeypatch.setattr(youtube_video, "_fetch_watch_page", watch)
    monkeypatch.setattr(youtube_video, "_prepare_stream_urls", unexpected)
    monkeypatch.setattr(youtube_native, "_worker", unexpected)
    proxy = "http://127.0.0.1:8080"
    parser = youtube.YtbParse(proxy=proxy, cookie=SecretCookie("LOGIN_INFO=fixture-only"))
    result = asyncio.run(parser.parse(WATCH))
    assert result.info.is_live and result.title == "watch fixture" and result.selected.video_url == WATCH
    assert result.content == "published description" and not result.info.streams
    assert result.cookie == "LOGIN_INFO=fixture-only"
    watch.assert_awaited_once_with(VIDEO, cookie={"LOGIN_INFO": "fixture-only"}, proxy=proxy, timeout=8)
    unexpected.assert_not_awaited()
