"""从 YouTube 页面读取视频与帖子信息，通过 googlevideo SABR 下载点播和直播片段。"""

from __future__ import annotations

import asyncio
import html
from pathlib import Path
from urllib.parse import urlsplit

from ...provider_api.youtube import (
    VIDEO_ID_RE,
    YoutubePostError,
    YoutubePostPoll,
    YoutubePostVideo,
    fetch_post,
    post_id_from_url,
)
from ...provider_api.youtube_native import download_standard_video
from ...provider_api.youtube_video import (
    SelectedStreams,
    YoutubeVideo,
    YoutubeVideoError,
    fetch_portrait_cover,
    fetch_video_metadata,
)
from ...types import (
    DownloadResult,
    ImageRef,
    MultimediaParseResult,
    ParseError,
    Platform,
    Poll,
    PollOption,
    ProgressCallback,
    ProgressUnit,
    VideoParseResult,
    VideoRef,
)
from ...types.document import Block, Document, TextRun, paragraph, plain
from ...utils.helpers import image_ext_from_url, profile_url
from ..base.base import BaseParser

#: 仅交付从直播当前进度开始的双轨片段，截取时长与网络超时分开。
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
        """按链接类型读取帖子或视频的页面数据。"""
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
        try:
            info = await fetch_video_metadata(
                video_id, cookie=values, proxy=self.proxy, shorts_hint=urlsplit(raw_url).path.startswith("/shorts/"),
            )
        except YoutubeVideoError as exc:
            raise ParseError(f"无法解析 YouTube 视频: {exc}") from exc
        selected = SelectedStreams(
            video_url=f"https://www.youtube.com/watch?v={video_id}",
            audio_url=None,
            width=0,
            height=0,
            duration=info.duration,
        )
        return YtbVideoParseResult(info=info, selected=selected, cookie=cookie, cover_proxy=self.proxy)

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
    """YouTube video metadata; the SABR worker resolves fresh media on download."""

    def __init__(
        self,
        *,
        info: YoutubeVideo,
        selected: SelectedStreams,
        cookie: str | None = None,
        cover_proxy: str | None = None,
    ):
        self.info = info
        self.selected = selected
        self.cookie = None if info.is_upcoming else cookie
        self.is_upcoming = info.is_upcoming
        self.scheduled_at = info.scheduled_at
        # Keep the original parser route, independently of the SABR downloader proxy.
        self._cover_proxy = cover_proxy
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

    @property
    def thumbnail_url(self) -> str:
        # The display translation is a shallow copy and shares info and the VideoRef.
        return self.info.thumbnail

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

        async def report_progress(current: int, total: int, unit: ProgressUnit) -> None:
            if callback is not None:
                await callback(current, total, unit, *callback_args, **(callback_kwargs or {}))

        # All three entry points reach download only after the first report.
        cover = None
        if self.info.needs_shorts_cover:
            cover = asyncio.create_task(fetch_portrait_cover(self.info.video_id, proxy=self._cover_proxy))
        try:
            media = await download_standard_video(
                self.info.video_id, output_dir=Path(output_dir), expected_duration=self.info.duration,
                live_seconds=_LIVE_CAPTURE_SECONDS if self.info.is_live else 0, cookie=self.cookie, proxy=proxy,
                progress=report_progress if callback is not None else None,
            )
            if cover is not None:
                portrait = await cover
                if portrait and portrait != self.info.thumbnail:
                    self.info.fallback_thumbnail, self.info.thumbnail = self.info.thumbnail, portrait
                    if isinstance(self.media, VideoRef):
                        self.media.thumb_url = portrait
                self.info.needs_shorts_cover = False
            return DownloadResult(media, output_dir)
        finally:
            if cover is not None and not cover.done():
                cover.cancel()
                await asyncio.gather(cover, return_exceptions=True)
