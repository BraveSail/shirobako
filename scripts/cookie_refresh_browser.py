"""Container browser worker. Cookie values travel over private stdin and stdout."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page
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


async def _visit(
    platform: str, context: BrowserContext, page: Page, seeds: dict[str, str],
) -> dict[str, str]:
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

    response = await page.goto(site.url, wait_until="domcontentloaded", timeout=55_000)
    if not response or not response.ok or not is_site_page(platform, page.url):
        return {}
    if platform == "youtube":
        await page.wait_for_function("() => window.ytcfg?.get?.('LOGGED_IN') === true", timeout=12_000)
        # The existing host job visits the authenticated history page to renew the session.
        response = await page.goto("https://www.youtube.com/feed/history", wait_until="domcontentloaded", timeout=35_000)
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


async def refresh_tabs(browser: Browser, seeds: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    from playwright.async_api import Error as PlaywrightError

    async def refresh(platform: str) -> tuple[str, dict[str, str]]:
        context = await browser.new_context(locale="en-US")
        try:
            page = await context.new_page()
            if has_seed(platform, seeds[platform]):
                return platform, await _visit(platform, context, page, seeds[platform])
            return platform, {}
        except PlaywrightError:
            return platform, {}
        finally:
            await context.close()

    return dict(await asyncio.gather(*(refresh(platform) for platform in seeds)))


async def _run(seeds: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    from playwright.async_api import async_playwright

    # Gracefully close the browser when the parent stops or times out.
    task = asyncio.current_task()
    if task is not None:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path="/usr/bin/chromium")
        try:
            return await refresh_tabs(browser, seeds)
        finally:
            await browser.close()


def main() -> int:
    try:
        seeds = json.loads(sys.stdin.buffer.read(256 * 1024 + 1))
        print(json.dumps(asyncio.run(_run(seeds))))
    except (Exception, asyncio.CancelledError):
        # Browser errors can quote credentials and header values.
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
