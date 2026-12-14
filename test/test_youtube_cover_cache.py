"""Only YouTube video file IDs need to be rebuilt after the cover change."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from plugins.parse.inline_rich import rich_cache_entry
from services.cache import CONTENT_VERSION, CacheMedia, CacheMediaType, PersistentCache

SHORTS = "https://www.youtube.com/shorts/lj4HIL4Klc4"


def _entry(platform="youtube", media_type=CacheMediaType.VIDEO):
    result = SimpleNamespace(
        title="Example", content="", author_name="Author", is_sensitive=False, platform=SimpleNamespace(id=platform),
    )
    return rich_cache_entry(result, [CacheMedia(type=media_type, file_id="video", cover_file_id="old-cover")])


def _read(entry, url):
    with (
        patch("services.cache.get_optional", AsyncMock(return_value=entry.model_dump_json())),
        patch("services.cache.delete_keys", AsyncMock()) as delete,
    ):
        hit = asyncio.run(PersistentCache().get(url))
    delete.assert_not_awaited()
    return hit


@pytest.mark.parametrize("url", [SHORTS, "https://youtu.be/lj4HIL4Klc4", "https://www.youtube.com/watch?v=lj4HIL4Klc4"])
@pytest.mark.parametrize("version", [0, 16])
def test_youtube_video_file_id_with_legacy_cover_misses_without_deletion(url, version):
    entry = _entry()
    entry.parse_result.content_version = version
    assert _read(entry, url) is None


def test_current_youtube_video_is_reused():
    entry = _entry()
    assert entry.parse_result.content_version == CONTENT_VERSION
    assert _read(entry, SHORTS) == entry


@pytest.mark.parametrize(("platform", "kind", "url"), [
    ("youtube", CacheMediaType.PHOTO, "https://www.youtube.com/post/example"),
    ("youtube", CacheMediaType.DOCUMENT, "https://www.youtube.com/post/example"),
    ("threads", CacheMediaType.VIDEO, "https://www.threads.com/@user/post/example"),
])
def test_unrelated_media_keep_their_previous_cache_threshold(platform, kind, url):
    entry = _entry(platform, kind)
    entry.parse_result.content_version = 0
    assert _read(entry, url) == entry
