"""YouTube SABR 取流 —— 调 ``tools/yt-sabr`` 的 bun 工具（LuanRT/googlevideo 的 SabrStream）。

**为什么是子进程**: SABR 协议（UMP 分帧、自定义 varint、请求序列、SABR_REDIRECT 处理）
已由 ``LuanRT/googlevideo`` 完整实现且实测可用（1080p h264+AAC 全量拉取）。
项目此前自研的 Python 实现与逐字段复刻最终卡在协议细节上（``rn=0`` 首请求、
``SABR_REDIRECT`` 换 URL 等），因此**不再自研** —— 直接用该库, 本模块只负责
「备料 → 起进程 → 收产物」。

工具目录: ``<repo>/tools/yt-sabr``（``sabr.mjs`` + ``package.json``, 依赖仅 ``googlevideo``）。
可用 ``PARSEHUB_YT_SABR_DIR`` 覆盖（测试）。

对外只有一个入口 :func:`fetch_sabr_streams` —— 把一条视频的
``serverAbrStreamingUrl``（**n 已解**）等素材交给工具, 拿回本地 ``video`` / ``audio`` 文件。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from loguru import logger

__all__ = [
    "SABR_TOOL_DIR",
    "SabrFetchError",
    "SabrStreamRefused",
    "SabrResult",
    "fetch_sabr_streams",
    "sabr_available",
]


class SabrFetchError(RuntimeError):
    """SABR 取流失败（工具缺失 / 子进程失败 / 产物为空）。"""


class SabrStreamRefused(SabrFetchError):
    """The helper finished without obtaining permission to stream."""


def _default_tool_dir() -> Path:
    # src/parsehub/provider_api/youtube_sabr.py -> 仓库根 /tools/yt-sabr
    return Path(__file__).resolve().parents[4] / "tools" / "yt-sabr"


SABR_TOOL_DIR = Path(os.environ.get("PARSEHUB_YT_SABR_DIR") or _default_tool_dir()).resolve()
"""工具目录（``sabr.mjs`` 所在处）—— 绝对路径（env 覆盖也 resolve）。"""

_SCRIPT_NAME = "sabr.mjs"

#: PO token 的跨进程缓存目录 —— **必须与 ``tools/yt-sabr/sabr.mjs`` 里那个常量一致**
#: （那里写死 ``/tmp/yt-pot-cache``，文件名是 ``<videoId>.<sha256(cookie)[:8]>.json``）。
#: 这里要能定位并删掉「当前身份 + 当前视频」那一份缓存，用于 attestation 被拒后的重试。
#: 可用 ``PARSEHUB_YT_POT_CACHE`` 覆盖（测试用）。
_POT_CACHE_DIR = Path(os.environ.get("PARSEHUB_YT_POT_CACHE") or "/tmp/yt-pot-cache")

#: attestation 被拒后最多重新生成几次 token。
#:
#: 实测（2026-11-14）：容器里 BotGuard 偶发给出服务端不认的 token，**单次重试**
#: 的成功率只有 3/5；给到 3 次能覆盖这种偶发。上限必须存在 —— cookie 已死这类
#: 持续性失败不能无限重试。
_MAX_TOKEN_REGENERATIONS = 3

#: 单次取流的总超时（秒）—— 45MB 级视频 + 重试余量。慢网络下可放宽。
DEFAULT_TIMEOUT = 900.0


def sabr_available() -> bool:
    """能否用 SABR 取流: 有 bun 运行时, 且工具脚本存在。"""
    if not shutil.which("bun"):
        return False
    return (SABR_TOOL_DIR / _SCRIPT_NAME).is_file()


def _runtime() -> str:
    runtime = shutil.which("bun")
    if not runtime:
        raise SabrFetchError("找不到 bun 运行时（SABR 取流需要它）")
    return runtime


#: 工具判定「attestation 被服务端拒绝」时 stdout 里的错误文本特征。
#:
#: 两个变体都见过：``attestation required``（根本没带 token）与
#: ``attestation rejected after N attempts``（token 带了但服务端不认）。
_ATTESTATION_MARKERS = ("attestation rejected", "attestation required")
_ATTESTATION_REFUSED = "attestation_refused"


def _final_tool_record(stdout: str) -> dict | None:
    try:
        final = json.loads(stdout.rstrip().rpartition("\n")[2])
    except ValueError:
        return None
    return final if isinstance(final, dict) else None


def _is_final_attestation_refusal(final: dict | None) -> bool:
    if final is None or final.get("ok") is not False:
        return False
    if final.get("code") == _ATTESTATION_REFUSED:
        return True
    error = final.get("error")
    return isinstance(error, str) and bool(
        re.fullmatch(r"Stream protection attestation rejected after [0-9]+ attempts", error)
    )


def _is_attestation_rejected(stdout: str, stderr: str) -> bool:
    """Whether legacy helper output indicates a recoverable attestation error."""
    final = _final_tool_record(stdout)
    if final is not None:
        if _is_final_attestation_refusal(final):
            return False
        error = final.get("error")
        return final.get("ok") is False and isinstance(error, str) and (
            error == "Cannot proceed with stream: attestation required"
            # Retain the abbreviated legacy failure's bounded retry, not a new terminal classification.
            or bool(re.fullmatch(r"attestation rejected after [0-9]+ attempts", error))
        )
    # Compatibility for older helpers that did not emit a final JSON record.
    blob = f"{stdout}\n{stderr}"
    return any(marker in blob for marker in _ATTESTATION_MARKERS)


def _clear_pot_cache(video_id: str, cookie: str) -> str:
    """删掉该视频的 PO token 缓存文件，返回被删的文件名（没有则空串）。

    **为什么必须按 videoId + cookie 身份定位**：缓存文件名是
    ``<videoId>.<sha256(cookie)[:8]>.json``（见 ``sabr.mjs``）。只删当前身份那一份 ——
    别的身份的文件本来就复用不上，删了反而会让别人下次多生成一次。
    这里**不能**用 ``rm -rf`` 整个目录：那会把其他视频的有效 token 一起清掉，
    它们本来还能用。
    """
    if not video_id:
        return ""
    tag = hashlib.sha256(cookie.encode()).hexdigest()[:8] if cookie else "anon"
    cache_file = _POT_CACHE_DIR / f"{video_id}.{tag}.json"
    try:
        cache_file.unlink()
        return cache_file.name
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logger.warning(f"清 PO token 缓存失败: {cache_file} err={exc}")
        return ""


@dataclass(frozen=True, slots=True)
class SabrResult:
    """一次 SABR 取流的结果（本地文件路径 + 实际选中的 itag / 字节数）。

    ``video_path`` / ``audio_path`` 的扩展名由**实际选中的编码**决定：
    av1/avc → ``.mp4``/``.m4a``；vp9 → ``.webm``/``.webm``。
    调用方据此定最终输出的容器（**别写死 mp4**）。
    """

    video_path: Path
    audio_path: Path
    video_itag: int
    audio_itag: int
    video_bytes: int
    audio_bytes: int


def _build_input_payload(  # noqa: PLR0913 - 素材字段本来就多, 平铺更直白
    video_id: str,
    *,
    abr_url: str,
    ustreamer_config: str,
    adaptive_formats: list[dict],
    cookie: str,
    video_quality: str,
    codec_priority: tuple[str, ...] = (),
    video_itag: int = 0,
    audio_itag: int = 0,
    user_agent: str = "",
    is_live: bool = False,
    live_seconds: int = 0,
) -> dict:
    payload = {
        "videoId": video_id,
        "serverAbrStreamingUrl": abr_url,
        "videoPlaybackUstreamerConfig": ustreamer_config,
        "adaptiveFormats": adaptive_formats,
        "cookie": cookie,
        "videoQuality": video_quality,
    }
    if codec_priority:
        payload["codecPriority"] = list(codec_priority)
    if video_itag:
        payload["videoItag"] = video_itag
    if audio_itag:
        payload["audioItag"] = audio_itag
    if user_agent:
        payload["userAgent"] = user_agent
    if is_live:
        # 直播: 告诉工具"这是直播、从当前时刻抓这么久"。
        # 直播的流没有 contentLength/approxDurationMs，必须由墙钟计时停下来
        # （见 sabr.mjs 里直播那段的说明）。
        payload["isLive"] = True
        if live_seconds:
            payload["liveSeconds"] = live_seconds
    return payload


async def fetch_sabr_streams(  # noqa: PLR0913 - 素材字段本来就多, 平铺更直白
    video_id: str,
    *,
    abr_url: str,
    ustreamer_config: str,
    adaptive_formats: list[dict],
    cookie: str,
    output_dir: Path,
    video_quality: str = "1080p",
    codec_priority: tuple[str, ...] = (),
    video_itag: int = 0,
    audio_itag: int = 0,
    user_agent: str = "",
    is_live: bool = False,
    live_seconds: int = 0,
    timeout: float = DEFAULT_TIMEOUT,
    progress_callback=None,
    progress_total: int = 0,
) -> SabrResult:
    """跑 SABR 工具把视频/音频拉到 ``output_dir``。

    产物名按**实际选中的容器**定：``video.mp4``+``audio.m4a``（av1/avc）
    或 ``video.webm``+``audio.webm``（vp9）—— 见 :class:`SabrResult`。

    失败抛 :class:`SabrFetchError`（调用方据此降级或明示错误, **不静默**）。

    :param codec_priority: 编码优先级（如 ``("av1","vp9","avc")``）；空 = 工具默认。
    :param video_itag: 显式视频 itag（0 = 不指定）；优先级高于 ``codec_priority``。
    :param audio_itag: 显式音频 itag（0 = 不指定）。
    :param user_agent: 请求 UA（**必须与取流/无头刷新一致** —— 见 skill 的 UA 单一真源）。
        空 = 用工具内置默认（两者当前是同一个 Chrome/146 串）。
    :param is_live: 是否**正在直播**。直播的流没有 ``contentLength`` /
        ``approxDurationMs``（服务端每段都不带时长），点播那种"按时长跑完就停"对它无效 ——
        必须由工具按**墙钟**计时，抓够 ``live_seconds`` 就收尾。
    :param live_seconds: 直播抓多久（默认由工具定 30 秒），从**当前时刻**往前抓。
    :param progress_callback: 可选的 ``async (current, total)`` —— 按临时文件大小
        轮询回推进度; ``progress_total`` 是预期的总字节（0 = 不报进度）。
    """
    script = SABR_TOOL_DIR / _SCRIPT_NAME
    if not script.is_file():
        raise SabrFetchError(f"SABR 工具不存在: {script}")

    runtime = _runtime()
    # ⚠️ **必须绝对化** —— bun 子进程的 cwd 是工具目录（不是本进程的 cwd），
    # 相对路径会被它按**自己的** cwd 解析，于是它找不到 Python 写好的输入文件：
    # 生产实际踩过（bs.download_dir = "downloads" 是相对路径 ⇒ ENOENT）。
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    input_path = output_dir / "_sabr_input.json"

    payload_text = json.dumps(
        _build_input_payload(
            video_id,
            abr_url=abr_url,
            ustreamer_config=ustreamer_config,
            adaptive_formats=adaptive_formats,
            cookie=cookie,
            video_quality=video_quality,
            codec_priority=codec_priority,
            video_itag=video_itag,
            audio_itag=audio_itag,
            is_live=is_live,
            live_seconds=live_seconds,
            user_agent=user_agent,
        ),
        ensure_ascii=False,
    )
    input_path.write_text(payload_text, encoding="utf-8")

    async def _run_tool() -> tuple[int, str, str]:
        """跑一次工具，返回 ``(退出码, stdout, stderr)``。"""
        proc = await asyncio.create_subprocess_exec(  # pylint: disable=no-member  # pylint 解析不到 asyncio.subprocess
            runtime,
            str(script),
            "--input",
            str(input_path),
            "--outdir",
            str(output_dir),
            cwd=str(SABR_TOOL_DIR),
            stdout=asyncio.subprocess.PIPE,  # pylint: disable=no-member
            stderr=asyncio.subprocess.PIPE,  # pylint: disable=no-member
        )

        async def _watch_progress() -> None:
            """轮询产物大小回报进度（子进程结束时由外层取消）。

            ``progress_total`` 为 0 时**照样回调** —— 渲染层把它当「不确定态」（显示
            "下载中..." 而不是 0%）。SABR 的数据在 googlevideo 内部缓冲、整段落地才写
            文件，所以 current 在前几秒恒为 0，报百分比只会卡在 0%。
            """
            if not progress_callback:
                return
            try:
                while True:
                    await asyncio.sleep(2.0)
                    current = 0
                    for candidate in output_dir.glob("video.*"):
                        current += candidate.stat().st_size
                    for candidate in output_dir.glob("audio.*"):
                        current += candidate.stat().st_size
                    await progress_callback(current, progress_total)
            except asyncio.CancelledError:
                return

        watcher = asyncio.create_task(_watch_progress())
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except TimeoutError as exc:
            proc.kill()
            raise SabrFetchError(f"SABR 取流超时（{timeout:.0f}s）") from exc
        finally:
            watcher.cancel()

        return (
            proc.returncode or 0,
            (stdout or b"").decode("utf-8", "replace").strip(),
            (stderr or b"").decode("utf-8", "replace").strip(),
        )

    logger.info(f"SABR 取流: {video_id} (itag 素材 {len(adaptive_formats)} 条, 产物目录 {output_dir})")
    returncode, stdout_text, stderr_text = await _run_tool()

    # Only the legacy recoverable errors below can start another helper.
    # A final refusal is handled once, without touching this video's cache.
    replaced = 0
    while returncode != 0 and replaced < _MAX_TOKEN_REGENERATIONS and _is_attestation_rejected(
        stdout_text, stderr_text
    ):
        cleared = _clear_pot_cache(video_id, cookie)
        if not cleared and replaced == 0:
            # 首次就没有缓存文件可删 ⇒ 说明工具是「新生成也被拒」，照样重试
            # （新生成可能只是这一次撞上了 BotGuard 的坏运气）。
            cleared = "（无缓存可清）"
        replaced += 1
        logger.warning(
            f"SABR attestation 被拒, 清掉 token 缓存 {cleared}, 重新生成后重试 "
            f"({replaced}/{_MAX_TOKEN_REGENERATIONS}): {video_id}"
        )
        returncode, stdout_text, stderr_text = await _run_tool()

    if returncode != 0:
        # Only the helper's final JSON record is authoritative; stderr can describe earlier attempts.
        if _is_final_attestation_refusal(_final_tool_record(stdout_text)):
            raise SabrStreamRefused("YouTube 未通过本次取流校验，未下载视频。")
        # ⚠️ 报错必须带上**工具自己的 stdout/stderr** —— 只报「退出码 N」会让现场
        # 无法定位（工具把错误写成一行 JSON 到 stdout；node/bun 的报错在 stderr）。
        detail = stdout_text[-500:] or stderr_text[-500:] or f"退出码 {returncode}"
        raise SabrFetchError(f"SABR 工具失败(退出码 {returncode}): {detail}")

    payload: dict = {}
    for line in reversed(stdout_text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            break
    if not payload.get("ok"):
        raise SabrFetchError(f"SABR 工具无有效输出: {stdout_text[-300:] or stderr_text[-300:]}")

    result = SabrResult(
        video_path=Path(payload["videoPath"]),
        audio_path=Path(payload["audioPath"]),
        video_itag=int(payload.get("videoItag") or 0),
        audio_itag=int(payload.get("audioItag") or 0),
        video_bytes=int(payload.get("videoBytes") or 0),
        audio_bytes=int(payload.get("audioBytes") or 0),
    )
    if result.video_bytes <= 0 or result.audio_bytes <= 0:
        raise SabrFetchError("SABR 产物为空（video/audio 字节为 0）")

    if progress_callback:
        await progress_callback(result.video_bytes + result.audio_bytes, progress_total)

    logger.info(
        f"SABR 取流完成: itag {result.video_itag}+{result.audio_itag}, "
        f"{result.video_bytes / 1048576:.1f}MB + {result.audio_bytes / 1048576:.1f}MB"
    )
    return result
