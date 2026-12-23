#!/bin/bash
# Starts the app. Used by hand and by launchd (deploy/dealfinder.plist.template).
#
# The Telegram token (macOS Keychain) and the Claude key (AWS Secrets Manager) go straight into
# the memory of the app's process: never into a file, a log, or a process argument.
# Exit codes: see src/dealfinder/ops/cli.py.

set +xva                                  # no tracing, even if started with `bash -x`
set -u
unset BASH_ENV TELEGRAM_BOT_TOKEN ANTHROPIC_API_KEY DEALFINDER_NO_KEY_REASON
ulimit -c 0                               # no core dumps: they would hold the keys
umask 077
# launchd starts with a bare PATH. Homebrew on Apple silicon, then Intel and Amazon's installer.
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export AWS_PAGER=""

supervised="${DEALFINDER_SUPERVISED:-0}"

say() { printf '%s start.sh: %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$1" >&2; }

# The owner must fix something. Under launchd exit 0, so that it does not start us again.
give_up() {
    say "$1"
    if [ "$supervised" = 1 ]; then
        /usr/bin/osascript -e 'on run argv' \
            -e 'display notification (item 1 of argv) with title "Deal finder did not start"' \
            -e 'end run' "$1" >/dev/null 2>&1 || true
        exit 0
    fi
    exit 78
}

repo="$(cd "$(dirname "$0")/.." && pwd -P)" || exit 1
cd "$repo" || exit 1
python="$repo/.venv/bin/python"
export DEALFINDER_CONFIG="${DEALFINDER_CONFIG:-$repo/config.local.toml}"

# launchd never rotates this file; it holds only start-up messages.
log="$HOME/.dealfinder/launchd.log"
if [ "$supervised" = 1 ] && [ -f "$log" ] && [ "$(stat -f %z "$log")" -gt 1000000 ]; then
    : >"$log"
fi

[ -x "$python" ] || give_up "No Python environment. Run: uv sync --frozen --no-dev"

# Config, packs, and whether another copy runs; before any key is loaded.
places="$("$python" -m dealfinder --preflight)"
case $? in
    0) ;;
    78) give_up "The configuration is not valid. See ~/.dealfinder/launchd.log or run scripts/start.sh" ;;
    75) exit 75 ;;
    *) exit 1 ;;
esac
{ read -r account; read -r service; read -r region; read -r secret_id; } <<<"$places"

# --- Telegram token: required ---
tries=0
while :; do
    token="$(/usr/bin/security find-generic-password -a "$account" -s "$service" -w 2>/dev/null)"
    code=$?
    case $code in
        0) break ;;
        44) give_up "No Telegram token in the Keychain. See docs/running.md" ;;
        51 | 128) give_up "Access to the Telegram token in the Keychain was refused. See docs/running.md" ;;
    esac
    tries=$((tries + 1))                  # just after login the Keychain may still be locked
    if [ "$tries" -ge 6 ]; then
        say "The Keychain cannot be read (code $code); it may be locked"
        exit 75
    fi
    sleep 10
done
case "$token" in
    [0-9]*:?*) ;;
    *) give_up "The Keychain item is not a Telegram bot token. See docs/running.md" ;;
esac

# --- Claude key: without it the app runs on text filters and tells the owner ---
# AWS's own error text is never logged: it can name the secret.
key=""
problem=""
reason=""
load_key() {
    key="$(aws secretsmanager get-secret-value --region "$region" --secret-id "$secret_id" \
        --query SecretString --output text --no-cli-pager \
        --cli-connect-timeout 10 --cli-read-timeout 20 2>/dev/null </dev/null)" && return 0
    key=""
    # Ask again for the reason only; this call returns no key.
    problem="$(aws sts get-caller-identity --region "$region" --no-cli-pager \
        --cli-connect-timeout 10 --cli-read-timeout 20 2>&1 >/dev/null </dev/null)"
    return 1
}
if ! command -v aws >/dev/null; then
    reason=no_cli
else
    tries=0
    until load_key; do
        case "$problem" in
            "") reason=refused; break ;;  # the login works, so it is the entry or the rights
            *onnect* | *imeout* | *"timed out"* | *resolve*) reason=network ;;
            *) reason=login; break ;;
        esac
        tries=$((tries + 1))              # just after login or waking the network may be down
        [ "$tries" -ge 10 ] && break
        sleep 30
    done
fi
if [ -n "$key" ]; then
    reason=""
    case "$key" in
        *[[:space:]]*) key=""; reason=refused ;;
        sk-ant-?*) ;;
        *) key=""; reason=refused ;;
    esac
fi

[ -n "$reason" ] && say "No Claude key ($reason): text filters only"
[ -n "$key" ] && export ANTHROPIC_API_KEY="$key"
export TELEGRAM_BOT_TOKEN="$token" DEALFINDER_NO_KEY_REASON="$reason"
unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
exec "$python" -m dealfinder
