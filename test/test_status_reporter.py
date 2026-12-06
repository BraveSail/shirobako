"""状态消息的收尾: 编辑成最小标记, 而不是删除。

删除会在 Telegram 后台留下"消息已删除"的记录 (用户明确要求避免), 编辑不会。
`dismiss` 还必须吞掉异常 —— 它在 handlers 的 try 块里, 抛错会把已经成功的解析
误判成"上传失败"。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pyrogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputRichBlockFooter,
    InputRichBlockParagraph,
    InputRichBlockPreformatted,
    InputRichMessage,
    RichTextBold,
    RichTextUrl,
)

from plugins.parse import reporters
from plugins.parse.reporters import STATUS_DONE_TEXT, InlineStatusReporter, MessageStatusReporter
from services.pipeline import PipelineProgressCallback


def _rich_text(rich_message) -> str:
    """把 blocks 富文本拼成可搜索的文本（测试断言用）。

    富文本一律走 ``InputRichMessage(blocks=[...])``（平台原文当字面量，服务端不解析），
    所以 ``rich_message.markdown`` 恒为 None —— 断言要看 blocks 里的文字。
    """
    parts: list[str] = []

    def _walk(obj) -> None:
        if obj is None:
            return
        if isinstance(obj, str):
            parts.append(obj)
            return
        if isinstance(obj, (list, tuple)):
            for item in obj:
                _walk(item)
            return
        for attr in ("text", "items", "children", "blocks", "content", "title"):
            child = getattr(obj, attr, None)
            if child is not None and child is not obj:
                _walk(child)
    _walk(getattr(rich_message, "blocks", None))
    return "\n".join(parts)



class _Msg:
    """够用的假 Message: 记录 edit_text / delete 的调用。"""

    def __init__(self, text="上 传 中...", msg_id=1):
        self.text = text
        self.id = msg_id
        self.edit_text = AsyncMock()
        self.delete = AsyncMock()
        self.answer = AsyncMock()
        # 处理过程的富文本首次是**新建** (MessageSender.rich_message), 之后才编辑。
        # 返回值必须是"这条消息"本身: 真实调用返回 Message, reporter 会拿它做后续编辑
        self.answer_rich = AsyncMock(return_value=self)
        self.reply_rich = AsyncMock(return_value=self)


def _config(**kw):
    """够用的假 SettingsConfig: 含渲染与发送路径会用到的字段。"""
    base = {
        "noprogress": False,
        "hide_error": False,
        "keep_error_log": False,
        "reply_msg": False,
        "hide_title": False,
        "hide_desc": False,
        "hide_source": False,
        "video_cover": False,
    }
    base.update(kw)
    return SimpleNamespace(**base)


class _T:
    """假的 t_ 选择器: 真实类型 (PreLocaleSelector) 同时可调用且有 .locale。"""

    locale = "zh-hans"

    def __call__(self, key, **kw):
        return key


def _reporter(msg=None, *, config=None, user_msg=None) -> MessageStatusReporter:
    reporter = MessageStatusReporter(
        cli=SimpleNamespace(),
        # 首次发富文本走它的 answer_rich; 测试可以注入同一个替身来断言
        user_msg=user_msg if user_msg is not None else _Msg(),
        t=_T(),
        config=config or _config(keep_error_log=True),
    )
    reporter._msg = msg
    return reporter


def test_done_text_is_a_real_visible_character():
    """不能用空串/零宽字符: Telegram 会回 400 MESSAGE_EMPTY (实测过)"""
    assert STATUS_DONE_TEXT
    assert STATUS_DONE_TEXT.strip() == STATUS_DONE_TEXT != ""
    assert not any(ch in STATUS_DONE_TEXT for ch in ("\u200b", "\u200d"))


def _no_preview(kwargs) -> bool:
    """这些调用是否带了「关掉链接预览」的参数"""
    opts = kwargs.get("link_preview_options")
    return opts is not None and getattr(opts, "is_disabled", False) is True


def test_dismiss_edits_instead_of_deleting():
    """核心契约: 收尾是编辑, 不是删除"""
    msg = _Msg()
    asyncio.run(_reporter(msg).dismiss())
    msg.edit_text.assert_awaited_once()
    assert not msg.edit_text.await_args.args
    (block,) = msg.edit_text.await_args.kwargs["rich_message"].blocks
    assert isinstance(block, InputRichBlockParagraph)
    assert block.text == STATUS_DONE_TEXT
    msg.delete.assert_not_awaited()


def test_dismiss_without_a_status_message_does_nothing():
    """noprogress / 首条发送失败时没有状态消息, 不该炸"""
    asyncio.run(_reporter(None).dismiss())


def test_dismiss_swallows_errors():
    """编辑失败也要静默 —— 抛出去会被上层当成上传失败"""
    msg = _Msg()
    msg.edit_text.side_effect = RuntimeError("从服务器得到未知错误")
    asyncio.run(_reporter(msg).dismiss())  # 不抛即通过


def test_report_edits_the_same_message():
    """进度更新是编辑同一条消息 (收尾也走同一条, 所以整个流程只留一条)"""
    msg = _Msg(text="解 析 中...")
    reporter = _reporter(msg)
    asyncio.run(reporter.report("下 载 中..."))
    msg.edit_text.assert_awaited_once()
    assert "下 载 中..." in _rich_text(msg.edit_text.await_args.kwargs["rich_message"])
    msg.delete.assert_not_awaited()


# ── 处理过程与最终结果是同一种排版 ─────────────────────────────────────
#
# 用户要求: 处理过程别再用老格式的小字 ("群里自动触发的只有处理中这三个字"),
# 要和最终结果一致 (原话「处理过程的消息能不能和最终消息保持一致」)。
# 做法是处理过程也发**富文本**, 主体 (标题/作者/正文/标签) 与结果一致,
# 只有页尾那段从"进度"变成"时间 · 统计"。


def test_progress_is_sent_as_a_rich_message():
    """处理过程必须是富文本, 不再是纯文本的 "▎解 析 中..." """
    msg = _Msg()
    asyncio.run(_reporter(None, user_msg=msg).report("解 析 中..."))
    assert "▎解 析 中..." in _rich_text(msg.answer_rich.await_args.kwargs["rich_message"])


def test_the_stage_label_is_bold_and_literal():
    msg = _Msg()
    reporter = _reporter(None, user_msg=msg)
    reporter._raw_url = "https://x.com/a/status/1"
    asyncio.run(reporter.report("解 析 中... <b>*99%*</b>"))
    rich = msg.answer_rich.await_args.kwargs["rich_message"]
    label = rich.blocks[0].text
    assert isinstance(label, RichTextBold)
    assert label.text == "▎解 析 中... <b>*99%*</b>"
    assert isinstance(rich.blocks[-1], InputRichBlockFooter)
    link = rich.blocks[-1].text
    assert isinstance(link, RichTextUrl)
    assert link.url == reporter._raw_url


def test_a_stage_without_a_result_renders_a_skeleton():
    """还没有结果时给骨架 —— 结构与有结果时一致 (正文 + 页脚来源), 不跳版"""
    msg = _Msg()
    reporter = _reporter(None, user_msg=msg)
    reporter._raw_url = "https://x.com/a/status/1"
    asyncio.run(reporter.report("解 析 中..."))
    markdown = _rich_text(msg.answer_rich.await_args.kwargs["rich_message"])
    assert "解 析 中..." in markdown
    # 页脚的来源链接在（blocks 通道里它是 InputRichBlockFooter 块，不再是 ``<footer>`` 字面量）
    assert "来源" in markdown


def test_a_stage_with_a_result_uses_the_full_layout():
    """有结果后: 标题/作者/正文/标签全部就位, 只差媒体 —— 与最终结果同版式"""
    import types

    msg = _Msg()
    reporter = _reporter(None, user_msg=msg)
    result = types.SimpleNamespace(
        title="标题",
        content="正文内容",
        raw_url="https://x.com/a/status/1",
        author_name="作者",
        author_handle="",
        author_url="",
        published_at=None,
        view_count=None,
        like_count=None,
        tags=None,
        platform=None,
        media=None,
        markdown_content="正文内容",
    )
    asyncio.run(reporter.report_result(result, "下 载 中..."))
    markdown = _rich_text(msg.answer_rich.await_args.kwargs["rich_message"])
    assert "标题" in markdown  # blocks 里是 SectionHeading 块，不再是 ``# 标题`` 字面量
    assert "正文内容" in markdown
    # 进度放在页尾: 与最终结果的"时间 · 统计"同一个位置。
    # blocks 通道里页脚是 InputRichBlockFooter 块（不是 ``<footer>`` 字面量），
    # 所以用"进度文案在正文之后"来判位置。
    assert "下 载 中..." in markdown
    assert markdown.index("正文内容") < markdown.index("下 载 中..."), "进度必须在正文之后（页尾）"


def test_progress_refresh_reuses_the_last_result():
    """进度刷新不能退回骨架 —— 否则每刷一次进度就跳一次版"""
    import types

    msg = _Msg()
    reporter = _reporter(None, user_msg=msg)
    result = types.SimpleNamespace(
        title="标题", content="正文内容", raw_url="https://x.com/a/status/1", author_name="",
        author_handle="", author_url="", published_at=None, view_count=None, like_count=None,
        tags=None, platform=None, media=None, markdown_content="正文内容",
    )
    asyncio.run(reporter.report_result(result, "下 载 中..."))
    reporter._last_rich_at = 0.0  # 绕过节流, 只看渲染
    asyncio.run(reporter.report_progress("下载中 3/10"))
    markdown = _rich_text(msg.edit_text.await_args.kwargs["rich_message"])
    assert "标题" in markdown  # blocks 里是 SectionHeading 块，不再是 ``# 标题`` 字面量, "进度刷新应保持完整排版"
    assert "下载中 3/10" in markdown


def test_progress_is_throttled_but_stages_are_not():
    """进度刷新走节流 (下载回调很密集), 阶段切换必须能发出去"""
    msg = _Msg(text="x")
    reporter = _reporter(msg)
    reporter._raw_url = "https://x.com/a/status/1"
    asyncio.run(reporter.report("解 析 中..."))
    # 紧接着的进度刷新被节流吞掉
    before = msg.edit_text.await_count
    reporter._raw_url = "https://x.com/a/status/1"
    asyncio.run(reporter.report_progress("下载中 1/10"))
    assert msg.edit_text.await_count == before, "间隔内的进度刷新应被丢弃"
    # 但阶段切换不受节流影响
    reporter._raw_url = "https://x.com/a/status/1"
    asyncio.run(reporter.report("处 理 中..."))
    assert msg.edit_text.await_count == before + 1, "阶段切换不该被节流吞掉"


def test_download_progress_updates_rich_message_between_quarters_and_with_unknown_size(monkeypatch):
    async def scenario():
        msg = _Msg()
        reporter = _reporter(msg)
        clock = 2.0
        monkeypatch.setattr(reporters, "monotonic", lambda: clock)
        report = PipelineProgressCallback(reporter, _T())
        await report(23, 100, "bytes")
        clock += 2
        await report(48, 100, "bytes")
        clock += 2
        await report(1024**2 * 2, 0, "bytes")
        messages = [_rich_text(call.kwargs["rich_message"]) for call in msg.edit_text.await_args_list]
        assert messages == ["▎下 载 中... | 23%", "▎下 载 中... | 48%", "▎下 载 中... | 2.0 MiB"]

    asyncio.run(scenario())


def test_report_is_skipped_when_noprogress():
    msg = _Msg()
    reporter = _reporter(msg, config=_config(noprogress=True))
    asyncio.run(reporter.report("下 载 中..."))
    msg.edit_text.assert_not_awaited()


def test_finalize_edits_the_status_message():
    """收尾的另一种形态: 直接编辑成最终富文本 (整个流程一条消息)"""
    msg = _Msg()
    rich = InputRichMessage(blocks=[InputRichBlockParagraph("结果")])
    edited = asyncio.run(_reporter(msg).finalize(rich))
    msg.edit_text.assert_awaited_once()
    assert msg.edit_text.await_args.kwargs["rich_message"] is rich
    assert _no_preview(msg.edit_text.await_args.kwargs)
    assert "reply_markup" not in msg.edit_text.await_args.kwargs
    msg.delete.assert_not_awaited()
    assert edited is not None


def test_finalize_without_a_status_message_returns_none():
    """没有状态消息 (noprogress) 时返回 None, 让调用方新建"""
    assert asyncio.run(_reporter(None).finalize(object())) is None


def test_finalize_does_not_swallow_errors():
    """编辑失败必须上抛: 调用方要据此回退新建, 不能静默丢结果"""
    msg = _Msg()
    msg.edit_text.side_effect = RuntimeError("MESSAGE_ID_INVALID")
    try:
        asyncio.run(_reporter(msg).finalize(object()))
    except RuntimeError:
        pass
    else:
        raise AssertionError("finalize 应上抛异常")


def test_finalize_edits_the_rich_result_with_its_buttons():
    msg = _Msg()
    url = "https://example.org/1.gif"
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("GIF 1", url=url)]])
    rich = InputRichMessage(blocks=[InputRichBlockParagraph(RichTextUrl("来源", url))])
    asyncio.run(_reporter(msg).finalize(rich, reply_markup=markup))
    msg.edit_text.assert_awaited_once()
    kwargs = msg.edit_text.await_args.kwargs
    assert kwargs["rich_message"] is rich
    assert kwargs["reply_markup"] is markup
    assert _no_preview(kwargs)


# ── 链接预览一律关掉 ───────────────────────────────────────────────────
#
# 回归: 文本结果里带来源链接时, Telegram 会在消息下挂一张 link preview 卡片。
# 卡片在正文之外, **折叠块盖不住它** —— 内容遮住了, 封面图还露着
# (用户报「处理过程占位消息把preview关了, 不然还是能看到图」)。


def test_progress_updates_disable_the_link_preview():
    msg = _Msg(text="解 析 中...")
    asyncio.run(_reporter(msg).report("下 载 中..."))
    assert _no_preview(msg.edit_text.await_args.kwargs)


def test_dismiss_disables_the_link_preview():
    msg = _Msg()
    asyncio.run(_reporter(msg).dismiss())
    assert _no_preview(msg.edit_text.await_args.kwargs)



def test_report_survives_a_manually_deleted_status_message():
    """用户手动删掉进度消息后, 后续更新不能打断解析"""
    msg = _Msg()
    msg.edit_text.side_effect = RuntimeError("MESSAGE_ID_INVALID")
    reporter = _reporter(msg)
    asyncio.run(reporter.report("处 理 中..."))  # 不抛即通过


def test_report_error_keeps_the_error_text():
    """出错后**不能**再把消息编辑成一个点 —— 错误信息必须留着。

    用户报：「出错最后编辑成一个点这个删了，保留错误信息」——
    以前 report_error 起一个 15 秒的任务调 dismiss()，错误文本被 ``·`` 覆盖。
    """
    msg = _Msg()
    reporter = _reporter(msg, config=_config(keep_error_log=False))
    asyncio.run(reporter.report_error("解析", RuntimeError("boom")))

    # 只编辑一次（错误文本本身）；没有任何"收尾成点"的第二次编辑
    assert msg.edit_text.await_count == 1, "错误后不该再有 dismiss"
    kwargs = msg.edit_text.await_args.kwargs
    heading, detail = kwargs["rich_message"].blocks[:2]
    assert isinstance(heading.text, RichTextBold)
    assert heading.text.text == "▎解析错误:"
    assert isinstance(detail, InputRichBlockPreformatted)
    assert detail.text == "boom"
    assert _no_preview(kwargs)


def test_error_without_progress_still_creates_a_literal_rich_message(monkeypatch):
    monkeypatch.setattr(reporters, "bs", SimpleNamespace(demo_mode=True))
    msg = _Msg()
    reporter = _reporter(user_msg=msg, config=_config(noprogress=True))
    error = "  [boom](https://example.org) <b>test</b>\n```"
    asyncio.run(reporter.report_error("解析", RuntimeError(error)))
    msg.answer_rich.assert_awaited_once()
    msg.answer.assert_not_awaited()
    _, detail, feedback = msg.answer_rich.await_args.kwargs["rich_message"].blocks
    assert isinstance(detail, InputRichBlockPreformatted)
    assert detail.text == error
    assert isinstance(feedback.text, RichTextBold)
    assert any(
        isinstance(part, RichTextUrl) and part.url == "https://t.me/MisakaSisters" for part in feedback.text.text
    )


@pytest.mark.parametrize("hide_error", [False, True])
def test_inline_error_edits_rich_message_in_place(hide_error):
    cli = SimpleNamespace(edit_inline_text=AsyncMock())
    reporter = InlineStatusReporter(cli, "mid", t=_T(), user_config=_config(hide_error=hide_error))
    asyncio.run(reporter.report_error("上传", RuntimeError("[err]```")))
    asyncio.run(reporter.dismiss())
    if hide_error:
        cli.edit_inline_text.assert_not_awaited()
        return
    cli.edit_inline_text.assert_awaited_once()
    kwargs = cli.edit_inline_text.await_args.kwargs
    assert kwargs["inline_message_id"] == "mid"
    assert "text" not in kwargs and _no_preview(kwargs)
    detail = kwargs["rich_message"].blocks[1]
    assert isinstance(detail, InputRichBlockPreformatted)
    assert detail.text == "[err]```"


def test_identical_stage_frames_are_not_reedited():
    msg = _Msg()
    reporter = _reporter(msg)
    asyncio.run(reporter.report("下 载 中..."))
    asyncio.run(reporter.report("下 载 中..."))
    msg.edit_text.assert_awaited_once()
