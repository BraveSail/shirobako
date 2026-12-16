"""YouTube vertical previews use the actual player dimensions, not just the share route."""
import asyncio
import copy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from parsehub.parsers.parser import youtube
from parsehub.parsers.parser.youtube import YtbParse
from parsehub.provider_api import youtube_cover, youtube_video
from parsehub.types import VideoFile
from parsehub.types.serialize import can_rebuild_from_cache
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
    download = AsyncMock(return_value=VideoFile(path=Path("fixture.mp4"), width=1080, height=1920, duration=130))
    monkeypatch.setattr(youtube, "download_standard_video", download)
    return SimpleNamespace(data=data, watch=watch, client=client, get=get, response=response, download=download)


def parse(url=WATCH, *, resolve=True):
    parser = YtbParse(proxy=PROXY, cookie=SecretCookie("LOGIN_INFO=private"))
    result = asyncio.run(parser.parse(url))
    if resolve:
        with TemporaryDirectory() as directory:
            asyncio.run(result.download(directory))
    return result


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


def test_unselected_inline_preview_never_launches_cover(fixture):
    result = parse(resolve=False)
    assert result.info.needs_shorts_cover
    assert result.info.thumbnail == result.thumbnail_url == result.media.thumb_url == PLAYER
    fixture.get.assert_not_awaited()
    fixture.download.assert_not_awaited()
    assert not can_rebuild_from_cache(result)
    assert all(secret not in str(result.to_dict()) for secret in [PROXY, "LOGIN_INFO", "needs_shorts_cover"])


def test_slow_cover_and_sabr_overlap_and_display_shares_final_image(fixture, tmp_path):
    async def run():
        result = await YtbParse(proxy=PROXY).parse(WATCH)
        displayed = copy.copy(result)
        entered, media_started = asyncio.Event(), asyncio.Event()

        async def cover(*args, **kwargs):
            entered.set()
            await media_started.wait()
            return fixture.response

        async def download(*args, **kwargs):
            assert kwargs["proxy"] == "http://download.invalid:8888"
            media_started.set()
            await entered.wait()
            return VideoFile(path=tmp_path / "video.mp4", width=1080, height=1920, duration=130)

        fixture.get.side_effect = cover
        fixture.download.side_effect = download
        fixture.get.assert_not_awaited()
        await asyncio.wait_for(result.download(tmp_path, proxy="http://download.invalid:8888"), 1)
        assert result.info.thumbnail == displayed.thumbnail_url == displayed.media.thumb_url == PORTRAIT
        assert displayed.info.fallback_thumbnail == PLAYER and not result.info.needs_shorts_cover
        fixture.client.assert_called_once_with(proxy=PROXY, timeout=3, follow_redirects=False)
        # A second download of this result must not resolve the same cover again.
        await result.download(tmp_path, proxy="http://download.invalid:8888")
        fixture.get.assert_awaited_once()

    asyncio.run(run())


def test_total_cover_timeout_preserves_download(fixture, tmp_path, monkeypatch):
    monkeypatch.setattr(youtube_video, "_SHORTS_COVER_TIMEOUT", 0.02)

    async def run():
        stopped = asyncio.Event()

        async def hanging(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        fixture.get.side_effect = hanging
        result = await YtbParse().parse(WATCH)
        await asyncio.wait_for(result.download(tmp_path), 1)
        assert stopped.is_set() and result.media.thumb_url == PLAYER
        assert not result.info.fallback_thumbnail

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["download-fails", "cancel-download", "cancel-cover-join"])
def test_cover_task_is_reaped_on_failure_or_cancel(fixture, tmp_path, mode):
    async def run():
        started, stopped, downloaded = asyncio.Event(), asyncio.Event(), asyncio.Event()
        result = await YtbParse().parse(WATCH)
        existing = tmp_path / result.name
        existing.mkdir()
        keep = existing / "keep.txt"
        keep.touch()

        async def cover(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def media(*args, **kwargs):
            await started.wait()
            if mode == "download-fails":
                raise RuntimeError("fixture download failed")
            if mode == "cancel-download":
                await asyncio.Event().wait()
            folder = kwargs["output_dir"]
            (folder / "video.mp4").touch()
            downloaded.set()
            return VideoFile(path=folder / "video.mp4", width=1080, height=1920, duration=130)

        fixture.get.side_effect = cover
        fixture.download.side_effect = media
        task = asyncio.create_task(result.download(tmp_path))
        await asyncio.wait_for(started.wait(), 1)
        if mode == "download-fails":
            with pytest.raises(RuntimeError, match="fixture download failed"):
                await asyncio.wait_for(task, 1)
        else:
            if mode == "cancel-cover-join":
                await asyncio.wait_for(downloaded.wait(), 1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
        assert keep.exists() and list(tmp_path.iterdir()) == [existing]
        assert stopped.is_set()
        assert result.media.thumb_url == PLAYER and result.info.needs_shorts_cover
        fixture.get.assert_awaited_once()

    asyncio.run(run())
