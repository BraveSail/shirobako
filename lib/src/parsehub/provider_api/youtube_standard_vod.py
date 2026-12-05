"""Fetch ordinary, advertised YouTube VOD formats with a pinned external client."""

import asyncio
import json
import math
import os
import re
import shutil
import signal
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from tempfile import TemporaryDirectory

from ..errors import DownloadError, DownloadRefused
from ..types.media_file import VideoFile

_REFUSAL = re.compile(
    r"HTTP (?:Error )?(?:403|429)\b|sign.in to confirm|not a bot|"
    r"requested format is not available|no (?:video )?formats (?:found|available)|"
    r"private video|not available in your country|geo.restricted|rate.limit|too many requests",
    re.IGNORECASE,
)


async def _run(
    *args: str, cwd: Path, timeout: int, stdout: int = asyncio.subprocess.DEVNULL, env: dict[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=cwd, env=env, start_new_session=os.name == "posix",
            stdin=asyncio.subprocess.DEVNULL, stdout=stdout, stderr=asyncio.subprocess.PIPE,
        )
    except OSError:
        raise DownloadError("YouTube 下载工具不可用。") from None
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as exc:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            elif proc.returncode is None:
                proc.kill()
        except ProcessLookupError:
            pass
        try:
            await asyncio.wait_for(proc.wait(), 3)
        except TimeoutError:
            pass
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise DownloadError("YouTube 下载工具超时。") from None
    assert proc.returncode is not None
    return proc.returncode, out or b"", err or b""


def _write_cookie_jar(path: Path, cookie: str) -> None:
    try:
        jar = SimpleCookie(cookie)
    except CookieError:
        raise DownloadError("YouTube 会话配置无法读取。") from None
    if not jar:
        raise DownloadError("YouTube 会话配置无法读取。")
    try:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as out:
            out.write("# Netscape HTTP Cookie File\n")
            for key, value in jar.items():
                if any(char in value.value for char in "\r\n\t"):
                    raise DownloadError("YouTube 会话配置无法读取。")
                out.write(f".youtube.com\tTRUE\t/\tTRUE\t0\t{key}\t{value.value}\n")
    except OSError:
        raise DownloadError("无法创建 YouTube 临时会话。") from None


async def download_standard_vod(
    executable: str, video_id: str, *, output_dir: Path, expected_duration: int, cookie: str | None,
    proxy: str | None,
) -> VideoFile:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id) or expected_duration <= 0:
        raise DownloadError("无效的 YouTube 点播信息。")
    watch = f"https://www.youtube.com/watch?v={video_id}"
    probe = shutil.which("ffprobe")
    if not probe:
        raise DownloadError("无法验证 YouTube 下载文件：缺少 ffprobe。")
    with TemporaryDirectory(prefix=".youtube-vod-", dir=output_dir) as work:
        folder = Path(work)
        env = {k: v for k, v in os.environ.items() if k.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR", "LANG", "LC_ALL",
        }}
        env.update(HOME=work, XDG_CACHE_HOME=work, XDG_CONFIG_HOME=work)
        args = [executable, "--ignore-config", "--no-plugin-dirs", "--no-cache-dir", "--no-remote-components",
                "--no-playlist", "--no-check-formats", "--no-progress", "--quiet",
                "--extractor-retries", "0", "--retries", "0", "--fragment-retries", "0",
                "--abort-on-unavailable-fragments", "--socket-timeout", "10", "--no-mtime",
                "--format", "best[height=1080]/bestvideo[height<=1080]+bestaudio/best[height<=1080]",
                "--output", str(folder / "sample.%(ext)s")]
        if proxy:
            env.update(http_proxy=proxy, https_proxy=proxy, all_proxy=proxy)
        else:
            args += ["--proxy", ""]
        for runtime in ("bun", "node"):
            if shutil.which(runtime):
                args += ["--js-runtimes", runtime]
                break
        if cookie:
            jar_path = folder / "session.txt"
            _write_cookie_jar(jar_path, cookie)
            args += ["--cookies", str(jar_path)]
        code, _, diagnostic = await _run(*args, "--", watch, cwd=folder, timeout=120, env=env)
        if _REFUSAL.search(diagnostic.decode("utf-8", "replace")):
            raise DownloadRefused("YouTube 未允许下载此点播视频。", source_url=watch)
        if code:
            # Unknown failures may still be refusals. Keep this attempt terminal
            # so the bot cannot reinterpret one as permission to switch proxies.
            raise DownloadRefused(f"YouTube 下载未完成（退出码 {code}），未重试。", source_url=watch)
        clips = [p for p in folder.glob("sample.*") if p.suffix in {".mp4", ".webm", ".mkv", ".mov"}]
        if len(clips) != 1 or clips[0].is_symlink() or not clips[0].is_file() or not clips[0].stat().st_size:
            raise DownloadError("YouTube 下载工具未生成成品。")
        clip = clips[0]
        code, out, err = await _run(
            probe, "-v", "error", "-show_packets", "-show_entries",
            "format=duration:stream=index,codec_type,width,height:packet=stream_index,pts_time,duration_time",
            "-of", "json", str(clip), cwd=folder, timeout=28, stdout=asyncio.subprocess.PIPE,
        )
        try:
            doc = json.loads(out) if code == 0 and not err else {}
            duration = float(doc["format"]["duration"])
            tracks = doc["streams"]
            video = next(row for row in tracks if row["codec_type"] == "video")
            width, height = int(video["width"]), int(video["height"])
            audio = next(row for row in tracks if row["codec_type"] == "audio")
            if (width <= 0 or height <= 0
                    or not math.isfinite(duration) or abs(duration - expected_duration) > 2):
                raise ValueError
            tolerance = min(2, expected_duration * 0.2)
            for track in (video, audio):
                packets = [(float(p["pts_time"]), float(p.get("duration_time", 0))) for p in doc["packets"]
                           if p["stream_index"] == track["index"] and p.get("pts_time") not in (None, "N/A")
                           and p.get("duration_time") != "N/A"]
                if not packets or max(t + delta for t, delta in packets) - min(
                    t for t, _ in packets
                ) < expected_duration - tolerance:
                    raise ValueError
        except (ValueError, KeyError, StopIteration, TypeError):
            raise DownloadError("YouTube 下载文件不完整或缺少音视频轨道。") from None
        dst = output_dir / ("video" + clip.suffix)
        if dst.exists() or dst.is_symlink():
            raise DownloadError("YouTube 文件已存在，拒绝覆盖。")
        clip.rename(dst)
    return VideoFile(path=str(dst), width=width, height=height, duration=round(duration))
