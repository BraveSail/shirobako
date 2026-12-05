"""YouTube 的 ``n`` 签名（n-sig）解算 —— 使用固定版本的上游 EJS JS 求解器。

## 为什么需要它

YouTube 的媒体直链形如
``https://…googlevideo.com/videoplayback?…&n=<令牌>&…``，其中 ``n`` 是个**需要 JS 变换**
的令牌：拿响应里原样的 ``n`` 去请求会被 ``403``。这一步（俗称 n-sig descrambling）
不是加密校验，而是**服务端要求客户端跑一段播放器 JS**——网页版一直在做。

实测（2026-10-16，同一条视频、同一出口、同一 cookie）：

| URL 里的 n | 结果 |
| --- | --- |
| 响应原样给的 | **403** |
| 经本模块解算后的 | **206 / 可下载** |

⇒ 不接这一步，新视频会表现为 ``LOGIN_REQUIRED`` / 直链 403，而不是"画质问题"。

## 机制与依赖

- 求解器是随 parsehub 打包的两段自包含上游 JS（来源见 ``_ejs/SOURCE.md``）。
- **要有 JS 运行时**：本模块**优先用 ``bun``、回退 ``node``**（与上游 yt-dlp 同款做法：
  stdin 喂脚本、stdout 收 JSON）。两者实测解出的 n **逐字符一致**，bun 冷启动更快
  （0.9s vs 1.2s）且是**单个静态二进制**（84MB，无需包管理器/权限参数）。
  运行时缺失时**不抛错**，返回空映射让调用方走降级（拿不到明文流时表现为解析失败，
  而不是整个 YouTube 平台不可用）。
- 输入是**播放器 JS 源码**（~3MB，从 ``/s/player/<id>/…/base.js`` 取）。
  同一 player ID 也可能有不同脚本变体，因此按响应提供的**完整脚本 URL**做进程内跨视频缓存。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from functools import lru_cache
from html.parser import HTMLParser
from importlib.resources import files
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

logger = logger.bind(name="NSig")

#: JS 运行时候选，**按优先级排列**（实测两者解出的 n 完全一致）。
#:
#: ``bun`` 优先: 单文件静态二进制（84MB）、冷启动更快（0.9s vs 1.2s）、
#: 不需要 node 那套 ``--permission`` 参数。``node`` 作为通用兜底。
_RUNTIME_CANDIDATES = ("bun", "node")

#: 求解器单次执行超时（秒）。播放器 JS 有 3MB，解析要几秒。
_TIMEOUT = 180


def find_runtime() -> str:
    """返回可用的 JS 运行时路径（找不到返回空串）。"""
    for name in _RUNTIME_CANDIDATES:
        if path := shutil.which(name):
            return path
    return ""


def node_available() -> bool:
    """JS 运行时是否可用（缺了就静默降级）。

    名字保留 ``node_available`` 是给调用方一个稳定的探测入口，
    实际判断的是"任一候选运行时可用"。
    """
    return bool(find_runtime())


@lru_cache(maxsize=1)
def _load_scripts() -> tuple[str, str]:
    bundle = files("parsehub").joinpath("utils", "_ejs")
    return (
        bundle.joinpath("yt.solver.lib.min.js").read_text(encoding="utf-8"),
        bundle.joinpath("yt.solver.core.min.js").read_text(encoding="utf-8"),
    )


def _build_stdin(player_js: str, challenges: list[str]) -> str:
    """拼出喂给 node 的脚本（形态与上游 yt-dlp 的 ``_construct_stdin`` 一致）。

    上游 CI 的 IIFE 以对象导出 ``lib.lib`` 与 ``jsc.default``；
    同时接受旧版扁平 ``lib`` 和可调用的 ``jsc``。
    """
    lib, core = _load_scripts()
    payload: dict[str, Any] = {
        "type": "player",
        "player": player_js,
        "output_preprocessed": True,
        "requests": [{"type": "n", "challenges": challenges}],
    }
    return (
        f"{lib}\n"
        "const ejsLib = lib.lib ?? lib;\n"
        "Object.assign(globalThis, ejsLib);\n"
        "const solveEjs = (() => {\n"
        # The bundle expects two modules. Do not resolve from ambient node_modules.
        "const require = (name) => {\n"
        "  if (name === 'meriyah' || name === 'astring') return ejsLib[name];\n"
        "  throw new Error('Unexpected EJS dependency: ' + name);\n"
        "};\n"
        f"{core}\n"
        "return jsc.default ?? jsc;\n"
        "})();\n"
        f"console.log(JSON.stringify(solveEjs({json.dumps(payload)})));\n"
    )


def solve_n(player_js: str, challenges: list[str]) -> dict[str, str]:
    """把**未解的 n** 批量解成有效值。返回 ``{原值: 解出的值}``。

    解不出来的项**不出现在返回值里**（调用方对缺失项保持原样，行为不劣化）。
    任何环境/执行错误都只记日志并返回 ``{}`` —— n-sig 解不了应当是"拿不到明文流"，
    而不是让整个解析抛异常。
    """
    challenges = [c for c in challenges if c]
    if not challenges or not player_js:
        return {}
    runtime = find_runtime()
    if not runtime:
        logger.debug("没有可用的 JS 运行时(bun/node), 跳过 n-sig 解算")
        return {}

    try:
        proc = subprocess.run(  # noqa: S603 - 固定命令 + stdin 传参, 不拼 shell
            [runtime, "-"],
            input=_build_stdin(player_js, challenges),
            capture_output=True,
            encoding="utf-8",
            timeout=_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning(f"n-sig 解算执行失败: {type(exc).__name__}: {exc}")
        return {}

    if proc.returncode != 0:
        # JS runtimes can print the entire source line, including the challenge.
        logger.warning(f"n-sig 解算退出码 {proc.returncode}")
        return {}

    return _parse_output(proc.stdout, challenges)


def _parse_output(stdout: str, challenges: list[str]) -> dict[str, str]:
    """解析求解器输出。

    形态（实测）::

        {"type":"result",
         "responses":[{"type":"result","data":{"<原 n>":"<解出的 n>"}}],
         "preprocessed_player":"…"}

    只取 ``responses[*].data`` 里**原值命中**的项；shape 变了就返回空（下次照样降级）。
    """
    payload: dict[str, Any] | None = None
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            break
    if not payload:
        logger.debug("n-sig 求解器没有输出 JSON")
        return {}

    solved: dict[str, str] = {}
    wanted = set(challenges)
    for item in payload.get("responses") or []:
        data = item.get("data") if isinstance(item, dict) else None
        if not isinstance(data, dict):
            continue
        for original, value in data.items():
            if original in wanted and isinstance(value, str) and value:
                solved[original] = value
    return solved


# ── 播放器 JS（按完整资源 URL 跨视频缓存） ─────────────────────────────────

_PLAYER_ORIGIN = "https://www.youtube.com"
_PLAYER_PATH_RE = re.compile(
    r"/s/player/[a-zA-Z0-9_-]+/(?:[a-zA-Z0-9_-][\w.-]*/)*[a-zA-Z0-9_-][\w.-]*\.js", re.ASCII,
)
_CONFIG_JS_RE = re.compile(r'"(PLAYER_JS_URL|jsUrl)"\s*:\s*("(?:[^"\\]|\\.)*")')
_PLAYER_TTL = 6 * 3600
_player_cache: dict[str, tuple[float, str]] = {}

def _normalize_player_js_url(value: object) -> str:
    """The solver executes this script. Do not fetch arbitrary URLs from page data."""
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        return ""
    if value.startswith("//"):
        value = "https:" + value
    elif value.startswith("/"):
        value = _PLAYER_ORIGIN + value
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != "www.youtube.com" or parts.query or parts.fragment:
        return ""
    return _PLAYER_ORIGIN + parts.path if _PLAYER_PATH_RE.fullmatch(parts.path) else ""


class _WatchPlayerScript(HTMLParser):
    """Inspect real script elements without interpreting the page as JavaScript."""

    def __init__(self) -> None:
        super().__init__()
        self.config_url = ""
        self.embedded_url = ""
        self.src_url = ""
        self._inline_script = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        src = dict(attrs).get("src")
        self._inline_script = src is None
        url = _normalize_player_js_url(src)
        if not self.src_url and url.endswith("/base.js"):
            self.src_url = url

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._inline_script = False

    def handle_data(self, data: str) -> None:
        if not self._inline_script or self.config_url:
            return
        for match in _CONFIG_JS_RE.finditer(data):
            try:
                url = _normalize_player_js_url(json.loads(match[2]))
            except json.JSONDecodeError:
                continue
            if url and match[1] == "PLAYER_JS_URL":
                self.config_url = url
                return
            self.embedded_url = self.embedded_url or url


def player_js_url_from_response(data: Any, html: str = "") -> str:
    """Use the player the response selected, never a guessed variant for its ID."""
    assets = data.get("assets") if isinstance(data, dict) else None
    if isinstance(assets, dict) and (url := _normalize_player_js_url(assets.get("js"))):
        return url
    if not html:
        return ""
    parser = _WatchPlayerScript()
    parser.feed(html)
    parser.close()
    return parser.config_url or parser.embedded_url or parser.src_url


def reset_player_cache() -> None:
    """清空播放器 JS 缓存（测试用）。"""
    _player_cache.clear()


async def get_player_js(player_url: str, *, proxy: str | None = None) -> str:
    """取（并缓存）播放器 JS 源码。取不到返回空串（调用方降级）。

    缓存按完整 URL，不能混用同一 ID 下的 IAS / ES6 或其它变体。
    """
    url = _normalize_player_js_url(player_url)
    if not url:
        return ""
    cached = _player_cache.get(url)
    now = time.time()
    if cached and now - cached[0] < _PLAYER_TTL:
        return cached[1]

    from parsehub.utils.http import AsyncClient

    try:
        async with AsyncClient(proxy=proxy, timeout=60) as client:
            response = await client.get(url, follow_redirects=False)
        if response.status_code != 200:
            logger.warning(f"取播放器 JS 失败: HTTP {response.status_code} ({url})")
            return ""
        js = response.text
    except Exception as exc:  # noqa: BLE001 - 网络异常都走降级
        logger.warning(f"取播放器 JS 异常: {type(exc).__name__} ({url})")
        return ""

    if js:
        _player_cache[url] = (now, js)
    return js


__all__ = [
    "find_runtime",
    "get_player_js",
    "node_available",
    "player_js_url_from_response",
    "reset_player_cache",
    "solve_n",
]
