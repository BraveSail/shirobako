"""The YouTube watch-page result reaches Telegram before the SABR worker starts."""
import asyncio
from unittest.mock import AsyncMock, Mock

from parsehub.errors import DownloadRefused
from parsehub.parsers.parser import youtube
from parsehub.provider_api import youtube_video
from parsehub.types import Platform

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
