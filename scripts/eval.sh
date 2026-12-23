#!/bin/bash
# Runs the evaluation: scripts/eval.sh judge --spend-up-to 3
# Loads the Claude key only for a run that buys reads, as safely as start.sh does: through a pipe.

set +xva
set -u
unset BASH_ENV TELEGRAM_BOT_TOKEN DEALFINDER_KEY_FD key problem
for name in ${!ANTHROPIC_*}; do unset "$name"; done
ulimit -c 0
umask 077
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export AWS_PAGER=""

die() { printf 'eval.sh: %s\n' "$1" >&2; exit 1; }

repo="$(cd "$(dirname "$0")/.." && pwd -P)" || exit 1
cd "$repo" || exit 1
# shellcheck source=scripts/claude-key.sh
. "$repo/scripts/claude-key.sh" || exit 1
python="$repo/.venv/bin/python"
[ -x "$python" ] || die "No Python environment. Run: uv sync --frozen"
export DEALFINDER_CONFIG="${DEALFINDER_CONFIG:-$repo/config.local.toml}"

buys=no
for arg in "$@"; do
    case "$arg" in --spend-up-to | --spend-up-to=*) buys=yes ;; esac
done
[ "$buys" = yes ] || exec "$python" -m eval "$@"

places="$("$python" -m dealfinder --places)" || die "The configuration is not valid"
{ read -r _; read -r _; read -r region; read -r secret_id; read -r ledger; } \
    < <(printf '%s\n' "$places")

# The spending caps and the limit of two calls at once live beside the ledger, so the evaluation
# must use the same one as the installed app.
plist="$HOME/Library/LaunchAgents/local.dealfinder.plist"
if [ -f "$plist" ]; then
    app="$(plutil -extract WorkingDirectory raw -o - "$plist")" || die "Cannot read $plist"
    theirs="$(DEALFINDER_CONFIG="$app/config.local.toml" "$python" -m dealfinder --places)" ||
        die "Cannot read the configuration of the app in $app"
    [ "$(printf '%s\n' "$theirs" | sed -n 5p)" = "$ledger" ] ||
        die "ledger_path differs from the app's in $app: make them the same"
fi

load_claude_key "$region" "$secret_id" 2
[ -n "$key" ] || die "No Claude key ($reason). Expired login: run aws login. Nothing was bought"

exec 3< <(printf '\n%s\n' "$key")
export DEALFINDER_KEY_FD=3
unset key AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN
exec "$python" "$repo/scripts/eval_with_key.py" "$@"
