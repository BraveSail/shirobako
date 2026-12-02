"""Localize native translation annotations without parsing message text."""

from babel import Locale
from babel.core import get_global, parse_locale
from pyrogram.types import InputRichBlockParagraph

from i18n import LANG_MAP, t_

_NO_LANGUAGE = frozenset({"und", "zxx", "mul", "mis"})


def _language_name(source: str, locale: str) -> str:
    try:
        code, _, script = parse_locale(source.replace("_", "-"), sep="-")[:3]
    except ValueError:
        return ""
    if code in _NO_LANGUAGE:
        return ""
    code = get_global("language_aliases").get(code, code)
    names = Locale.parse(locale, sep="-").languages
    return (names.get(f"{code}_{script}") if script else None) or names.get(code, "")


def translation_note(source: str, lang: str) -> InputRichBlockParagraph:
    locale = lang if lang in LANG_MAP else "zh-hans"
    _t = t_[locale]
    if language := _language_name(source, locale):
        return InputRichBlockParagraph(_t(f"（翻译自 {language}）"))
    return InputRichBlockParagraph(_t("（已翻译）"))