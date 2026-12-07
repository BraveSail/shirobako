"""Upcoming streams keep metadata, even when no media exists."""
import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from yt_dlp import YoutubeDL
from yt_dlp.extractor.youtube import YoutubeIE

from parsehub.parsers.parser import youtube
from parsehub.provider_api import youtube_native as native
from parsehub.provider_api import youtube_video
from parsehub.types.serialize import can_rebuild_from_cache

VIDEO = "ZvYpAyQB15g"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO
START = 1798728300


@pytest.mark.parametrize("defer", [True, False])
def test_pinned_upcoming_has_metadata_without_formats(monkeypatch, defer):
    def initial(*_args, **_kwargs):
        return None, {}, {}, False, [{
            "videoDetails": {"videoId": VIDEO, "title": "scheduled", "shortDescription": "body",
                             "isUpcoming": True, "isLive": False, "isLiveContent": True},
            "playabilityStatus": {"status": "LIVE_STREAM_OFFLINE", "reason": "Upcoming live stream"},
            "microformat": {"playerMicroformatRenderer": {"liveBroadcastDetails": {
                "startTimestamp": "2026-12-31T14:45:00+00:00"}}},
        }], None

    def formats(*_args, **_kwargs):
        assert not defer, "upcoming fast path must not extract media formats"
        yield {}

    monkeypatch.setattr(YoutubeIE, "_initial_extract", initial)
    monkeypatch.setattr(YoutubeIE, "_extract_formats_and_subtitles", formats)
    monkeypatch.setattr(YoutubeDL, "urlopen", lambda *_a, **_k: pytest.fail("unexpected network"))
    result = native._probe(VIDEO, None, None, **({"defer_formats": False} if not defer else {}))
    assert result["title"] == "scheduled" and result["description"] == "body"
    assert result["live_status"] == "is_upcoming" and result["release_timestamp"] == START
    assert result["width"] is None and result["height"] is None


@pytest.mark.parametrize("timestamp", [START, None])
def test_upcoming_parser_preserves_schedule_and_never_downloads(monkeypatch, tmp_path, timestamp):
    cover = "https://i.ytimg.com/vi/ZvYpAyQB15g/hqdefault.jpg"
    watch = AsyncMock(return_value=({
        "playabilityStatus": {"status": "LIVE_STREAM_OFFLINE"},
        "videoDetails": {"videoId": VIDEO, "title": "scheduled", "shortDescription": "body",
                         "author": "author", "thumbnail": {"thumbnails": [{"url": cover}]},
                         "isUpcoming": True, "isLiveContent": True},
        "microformat": {"playerMicroformatRenderer": {"publishDate": 1796500000, "liveBroadcastDetails": {
            "startTimestamp": datetime.fromtimestamp(timestamp, UTC).isoformat() if timestamp else None,
        }}},
    }, ""))
    download = AsyncMock(side_effect=AssertionError("download worker started"))
    monkeypatch.setattr(youtube_video, "_fetch_watch_page", watch)
    monkeypatch.setattr(youtube, "download_standard_video", download)
    result = asyncio.run(youtube.YtbParse().parse(WATCH))
    assert result.is_upcoming and result.media is None
    assert result.scheduled_at == (datetime.fromtimestamp(START, UTC) if timestamp else None)
    assert result.published_at == datetime.fromtimestamp(1796500000, UTC)
    assert result.title == "scheduled" and result.content == "body" and result.author_name == "author"
    assert result.thumbnail_url == cover
    data = result.to_dict()
    assert data["is_upcoming"] and data["media"] is None and data["thumbnail_url"] == result.thumbnail_url
    assert data["scheduled_at"] == (result.scheduled_at.isoformat() if timestamp else None)
    assert not can_rebuild_from_cache(result)
    assert asyncio.run(result.download(tmp_path)).media == []
    download.assert_not_awaited()
