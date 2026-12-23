#!/bin/bash
# Makes the app start at login and starts it now. Run it again after moving the repo.
set -euo pipefail

label=local.dealfinder
repo="$(cd "$(dirname "$0")/.." && pwd -P)"
plist="$HOME/Library/LaunchAgents/$label.plist"

# macOS does not let a launchd job read these folders ("Operation not permitted").
case "$repo/" in
    "$HOME/Documents/"* | "$HOME/Desktop/"* | "$HOME/Downloads/"* | "$HOME/Library/Mobile Documents/"*)
        echo "launchd cannot read $repo. Run the app from a clone such as ~/dealfinder;" >&2
        echo "see docs/running.md." >&2
        exit 1
        ;;
esac
[ -x "$repo/.venv/bin/python" ] || { echo "Run first: uv sync --frozen --no-dev" >&2; exit 1; }
[ -f "$repo/config.local.toml" ] || { echo "config.local.toml is missing" >&2; exit 1; }

mkdir -p "$HOME/Library/LaunchAgents"
mkdir -p "$HOME/.dealfinder"
chmod 700 "$HOME/.dealfinder"

draft="$(mktemp)"
trap 'rm -f "$draft"' EXIT
cp "$repo/deploy/dealfinder.plist.template" "$draft"
plutil -insert ProgramArguments.1 -string "$repo/scripts/start.sh" "$draft"
plutil -replace WorkingDirectory -string "$repo" "$draft"
plutil -replace StandardErrorPath -string "$HOME/.dealfinder/launchd.log" "$draft"
plutil -lint -s "$draft"

launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
for _ in $(seq 35); do                    # the old copy may take 30 s to stop
    launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 || break
    sleep 1
done
install -m 644 "$draft" "$plist"
launchctl enable "gui/$(id -u)/$label"
launchctl bootstrap "gui/$(id -u)" "$plist"
echo "Installed. Look at logs/dealfinder.log and ~/.dealfinder/launchd.log."
