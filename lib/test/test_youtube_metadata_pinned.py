"""Exercise the real watch HTML parser up to the serialized preview without network access."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from parsehub.parsers.parser.youtube import YtbParse
from parsehub.provider_api import youtube_video
from parsehub.utils.helpers import SecretCookie

VIDEO = "3JDi959eXcY"
WATCH = "https://www.youtube.com/watch?v=" + VIDEO


@pytest.mark.parametrize("live", [False, True])
def test_watch_page_builds_preview_without_formats(monkeypatch, live):
    response = {
        "videoDetails": {"videoId": VIDEO, "title": "real metadata fixture", "shortDescription": "complete body",
                         "isLive": live, "isLiveContent": live, "channelId": "UC" + "a" * 22,
                         "lengthSeconds": "0" if live else "20", "viewCount": "12"},
        "playabilityStatus": {"status": "OK"},
        "microformat": {"playerMicroformatRenderer": {
            "publishDate": "2026-11-01T00:00:00+00:00", "ownerProfileUrl": "https://www.youtube.com/@fixture"}},
    }
    html = "<script>var ytInitialPlayerResponse = " + json.dumps(response) + ";</script>"
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get.return_value = SimpleNamespace(text=html, status_code=200)
    factory = Mock(return_value=client)
    monkeypatch.setattr(youtube_video.http, "AsyncClient", factory)
    parser = YtbParse(cookie=SecretCookie("LOGIN_INFO=private-session"))
    result = asyncio.run(parser.parse(WATCH))
    factory.assert_called_once_with(cookies={"LOGIN_INFO": "private-session"}, proxy=None, timeout=8)
    client.get.assert_awaited_once()
    assert client.get.await_args.args == (WATCH,)
    client.post.assert_not_awaited()
    assert result.title == "real metadata fixture" and result.content == "complete body"
    assert result.info.video_id == VIDEO and result.info.is_live is live
    assert result.info.view_count == 12 and result.info.metadata.author_handle == "fixture"
    assert result.info.duration == (0 if live else 20)
    assert result.selected.video_url == WATCH and result.selected.width == result.selected.height == 0
    assert "private-session" not in json.dumps(result.to_dict())
