import asyncio
import json
import shutil
import stat
import subprocess
from unittest.mock import AsyncMock

import yaml

from scripts import cookie_refresh_browser as browser
from services import cookie_refresh as refresh

YOUTUBE = {"LOGIN_INFO": "fixture-yt", "SAPISID": "fixture-google", "SID": "fixture-long"}
INSTAGRAM = {"sessionid": "fixture-ig", "ds_user_id": "12"}
THREADS = {"sessionid": "fixture-threads", "ds_user_id": "34"}
FACEBOOK = {"c_user": "56", "xs": "fixture-fb"}


def _cookie(values):
    return "; ".join(f"{key}={value}" for key, value in values.items())


def test_refresh_four_tabs_preserves_separate_sessions(monkeypatch):
    class Browser:
        def __init__(self):
            self.contexts = []

        async def new_context(self, *, locale):
            context = AsyncMock()
            self.contexts.append(context)
            return context

    fake = Browser()
    visit = AsyncMock(side_effect=lambda name, context, page, seed: seed)
    monkeypatch.setattr(browser, "_visit", visit)
    seeds = dict(youtube=YOUTUBE, instagram=INSTAGRAM, threads=THREADS, facebook=FACEBOOK)
    assert asyncio.run(browser.refresh_tabs(fake, seeds)) == seeds
    assert len(fake.contexts) == 4
    assert all(ctx.new_page.await_count == ctx.close.await_count == 1 for ctx in fake.contexts)
    assert {call.args[0]: call.args[3] for call in visit.await_args_list} == seeds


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

    async def fetch(seeds):
        assert seeds == dict(youtube=YOUTUBE, instagram=INSTAGRAM, threads=THREADS, facebook={})
        current = yaml.safe_load(path.read_text())
        current["platforms"]["twitter"]["disable_parser_proxy"] = True
        path.write_text(yaml.safe_dump(current))
        return {"youtube": new_yt, "instagram": {}, "threads": {"sessionid": "wrong", "ds_user_id": "99"}}

    monkeypatch.setattr(refresh, "_browser", AsyncMock(side_effect=fetch))
    results = asyncio.run(refresh.refresh_once(tmp_path, refresh.RefreshSettings()))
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

    fetch_again = AsyncMock(return_value={"youtube": new_yt})
    monkeypatch.setattr(refresh, "_browser", fetch_again)
    results = asyncio.run(refresh.refresh_once(tmp_path, refresh.RefreshSettings()))
    assert results == dict(youtube="verified", instagram="cooldown", threads="cooldown", facebook="missing_session")
    fetch_again.assert_awaited_once_with(dict(youtube=new_yt, instagram={}, threads={}, facebook={}))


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
