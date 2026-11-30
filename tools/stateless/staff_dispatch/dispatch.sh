#!/usr/bin/env bash
# usage: dispatch.sh <mind_id> <brief-file> <task-name> <description>
#   (opens a session, a ledger row, and sends the brief)
#
# Presents Stash's OWN key, read from its key file like every mind's (see
# send.sh); never the gateway's administrator credential.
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
[ -n "$KEY" ] || { echo "dispatch.sh: this mind has no key of its own (MIND_KEY_FILE unreadable, MIND_KEY unset), so nothing was sent" >&2; exit 2; }
[ -n "${COMMS_URL:-}" ] || { echo "dispatch.sh: COMMS_URL is not set, so nothing was sent" >&2; exit 2; }

H="Authorization: Bearer $KEY"; D="${TURNS_DIR:-minds/stash/data/turns}"; mkdir -p "$D"
U=$(cat /proc/sys/kernel/random/uuid)
R=$(curl -sS -w '\n%{http_code}' -H "$H" -H "Content-Type: application/json" -X POST "$COMMS_URL/sessions" -d "$(jq -nc --arg m "$1" --arg c "staff-$U" '{surface:"web",surface_id:"terminal",client_ref:$c,mind_id:$m}')")
[ "$(echo "$R"|tail -1)" = 200 ] || { echo "FAIL the gateway refused opening the conversation: $(echo "$R" | sed '$d' | head -c 300)" >&2; exit 1; }
S=$(echo "$R" | sed '$d' | jq -er .id)
LEDGER="${STAFF_LEDGER:-tools/stateless/staff_ledger/staff_ledger.py}"
T=$(${PYTHON:-/opt/venv/bin/python3} "$LEDGER" open --name "$3" --session "$S" --description "$4" | jq -r .id) \
  || { echo "dispatch.sh: the ledger row could not be opened for session $S (the brief was NOT sent)" >&2; exit 1; }
jq -n --rawfile c "$2" '{content:$c}' > "$D/$S.req.json"
setsid -f curl -sS -N -H "$H" -H "Content-Type: application/json" -X POST "$COMMS_URL/sessions/$S/message" --data @"$D/$S.req.json" > "$D/$S.sse" 2>&1
echo "$3 session=$S task=$T"
