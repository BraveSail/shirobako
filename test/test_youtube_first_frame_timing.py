"""A metadata-only YouTube result must be reported before native download starts."""
import asyncio
from unittest.mock import AsyncMock, Mock

from parsehub.errors import DownloadRefused
from parsehub.parsers.parser.youtube import YtbVideoParseResult
from parsehub.provider_api.youtube_video import SelectedStreams, YoutubeVideo
from parsehub.types import Platform

from services import pipeline as mod

VIDEO = "3JDi959eXcY"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO


def test_first_youtube_report_is_complete_and_precedes_download(monkeypatch):
    parsed = YtbVideoParseResult(
        info=YoutubeVideo(video_id=VIDEO, title="title", description="complete body",
                          author_name="author", duration=20),
        selected=SelectedStreams(WATCH, None, 0, 0, 20),
    )
    calls = []

    async def parse(_url):
        calls.append("parse")
        return parsed

    async def report_result(result, text):
        assert result is parsed
        assert result.title == "title" and result.content == "complete body" and result.author_name == "author"
        assert text == "下 载 中..."
        calls.append("full_text")

    async def download(*_args, **_kwargs):
        calls.append("download")
        raise DownloadRefused("fixture", source_url=WATCH)

    service = Mock()
    service.parse = AsyncMock(side_effect=parse)
    service.parser.get_platform.return_value = Platform.YOUTUBE
    monkeypatch.setattr(mod, "ParseService", lambda: service)
    monkeypatch.setattr(mod, "pl_cfg", Mock(roll_downloader_proxy=Mock(return_value=None)))
    monkeypatch.setattr(parsed, "download", download)
    reporter = Mock()
    reporter.report = AsyncMock()
    reporter.report_result = AsyncMock(side_effect=report_result)
    reporter.report_error = AsyncMock()
    pipe = mod.ParsePipeline(WATCH, WATCH, reporter, singleflight=False, t=lambda s: s)
    assert asyncio.run(pipe._execute()) is None
    assert calls == ["parse", "full_text", "download"]
    reporter.report.assert_not_awaited()
    reporter.report_error.assert_awaited_once()
