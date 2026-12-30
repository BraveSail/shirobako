"""Ensure every production i18n key is translated across all 16 locales."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from easy_ai18n._builder import Builder

from i18n import LANG_MAP, t_
from services.media import progress

ROOT = Path(__file__).resolve().parent.parent
I18N_DIR = ROOT / "i18n"
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def test_all_production_i18n_keys_exist_with_valid_placeholders():
    builder = Builder(
        sep=" ",
        func_names=["t_", "_t"],
        locales_dir=I18N_DIR,
        to_locales=list(LANG_MAP.keys()),
        source_locale="zh-hans",
        project_root=ROOT,
        exclude=["test", "lib/test", "scripts", "tools"],
    )
    entries = builder.extract_entries()
    assert entries, "expected production i18n entries"

    expected_locales = sorted(loc for loc in LANG_MAP if loc != "zh-hans")
    locales = {
        loc: yaml.safe_load((I18N_DIR / f"{loc}.yaml").read_text(encoding="utf-8")) or {}
        for loc in expected_locales
    }

    missing: list[str] = []
    bad_placeholders: list[str] = []
    cjk_leaks: list[str] = []
    for tid, entry in sorted(entries.items()):
        for loc, data in locales.items():
            if tid not in data:
                missing.append(f"{loc}:{tid} ({entry.text!r})")
                continue
            value = str(data[tid])
            for placeholder in entry.placeholders:
                if placeholder not in value:
                    bad_placeholders.append(f"{loc}:{tid} missing {placeholder} in {value!r}")
            if loc not in {"zh-hant", "ja-jp"} and _CJK_RE.search(value):
                cjk_leaks.append(f"{loc}:{tid} contains CJK: {value!r}")

    assert not missing, "Missing i18n keys:\n" + "\n".join(missing[:20])
    assert not bad_placeholders, "Broken i18n placeholders:\n" + "\n".join(bad_placeholders[:20])
    assert not cjk_leaks, "Untranslated CJK in non-zh/ja locales:\n" + "\n".join(cjk_leaks[:20])


def test_runtime_fstring_keys_resolve_in_japanese_and_english():
    assert progress(50, 100, "bytes", t_["ja-jp"]) == "ダウンロード中... | 50%"
    assert progress(50, 100, "bytes", t_["en-us"]) == "Downloading... | 50%"
    assert progress(50, 100, "bytes", t_["zh-hant"]) == "下載中... | 50%"
