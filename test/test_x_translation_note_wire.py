"""Source-language notes through the real native X delivery and Telegram codec."""

import asyncio
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from babel import Locale
from parsehub.types import MultimediaParseResult, Platform
from parsehub.types.x_document import document_from_x
from parsehub.types.x_status import TextRun, XPost, XStatus
from pyrogram.raw import types as tl
from pyrogram.raw.core import TLObject
from pyrogram.types import InputRichMessage

from i18n import LANG_MAP
from plugins import translate
from plugins.parse import inline_rich
from repo.settings.schema import DEFAULT_SETTINGS_CONFIG

URL = "https://x.com/example/status/100"
LABEL_KEY = "c7939381812e"
FALLBACK_KEY = "9f4109b135c3"


def _text(value):
    if isinstance(value, list):
        return "".join(map(_text, value))
    if isinstance(value, tl.TextPlain):
        return value.text
    if isinstance(value, TLObject):
        return "".join(_text(getattr(value, name, None)) for name in value.__slots__)
    return ""


async def _wire(result, lang):
    blocks = inline_rich.build_delivery_blocks(result, config=DEFAULT_SETTINGS_CONFIG, raw_url=URL, lang=lang)
    encoded = BytesIO((await InputRichMessage(blocks=blocks).write(client=None)).write())
    decoded = TLObject.read(encoded)
    assert encoded.read() == b""
    return decoded.blocks


def _result(language, *, document=True, translated=True):
    status = XStatus(main=XPost((TextRun("正文 ~~<<"),), source_language=language, translated=translated))
    result = MultimediaParseResult(content="must not reparse legacy body", x_status=status,
                                   document=document_from_x(status) if document else None, media=[])
    result.raw_url, result.platform = URL, Platform.TWITTER
    return result


def _expected(lang, language):
    if lang == "zh-hans":
        return f"（翻译自 {language}）" if language else "（已翻译）"
    path = Path(__file__).resolve().parents[1] / "i18n" / f"{lang}.yaml"
    catalog = yaml.safe_load(path.read_text(encoding="utf-8"))
    return catalog[LABEL_KEY].format(language=language) if language else catalog[FALLBACK_KEY]


@pytest.mark.parametrize("lang", LANG_MAP)
def test_localized_source_language_line_in_tl_for_every_locale(lang):
    name = Locale.parse(lang, sep="-").languages["ja"]
    blocks = asyncio.run(_wire(_result("ja"), lang))
    paragraphs = [_text(block) for block in blocks if isinstance(block, tl.PageBlockParagraph)]
    pos = paragraphs.index("正文 ~~<<")
    assert pos > 0 and paragraphs[pos - 1] == _expected(lang, name)


@pytest.mark.parametrize("source", ["", "und", "qme", "zxx", "invalid!locale"])
def test_unknown_source_is_localized_without_a_guessed_language(source):
    blocks = asyncio.run(_wire(_result(source), "en-us"))
    paragraphs = [_text(block) for block in blocks if isinstance(block, tl.PageBlockParagraph)]
    assert paragraphs[:2] == ["(Translated)", "正文 ~~<<"]


def test_status_only_also_has_native_note_but_original_has_none():
    fallback = asyncio.run(_wire(_result("ko-KR", document=False), "zh-hans"))
    assert [_text(block) for block in fallback if isinstance(block, tl.PageBlockParagraph)][:2] == [
        "（翻译自 韩语）", "正文 ~~<<",
    ]
    original = asyncio.run(_wire(_result("ko", translated=False), "zh-hans"))
    assert "翻译自" not in _text(original)


def test_translation_replay_cold_and_warm_preserves_literal_symbols(monkeypatch):
    result = _result("ko", translated=False)
    cached = {}
    calls = []

    async def get(key):
        return cached.get(key)

    async def put(key, value, _ttl):
        cached[key] = value

    async def request(tweet_id, lang):
        calls.append((tweet_id, lang))
        return "只能努力画了啦~~&lt;&lt; **原样**", {}

    monkeypatch.setattr(translate, "_build_twitter_client", lambda: SimpleNamespace(translate_tweet=request))
    monkeypatch.setattr(translate, "get_optional", get)
    monkeypatch.setattr(translate, "set_with_ttl", put)

    async def run():
        cold = await translate.translate_for_display(result, URL, "zh-hans")
        warm = await translate.translate_for_display(result, URL, "zh-hans")
        return await _wire(cold, "zh-hans"), await _wire(warm, "zh-hans")

    cold, warm = asyncio.run(run())
    assert calls == [("100", "zh-cn")]
    assert [block.write() for block in cold] == [block.write() for block in warm]
    assert [_text(block) for block in cold if isinstance(block, tl.PageBlockParagraph)][:2] == [
        "（翻译自 韩语）", "只能努力画了啦~~<< **原样**",
    ]
    assert not result.x_status.main.translated
