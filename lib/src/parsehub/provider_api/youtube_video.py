"""YouTube 视频 / 音乐解析 —— **自研, 不走 yt-dlp**。

背景
----
YouTube 的反爬本质是 **IP 判定**: 同一条 ``/youtubei/v1/player`` 请求, 从被标记的
出口发出去会被 ``LOGIN_REQUIRED`` / ``UNPLAYABLE`` 挡掉, 换一个干净出口就正常。
一旦出口没问题, 只要用一个**返回明文 ``url`` 的 innertube client** 请求 player API,
``streamingData.formats`` / ``adaptiveFormats`` 里每一项都带**可直接下载的明文直链**
(``https://…googlevideo.com/videoplayback?…``) —— 不需要 signature / nsig 解密,
也不需要 JS 解释器 (那是网页版 client 才要的东西)。

**client 的选择判据是"既要给明文 url, 又不要 PO token"** —— 两条都要满足, 缺一条就废:

| client | 带明文 url 的流 | 直链实测 |
| --- | --- | --- |
| ``ANDROID`` | 30 条里**只有 1 条** (itag=18, 360p) | ✅ 206 |
| ``ANDROID_VR`` | 27 条全部 | ❌ 403 (`GVS_PO_TOKEN_POLICY: required=True`) |
| ``VISIONOS`` | 27 条全部 (含 1080p avc1 / 2160p) | ✅ 206 / 830KB/s |

所以只用 ``VISIONOS`` (见 ``CLIENTS`` 的说明, 别把 ``ANDROID_VR`` 加回来当兜底)。
**选流策略**见 ``select_streams``: 默认取 ≤1080p 的最高画质 (同分辨率优先 H.264, 便于
mux 成 mp4), 音视频分离时由解析器层用 ffmpeg ``-c copy`` 合并
(见 ``parsers/parser/youtube.py``)。

本模块是"播放器逻辑"的归口: 纯函数 (吃 player JSON) + 唯一网络入口 (走 ``utils.http``)。
**不要**把它塞进 ``provider_api/youtube.py`` (那里是帖子/封面, 与播放器无关)。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from loguru import logger

from ..utils import http
from ..utils import nsig as nsig_mod
from ..utils.helpers import to_datetime, to_int

logger = logger.bind(name="YoutubeVideo")

# ── innertube client 常量 ──────────────────────────────────────────────────
#
# **这些版本号会过期**: YouTube 会周期性收紧老 client (要求更高 clientVersion、
# 换 deviceModel, 或干脆停止返回明文 url)。一旦解析集体失败, 第一件事就是照上游
# yt-dlp 的 ``INNERTUBE_CLIENTS`` 更新这里的字段:
#   https://github.com/yt-dlp/yt-dlp/blob/master/yt_dlp/extractor/youtube/_base.py
# 常量集中在这一处, 更新时只改这里 —— 不要把版本号散落到函数体里。
#
# ``_user_agent`` / ``_x_client_name`` 是带下划线的**私有**键, 不会进 innertube
# ``context.client`` (见 ``_client_context``)。``X-Youtube-Client-Name`` 的数值来自
# 上游 ``INNERTUBE_CLIENTS`` 的 client_id。

VISIONOS: dict[str, Any] = {
    "clientName": "VISIONOS",
    "clientVersion": "1.02",
    "deviceMake": "Apple",
    "deviceModel": "RealityDevice17,1",
    "osName": "visionOS",
    "osVersion": "26.5.23O471",
    "hl": "en",
    "gl": "US",
    "_user_agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/26.0 Safari/605.1.15"
    ),
    "_x_client_name": "101",
}

_WEB_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
"""网页版 UA —— ★ **单一真源**，且必须与 ``http.IMPERSONATE``（curl_cffi 的 ``chrome150``
预设）一致：curl_cffi 会把 TLS 指纹伪装成 **Chrome 150（macOS）**，UA 若写成别的
版本/平台（曾经是 Windows Chrome/146），UA 与 TLS 指纹就对不上 —— 反爬可以直接
拿这两个字段交叉验证。

取值方法：``impersonate=chrome150`` 时 curl_cffi 实际发出的 UA，实测回显：
``https://httpbin.org/user-agent`` → 上面这一串。

⚠️ 改这里要同时改另外两处（三处必须逐字相同；有测试 ``test_youtube_ua_consistency.py`` 钉住）:
  - ``scripts/yt-cookie/refresh_cookie.py`` 的 ``UA``（无头浏览器）
  - ``tools/yt-sabr/sabr.mjs`` 的 ``DEFAULT_UA``（bun 的 fetch）
"""

#: 按尝试顺序排列 (首选在前)。``fetch_video`` 依次尝试, 全失败才抛错。
#:
#: **只留 VISIONOS**（2026-10-08 实测定案）:
#:
#: | client | 带明文 url 的流 | 直链能否下载 |
#: | --- | --- | --- |
#: | ``ANDROID`` | 30 条里**只有 1 条**（itag=18, 640x360）| ✅ 206 |
#: | ``ANDROID_VR`` | 27 条全部 | ❌ **403** |
#: | ``VISIONOS`` | 27 条全部（含 1080p avc1 / 2160p）| ✅ 206 |
#:
#: - ``ANDROID`` 能下但**只有 360p** —— 其余 29 条既没有 ``url`` 也没有 ``cipher`` 字段,
#:   自研路径根本拿不到, 想要高清只能靠别的 client。
#: - ``ANDROID_VR`` 的 url 看着齐, 实际**必然 403**: 上游 ``INNERTUBE_CLIENTS`` 里
#:   ``android_vr`` 的 ``GVS_PO_TOKEN_POLICY`` 是 ``required=True``（要 PO token）,
#:   而 ``visionos`` 是 ``required=False``。**别再加回它当兜底** —— 它只会掩盖真问题。
#: - 所以这一类 client 的选择判据是: **既要给明文 url, 又不要 PO token**。两者都满足的
#:   目前只有 ``VISIONOS``。
CLIENTS: tuple[dict[str, Any], ...] = (VISIONOS,)

PLAYER_URL = "https://www.youtube.com/youtubei/v1/player"
"""innertube player 接口 (两种 client 共用)。"""

WATCH_URL = "https://www.youtube.com/watch?v={video_id}"
"""watch 页 —— **取流的正路**。

**别用 POST ``/youtubei/v1/player`` 取流**（2026-10-15 实测定案）：同一条视频、同一出口、
同一 cookie，``POST player`` 一律 ``LOGIN_REQUIRED``，而 ``GET watch`` 能拿到 31 条明文流。
浏览器本身也**从不** POST player —— 它只 GET watch 页，服务端把
``ytInitialPlayerResponse`` 内嵌在 HTML 里（CDP 抓包 0 个 player 请求即证据）。

一次 GET 同时拿到 **流 + 元数据**（``microformat``: publishDate/likeCount/viewCount/
ownerProfileUrl），所以不再需要单独的 WEB player 请求 —— 反爬链路从 2 请求降到 1。
"""

#: 取流用的浏览器 UA（与 ``_WEB_USER_AGENT`` 同一族）。**必须像浏览器** ——
#: 用非浏览器 UA 请求 watch 页会直接 ``LOGIN_REQUIRED``。
_WATCH_USER_AGENT = _WEB_USER_AGENT

DEFAULT_MAX_HEIGHT = 1080
"""默认画质上限。

1080p 是 H.264 (``avc1``) 在 YouTube 上的**最高档** —— 再往上只有 AV1 / VP9,
体积大、mux 进 mp4 的通用性也差, 而在 Telegram 里 1080p 已经够看。想要 4K 就把
``select_streams(max_height=0)`` 放开 (0 = 不设上限)。
"""


class YoutubeVideoError(RuntimeError):
    """player API 请求失败, 或响应里没有可用的流 (playabilityStatus 非 OK)。"""


class YoutubePlayabilityError(YoutubeVideoError):
    def __init__(self, diagnostic: str, reason: str, *, explicit_restriction: bool = False):
        super().__init__(diagnostic)
        self.reason = reason
        self.explicit_restriction = explicit_restriction


# ── 数据结构 ──────────────────────────────────────────────────────────────

_VIDEO_CODECS = ("avc1", "avc3", "av01", "vp9", "vp8", "hev1", "hvc1", "dvh1")
_AUDIO_CODECS = ("mp4a", "opus", "vorbis", "aac", "ec-3", "ac-3")
_CODECS_RE = re.compile(r'codecs="([^"]+)"')


@dataclass(frozen=True, slots=True)
class Stream:
    """player 响应里的一条流 (已确认带明文 ``url``)。"""

    itag: int
    url: str
    mime_type: str
    codec: str = ""
    bitrate: int = 0
    width: int = 0
    height: int = 0
    fps: int = 0
    content_length: int = 0
    quality_label: str = ""
    has_video: bool = False
    has_audio: bool = False

    @property
    def is_muxed(self) -> bool:
        """音视频合一 (``formats`` 里的 itag=18 那种) —— 单文件即可下载。"""
        return self.has_video and self.has_audio


@dataclass(slots=True)
class VideoMetadata:
    """与流无关的视频元数据（来自 ``microformat.playerMicroformatRenderer``）。"""

    published_at: datetime | None = None
    like_count: int | None = None
    author_handle: str = ""
    author_url: str = ""


def parse_microformat(data: Any) -> VideoMetadata:
    """``microformat.playerMicroformatRenderer`` → ``VideoMetadata``（纯函数）。

    - ``publishDate`` 是 ISO 带偏移（``2026-10-08T02:00:03-07:00``），交给 ``to_datetime``；
    - ``likeCount`` 是**字符串**（``"368"``），走 ``to_int``；
    - ``ownerProfileUrl`` 是 ``http://www.youtube.com/@handle``（**注意是 http**，要换 https）。
    取不到一律留空，**不抛错**（老响应形态 / 元数据缺失都不能影响取流）。
    """
    if not isinstance(data, dict):
        return VideoMetadata()
    renderer = data.get("microformat")
    if not isinstance(renderer, dict):
        return VideoMetadata()
    info = renderer.get("playerMicroformatRenderer")
    if not isinstance(info, dict):
        return VideoMetadata()

    handle = ""
    owner_url = str(info.get("ownerProfileUrl") or "")
    if owner_url:
        # http://www.youtube.com/@handle → https + 只留 @handle
        tail = owner_url.split("youtube.com/", 1)[-1].strip("/")
        if tail.startswith("@"):
            handle = tail[1:]

    return VideoMetadata(
        published_at=to_datetime(info.get("publishDate") or info.get("uploadDate")),
        like_count=to_int(info.get("likeCount")),
        author_handle=handle,
        author_url=owner_url.replace("http://", "https://", 1) if owner_url else "",
    )


@dataclass(slots=True)
class YoutubeVideo:
    """一条视频的解析结果 (元数据 + 全部可用流)。"""

    video_id: str
    title: str = ""
    description: str = ""
    author_name: str = ""
    channel_id: str = ""
    thumbnail: str = ""
    duration: int = 0
    view_count: int | None = None
    user_agent: str = ""
    """请求 player 所用 client 的 User-Agent —— 下载直链时一并带上。"""
    metadata: VideoMetadata = field(default_factory=VideoMetadata)
    """视频元数据（发布时间/点赞/上传者）。由 ``fetch_video`` 从 WEB client 的
    ``microformat`` 填入 —— 取流的 client 从不返回它，见 ``MICROFORMAT_CLIENT``。"""
    streams: list[Stream] = field(default_factory=list)
    sabr: SabrSource | None = None
    """SABR 素材（``serverAbrStreamingUrl`` 等）。**高清流没有明文 url 时**由
    ``fetch_video`` 填入 —— 取流 / 下载改走 ``provider_api/youtube_sabr.py`` 的
    bun 工具（LuanRT/googlevideo）。为 ``None`` 表示本视频用明文流即可。"""
    is_live: bool = False
    """是否**正在直播**（``videoDetails.isLive`` / ``liveStreamingDetails.isLiveNow``）。

    直播的流没有 ``contentLength`` / ``approxDurationMs``，SABR 拿不到时长就按
    ``Infinity`` 跑长连接，而直播的服务端**永不结束** —— 会一直挂着直到流水线
    超时（用户报「卡在下载中」）。所以解析阶段就要识别并明确拒绝下载。"""
    source_description: str | None = None

    @property
    def author_url(self) -> str:
        """作者主页。

        只有 ``videoDetails.channelId`` 可用 —— 拼 ``/channel/<id>`` 是**平台自己
        的规范地址** (一定能打开), 而 handle 不在 player 响应里, 拼不了
        (``/@{channel_id}`` 打不开, 上游 yt-dlp 也是这么说的)。
        """
        return f"https://www.youtube.com/channel/{self.channel_id}" if self.channel_id else ""


@dataclass(frozen=True, slots=True)
class SelectedStreams:
    """选流结果。

    ``audio_url`` 为 ``None`` 表示单文件 (音视频合一) —— 用项目下载器直接下次即可;
    非 ``None`` 表示音视频分离, 需要分别下载后用 ffmpeg 合并。
    """

    video_url: str
    audio_url: str | None
    width: int
    height: int
    duration: int
    ext: str = "mp4"


DEFAULT_SABR_CODEC_PRIORITY: tuple[str, ...] = ("av1", "vp9", "avc")
"""SABR 默认编码优先级（用户 2026-10-16 定案：**设为默认**）。

AV1 优先（同画质体积约为 AVC 的 47%，且是 YouTube 新视频的主推编码），
其次 VP9（webm，兼容性好），最后 AVC（最通用但体积翻倍）。

代价（用户已知悉）: AV1 在很老的设备/客户端上可能解不了 —— 需要时可用
``SabrSource.codec_priority=("avc",)`` 单独把它降级。
"""


@dataclass(frozen=True, slots=True)
class SabrSource:
    """SABR 取流素材（``provider_api/youtube_sabr.py`` 的输入）。

    出现它意味着**本条视频的高清流没有明文直链** —— ``adaptiveFormats`` 全部无
    ``url``, 只有 ``serverAbrStreamingUrl``（SABR / Onesie 长连接）。旧实现据此只能
    退回 360p 合一档；现在改由 bun + LuanRT/googlevideo 直接拉高清。

    ``needs_nsig`` 表示 ``abr_url`` 仍不能用于下载，但视频元数据仍可用。
    """

    abr_url: str
    ustreamer_config: str
    adaptive_formats: tuple[dict, ...]
    video_quality: str = "1080p"
    codec_priority: tuple[str, ...] = DEFAULT_SABR_CODEC_PRIORITY
    """编码优先级 —— 默认 ``("av1","vp9","avc")``（见 ``DEFAULT_SABR_CODEC_PRIORITY``）。

    按序取第一个素材里存在的编码；选中的编码同时决定音频与输出容器：
    vp9→webm/opus, av1 或 avc→mp4/aac。
    """
    video_itag: int = 0
    """显式指定视频 itag（0 = 不用）。优先级高于 ``codec_priority``。"""
    audio_itag: int = 0
    """显式指定音频 itag（0 = 不用）。优先级高于 ``codec_priority``。"""
    needs_nsig: bool = False


# ── 纯函数: player JSON -> 结构化 ─────────────────────────────────────────

def video_id_from_url(url: str) -> str:
    """从链接里取 11 位视频 ID；取不到返回空串。"""
    from .youtube import VIDEO_ID_RE  # 复用既有正则, 不重复维护

    match = VIDEO_ID_RE.search(url or "")
    return match.group(1) if match else ""


def _stream_codecs(mime_type: str) -> list[str]:
    """``video/mp4; codecs="avc1.640028, mp4a.40.2"`` -> ``["avc1", "mp4a"]``。"""
    codecs: list[str] = []
    for block in _CODECS_RE.findall(mime_type):
        for token in block.split(","):
            name = token.strip().split(".")[0].lower()
            if name:
                codecs.append(name)
    return codecs


def _stream_from_raw(raw: Any) -> Stream | None:
    """一条 ``formats`` / ``adaptiveFormats`` 条目 -> ``Stream``；没有明文 url 则丢弃。"""
    if not isinstance(raw, dict):
        return None
    url = raw.get("url")
    if not url:
        return None
    mime_type = str(raw.get("mimeType") or "")
    codecs = _stream_codecs(mime_type)
    has_video = mime_type.startswith("video/") or any(codec in _VIDEO_CODECS for codec in codecs)
    has_audio = mime_type.startswith("audio/") or any(codec in _AUDIO_CODECS for codec in codecs)
    primary = next(
        (codec for codec in codecs if codec in _VIDEO_CODECS),
        next((codec for codec in codecs if codec in _AUDIO_CODECS), ""),
    )
    return Stream(
        itag=to_int(raw.get("itag")) or 0,
        url=str(url),
        mime_type=mime_type,
        codec=primary,
        bitrate=to_int(raw.get("bitrate")) or 0,
        width=to_int(raw.get("width")) or 0,
        height=to_int(raw.get("height")) or 0,
        fps=to_int(raw.get("fps")) or 0,
        content_length=to_int(raw.get("contentLength")) or 0,
        quality_label=str(raw.get("qualityLabel") or ""),
        has_video=has_video,
        has_audio=has_audio,
    )


_UNPLAYABLE_NOTICE = "YouTube 当前无法播放此视频。"


def _playability_error(data: dict[str, Any]) -> YoutubePlayabilityError | None:
    """Keep the provider diagnostics separate from a verified playback reason."""
    status = data.get("playabilityStatus") or {}
    code = str(status.get("status") or "")
    if code in ("", "OK"):
        return None
    screen = status.get("errorScreen")
    renderer = screen.get("playerErrorMessageRenderer") if isinstance(screen, dict) else None
    if not isinstance(renderer, dict):
        renderer = {}

    def text(value: Any) -> str:
        if isinstance(value, str):
            return value
        if not isinstance(value, dict):
            return ""
        plain = value.get("simpleText")
        if isinstance(plain, str) and plain:
            return plain
        runs = value.get("runs")
        if not isinstance(runs, list):
            return ""
        return "".join(run["text"] for run in runs if isinstance(run, dict) and isinstance(run.get("text"), str))

    detail = text(status.get("reason"))
    heading = text(renderer.get("reason"))
    primary_reason = detail or heading
    diagnostic = f"{code}: {primary_reason}" if primary_reason else code

    if code == "LIVE_STREAM_OFFLINE":
        if re.fullmatch(r"Premieres in [0-9]{1,4} (?:day|hour|minute|second)s?", primary_reason):
            return YoutubePlayabilityError(diagnostic, f"YouTube · {primary_reason}")
        return YoutubePlayabilityError(diagnostic, "此 YouTube 直播当前未开播。")

    reasons = {
        re.split(r"\.\s|。", " ".join(part.casefold().split()), maxsplit=1)[0].rstrip(".!！")
        for part in (detail, heading, text(renderer.get("subreason")))
    }
    private_reasons = {
        "this video is private", "this is a private video", "private video", "这是私享视频", "这是私人视频", "這是私人影片",
    }
    if reasons & private_reasons:
        return YoutubePlayabilityError(diagnostic, "这是 YouTube 私享视频，当前账号没有观看权限。", explicit_restriction=True)
    age_reasons = {"sign in to confirm your age", "this video is age-restricted"}
    if code == "AGE_CHECK_REQUIRED" or reasons & age_reasons:
        return YoutubePlayabilityError(diagnostic, "此 YouTube 视频有年龄限制。", explicit_restriction=True)
    if code == "LOGIN_REQUIRED":
        return YoutubePlayabilityError(diagnostic, "YouTube 要求登录后才能观看此视频。")
    return YoutubePlayabilityError(diagnostic, _UNPLAYABLE_NOTICE)


def apply_solved_n(urls: list[str], solved: dict[str, str]) -> dict[str, str]:
    """把解出的 ``n`` 写回 URL，返回 ``{原 url: 新 url}``（纯函数，便于离线测试）。

    只替换 URL 里 ``n=`` 的**值**，其余参数一字不动 —— 实测**任何其它参数的顺序/取值
    都不能改**（``sig`` 覆盖了 ``sparams`` 列出的那组参数，改一个就 403）。

    解不出（或结果相同）的项**不放进返回值** —— 调用方据此保持原 URL，
    行为与"没有 n 解算"完全一致（不劣化）。
    """
    out: dict[str, str] = {}
    for url in urls:
        raw = _param_value(url, "n")
        solved_value = solved.get(raw) if raw else None
        if not raw or not solved_value or solved_value == raw:
            continue
        head, sep, query = url.partition("?")
        if not sep:
            continue
        parts = []
        for kv in query.split("&"):
            key, eq, value = kv.partition("=")
            parts.append(f"{key}={solved_value}" if eq and key == "n" else kv)
        out[url] = head + sep + "&".join(parts)
    return out


def _param_value(url: str, key: str) -> str:
    """取 URL query 里某个参数的值（取不到返回空串）。"""
    _, sep, query = url.partition("?")
    if not sep:
        return ""
    for kv in query.split("&"):
        name, eq, value = kv.partition("=")
        if eq and name == key:
            return value
    return ""


def parse_player_response(data: dict[str, Any], *, video_id: str = "") -> YoutubeVideo:
    """把 innertube player 响应转成 ``YoutubeVideo``（纯函数, 便于离线测试）。

    :raises YoutubeVideoError: playabilityStatus 非 OK, 或缺 ``videoDetails`` /
        **既没有带明文 url 的流、也没有 SABR 素材** —— 不静默返回空结果。

    ⚠️ **无明文流但有 ``serverAbrStreamingUrl`` 是合法形态**（纯 SABR 视频,
    2026-10-17 ``_QCcVv1sBYM`` 实测: ``formats`` 1 条 + ``adaptiveFormats`` 26 条
    全部没有明文 url, 高清完全由 SABR 提供）。以前这里无条件要求明文流, 这类视频
    直接判失败并降级到 POST player（那条路反而 ``LOGIN_REQUIRED``）, 症状是"视频解析不了"。
    流列表允许为空 —— 由 ``select_streams`` 的 SABR 分支接手（它读 ``video.sabr``）。
    """
    if error := _playability_error(data):
        raise error

    details = data.get("videoDetails")
    if not isinstance(details, dict):
        raise YoutubeVideoError("player 响应缺少 videoDetails")

    streaming = data.get("streamingData") or {}
    raw_streams = list(streaming.get("formats") or []) + list(streaming.get("adaptiveFormats") or [])
    streams = [stream for raw in raw_streams if (stream := _stream_from_raw(raw)) is not None]
    if not streams and extract_sabr_source(data) is None:
        raise YoutubeVideoError("player 响应里没有带明文 url 的流")

    thumbnails = (details.get("thumbnail") or {}).get("thumbnails") or []
    thumbnail = ""
    if thumbnails:
        biggest = max(thumbnails, key=lambda t: int(t.get("width") or 0))
        thumbnail = str(biggest.get("url") or "")

    description = str(details.get("shortDescription") or "")
    return YoutubeVideo(
        video_id=str(details.get("videoId") or video_id),
        title=str(details.get("title") or "").strip(),
        description=description.strip(),
        source_description=description,
        author_name=str(details.get("author") or "").strip(),
        channel_id=str(details.get("channelId") or "").strip(),
        thumbnail=thumbnail,
        duration=to_int(details.get("lengthSeconds")) or 0,
        view_count=to_int(details.get("viewCount")),
        streams=streams,
        is_live=_is_live(data),
    )


def _is_live(data: dict[str, Any]) -> bool:
    """这条是不是**正在直播**（纯函数，只看 player 响应）。

    三个来源任一为真即算（实测这条只有一个命中，不同 client/版本给的字段不一样）：

    - ``videoDetails.isLive`` / ``isLiveContent``
    - ``microformat.playerMicroformatRenderer.liveBroadcastDetails.isLiveNow``
    - ``lengthSeconds == 0`` 且存在 ``liveStreamingDetails``（下播后转成普通录播，
      此时 lengthSeconds > 0，不算直播）
    """
    details = data.get("videoDetails") or {}
    if details.get("isLive") is True:
        return True
    if details.get("isLiveContent") is True and to_int(details.get("lengthSeconds")) in (0, None):
        return True
    renderer = (data.get("microformat") or {}).get("playerMicroformatRenderer") or {}
    if (renderer.get("liveBroadcastDetails") or {}).get("isLiveNow") is True:
        return True
    return bool(renderer.get("liveBroadcastDetails")) and to_int(details.get("lengthSeconds")) in (0, None)


def extract_sabr_source(data: dict[str, Any]) -> SabrSource | None:
    """从 player 响应里提取 SABR 素材；没有 ``serverAbrStreamingUrl`` 返回 ``None``（纯函数）。

    判据（2026-10-17 用户定案）: **只要响应带 ``serverAbrStreamingUrl`` 就用 SABR** ——
    不再看 ``adaptiveFormats`` 有没有明文 url。理由：

    - SABR 拿到的画质**不低于**明文流（明文自适应档封顶 720p；SABR 有 1080p av1/vp9），
      而明文直链的 ``n`` 是需要解算的坑（解不出就 403）—— 统一走 SABR 链路只有一条。
    - 有些新视频**完全没有明文流**（``_QCcVv1sBYM`` 实测: 27 条全部只有
      ``signatureCipher``/裸格式），旧判据（要求"无明文 url 才用 SABR"）让它们
      既拿不到 SABR、又走不了明文，直接解析失败。

    没有 ``serverAbrStreamingUrl`` 的响应（老视频 / 部分冷门视频）返回 ``None`` ——
    调用方自然退回明文流，这是**格式上没有 SABR 可选**时的唯一出路，不是主动降级。
    """
    streaming = data.get("streamingData")
    if not isinstance(streaming, dict):
        return None
    abr_url = streaming.get("serverAbrStreamingUrl")
    if not abr_url or not isinstance(abr_url, str):
        return None

    adaptive = streaming.get("adaptiveFormats") or []
    if not isinstance(adaptive, list) or not adaptive:
        return None

    ustreamer = (
        ((data.get("playerConfig") or {}).get("mediaCommonConfig") or {})
        .get("mediaUstreamerRequestConfig", {})
        .get("videoPlaybackUstreamerConfig")
    )
    if not ustreamer or not isinstance(ustreamer, str):
        return None

    return SabrSource(
        abr_url=abr_url,
        ustreamer_config=ustreamer,
        adaptive_formats=tuple(item for item in adaptive if isinstance(item, dict)),
        needs_nsig=bool(_param_value(abr_url, "n")),
    )


# ── 纯函数: 选流 ──────────────────────────────────────────────────────────

#: 同分辨率下优先 H.264 (avc1) —— mux 成 mp4 最通用; AV1/VP9 次之。
_VIDEO_RANK = {"avc1": 0, "avc3": 0, "av01": 1, "vp9": 2, "vp8": 3}
_VIDEO_RANK_DEFAULT = 9
#: 音频优先 AAC (mp4a), 与 mp4 容器最搭; opus 次之。
_AUDIO_RANK = {"mp4a": 0, "opus": 1}
_AUDIO_RANK_DEFAULT = 9


def _video_sort_key(stream: Stream) -> tuple:
    # 分辨率优先, 再看编码 (小值优先), 然后帧率 / 码率
    return (
        -stream.height,
        _VIDEO_RANK.get(stream.codec, _VIDEO_RANK_DEFAULT),
        -stream.fps,
        -stream.bitrate,
    )


def _audio_sort_key(stream: Stream) -> tuple:
    return (_AUDIO_RANK.get(stream.codec, _AUDIO_RANK_DEFAULT), -stream.bitrate)


def _ext_of(mime_type: str) -> str:
    if "webm" in mime_type:
        return "webm"
    return "mp4"


def _sabr_tier(item: dict) -> int:
    """从 ``qualityLabel`` 取画质档位（拿不到返回 0）。

    ⚠️ **不能用 ``height`` 判档位**（2026-11-14 实测）：竖屏视频里

    - ``1080x1920`` → label ``1080p``（真 1080p）
    - ``608x1080``  → label ``480p``，但 **height 也是 1080**

    ``height <= 1080`` 会把 1080x1920 排除掉、只留 608x1080 —— 用户拿到 608 宽的图。
    横屏视频 height 恰好等于档位值，所以这个 bug 只在竖屏（Shorts）暴露。

    用 ``qualityLabel`` 而不是 ``qualityOrdinal``：两者实测在最高档等价
    （都选中 1080x1920），label 更直观、与用户说的「1080p」是同一个词。
    608P 在 label 里同属 ``480p`` 档 —— 那是 YouTube 自己的档位命名。
    """
    match = re.match(r"(\d+)", str(item.get("qualityLabel") or ""))
    return int(match.group(1)) if match else 0


def _sabr_best_quality(sabr: SabrSource, max_height: int = DEFAULT_MAX_HEIGHT) -> tuple[int, int] | None:
    """SABR 素材里最高画质视频的 ``(width, height)``（纯函数）。

    只用于填充 ``SelectedStreams`` 的画质（文件名 / 渲染层用）—— 真正的选流由
    bun 工具内的 SabrStream 按 ``video_quality`` 做。

    档位判据用 ``qualityOrdinal``（竖屏才准），拿不到时退回 ``height``。
    """
    best: tuple[int, int] | None = None
    best_tier = -1
    for item in sabr.adaptive_formats:
        mime = str(item.get("mimeType") or "")
        if not mime.startswith("video/"):
            continue
        height = int(item.get("height") or 0)
        if height <= 0:
            continue
        tier = _sabr_tier(item) or height
        if max_height > 0 and tier > max_height:
            continue
        width = int(item.get("width") or 0)
        if tier > best_tier:
            best_tier = tier
            best = (width, height)
    return best


def select_streams(
    video: YoutubeVideo,
    *,
    max_height: int = DEFAULT_MAX_HEIGHT,
    allow_mux: bool = True,
) -> SelectedStreams:
    """挑一条可下载的流（纯函数）。

    策略:

    1. **SABR**（``video.sabr`` 非空）: 高清流没有明文直链, 由 bun 工具拉取高画质。
       这里只回报画质信息（从 SABR 素材的 ``adaptiveFormats`` 取最高视频档）,
       ``video_url`` 填空串 —— 调用方按 ``video.sabr`` 分派, **不读这个 url**。
    2. ``allow_mux`` 且存在分离的视频流与音频流 -> **最高画质**: ``≤max_height`` 里
       最高的一条 (同分辨率优先 H.264) + 最优音频 (优先 AAC), 交给上层 mux。
    3. 否则退回**音视频合一**的单文件流 (最高档)。
    4. 都没有 -> 抛 ``YoutubeVideoError``（不静默出无声/空结果）。

    :param max_height: 画质上限, ``0`` 表示不设上限。
    :param allow_mux: 环境能否 mux (有 ffmpeg 才为 True)。False 时只用合一单文件,
        若又没有合一档则明确报错 —— 绝不输出无声视频。
    """
    if video.sabr is not None:
        quality = _sabr_best_quality(video.sabr, max_height)
        width, height = quality if quality else (0, 0)
        return SelectedStreams(
            video_url="",
            audio_url=None,
            width=width,
            height=height,
            duration=video.duration,
            ext="mp4",
        )

    video_streams = [s for s in video.streams if s.has_video and not s.has_audio and s.height > 0]
    audio_streams = [s for s in video.streams if s.has_audio and not s.has_video]
    muxed_streams = [s for s in video.streams if s.is_muxed]

    if max_height > 0:
        capped = [s for s in video_streams if s.height <= max_height]
        if capped:
            video_streams = capped

    if allow_mux and video_streams and audio_streams:
        best_video = min(video_streams, key=_video_sort_key)
        best_audio = min(audio_streams, key=_audio_sort_key)
        return SelectedStreams(
            video_url=best_video.url,
            audio_url=best_audio.url,
            width=best_video.width,
            height=best_video.height,
            duration=video.duration,
            ext=_ext_of(best_video.mime_type),
        )

    if muxed_streams:
        best = min(muxed_streams, key=_video_sort_key)
        return SelectedStreams(
            video_url=best.url,
            audio_url=None,
            width=best.width,
            height=best.height,
            duration=video.duration,
            ext=_ext_of(best.mime_type),
        )

    if video_streams and audio_streams:
        raise YoutubeVideoError("需要 ffmpeg 合并音视频, 但当前环境没有 ffmpeg")
    raise YoutubeVideoError("响应里没有可下载的流")


# ── 唯一网络入口 ──────────────────────────────────────────────────────────

GUIDE_URL = "https://www.youtube.com/youtubei/v1/guide?prettyPrint=false"
"""取 ``visitorData`` 的轻量 innertube 接口 (导航数据)。

⚠️ **不要改成抓 ``/watch`` 页 HTML** —— 实测该页面会返回 **HTTP 429**(连打几次就限流),
一失败就退化成 ``LOGIN_REQUIRED``; guide 稳定得多, 且不需要身份、不会被 bot 检查拦。
"""

_WEB_VERSION = "2.20260708.00.00"
"""guide 请求用的网页版 clientVersion (与 yt-dlp 的 ``web`` 一致)。"""

_VISITOR_TTL = 3600.0
"""``visitorData`` 的缓存时长 (秒)。"""

_visitor_cache: dict[str, Any] = {"value": "", "expires_at": 0.0}
"""进程内缓存的 ``visitorData``。

它是**访客身份** (不是视频级凭证) ⇒ 可跨视频复用: 实测同一个 visitor 连用 3 条视频
全部 ``OK``。缓存能省掉每个视频一次额外请求 (也少一次被限流的机会)。
"""


def visitor_data_from_response(data: Any) -> str:
    """从 innertube 响应的 ``responseContext.visitorData`` 取访客标识 (纯函数)。

    取不到返回空串 —— 调用方据此走"不带 visitor"的降级路径, 不抛错。
    """
    if not isinstance(data, dict):
        return ""
    context = data.get("responseContext")
    if not isinstance(context, dict):
        return ""
    value = context.get("visitorData")
    return value if isinstance(value, str) else ""


async def _fetch_visitor_data(*, proxy: str | http.Proxy | None, cookie: dict[str, str] | None) -> str:
    """请求 guide 接口取 ``visitorData``; 任何失败都返回空串 (由调用方降级)。

    只在 ``_fetch_web_metadata`` 拿不到 visitor 时兜底用 —— 正常路径下 visitor 由
    ``_fetch_web_metadata`` 的 WEB player 响应顺手带回（**不额外发请求**）。
    """
    body = {
        "context": {
            "client": {
                "clientName": "WEB",
                "clientVersion": _WEB_VERSION,
                "hl": "en",
                "gl": "US",
            }
        }
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": _WEB_USER_AGENT,
        "Origin": "https://www.youtube.com",
        "X-Youtube-Client-Name": "1",
        "X-Youtube-Client-Version": _WEB_VERSION,
    }
    try:
        async with http.AsyncClient(proxy=proxy, cookies=cookie, timeout=30) as client:
            response = await client.post(GUIDE_URL, data=json.dumps(body).encode(), headers=headers)
        if response.status_code != 200:
            return ""
        return visitor_data_from_response(response.json())
    except Exception:  # noqa: BLE001 - 网络/JSON 异常都并入降级路径
        return ""


async def _get_visitor_data(*, proxy: str | http.Proxy | None, cookie: dict[str, str] | None) -> str:
    """带缓存的 ``visitorData`` 取用: 命中缓存直接返回, 否则请求一次并按 TTL 存起来。"""
    now = time.monotonic()
    cached = str(_visitor_cache["value"])
    if cached and now < float(_visitor_cache["expires_at"]):
        return cached

    value = await _fetch_visitor_data(proxy=proxy, cookie=cookie)
    if value:
        _visitor_cache["value"] = value
        _visitor_cache["expires_at"] = now + _VISITOR_TTL
        return value
    # 本次没取到: 若手上有过期值, 宁可用旧的也比空着强
    return cached


def _reset_visitor_cache() -> None:
    """清空 visitorData 缓存 (测试用)。"""
    _visitor_cache["value"] = ""
    _visitor_cache["expires_at"] = 0.0


def _client_context(spec: dict[str, Any]) -> dict[str, Any]:
    """去掉私有键 (``_`` 开头), 只留 innertube ``context.client`` 认得的字段。"""
    return {key: value for key, value in spec.items() if not key.startswith("_")}


# ── 视频元数据（发布时间 / 点赞 / 上传者）─────────────────────────────────
#
# ⚠️ **主路已经不用它了**（2026-10-15）：``fetch_video`` 现在 GET watch 页，
# 一次就同时拿到 ``streamingData`` **和** ``microformat`` —— 稳态只发 1 次请求，
# 下面这个 client 只在 watch 页失败时作**兜底**。
#
# 兜底为什么还需要它：**没有任何 innertube client 能一次同时给「明文流」和
# ``microformat``**（25 个 client + player/next 两个接口 + JSON/protobuf 两种格式
# + 8 个内置 key + 两个域名都试过）：
#
# | 能出明流的 client | ``microformat``（发布时间） |
# | --- | --- |
# | ``VISIONOS`` / ``ANDROID`` / ``ANDROID_VR`` / ``IOS`` | **无**（连键都不存在；3.8MB 的
# |   next protobuf 逐字节搜发布日期戳, 0 命中）|
# | ``WEB`` / ``MWEB``（带不带 PO token 都一样）| **有**（``publishDate`` / ``dateText``）|
#
# ⇒ 兜底路径仍是两个 client 分工：``VISIONOS`` 取流、``WEB`` 取元数据（并顺手带回
# visitorData，省掉原先单独那一发 guide）。这条路径的请求数是 2，**只有主路失败才会走**。

MICROFORMAT_CLIENT: dict[str, Any] = {
    "clientName": "WEB",
    "clientVersion": "2.20260708.00.00",
    "hl": "en",
    "gl": "US",
    "timeZone": "UTC",
    "utcOffsetMinutes": 0,
    "_user_agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/146.0.0.0 Safari/605.1.15"
    ),
    "_x_client_name": "1",
}
"""取 ``microformat``（发布时间/点赞/上传者）用的 client。

网页版即使播放被拦（``playabilityStatus`` 非 OK）**仍照常返回 ``microformat``** ——
我们要的只是元数据，所以这个"播放不可用"不影响用途。
"""


def _extract_player_response(html_text: str) -> dict[str, Any]:
    """从 watch 页 HTML 里取出内嵌的 ``ytInitialPlayerResponse``（纯函数）。

    不用正则硬啃 JSON —— 定位 ``ytInitialPlayerResponse = `` 后用**平衡括号 + 字符串
    状态机**截出完整对象（与 ``provider_api/youtube.py`` 读 ``ytInitialData`` 同一手法）。

    页面改版 / 字段缺失 ⇒ 返回 ``{}``，由调用方报错（**不抛**，保持纯函数）。
    """
    for marker in ("ytInitialPlayerResponse = ", "ytInitialPlayerResponse="):
        start = html_text.find(marker)
        if start == -1:
            continue
        start = html_text.find("{", start)
        if start == -1:
            continue
        depth, in_string, escaped = 0, False, False
        for index in range(start, len(html_text)):
            char = html_text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    try:
                        data = json.loads(html_text[start : index + 1])
                    except ValueError:
                        return {}
                    return data if isinstance(data, dict) else {}
    return {}


async def _fetch_watch_page(
    video_id: str,
    *,
    proxy: str | None,
    cookie: dict[str, str] | None,
) -> tuple[dict[str, Any], str]:
    """GET watch 页并取出内嵌 playerResponse。

    返回 ``(playerResponse, 原始 html)``；HTTP 非 200 或取不到内嵌响应都抛
    ``YoutubeVideoError``（调用方据此换下一手）。

    ``Accept-Language`` 与 UA 必须像真浏览器：实测非浏览器 UA 会被判 ``LOGIN_REQUIRED``。
    """
    headers = {
        "User-Agent": _WATCH_USER_AGENT,
        "Accept-Language": "en-US,en;q=0.9",
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,*/*;q=0.8"
        ),
    }
    url = WATCH_URL.format(video_id=video_id)
    async with http.AsyncClient(proxy=proxy, cookies=cookie, timeout=30) as client:
        response = await client.get(url, headers=headers)
    if response.status_code != 200:
        raise YoutubeVideoError(f"watch 页返回 HTTP {response.status_code}")
    data = _extract_player_response(response.text)
    if not data:
        raise YoutubeVideoError("watch 页里没有 ytInitialPlayerResponse")
    return data, response.text


async def _request_player(
    video_id: str,
    spec: dict[str, Any],
    *,
    proxy: str | None,
    cookie: dict[str, str] | None,
    visitor: str = "",
) -> dict[str, Any]:
    """请求 player API 并返回原始 JSON。

    ``visitor`` 必须带上 —— **实测缺它就会 ``LOGIN_REQUIRED``**（同一视频、同一出口、
    同一 client, 只加 ``X-Goog-Visitor-Id`` 就从"要登录"变成 23 条明文流 / 1080p）。
    同时写进 ``context.client.visitorData``（与 yt-dlp 的做法对齐, 有些 client 会读它）。
    """
    client = _client_context(spec)
    if visitor:
        client["visitorData"] = visitor
    body = {
        "context": {"client": client},
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": spec["_user_agent"],
        "X-Youtube-Client-Name": spec["_x_client_name"],
        "X-Youtube-Client-Version": spec["clientVersion"],
        "Accept-Language": "en-US,en;q=0.9",
    }
    if visitor:
        headers["X-Goog-Visitor-Id"] = visitor
    async with http.AsyncClient(proxy=proxy, cookies=cookie, timeout=30) as client_obj:
        response = await client_obj.post(PLAYER_URL, data=json.dumps(body).encode(), headers=headers)
    if response.status_code != 200:
        raise YoutubeVideoError(f"player API 返回 HTTP {response.status_code}")
    try:
        return response.json()
    except ValueError as exc:
        raise YoutubeVideoError("player API 返回的不是 JSON") from exc


async def _fetch_web_metadata(
    video_id: str, *, proxy: str | http.Proxy | None, cookie: dict[str, str] | None
) -> tuple[VideoMetadata, str]:
    """一次 WEB player 请求, 同时取回 **视频元数据** 与 **visitorData**。

    返回 ``(metadata, visitor)``；任何失败都返回空值（由调用方走兜底/降级）。

    ⚠️ **这次请求就是原来 ``guide`` 的位置** —— 请求数不变（仍是 2: 本函数 + VISIONOS 取流），
    只是把「只带回 visitor 的 guide」换成「顺带带回发布时间/点赞/上传者 的 WEB player」。
    """
    body = {
        "context": {"client": _client_context(MICROFORMAT_CLIENT)},
        "videoId": video_id,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": MICROFORMAT_CLIENT["_user_agent"],
        "X-Youtube-Client-Name": MICROFORMAT_CLIENT["_x_client_name"],
        "X-Youtube-Client-Version": MICROFORMAT_CLIENT["clientVersion"],
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with http.AsyncClient(proxy=proxy, cookies=cookie, timeout=30) as client:
            response = await client.post(PLAYER_URL, data=json.dumps(body).encode(), headers=headers)
        if response.status_code != 200:
            return VideoMetadata(), ""
        data = response.json()
    except Exception:  # noqa: BLE001 - 网络/JSON 异常都走降级
        return VideoMetadata(), ""

    return parse_microformat(data), visitor_data_from_response(data)


async def fetch_video(
    video_id: str,
    *,
    proxy: str | None = None,
    cookie: dict[str, str] | None = None,
) -> YoutubeVideo:
    """取一条视频的流与元数据（**主路 = GET watch 页**）。

    链路（2026-10-15 实测定案；反爬只认这两件事）:

    1. **GET ``watch?v=<id>``**，从 HTML 内嵌的 ``ytInitialPlayerResponse`` 里拿
       ``streamingData``（31 条明文流）**和** ``microformat``（发布时间/点赞/上传者）。
       浏览器就是这么干的 —— 它**从不** POST player。
    2. 内嵌响应拿不到流时，降级到 ``POST /youtubei/v1/player``（``CLIENTS``，VISIONOS），
       这条老路对**部分**视频仍有效，留着当兜底。

    **必需条件只有两个**（受控对照实测）: ①浏览器 UA ②登录 cookie。
    出口 IP 无关 —— 直连(IPv6)与代理(住宅/机房)表现一致。
    cookie 缺失时 watch 页同样 ``LOGIN_REQUIRED``（两条路一起挂）。

    请求数: 稳态 **1 次**（watch 页）。旧实现是 2 次（WEB player 取元数据 + VISIONOS 取流）。
    """
    if not video_id:
        raise YoutubeVideoError("缺少视频 ID")

    # ── 主路: GET watch 页（一次拿全流 + 元数据）─────────────────────────
    watch_error = ""
    watch_reason = ""
    try:
        data, html = await _fetch_watch_page(video_id, proxy=proxy, cookie=cookie)
        video = parse_player_response(data, video_id=video_id)
    except YoutubeVideoError as exc:
        watch_error = str(exc)
        if isinstance(exc, YoutubePlayabilityError):
            watch_reason = exc.reason
    except Exception as exc:  # noqa: BLE001 - 网络异常同样降级
        watch_error = f"{type(exc).__name__}: {exc}"
    else:
        video.user_agent = _WATCH_USER_AGENT
        # 元数据与流来自**同一份响应** —— 不再另发请求，也不用 visitor
        video.metadata = parse_microformat(data)
        await _prepare_stream_urls(video, data, html=html, proxy=proxy)
        return video

    # ── 兜底: POST player（老路，保留给 watch 页拿不到流的视频）──────────
    metadata, visitor = await _fetch_web_metadata(video_id, proxy=proxy, cookie=cookie)
    if not visitor:
        visitor = await _get_visitor_data(proxy=proxy, cookie=cookie)

    errors: list[str] = [f"watch 页: {watch_error}"]
    explicit_fallback_reason = ""
    for spec in CLIENTS:
        try:
            data = await _request_player(video_id, spec, proxy=proxy, cookie=cookie, visitor=visitor)
            video = parse_player_response(data, video_id=video_id)
        except YoutubeVideoError as exc:
            errors.append(f"{spec['clientName']}: {exc}")
            if not explicit_fallback_reason and isinstance(exc, YoutubePlayabilityError) and exc.explicit_restriction:
                explicit_fallback_reason = exc.reason
        except Exception as exc:  # noqa: BLE001 - 网络/解析异常都要并入原因列表
            errors.append(f"{spec['clientName']}: {exc}")
        else:
            video.user_agent = str(spec["_user_agent"])
            video.metadata = metadata
            await _prepare_stream_urls(video, data, proxy=proxy)
            return video

    diagnostic = "player API 解析失败: " + "; ".join(errors)
    # Only a definite, content-specific restriction can refine a generic watch error.
    reason = (explicit_fallback_reason or watch_reason) if watch_reason in ("", _UNPLAYABLE_NOTICE) else watch_reason
    if reason:
        raise YoutubePlayabilityError(diagnostic, reason)
    raise YoutubeVideoError(diagnostic)


async def _prepare_stream_urls(
    video: YoutubeVideo, data: dict[str, Any], *, proxy: str | None, html: str = "",
) -> None:
    """Keep the SABR material and its script URL tied to the same player response."""
    sabr = extract_sabr_source(data)
    mapping = await _apply_nsig(video, data, html=html, proxy=proxy, extra_urls=(sabr.abr_url,) if sabr else ())
    if sabr is None:
        return
    if resolved_url := mapping.get(sabr.abr_url):
        sabr = replace(sabr, abr_url=resolved_url, needs_nsig=False)
    video.sabr = sabr
    logger.info(f"本条视频高清流走 SABR（明文流 {len(video.streams)} 条）")


async def _apply_nsig(
    video: YoutubeVideo,
    data: dict[str, Any],
    *,
    html: str = "",
    proxy: str | None,
    extra_urls: tuple[str, ...] = (),
) -> dict[str, str]:
    """把 ``video.streams``（及 ``extra_urls``）里 URL 的 n 参数解成有效值（原地改写）。

    **为什么必须做**: 直链里的 ``n`` 是需 JS 变换的令牌 —— 原样请求会被 ``403``。
    实测同一条视频: n 原样 → 403；解过后 → 206 / 可下载。

    ``html`` 是 watch 页原文 —— **主路必须传**：内嵌的 playerResponse 里没有
    ``assets``，应使用页面给出的实际脚本 URL（包含播放器变体和语言路径）。

    ``extra_urls`` 是不在 ``streams`` 里、但同样需要解 n 的 URL（**SABR 的
    ``serverAbrStreamingUrl`` 就是**）。返回值是 ``{原 url: 解后 url}`` —— 调用方
    据此改写自己那份 URL（如 ``SabrSource.abr_url``）；解不出的项不在返回值里。

    降级策略（每一层失败都不抛）:
    - 没有 JS 运行时 / 拿不到播放器 JS / 求解器无输出 ⇒ **保持原 URL**（行为同改动前）
    - 只有``n`` 还留在 URL 上的流才参与（其它流无 n，无需处理）
    """
    if not nsig_mod.find_runtime():
        return {}
    targets = [s.url for s in video.streams if _param_value(s.url, "n")] + [
        url for url in extra_urls if _param_value(url, "n")
    ]
    if not targets:
        return {}

    player_url = nsig_mod.player_js_url_from_response(data, html)
    if not player_url:
        logger.debug("播放器响应未给出可用的 JS 地址，跳过 n-sig")
        return {}

    player_js = await nsig_mod.get_player_js(player_url, proxy=proxy)
    if not player_js:
        return {}

    raw_values = list({_param_value(u, "n") for u in targets})
    solved = nsig_mod.solve_n(player_js, raw_values)
    if not solved:
        return {}

    mapping = apply_solved_n(targets, solved)
    if not mapping:
        return {}

    # ``Stream`` 是 frozen dataclass ⇒ 用 ``replace`` 造新对象；``YoutubeVideo`` 不是
    # frozen，直接改 ``streams`` 字段即可。
    video.streams = [replace(s, url=mapping.get(s.url, s.url)) for s in video.streams]
    logger.debug(f"n-sig 已解: {len(mapping)}/{len(targets)} 条流")
    return mapping


__all__ = [
    "CLIENTS",
    "DEFAULT_MAX_HEIGHT",
    "DEFAULT_SABR_CODEC_PRIORITY",
    "GUIDE_URL",
    "MICROFORMAT_CLIENT",
    "PLAYER_URL",
    "VISIONOS",
    "SabrSource",
    "SelectedStreams",
    "Stream",
    "VideoMetadata",
    "YoutubeVideo",
    "YoutubeVideoError",
    "apply_solved_n",
    "extract_sabr_source",
    "fetch_video",
    "parse_microformat",
    "parse_player_response",
    "select_streams",
    "video_id_from_url",
    "visitor_data_from_response",
]
