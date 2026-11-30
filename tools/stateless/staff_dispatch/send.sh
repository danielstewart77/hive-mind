#!/usr/bin/env bash
# usage: send.sh <session> <brief-file>  (detached, keeps prior stream as .N.sse)
#
# Stash's helper for sending a brief to a conversation. It presents Stash's OWN
# key, read from the key file the way every mind reads it (MIND_KEY_FILE, else
# MIND_KEY): never the gateway's administrator credential. No key is a plain
# refusal, never an unauthenticated call.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="${HIVE_PROJECT_DIR:-$(cd "$here/../../.." && pwd)}"
cd "$root"

own_key() {
  local k=""
  if [ -n "${MIND_KEY_FILE:-}" ] && [ -r "$MIND_KEY_FILE" ]; then k="$(tr -d '[:space:]' < "$MIND_KEY_FILE")"; fi
  [ -n "$k" ] || k="${MIND_KEY:-}"
  printf '%s' "$k"
}
KEY="$(own_key)"
[ -n "$KEY" ] || { echo "send.sh: this mind has no key of its own (MIND_KEY_FILE unreadable, MIND_KEY unset), so nothing was sent" >&2; exit 2; }
[ -n "${COMMS_URL:-}" ] || { echo "send.sh: COMMS_URL is not set, so nothing was sent" >&2; exit 2; }

H="Authorization: Bearer $KEY"; D="${TURNS_DIR:-minds/stash/data/turns}"
mkdir -p "$D"
[ -f "$D/$1.sse" ] && mv "$D/$1.sse" "$D/$1.$(date +%s).sse"
jq -n --rawfile c "$2" '{content:$c}' > "$D/$1.req.json"
setsid -f curl -sS -N -H "$H" -H "Content-Type: application/json" -X POST "$COMMS_URL/sessions/$1/message" --data @"$D/$1.req.json" > "$D/$1.sse" 2>&1
sleep "${SEND_SETTLE_SECONDS:-5}"; echo "$1 lines=$(grep -c '^data:' "$D/$1.sse")"
