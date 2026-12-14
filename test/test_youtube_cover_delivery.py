"""Exercise real rich video serialization with local YT artwork and no Telegram traffic."""
import asyncio
import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from parsehub.types import Platform, VideoFile, VideoRef
from PIL import Image
from pyrogram import raw

from plugins.parse import covers, inline_rich
from plugins.parse.local_media import MediaForm
from services.media import ProcessedMedia

YT = "https://www.youtube.com/watch?v=lj4HIL4Klc4"
VERTICAL = "https://i.ytimg.com/vi/lj4HIL4Klc4/sardefault.jpg?fixture"
PLAYER = "https://i.ytimg.com/vi/lj4HIL4Klc4/maxresdefault.jpg"
RESULT = SimpleNamespace(platform=Platform.YOUTUBE)


def picture(size):
    image = Image.new("RGB", size, "white")
    buffer = io.BytesIO()
    image.save(buffer, "JPEG")
    return SimpleNamespace(status_code=200, content=buffer.getvalue())


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(covers.bs, "download_dir", tmp_path)
    get = AsyncMock(return_value=picture((405, 720)))
    client = MagicMock()
    client.return_value.__aenter__.return_value.get = get
    monkeypatch.setattr(covers.http, "AsyncClient", client)
    path = tmp_path / "clip.mp4"
    path.touch()
    ref = VideoRef(url=YT, thumb_url=VERTICAL)
    video = VideoFile(path=path, width=1080, height=1920, duration=130)
    return SimpleNamespace(get=get, client=client, refs=[ref], files=[ProcessedMedia(video)], path=path)


async def prepare(source):
    return await covers.prepare_video_thumbs(
        source.refs, platform=Platform.YOUTUBE, processed_list=source.files,
        fallback_thumbnail=PLAYER, proxy="http://proxy.invalid:8888",
    )


def make_media(source, thumbs, enabled=True):
    media, _, blocks, *_ = inline_rich.build_rich_media(
        source.refs, source.files, video_thumbs=thumbs, video_cover=enabled,
    )
    return media, blocks["m0"]


def test_local_bot_api_uploads_two_different_jpegs_and_never_exposes_cdn_url(source):
    prepared = asyncio.run(prepare(source))
    media, block = make_media(source, prepared)
    assert inline_rich.can_cache_video_cover(RESULT, media)
    source.get.assert_awaited_once_with(VERTICAL)
    source.client.assert_called_once_with(proxy="http://proxy.invalid:8888", timeout=6, follow_redirects=False)
    assert asyncio.run(prepare(source)) == prepared and source.get.await_count == 1
    form = MediaForm()
    payload = form.encode(block)["video"]
    assert payload["width"] == 1080 and payload["height"] == 1920
    assert "ytimg" not in str(payload)
    assert all(payload[k].startswith("attach://") for k in ("media", "thumbnail", "cover"))
    files = {"attach://" + name: path for path, name in form.files.items()}
    assert len(files) == 3 and files[payload["media"]] == source.path
    for key, size in (("cover", (405, 720)), ("thumbnail", (180, 320))):
        with Image.open(files[payload[key]]) as frame:
            assert frame.format == "JPEG" and frame.size == size
            assert min(frame.getpixel((1, 1))) > 245
    assert files[payload["thumbnail"]].stat().st_size < 200 * 1024


@pytest.mark.parametrize("target", [(1080, 1920), (640, 480), (1214, 1080), (1080, 1080), (1920, 1080)])
def test_fallback_keeps_entire_picture_centered_without_stretching(source, target):
    source.files[0].source.width, source.files[0].source.height = target
    source.get.side_effect = [SimpleNamespace(status_code=404), picture((1280, 720))]
    prepared = asyncio.run(prepare(source))[VERTICAL]
    assert [c.args[0] for c in source.get.await_args_list] == [VERTICAL, PLAYER]
    with Image.open(prepared.photo) as frame:
        w, h = frame.size
        assert w / h == pytest.approx(target[0] / target[1], rel=0.002)
        # White image on black padding retains its original 16:9 composition.
        left, top, right, bottom = frame.convert("L").point(lambda p: 255 if p > 127 else 0).getbbox()
        assert (right - left) / (bottom - top) == pytest.approx(16 / 9, rel=0.005)
        assert abs((left + right) - w) <= 1 and abs((top + bottom) - h) <= 1


def test_broken_or_disabled_cover_does_not_poison_the_document_cache(source):
    source.get.side_effect = [TimeoutError(), SimpleNamespace(status_code=200, content=b"bad")]
    prepared = asyncio.run(prepare(source))
    for enabled in (True, False):
        media, block = make_media(source, prepared, enabled)
        payload = MediaForm().encode(block)["video"]
        assert "thumbnail" not in payload and "cover" not in payload
        assert not inline_rich.can_cache_video_cover(RESULT, media)
        assert inline_rich.can_cache_video_cover(SimpleNamespace(platform=Platform.BILIBILI), media)


def test_cache_files_are_safe_under_concurrent_uploads(source):
    async def parallel():
        return await asyncio.gather(*(prepare(source) for _ in range(4)))

    results = asyncio.run(parallel())
    for output in results:
        cover = output[VERTICAL]
        with Image.open(cover.photo) as photo, Image.open(cover.thumb) as thumb:
            photo.load()
            thumb.load()
    assert len(list(cover.photo.parent.iterdir())) == 2


@pytest.mark.parametrize("mode", ["guest", "inline", "inline-photo-failure"])
def test_kurigram_upload_attaches_thumbnail_to_the_actual_document(source, mode):
    media, block = make_media(source, asyncio.run(prepare(source)))
    requests = []

    async def save(path, **kw):
        return raw.types.InputFile(id=12, parts=1, name=Path(path).name, md5_checksum="")

    async def invoke(request):
        requests.append(request.media)
        if isinstance(request.media, raw.types.InputMediaUploadedPhoto):
            if mode == "inline-photo-failure":
                raise RuntimeError("photo unavailable")
            return SimpleNamespace(photo=SimpleNamespace(id=55, access_hash=66, file_reference=b"fixture"))
        assert isinstance(request.media, raw.types.InputMediaUploadedDocument)
        return SimpleNamespace(document=SimpleNamespace(
            id=99, access_hash=123, file_reference=b"fixture", dc_id=2, thumbs=[],
        ))

    client = SimpleNamespace(save_file=save, invoke=invoke, guess_mime_type=lambda path: "video/mp4")
    if mode == "guest":
        documents = []
        asyncio.run(block.write(client=client, photos=[], documents=documents))
        assert len(documents) == 1 and documents[0].id == 99
    else:
        result = asyncio.run(inline_rich.upload_media_for_cache(client, media))
        assert len(result) == 1 and result[0].file_id == media[0].media.media
    assert len(requests) == 2
    assert requests[0].file.name.endswith(".jpg")
    assert requests[1].thumb.name.endswith("-thumb.jpg")
    if mode == "inline-photo-failure":
        assert requests[1].video_cover is None
    else:
        assert requests[1].video_cover.id == 55
    assert requests[1].write()
