from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, cast
from urllib.parse import SplitResult, parse_qs, urlsplit

from bs4 import BeautifulSoup

from ..utils import http
from ..utils.helpers import get_author_name, to_int


def _object_at(value: object, *keys: str) -> dict[str, Any]:
    for key in keys:
        if not isinstance(value, dict):
            return {}
        value = value.get(key)
    return value if isinstance(value, dict) else {}


def _relay_args(payload: dict[str, Any], module: str, method: str) -> Iterator[object]:
    entries = payload.get("require")
    if not isinstance(entries, list):
        return
    for entry in entries:
        if isinstance(entry, list) and len(entry) == 4 and entry[:2] == [module, method]:
            if isinstance(entry[3], list):
                yield from entry[3]


class InstagramAPIError(RuntimeError):
    """Instagram 接口请求或响应解析失败。"""


class InstagramMediaType(StrEnum):
    IMAGE = "GraphImage"
    VIDEO = "GraphVideo"
    SIDECAR = "GraphSidecar"


@dataclass(slots=True)
class InstagramSidecarNode:
    is_video: bool
    display_url: str
    video_url: str | None
    width: int
    height: int


class InstagramPost:
    """轻量版 Instagram Post，只保留当前项目解析帖子需要的字段。"""

    _XDT_TYPES = {
        "XDTGraphImage": InstagramMediaType.IMAGE,
        "XDTGraphVideo": InstagramMediaType.VIDEO,
        "XDTGraphSidecar": InstagramMediaType.SIDECAR,
    }

    def __init__(self, node: dict[str, Any]):
        self._node = node
        self._normalize_typename()

    def _normalize_typename(self) -> None:
        typename = self._node.get("__typename")
        if typename in self._XDT_TYPES:
            self._node["__typename"] = self._XDT_TYPES[typename]

    def _field(self, *keys: str) -> Any:
        value: Any = self._node
        for key in keys:
            value = value[key]
        return value

    @property
    def shortcode(self) -> str:
        return str(self._node.get("shortcode") or self._node["code"])

    @property
    def typename(self) -> InstagramMediaType:
        return InstagramMediaType(self._field("__typename"))

    @property
    def is_video(self) -> bool:
        return bool(self._field("is_video"))

    @property
    def title(self) -> str:
        return str(self._node.get("title", ""))

    @property
    def _author(self) -> object:
        owner = self._node.get("owner")
        return owner if get_author_name(owner) else self._node.get("user")

    @property
    def author_name(self) -> str:
        return get_author_name(self._author)

    @property
    def author_handle(self) -> str:
        handle = get_author_name(_object_at(self._author), "username")
        # Only use a real account handle, never a display name or a URL segment.
        if re.fullmatch(r"[A-Za-z0-9_.]+", handle) and handle.strip("."):
            return handle
        return ""

    @property
    def caption(self) -> str:
        caption_edges = self._node.get("edge_media_to_caption", {}).get("edges") or []
        if caption_edges:
            if text := caption_edges[0].get("node", {}).get("text"):
                return str(text)
            return ""
        return str(self._node.get("caption", ""))

    @property
    def url(self) -> str:
        return str(self._node.get("display_url") or self._node["display_src"])

    @property
    def video_url(self) -> str | None:
        if not self.is_video:
            return None
        return self._node.get("video_url")

    @property
    def video_duration(self) -> float | None:
        value = self._node.get("video_duration")
        return float(value) if value is not None else None

    @property
    def published_at(self) -> int | None:
        """发布时间的 unix 时间戳 (``taken_at_timestamp``)。"""
        return to_int(self._node.get("taken_at_timestamp"))

    @property
    def like_count(self) -> int | None:
        """点赞数 (``edge_media_preview_like.count``)。"""
        return to_int((self._node.get("edge_media_preview_like") or {}).get("count"))

    @property
    def view_count(self) -> int | None:
        """播放数。

        **reel / 视频才有**, 图文没有 —— 拿不到就返回 None, 页脚不显示这一段
        (绝不留空占位)。注意可能为 0 (没人看过), 0 是有效值不能当"没有"。
        """
        return to_int(self._node.get("video_view_count"))

    @property
    def width(self) -> int:
        return int(self._node.get("dimensions", {}).get("width") or 0)

    @property
    def height(self) -> int:
        return int(self._node.get("dimensions", {}).get("height") or 0)

    def get_sidecar_nodes(self, start: int = 0, end: int = -1) -> Iterator[InstagramSidecarNode]:
        if self.typename is not InstagramMediaType.SIDECAR:
            return

        edges = self._field("edge_sidecar_to_children", "edges")
        if end < 0:
            end = len(edges) - 1
        if start < 0:
            start = len(edges) - 1

        for idx, edge in enumerate(edges):
            if not start <= idx <= end:
                continue

            node = edge["node"]
            dimensions = node.get("dimensions", {})
            is_video = bool(node.get("is_video"))
            yield InstagramSidecarNode(
                is_video=is_video,
                display_url=node.get("display_url") or node.get("display_src") or "",
                video_url=node.get("video_url") if is_video else None,
                width=int(dimensions.get("width") or 0),
                height=int(dimensions.get("height") or 0),
            )


class InstagramAPI:
    GRAPHQL_URL = "https://www.instagram.com/graphql/query"
    INSTAGRAM_URL = "https://www.instagram.com/"
    SHORTCODE_DOC_ID = "27128499623469141"

    DEFAULT_COOKIES = {
        "sessionid": "",
        "mid": "",
        "ig_pr": "1",
        "ig_vw": "1920",
        "csrftoken": "",
        "s_network": "",
        "ds_user_id": "",
    }

    DEFAULT_USER_AGENT = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    )

    MEDIA_TYPES = {
        1: InstagramMediaType.IMAGE,
        2: InstagramMediaType.VIDEO,
        8: InstagramMediaType.SIDECAR,
    }

    def __init__(
        self,
        *,
        proxy: str | None = None,
        cookie: dict[str, str] | None = None,
        timeout: float = 30,
        user_agent: str | None = None,
    ):
        self.proxy = proxy
        self.cookie = cookie or {}
        self.timeout = timeout
        self.user_agent = user_agent or self.DEFAULT_USER_AGENT

    async def get_post(self, shortcode: str, *, try_public_page: bool = False) -> InstagramPost:
        media = await self.get_shortcode_media(shortcode, try_public_page=try_public_page)
        return InstagramPost(media)

    async def get_shortcode_media(self, shortcode: str, *, try_public_page: bool = False) -> dict[str, Any]:
        public_navigation = try_public_page and not self.cookie and bool(re.fullmatch(r"[A-Za-z0-9_-]+", shortcode))
        async with self._new_client() as client:
            if public_navigation:
                public_post = await self._get_public_post(client, shortcode)
                if public_post is not None:
                    return public_post
            self._prepare_graphql_client(client)
            payload = await self._post_graphql(
                client,
                doc_id=self.SHORTCODE_DOC_ID,
                variables={
                    "shortcode": shortcode,
                    "__relay_internal__pv__PolarisAIGMMediaWebLabelEnabledrelayprovider": False,
                },
            )

        media = self._extract_shortcode_media(payload)
        if media is None:
            raise InstagramAPIError("Fetching Post metadata failed.")
        return media

    async def _get_public_post(self, client: http.AsyncClient, shortcode: str) -> dict[str, Any] | None:
        # Fetch the permalink in place of the anonymous homepage CSRF bootstrap.
        # The same client's cookie jar is used if we still need GraphQL.
        try:
            response = await client.get(f"{self.INSTAGRAM_URL}p/{shortcode}/", follow_redirects=False)
        except http.HTTPError:
            return None
        if response.status_code != 200:
            return None
        return self._parse_public_post(response.text, shortcode)

    def _parse_public_post(self, html: str, shortcode: str) -> dict[str, Any] | None:
        for script in BeautifulSoup(html, "lxml").select('script[type="application/json"][data-sjs]'):
            text = script.get_text()
            if '"xig_polaris_media"' not in text:
                continue
            try:
                payload = json.loads(text)
            except (ValueError, RecursionError):
                continue
            for outer in _relay_args(_object_at(payload), "ScheduledServerJS", "handle"):
                for inner in _relay_args(_object_at(outer, "__bbox"), "RelayPrefetchedStreamCache", "next"):
                    post = _object_at(inner, "__bbox", "result", "data", "xig_polaris_media")
                    media = _object_at(post, "if_not_gated_logged_out")
                    if post.get("code") != shortcode or media.get("code") != shortcode:
                        continue
                    if media.get("__typename") == "XIGPolarisCarouselMedia" and self._media_type(media) == 8:
                        normalized = self._convert_public_carousel(media)
                    else:
                        normalized = self._convert_public_image(media)
                    if normalized is not None:
                        return normalized
        return None

    def _convert_public_image(self, media: dict[str, Any]) -> dict[str, Any] | None:
        # A video or carousel preview is not a complete image post.
        if media.get("__typename") != "XIGPolarisImageMedia" or self._media_type(media) != 1:
            return None
        width = media.get("original_width")
        height = media.get("original_height")
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            return None
        candidates = _object_at(media, "image_versions2").get("candidates")
        if not isinstance(candidates, list):
            return None
        url = self._public_image_candidate(candidates, width, height)
        if url is None:
            return None
        return self._convert_public_media(
            media, media_type=1, image_versions2={"candidates": [{"url": url, "width": width, "height": height}]},
        )

    def _convert_public_carousel(self, media: dict[str, Any]) -> dict[str, Any] | None:
        children = media.get("carousel_media")
        if not isinstance(children, list) or len(children) < 2:
            return None
        count = media.get("carousel_media_count")
        if count is not None and (type(count) is not int or count != len(children)):
            return None
        items = []
        for child in children:
            item = self._public_carousel_item(_object_at(child))
            if item is None:
                return None
            items.append(item)
        return self._convert_public_media(
            media, media_type=8, carousel_media=items, image_versions2=items[0]["image_versions2"],
        )

    def _public_carousel_item(self, media: dict[str, Any]) -> dict[str, Any] | None:
        kind = self._media_type(media)
        if kind not in (1, 2):
            return None
        image = self._public_carousel_image(media)
        if image is None:
            return None
        item = {"media_type": kind, "code": media.get("code", ""), "image_versions2": {"candidates": [image]}}
        if kind == 2:
            versions = media.get("video_versions")
            if not isinstance(versions, list):
                return None
            for version in versions:
                video = _object_at(version).get("url")
                if isinstance(video, str) and self._split_cdn_url(video) is not None:
                    item["video_versions"] = [{"url": video}]
                    break
            else:
                return None
        return item

    def _public_carousel_image(self, media: dict[str, Any]) -> dict[str, Any] | None:
        candidates = _object_at(media, "image_versions2").get("candidates")
        if not isinstance(candidates, list):
            return None
        # Polaris lists the source first. URL-only variants can carry explicit
        # resize dimensions in stp, while re-encoded sources retain their size.
        for candidate in candidates:
            candidate = _object_at(candidate)
            url = candidate.get("url")
            parts = self._split_cdn_url(url) if isinstance(url, str) else None
            if parts is None:
                continue
            width, height = candidate.get("width"), candidate.get("height")
            if type(width) is not int or type(height) is not int or min(width, height) <= 0:
                transform = parse_qs(parts.query).get("stp", [""])[0]
                size = re.search(r"(?:^|_)s([1-9]\d{0,4})x([1-9]\d{0,4})(?:_|$)", transform)
                if size is not None:
                    width, height = int(size[1]), int(size[2])
                else:
                    width, height = media.get("original_width"), media.get("original_height")
            if type(width) is int and type(height) is int and min(width, height) > 0:
                return {"url": url, "width": width, "height": height}
        return None

    def _convert_public_media(self, media: dict[str, Any], **fields: Any) -> dict[str, Any]:
        caption = _object_at(media, "caption").get("text")
        normalized = self._convert_v1_media({
            "code": media["code"],
            "pk": media.get("pk"),
            "caption": caption if isinstance(caption, str) else None,
            "taken_at": media.get("taken_at"),
            "user": media.get("user"),
            **fields,
        })
        like_count = media.get("like_count")
        normalized["edge_media_preview_like"] = {"count": like_count if type(like_count) is int else None}
        return normalized

    @staticmethod
    def _public_image_candidate(candidates: list[Any], width: int, height: int) -> str | None:
        source: str | None = None
        for index, item in enumerate(candidates):
            candidate = _object_at(item)
            url = candidate.get("url")
            if not isinstance(url, str):
                continue
            parts = InstagramAPI._split_cdn_url(url)
            if parts is None:
                continue
            size = candidate.get("width"), candidate.get("height")
            if size == (width, height):
                return url
            # In Polaris's URL-only variant the first candidate is the source;
            # its resized/cropped alternatives carry an stp transform instead.
            if index == 0 and size == (None, None) and "stp" not in parse_qs(parts.query, keep_blank_values=True):
                source = url
        return source

    @staticmethod
    def _split_cdn_url(url: str) -> SplitResult | None:
        if "\\" in url or any(char.isspace() for char in url):
            return None
        try:
            parts = urlsplit(url)
        except ValueError:
            return None
        if parts.scheme != "https" or not parts.netloc.lower().endswith(".cdninstagram.com"):
            return None
        if parts.hostname != parts.netloc.lower() or not parts.path:
            return None
        return parts

    async def _post_graphql(
        self, client: http.AsyncClient, *, doc_id: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        await self._ensure_csrf_token(client)
        data = {
            "variables": json.dumps(variables, separators=(",", ":")),
            "doc_id": doc_id,
            "server_timestamps": "true",
        }
        try:
            response = await client.post(self.GRAPHQL_URL, data=data, follow_redirects=False)
        except http.HTTPError as exc:
            raise InstagramAPIError(f"请求 Instagram GraphQL 失败: {exc}") from exc

        if response.status_code != 200:
            raise InstagramAPIError(f"Instagram GraphQL 返回 HTTP {response.status_code}: {response.text[:500]}")

        try:
            payload = response.json()
        except ValueError as exc:
            raise InstagramAPIError(f"Instagram GraphQL 返回非 JSON 响应: {response.text[:500]}") from exc

        if payload.get("status") not in (None, "ok"):
            raise InstagramAPIError(f"Instagram GraphQL 状态异常: {payload!r}")
        return cast(dict[str, Any], payload)

    def _extract_shortcode_media(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        data = payload.get("data")
        if not isinstance(data, dict):
            raise InstagramAPIError(f"响应缺少 data: {payload!r}")

        old_media = data.get("xdt_shortcode_media")
        if isinstance(old_media, dict):
            return old_media
        if old_media is None and "xdt_shortcode_media" in data:
            return None

        web_info = data.get("xdt_api__v1__media__shortcode__web_info")
        if not isinstance(web_info, dict):
            raise InstagramAPIError(f"响应缺少 shortcode web_info: {payload!r}")

        items = web_info.get("items") or []
        if not items:
            return None
        if not isinstance(items[0], dict):
            raise InstagramAPIError(f"shortcode web_info.items[0] 类型异常: {type(items[0]).__name__}")
        return self._convert_v1_media(items[0])

    def _convert_v1_media(self, media: dict[str, Any]) -> dict[str, Any]:
        media_type = self._media_type(media)
        typename = self.MEDIA_TYPES.get(media_type, InstagramMediaType.IMAGE)
        caption = media.get("caption")
        caption_text = caption.get("text") if isinstance(caption, dict) else caption
        image_candidate = self._first_image_candidate(media)
        video_version = self._first_video_version(media)

        node: dict[str, Any] = {
            "shortcode": media.get("code", ""),
            "id": media.get("pk", ""),
            "__typename": typename,
            "is_video": media_type == 2,
            "taken_at_timestamp": media.get("taken_at"),
            "edge_media_to_caption": {
                "edges": [{"node": {"text": caption_text}}] if caption_text else [],
            },
            "edge_media_preview_like": {"count": media.get("like_count") or 0},
            "edge_media_to_parent_comment": {
                "count": media.get("comment_count") or 0,
                "edges": [],
            },
            "owner": self._convert_owner(media.get("user")),
            "dimensions": self._dimensions_from_candidate(image_candidate),
            "display_url": image_candidate.get("url", ""),
        }

        for source_key, target_key in (
            ("title", "title"),
            ("has_liked", "viewer_has_liked"),
            ("accessibility_caption", "accessibility_caption"),
            ("location", "location"),
            ("video_duration", "video_duration"),
            ("view_count", "video_view_count"),
            ("play_count", "video_play_count"),
        ):
            if media.get(source_key) is not None:
                node[target_key] = media[source_key]

        if video_version.get("url"):
            node["video_url"] = video_version["url"]

        carousel_media = media.get("carousel_media") or []
        if carousel_media:
            node["edge_sidecar_to_children"] = {
                "edges": [{"node": self._convert_v1_sidecar_item(item)} for item in carousel_media],
            }

        return node

    def _convert_v1_sidecar_item(self, item: dict[str, Any]) -> dict[str, Any]:
        media_type = self._media_type(item)
        typename = self.MEDIA_TYPES.get(media_type, InstagramMediaType.IMAGE)
        image_candidate = self._first_image_candidate(item)
        video_version = self._first_video_version(item)
        is_video = media_type == 2

        node: dict[str, Any] = {
            "shortcode": item.get("code", ""),
            "__typename": typename,
            "is_video": is_video,
            "display_url": image_candidate.get("url", ""),
            "video_url": video_version.get("url") if is_video else None,
            "dimensions": self._dimensions_from_candidate(image_candidate),
        }
        if item.get("accessibility_caption") is not None:
            node["accessibility_caption"] = item["accessibility_caption"]
        return node

    @staticmethod
    def _media_type(media: dict[str, Any]) -> int:
        value = media.get("media_type")
        return value if isinstance(value, int) else 0

    @staticmethod
    def _convert_owner(user: Any) -> dict[str, Any]:
        if not isinstance(user, dict):
            return {"id": "", "username": "", "full_name": ""}
        return {
            "id": user.get("pk", ""),
            "username": user.get("username", ""),
            "full_name": user.get("full_name", ""),
        }

    @staticmethod
    def _first_image_candidate(media: dict[str, Any]) -> dict[str, Any]:
        candidates = media.get("image_versions2", {}).get("candidates") or []
        return candidates[0] if candidates and isinstance(candidates[0], dict) else {}

    @staticmethod
    def _first_video_version(media: dict[str, Any]) -> dict[str, Any]:
        versions = media.get("video_versions") or []
        return versions[0] if versions and isinstance(versions[0], dict) else {}

    @staticmethod
    def _dimensions_from_candidate(candidate: dict[str, Any]) -> dict[str, int]:
        return {
            "width": int(candidate.get("width") or 0),
            "height": int(candidate.get("height") or 0),
        }

    async def _ensure_csrf_token(self, client: http.AsyncClient) -> None:
        csrf_token = self._get_cookie_value(client, "csrftoken")
        if not csrf_token:
            try:
                await client.get(self.INSTAGRAM_URL, follow_redirects=True)
            except http.HTTPError as exc:
                raise InstagramAPIError(f"获取 Instagram csrftoken 失败: {exc}") from exc
            csrf_token = self._get_cookie_value(client, "csrftoken")

        if not csrf_token:
            raise InstagramAPIError("无法获取 Instagram csrftoken")
        client.headers["x-csrftoken"] = csrf_token

    @staticmethod
    def _get_cookie_value(client: http.AsyncClient, name: str) -> str:
        values = [cookie.value for cookie in client.cookies.jar if cookie.name == name and cookie.value]
        return values[-1] if values else ""

    def _new_client(self) -> http.AsyncClient:
        return http.AsyncClient(proxy=self.proxy, timeout=self.timeout)

    def _prepare_graphql_client(self, client: http.AsyncClient) -> None:
        # Set the API defaults only after navigation; keep the server's CSRF cookie.
        existing_cookies = {cookie.name for cookie in client.cookies.jar}
        for name, value in (self.DEFAULT_COOKIES | self.cookie).items():
            if name not in existing_cookies:
                client.cookies.set(name, value)
        client.headers.update({
            "Accept": "*/*",
            "Accept-Encoding": "gzip, deflate",
            "Accept-Language": "en-US,en;q=0.8",
            "Content-Type": "application/x-www-form-urlencoded",
            "Referer": "https://www.instagram.com/",
            "User-Agent": self.user_agent,
            "authority": "www.instagram.com",
            "scheme": "https",
        })


__all__ = [
    "InstagramAPI",
    "InstagramAPIError",
    "InstagramMediaType",
    "InstagramPost",
    "InstagramSidecarNode",
]
