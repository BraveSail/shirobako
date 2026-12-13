"""Watch metadata must never start a download or retain transport secrets."""
import asyncio
import json
from dataclasses import asdict
from unittest.mock import AsyncMock

import pytest

from parsehub.provider_api import youtube_native as native
from parsehub.provider_api import youtube_video as video

VIDEO = "3JDi959eXcY"


@pytest.mark.parametrize(("changes", "is_live", "duration"), [
    ({}, False, 20),
    ({"isLiveContent": True, "isLive": False}, False, 20),
    ({"isLiveContent": True, "isLive": True, "lengthSeconds": "0"}, True, 0),
])
def test_metadata_does_not_wait_for_media_formats(monkeypatch, changes, is_live, duration):
    data = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"videoId": VIDEO, "title": "title", "shortDescription": "complete body",
                         "author": "author", "viewCount": "12", "lengthSeconds": "20"} | changes,
        "microformat": {"playerMicroformatRenderer": {
            "likeCount": "3", "ownerProfileUrl": "https://www.youtube.com/@author"}},
        "streamingData": {"serverAbrStreamingUrl": "https://cdn.invalid/videoplayback?sig=secret",
                          "adaptiveFormats": [{"itag": 399, "height": 1080}]},
        "playerConfig": {"mediaCommonConfig": {
            "mediaUstreamerRequestConfig": {"videoPlaybackUstreamerConfig": "media-secret"}}},
    }
    watch = AsyncMock(return_value=(data, "private-page"))
    monkeypatch.setattr(video, "_fetch_watch_page", watch)
    unexpected = AsyncMock(side_effect=AssertionError("media preparation during preview"))
    monkeypatch.setattr(video, "_prepare_stream_urls", unexpected)
    monkeypatch.setattr(native, "_worker", unexpected)
    cookie = {"LOGIN_INFO": "fixture-secret"}
    proxy = "http://127.0.0.1:8090"
    info = asyncio.run(video.fetch_video_metadata(VIDEO, cookie=cookie, proxy=proxy))
    watch.assert_awaited_once_with(VIDEO, cookie=cookie, proxy=proxy, timeout=8)
    unexpected.assert_not_awaited()
    assert info.video_id == VIDEO and info.is_live is is_live and not info.is_upcoming
    assert info.title == "title" and info.description == "complete body" and info.author_name == "author"
    assert info.duration == duration and info.view_count == 12 and info.metadata.like_count == 3
    assert info.metadata.author_handle == "author"
    assert not info.streams and info.sabr is None
    assert "secret" not in json.dumps(asdict(info))


@pytest.mark.parametrize(("status", "details"), [
    ("UNPLAYABLE", {}),
    ("AGE_CHECK_REQUIRED", {}),
    ("LOGIN_REQUIRED", {"isUpcoming": True}),
    ("LIVE_STREAM_OFFLINE", {"isLiveContent": True}),
    (None, {}),
    ("OK", {"title": ""}),
    ("OK", {"lengthSeconds": None}),
    ("OK", {"videoId": "ABCDEFGHIJK", "isLive": True}),
])
def test_watch_validation_applies_even_when_streams_are_advertised(monkeypatch, status, details):
    payload = {
        "playabilityStatus": {"status": status},
        "videoDetails": {"videoId": VIDEO, "title": "title", "lengthSeconds": "20"} | details,
        "streamingData": {"formats": [{"url": "https://cdn.invalid/video"}]},
    }
    watch = AsyncMock(return_value=(payload, ""))
    monkeypatch.setattr(video, "_fetch_watch_page", watch)
    with pytest.raises(video.YoutubeVideoError):
        asyncio.run(video.fetch_video_metadata(VIDEO))
    watch.assert_awaited_once()
