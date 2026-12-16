"""The YouTube watch-page result reaches Telegram before the SABR worker starts."""
import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from parsehub.errors import DownloadRefused
from parsehub.parsers.parser import youtube
from parsehub.provider_api import youtube_cover, youtube_video
from parsehub.types import Platform, VideoFile

from plugins.parse import guest, inline
from repo.settings import SettingsConfig
from services import pipeline as mod

VIDEO = "3JDi959eXcY"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO


def test_first_youtube_report_is_complete_and_precedes_download(monkeypatch):
    calls = []

    async def load_watch(video_id, **_kwargs):
        assert video_id == VIDEO
        calls.append("watch")
        return {
            "playabilityStatus": {"status": "OK"},
            "videoDetails": {"videoId": VIDEO, "title": "title", "shortDescription": "complete body",
                             "author": "author", "lengthSeconds": "20"},
        }, ""

    async def report_result(result, text):
        assert result.title == "title" and result.content == "complete body" and result.author_name == "author"
        assert text == "下 载 中..."
        calls.append("full_text")

    async def download(video_id, **kwargs):
        assert video_id == VIDEO and kwargs["expected_duration"] == 20 and kwargs["live_seconds"] == 0
        calls.append("download")
        raise DownloadRefused("fixture", source_url=WATCH)

    monkeypatch.setattr(youtube_video, "_fetch_watch_page", load_watch)
    monkeypatch.setattr(youtube, "download_standard_video", download)
    service = Mock()
    service.parse = youtube.YtbParse().parse
    service.parser.get_platform.return_value = Platform.YOUTUBE
    monkeypatch.setattr(mod, "ParseService", lambda: service)
    monkeypatch.setattr(mod, "pl_cfg", Mock(roll_downloader_proxy=Mock(return_value=None)))
    reporter = Mock()
    reporter.report = AsyncMock()
    reporter.report_result = AsyncMock(side_effect=report_result)
    reporter.report_error = AsyncMock()
    pipe = mod.ParsePipeline(WATCH, WATCH, reporter, singleflight=False, t=lambda s: s)
    assert asyncio.run(pipe._execute()) is None
    assert calls == ["watch", "full_text", "download"]
    reporter.report.assert_not_awaited()
    reporter.report_error.assert_awaited_once()


@pytest.fixture
def portrait(monkeypatch, tmp_path):
    player = f"https://i.ytimg.com/vi/{VIDEO}/maxresdefault.jpg"
    data = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"videoId": VIDEO, "title": "title", "shortDescription": "body",
                         "lengthSeconds": "20", "thumbnail": {"thumbnails": [{"url": player, "width": 1280}]}},
        "streamingData": {"adaptiveFormats": [{"width": 1080, "height": 1920}]},
    }
    monkeypatch.setattr(youtube_video, "_fetch_watch_page", AsyncMock(return_value=(data, "")))
    service = Mock(parse=youtube.YtbParse().parse, get_raw_url=AsyncMock(return_value=WATCH))
    service.parser.get_platform.return_value = Platform.YOUTUBE
    monkeypatch.setattr(mod, "ParseService", lambda: service)
    monkeypatch.setattr(mod, "pl_cfg", Mock(roll_downloader_proxy=Mock(return_value=None)))
    monkeypatch.setattr(mod, "bs", Mock(download_dir=tmp_path, debug_skip_cleanup=False))
    return player


def test_portrait_cover_does_not_delay_first_report_or_media_start(monkeypatch, portrait):
    async def run():
        first, cover_started, cover_stopped = (asyncio.Event() for _ in range(3))

        async def cover(*args, **kwargs):
            assert first.is_set()
            cover_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cover_stopped.set()

        async def report(result, text):
            assert result.media.thumb_url == portrait and not cover_started.is_set()
            first.set()

        async def download(*args, **kwargs):
            assert first.is_set()
            await cover_started.wait()
            raise DownloadRefused("fixture", source_url=WATCH)

        monkeypatch.setattr(youtube_cover, "shorts_cover", cover)
        monkeypatch.setattr(youtube, "download_standard_video", AsyncMock(side_effect=download))
        reporter = Mock(report_result=AsyncMock(side_effect=report), report_error=AsyncMock())
        with mod.ParsePipeline(WATCH, WATCH, reporter, t=str) as pipe:
            assert await asyncio.wait_for(pipe.run(), 2) is None
        assert first.is_set() and cover_stopped.is_set()
        youtube.download_standard_video.assert_awaited_once()
        reporter.report_result.assert_awaited_once()
        reporter.report_error.assert_awaited_once()
        assert isinstance(reporter.report_error.await_args.args[1], DownloadRefused)

    asyncio.run(run())


def test_disabled_cover_skips_lookup_without_changing_preview(monkeypatch, portrait, tmp_path):
    preview = asyncio.run(youtube.YtbParse().parse(WATCH))
    monkeypatch.setattr(youtube_cover, "shorts_cover", AsyncMock())
    media = VideoFile(path=tmp_path / "v.mp4", width=1080, height=1920, duration=20)
    monkeypatch.setattr(youtube, "download_standard_video", AsyncMock(return_value=media))
    with mod.ParsePipeline(
        WATCH, WATCH, Mock(report_result=AsyncMock()), parse_result=preview, t=str,
        video_cover=False, skip_media_processing=True,
    ) as pipe:
        result = asyncio.run(pipe.run())
        assert result.parse_result is preview and preview.info.needs_shorts_cover
        assert preview.media.thumb_url == portrait
    youtube_cover.shorts_cover.assert_not_awaited()


@pytest.mark.parametrize("route", ["inline", "guest"])
def test_preview_uses_player_then_delivers_portrait(monkeypatch, portrait, tmp_path, route):
    entry = inline if route == "inline" else guest
    settings = Mock(get_config_by_user=AsyncMock(return_value=SettingsConfig(video_cover=True)))
    monkeypatch.setattr(entry, "get_session", nullcontext)
    monkeypatch.setattr(entry, "SettingsService", lambda _: settings)
    monkeypatch.setattr(entry, "ParseService", mod.ParseService)
    monkeypatch.setattr(entry.persistent_cache, "get", AsyncMock(return_value=None))
    monkeypatch.setattr(entry, "InlineStatusReporter", Mock(return_value=Mock(report_result=AsyncMock())))
    calls = []
    vertical = f"https://i.ytimg.com/vi/{VIDEO}/sardefault.jpg"
    cover = AsyncMock(side_effect=lambda *a, **kw: calls.append("cover") or vertical)
    monkeypatch.setattr(youtube_cover, "shorts_cover", cover)
    media = VideoFile(path=tmp_path / "v.mp4", width=1080, height=1920, duration=20)
    monkeypatch.setattr(youtube, "download_standard_video", AsyncMock(return_value=media))
    monkeypatch.setattr(mod, "process_media_files", AsyncMock(return_value=[mod.ProcessedMedia(media)]))
    prepare = AsyncMock(return_value={})
    monkeypatch.setattr(entry, "prepare_video_thumbs", prepare)
    answer = AsyncMock(side_effect=lambda *a, **kw: calls.append("answer"))
    deliver = AsyncMock()
    if route == "inline":
        user_service = Mock(ensure_lang=AsyncMock(return_value="zh-hans"))
        admin = Mock(is_whitelisted=AsyncMock(return_value=True))
        monkeypatch.setattr(inline, "UserService", lambda _: user_service)
        monkeypatch.setattr(inline, "AdminUserService", lambda _: admin)
        monkeypatch.setattr(inline, "parse_cache", Mock(get=AsyncMock(return_value=None), set=AsyncMock()))
        monkeypatch.setattr(inline, "_drop_inline_keyboard", AsyncMock())
        monkeypatch.setattr(inline, "_upload_and_cache_inline_media", AsyncMock(return_value=None))
        monkeypatch.setattr(inline, "edit_inline_rich_message", deliver)
        user = SimpleNamespace(id=1, language_code="zh")
        query = SimpleNamespace(from_user=user, query=WATCH, answer=answer)
        asyncio.run(inline._call_inline_parse(Mock(), query))
        assert answer.await_args.args[0][-1].thumb_url == portrait
        cover.assert_not_awaited()
        youtube.download_standard_video.assert_not_awaited()
        chosen = SimpleNamespace(from_user=user, query=WATCH, result_id=inline.RICH_RESULT_ID, inline_message_id="mid")
        asyncio.run(inline.inline_result_download(Mock(), chosen))
    else:
        monkeypatch.setattr(guest, "_deliver", deliver)
        asyncio.run(guest._answer(Mock(answer_guest_query=answer), "query", WATCH, 1, "zh-hans"))
    assert calls == ["answer", "cover"]
    youtube.download_standard_video.assert_awaited_once()
    assert prepare.await_args.args[0][0].thumb_url == vertical
    assert prepare.await_args.kwargs["fallback_thumbnail"] == portrait
    deliver.assert_awaited_once()
