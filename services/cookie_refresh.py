"""Schedule browser refreshes and publish verified cookies to the bot config."""

from __future__ import annotations

import asyncio
import json
import os
import random
import re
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
from scripts.cookie_refresh_browser import accepts_update, has_seed

_BROWSER = Path(__file__).resolve().parents[1] / "scripts" / "cookie_refresh_browser.py"
_Platform = Literal["youtube", "instagram", "threads", "facebook"]
_COOKIE_NAME = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")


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


async def _browser(seeds: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix="cookie-refresh-") as directory:
        command = (sys.executable, "-I", "-B", str(_BROWSER))
        if os.name == "posix" and os.geteuid() == 0:
            import pwd

            account = pwd.getpwnam("nobody")
            os.chown(directory, account.pw_uid, account.pw_gid)
            # uvloop does not implement subprocess user/group keyword arguments.
            command = (
                "setpriv", f"--reuid={account.pw_uid}", f"--regid={account.pw_gid}",
                "--clear-groups", "--no-new-privs", "--", *command,
            )
        process = await asyncio.create_subprocess_exec(
            *command, cwd=directory,
            env={"PATH": os.defpath, "TMPDIR": directory, "XDG_CONFIG_HOME": directory, "XDG_CACHE_HOME": directory},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        task = asyncio.create_task(process.communicate(json.dumps(seeds).encode()))
        try:
            out, _ = await asyncio.wait_for(asyncio.shield(task), 145)
        except (TimeoutError, asyncio.CancelledError):
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.terminate()
                try:
                    await asyncio.wait_for(asyncio.shield(task), 8)
                except TimeoutError:
                    if process.returncode is None:
                        with suppress(ProcessLookupError):
                            process.kill()
                    await task
            raise
        if process.returncode != 0:
            raise RuntimeError("browser worker failed")
        result = json.loads(out)
        if not isinstance(result, dict):
            raise ValueError("invalid browser worker result")
        return result


async def refresh_once(config_dir: Path, settings: RefreshSettings) -> dict[str, str]:
    platform_path = config_dir / "platform_config.yaml"
    state_path = config_dir / "cookie_refresh_status.json"
    old = _read_config(platform_path.read_bytes())
    try:
        state = json.loads(state_path.read_bytes())
    except FileNotFoundError:
        state = {}
    now = int(time.time())
    seeds = _seeds(old, settings.platforms)
    eligible = {name: seed for name, seed in seeds.items() if state.get(name, {}).get("retry_after", 0) <= now}
    outcomes = {name: "cooldown" if name in seeds else "missing_session" for name in settings.platforms}
    if eligible:
        payload = {name: eligible.get(name, (0, {}))[1] for name in outcomes}
        try:
            updates = await _browser(payload)
            saved = _save_updates(platform_path, old, eligible, {name: value for name, value in updates.items() if value})
        except (OSError, ValueError, RuntimeError, TimeoutError, yaml.YAMLError):
            outcomes.update(dict.fromkeys(eligible, "refresh_error"))
        else:
            outcomes.update({name: saved.get(name, "session_unconfirmed") for name in eligible})
    for name, status in outcomes.items():
        if status != "cooldown":
            failed = status in {"session_unconfirmed", "refresh_error"}
            state[name] = {
                "status": status, "checked_at": int(time.time()),
                "retry_after": int(time.time()) + settings.failure_cooldown_seconds if failed else 0,
            }
    _write_private(state_path, json.dumps(state).encode())
    return outcomes


async def run_cookie_refresh(config_dir: Path, notify_youtube_failure: Callable[[], Awaitable[None]]) -> None:
    settings_path = config_dir / "cookie_refresh.yaml"
    while True:
        delay = 30.0
        try:
            if settings_path.is_file():
                settings = RefreshSettings.model_validate(yaml.safe_load(settings_path.read_bytes()))
                delay = settings.interval_seconds + random.uniform(0, settings.jitter_seconds)
                if settings.platforms:
                    outcomes = await refresh_once(config_dir, settings)
                    logger.info("Cookie refresh {}", " ".join(f"{name}={status}" for name, status in outcomes.items()))
                    if outcomes.get("youtube") in {"session_unconfirmed", "refresh_error"}:
                        await notify_youtube_failure()
        except Exception as exc:
            logger.warning("Cookie refresh task: {}", type(exc).__name__)
        await asyncio.sleep(delay)
