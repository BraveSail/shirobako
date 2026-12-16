"""Guest mode: 用户在 bot 不在的群里 @它或回复它的消息时, 直接在该群回一条解析结果。

Telegram 的 guest 机制：用户在群里提到 bot 的 @username（或回复 bot 的消息）时,
bot 会收到 `UpdateBotGuestChatQuery`（pyrogram: `on_guest_message`）,
并可用 `answer_guest_query` **直接在该群贴一条消息** —— 不需要是群成员。

⚠️ 回复**必须**走 `answer_guest_query`：bot 不在那个群里, 普通的
`Message.reply_*` / `send_*` 根本发不出去。它接受的 result 与 inline 是同一套类型,
所以富文本排版可以复用 inline 的构建器。

与 inline 的分工: inline 是用户自己在输入框发起、结果由用户选中后发出;
guest 是 bot 自己在群里发一条 —— 后者要求"只能被允许的人召唤",
所以入口处先过门禁、再要求消息是纯链接。
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from typing import Any

from easy_ai18n import PreLocaleSelector
from parsehub.utils.helpers import strip_flags, url_only_message_urls
from pyrogram import Client
from pyrogram.types import (
    InlineQueryResultArticle,
    InputRichMessage,
    InputRichMessageContent,
    Message,
)

from db import get_session
from i18n import t_
from log import logger
from plugins.helpers import build_progress_markdown, build_rich_markdown, format_label
from plugins.parse.covers import prepare_video_thumbs
from plugins.parse.inline_rich import (
    build_cached_rich_content,
    build_delivery_blocks,
    build_rich_media,
    cached_rich_message,
    edit_inline_rich_message,
    has_structured_body,
    result_summary_text,
    with_cover_fallback,
)
from plugins.parse.notices import rich_notice
from plugins.parse.reporters import InlineStatusReporter
from plugins.parse.rich_blocks import markdown_to_blocks
from plugins.translate import translate_cache_entry, translate_for_display
from repo.settings import SettingsConfig
from services import (
    AdminUserService,
    ParsePipeline,
    ParseService,
    SettingsService,
    StatusReporter,
    UserService,
)
from services.cache import persistent_cache
from utils.helpers import to_list, with_request_id

logger = logger.bind(name="GuestMode")

#: guest 结果项的固定 id (与 inline 的 rich 项区分开)
GUEST_RESULT_ID = "guest-rich"


def _clip(text: str | None, limit: int) -> str:
    """压平换行并截断 (inline/guest 结果项的 title/description 只是一行)。"""
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…"


def _result_metadata(parse_result: object) -> tuple[str, str]:
    summary = result_summary_text(parse_result)
    return _clip(getattr(parse_result, "title", None), 90) or _clip(summary, 90) or "-", _clip(summary, 200)


def _result(title: str, description: str, content: str | list | InputRichMessage) -> InlineQueryResultArticle:
    # 与直发/进度消息同一条通道（blocks 结构化）：inline 结果里的文字也是平台原文，
    # 走 markdown 字符串会被服务端解析，排布与最终消息不一致。
    rich = content if isinstance(content, InputRichMessage) else InputRichMessage(
        blocks=markdown_to_blocks(content) if isinstance(content, str) else content
    )
    return InlineQueryResultArticle(
        id=GUEST_RESULT_ID,
        title=title,
        description=description,
        input_message_content=InputRichMessageContent(rich),
    )


async def _send_first_frame(
    cli: Client,
    guest_query_id: str,
    parse_result: object,
    *,
    config: SettingsConfig,
    locale: str,
    spoiler_tag: str,
    raw_url: str,
    _t: PreLocaleSelector,
) -> str | None:
    """**首帧**：解析完就把解析到的文字排版发进 guest 通道，返回它的句柄。

    guest 必须自己发这条消息（inline 的首帧是客户端发的），而 ``answer_guest_query``
    返回的 ``SentGuestMessage.inline_message_id`` 就是 ``EditInlineBotMessage`` 要的句柄
    —— 所以这一步同时完成两件事：**回复本身**与**拿到后续编辑的句柄**。
    内容带页脚「下载中」，媒体等下载完再编辑上去。

    与 inline 同构：inline 是"回调给句柄 → 编辑"，这里是"answer 首帧 → 拿句柄 → 编辑"。
    区别只在于句柄的来源，reporter 那边一视同仁。
    """
    options: dict[str, Any] = {
        "progress": format_label(_t("下 载 中...")),
        "config": config,
        "lang": locale,
        "view_label": _t("查看"),
        "raw_url": raw_url,
    }
    if has_structured_body(parse_result):
        content = build_delivery_blocks(parse_result, hide_content=spoiler_tag, **options)
    else:
        content = build_progress_markdown(parse_result, spoiler_tag=spoiler_tag, **options)
    title, description = _result_metadata(parse_result)
    try:
        sent = await cli.answer_guest_query(guest_query_id, _result(title, description, content))
    except Exception as e:  # noqa: BLE001 - 首帧发不出去就退回"只有结果", 不该打断解析
        logger.warning(f"guest 首帧发送失败, 本次没有进度反馈: {type(e).__name__}: {str(e)[:120]}")
        return None
    mid = getattr(sent, "inline_message_id", None)
    logger.debug(f"guest 首帧已发出: inline_message_id={mid}")
    return mid


class _NullReporter:
    """首帧发不出去时的兜底: 拿不到句柄就没法编辑, 进度只能丢弃 (结果照发)。"""

    async def report(self, text: str) -> None:  # noqa: ARG002
        return

    async def report_progress(self, text: str) -> None:  # noqa: ARG002
        return

    async def report_result(self, parse_result: object, text: str) -> None:  # noqa: ARG002
        return

    async def report_error(self, stage: str, error: Exception) -> None:  # noqa: ARG002
        logger.debug(f"guest 流水线错误: stage={stage} error={error}")

    async def dismiss(self) -> None:
        return


def _denied_result(text: str) -> InlineQueryResultArticle:
    """门禁不通过时回一条说明, 而不是静默 —— 用户得知道为什么没反应。"""
    return _result(text, text, rich_notice(text))


async def _deliver(
    cli: Client,
    guest_query_id: str,
    inline_message_id: str | None,
    *,
    title: str,
    description: str,
    markdown: str = "",
    media: list | None,
    blocks: list | None = None,
    without_media: Callable[[], list] | None = None,
) -> None:
    """把结果送出去 (缓存路径拿不到 Message, 所以不返回)。

    **两条通道**:

    ① **编辑 guest 消息本身** (主路径)。guest 消息就是一条 inline 消息
    (``SentGuestMessage``: *"inline message sent by a guest bot"*), 而 inline 消息 id
    正是 ``EditInlineBotMessage`` 要的 ``InputBotInlineMessageID`` —— 所以开头发出的
    那条占位可以一路编辑到结果, 与 inline 完全同构。

    ② **退回 ``answer_guest_query`` 直发**。编辑失败时的兜底 (占位没发出去、
    或服务端不接受编辑), 至少保证结果能送出去。

    ``blocks`` 是完整消息 (敏感内容的媒体要靠 raw 的
    ``PageBlockPhoto(spoiler=)`` 才能打码, 与 inline 同一套)。
    """
    if inline_message_id:
        try:
            ready = blocks if blocks is not None else markdown_to_blocks(markdown)
            await edit_inline_rich_message(cli, inline_message_id, blocks=ready)
            logger.info("guest 结果已编辑进 guest 消息: 一条消息走完整个流程")
            return
        except Exception as e:
            logger.warning(
                f"编辑 guest 消息失败, 退回 answer_guest_query: {type(e).__name__}: {str(e)[:120]}"
            )

    content = blocks if blocks is not None else markdown

    async def answer(value: str | list | InputRichMessage):
        return await cli.answer_guest_query(guest_query_id, _result(title, description, value))

    try:
        if without_media is not None and blocks is not None:
            # 原生媒体先去掉抓取失败的封面，视频失败时才退回正文。
            sent = await with_cover_fallback(InputRichMessage(blocks=blocks), answer)
        else:
            sent = await answer(content)
    except Exception as e:
        logger.warning(f"guest 带媒体发送失败, 退回纯文字: {type(e).__name__}: {str(e)[:120]}")
        # 结构化正文降级也保留原生正文，不退回旧 Markdown。
        fallback = without_media() if without_media is not None else markdown or content
        sent = await answer(fallback)
    logger.info(f"guest 结果已发送: inline_message_id={getattr(sent, 'inline_message_id', None)}")


async def _answer(
    cli: Client,
    guest_query_id: str,
    url: str,
    user_id: int,
    locale: str,
    spoiler_tag: str = "",
    translate: bool = False,
) -> bool:
    """解析一条链接并回答 guest 查询, 返回是否真的发出。

    **进度反馈**: 先把一条占位结果发进 guest 通道, 拿它的 ``inline_message_id``
    当进度载体, 一路编辑到最终结果 —— 与 inline 同构, 也是"一条消息走完整个流程"。

    以前是**在召唤消息上 reply 一条状态消息**, 但 guest 场景 bot 通常不在召唤群里
    (这正是 guest 模式的意义), 那条 reply 根本发不出去 (实测 ``400 CHANNEL_PRIVATE``,
    而且异常被吞成 debug 级), 于是 guest **从来没有处理过程、只有结果**。

    **发送必须在 with 块内**: ParsePipeline 退出时会清掉下载目录,
    媒体路径带出去就是死链 (结果是消息里没有图)。
    """
    async with get_session() as session:
        config = await SettingsService(session).get_config_by_user(user_id)
    _t = t_[locale]

    service = ParseService()
    raw_url = await service.get_raw_url(url)

    # ① 缓存命中: 直接用 file_id 发, 跳过解析/下载/转码/上传 (与私聊/群/inline 一致)
    # 首帧就是结果本身 —— 没有后续编辑, 所以不需要句柄
    if cached := await persistent_cache.get(raw_url):
        logger.debug(f"guest: file_id 缓存命中, 直接发送 url={raw_url}")
        if translate:
            cached = await translate_cache_entry(cached, raw_url, locale)
        content, cached_media, cached_blocks = build_cached_rich_content(
            cached,
            raw_url,
            lang=locale,
            config=config,
            view_label=_t("查看"),
            spoiler_tag=spoiler_tag,
        )
        pr = cached.parse_result
        title, description = _result_metadata(pr)

        def without_cached_media() -> list:
            fallback, no_media, available = build_cached_rich_content(
                cached, raw_url, lang=locale, config=config, view_label=_t("查看"),
                spoiler_tag=spoiler_tag, omit_media=True,
            )
            return cached_rich_message(fallback, no_media, available).blocks

        await _deliver(
            cli,
            guest_query_id,
            # 缓存命中不经过进度: 首帧就是结果本身 (载体还不存在 → 走 answer 直发)
            None,
            title=title,
            description=description,
            markdown=content if isinstance(content, str) else "",
            media=cached_media or None,
            blocks=cached_rich_message(content, cached_media, cached_blocks).blocks,
            without_media=without_cached_media if isinstance(content, list) and cached_media else None,
        )
        return True

    # ② 解析 —— 与 inline 同构: **先拿到内容, 才发第一条消息**
    # (以前是先发一条「解 析 中」占位再编辑成内容, 用户要求首帧直接是解析结果)
    try:
        parse_result = await service.parse(url)
    except Exception as e:  # noqa: BLE001 - 解析失败走单独一条错误消息, 没有可编辑的句柄
        logger.error(f"guest 解析失败: url={url} error={type(e).__name__}: {e}")
        if not config.hide_error:
            title = _t("解析错误:")
            notice = _result(title, _clip(str(e), 200), rich_notice(f"{title}\n\n{e}"))
            await cli.answer_guest_query(guest_query_id, notice)
        return None
    if parse_result is None:
        logger.warning(f"guest 解析无结果: url={url}")
        return None

    # ③ 首帧 = 解析到的文字排版 (页脚「下载中」), answer 出去并拿到句柄。
    # 带 ``#t`` 时先译成目标语言再发首帧，且流水线里的进度编辑全程复用译文，不闪回原文。
    display_result = await translate_for_display(parse_result, raw_url, locale) if translate else parse_result
    if getattr(parse_result, "is_upcoming", False):
        title, description = _result_metadata(display_result)
        blocks = build_delivery_blocks(
            display_result, config=config, lang=locale, view_label=_t("查看"),
            hide_content=spoiler_tag, raw_url=raw_url,
        )
        await _deliver(cli, guest_query_id, None, title=title, description=description, media=None, blocks=blocks)
        return True
    mid = await _send_first_frame(
        cli,
        guest_query_id,
        display_result,
        config=config,
        locale=locale,
        spoiler_tag=spoiler_tag,
        raw_url=raw_url,
        _t=_t,
    )
    # ④ 句柄就位后 reporter 与 inline 完全同构 (只负责编辑); 首帧没发出去就退回静默
    reporter: StatusReporter = (
        InlineStatusReporter(
            cli,
            mid,
            t=_t,
            user_config=config,
            raw_url=raw_url,
            spoiler_tag=spoiler_tag,
        )
        if mid
        else _NullReporter()
    )

    async def _use_display(_pr: Any) -> Any:
        return display_result

    # ⑤ 下载/处理: 解析结果传进流水线 (不重复解析), 首帧之后由 reporter 一路编辑
    with ParsePipeline(
        url,
        raw_url,
        reporter,
        parse_result=parse_result,
        singleflight=False,
        video_cover=config.video_cover,
        prepare_display=_use_display if translate else None,
        t=_t,
    ) as pipeline:
        result = await pipeline.run()
        if result is None:
            logger.warning(f"guest 解析失败: url={url}")
            return None

        parse_result = result.display_result or result.parse_result

        media_refs = to_list(parse_result.media)
        video_thumbs = (
            await prepare_video_thumbs(
                media_refs, platform=parse_result.platform, processed_list=result.processed_list,
                fallback_thumbnail=getattr(getattr(parse_result, "info", None), "fallback_thumbnail", ""),
            )
            if config.video_cover
            else {}
        )
        media, placeholders, media_blocks, quoted_ph, reply_ph, media_urls = build_rich_media(
            media_refs,
            result.processed_list,
            video_cover=config.video_cover,
            is_sensitive=parse_result.is_sensitive,
            video_thumbs=video_thumbs,
            quoted_media_count=getattr(parse_result, "quoted_media_count", 0),
            reply_media_count=getattr(parse_result, "reply_media_count", 0),
        )
        options: dict[str, Any] = {
            "config": config,
            "lang": locale,
            "view_label": _t("查看"),
            "media_placeholders": placeholders,
            "quote_media_placeholders": quoted_ph,
            "reply_media_placeholders": reply_ph,
            "media_urls": media_urls,
            "hide_content": spoiler_tag,
        }
        without_media = None
        if has_structured_body(parse_result):
            render = partial(build_delivery_blocks, parse_result, raw_url=raw_url, **options)
            blocks = render(media_blocks=media_blocks)
            markdown = ""
            if media:
                without_media = render
        else:
            markdown = build_rich_markdown(parse_result, **options)
            # build_rich_media 返回的是媒体映射，不是完整的消息块列表。
            blocks = markdown_to_blocks(markdown, media_blocks=media_blocks)
        title, description = _result_metadata(parse_result)

        await _deliver(
            cli,
            guest_query_id,
            # 首帧(answer)拿到的句柄: 结果编辑进同一条消息
            mid,
            title=title,
            description=description,
            markdown=markdown,
            media=media or None,
            blocks=blocks,
            without_media=without_media,
        )

        # 不写 file_id 缓存: guest 的结果发在**别人群里的一条 inline 消息**上,
        # 服务端不把它回传成 Message, 所以拿不到上传后的 file_id。
        # (只有私聊/群的直发路径能拿到, 那条路径在 send_rich_media 里写缓存。)
        return True


@Client.on_guest_message()
@with_request_id
async def guest_parse(cli: Client, msg: Message) -> None:
    """处理 guest 查询: 群里 @bot 或回复 bot 的消息。

    只认**纯链接消息**（与自动解析规则一致）—— guest 是"在任何群都能召唤"的入口,
    不加限制等于把解析能力开放给全 Telegram。
    """
    user_id = msg.from_user.id if msg.from_user else None
    guest_query_id = getattr(msg, "guest_query_id", None)
    logger.info(
        f"收到 guest 查询: from_user={user_id}, chat_id={getattr(msg.chat, 'id', None)}, "
        f"guest_query_id={guest_query_id!r}, text={(msg.text or msg.caption or '')[:80]!r}"
    )

    if not guest_query_id:
        logger.warning("guest 查询缺少 guest_query_id, 无法回复")
        return

    async with get_session() as session:
        locale = (
            await UserService(session).ensure_lang(user_id, msg.from_user.language_code if msg.from_user else None)
            if user_id
            else ""
        )
    _t = t_[locale]

    # **guest 是"非同群调用", 要鉴权**（2026-10-12 权限模型）: 只认本地库白名单
    # （``users.role`` 非空 ∪ 配置超管）—— 不再检查"与 bot 同群"（旧 AccessGate）。
    async with get_session() as session:
        allowed = await AdminUserService(session).is_whitelisted(user_id)
    if not allowed:
        logger.info(f"guest 查询被拦截(不在白名单): from_user={user_id}")
        # 明确回一条"无权限": 静默拒绝会让用户以为 bot 坏了
        await cli.answer_guest_query(guest_query_id, _denied_result(_t("无权限")))
        return

    # guest 靠"消息里提到 bot"触发, 所以判定纯链接前必须先把 bot 的 @username 剔掉,
    # 否则 "@bot <链接>" 永远不算纯链接 (那 guest 就没法用了)
    bot_username = getattr(getattr(cli, "me", None), "username", "") or ""
    urls = url_only_message_urls(msg.text or msg.caption, ignore_mentions=(bot_username,))
    if not urls:
        logger.debug(f"guest 查询不是纯链接消息, 跳过: text={(msg.text or msg.caption or '')[:80]!r}")
        return

    # **一次剥掉全部已注册开关**，group/inline/guest 三条路径行为一致
    _, flags = strip_flags(msg.text or msg.caption)
    spoiler_tag = flags.get("spoiler", "")
    translate = "translate" in flags
    await _answer(cli, guest_query_id, urls[0], user_id or 0, locale, spoiler_tag=spoiler_tag, translate=translate)
