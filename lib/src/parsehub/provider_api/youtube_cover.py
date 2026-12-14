"""Pick YouTube's own cover for the video's orientation, independent of its share URL."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit

from lxml import etree

from ..utils import http

_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_IMAGE_HOSTS = {"i.ytimg.com", "i1.ytimg.com", "i2.ytimg.com", "i3.ytimg.com", "i4.ytimg.com", "img.youtube.com"}


def _official(url: Any, video_id: str) -> bool:
    if not isinstance(url, str) or not _VIDEO_ID.fullmatch(video_id):
        return False
    if re.search(r"[\s\\\x00-\x1f\x7f]", url):
        return False
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed.netloc.lower() in _IMAGE_HOSTS
        and re.fullmatch(rf"/vi(?:_live)?(?:_webp)?/{video_id}/[\w-]+\.(?:jpg|jpeg|webp)", parsed.path) is not None
    )


def _dimension(value: Any) -> int:
    return int(value) if re.fullmatch(r"[1-9][0-9]{0,4}", str(value)) else 0


def player_cover(details: dict[str, Any], video_id: str) -> str:
    """Only pass a thumbnail for this video to the downstream image downloader."""
    thumbnail = details.get("thumbnail")
    if not isinstance(thumbnail, dict) or not isinstance(thumbnails := thumbnail.get("thumbnails"), list):
        return ""
    valid = (t for t in thumbnails if isinstance(t, dict) and _official(t.get("url"), video_id))
    best = max(valid, key=lambda t: _dimension(t.get("width")), default=None)
    return str(best["url"]) if best else ""


def is_portrait(streaming: dict[str, Any], *, shorts_hint: bool) -> bool:
    # Prefer the adaptive video tracks used for SABR. A muxed preview may be letterboxed.
    for key in ("adaptiveFormats", "formats"):
        formats = streaming.get(key)
        if not isinstance(formats, list):
            continue
        sizes = (
            (_dimension(f.get("width")), _dimension(f.get("height")))
            for f in formats
            if isinstance(f, dict) and not str(f.get("mimeType", "")).startswith("audio/")
        )
        width, height = max(sizes, key=lambda size: size[0] * size[1], default=(0, 0))
        if width and height:
            return height > width
    return shorts_hint


async def shorts_cover(video_id: str, *, proxy: str | None, user_agent: str) -> str:
    """Read the Shorts page's explicit social preview without guessing a CDN filename."""
    if not _VIDEO_ID.fullmatch(video_id):
        return ""
    try:
        async with http.AsyncClient(proxy=proxy, timeout=3, follow_redirects=False) as client:
            page_url = f"https://www.youtube.com/shorts/{video_id}"
            response = await client.get(page_url, headers={"User-Agent": user_agent})
        if response.status_code != 200:
            return ""
        head = etree.HTML(response.text.partition("</head>")[0])
        if head is None:
            return ""
        meta = {tag.get("property"): tag.get("content") for tag in head.iter("meta")}
        url = meta.get("og:image")
        width = _dimension(meta.get("og:image:width"))
        height = _dimension(meta.get("og:image:height"))
        if 0 < width < height and _official(url, video_id):
            return str(url)
    except (http.HTTPError, OSError, ValueError, etree.LxmlError):
        # The player thumbnail remains usable even when the Shorts page is unavailable.
        pass
    return ""
