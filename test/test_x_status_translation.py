"""Offline #t tests for native X DTOs and their dedicated translation cache."""

import asyncio
import json
from dataclasses import replace

import pytest
from parsehub.errors import TranslationUnavailable
from parsehub.types import ImageRef, MultimediaParseResult, Poll, PollOption
from parsehub.types.document import Block, paragraph
from parsehub.types.x_document import bind_x_attachments, document_from_x, replace_x_document_text
from parsehub.types.x_status import TextRun, XPost, XStatus, XTrending

from plugins import translate
from services.cache import CacheEntry, CacheMedia, CacheMediaType, CacheParseResult
from services.redis_client import cache_key

URL = "https://x.com/main/status/100"
LANG = "zh-hans"
LITERAL = "    原文 **粗體** [_連結](字面) ||\n> 不是引用 &amp;"
TRANSLATED = "    😀 **译文** [_链接](字面) ||\n> 不是引用 ~~&lt;&lt; &amp; @author"
TRANSLATED_RUNS = (
    TextRun("    😀 **译文** [_链接](字面) ||\n> 不是引用 ~~<< & "),
    TextRun("@author", "https://x.com/author"),
)


class TranslationClient:
    def __init__(self):
        self.calls = []
        self.responses = {
            "100": (
                TRANSLATED,
                {"user_mentions": [{"indices": [TRANSLATED.index("@"), len(TRANSLATED)], "screen_name": "author"}]},
            ),
            "200": ("回复译文", {}),
            "300": ("引用译文", {}),
        }

    async def translate_tweet(self, tweet_id, dst_lang):
        self.calls.append((tweet_id, dst_lang))
        await asyncio.sleep(0)  # Without deduplication both same-ID roles can miss together.
        return self.responses[tweet_id]


@pytest.fixture
def backend(monkeypatch):
    store = {}
    client = TranslationClient()

    async def get(key):
        return store.get(key)

    async def set_with_ttl(key, payload, ttl):
        assert isinstance(payload, str)
        assert ttl == 7 * 24 * 60 * 60
        store[key] = payload
        return True

    monkeypatch.setattr(translate, "get_optional", get)
    monkeypatch.setattr(translate, "set_with_ttl", set_with_ttl)
    monkeypatch.setattr(translate, "_build_twitter_client", lambda: client)
    return store, client


@pytest.fixture
def source():
    return MultimediaParseResult(
        content="旧通道的文本应原样保留",
        x_status=XStatus(
            main=XPost((TextRun(LITERAL, styles=("bold",)),), source_language="ko"),
            quoted=XPost(
                (TextRun("引用原文"),),
                author_name="引用作者",
                author_handle="quoted",
                author_url="https://x.com/quoted",
                poll_index=0,
                youtube=TextRun("YouTube 卡片", "https://youtu.be/example"),
                source_language="ja",
            ),
            trending=XTrending("趋势", "摘要", "https://x.com/i/trending/1", cover_index=0),
        ),
        media=[ImageRef(url="https://example.com/trending.jpg"), ImageRef(url="https://example.com/quoted.jpg")],
        quoted_media_count=1,
        quote_roles=["quoted"],
        quote_ids={"quoted": "300"},
        polls=[Poll(options=[PollOption("A", 2), PollOption("B", 1)], total_votes=3)],
    )


@pytest.mark.parametrize("warm", [False, True])
def test_article_keeps_full_body_and_translates_quoted_status(backend, warm):
    from parsehub.parsers.parser.twitter import TwitterParser
    from parsehub.provider_api.twitter import TwitterArticle, TwitterTweet
    from parsehub.types.serialize import result_from_cache_dict, result_to_cache_dict

    _, client = backend
    body = paragraph("Full Article **literal**")
    quote = TwitterTweet("300", "引用原文", author_name="Author", source_language="ja")
    tweet = TwitterTweet("100", "Teaser", article=TwitterArticle("Title", "Legacy article", blocks=(body,)),
                         quoted_status=quote, source_language="ko")
    source = asyncio.run(TwitterParser.media_parse(tweet))
    if warm:
        source = result_from_cache_dict(json.loads(json.dumps(result_to_cache_dict(source))))
    display = asyncio.run(translate.translate_for_display(source, URL, LANG))
    article_body, quoted = display.document.blocks
    assert article_body == body
    assert quoted.children == (
        Block("translation_note", language="ja"),
        Block("paragraph", role="x_body", runs=(TextRun("引用译文"),)),
    )
    assert display.x_status.main.translated is False
    assert source.document.blocks[-1].children[0].runs == (TextRun("引用原文"),)
    assert client.calls == [("300", "zh-cn")]


def test_quoted_article_body_is_never_marked_or_replaced(backend):
    from parsehub.parsers.parser.twitter import TwitterParser
    from parsehub.provider_api.twitter import TwitterArticle, TwitterTweet

    _, client = backend
    article_body = paragraph("Quoted Article **literal**")
    article = TwitterTweet(
        "300", "Article teaser", source_language="ja", article=TwitterArticle("Title", "Legacy", blocks=(article_body,)),
    )
    source = asyncio.run(TwitterParser.media_parse(TwitterTweet("100", "Main", quoted_status=article)))
    display = asyncio.run(translate.translate_for_display(source, URL, LANG))
    assert display.document.blocks[-1].children == (article_body,)
    assert client.calls == [("100", "zh-cn")]


def test_display_translates_only_native_text_runs(source, backend):
    _, client = backend
    status = source.x_status
    original_content = source.content
    displayed = asyncio.run(translate.translate_for_display(source, URL, LANG))

    assert displayed is not source
    assert displayed.x_status == replace(
        status,
        main=replace(status.main, segments=TRANSLATED_RUNS, translated=True),
        quoted=replace(status.quoted, segments=(TextRun("引用译文"),), translated=True),
    )
    assert displayed.content == source.content == original_content
    assert source.x_status is status
    assert status.main.segments == (TextRun(LITERAL, styles=("bold",)),)
    assert status.quoted.segments == (TextRun("引用原文"),)
    assert displayed.polls == source.polls
    assert displayed.media == source.media
    assert displayed.quoted_media_count == 1
    assert sorted(client.calls) == [("100", "zh-cn"), ("300", "zh-cn")]


def test_quote_translates_independently_when_main_fails(source, backend, monkeypatch):
    _, client = backend
    source.x_status = replace(source.x_status, reply=XPost((TextRun("回复原文"),)))
    source.quote_ids["reply"] = "200"
    initial = source.x_status

    async def run():
        all_started = asyncio.Event()
        seen = set()

        request = client.translate_tweet

        async def translate_tweet(tweet_id, dst_lang):
            seen.add(tweet_id)
            if seen == {"100", "200", "300"}:
                all_started.set()
            await all_started.wait()
            if tweet_id == "100":
                raise TranslationUnavailable("not available")
            return await request(tweet_id, dst_lang)

        monkeypatch.setattr(client, "translate_tweet", translate_tweet)
        return await asyncio.wait_for(translate.translate_for_display(source, URL, LANG), timeout=2)

    displayed = asyncio.run(run())
    assert displayed.x_status.main is initial.main
    assert displayed.x_status.reply == replace(initial.reply, segments=(TextRun("回复译文"),), translated=True)
    assert displayed.x_status.quoted == replace(initial.quoted, segments=(TextRun("引用译文"),), translated=True)
    reply, main, trending, quoted = document_from_x(displayed.x_status).blocks
    assert reply.children[:2] == (
        Block("translation_note"), Block("paragraph", runs=(TextRun("回复译文"),), role="x_body"),
    )
    assert main.kind == "paragraph" and main.runs == initial.main.segments
    assert trending.role == "trending"
    assert quoted.children[0] == Block("translation_note", language="ja")
    assert source.x_status is initial


@pytest.mark.parametrize(
    ("source_language", "locale"),
    [("zh", "zh-hans"), ("zh", "zh-hant"), ("ZH_cn", "zh-hans"), ("zh-Hant-TW", "zh-hant"),
     ("ja", "ja-jp"), ("en-GB", "en-us")],
)
def test_same_language_needs_no_translation_client_or_cache(source_language, locale, monkeypatch):
    status = XStatus(main=XPost((TextRun("Original"),), source_language=source_language))
    source = MultimediaParseResult(x_status=status)
    monkeypatch.setattr(translate, "_build_twitter_client", lambda: pytest.fail("unexpected translation client"))

    assert asyncio.run(translate.translate_for_display(source, URL, locale)) is source


@pytest.mark.parametrize("warm", [False, True])
def test_chinese_reply_keeps_mention_and_translates_only_japanese_parent(backend, warm):
    store, client = backend
    main = XPost((TextRun("@user", "https://x.com/user"), TextRun(" 中文回复")), source_language="zh")
    status = XStatus(
        main=main,
        reply=XPost((TextRun("日本語の投稿"),), source_language="ja"),
        quoted=XPost((TextRun("中文引用"),), source_language="zh-Hans"),
    )
    result = MultimediaParseResult(
        x_status=status, document=document_from_x(status), quote_ids={"reply": "200", "quoted": "300"},
    )
    if warm:
        # A prior same-language translation dropped the leading mention.
        key = cache_key("translate-runs", translate._RUNS_CACHE_VERSION, "100", "zh-cn")
        store[key] = translate._RUNS_CACHE.dump_json((TextRun("中文回复"),)).decode()
        entry = CacheEntry(parse_result=CacheParseResult(
            x_status=status, document=result.document, quote_ids=result.quote_ids,
        ))
        shown = asyncio.run(translate.translate_cache_entry(entry, URL, LANG)).parse_result
        assert entry.parse_result.x_status == status
    else:
        shown = asyncio.run(translate.translate_for_display(result, URL, LANG))

    assert client.calls == [("200", "zh-cn")]
    assert shown.x_status.main == main and shown.x_status.quoted == status.quoted
    parent, body, quoted = shown.document.blocks
    assert parent.children == (
        Block("translation_note", language="ja"), Block("paragraph", role="x_body", runs=(TextRun("回复译文"),)),
    )
    assert body.runs == main.segments
    assert quoted == result.document.blocks[-1]


@pytest.mark.parametrize("source_language", ["zh-Hant", "zh-TW", "und", ""])
def test_different_chinese_script_or_unknown_language_still_requests_translation(backend, source_language):
    _, client = backend
    status = XStatus(main=XPost((TextRun("原文"),), source_language=source_language))
    shown = asyncio.run(translate.translate_for_display(MultimediaParseResult(x_status=status), URL, LANG))
    assert client.calls == [("100", "zh-cn")]
    assert shown.x_status.main.translated


def test_same_text_with_different_runs_is_not_a_translation(backend):
    _, client = backend
    client.responses["100"] = ("same text", {})
    client.responses["300"] = (" \n", {})
    source = MultimediaParseResult(
        x_status=XStatus(main=XPost((TextRun("same text", styles=("bold",)),)),
                         quoted=XPost((TextRun("quoted original"),))),
        quote_ids={"quoted": "300"},
    )
    original = source.document = document_from_x(source.x_status)
    assert asyncio.run(translate.translate_for_display(source, URL, LANG)) is source
    assert source.x_status.main.translated is False
    assert source.x_status.quoted.translated is False
    assert source.document is original


def test_skips_roles_without_text_even_if_their_ids_exist(source, backend):
    _, client = backend
    source.x_status = replace(
        source.x_status,
        main=XPost((TextRun("  \n"),)),
        quoted=replace(source.x_status.quoted, segments=()),
    )
    source.quote_ids["reply"] = "200"  # No corresponding reply DTO.

    assert asyncio.run(translate.translate_for_display(source, URL, LANG)) is source
    assert client.calls == []


def test_distinct_roles_share_one_request_when_their_actual_id_matches(source, backend):
    _, client = backend
    source.x_status = replace(source.x_status, reply=XPost((TextRun("回复原文"),), author_handle="reply"))
    source.quote_ids["reply"] = source.quote_ids["quoted"]

    displayed = asyncio.run(translate.translate_for_display(source, URL, LANG))
    assert displayed.x_status.reply.segments == displayed.x_status.quoted.segments == (TextRun("引用译文"),)
    assert displayed.x_status.reply.author_handle == "reply"
    assert displayed.x_status.quoted.author_handle == "quoted"
    assert sorted(client.calls) == [("100", "zh-cn"), ("300", "zh-cn")]


def test_runs_cache_round_trips_without_reading_or_overwriting_legacy_markdown(source, backend):
    store, client = backend
    old_key = cache_key("translate", "100", "zh-cn")
    retired_key = cache_key("translate-runs", "v0", "100", "zh-cn")
    pre_decode_key = cache_key("translate-runs", "v1", "100", "zh-cn")
    other_language = cache_key("translate-runs", translate._RUNS_CACHE_VERSION, "100", "zh-tw")
    untouched = {
        old_key: "已有 Markdown 译文",
        retired_key: '[{"text":"过期结构"}]',
        pre_decode_key: '[{"text":"旧译文 ~~&lt;&lt;","url":"","styles":[]}]',
        other_language: '[{"text":"繁中譯文"}]',
    }
    store.update(untouched)

    first = asyncio.run(translate.translate_for_display(source, URL, LANG))
    assert store.keys() - untouched.keys() == {
        cache_key("translate-runs", translate._RUNS_CACHE_VERSION, "100", "zh-cn"),
        cache_key("translate-runs", translate._RUNS_CACHE_VERSION, "300", "zh-cn"),
    }
    assert [
        {"text": run.text, "url": run.url, "styles": list(run.styles)} for run in TRANSLATED_RUNS
    ] == json.loads(store[cache_key("translate-runs", translate._RUNS_CACHE_VERSION, "100", "zh-cn")])
    assert first.x_status.main.segments == TRANSLATED_RUNS

    second = asyncio.run(translate.translate_for_display(source, URL, LANG))
    assert second.x_status == first.x_status
    assert sorted(client.calls) == [("100", "zh-cn"), ("300", "zh-cn")]
    assert asyncio.run(translate.translate_tweet_markdown("https://x.com/i/article/100", LANG)) == store[old_key]
    assert {key: store[key] for key in untouched} == untouched
    assert len(client.calls) == 2


@pytest.mark.parametrize("stale", ['[broken JSON', '[{"url":"https://x.com","styles":[]} ]'])
def test_bad_native_cache_is_a_local_miss(source, backend, stale):
    store, client = backend
    legacy_key = cache_key("translate", "100", "zh-cn")
    store[legacy_key] = "旧方案"
    asyncio.run(translate.translate_for_display(source, URL, LANG))
    main_key = cache_key("translate-runs", translate._RUNS_CACHE_VERSION, "100", "zh-cn")
    assert main_key in store
    store[main_key] = stale
    client.calls.clear()

    displayed = asyncio.run(translate.translate_for_display(source, URL, LANG))
    assert displayed.x_status.main.segments == TRANSLATED_RUNS
    assert displayed.x_status.quoted.segments == (TextRun("引用译文"),)
    assert client.calls == [("100", "zh-cn")]
    assert store[legacy_key] == "旧方案"


@pytest.mark.parametrize("old_cache", [False, True])
def test_warm_file_id_entry_translates_a_copy_from_cached_runs(source, backend, old_cache):
    _, client = backend
    source.x_status = replace(source.x_status, reply=XPost((TextRun("回复原文"),), source_language="en"))
    source.quote_ids["reply"] = "200"
    article = paragraph("Article must stay literal **unsplit**")
    attachment = Block("media", index=1, url="https://example.com/quoted.jpg")
    source.document = bind_x_attachments(
        document_from_x(source.x_status), quoted=(attachment,), quoted_article=(article,),
    )
    original_document = source.document
    cold = asyncio.run(translate.translate_for_display(source, URL, LANG))
    assert source.document is original_document
    reply, note, main, trending, quoted = cold.document.blocks
    assert reply.children == (
        Block("translation_note", language="en"),
        Block("paragraph", runs=(TextRun("回复译文"),), role="x_body"),
    )
    assert note == Block("translation_note", language="ko")
    assert main.runs == TRANSLATED_RUNS
    assert trending == original_document.blocks[2]
    assert quoted.children == (
        article,
        Block("translation_note", language="ja"),
        Block("paragraph", runs=(TextRun("引用译文"),), role="x_body"),
        Block("poll", index=0),
        paragraph((source.x_status.quoted.youtube,)),
        attachment,
    )
    assert replace_x_document_text(cold.document, cold.x_status) == cold.document
    entry = CacheEntry(
        parse_result=CacheParseResult(
            x_status=source.x_status,
            document=original_document,
            content=source.content,
            author_name="Original author",
            tags=["original tag"],
            quote_ids=source.quote_ids,
            quoted_media_count=1,
            polls=[{"options": [{"text": "A", "count": 2}]}],
        ),
        media=[
            CacheMedia(type=CacheMediaType.PHOTO, file_id="trending"),
            CacheMedia(type=CacheMediaType.PHOTO, file_id="quoted"),
        ],
        rich=True,
    )
    data = entry.model_dump(mode="json")
    if old_cache:
        for role in ("main", "reply", "quoted"):
            post = data["parse_result"]["x_status"][role]
            del post["source_language"]
            del post["translated"]
    entry = CacheEntry.model_validate_json(json.dumps(data))
    original = entry.parse_result.model_dump()
    client.calls.clear()

    warm = asyncio.run(translate.translate_cache_entry(entry, URL, LANG))
    assert warm is not entry and warm.parse_result is not entry.parse_result
    assert isinstance(warm.parse_result, CacheParseResult)
    if old_cache:
        assert warm.parse_result.x_status is not None
        assert warm.parse_result.document is not None
        assert warm.parse_result.x_status.main.translated is True
        assert warm.parse_result.x_status.main.source_language == ""
        assert warm.parse_result.document.blocks[1] == Block("translation_note")
    else:
        assert warm.parse_result.x_status == cold.x_status
        assert warm.parse_result.document == cold.document
    assert CacheEntry.model_validate_json(warm.model_dump_json()).parse_result == warm.parse_result
    assert warm.parse_result.author_name == "Original author"
    assert warm.parse_result.tags == ["original tag"]
    assert warm.parse_result.content == entry.parse_result.content
    assert warm.parse_result.polls == entry.parse_result.polls
    assert warm.parse_result.quoted_media_count == 1
    assert warm.media == entry.media
    assert entry.parse_result.model_dump() == original
    assert asyncio.run(translate.translate_cache_entry(warm, URL, LANG)) is warm
    assert client.calls == []
