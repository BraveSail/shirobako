import asyncio
import json
import shutil
import stat
import subprocess
from unittest.mock import AsyncMock, Mock

import yaml

from scripts import cookie_refresh_browser as browser
from services import cookie_refresh as refresh

YOUTUBE = {"LOGIN_INFO": "fixture-yt", "SAPISID": "fixture-google", "SID": "fixture-long"}
INSTAGRAM = {"sessionid": "fixture-ig", "ds_user_id": "12"}
THREADS = {"sessionid": "fixture-threads", "ds_user_id": "34"}
FACEBOOK = {"c_user": "56", "xs": "fixture-fb"}


def _cookie(values):
    return "; ".join(f"{key}={value}" for key, value in values.items())


def test_cycle_updates_only_verified_platforms_and_keeps_concurrent_settings(tmp_path, monkeypatch):
    path = tmp_path / "platform_config.yaml"
    initial = {
        "platforms": {
            "youtube": {"cookies": [_cookie(YOUTUBE), "LOGIN_INFO=alternate"], "disable_parser_proxy": True},
            "instagram": {"cookies": [_cookie(INSTAGRAM)]},
            "threads": {"cookies": [_cookie(THREADS)]},
            "facebook": {"cookies": []},
            "twitter": {"cookies": ["auth_token=unrelated"]},
        }
    }
    path.write_text(yaml.safe_dump(initial))
    new_yt = YOUTUBE | {"LOGIN_INFO": "fixture-yt-renewed"}
    tabs = {name: Mock(refresh=AsyncMock(return_value={}), close=AsyncMock()) for name in browser.SITES}

    async def fetch_youtube(seed):
        assert seed == YOUTUBE
        current = yaml.safe_load(path.read_text())
        current["platforms"]["twitter"]["disable_parser_proxy"] = True
        path.write_text(yaml.safe_dump(current))
        return new_yt

    tabs["youtube"].refresh.side_effect = fetch_youtube
    tabs["threads"].refresh.return_value = {"sessionid": "wrong", "ds_user_id": "99"}
    results = asyncio.run(refresh.refresh_once(tmp_path, refresh.RefreshSettings(), tabs))
    assert results == dict(youtube="updated", instagram="session_unconfirmed",
                           threads="session_unconfirmed", facebook="missing_session")
    saved = yaml.safe_load(path.read_text())["platforms"]
    assert saved["youtube"] == {"cookies": [_cookie(new_yt), "LOGIN_INFO=alternate"], "disable_parser_proxy": True}
    assert saved["twitter"]["disable_parser_proxy"]
    for key in ("instagram", "threads", "facebook"):
        assert saved[key] == initial["platforms"][key]
    status = (tmp_path / "cookie_refresh_status.json").read_text()
    assert "fixture" not in status and json.loads(status)["threads"]["retry_after"] > 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "platform_config.before-cookie-refresh.yaml").stat().st_mode) == 0o600

    tabs["youtube"].refresh = AsyncMock(return_value=new_yt)
    results = asyncio.run(refresh.refresh_once(tmp_path, refresh.RefreshSettings(), tabs))
    assert results == dict(youtube="verified", instagram="cooldown", threads="cooldown", facebook="missing_session")
    tabs["youtube"].refresh.assert_awaited_once_with(new_yt)
    tabs["instagram"].refresh.assert_awaited_once_with(INSTAGRAM)
    tabs["threads"].refresh.assert_awaited_once_with(THREADS)
    tabs["facebook"].refresh.assert_not_awaited()

    new_instagram = INSTAGRAM | {"sessionid": "fresh-user-seed"}
    saved["instagram"]["cookies"] = [_cookie(new_instagram)]
    path.write_text(yaml.safe_dump({"platforms": saved}))
    tabs["instagram"].refresh.return_value = new_instagram
    outcomes = asyncio.run(refresh.refresh_once(tmp_path, refresh.RefreshSettings(), tabs))
    assert outcomes["instagram"] == "verified"
    tabs["instagram"].refresh.assert_awaited_with(new_instagram)


def test_instagram_reloads_same_tab_and_accepts_rotated_and_manual_seeds(tmp_path, monkeypatch):
    page = Mock(url=browser.SITES["instagram"].url, is_closed=Mock(return_value=False))
    context = Mock(pages=[page], cookies=AsyncMock(return_value=[]), clear_cookies=AsyncMock(),
                   add_cookies=AsyncMock())
    rotated = INSTAGRAM | {"sessionid": "browser-rotation"}
    manual = INSTAGRAM | {"sessionid": "operator-replacement"}
    collect = AsyncMock(side_effect=[rotated, rotated, manual])
    monkeypatch.setattr(browser, "_collect_cookies", collect)
    marker = tmp_path / "input-state.json"
    tab = browser.PersistentTab("instagram", context, marker)

    async def exercise():
        assert await tab.refresh(INSTAGRAM) == rotated
        assert await tab.refresh(rotated) == rotated
        assert context.add_cookies.await_count == 1
        assert await tab.refresh(manual) == manual

    asyncio.run(exercise())
    assert [call.args[2] for call in collect.await_args_list] == [page, page, page]
    assert [call.kwargs["reload"] for call in collect.await_args_list] == [False, True, False]
    assert context.add_cookies.await_count == 2
    assert "operator-replacement" not in marker.read_text()


def test_session_gates_reject_login_pages_changed_accounts_and_missing_long_term_cookie():
    assert not browser.is_site_page("instagram", "https://www.instagram.com/accounts/login/")
    assert not browser.is_site_page("facebook", "https://www.facebook.com/checkpoint/")
    assert not browser.is_site_page("threads", "https://www.threads.com.example.org/")
    assert browser.is_site_page("threads", "https://www.threads.com/")
    assert not browser.accepts_update("youtube", YOUTUBE, {k: v for k, v in YOUTUBE.items() if k != "SID"})
    assert not browser.accepts_update("facebook", FACEBOOK, FACEBOOK | {"c_user": "99"})


def test_instagram_viewer_uses_provider_identity():
    runtime = shutil.which("node") or shutil.which("bun")
    assert runtime
    subprocess.run([
        runtime, "-e",
        """
        globalThis.document = { querySelectorAll: () => [] };
        globalThis.window = {
            require(name) {
                if (name === 'CurrentUserInitialData') return { USER_ID: '0' };
                if (name === 'PolarisViewer') return { id: '12' };
                throw new Error('unknown module');
            },
        };
        const verify = (""" + browser._META_VIEWER + """);
        if (!verify('12') || verify('34')) process.exit(1);
        """,
    ], check=True, timeout=10)
