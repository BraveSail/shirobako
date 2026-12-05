"""An unavailable native YouTube stream produces one notice and no retry."""

import asyncio
from unittest.mock import AsyncMock, Mock

from parsehub.errors import DownloadRefused

from plugins.parse.reporters import _error_notice
from services.pipeline import ParsePipeline


def test_provider_refusal_is_terminal_and_preserves_the_watch_link():
    url="https://www.youtube.com/watch?v=J4u-9PsIN20"
    error=DownloadRefused("YouTube 未向当前会话提供可下载的媒体。",source_url=url)
    cleanup=Mock()
    reporter=AsyncMock()
    pipe=ParsePipeline("https://example.invalid/","https://example.invalid/",reporter,t=str)
    action=AsyncMock(side_effect=error)
    result=asyncio.run(pipe._step("下载",action,retries=2,retry_delay=0,cleanup=cleanup))
    assert result is None
    action.assert_awaited_once_with()
    cleanup.assert_called_once_with()
    reporter.report_error.assert_awaited_once_with("下载",error)
    blocks=_error_notice(str,"下载",error).blocks
    assert "YouTube" in blocks[1].text
    assert blocks[-1].text.url==url
