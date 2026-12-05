"""A completed refusal is a failed download, not another pipeline attempt."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from parsehub.errors import DownloadError
from parsehub.parsers.parser.youtube import YtbVideoParseResult
from parsehub.provider_api import youtube_sabr
from parsehub.provider_api.youtube_video import SabrSource, YoutubeVideo, select_streams
from pyrogram.types import InputRichBlockFooter

from services.pipeline import ParsePipeline


@pytest.mark.parametrize(("stdout", "stderr", "attempts"), [
    (b'{"ok":false,"code":"attestation_refused","error":"Stream protection attestation rejected"}', b"", 1),
    (b'{"ok":false,"error":"Stream protection attestation rejected after 10 attempts"}', b"private stderr", 1),
    (b'{"ok":false,"error":"disk full"}', b"prior Stream protection attestation rejected after 10 attempts", 3),
    (b'{"ok":false,"error":"disk full; earlier: Stream protection attestation rejected after 10 attempts"}', b"", 3),
], ids=["structured-refusal", "legacy-final-refusal", "earlier-stderr", "earlier-in-final-detail"])
def test_final_tool_error_controls_download_retries(tmp_path, monkeypatch, stdout, stderr, attempts):
    # Use the actual download and cleanup paths, but the helper only returns an error.
    tool = tmp_path / "tool"
    tool.mkdir()
    (tool / "sabr.mjs").touch()
    monkeypatch.setattr(youtube_sabr, "SABR_TOOL_DIR", tool)
    monkeypatch.setattr(youtube_sabr, "_runtime", lambda: "offline-helper")
    monkeypatch.setattr(youtube_sabr, "_POT_CACHE_DIR", tmp_path / "cache")
    proc = Mock(returncode=1)
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(youtube_sabr.asyncio, "create_subprocess_exec", spawn)
    clear = Mock(return_value="")
    monkeypatch.setattr(youtube_sabr, "_clear_pot_cache", clear)
    video = YoutubeVideo(video_id="J4u-9PsIN20", title="Fixture", duration=1, sabr=SabrSource(
        abr_url="https://media.invalid/", ustreamer_config="fixture",
        adaptive_formats=({"itag": 137, "mimeType": "video/mp4", "width": 64, "height": 64},),
    ))
    parsed = YtbVideoParseResult(info=video, selected=select_streams(video))
    downloads = tmp_path / "downloads"
    action = AsyncMock(wraps=parsed.download)
    cleanup = Mock()
    reporter = AsyncMock()
    pipe = ParsePipeline("https://example.invalid/", "https://example.invalid/", reporter, t=str)
    result = asyncio.run(pipe._step("下载", lambda: action(downloads), retries=2, retry_delay=0, cleanup=cleanup))
    assert result is None
    assert list(downloads.iterdir()) == []
    assert action.await_count == attempts
    assert spawn.await_count == attempts
    clear.assert_not_called()
    cleanup.assert_called_once_with()
    reporter.report_error.assert_awaited_once()
    stage, error = reporter.report_error.await_args.args
    assert stage == "下载" and isinstance(error, DownloadError)
    if attempts == 1:
        from plugins.parse.reporters import _error_notice
        blocks = _error_notice(str, stage, error).blocks
        detail = blocks[1].text
        assert "YouTube" in detail and "下载错误" not in detail
        assert "退出码" not in detail and "private stderr" not in detail
        footer, = (b for b in blocks if isinstance(b, InputRichBlockFooter))
        assert footer.text.url == "https://www.youtube.com/watch?v=J4u-9PsIN20"
    else:
        assert "disk full" in str(error)


def test_transient_download_error_can_still_recover():
    reporter = AsyncMock()
    pipe = ParsePipeline("https://example.invalid/", "https://example.invalid/", reporter, t=str)
    action = AsyncMock(side_effect=[DownloadError("temporary"), "media"])
    assert asyncio.run(pipe._step("下载", action, retries=2, retry_delay=0)) == "media"
    assert action.await_count == 2
    reporter.report_error.assert_not_awaited()
