"""Container browser worker. Cookie values travel over private stdin and stdout."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Page
    from playwright.async_api._generated import SetCookieParam


@dataclass(frozen=True)
class Site:
    url: str
    domain: str
    identity: str
    required: tuple[str, ...]


SITES = {
    "youtube": Site("https://www.youtube.com/", "youtube.com", "", ("LOGIN_INFO",)),
    "instagram": Site("https://www.instagram.com/accounts/edit/", "instagram.com", "ds_user_id",
                      ("sessionid", "ds_user_id")),
    "threads": Site("https://www.threads.com/", "threads.com", "ds_user_id", ("sessionid", "ds_user_id")),
    "facebook": Site("https://www.facebook.com/settings/", "facebook.com", "c_user", ("c_user", "xs")),
}

# Keep the domain mapping used by the host YouTube refresher. Meta credentials
# are scoped to their own service and are never copied between contexts.
GOOGLE_COOKIES = frozenset({
    "SID", "HSID", "SSID", "APISID", "SAPISID", "LSID", "OSID", "SIDCC", "__Secure-1PSID", "__Secure-3PSID",
    "__Secure-1PAPISID", "__Secure-3PAPISID", "__Secure-1PSIDTS", "__Secure-3PSIDTS", "__Secure-1PSIDCC",
    "__Secure-3PSIDCC", "ACCOUNT_CHOOSER", "NID", "AEC", "SOCS", "CONSENT", "SEARCH_SAMESITE", "__Host-GAPS", "LSOLH",
})
YOUTUBE_AUTH = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")
_BLOCKED_PATHS = frozenset({"login", "checkpoint", "challenge", "consent", "privacyflow", "disabled"})
_META_VIEWER = r"""id => {
    try {
        const viewer = window.require?.('CurrentUserInitialData');
        if (viewer && [viewer.USER_ID, viewer.ACCOUNT_ID, viewer.IG_USER_ID]
                .some(value => String(value) === id)) return true;
    } catch {}
    try {
        if (String(window.require?.('PolarisViewer')?.id) === id) return true;
    } catch {}
    for (const script of document.querySelectorAll('script[type="application/json"]')) {
        const text = script.textContent;
        if (!text.includes('CurrentUserInitialData')) continue;
        const viewer = /"CurrentUserInitialData"\s*,\s*\[\]\s*,\s*(\{[^{}]*\})/.exec(text);
        if (!viewer) continue;
        try {
            const data = JSON.parse(viewer[1]);
            if ([data.USER_ID, data.ACCOUNT_ID, data.IG_USER_ID].some(value => String(value) === id)) return true;
        } catch {}
    }
    return false;
}"""


def has_seed(platform: str, cookies: dict[str, str]) -> bool:
    site = SITES[platform]
    if not all(cookies.get(name) for name in site.required):
        return False
    if site.identity:
        identity = cookies[site.identity]
        return identity.isascii() and identity.isdecimal() and identity != "0"
    return any(cookies.get(name) for name in YOUTUBE_AUTH)


def accepts_update(platform: str, old: dict[str, str], new: dict[str, str]) -> bool:
    if not has_seed(platform, new):
        return False
    identity = SITES[platform].identity
    if identity:
        return new[identity] == old[identity]
    return all(new.get(name) for name in GOOGLE_COOKIES & old.keys())


def is_site_page(platform: str, url: str) -> bool:
    site = SITES[platform]
    parts = urlsplit(url)
    host = parts.hostname or ""
    return parts.scheme == "https" and (
        host == site.domain or host.endswith("." + site.domain)
    ) and _BLOCKED_PATHS.isdisjoint(parts.path.lower().replace(".", "/").split("/"))


async def _seed_cookies(platform: str, context: BrowserContext, seeds: dict[str, str]) -> None:
    site = SITES[platform]
    cookies: list[SetCookieParam] = []
    for name, value in seeds.items():
        domains = [site.domain]
        if platform == "youtube" and name in GOOGLE_COOKIES:
            domains.insert(0, "google.com")
        for domain in domains:
            cookies.append({
                "name": name, "value": value, "path": "/", "secure": True,
                "domain": ("www." if name.startswith("__Host-") else ".") + domain,
                "sameSite": "None" if len(domains) == 2 else "Lax",
            })
    await context.add_cookies(cookies)


async def _collect_cookies(
    platform: str, context: BrowserContext, page: Page, seeds: dict[str, str], *, reload: bool = False,
) -> dict[str, str]:
    site = SITES[platform]
    if reload:
        response = await page.reload(wait_until="domcontentloaded", timeout=55_000)
    else:
        response = await page.goto(site.url, wait_until="domcontentloaded", timeout=55_000)
    if not response or not response.ok or not is_site_page(platform, page.url):
        return {}
    if platform == "youtube":
        await page.wait_for_function("() => window.ytcfg?.get?.('LOGGED_IN') === true", timeout=12_000)
        # Keep the authenticated history tab open and reload it on later cycles.
        if urlsplit(page.url).path.rstrip("/") != "/feed/history":
            response = await page.goto(
                "https://www.youtube.com/feed/history", wait_until="domcontentloaded", timeout=35_000,
            )
            if not response or not response.ok or not is_site_page(platform, page.url):
                return {}
            await page.wait_for_function("() => window.ytcfg?.get?.('LOGGED_IN') === true", timeout=12_000)
        domains = ["https://www.google.com/", site.url]
    else:
        await page.wait_for_function(_META_VIEWER, arg=seeds[site.identity], timeout=12_000)
        domains = [site.url]
    # Allow the authenticated page's own startup requests to complete.
    await asyncio.sleep(3)
    if not is_site_page(platform, page.url):
        return {}
    values: dict[str, str] = {}
    for domain in domains:
        for cookie in await context.cookies(domain):
            # Prefer YouTube-domain values, retaining Google-only cookies for the next refresh.
            if cookie["value"]:
                values[cookie["name"]] = cookie["value"]
    return values if accepts_update(platform, seeds, values) else {}


def seed_digest(seed: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(seed, sort_keys=True).encode()).hexdigest()


class PersistentTab:
    """Keep the browser's cookies and site storage between refreshes."""

    def __init__(self, platform: str, context: BrowserContext, marker: Path) -> None:
        self.platform = platform
        self.context = context
        self.marker = marker
        self.page: Page | None = None
        self.saved: dict[str, str] = json.loads(marker.read_text()) if marker.exists() else {}

    def save_seed_state(self, state: dict[str, str]) -> None:
        pending = self.marker.with_suffix(".tmp")
        pending.write_text(json.dumps(state))
        pending.replace(self.marker)
        self.saved = state

    async def refresh(self, seed: dict[str, str]) -> dict[str, str]:
        digest = seed_digest(seed)
        changed = digest not in self.saved.values()
        first_visit = self.page is None or self.page.is_closed()
        if first_visit:
            self.page = next(iter(self.context.pages), None) or await self.context.new_page()
        assert self.page is not None
        # Chromium can drop session-only cookies when the browser process stops.
        # Restore the last verified seed once on startup if the profile lost it.
        restore = False
        if first_visit and self.saved.get("verified") == digest:
            urls = [SITES[self.platform].url]
            if self.platform == "youtube":
                urls.insert(0, "https://www.google.com/")
            existing = {c["name"]: c["value"] for c in await self.context.cookies(urls)}
            restore = not has_seed(self.platform, existing)
        if changed or restore:
            await self.context.clear_cookies()
            await _seed_cookies(self.platform, self.context, seed)
            if changed:
                self.save_seed_state({"applied": digest})
        reload = not (first_visit or changed) and is_site_page(self.platform, self.page.url)
        fresh = await _collect_cookies(self.platform, self.context, self.page, seed, reload=reload)
        if fresh:
            state = {"applied": digest, "verified": seed_digest(fresh)}
            if self.saved != state:
                self.save_seed_state(state)
        return fresh


async def _run_profile(platform: str, profile: Path) -> None:
    from playwright.async_api import Error as PlaywrightError
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        context = await playwright.chromium.launch_persistent_context(
            profile, executable_path="/usr/bin/chromium", locale="en-US",
        )
        try:
            tab = PersistentTab(platform, context, profile / "shirobako-cookie-state.json")
            while line := await asyncio.to_thread(sys.stdin.buffer.readline, 256 * 1024 + 1):
                seed = json.loads(line)
                if not has_seed(platform, seed):
                    raise ValueError("Invalid cookie seed")
                try:
                    result = await tab.refresh(seed)
                except PlaywrightError:
                    if not context.pages or tab.page is None or tab.page.is_closed():
                        raise
                    result = {}
                print(json.dumps(result), flush=True)
        finally:
            await context.close()


def main() -> int:
    os.umask(0o077)
    try:
        platform, profile = sys.argv[1:]
        asyncio.run(_run_profile(platform, Path(profile)))
    except (Exception, asyncio.CancelledError):
        # Browser errors can quote credentials and header values.
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
