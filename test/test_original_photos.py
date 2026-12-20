"""Exercise original uploads, rejection-only fallback and file ID replay without network I/O."""
import asyncio
import random
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from parsehub.types import DownloadResult, ImageFile, ImageRef, MultimediaParseResult, Platform
from PIL import Image, JpegImagePlugin
from pyrogram import errors, types
from pyrogram.file_id import FileId

from plugins.parse import inline_rich, local_media
from plugins.parse.photo_upload import upload_photo
from plugins.parse.rich_blocks import SpoilerPhotoBlock
from services import cache
from services.media import process_media_files
from utils import photo_fallback


def _client():
    photo = SimpleNamespace(
        dc_id=2, id=40, access_hash=41, file_reference=b"ref",
        sizes=[SimpleNamespace(w=2560, h=1811, type="w"), SimpleNamespace(w=90, h=64, type="s")],
    )
    return SimpleNamespace(
        save_file=AsyncMock(side_effect=lambda path, **_: str(path)),
        invoke=AsyncMock(return_value=SimpleNamespace(photo=photo)),
    )


def _sender():
    return SimpleNamespace(
        msg=SimpleNamespace(chat=SimpleNamespace(id=-1), id=2), config=SimpleNamespace(reply_msg=True), cli=_client(),
    )


@pytest.mark.parametrize("size", [(5787, 4093), (96, 3500), (9900, 125)])
def test_first_upload_preserves_original_jpeg_dimensions_bytes_and_spoiler(tmp_path, size):
    path = tmp_path / "sample.jpg"
    Image.new("RGB", size, "blue").save(path, quality=95)
    before = path.read_bytes()
    source = ImageFile(path=path, width=size[0], height=size[1])
    processed = asyncio.run(process_media_files(DownloadResult(media=[source], output_dir=tmp_path)))
    assert processed[0].output_paths == [path]
    media, main, blocks, *_ = inline_rich.build_rich_media(
        [ImageRef(url="https://example.org/sample.jpg")], processed, is_sensitive=True,
    )
    assert len(main) == len(media) == 1 and blocks["m0"].spoiler
    cli = _client()
    entry, = asyncio.run(inline_rich.upload_media_for_cache(cli, media))
    cli.save_file.assert_awaited_once_with(str(path))
    assert path.read_bytes() == before
    assert FileId.decode(entry.file_id).thumbnail_size == "w"
    assert media[0].media.media == entry.file_id


@pytest.mark.parametrize("mode", ["inline", "rich"])
def test_rpc_rejection_transcodes_only_after_failure_and_reuses_largest_size(tmp_path, mode):
    source = tmp_path / "photo.tiff"
    Image.new("RGBA", (105, 222), (30, 40, 65, 100)).save(source)
    original = source.read_bytes()
    cli = _client()
    attempts = []

    async def invoke(request):
        path = Path(request.media.file)
        attempts.append(path)
        if len(attempts) == 1:
            assert path == source and path.read_bytes() == original
            raise errors.PhotoExtInvalid()
        with Image.open(path) as im:
            assert im.format == "PNG" and im.size == (105, 222)
            assert im.getpixel((1, 1)) == (30, 40, 65, 100)
        return cli.invoke.return_value

    cli.invoke.side_effect = invoke
    photo = types.InputMediaPhoto(str(source), has_spoiler=True)
    if mode == "inline":
        wrapped = types.InputRichMessageMedia("m0", photo)
        entry, = asyncio.run(inline_rich.upload_media_for_cache(cli, [wrapped]))
        assert entry.file_id == wrapped.media.media
        assert FileId.decode(entry.file_id).thumbnail_size == "w"
    else:
        block = SpoilerPhotoBlock(photo)
        raw = asyncio.run(block.write(client=cli, photos=[], documents=[]))
        assert raw.photo_id == 40 and raw.spoiler
    assert len(attempts) == 2 and not attempts[1].exists()
    assert source.read_bytes() == original
    if mode == "rich":
        assert photo.media == str(source)


@pytest.mark.parametrize("error", [
    errors.FileReferenceExpired(), errors.PhotoIdInvalid(), errors.FloodWait(1), errors.WebpageCurlFailed(),
    errors.ChatWriteForbidden(), errors.BadRequest("OTHER"), TimeoutError(),
])
def test_unrelated_upload_errors_never_convert(tmp_path, error):
    image = tmp_path / "shot.jpg"
    image.write_bytes(b"would fail if read")
    send = AsyncMock(side_effect=error)
    with pytest.raises(type(error)):
        asyncio.run(upload_photo(str(image), send))
    send.assert_awaited_once_with(str(image))


def test_retry_is_bounded_and_cleans_up_failure(tmp_path):
    path = tmp_path / "source.tiff"
    Image.new("RGB", (64, 64)).save(path)
    send = AsyncMock(side_effect=errors.ImageProcessFailed())
    with pytest.raises(errors.ImageProcessFailed):
        asyncio.run(upload_photo(str(path), send))
    assert send.await_count == 2
    assert not Path(send.await_args.args[0]).exists() and path.exists()


def test_inline_does_not_restart_upload_after_a_second_rejection(tmp_path):
    path = tmp_path / "source.tiff"
    Image.new("RGB", (64, 64)).save(path)
    cli = _client()
    cli.invoke.side_effect = errors.ImageProcessFailed()
    item = types.InputRichMessageMedia("m0", types.InputMediaPhoto(str(path)))
    with pytest.raises(errors.ImageProcessFailed):
        asyncio.run(inline_rich.upload_media_for_cache(cli, [item]))
    assert cli.invoke.await_count == 2
    assert not Path(cli.save_file.await_args.args[0]).exists()


def test_oversize_geometry_and_orientation_are_only_adjusted_on_rejection(tmp_path):
    source = tmp_path / "panorama.jpg"
    exif = Image.Exif()
    exif[274] = 6
    Image.new("RGB", (11000, 100), "blue").save(source, exif=exif)
    converted = asyncio.run(photo_fallback.encode_photo(source, tmp_path))
    with Image.open(converted) as img:
        assert img.height > img.width and img.height <= img.width * 20
        assert 9900 <= sum(img.size) <= 10000
        assert img.getpixel((img.width // 2, img.height // 2))[2] >= 250
        assert img.getpixel((0, 0)) == (255, 255, 255)
    with Image.open(source) as img:
        assert img.size == (11000, 100) and img.getexif()[274] == 6


def test_local_photo_rejection_preserves_edit_target_and_metadata(monkeypatch, tmp_path):
    path = tmp_path / "large.png"
    Image.new("RGBA", (12, 1000), (2, 3, 4, 255)).save(path)
    original = path.read_bytes()
    rich = types.InputRichMessage(blocks=[types.InputRichBlockDetails("warning", [
        SpoilerPhotoBlock(types.InputMediaPhoto(str(path))),
    ])])
    attempts = []

    async def request(token, method, fields, files):
        assert method == "editMessageText" and fields["message_id"] == 78
        photo = fields["rich_message"]["blocks"][0]["blocks"][0]["photo"]
        assert photo["media"] == "attach://file0" and photo["has_spoiler"]
        file, = files
        attempts.append(file)
        if len(attempts) == 1:
            assert file == path and file.read_bytes() == original
            raise local_media.LocalAPIError(400, "Bad Request: PHOTO_INVALID_DIMENSIONS")
        with Image.open(file) as img:
            assert img.size == (50, 1000) and img.format == "PNG"
            assert img.getpixel((24, 0)) == (2, 3, 4, 255)
        return {"message_id": 78}

    monkeypatch.setattr(local_media, "request", request)
    result = asyncio.run(local_media.post_media(_sender(), rich, SimpleNamespace(id=78), None, "test"))
    assert result == {"message_id": 78} and len(attempts) == 2
    assert not attempts[1].exists() and path.read_bytes() == original


@pytest.mark.parametrize("error", [
    local_media.LocalDeliveryUncertain(), local_media.LocalAPIError(400, "MESSAGE_ID_INVALID"),
    local_media.LocalAPIError(403, "photo is too large"), local_media.LocalAPIError(500, "IMAGE_PROCESS_FAILED"),
])
def test_local_uncertain_or_unrelated_failures_never_retry(monkeypatch, tmp_path, error):
    path = tmp_path / "image.jpg"
    path.touch()
    post = AsyncMock(side_effect=error)
    monkeypatch.setattr(local_media, "request", post)
    rich = types.InputRichMessage(blocks=[SpoilerPhotoBlock(types.InputMediaPhoto(path))])
    with pytest.raises(type(error)):
        asyncio.run(local_media.post_media(_sender(), rich, None, None, "test"))
    assert post.await_count == 1


def test_local_ambiguous_album_error_isolates_only_rejected_photo(monkeypatch, tmp_path):
    first, second, clip = (tmp_path / name for name in ("1.jpg", "2.tiff", "3.mp4"))
    Image.new("RGB", (90, 90)).save(first)
    Image.new("RGB", (100, 100)).save(second)
    clip.touch()
    album = types.InputRichBlockCollage([
        SpoilerPhotoBlock(types.InputMediaPhoto(first)), SpoilerPhotoBlock(types.InputMediaPhoto(second)),
        types.InputRichBlockVideo(types.InputMediaVideo(clip)),
    ])
    sender = _sender()
    cli = sender.cli
    uploads = []

    async def upload(rpc):
        path = Path(rpc.media.file)
        uploads.append(path)
        if path == second:
            raise errors.ImageProcessFailed()
        photo = vars(cli.invoke.return_value.photo).copy()
        photo["id"] = 12 if path == first else 34
        return SimpleNamespace(photo=SimpleNamespace(**photo))

    cli.invoke.side_effect = upload
    post = AsyncMock(side_effect=[local_media.LocalAPIError(400, "IMAGE_PROCESS_FAILED"), {"message_id": 42}])
    monkeypatch.setattr(local_media, "request", post)
    result = asyncio.run(local_media.post_media(sender, types.InputRichMessage(blocks=[album]), None, None, "test"))
    assert result == {"message_id": 42} and post.await_count == 2
    assert len(uploads) == 3 and uploads[:2] == [first, second]
    assert uploads[-1].suffix == ".png" and not uploads[-1].exists()
    assert set(post.await_args_list[0].args[3]) == {first, second, clip}
    _, _, fields, files = post.await_args.args
    assert files == {clip: "file0"} and fields["reply_parameters"] == {"message_id": 2}
    items = fields["rich_message"]["blocks"][0]["blocks"]
    assert [FileId.decode(block["photo"]["media"]).media_id for block in items[:2]] == [12, 34]
    assert items[2]["video"]["media"] == "attach://file0"


def test_old_photo_cache_misses_once_while_unrelated_entries_stay_valid(monkeypatch):
    url = "https://x.com/user/status/123"
    result = MultimediaParseResult(content="photo", author_name="Name")
    result.platform = Platform.TWITTER
    photo = cache.CacheMedia(type=cache.CacheMediaType.PHOTO, file_id="photo")
    entry = inline_rich.rich_cache_entry(result, [photo])
    load = AsyncMock(return_value=entry.model_dump_json(exclude={"photo_upload_version"}))
    monkeypatch.setattr(cache, "get_optional", load)
    persistent = cache.PersistentCache()
    assert asyncio.run(persistent.get(url)) is None
    load.return_value = entry.model_dump_json()
    assert asyncio.run(persistent.get(url)) == entry
    entry.media = [cache.CacheMedia(type=cache.CacheMediaType.VIDEO, file_id="ok")]
    entry.photo_upload_version = 0
    load.return_value = entry.model_dump_json(exclude={"photo_upload_version"})
    assert asyncio.run(persistent.get(url)) == entry


def test_oversize_lossless_copy_uses_quality_100_full_chroma(tmp_path, monkeypatch):
    path = tmp_path / "source.tiff"
    image = Image.frombytes("L", (400, 250), random.Random(42).randbytes(400 * 250)).convert("RGB")
    image.save(path)
    reference = tmp_path / "reference.jpg"
    image.save(reference, quality=100, subsampling=0, optimize=True)
    monkeypatch.setattr(photo_fallback, "_MAX_BYTES", reference.stat().st_size)
    out = asyncio.run(photo_fallback.encode_photo(path, tmp_path))
    with Image.open(out) as result:
        assert result.format == "JPEG" and result.size == image.size
        assert JpegImagePlugin.get_sampling(result) == 0
        assert all(max(table) == 1 for table in result.quantization.values())


def test_animated_images_never_lose_frames_on_fallback(tmp_path):
    path = tmp_path / "motion.gif"
    frame = Image.new("RGB", (20, 20), "blue")
    frame.save(path, save_all=True, append_images=[Image.new("RGB", frame.size, "red")])
    with pytest.raises(ValueError, match="多帧"):
        asyncio.run(photo_fallback.encode_photo(path, tmp_path))
    with Image.open(path) as gif:
        assert gif.n_frames == 2


def test_noisy_oversized_rgb_can_exceed_pillow_optimized_jpeg_buffer(tmp_path):
    # Both the original and its lossless PNG are larger than Telegram's photo limit.
    path = tmp_path / "large.bmp"
    size = (2700, 1600)
    image = Image.frombytes("RGB", size, random.Random(3309).randbytes(2700 * 1600 * 3))
    image.save(path)
    assert path.stat().st_size > 10_000_000
    out = asyncio.run(photo_fallback.encode_photo(path, tmp_path))
    assert 0 < out.stat().st_size <= 10_000_000
    with Image.open(out) as result:
        result.load()
        assert 2000 < result.width <= size[0]
        assert abs(result.width / result.height - size[0] / size[1]) < 0.002
        if result.format == "JPEG":
            assert JpegImagePlugin.get_sampling(result) == 0
            assert all(max(table) == 1 for table in result.quantization.values())


def test_jpeg_fallback_preserves_quality_on_encoder_error(tmp_path, monkeypatch):
    image = Image.new("RGB", (320, 240), "teal")
    source = tmp_path / "test.tiff"
    image.save(source)
    real_save = Image.Image.save
    calls = []

    def save(self, dest, format=None, **kwargs):
        if format == "PNG":
            Path(dest).write_bytes(b"x" * 4097)
            return
        calls.append(kwargs)
        if kwargs.get("optimize"):
            raise OSError("broken data stream when writing image file")
        real_save(self, dest, format=format, **kwargs)

    monkeypatch.setattr(photo_fallback, "_MAX_BYTES", 4096)
    monkeypatch.setattr(Image.Image, "save", save)
    path = asyncio.run(photo_fallback.encode_photo(source, tmp_path))
    assert calls[:2] == [
        {"quality": 100, "subsampling": 0, "optimize": True},
        {"quality": 100, "subsampling": 0},
    ]
    with Image.open(path) as saved:
        assert saved.format == "JPEG" and saved.size == image.size and JpegImagePlugin.get_sampling(saved) == 0
        assert all(max(table) == 1 for table in saved.quantization.values())
