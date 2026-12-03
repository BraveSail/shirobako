#!/usr/bin/env bash
# YouTube cookie: 无头刷新 -> 写入 bot 配置（原子 + 校验）。
#
# 由 yt-cookie-refresh.service 调用。失败退非零，
# systemd 里能看到 —— 不要静默继续用旧 cookie。
#
# 前置依赖（宿主机，不在容器里）:
#   - Playwright + Chromium: /opt/yt-browser/bin/python
#   - 仓库 checkou: /root/parse_hub_bot（用它的 .venv 跑 set_youtube_cookie.py）
set -uo pipefail

REPO="${REPO:-/root/parse_hub_bot}"
PY="${PY:-/opt/yt-browser/bin/python}"
LOG="${YT_COOKIE_REFRESH_LOG:-/root/yt-cookie/cron.log}"
BLOCK_FILE="${STATE_DIRECTORY:-/root/yt-cookie}/refresh-block-until"

ts() { date "+%Y-%m-%dT%H:%M:%S"; }

check_cooldown() {
    local deadline now
    [[ -e "$BLOCK_FILE" ]] || return 0
    if ! IFS= read -r deadline < "$BLOCK_FILE" || [[ ! "$deadline" =~ ^[0-9]{1,12}$ ]]; then
        echo 'YouTube cookie refresh: invalid cooldown state' >&2
        return 255
    fi
    now=$(date +%s) || return 255
    if (( now < 10#$deadline )); then
        echo 'YouTube cookie refresh: skipping during failure cooldown'
        return 1
    fi
}

arm_cooldown() {
    local now pending
    now=$(date +%s) || return 1
    pending=$(mktemp -- "${BLOCK_FILE}.XXXXXX") || return 1
    if ! printf '%s\n' "$((now + ${1:-3600}))" > "$pending" || ! mv -f -- "$pending" "$BLOCK_FILE"; then
        rm -f -- "$pending"
        echo 'YouTube cookie refresh: could not store cooldown' >&2
        return 1
    fi
}

if [[ "${1:-}" == "--check-cooldown" ]]; then
    check_cooldown
    exit $?
fi
check_cooldown || exit $?
# Cover the service's eight-minute timeout plus a full hour even on interruption.
arm_cooldown 4080 || exit 1

echo "$(ts) === 开始刷新 ===" >> "$LOG"

# 1) 无头刷新（Playwright 让 Google 滚动续期）
if ! timeout 300 "$PY" "$REPO/scripts/yt-cookie/refresh_cookie.py" >> "$LOG" 2>&1; then
    arm_cooldown
    echo "$(ts) !! 无头刷新失败（cookie 可能已被踢下线，需要人工提供新 cookie）" >> "$LOG"
    # ★ 必须主动通知 —— 只写日志等于没人知道（上次连续失败 60 次、两周才发现）
    "$REPO/scripts/yt-cookie/notify-refresh-failure.sh" "无头刷新失败（ytcfg LOGGED_IN 非 true 或抛出异常）" || true
    exit 1
fi

# 2) 写进 bot 配置并校验
if ! timeout 120 "$PY" "$REPO/scripts/yt-cookie/push_cookie_to_bot.py" >> "$LOG" 2>&1; then
    arm_cooldown
    echo "$(ts) !! 推送配置失败" >> "$LOG"
    "$REPO/scripts/yt-cookie/notify-refresh-failure.sh" "cookie 已刷新但推送配置失败（bot 仍用旧 cookie）" || true
    exit 1
fi

rm -f -- "$BLOCK_FILE" || exit 1
echo "$(ts) === 完成 ===" >> "$LOG"
