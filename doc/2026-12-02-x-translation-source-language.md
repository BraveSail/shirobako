# X `#t` translation text and source-language notes

## phase0 — Reproduce

A translated X post displayed `~~&lt;&lt;` as literal text, although its untranslated version displayed `~~<<`. Offline replay with Telegram’s actual TL types located the difference in the native X translation runs, before delivery, not in Markdown or Telegram rendering.

## phase1 — Decode at the source boundary

Resolve the platform's entity spans against the original string, then decode `&amp;`, `&lt;` and `&gt;` once in literal slices. Leave other entities and formatting markers literal. Version the native translated-run cache independently so previously escaped data is not read as new while unrelated entries and file IDs remain reusable.

## phase2 — Source-language note

Carry `legacy.lang` from each X post, reply and quote without another upstream request. Only a body actually replaced with a translation receives a native note immediately above it. Translate the UI template and language display name at render time; for example, `（翻译自 日语）` or `(Translated from Korean)`. A missing or unrecognized source uses a localized `(Translated)` without guessing. Preserve the existing behavior of `replace_x_document_text` when called without any note marker.

## phase3 — Verify

Both offline suites pass in the Python 3.12 functional-test image (1,142 bot tests and 1,372 library tests, no skips or expected failures). Native TL tests cover all 17 UI locales, cold and warm translation caches, unknown sources, the original-message control and the status-only native path. The Korean incident fixture replays with `（翻译自 韩语）` and `~~<<`; cold and warm TL bytes agree. The lockfile, syntax and Ruff checks on changed Python files pass.
