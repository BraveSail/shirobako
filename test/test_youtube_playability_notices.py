"""YouTube playability failures are not downloader errors or successful previews."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from parsehub.errors import DownloadRefused, ParseError
from parsehub.provider_api import youtube_video

from i18n import t_
from plugins.parse import guest, inline, reporters
from services import parser

URL = "https://www.youtube.com/watch?v=example1234"
UNAVAILABLE = "YouTube 当前无法播放此视频。"
PRIVATE = "这是 YouTube 私享视频，当前账号没有观看权限。"
LOGIN = "YouTube 要求登录后才能观看此视频。"
AGE = "此 YouTube 视频有年龄限制。"


@pytest.fixture
def service(monkeypatch):
    gate = {}
    watch = AsyncMock(side_effect=lambda *_a, **_kw: ({"playabilityStatus": gate}, ""))
    fallback = AsyncMock(return_value={"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Please sign in"}})
    monkeypatch.setattr(youtube_video, "_fetch_watch_page", watch)
    monkeypatch.setattr(youtube_video, "_fetch_web_metadata", AsyncMock(return_value=(None, "offline")))
    monkeypatch.setattr(youtube_video, "_request_player", fallback)
    monkeypatch.setattr(parser, "pl_cfg", SimpleNamespace(roll_cookie=lambda _: None, roll_parser_proxy=lambda _: None))
    return gate, parser.ParseService(), watch, fallback


def test_primary_unavailability_controls_plain_and_rich_errors(service):
    gate, client, watch, fallback = service
    gate.update(status="ERROR", reason="视频无法播放")
    with pytest.raises(ParseError) as found:
        asyncio.run(client.parse(URL))
    error = found.value
    assert str(error) == f"解析错误: {UNAVAILABLE}"
    assert watch.await_count == fallback.await_count == 3  # This is a presentation change, not a retry change.
    assert "VISIONOS: LOGIN_REQUIRED" in str(error.__cause__)
    notice = reporters._error_notice(str, "解析", error)
    assert notice.blocks[1].text == UNAVAILABLE
    result = inline.build_error_result(t_["zh-hans"], error)
    assert result.description == UNAVAILABLE
    assert result.input_message_content.rich_message.blocks[0].text == f"解析失败\n\n{UNAVAILABLE}"


@pytest.mark.parametrize(("status", "reason", "subreason", "expected"), [
    ("LOGIN_REQUIRED", "This video is private", "", PRIVATE),
    ("LOGIN_REQUIRED", "Video unavailable", "This video is private.", PRIVATE),
    ("LOGIN_REQUIRED", "Please sign in", "", LOGIN),
    ("AGE_CHECK_REQUIRED", "Confirm your age", "", AGE),
    ("ERROR", "Video unavailable", "This is not a private video", UNAVAILABLE),
    ("LOGIN_REQUIRED", "This is a private video.", "", PRIVATE),
    ("LOGIN_REQUIRED", "This video is private. Sign in to continue.", "", PRIVATE),
    ("LOGIN_REQUIRED", "Sign in to confirm your age", "", AGE),
    ("LOGIN_REQUIRED", "This video is age-restricted", "", AGE),
    ("UNKNOWN_RESTRICTION", "synthetic internal diagnostic", "", UNAVAILABLE),
    ("LIVE_STREAM_OFFLINE", "Premieres in 23 hours", "", "YouTube · Premieres in 23 hours"),
    ("LIVE_STREAM_OFFLINE", "Premieres in 23 hours https://example.invalid/", "", "此 YouTube 直播当前未开播。"),
])
def test_playability_notices_require_evidence_from_the_primary_response(service, status, reason, subreason, expected):
    gate, client, _, _ = service
    gate.update(status=status, reason=reason, errorScreen={"playerErrorMessageRenderer": {
        "subreason": {"runs": [{"text": subreason}]},
    }})
    with pytest.raises(ParseError) as found:
        asyncio.run(client.parse(URL))
    assert reporters._error_notice(str, "解析", found.value).blocks[1].text == expected


def test_optional_error_screen_cannot_hide_explicit_private_reason(service):
    gate, client, _, _ = service
    gate.update(status="LOGIN_REQUIRED", reason="This video is private", errorScreen="not an object")
    with pytest.raises(ParseError) as found:
        asyncio.run(client.parse(URL))
    assert reporters._error_notice(str, "解析", found.value).blocks[1].text == PRIVATE


def test_fallback_login_is_not_an_account_error_when_watch_request_failed(service):
    _, client, watch, _ = service
    watch.side_effect = OSError("synthetic internal diagnostic https://example.invalid/")
    with pytest.raises(ParseError) as found:
        asyncio.run(client.parse(URL))
    error = found.value
    assert inline.build_error_result(str, error).description == "暂时无法读取 YouTube 播放信息。"
    assert "synthetic internal diagnostic" in str(error.__cause__)


@pytest.mark.parametrize(("status", "reason", "expected"), [
    ("LOGIN_REQUIRED", "This video is private", PRIVATE),
    ("AGE_CHECK_REQUIRED", "Confirm your age", AGE),
])
def test_fallback_can_report_an_explicit_content_restriction(service, status, reason, expected):
    gate, client, _, fallback = service
    gate.update(status="ERROR", reason="Video unavailable")
    fallback.return_value = {"playabilityStatus": {"status": status, "reason": reason}}
    with pytest.raises(ParseError) as found:
        asyncio.run(client.parse(URL))
    assert inline.build_error_result(str, found.value).description == expected


@pytest.mark.parametrize("hide_error", [False, True])
def test_guest_private_video_notice_respects_visibility_policy(service, monkeypatch, hide_error):
    gate, client, _, _ = service
    gate.update(status="LOGIN_REQUIRED", reason="This video is private")
    with pytest.raises(ParseError) as found:
        asyncio.run(client.parse(URL))

    @asynccontextmanager
    async def session():
        yield None

    monkeypatch.setattr(guest, "get_session", session)
    monkeypatch.setattr(guest, "SettingsService", lambda _: SimpleNamespace(
        get_config_by_user=AsyncMock(return_value=SimpleNamespace(hide_error=hide_error)),
    ))
    monkeypatch.setattr(guest, "persistent_cache", SimpleNamespace(get=AsyncMock(return_value=None)))
    monkeypatch.setattr(guest, "ParseService", lambda: SimpleNamespace(
        get_raw_url=AsyncMock(return_value=URL), parse=AsyncMock(side_effect=found.value),
    ))
    dest = SimpleNamespace(answer_guest_query=AsyncMock())
    asyncio.run(guest._answer(dest, "fixture", URL, 1, "zh-hans"))
    if hide_error:
        dest.answer_guest_query.assert_not_awaited()
    else:
        dest.answer_guest_query.assert_awaited_once()
        article = dest.answer_guest_query.await_args.args[1]
        assert article.description == PRIVATE
        assert article.input_message_content.rich_message.blocks[0].text == f"解析错误:\n\n{PRIVATE}"


def test_stream_attestation_still_has_a_separate_download_notice():
    reason = "YouTube 未通过本次取流校验，未下载视频。"
    assert reporters._error_notice(str, "下载", DownloadRefused(reason)).blocks[1].text == reason
