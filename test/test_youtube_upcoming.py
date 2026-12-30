"""Scheduled results use Telegram's relative timestamp, not a download."""
import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from parsehub.parsers.parser import youtube
from parsehub.provider_api.youtube_video import YoutubeVideo
from pyrogram.raw import types as tl
from test_document_render import _of, _render, _text

from plugins.parse import inline
from repo.settings.schema import DEFAULT_SETTINGS_CONFIG
from services import pipeline as mod

VIDEO = "ZvYpAyQB15g"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO


def test_scheduled_result_skips_pipeline_download(monkeypatch):
    parsed = SimpleNamespace(is_upcoming=True, title="scheduled", content="body", media=None,
                             download=AsyncMock(side_effect=AssertionError("download started")))
    service = Mock(parse=AsyncMock(return_value=parsed))
    monkeypatch.setattr(mod, "ParseService", lambda: service)
    reporter = Mock(report=AsyncMock(), report_result=AsyncMock(), report_error=AsyncMock())
    pipe = mod.ParsePipeline(WATCH, WATCH, reporter, singleflight=False, t=lambda s: s)
    result = asyncio.run(pipe._execute())
    assert result.parse_result is parsed and not result.processed_list
    parsed.download.assert_not_awaited()
    reporter.report.assert_not_awaited()
    reporter.report_error.assert_not_awaited()


@pytest.mark.parametrize("seconds", [3600, -3600, None])
def test_schedule_renders_absolute_and_relative_time(seconds):
    scheduled = None if seconds is None else datetime.now(UTC) + timedelta(seconds=seconds)
    blocks = _render(fields={"is_upcoming": True, "scheduled_at": scheduled}, lang="zh-hans")
    dates = _of(blocks, tl.TextDate)
    assert "尚未开播" in _text(blocks)
    if scheduled is None:
        assert not dates and "未公布" in _text(blocks)
    else:
        assert len(dates) == (2 if seconds > 0 else 1)
        assert all(d.date == int(scheduled.timestamp()) for d in dates)
        assert dates[0].long_date and dates[0].short_time
        if seconds > 0:
            assert dates[1].relative
        else:
            assert "等待开播" in _text(blocks)


@pytest.mark.parametrize(
    ("lang", "header", "scheduled_label", "starts_label", "unannounced", "waiting"),
    [
        ("ja-jp", "配信開始前", "配信予定", "開始まで", "配信予定時刻は未公開です", "予定時刻を過ぎました"),
        ("en-us", "Not live yet", "Scheduled", "Starts in", "Start time not announced", "waiting to go live"),
        ("zh-hant", "尚未開播", "預計開播", "距開播", "預計開播時間未公布", "等待開播"),
    ],
)
def test_schedule_labels_are_localized(lang, header, scheduled_label, starts_label, unannounced, waiting):
    future = datetime.now(UTC) + timedelta(hours=2)
    future_text = _text(_render(fields={"is_upcoming": True, "scheduled_at": future}, lang=lang))
    assert header in future_text and scheduled_label in future_text and starts_label in future_text
    assert "尚未开播" not in future_text and "预计开播" not in future_text and "距开播" not in future_text

    unannounced_text = _text(_render(fields={"is_upcoming": True, "scheduled_at": None}, lang=lang))
    assert header in unannounced_text and unannounced in unannounced_text

    past = datetime.now(UTC) - timedelta(hours=1)
    past_text = _text(_render(fields={"is_upcoming": True, "scheduled_at": past}, lang=lang))
    assert header in past_text and waiting in past_text


def test_upcoming_inline_is_text_only_with_cover(monkeypatch):
    meta = YoutubeVideo(video_id=VIDEO, title="scheduled", description="body", is_upcoming=True,
                        scheduled_at=datetime.fromtimestamp(1798728300, UTC),
                        thumbnail="https://i.ytimg.com/vi/ZvYpAyQB15g/hqdefault.jpg")
    monkeypatch.setattr(youtube, "fetch_video_metadata", AsyncMock(return_value=meta))
    result = asyncio.run(youtube.YtbParse().parse(WATCH))
    assert inline.inline_cover_url(result) == meta.thumbnail
    assert inline.inline_reply_markup(result) is None
    content = inline.build_inline_rich_content(result, lang="zh-hans", config=DEFAULT_SETTINGS_CONFIG)
    assert content is not None


def test_guest_upcoming_sends_final_metadata_once(monkeypatch):
    from contextlib import asynccontextmanager

    from plugins.parse import guest

    @asynccontextmanager
    async def session():
        yield None

    meta = YoutubeVideo(video_id=VIDEO, title="scheduled", description="body", is_upcoming=True,
                        scheduled_at=datetime.fromtimestamp(1798728300, UTC))
    monkeypatch.setattr(youtube, "fetch_video_metadata", AsyncMock(return_value=meta))
    result = asyncio.run(youtube.YtbParse().parse(WATCH))
    service = Mock(get_raw_url=AsyncMock(return_value=WATCH), parse=AsyncMock(return_value=result))
    monkeypatch.setattr(guest, "get_session", session)
    monkeypatch.setattr(guest, "SettingsService", Mock(return_value=Mock(
        get_config_by_user=AsyncMock(return_value=DEFAULT_SETTINGS_CONFIG))))
    monkeypatch.setattr(guest, "ParseService", Mock(return_value=service))
    monkeypatch.setattr(guest.persistent_cache, "get", AsyncMock(return_value=None))
    pipeline = Mock(side_effect=AssertionError("guest started download pipeline"))
    monkeypatch.setattr(guest, "ParsePipeline", pipeline)
    cli = Mock(answer_guest_query=AsyncMock(return_value=SimpleNamespace(inline_message_id="fixture")))
    assert asyncio.run(guest._answer(cli, "q1", WATCH, 1, "zh-hans"))
    cli.answer_guest_query.assert_awaited_once()
    pipeline.assert_not_called()
