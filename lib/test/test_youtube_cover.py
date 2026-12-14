"""YouTube vertical previews use the actual player dimensions, not just the share route."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from parsehub.parsers.parser.youtube import YtbParse
from parsehub.provider_api import youtube_cover, youtube_video
from parsehub.utils.helpers import SecretCookie

VIDEO = "lj4HIL4Klc4"
SHORTS = f"https://www.youtube.com/shorts/{VIDEO}"
WATCH = f"https://www.youtube.com/watch?v={VIDEO}"
PLAYER = f"https://i.ytimg.com/vi/{VIDEO}/maxresdefault.jpg"
PORTRAIT = f"https://i.ytimg.com/vi/{VIDEO}/sardefault.jpg?sqp=fixture&rs=ok"
PROXY = "http://localhost:8888"


def page(url=PORTRAIT, width=405, height=720):
    return f"""<html><head>
      <meta content="{url.replace('&', '&amp;')}" property="og:image">
      <meta property="og:image:width" content="{width}">
      <meta property="og:image:height" content="{height}">
    </head></html>"""


@pytest.fixture
def fixture(monkeypatch):
    data = {
        "playabilityStatus": {"status": "OK"},
        "videoDetails": {"videoId": VIDEO, "title": "title", "lengthSeconds": "130",
                         "thumbnail": {"thumbnails": [{"url": PLAYER, "width": 1280, "height": 720}]}},
        "streamingData": {
            "formats": [{"width": 640, "height": 360}],
            "adaptiveFormats": [
                {"mimeType": "audio/mp4"},
                {"mimeType": "video/mp4", "width": 1080, "height": 1920},
            ],
        },
    }
    watch = AsyncMock(return_value=(data, "watch"))
    monkeypatch.setattr(youtube_video, "_fetch_watch_page", watch)
    response = SimpleNamespace(status_code=200, text=page())
    client = MagicMock()
    get = AsyncMock(return_value=response)
    client.return_value.__aenter__.return_value.get = get
    monkeypatch.setattr(youtube_cover.http, "AsyncClient", client)
    return SimpleNamespace(data=data, watch=watch, client=client, get=get, response=response)


def parse(url=WATCH):
    parser = YtbParse(proxy=PROXY, cookie=SecretCookie("LOGIN_INFO=private"))
    return asyncio.run(parser.parse(url))


@pytest.mark.parametrize("link", [WATCH, SHORTS, f"https://youtu.be/{VIDEO}",
                                  f"https://www.youtube.com/embed/{VIDEO}", f"https://music.youtube.com/watch?v={VIDEO}",
                                  f"https://www.youtube.com/live/{VIDEO}"])
def test_all_video_routes_select_shorts_image_once(fixture, link):
    fixture.data["videoDetails"]["isLiveContent"] = "/live/" in link  # Completed live replay.
    result = parse(link)
    assert result.info.thumbnail == result.thumbnail_url == result.media.thumb_url == PORTRAIT
    assert result.info.fallback_thumbnail == PLAYER
    assert not result.info.streams and result.info.sabr is None
    fixture.watch.assert_awaited_once_with(VIDEO, cookie={"LOGIN_INFO": "private"}, proxy=PROXY, timeout=8)
    fixture.client.assert_called_once_with(proxy=PROXY, timeout=3, follow_redirects=False)
    fixture.get.assert_awaited_once_with(SHORTS, headers={"User-Agent": youtube_video._WATCH_USER_AGENT})


@pytest.mark.parametrize("filename", ["hq720.jpg", "oardefault.jpg", "sardefault.jpg"])
def test_shorts_hint_is_used_only_when_dimensions_are_unavailable(fixture, filename):
    fixture.data["streamingData"] = {}
    expected = PORTRAIT.replace("sardefault.jpg", filename)
    fixture.response.text = page(url=expected)
    assert parse(SHORTS).media.thumb_url == expected


@pytest.mark.parametrize("mode", ["landscape", "square", "live", "upcoming", "unknown"])
def test_other_modes_make_no_extra_request(fixture, mode):
    link = SHORTS
    if mode in ("live", "upcoming"):
        fixture.data["videoDetails"].update(lengthSeconds="0", isLive=mode == "live", isUpcoming=mode == "upcoming")
    elif mode == "unknown":
        fixture.data["streamingData"] = {}
        link = WATCH
    else:
        fixture.data["streamingData"]["adaptiveFormats"] = [
            {"width": 1920 if mode == "landscape" else 1080, "height": 1080},
        ]
    info = parse(link).info
    assert info.thumbnail == PLAYER and not info.fallback_thumbnail
    fixture.client.assert_not_called()


@pytest.mark.parametrize("invalid", [
    page(width=1280, height=720), page(height=0), page(width="invalid"), "<html>missing</html>",
    page(PORTRAIT.replace(VIDEO, "dQw4w9WgXcQ")), page(PORTRAIT.replace("https:", "http:")),
    page(PORTRAIT.replace(".com", ".com.attacker.invalid")), page(PORTRAIT.replace(".com", ".com:8090")),
    page(PORTRAIT.replace("i.ytimg", "user@i.ytimg")), page(PORTRAIT.replace("/vi/", "/vi/../")),
])
def test_invalid_og_is_not_forwarded(fixture, invalid):
    fixture.response.text = invalid
    result = parse()
    assert result.media.thumb_url == PLAYER and not result.info.fallback_thumbnail
    fixture.get.assert_awaited_once()


@pytest.mark.parametrize("failure", [302, 404, 500, "timeout"])
def test_optional_lookup_failure_preserves_player_image(fixture, failure):
    if failure == "timeout":
        fixture.get.side_effect = youtube_video.http.ReadTimeout("private")
    else:
        fixture.response.status_code = failure
    assert parse().media.thumb_url == PLAYER
    fixture.get.assert_awaited_once()


def test_reject_external_player_image_and_use_official_microformat_cover(fixture):
    details = fixture.data["videoDetails"]
    details["thumbnail"]["thumbnails"] = [
        {"url": PLAYER.replace("i.ytimg.com", "cdn.invalid"), "width": 1920},
        {"url": PLAYER.replace(VIDEO, "dQw4w9WgXcQ"), "width": 1080},
    ]
    fallback = f"https://i.ytimg.com/vi_webp/{VIDEO}/maxresdefault.webp"
    fixture.data["microformat"] = {
        "playerMicroformatRenderer": {"thumbnail": {"thumbnails": [{"url": fallback, "width": 1280}]}},
    }
    assert parse().info.fallback_thumbnail == fallback


@pytest.mark.parametrize("folder", ["vi", "vi_webp", "vi_live", "vi_live_webp"])
def test_live_keeps_the_original_player_image(fixture, folder):
    details = fixture.data["videoDetails"]
    details.update(lengthSeconds="0", isLive=True)
    ext = "webp" if "webp" in folder else "jpg"
    url = f"https://i.ytimg.com/{folder}/{VIDEO}/maxresdefault.{ext}?sqp=original&live=1"
    details["thumbnail"]["thumbnails"] = [
        {"url": PLAYER, "width": 336},
        {"url": url, "width": 1280},
    ]
    result = parse()
    assert result.media.thumb_url == result.thumbnail_url == url
    fixture.client.assert_not_called()
