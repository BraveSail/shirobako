"""High fidelity, single-photo compatibility copies for rejected Telegram uploads."""
import asyncio
import math
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from utils.helpers import run_cmd

_MAX_BYTES = 10_000_000
_MAX_SUM = 10_000
_MAX_RATIO = 20


def _fit(image: Image.Image, scale: float) -> Image.Image:
    """Fit Telegram's dimension limits, padding extreme ratios without cropping."""
    w, h = max(1, int(image.width * scale)), max(1, int(image.height * scale))
    width = max(w, math.ceil(h / _MAX_RATIO))
    height = max(h, math.ceil(w / _MAX_RATIO))
    if width + height > _MAX_SUM:
        scale = _MAX_SUM / (width + height)
        w, h = max(1, int(w * scale)), max(1, int(h * scale))
        width = max(w, math.ceil(h / _MAX_RATIO))
        height = max(h, math.ceil(w / _MAX_RATIO))
    if (w, h) != image.size:
        image = image.resize((w, h), Image.Resampling.LANCZOS)
    if (width, height) != image.size:
        fill = (0, 0, 0, 0) if image.mode == "RGBA" else "white"
        background = Image.new(image.mode, (width, height), fill)
        background.paste(image, ((width - w) // 2, (height - h) // 2))
        return background
    return image


def _encode(source: Path, folder: Path) -> Path:
    with Image.open(source) as original:
        if getattr(original, "is_animated", False):
            raise ValueError("不能将多帧图片转换成静态预览")
        ImageOps.exif_transpose(original, in_place=True)
        alpha = original.has_transparency_data
        mode = "RGBA" if alpha else "RGB"
        pixels = original if original.mode == mode else original.convert(mode)
        # PNG first: preserve every decoded pixel and the alpha channel when possible.
        png = folder / "photo.png"
        jpg = folder / "photo.jpg"
        scale = min(1.0, _MAX_SUM / sum(pixels.size))
        while True:
            image = _fit(pixels, scale)
            image.save(png, format="PNG")
            size = png.stat().st_size
            if size <= _MAX_BYTES:
                return png
            if not alpha:
                try:
                    image.save(jpg, format="JPEG", quality=100, subsampling=0, optimize=True)
                except OSError as exc:
                    # Pillow's optimized encoder estimates a two-byte-per-pixel
                    # buffer. Detailed 4:4:4 images can exceed it. Stream the
                    # same quality instead, but never retry filesystem errors.
                    if exc.errno is not None:
                        raise
                    image.save(jpg, format="JPEG", quality=100, subsampling=0)
                jpeg_size = jpg.stat().st_size
                if jpeg_size <= _MAX_BYTES:
                    return jpg
                size = min(size, jpeg_size)
            # Keep the encoder at full quality. Reduce geometry only if needed
            # to fit the byte limit and always resample from the original.
            if image.size == (1, 1):
                raise ValueError("无法生成符合照片大小限制的预览")
            scale *= min(0.95, math.sqrt(_MAX_BYTES / size))


async def encode_photo(source: Path, folder: Path) -> Path:
    try:
        return await asyncio.to_thread(_encode, source, folder)
    except UnidentifiedImageError:
        # Some downloaded formats are supported only by FFmpeg. Decode losslessly.
        decoded = folder / "decoded.png"
        await run_cmd(
            "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file",
            "-i", str(source), "-frames:v", "1", "-n", str(decoded), timeout=60,
        )
        if not decoded.is_file():
            raise
        return await asyncio.to_thread(_encode, decoded, folder)
