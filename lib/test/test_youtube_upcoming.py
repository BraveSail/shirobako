"""Upcoming streams keep metadata, even when no media exists."""
import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from parsehub.parsers.parser import youtube
from parsehub.provider_api import youtube_video
from parsehub.types.serialize import can_rebuild_from_cache
from parsehub.utils.helpers import SecretCookie

VIDEO = "ZvYpAyQB15g"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO
START = 1798728300


@pytest.mark.parametrize("status", ["LIVE_STREAM_OFFLINE", "OK"])
@pytest.mark.parametrize("timestamp", [START, None])
def test_upcoming_parser_preserves_schedule_and_never_downloads(monkeypatch, tmp_path, timestamp, status):
    cover = "https://i.ytimg.com/vi/ZvYpAyQB15g/hqdefault.jpg"
    watch = AsyncMock(return_value=({
        "playabilityStatus": {"status": status},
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
    parser = youtube.YtbParse(cookie=SecretCookie("LOGIN_INFO=fixture-only"))
    result = asyncio.run(parser.parse(WATCH))
    assert result.cookie is None and not result.info.is_live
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
