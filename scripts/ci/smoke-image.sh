#!/usr/bin/env bash
set -euo pipefail

image=${1:?image required}
arch=${2:?amd64 or arm64 required}
platform="linux/$arch"
test "$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")" = "$platform"

# Check the pinned Python library and absence of a yt-dlp executable offline.
docker run --rm --network none --platform "$platform" --cap-drop ALL \
    --security-opt no-new-privileges --entrypoint /app/.venv/bin/python "$image" \
    -c 'import shutil; from yt_dlp import YoutubeDL; from yt_dlp.version import __version__; assert __version__ == "2026.11.23" and not shutil.which("yt-dlp")'

# Exercise the pinned SABR library and helper offline on both architectures.
docker run --rm -i --network none --platform "$platform" --cap-drop ALL \
    --security-opt no-new-privileges -w /app/tools/yt-sabr --entrypoint sh "$image" -eu - <<'SH'
test "$(bun --version)" = "1.4.3"
test -s sabr.mjs
bun -e '
    import { SabrStream } from "googlevideo/sabr-stream";
    import { buildSabrFormat } from "googlevideo/utils";
    const { version } = await Bun.file("./node_modules/googlevideo/package.json").json();
    if (version !== "5.2.0" || typeof SabrStream !== "function" || typeof buildSabrFormat !== "function")
        throw new Error("Unexpected googlevideo version or API");
'
bun test
SH

# Match the production bot's default Docker capabilities for subprocess startup and scratch cleanup.
# Each platform opens its own persistent profile as nobody with networking disabled.
docker run --rm -i --network none --platform "$platform" --security-opt no-new-privileges \
    -e API_ID=12345 -e API_HASH=00000000000000000000000000000000 -e BOT_TOKEN=12345:offline \
    --entrypoint /app/.venv/bin/python "$image" - <<'PY'
import asyncio
import tempfile
from pathlib import Path

import uvloop
from services.cookie_refresh import PersistentBrowser

seeds = {
    "youtube": {"LOGIN_INFO": "fixture", "SAPISID": "fixture"},
    "instagram": {"ds_user_id": "12", "sessionid": "fixture"},
    "threads": {"ds_user_id": "34", "sessionid": "fixture"},
    "facebook": {"c_user": "56", "xs": "fixture"},
}

async def smoke():
    with tempfile.TemporaryDirectory(prefix="browser-smoke-") as directory:
        root = Path(directory)
        root.chmod(0o711)
        browsers = {platform: PersistentBrowser(platform, root) for platform in seeds}
        try:
            results = await asyncio.gather(*(worker.refresh(seeds[name]) for name, worker in browsers.items()))
            assert results == [{}] * len(browsers)
        finally:
            await asyncio.gather(*(worker.close() for worker in browsers.values()))
        for platform in seeds:
            profiles = list((root / platform).iterdir())
            assert len(profiles) == 1
            assert (profiles[0] / "Default" / "Preferences").is_file()

uvloop.run(smoke())
PY

# Keep the network boundary deterministic. The stub accepts the bot's SOCKS5
# greeting on loopback and holds the connection while Docker runs its probe.
stub=$(docker run -d --network none --platform "$platform" "$image" python -uc '
import socket
with socket.create_server(("127.0.0.1", 1080)) as listener:
    waiting = []
    while True:
        conn, _ = listener.accept()
        if conn.recv(1) == bytes([5]):
            print("SOCKS5")
        waiting.append(conn)
')
cid=
cleanup() {
    if [[ -n "$cid" ]]; then docker rm -f "$cid" >/dev/null; fi
    docker rm -f "$stub" >/dev/null
}
trap cleanup EXIT
cid=$(docker run -d --network "container:$stub" --platform "$platform" \
    -e BOT_PROXY=socks5://127.0.0.1:1080 \
    -e API_ID=12345 -e API_HASH=00000000000000000000000000000000 -e BOT_TOKEN=12345:offline \
    --health-cmd "python scripts/ci/image-health.py $arch" \
    --health-interval 2s --health-timeout 60s --health-retries 30 "$image")
for ((i = 0; i < 60; i++)); do
    state=$(docker inspect --format '{{.State.Status}}/{{.State.Health.Status}}' "$cid")
    case "$state" in
        running/healthy)
            if [[ $(docker logs "$stub") == *SOCKS5* ]]; then
                echo "$platform: healthy; bot reached the offline SOCKS5 endpoint"
                exit 0
            fi
            sleep 1 ;;
        running/starting) sleep 2 ;;
        *) break ;;
    esac
done
docker logs --tail 30 "$cid" >&2
docker inspect --format '{{json .State.Health}}' "$cid" >&2
exit 1
