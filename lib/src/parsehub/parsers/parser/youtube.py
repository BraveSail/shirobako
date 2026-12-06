"""YouTube 一个 parser 管两类链接：视频 / 音乐（自研取流）与社区帖子（页面数据）。

**视频 / 音乐自研, 不再依赖 yt-dlp**：GET ``watch?v=<id>`` 页面，从内嵌的
``ytInitialPlayerResponse`` 里拿**明文直链**（同时拿到 ``microformat`` 元数据），
再交给项目自研下载器（``utils/downloader.py``）。这条路就是浏览器走的路 ——
**别改成 POST ``/youtubei/v1/player``**：实测那条路对同一条视频一律 ``LOGIN_REQUIRED``,
而 watch 页给 31 条明文流（细节与受控对照见 ``provider_api/youtube_video.py``）。

高画质是**音视频分离**的，本文件用 ffmpeg ``-c copy`` 合并
（lib 之外 bot 侧本就在用 ffmpeg，见 ``utils/media_processing_unit.py``）。

帖子（``/post/<id>``）走另一条路 —— yt-dlp 会把 ``/post/<id>`` 当成频道 tab
（``[youtube:tab] post: This channel does not have a Ugk… tab``），所以帖子只能读页面里的
``ytInitialData``（见 ``provider_api/youtube.py``）。两条路径在这里按 URL 分派，对外仍是
同一个平台、同一个 parser。
"""

from __future__ import annotations

import html
from pathlib import Path

from ...provider_api.youtube import (
    VIDEO_ID_RE,
    YoutubePostError,
    YoutubePostPoll,
    YoutubePostVideo,
    fetch_post,
    post_id_from_url,
)
from ...provider_api.youtube_native import download_standard_video, probe_standard_video
from ...provider_api.youtube_video import SelectedStreams, VideoMetadata, YoutubeVideo
from ...types import (
    DownloadResult,
    ImageRef,
    MultimediaParseResult,
    ParseError,
    Platform,
    Poll,
    PollOption,
    ProgressCallback,
    VideoParseResult,
    VideoRef,
)
from ...types.document import Block, Document, TextRun, paragraph, plain
from ...utils.helpers import image_ext_from_url, profile_url, to_datetime, to_int
from ..base.base import BaseParser

#: 直播从**当前时刻**抓多久（秒）。直播的流没有时长, 取流靠墙钟停, 这里定义目标时长；
#: 实际产物在 mux 时用 ``-t`` 精确裁到这个长度（readahead 会多给几秒）。
#:
#: **15 秒是被 inline 的编辑窗口逼出来的上限，不是随便挑的**（2026-11-01 实测）：
#:   - 30s 目标 → 墙钟 36s（30 + 6s readahead），加上上传超过 42s
#:   - 15s 目标 → 墙钟 20s，加上传约 25s，稳进窗口
#:   - 10s 目标 → 墙钟 14s
#: Telegram 的 inline 消息只在选中后约 30-42 秒内可编辑，超时就是
#: ``400 MESSAGE_ID_INVALID``（`messages.EditInlineBotMessage`）—— 用户看到的是
#: "直播坏了"，实际是切片太长把编辑窗口耗光了。
_LIVE_CAPTURE_SECONDS = 15


class YtbParse(BaseParser):
    __platform__ = Platform.YOUTUBE
    __supported_type__ = ["视频", "音乐", "图文"]
    # post 要匹配（早期版本把它排除了, 于是帖子落到「不支持的平台」）；
    # ``@handle`` 频道页仍不支持（那种页面拿不到视频本体）。
    __match__ = r"^https?://(?:(?:[\w-]+\.)?youtube\.com/(?!@)|youtu\.be/).+"
    __redirect_keywords__ = ["m.youtube.com"]
    __reserved_parameters__ = ["v", "list", "index"]

    async def _do_parse(self, raw_url: str) -> YtbVideoParseResult | MultimediaParseResult:
        """帖子沿用页面解析，视频和音乐走原生 yt_dlp 库。"""
        if post_id_from_url(raw_url):
            return await self._parse_post(raw_url)
        return await self._parse_video(raw_url)

    # ------------------------------------------------------------- 视频 / 音乐

    async def _parse_video(self, raw_url: str) -> YtbVideoParseResult:
        match = VIDEO_ID_RE.search(raw_url)
        if not match:
            raise ParseError(f"无法从链接中解析出视频 ID: {raw_url}")
        video_id = match.group(1)
        values = self.cookie.get_value() if self.cookie else None
        cookie = "; ".join(f"{key}={value}" for key, value in values.items()) if values else None
        meta = await probe_standard_video(video_id, cookie=cookie, proxy=self.proxy)
        uploader = str(meta.get("uploader_id") or "")
        upload_date = str(meta.get("upload_date") or "")
        if len(upload_date) == 8 and upload_date.isascii() and upload_date.isdecimal():
            upload_date = f"{upload_date[:4]}-{upload_date[4:6]}-{upload_date[6:]}"
        upcoming = meta.get("live_status") == "is_upcoming"
        info = YoutubeVideo(
            video_id=video_id,
            title=str(meta.get("title") or ""),
            description=str(meta.get("description") or ""),
            author_name=str(meta.get("channel") or meta.get("uploader") or ""),
            channel_id=str(meta.get("channel_id") or ""),
            thumbnail=str(meta.get("thumbnail") or ""),
            duration=to_int(meta.get("duration")) or 0,
            is_live=meta.get("live_status") == "is_live",
            is_upcoming=upcoming,
            scheduled_at=to_datetime(meta.get("release_timestamp")) if upcoming else None,
            view_count=to_int(meta.get("view_count")),
            metadata=VideoMetadata(
                published_at=to_datetime(
                    (None if upcoming else meta.get("release_timestamp")) or meta.get("timestamp") or upload_date
                ),
                like_count=to_int(meta.get("like_count")),
                author_handle=uploader.removeprefix("@") if uploader.startswith("@") else "",
                author_url=str(meta.get("uploader_url") or meta.get("channel_url") or ""),
            ),
        )
        selected = SelectedStreams(
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            audio_url=None,
            width=to_int(meta.get("width")) or 0,
            height=to_int(meta.get("height")) or 0,
            duration=info.duration,
        )
        return YtbVideoParseResult(info=info, selected=selected, cookie=cookie)

    # ------------------------------------------------------------------ 帖子

    async def _parse_post(self, raw_url: str) -> MultimediaParseResult:
        try:
            post = await fetch_post(
                raw_url,
                proxy=self.proxy,
                cookie=self.cookie.get_value() if self.cookie else None,
            )
        except YoutubePostError as e:
            raise ParseError(f"无法获取帖子内容: {e}") from e
        except Exception as e:  # noqa: BLE001 - 网络/解析异常都要翻译成 ParseError
            raise ParseError(f"无法获取帖子内容: {e}") from e

        media: list[ImageRef] = [
            ImageRef(
                url=image.url,
                thumb_url=image.thumb_url,
                width=image.width,
                height=image.height,
                ext=image_ext_from_url(image.url),
            )
            for image in post.images
        ]
        cover_index = len(media)
        # 帖子里分享的视频只渲染封面 + 链接, **不下载**（那不是帖子本体）
        if post.video and post.video.cover_url:
            media.append(
                ImageRef(
                    url=post.video.cover_url,
                    thumb_url=post.video.cover_url,
                    ext=image_ext_from_url(post.video.cover_url),
                )
            )

        blocks = [post.text.strip()]
        if post.poll:
            blocks.append(YtbParse._poll_placeholder(0))
        if post.video:
            blocks.append(YtbParse._build_video_link(post.video))

        body = [paragraph(post.text_runs)] if post.text_runs else []
        if post.poll:
            body.append(Block("poll", index=0))
        body.extend(Block("media", index=i, url=ref.url) for i, ref in enumerate(media[:cover_index]))
        if post.video:
            url = f"https://www.youtube.com/watch?v={post.video.video_id}"
            title = "".join(run.text for run in post.video.title_runs).strip() or url
            body.append(paragraph((TextRun(title, url),)))
            if post.video.cover_url:
                body.append(Block("media", index=cover_index, url=post.video.cover_url, role="attached_video"))

        return MultimediaParseResult(
            content="\n\n".join(block for block in blocks if block),
            document=Document(tuple(body)),
            media=media,
            author_name=post.author_name,
            author_handle=post.author_handle,
            author_url=profile_url(Platform.YOUTUBE, post.author_handle),
            published_at=post.published_at,
            like_count=post.like_count,
            hashtags=post.hashtags,
            polls=[YtbParse._to_result_poll(post.poll)] if post.poll else [],
        )

    @staticmethod
    def _poll_placeholder(index: int) -> str:
        """投票 -> 正文里独立一行的占位符 ``{{poll:N}}``。

        **lib 只输出占位符**: 「投票 · 共 N 票」这类头部文案与单列表格由渲染层
        按用户语言拼装 (结构化数据在 ``result.polls`` 里)。
        """
        return f"{{{{poll:{index}}}}}"

    @staticmethod
    def _to_result_poll(poll: YoutubePostPoll) -> Poll:
        """帖子的投票 -> 结构化 ``Poll``。

        **每项的票数匿名拿不到**（页面只给 ``signinEndpoint``, 登录才有）⇒
        ``count`` 一律 None, 只有总票数; 因此也不给 ``voters``。
        """
        return Poll(
            options=[PollOption(text=choice) for choice in poll.choices],
            total_votes=poll.total_votes,
        )

    @staticmethod
    def _build_video_link(video: YoutubePostVideo) -> str:
        """帖子里分享的视频 -> 正文里的一行链接（封面另作一张图）。

        用 HTML ``<a>`` 而不是 markdown 链接: 正文与引用块两处都有效
        （markdown 链接在引用块里不解析, 同 bilibili 的标签处理）。
        """
        url = f"https://www.youtube.com/watch?v={video.video_id}"
        title = video.title or url
        return f'<a href="{url}">{html.escape(title)}</a>'


class YtbVideoParseResult(VideoParseResult):
    """YouTube video metadata; the native worker resolves fresh media on download."""

    def __init__(self, *, info: YoutubeVideo, selected: SelectedStreams, cookie: str | None = None):
        self.info = info
        self.selected = selected
        self.cookie = None if info.is_upcoming else cookie
        self.is_upcoming = info.is_upcoming
        self.scheduled_at = info.scheduled_at
        self.thumbnail_url = info.thumbnail
        """Use the same private session for lookup and native media download."""
        super().__init__(
            title=info.title,
            content=info.description,
            document=plain(info.source_description if info.source_description is not None else info.description),
            author_name=info.author_name,
            author_handle=info.metadata.author_handle,
            author_url=info.metadata.author_url or info.author_url,
            published_at=info.metadata.published_at,
            like_count=info.metadata.like_count,
            view_count=info.view_count,
            video=None if info.is_upcoming else VideoRef(
                url=selected.video_url,
                thumb_url=info.thumbnail,
                width=selected.width,
                height=selected.height,
                duration=selected.duration,
                ext=selected.ext,
            ),
        )

    def to_dict(self) -> dict:
        data = super().to_dict()
        if self.is_upcoming:
            data.update(is_upcoming=True, scheduled_at=self.scheduled_at.isoformat() if self.scheduled_at else None,
                        thumbnail_url=self.thumbnail_url)
        return data

    async def _do_download(
        self,
        *,
        output_dir: Path,
        callback: ProgressCallback | None = None,
        callback_args: tuple = (),
        callback_kwargs: dict | None = None,
        proxy: str | None = None,
        headers: dict | None = None,
        connections: int = 4,
    ) -> DownloadResult:
        if self.is_upcoming:
            return DownloadResult([], output_dir)
        media = await download_standard_video(
            self.info.video_id, output_dir=Path(output_dir), expected_duration=self.info.duration,
            live_seconds=_LIVE_CAPTURE_SECONDS if self.info.is_live else 0, cookie=self.cookie, proxy=proxy,
        )
        if callback:
            await callback(100, 100, "bytes", *callback_args, **(callback_kwargs or {}))
        return DownloadResult(media, output_dir)
