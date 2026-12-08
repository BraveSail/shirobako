"""Schedule browser refreshes and publish verified cookies to the bot config."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import re
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any, Literal

import yaml
from parsehub.utils.helpers import SecretCookie
from pydantic import BaseModel, ConfigDict, Field

from log import logger
from scripts.cookie_refresh_browser import SITES, accepts_update, has_seed, seed_digest

_BROWSER = Path(__file__).resolve().parents[1] / "scripts" / "cookie_refresh_browser.py"
_Platform = Literal["youtube", "instagram", "threads", "facebook"]
_COOKIE_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
_REFRESH_ERRORS = (OSError, ValueError, RuntimeError, TimeoutError, yaml.YAMLError)


class RefreshSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platforms: tuple[_Platform, ...] = ("youtube", "instagram", "threads", "facebook")
    interval_seconds: int = Field(default=180, ge=60)
    jitter_seconds: int = Field(default=420, ge=0)
    failure_cooldown_seconds: int = Field(default=3600, ge=60)


def _write_private(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
            file.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def _read_config(raw: bytes) -> dict[str, Any]:
    document = yaml.safe_load(raw)
    if not isinstance(document, dict) or not isinstance(document.get("platforms"), dict):
        raise ValueError("invalid platform config")
    return document


def _cookie_entries(document: dict[str, Any], platform: str) -> list[Any]:
    entry = document["platforms"].get(platform)
    cookies = entry.get("cookies") if isinstance(entry, dict) else None
    if isinstance(cookies, list):
        return list(cookies)
    return [cookies] if isinstance(cookies, str) else []


def _seeds(document: dict[str, Any], platforms: tuple[_Platform, ...]) -> dict[str, tuple[int, dict[str, str]]]:
    seeds = {}
    for name in platforms:
        for index, entry in enumerate(_cookie_entries(document, name)):
            if not isinstance(entry, str):
                continue
            try:
                seed = SecretCookie(entry).get_value() or {}
            except ValueError:
                continue
            if has_seed(name, seed):
                seeds[name] = (index, seed)
                break
    return seeds


def _save_updates(
    path: Path, old: dict[str, Any], seeds: dict[str, tuple[int, dict[str, str]]],
    updates: dict[str, dict[str, str]],
) -> dict[str, str]:
    if not updates:
        return {}
    before = path.read_bytes()
    current = _read_config(before)
    results = {}
    for name, fresh in updates.items():
        if name not in seeds or not isinstance(fresh, dict) or not all(
            isinstance(key, str) and _COOKIE_NAME.fullmatch(key) and isinstance(value, str)
            and not any(mark in value for mark in ";\r\n")
            for key, value in fresh.items()
        ):
            continue
        index, seed = seeds[name]
        if not accepts_update(name, seed, fresh):
            continue
        entries = _cookie_entries(current, name)
        if entries != _cookie_entries(old, name):
            results[name] = "changed_externally"
        elif fresh == seed:
            results[name] = "verified"
        else:
            entries[index] = "; ".join(f"{key}={value}" for key, value in fresh.items())
            current["platforms"][name]["cookies"] = entries
            results[name] = "updated"
    if "updated" in results.values():
        text = yaml.safe_dump(current, allow_unicode=True, sort_keys=False).encode()
        _write_private(path.with_name("platform_config.before-cookie-refresh.yaml"), before)
        if path.read_bytes() != before:
            return {name: "changed_externally" if status == "updated" else status for name, status in results.items()}
        _write_private(path, text)
    return results


async def _start_browser(directory: str, platform: str, profile: Path) -> asyncio.subprocess.Process:
    command = (sys.executable, "-I", "-B", str(_BROWSER), platform, str(profile))
    if os.name == "posix" and os.geteuid() == 0:
        import pwd

        account = pwd.getpwnam("nobody")
        os.chown(directory, account.pw_uid, account.pw_gid)
        os.chown(profile, account.pw_uid, account.pw_gid, follow_symlinks=False)
        # uvloop does not implement subprocess user/group keyword arguments.
        command = (
            "setpriv", f"--reuid={account.pw_uid}", f"--regid={account.pw_gid}",
            "--clear-groups", "--no-new-privs", "--", *command,
        )
    return await asyncio.create_subprocess_exec(
        *command, cwd=directory, start_new_session=os.name == "posix",
        env={"PATH": os.defpath, "TMPDIR": directory, "XDG_CONFIG_HOME": directory, "XDG_CACHE_HOME": directory},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=256 * 1024,
    )


class PersistentBrowser:
    def __init__(self, platform: str, root: Path) -> None:
        self.platform = platform
        self.root = root.resolve() / platform
        self.account: str | None = None
        self.process: asyncio.subprocess.Process | None = None
        self.workdir: tempfile.TemporaryDirectory[str] | None = None

    async def close(self) -> None:
        process, self.process = self.process, None
        directory, self.workdir = self.workdir, None
        try:
            if process is not None:
                assert process.stdin is not None
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), 8)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        if os.name == "posix":
                            os.killpg(process.pid, signal.SIGKILL)
                        else:
                            process.kill()
                    await process.wait()
        finally:
            if directory is not None:
                directory.cleanup()

    async def refresh(self, seed: dict[str, str]) -> dict[str, str]:
        identity = SITES[self.platform].identity
        account = hashlib.sha256(seed[identity].encode()).hexdigest() if identity else "default"
        try:
            if self.process is None or self.process.returncode is not None or self.account != account:
                await self.close()
                self.root.mkdir(parents=True, exist_ok=True, mode=0o711)
                profile = self.root / account
                profile.mkdir(exist_ok=True, mode=0o700)
                if profile.is_symlink() or profile.stat().st_mode & 0o077:
                    raise ValueError("Cookie browser profile must be private")
                self.workdir = tempfile.TemporaryDirectory(prefix="cookie-refresh-")
                self.process = await _start_browser(self.workdir.name, self.platform, profile)
                self.account = account

            process = self.process
            assert process.stdin is not None and process.stdout is not None
            async with asyncio.timeout(145):
                process.stdin.write(json.dumps(seed).encode() + b"\n")
                await process.stdin.drain()
                out = await process.stdout.readline()
            if not out:
                raise RuntimeError("Cookie browser worker exited")
            result = json.loads(out)
            if not isinstance(result, dict):
                raise ValueError("Invalid cookie browser result")
            return result
        except (*_REFRESH_ERRORS, asyncio.CancelledError):
            await self.close()
            raise


async def refresh_once(
    config_dir: Path, settings: RefreshSettings, browsers: dict[str, PersistentBrowser],
) -> dict[str, str]:
    platform_path = config_dir / "platform_config.yaml"
    state_path = config_dir / "cookie_refresh_status.json"
    old = _read_config(platform_path.read_bytes())
    try:
        state = json.loads(state_path.read_bytes())
    except FileNotFoundError:
        state = {}
    now = int(time.time())
    seeds = _seeds(old, settings.platforms)
    eligible = {
        name: seed for name, seed in seeds.items()
        if state.get(name, {}).get("retry_after", 0) <= now
        or state.get(name, {}).get("seed_sha256") != seed_digest(seed[1])
    }
    outcomes = {name: "cooldown" if name in seeds else "missing_session" for name in settings.platforms}
    outcomes.update(dict.fromkeys(eligible, "session_unconfirmed"))

    async def collect(name: str, seed: dict[str, str]) -> tuple[str, dict[str, str]]:
        try:
            return name, await browsers[name].refresh(seed)
        except _REFRESH_ERRORS:
            outcomes[name] = "refresh_error"
            return name, {}

    results = await asyncio.gather(*(collect(name, seed) for name, (_, seed) in eligible.items()))
    updates = {name: value for name, value in results if value}
    try:
        outcomes.update(_save_updates(platform_path, old, eligible, updates))
    except _REFRESH_ERRORS:
        outcomes.update(dict.fromkeys(updates, "refresh_error"))
    for name, status in outcomes.items():
        if status != "cooldown":
            failed = status in {"session_unconfirmed", "refresh_error"}
            state[name] = {
                "status": status, "checked_at": int(time.time()),
                "retry_after": int(time.time()) + settings.failure_cooldown_seconds if failed else 0,
            }
            if name in seeds:
                state[name]["seed_sha256"] = seed_digest(updates[name] if status == "updated" else seeds[name][1])
    await asyncio.gather(*(browser.close() for name, browser in browsers.items() if name not in seeds))
    _write_private(state_path, json.dumps(state).encode())
    return outcomes


async def run_cookie_refresh(config_dir: Path, notify_youtube_failure: Callable[[], Awaitable[None]]) -> None:
    settings_path = config_dir / "cookie_refresh.yaml"
    profile_root = Path(os.environ.get("COOKIE_REFRESH_PROFILE_DIR") or config_dir.parent / "cookie-browser")
    browsers = {platform: PersistentBrowser(platform, profile_root) for platform in SITES}
    try:
        while True:
            delay = 30.0
            try:
                if settings_path.is_file():
                    settings = RefreshSettings.model_validate(yaml.safe_load(settings_path.read_bytes()))
                    delay = settings.interval_seconds + random.uniform(0, settings.jitter_seconds)
                    if settings.platforms:
                        outcomes = await refresh_once(config_dir, settings, browsers)
                        logger.info("Cookie refresh {}", " ".join(f"{name}={status}" for name, status in outcomes.items()))
                        if outcomes.get("youtube") in {"session_unconfirmed", "refresh_error"}:
                            await notify_youtube_failure()
                    else:
                        await asyncio.gather(*(browser.close() for browser in browsers.values()))
                else:
                    await asyncio.gather(*(browser.close() for browser in browsers.values()))
            except Exception as exc:
                logger.warning("Cookie refresh task: {}", type(exc).__name__)
            await asyncio.sleep(delay)
    finally:
        await asyncio.gather(*(browser.close() for browser in browsers.values()))
