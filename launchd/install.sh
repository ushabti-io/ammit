#!/usr/bin/env bash
# Install or update the launchd job that runs `ammit watch` every 5 minutes.
# Usage: launchd/install.sh --base-url URL --model ID [--label TEXT]
#        launchd/install.sh --uninstall
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
label="io.ammit.watch"
plist="$HOME/Library/LaunchAgents/$label.plist"
logdir="$HOME/Library/Logs/ammit"
domain="gui/$(id -u)"

if [[ "${1:-}" == "--uninstall" ]]; then
  launchctl bootout "$domain/$label" 2>/dev/null || true
  rm -f "$plist"
  echo "removed $label"
  exit 0
fi

base_url="" model="" review_label=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --base-url|--model|--label)
      if [[ $# -lt 2 ]]; then echo "$1 needs a value" >&2; exit 2; fi
      case "$1" in --base-url) base_url="$2" ;; --model) model="$2" ;; --label) review_label="$2" ;; esac
      shift 2 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
if [[ -z "$base_url" || -z "$model" ]]; then
  echo "usage: $0 --base-url URL --model ID [--label TEXT]" >&2
  exit 2
fi

bin="$(command -v ammit || true)"
if [[ -z "$bin" ]]; then
  echo "ammit is not on PATH; run: uv tool install --editable $(dirname "$here")" >&2
  exit 1
fi
if [[ ! -f "$HOME/.config/ammit/watch.toml" ]]; then
  echo "missing ~/.config/ammit/watch.toml; copy $here/watch.example.toml there first" >&2
  exit 1
fi

for value in "$bin" "$base_url" "$model" "$review_label" "$HOME"; do
  if [[ "$value" == *[\<\>\&]* || "$value" == *$'\n'* ]]; then
    echo "values written into the plist cannot contain <, >, & or a newline: $value" >&2
    exit 2
  fi
done
esc() { printf '%s' "$1" | sed -e 's/[|\\&]/\\&/g'; }  # escape for the sed replacement below
mkdir -p "$logdir" "$(dirname "$plist")"
path_value="$(dirname "$bin"):/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
trap 'rm -f "$plist.new"' EXIT  # never leave a half-rendered file in LaunchAgents
sed -e "s|__BIN__|$(esc "$bin")|" \
    -e "s|__PATH__|$(esc "$path_value")|" \
    -e "s|__BASE_URL__|$(esc "$base_url")|" \
    -e "s|__MODEL__|$(esc "$model")|" \
    -e "s|__LABEL__|$(esc "${review_label:-$model}")|" \
    -e "s|__LOGDIR__|$(esc "$logdir")|" \
    "$here/$label.plist" > "$plist.new"
if ! plutil -lint "$plist.new" >/dev/null; then  # keep the installed job file until the new one is valid
  rm -f "$plist.new"
  echo "the rendered plist is invalid; the installed job was not changed" >&2
  exit 1
fi
mv "$plist.new" "$plist"

launchctl bootout "$domain/$label" 2>/dev/null || true
if ! launchctl bootstrap "$domain" "$plist"; then
  echo "launchctl bootstrap failed: $label is NOT loaded now. Fix the error above and run this again." >&2
  exit 1
fi
echo "installed $label; log: $logdir/watch.log"
