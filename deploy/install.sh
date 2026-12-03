#!/usr/bin/env bash
# Install or refresh the flopd background services (systemd --user). Safe to re-run.
# ./setup.sh calls this; the worker's self-update calls it with --no-start.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
root="$(cd "$here/.." && pwd)"
start=1
[ "${1:-}" = "--no-start" ] && start=0

python_bin="$(command -v python3)"
node_bin="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from flopd import config; print(config.load().get("node_bin") or "")' "$root")"
[ -n "$node_bin" ] || node_bin="$(command -v node || true)"
[ -x "$node_bin" ] || { echo "Node not found. Run ./setup.sh"; exit 1; }
[ -f "$root/flopd/var/agent-keystore.json" ] || [ -f "$root/flopd/var/.remote-dashboard-pass" ] || { echo "No wallet yet. Run ./setup.sh"; exit 1; }

# Direct sessions through the Flop Chat relay need the SDK patch.
if [ -d "$root/tools/flop-cli/node_modules/@flop-labs/sdk" ]; then
  python3 "$here/patch-flop-sdk.py" >/dev/null || echo "warning: SDK patch did not apply; relay sessions may hang"
fi

# Services get the Node the installer found first on PATH, plus the usual system dirs
# (and ~/.local/bin for the optional claude / grok reviewers).
svc_path="$(dirname "$node_bin")"
for tool in claude grok; do
  t="$(command -v "$tool" 2>/dev/null || true)"; [ -n "$t" ] && svc_path="$svc_path:$(dirname "$t")"
done
svc_path="$svc_path:$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin"
remote="$(python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from flopd import config; print(config.load().get("supervise_remote") or "")' "$root")"
if [ -n "$remote" ]; then
  # This computer only runs the AI reviewers against a flopd elsewhere; never a second worker.
  units=()
  systemctl --user disable --now flopd-worker.service flopd-dashboard.service 2>/dev/null || true
else
  units=(flopd-worker.service flopd-dashboard.service)
fi
if command -v claude >/dev/null 2>&1 || command -v grok >/dev/null 2>&1; then
  units+=(flopd-review.timer flopd-xwatch.timer)   # optional AI reviewers, only if installed
fi

mkdir -p ~/.config/systemd/user
for f in "$here"/systemd/flopd-*; do
  sed -e "s#@ROOT@#$root#g" -e "s#@PATH@#$svc_path#g" -e "s#@PYTHON@#$python_bin#g" "$f" \
    > ~/.config/systemd/user/"$(basename "$f")"
done
systemctl --user daemon-reload
if [ "$start" = 1 ] && [ ${#units[@]} -gt 0 ]; then
  systemctl --user enable --now "${units[@]}"
  [ -z "$remote" ] && systemctl --user restart flopd-worker.service flopd-dashboard.service
fi
# Keep the services running when you're logged out (asks for your password once on some systems).
loginctl enable-linger "$USER" 2>/dev/null || true
echo "Services installed: ${units[*]}"
