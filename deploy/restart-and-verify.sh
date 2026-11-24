#!/usr/bin/env bash
# Restart the service and prove it came up answering the controller, not merely "active":
# the restart counter must not move and /health must report the controller reachable.
set -euo pipefail

state="$1"
unit=rainbird-bridge.service
port="$(grep -E '^RAINBIRD_HTTP_PORT=' "$HOME/.local/lib/rainbird-bridge/.env" 2>/dev/null | cut -d= -f2 || true)"
port="${port:-8093}"
reachable() { python3 -c 'import json,sys; sys.exit(0 if json.loads(sys.argv[1])["controller"]["reachable"] else 1)' "$1" 2>/dev/null; }

systemctl --user reset-failed "$unit" 2>/dev/null || true
systemctl --user restart "$unit"
before=$(systemctl --user show -p NRestarts --value "$unit")
health=""
for _ in $(seq 1 45); do
  sleep 1
  health=$(curl -s -m 3 "http://127.0.0.1:$port/health" || true)
  reachable "$health" && break
done
sleep 3
after=$(systemctl --user show -p NRestarts --value "$unit")
health=$(curl -s -m 3 "http://127.0.0.1:$port/health" || true)
if systemctl --user is-active --quiet "$unit" && [ "$before" = "$after" ] && reachable "$health"; then
  exit 0
fi
echo "SERVICE DID NOT COME UP CLEANLY (restarts $before -> $after): $health" >&2
systemctl --user --no-pager status "$unit" | head -12 >&2
tail -5 "$state/rainbird-bridge.log" >&2 || true
exit 1
