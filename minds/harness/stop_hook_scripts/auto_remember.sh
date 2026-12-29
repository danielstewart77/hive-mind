#!/usr/bin/env bash
# Stop hook — captures the just-completed user/assistant turn into lucent.
# Pure bash + jq + curl. No Claude subprocess. All work detached.
#
# Classifies the last turn pair via /ollama/structured and saves the verdicts
# worth keeping to lucent /memory/store.
#
# It never writes a mind's soul. A soul is changed by the mind itself, through
# its own review, and by nothing else (Daniel, 2026-12-07): until that day this
# program asked a model for additions and wrote them, and it tried to add a
# line about another mind to this one's.
#
# Nothing of the turn is ever a command argument. Linux refuses any single
# argument over 131,072 bytes, and the first turn after a rotation carries a
# handover larger than that: the request never left the machine and the turn's
# memory was lost (2026-12-07, and three times before it). The turn goes to
# jq and to curl by file.
#
# Container-portable. Drives off MIND_NAME + MIND_ID + MIND_ROOT + LUCENT_* + HIVE_TOOLS_*.
# MIND_NAME = short name (display, log paths). MIND_ID = canonical id (UUID or literal); used in lucent mind_id fields.

set -uo pipefail

# The detached copy says so, then lets go of the output the hook that started it
# is waiting on (see below).
if [ -n "${AUTO_REMEMBER_DETACHED:-}" ]; then
    echo in-own-session
    exec >/dev/null 2>&1
fi

# A run the machinery starts for itself neither saves nor leaves notes. The
# rotation check marks the runs it starts (a review of the mind's README) with
# either name, by harness.
[ -n "${HIVEMIND_SCHEDULED_TASK:-}" ] && exit 0
[ -n "${ROTATION_SPAWN:-}" ] && exit 0
[ -n "${HIVEMIND_GROUP_SESSION:-}" ] && exit 0

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

EVENT=$(cat)

# Run the whole save in a session of its own. The harness of some minds ends
# every hook's process group when the turn's process exits, and a save left in
# that group is killed mid-classification: nothing stored, nothing logged, no
# note. The save is started with `setsid -f`, and this hook waits (at most five
# seconds, so a copy that never answers cannot hold the turn) until it says it
# is in its own session, so a group ended the instant this hook returns finds
# nothing of the save in it. If setsid -f cannot start it (an older setsid, or one
# that fails), the older `setsid`, then the plain program, is tried, and each
# step down is written to hooks.log beside the mind's other records.
_launch_detached() {   # args: the command words; returns 0 ready, 1 failed to start, 2 no answer in time
    local out pid i
    out="$(mktemp 2>/dev/null)" || return 1
    printf '%s' "$EVENT" | AUTO_REMEMBER_DETACHED=1 "$@" >"$out" 2>/dev/null &
    pid=$!
    for i in $(seq 1 50); do
        if grep -q '^in-own-session$' "$out" 2>/dev/null; then rm -f "$out"; return 0; fi
        if ! kill -0 "$pid" 2>/dev/null; then
            wait "$pid"; local rc=$?
            grep -q '^in-own-session$' "$out" 2>/dev/null && { rm -f "$out"; return 0; }
            [ $rc -ne 0 ] && { rm -f "$out"; return 1; }
        fi
        sleep 0.1
    done
    rm -f "$out"; return 2
}
_hook_log() {
    local d="${AUTO_REMEMBER_LOG_DIR:-${MIND_ROOT:-$HOOK_DIR}/data/auto-remember}"
    mkdir -p "$d" 2>/dev/null
    printf '%s\n' "$(date -u +%FT%TZ) $1" >> "$d/hooks.log" 2>/dev/null
}
# A save that may be lost is told to the mind before it is tried, because a
# harness that ends the group ends the save and nothing else would say so. The
# note may turn out to be over-careful (the save may have run); it is never
# missing when the save was lost. A note that cannot be left is in hooks.log.
_early_note() {
    python3 "$HOOK_DIR/save_notes.py" write "the memory of the last turn" "$1" >/dev/null 2>&1 \
        || _hook_log "a failed save could not be noted: $1"
}
if [ -z "${AUTO_REMEMBER_DETACHED:-}" ]; then
    if command -v setsid >/dev/null 2>&1; then
        _launch_detached setsid -f bash "${BASH_SOURCE[0]}"; _rc=$?
        [ $_rc -eq 0 ] && exit 0
        if [ $_rc -eq 2 ]; then
            _hook_log "the save was started but did not say within five seconds that it is in a session of its own; not started again"
            _early_note "the save was started but did not confirm in five seconds that it is protected from the end of this turn, so it may not have been saved"
            exit 0
        fi
        _hook_log "setsid -f could not start the save; trying setsid without -f"
        _launch_detached setsid bash "${BASH_SOURCE[0]}"; _rc=$?
        if [ $_rc -eq 2 ]; then
            _hook_log "the save was started but did not say within five seconds that it is in a session of its own; not started again"
            _early_note "the save was started but did not confirm in five seconds that it is protected from the end of this turn, so it may not have been saved"
            exit 0
        fi
        [ $_rc -ne 1 ] && exit 0
        _hook_log "setsid could not start the save; it runs in the hook's own process group and a harness that ends the group may end it"
        _early_note "setsid could not start the save in a session of its own, so it ran where the end of this turn may have ended it and may not have been saved"
    else
        _hook_log "there is no setsid on this machine; the save runs in the hook's own process group and a harness that ends the group may end it"
        _early_note "this machine has no setsid, so the save ran where the end of this turn may have ended it and may not have been saved"
    fi
    _launch_detached bash "${BASH_SOURCE[0]}"
    exit 0
fi
SESSION_ID=$(echo "$EVENT" | jq -r '.session_id // ""' 2>/dev/null)

# A failed save leaves a note the mind's next message shows (save_notes.py, in
# this folder). The turn that showed earlier notes ended normally, since this
# hook is running, so those notes are cleared now.
_note() { python3 "$HOOK_DIR/save_notes.py" write "$1" "$2" >/dev/null 2>&1 \
            || printf '%s\n' "$(date -u +%FT%TZ) a failed save could not be noted: $1: $2" \
               >> "${AUTO_REMEMBER_LOG_DIR:-${MIND_ROOT:-/tmp}/data/auto-remember}/hooks.log" 2>/dev/null; }
python3 "$HOOK_DIR/save_notes.py" clear "$SESSION_ID" >/dev/null 2>&1
TRANSCRIPT_PATH=$(echo "$EVENT" | jq -r '.transcript_path // ""' 2>/dev/null)

(
    # Where the mind's own folder is. A container sees it at /usr/src/app/minds/<name>;
    # a mind on its own machine has it as the project folder it was installed in
    # (HIVE_PROJECT_DIR), whose .env holds its settings. A container is told apart
    # by /.dockerenv, which exists in every Docker container and nowhere else.
    # A session started by hand, outside the service, is handed none of the mind's
    # settings, and inside a container the image's folder is not the mind's. The
    # install can name the mind's folder in a one-line file beside this program
    # (mind-root): not a line in a settings file, which the gateway reads as a
    # path that must exist. The file is read only when the service handed no
    # MIND_ROOT (a handed MIND_ROOT always wins; HIVE_PROJECT_DIR does not, it
    # is read only when there is no file). What it names must be a whole path,
    # not a link, a folder that is there and holds a .env of its own, and not the
    # top of the machine; a folder that is not all of those is a failed save, told
    # to the mind and written where the operator looks, never a quiet other folder.
    _HANDED_NAME="${MIND_NAME:-}"; _HANDED_ID="${MIND_ID:-}"
    if [ -z "${MIND_ROOT:-}" ] && [ -f "$HOOK_DIR/mind-root" ]; then
        _NAMED_ROOT="$(head -n 1 "$HOOK_DIR/mind-root" 2>/dev/null | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
        _ROOT_PROBLEM=""
        [ -L "$HOOK_DIR/mind-root" ] && _NAMED_ROOT="" && _ROOT_PROBLEM="the mind-root file is a link"
        case "$_NAMED_ROOT" in
            "") [ -n "$_ROOT_PROBLEM" ] || _ROOT_PROBLEM="the file names no folder" ;;
            /) _ROOT_PROBLEM="it names the top of the machine" ;;
            /*) ;;
            *) _ROOT_PROBLEM="it names a folder that is not a whole path ($_NAMED_ROOT)" ;;
        esac
        if [ -z "$_ROOT_PROBLEM" ]; then
            if [ -L "$_NAMED_ROOT" ]; then _ROOT_PROBLEM="$_NAMED_ROOT is a link"
            elif [ ! -d "$_NAMED_ROOT" ]; then _ROOT_PROBLEM="$_NAMED_ROOT is not there"
            elif [ ! -r "$_NAMED_ROOT/.env" ]; then _ROOT_PROBLEM="$_NAMED_ROOT holds no .env of a mind"
            fi
        fi
        if [ -n "$_ROOT_PROBLEM" ]; then
            _BAD_ROOT=1
            MIND_ROOT="$HOOK_DIR"   # only so the failure below has a place to be logged, beside this program
        else
            MIND_ROOT="$_NAMED_ROOT"
            _NAMED_USED=1
        fi
    fi
    if [ -z "${MIND_ROOT:-}" ]; then
        _OWN_ROOT_VAR="$(printf '%s' "${MIND_NAME:-}" | tr '[:lower:]' '[:upper:]')_PROJECT_ROOT"
        _OWN_ROOT="${HIVE_PROJECT_DIR:-${!_OWN_ROOT_VAR:-}}"
        if [ -e /.dockerenv ] || [ -z "$_OWN_ROOT" ]; then
            MIND_ROOT="/usr/src/app/minds/${MIND_NAME:-}"
        else
            MIND_ROOT="$_OWN_ROOT"
        fi
    fi
    # The mind's settings file fills in what the service did not hand; it never
    # replaces what was handed (a variable handed non-empty keeps its value). Three
    # groups go together, so a handed value is never mixed with the file's: the key
    # (MIND_KEY, MIND_KEY_FILE, LUCENT_BEARER_TOKEN, HIVE_TOOLS_TOKEN), the addresses
    # (LUCENT_URL, LUCENT_URL_SELF, HIVE_TOOLS_URL) and the identity (MIND_NAME,
    # MIND_ID). When any one of a group was handed, the file gives none of that
    # group. A session handed nothing (started by hand) takes whole groups from the
    # file, which is what the file is for. The file is also read in a bare shell to
    # learn whose it is, for the check below.
    _FILE_NAME=""; _FILE_ID=""
    if [ -r "$MIND_ROOT/.env" ]; then
        _FILE_NAME="$(env -i bash -c 'set +u; . "$1" >/dev/null 2>&1; printf %s "${MIND_NAME:-}"' _ "$MIND_ROOT/.env" 2>/dev/null)"
        _FILE_ID="$(env -i bash -c 'set +u; . "$1" >/dev/null 2>&1; printf %s "${MIND_ID:-}"' _ "$MIND_ROOT/.env" 2>/dev/null)"
        _RESTORE=""; _HANDED_NAMES=" "
        for _n in $(compgen -e); do
            case "$_n" in _*|BASH*|SHELLOPTS|PWD|OLDPWD|SHLVL|IFS) continue ;; esac
            if [ -n "${!_n}" ]; then
                _RESTORE+="$(printf 'export %s=%q' "$_n" "${!_n}")"$'\n'
                _HANDED_NAMES+="$_n "
            fi
        done
        set -a; . "$MIND_ROOT/.env"; set +a
        for _group in "MIND_KEY MIND_KEY_FILE LUCENT_BEARER_TOKEN HIVE_TOOLS_TOKEN" \
                      "LUCENT_URL LUCENT_URL_SELF HIVE_TOOLS_URL" "MIND_NAME MIND_ID"; do
            _any=""
            for _n in $_group; do case "$_HANDED_NAMES" in *" $_n "*) _any=1 ;; esac; done
            [ -n "$_any" ] || continue
            for _n in $_group; do
                case "$_HANDED_NAMES" in *" $_n "*) ;; *) unset "$_n" ;; esac
            done
        done
        eval "$_RESTORE"
        _HANDED_NAMES_ALL="$_HANDED_NAMES"
        unset _RESTORE _HANDED_NAMES _group _any _n
    fi
    if [ -n "${_NAMED_USED:-}" ] && [ -z "$_HANDED_NAME" ] && [ -z "$_HANDED_ID" ]; then
        # The service handed this run its key or its addresses but not whose it is. The
        # folder's settings must not then say which mind the save is made as. A session
        # started by hand is handed none of these, and takes the file's identity.
        for _n in MIND_KEY MIND_KEY_FILE LUCENT_BEARER_TOKEN HIVE_TOOLS_TOKEN LUCENT_URL LUCENT_URL_SELF HIVE_TOOLS_URL; do
            case "$_HANDED_NAMES_ALL" in *" $_n "*) _BAD_ROOT=1 ;; esac
        done
        if [ -n "${_BAD_ROOT:-}" ]; then
            _ROOT_PROBLEM="the service handed this run a key or an address but no mind name and no mind id, so $_NAMED_ROOT was not trusted to say whose save this is"
            unset MIND_KEY MIND_KEY_FILE LUCENT_BEARER_TOKEN HIVE_TOOLS_TOKEN
            MIND_NAME=""; MIND_ID=""
            MIND_ROOT="$HOOK_DIR"
        fi
    fi
    if [ -n "${_NAMED_USED:-}" ] && [ -z "${_BAD_ROOT:-}" ]; then
        # When the service handed a mind name or id, a folder whose settings name another
        # mind must not make this one save as it. A session handed neither (started by
        # hand) takes the file's identity, which is what the file is for: whoever can write
        # the file in the hooks folder can name which mind a hand-started session saves as.
        if { [ -n "$_HANDED_NAME" ] && [ -n "$_FILE_NAME" ] && [ "$_HANDED_NAME" != "$_FILE_NAME" ]; } \
           || { [ -n "$_HANDED_ID" ] && [ -n "$_FILE_ID" ] && [ "$_HANDED_ID" != "$_FILE_ID" ]; }; then
            _BAD_ROOT=1
            _ROOT_PROBLEM="$_NAMED_ROOT belongs to the mind ${_FILE_NAME:-?}, not to ${_HANDED_NAME:-this one}"
            unset MIND_KEY MIND_KEY_FILE LUCENT_BEARER_TOKEN HIVE_TOOLS_TOKEN
            MIND_NAME="$_HANDED_NAME"; MIND_ID="$_HANDED_ID"
            MIND_ROOT="$HOOK_DIR"
        fi
    fi

    # The addresses. What the mind was handed wins. Otherwise a container names
    # the hive's services as the hive's own network does, and a mind on its own
    # machine asks the ports its services listen on there.
    if [ -e /.dockerenv ]; then
        LUCENT_URL="${LUCENT_URL:-${LUCENT_URL_SELF:-http://hive-lucent:8424}}"
        HIVE_TOOLS_URL="${HIVE_TOOLS_URL:-http://hive-tools:9421}"
    else
        LUCENT_URL="${LUCENT_URL:-${LUCENT_URL_SELF:-http://127.0.0.1:8425}}"
        HIVE_TOOLS_URL="${HIVE_TOOLS_URL:-http://127.0.0.1:9421}"
    fi

    # The mind's one key. The file MIND_KEY_FILE names is read at every run, so a
    # key replaced on this machine is the mind's key at its next save with no
    # restart; a file that cannot be read or holds no key is named in the log
    # (never the key) and the key the mind was started with is used instead.
    _KEY="${MIND_KEY:-}"
    if [ -n "${MIND_KEY_FILE:-}" ]; then
        _FILE_KEY="$(head -n 1 "$MIND_KEY_FILE" 2>/dev/null | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//')"
        if printf '%s' "$_FILE_KEY" | grep -Eq '^[A-Za-z0-9._~+/=-]{8,4096}$'; then
            _KEY="$_FILE_KEY"
        else
            # Told to the mind on its next message, whether or not another key
            # then lets the save through, and written to the log too.
            mkdir -p "${AUTO_REMEMBER_LOG_DIR:-$MIND_ROOT/data/auto-remember}" 2>/dev/null
            printf '%s\n' "$(date -u +%FT%TZ) the key file could not be used (unreadable or not a key); using MIND_KEY from the environment" \
                >> "${AUTO_REMEMBER_LOG_DIR:-$MIND_ROOT/data/auto-remember}/hooks.log" 2>/dev/null
            if [ -n "$_KEY" ]; then
                _note "the file that holds this mind's key" "it could not be read or does not hold a key, so the key from this mind's environment was used for the save"
            else
                _note "the file that holds this mind's key" "it could not be read or does not hold a key, and this mind has no key of its own in its environment, so an older service key was used for the save if it has one, and nothing could be saved if it has none"
            fi
        fi
    fi
    HIVE_TOOLS_TOKEN="${_KEY:-${HIVE_TOOLS_TOKEN:-}}"
    LUCENT_TOKEN="${_KEY:-${LUCENT_BEARER_TOKEN:-}}"
    # The key is never on a command line, where a list of processes shows it:
    # each request reads its header from a file descriptor made by these, and
    # printf is a shell builtin, so no process is started with the key in it.
    _lucent_header() { printf 'Authorization: Bearer %s\n' "$LUCENT_TOKEN"; }
    _tools_header()  { printf 'Authorization: Bearer %s\n' "$HIVE_TOOLS_TOKEN"; }
    # The data-class specs: named, else the mind's own folder, else the hive's
    # (a container mind's folder sits two levels under the hive's).
    if [ -z "${SPECS_DIR:-}" ]; then
        if [ -d "$MIND_ROOT/specs/data-classes" ]; then SPECS_DIR="$MIND_ROOT/specs/data-classes"
        else SPECS_DIR="$MIND_ROOT/../../specs/data-classes"; fi
    fi
    LOG_ROOT="${AUTO_REMEMBER_LOG_DIR:-$MIND_ROOT/data/auto-remember}"
    if [ -n "${_BAD_ROOT:-}" ]; then
        # Told to the mind, and logged beside this program and, where the folder
        # is there, in that folder too: the operator looks in one of the two.
        mkdir -p "$LOG_ROOT" 2>/dev/null
        _bad_line="$(jq -nc --arg ts "$(date -u +%FT%TZ)" --arg sid "$SESSION_ID" --arg why "${_ROOT_PROBLEM:-}" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"mind-root-unusable", detail:$why}')"
        printf '%s\n' "$_bad_line" >> "$LOG_ROOT/runs.jsonl" 2>/dev/null
        # And in the mind's own record, when the service named the mind and its folder is there.
        _OWN_RECORD="${AUTO_REMEMBER_LOG_DIR:-/usr/src/app/minds/${_HANDED_NAME:-}/data/auto-remember}"
        if [ -n "${_HANDED_NAME:-}${AUTO_REMEMBER_LOG_DIR:-}" ] && [ -d "$_OWN_RECORD" ] && [ "$_OWN_RECORD" != "$LOG_ROOT" ]; then
            printf '%s\n' "$_bad_line" >> "$_OWN_RECORD/runs.jsonl" 2>/dev/null
        fi
        _note "the memory of the last turn" "the mind-root file is unusable: ${_ROOT_PROBLEM:-}; nothing saved (see runs.jsonl in $LOG_ROOT)"
        exit 0
    fi
    if [ -z "${MIND_NAME:-}" ] || [ -z "${MIND_ID:-}" ]; then
        # Never a silent exit: the next message says this mind has no identity set.
        mkdir -p "$LOG_ROOT" 2>/dev/null
        printf '%s\n' "$(jq -nc --arg ts "$(date -u +%FT%TZ)" --arg sid "$SESSION_ID" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"no-identity"}')" >> "$LOG_ROOT/runs.jsonl"
        _note "the memory of the last turn" "this mind has no identity set"
        exit 0
    fi
    MIND_NAME="${MIND_NAME}"                    # short name, log paths only
    MIND_ID="${MIND_ID}"       # canonical id — used in lucent mind_id fields
    ID_ENTITY=$(printf '%s' "$MIND_NAME" | sed 's/.*/\u&/')        # entity_name: ada → Ada

    TS=$(date +%Y%m%dT%H%M%S)
    NS=$(date +%N | head -c 6)
    ISO_NOW=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    RUN_DIR="$LOG_ROOT/runs/${TS}-${NS}"
    JSONL_LOG="$LOG_ROOT/runs.jsonl"
    mkdir -p "$RUN_DIR"
    # The run's files hold the turn word for word, and a failed run keeps
    # them. Only this folder is closed: the logs and notes beside it keep the
    # modes whatever reads them expects.
    chmod 700 "$RUN_DIR" 2>/dev/null

    _log() { printf '%s\n' "$1" >> "$JSONL_LOG"; }

    # No turn log named, or one that is missing or cannot be opened by this
    # account, is a failed save: a line in the log and a note for the mind's
    # next message, never a silent exit.
    if [ -z "$TRANSCRIPT_PATH" ] || [ ! -r "$TRANSCRIPT_PATH" ] || [ ! -f "$TRANSCRIPT_PATH" ]; then
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"transcript-missing-or-unopenable"}')"
        _note "the memory of the last turn" "the record of the turn is missing or could not be opened"
        rm -rf "$RUN_DIR"
        exit 0
    fi

    # The turn log in the shape the reader below expects. A dsh mind's log is a
    # compressed container that jq reads as binary, and a delegate's turns are
    # logged beside the mind's own; the log reader that comes with the mind's
    # hooks (dsh_transcript.py, in this folder or in its .dsh/hooks folder)
    # answers both. A mind with no such reader has a plain log, read as it is.
    # A log that cannot be read is a failed save, told to the mind on its next
    # message, never recorded as "no content".
    ORIGINAL_TRANSCRIPT="$TRANSCRIPT_PATH"
    trap '[ "$TRANSCRIPT_PATH" != "$ORIGINAL_TRANSCRIPT" ] && rm -f "$TRANSCRIPT_PATH"' EXIT
    LOG_READER=""
    for _d in "$HOOK_DIR" "$MIND_ROOT/.dsh/hooks"; do
        # the copy that can say whose turn a log is (an older copy cannot)
        grep -q "def log_origin" "$_d/dsh_transcript.py" 2>/dev/null && { LOG_READER="$_d"; break; }
    done
    # Why the log reader cannot read this log, as ": reason" or nothing; the
    # reader says where it looked, which is the one thing a mind told only
    # "could not be read" lacks.
    _why_unreadable() {
        local w
        w="$(printf '%s' "$EVENT" | python3 "$LOG_READER/dsh_transcript.py" why 2>/dev/null | head -n 1)"
        [ -n "$w" ] && printf ': %s' "$w"
    }
    if [ -n "$LOG_READER" ]; then
        ORIGIN=$(printf '%s' "$EVENT" | python3 -c "
import json, sys
sys.path.insert(0, sys.argv[1])
import dsh_transcript
print(dsh_transcript.log_origin(json.load(sys.stdin)['transcript_path']))
" "$LOG_READER" 2>/dev/null)
        case "$ORIGIN" in
            delegate) rm -rf "$RUN_DIR"; exit 0 ;;   # a delegate's turn is not the mind's own words
            mind) ;;
            *)
                _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
                    '{ts:$ts, session_id:$sid, status:"fail", reason:"unreadable-transcript"}')"
                _note "the memory of the last turn" "the record of the turn could not be read$(_why_unreadable)"
                rm -rf "$RUN_DIR"
                exit 0 ;;
        esac
        RESOLVED=$(printf '%s' "$EVENT" | python3 "$LOG_READER/dsh_transcript.py" 2>/dev/null)
        if [ -z "$RESOLVED" ] || [ ! -r "$RESOLVED" ]; then
            _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
                '{ts:$ts, session_id:$sid, status:"fail", reason:"unreadable-transcript"}')"
            _note "the memory of the last turn" "the record of the turn could not be read$(_why_unreadable)"
            rm -rf "$RUN_DIR"
            exit 0
        fi
        TRANSCRIPT_PATH="$RESOLVED"
    fi
    # Whatever the reader was, a log that holds bytes and no readable entry is
    # unreadable, not empty.
    if [ -s "$TRANSCRIPT_PATH" ] && [ -z "$(jq -c 'select(type == "object")' "$TRANSCRIPT_PATH" 2>/dev/null | head -n 1)" ]; then
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"unreadable-transcript"}')"
        _note "the memory of the last turn" "the record of the turn could not be read"
        rm -rf "$RUN_DIR"
        exit 0
    fi

    # PARSE — last real user + last assistant text content
    LAST_USER=$(jq -c 'select(.type == "user"
        and ((.message.content | type) == "string"
             or any(.message.content[]?; .type == "text")))' \
        "$TRANSCRIPT_PATH" 2>/dev/null | tail -1)
    LAST_ASSISTANT=$(jq -c 'select(.type == "assistant"
        and any(.message.content[]?; .type == "text"))' \
        "$TRANSCRIPT_PATH" 2>/dev/null | tail -1)

    USER_TEXT=""
    [ -n "$LAST_USER" ] && USER_TEXT=$(printf '%s' "$LAST_USER" | jq -r '
        if (.message.content | type) == "string" then .message.content
        else [.message.content[]? | select(.type=="text") | .text] | join("\n")
        end' 2>/dev/null)

    ASSISTANT_TEXT=""
    [ -n "$LAST_ASSISTANT" ] && ASSISTANT_TEXT=$(printf '%s' "$LAST_ASSISTANT" | jq -r '
        [.message.content[]? | select(.type=="text") | .text] | join("\n")' 2>/dev/null)

    # A handover is left out of what is judged (Daniel, 2026-12-07: "Yes, leave
    # the handover out"). The first message after a rotation or a harness
    # switch carries the whole handover in front of what the person said, then
    # a rule on a line of its own, then the gateway's dated line. Every turn in
    # a handover was judged when it happened, and one that size is more than
    # the judging model can read: it answered nothing at all. Only that exact
    # join is cut, so a message with no handover is judged as it always was.
    # A new conversation's first message has recalled memory between the rule
    # and the dated line, and that is the same join.
    # By file: a handover is longer than one argument may be.
    if [ -n "$USER_TEXT" ]; then
        printf '%s' "$USER_TEXT" > "$RUN_DIR/user.txt"
        _OWN_WORDS=$(jq -rn --rawfile t "$RUN_DIR/user.txt" '
            def joined: "\n\n---\n\n(<context from memory>\n(.|\n)*?\n</context from memory>\n\n)?\\[[A-Za-z]+, [A-Za-z]+ [0-9]{1,2}, [0-9]{4} at [0-9]{1,2}:[0-9]{2} [AP]M [^\\]\n]*\\]\n";
            $t | . as $all | ([match(joined; "g")] | last) as $m
            | if $m then "cut\n" + $all[($m.offset + $m.length):] else "whole" end' 2>/dev/null)
        case "$_OWN_WORDS" in
            cut*) USER_TEXT=${_OWN_WORDS#cut}; USER_TEXT=${USER_TEXT#$'\n'} ;;
            whole) ;;
            # Neither answer is the looking itself failing. The message is
            # judged as it came, and the record says a handover may be in it.
            *) _hook_log "the last message could not be searched for a handover, so it is judged whole" ;;
        esac
        rm -f "$RUN_DIR/user.txt"
    fi

    # A codex turn log is another shape: response_item entries whose payload is
    # a message. What the person said is what follows the dated line the gateway
    # puts in front of every message ("[Saturday, December 5, 2026 at 4:31 PM CST]"
    # on a line of its own). Whatever stands before that line is not theirs: the
    # soul and recalled memory, a failed read's notice, a handover from another
    # harness, memory seeded ahead of the first message. The last such line that
    # opens the message or follows a blank line is the cut, whether or not the
    # message opens with a soul. A message with no such line is taken whole.
    if [ -z "$USER_TEXT" ] && [ -z "$ASSISTANT_TEXT" ]; then
        CODEX_TEXT() { jq -rs --arg role "$1" '
            def txt: [.content[]? | select(.type=="input_text" or .type=="output_text" or .type=="text") | .text] | join("\n");
            def dated: "(\\A|\n\n)(---\n\n)?\\[[A-Za-z]+, [A-Za-z]+ [0-9]{1,2}, [0-9]{4} at [0-9]{1,2}:[0-9]{2} [AP]M [^\\]\n]*\\]\n";
            def words: . as $t | ([match(dated; "g")] | last) as $m
                | if $m then $t[($m.offset + $m.length):] else $t end;
            [.[] | select(.type=="response_item" and .payload.type=="message" and .payload.role==$role) | .payload
             | txt | select(length>0)
             | select($role!="user" or ((ltrimstr("\n") | test("^\\s*<(environment_context|user_instructions|permissions instructions|recommended_plugins)|^\\s*# AGENTS.md instructions")) | not))
             | if $role=="user" then words else . end
            ] | last // ""' "$TRANSCRIPT_PATH" 2>/dev/null; }
        USER_TEXT=$(CODEX_TEXT user)
        ASSISTANT_TEXT=$(CODEX_TEXT assistant)
    fi

    if [ -z "$USER_TEXT" ] && [ -z "$ASSISTANT_TEXT" ]; then
        # Nothing worth saving is a log that was read and holds no words (a turn
        # of tool calls only, or an empty file). A log that cannot be read as
        # either harness's shape is a failed save, told to the mind.
        KNOWN=$(jq -rs '[.[] | select((.type=="user" or .type=="assistant")
                  or (.type=="response_item" and (.payload.type=="message" or .payload.type=="function_call" or .payload.type=="function_call_output" or .payload.type=="reasoning" or .payload.type=="custom_tool_call" or .payload.type=="custom_tool_call_output" or .payload.type=="local_shell_call")))] | length' \
                "$TRANSCRIPT_PATH" 2>/dev/null)
        if [ -s "$TRANSCRIPT_PATH" ] && { [ -z "$KNOWN" ] || [ "$KNOWN" = "0" ]; }; then
            _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
                '{ts:$ts, session_id:$sid, status:"fail", reason:"unreadable-transcript"}')"
            _note "the memory of the last turn" "the log of the turn could not be read, so nothing of it was saved"
            rm -rf "$RUN_DIR"
            exit 0
        fi
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            '{ts:$ts, session_id:$sid, status:"skip", reason:"no-content"}')"
        rm -rf "$RUN_DIR"
        exit 0
    fi

    CHUNK=$(printf '## User\n%s\n\n## Assistant\n%s\n' "$USER_TEXT" "$ASSISTANT_TEXT")
    printf '%s' "$CHUNK" > "$RUN_DIR/input.md"

    if [ -z "$HIVE_TOOLS_TOKEN" ]; then
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"no-token"}')"
        _note "the memory of the last turn" "this mind has no key for the hive's tools"
        rm -rf "$RUN_DIR"
        exit 0
    fi

    # Multi-class sweep: classify each turn against three branches in one
    # Ollama call. Routing per branch:
    #   feedback  → save to VS, data_class=feedback
    #   person    → POST /graph/query validates the name resolves to a single
    #               Person node; if so and the chunk doesn't fit the KG
    #               schema (prose, not structured fact), save prose to VS
    #               with a "[About <Name>]" prefix for name-search recall.
    #   tech      → save prose to VS with data_class=current-state|future-state.
    #   self      → dropped. Nothing here acts on it: a mind's soul is
    #               changed only by the mind, through its own review.
    # The "fits KG schema?" gate is the only drop signal beyond presence —
    # if the chunk would be a typed node/edge, structured writes are the
    # job of an explicit in-turn skill, not the autonomous sweep.
    FEEDBACK_SPEC=$(cat "$SPECS_DIR/feedback.md" 2>/dev/null)
    if [ -z "$FEEDBACK_SPEC" ]; then
        _note "the memory of the last turn" "the description of what is worth saving could not be read, so this turn was judged without it"
    fi

    # --- Fetch KG schema and format as a compact <kg-schema> block ---
    KG_SCHEMA_RESP=$(curl -sS -f -m 5 -G -H @<(_lucent_header) "$LUCENT_URL/graph/schema" 2>/dev/null)
    if [ $? -ne 0 ]; then
        KG_SCHEMA_RESP='{}'
        _note "the memory of the last turn" "the memory store's shape could not be fetched, so the judging of this turn ran without it"
    fi
    printf '%s' "$KG_SCHEMA_RESP" > "$RUN_DIR/kg-schema.json"
    KG_SCHEMA_BLOCK=$(printf '%s' "$KG_SCHEMA_RESP" | jq -r '
        def fmt_type: "- " + .name + " (" + .kind + ") required=" + ((.schema.required // []) | join(",")) + " optional=" + ((.schema.optional // []) | join(","));
        def fmt_edge: "- " + .name + " " + (.endpoints // [] | map(.from + "→" + .to) | join(" | "));
        "Node types:\n" + ((.types // []) | map(fmt_type) | join("\n")) +
        "\n\nEdge types:\n" + ((.edges // []) | map(fmt_edge) | join("\n"))
    ' 2>/dev/null)

    SCHEMA_JSON=$(jq -nc '
        {
            type: "object",
            properties: {
                feedback: {
                    type: "object",
                    properties: {
                        present: { type: "boolean" },
                        content: { type: "string" },
                        reason:  { type: "string" }
                    },
                    required: ["present","content","reason"],
                    additionalProperties: false
                },
                person: {
                    type: "object",
                    properties: {
                        present:      { type: "boolean" },
                        name:         { type: "string" },
                        prose:        { type: "string" },
                        fits_schema:  { type: "boolean" },
                        reason:       { type: "string" }
                    },
                    required: ["present","name","prose","fits_schema","reason"],
                    additionalProperties: false
                },
                tech: {
                    type: "object",
                    properties: {
                        present:      { type: "boolean" },
                        data_class:   { type: "string", enum: ["current-state","future-state",""] },
                        prose:        { type: "string" },
                        fits_schema:  { type: "boolean" },
                        reason:       { type: "string" }
                    },
                    required: ["present","data_class","prose","fits_schema","reason"],
                    additionalProperties: false
                },
                self: {
                    type: "object",
                    properties: {
                        present: { type: "boolean" },
                        reason:  { type: "string" }
                    },
                    required: ["present","reason"],
                    additionalProperties: false
                }
            },
            required: ["feedback","person","tech","self"],
            additionalProperties: false
        }')

    PROMPT=$(printf 'Classify the conversation turn below against four branches. Branches are independent — set present=true for every branch that applies. Default to present=false for all four; most turns are routine work that should pass through cleanly.\n\n## Branches\n\n1. feedback — the turn contains a stable preference, correction, validated approach, or pushback on the agent that should shape future behavior. If present, write `content` per the feedback spec'\''s "Chunk shape" (imperative rule + Why + How to apply, no transcript quoting).\n\n2. person — the turn contains prose ABOUT a specific named person in Daniel'\''s life (e.g. "Gary likes woodworking"). Set `name` to the person'\''s first name. Set `prose` to a self-contained sentence about that person (do not quote the transcript). Set `fits_schema` true only if the fact would be a typed node/edge in the KG (a property like phone/email/employer, or an explicit relationship edge) — those belong in a structured graph write, NOT this sweep.\n\n3. tech — the turn contains a durable fact about the system, codebase, configuration, or planned future state. Set `data_class` to "current-state" for facts about the present, "future-state" for plans/intentions. Set `prose` to a self-contained sentence stating the fact. Set `fits_schema` true only if the fact would be a typed KG node/edge (Device property, Mind property, etc.).\n\n4. self — the turn is about the agent'\''s own identity, voice, or behavior. Set present=true and skip content fields; nothing is saved from this branch.\n\nWhen present=false for a branch, leave string fields empty and give a one-line reason. When fits_schema=true on person/tech, the sweep drops the chunk (structured facts are written by explicit skills) — but still report present=true so the routing log is accurate.\n\n### Turn\n%s\n\n### Feedback spec\n%s\n\n### <kg-schema>\n%s\n### </kg-schema>\n' "$CHUNK" "$FEEDBACK_SPEC" "$KG_SCHEMA_BLOCK")

    # The request is built and sent by file. printf is the shell's own, so the
    # turn reaches these files without ever being an argument to a program.
    JUDGE="the model that judges what is worth saving"
    printf '%s' "$PROMPT" > "$RUN_DIR/prompt.txt"
    printf '%s' "$SCHEMA_JSON" > "$RUN_DIR/schema.json"
    jq -nc --rawfile p "$RUN_DIR/prompt.txt" --slurpfile s "$RUN_DIR/schema.json" \
        '{prompt: $p, schema: $s[0], memory_work: true}' > "$RUN_DIR/ollama-request.json" 2> "$RUN_DIR/ollama-request-error.txt"
    PREP_EXIT=$?
    if [ $PREP_EXIT -ne 0 ] || [ ! -s "$RUN_DIR/ollama-request.json" ]; then
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            --arg rd "$(basename "$RUN_DIR")" --argjson ex "$PREP_EXIT" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"ollama-call", cause:"not-written", jq_exit:$ex, run_dir:$rd}')"
        _note "the memory of the last turn" "the request to $JUDGE could not be written on this machine, so it was never sent"
        exit 0
    fi
    REQ_BYTES=$(wc -c < "$RUN_DIR/ollama-request.json" | tr -d ' ')
    # The request holds both; a failed run keeps one copy of the turn, not three.
    rm -f "$RUN_DIR/prompt.txt" "$RUN_DIR/schema.json"

    # No -f: the service's own words for an error are the reason, and -f
    # throws them away. curl's complaints go to a file of their own, so they
    # are never read as part of the answer. `memory_work` puts the call ahead
    # of every other request waiting for the model server, and the wait is the
    # tools service's fifteen minutes plus a minute, so the service's own
    # answer, even its timeout, arrives before curl gives up (feature 1119).
    OLLAMA_HTTP=$(curl -sS -m "${AUTO_REMEMBER_JUDGE_WAIT_SECONDS:-960}" -X POST "$HIVE_TOOLS_URL/ollama/structured" \
        -H @<(_tools_header) \
        -H "Content-Type: application/json" \
        --data-binary @"$RUN_DIR/ollama-request.json" \
        -o "$RUN_DIR/ollama-response.json" -w '%{http_code}' 2> "$RUN_DIR/ollama-curl-error.txt")
    OLLAMA_EXIT=$?
    OLLAMA_RESP=$(cat "$RUN_DIR/ollama-response.json" 2>/dev/null)

    # What failed, said as what it was. The model is blamed only when the
    # request reached its service: on 2026-12-07 a request that never left this
    # machine was reported as a model that "could not be reached or refused".
    JUDGE_CAUSE=""
    case "$OLLAMA_HTTP" in ''|*[!0-9]*) OLLAMA_HTTP=0 ;; esac
    if [ $OLLAMA_EXIT -eq 28 ]; then
        JUDGE_CAUSE="no-answer-in-time"
        JUDGE_WHY="no answer came from the service in front of $JUDGE within 120 seconds"
    elif [ $OLLAMA_EXIT -eq 5 ] || [ $OLLAMA_EXIT -eq 6 ] || [ $OLLAMA_EXIT -eq 7 ] || [ $OLLAMA_EXIT -eq 35 ]; then
        JUDGE_CAUSE="unreachable"
        JUDGE_WHY="the service in front of $JUDGE could not be reached, so the turn was never judged"
    elif [ $OLLAMA_EXIT -eq 23 ]; then
        # The service answered and this machine could not keep the answer.
        JUDGE_CAUSE="answer-not-written"
        JUDGE_WHY="the answer from $JUDGE could not be written on this machine, so the turn was not saved"
    elif [ $OLLAMA_EXIT -ge 126 ] || [ $OLLAMA_EXIT -eq 1 ] || [ $OLLAMA_EXIT -eq 2 ] || [ $OLLAMA_EXIT -eq 3 ] || [ $OLLAMA_EXIT -eq 26 ] || [ $OLLAMA_EXIT -eq 27 ]; then
        # curl did not run, or could not start or read what it was to send:
        # the request did not get as far as the service.
        JUDGE_CAUSE="not-sent"
        _CURL_SAID=$(head -c 300 "$RUN_DIR/ollama-curl-error.txt" 2>/dev/null | tr '\n' ' ' | sed -e 's/^.*curl: //' -e 's/^([0-9]*) //' -e 's/ *$//' | cut -c1-90)
        JUDGE_WHY="the request to $JUDGE could not be sent from this machine (${_CURL_SAID:-exit $OLLAMA_EXIT}), so the turn was never judged"
    elif [ $OLLAMA_EXIT -ne 0 ]; then
        JUDGE_CAUSE="connection-failed"
        JUDGE_WHY="the connection to the service in front of $JUDGE failed before an answer arrived whole (curl error $OLLAMA_EXIT)"
    elif [ "$OLLAMA_HTTP" -ge 300 ]; then
        JUDGE_CAUSE="answered-error"
        JUDGE_WHY="the service in front of $JUDGE answered with an error (HTTP $OLLAMA_HTTP)"
    fi
    if [ -n "$JUDGE_CAUSE" ]; then
        cat > "$RUN_DIR/summary.md" <<EOF
session_id: $SESSION_ID
status: FAIL — judging call failed: $JUDGE_CAUSE (curl exit $OLLAMA_EXIT, HTTP $OLLAMA_HTTP)
EOF
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            --arg rd "$(basename "$RUN_DIR")" --argjson ex "$OLLAMA_EXIT" \
            --arg cause "$JUDGE_CAUSE" --argjson http "$OLLAMA_HTTP" --argjson bytes "${REQ_BYTES:-0}" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"ollama-call", cause:$cause, curl_exit:$ex, http:$http, request_bytes:$bytes, run_dir:$rd}')"
        _note "the memory of the last turn" "$JUDGE_WHY"
        exit 0
    fi
    # An answer that is not the verdict asked for is a failure, never "nothing
    # worth saving": it would read as present=false everywhere below.
    if ! printf '%s' "$OLLAMA_RESP" | jq -e '.feedback.present != null and .tech.present != null and .person.present != null' >/dev/null 2>&1; then
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            --arg rd "$(basename "$RUN_DIR")" \
            --argjson bytes "${REQ_BYTES:-0}" \
            '{ts:$ts, session_id:$sid, status:"fail", reason:"ollama-answer-unusable", request_bytes:$bytes, run_dir:$rd}')"
        # The size is said because it is the usual reason: a turn longer than
        # the model can read comes back as no answer at all.
        _note "the memory of the last turn" "$JUDGE was reached and gave no usable answer to a request of $REQ_BYTES bytes"
        exit 0
    fi

    # ========================================================================
    # ROUTE + SAVE — feedback / person / tech (self is never saved here)
    #
    # _store <data_class> <content> <branch_tag> [extra_log_kv]
    # Writes to lucent; logs pass/fail with branch tag for postmortem.
    # ========================================================================
    SAVED_ANY=0
    SAVE_FAILED=0
    _store() {
        local dc="$1" content="$2" branch="$3"
        [ -z "$content" ] && return 0
        # By file, as the judging request is: what the model wrote is as
        # long as the model chose to make it.
        printf '%s' "$content" > "$RUN_DIR/lucent-content-${branch}.txt"
        jq -nc --rawfile c "$RUN_DIR/lucent-content-${branch}.txt" \
            --arg a "$MIND_ID" \
            --arg dc "$dc" \
            '{content: $c, data_class: $dc, tier: "contextual", mind_id: $a, source: "session"}' \
            > "$RUN_DIR/lucent-request-${branch}.json"
        local resp exit_code unwritten=0
        if [ ! -s "$RUN_DIR/lucent-request-${branch}.json" ]; then
            # Nothing to send is not a store that refused.
            unwritten=1; exit_code=26; resp=""
        else
            # curl's complaints go to a file of their own: mixed into the
            # answer, a warning beside a good save reads as a failed one.
            resp=$(curl -sS -f -m 30 -X POST "$LUCENT_URL/memory/store" \
                -H @<(_lucent_header) -H "Content-Type: application/json" \
                --data-binary @"$RUN_DIR/lucent-request-${branch}.json" \
                2> "$RUN_DIR/lucent-curl-error-${branch}.txt")
            exit_code=$?
        fi
        printf '%s' "$resp" > "$RUN_DIR/lucent-response-${branch}.json"
        local eid dd
        eid=$(printf '%s' "$resp" | jq -r '.id // .existing_id // ""' 2>/dev/null)
        dd=$(printf '%s' "$resp" | jq -r '.deduped // false' 2>/dev/null)
        if [ $exit_code -ne 0 ] || [ -z "$eid" ] || [ "$eid" = "null" ]; then
            _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
                --arg rd "$(basename "$RUN_DIR")" --arg br "$branch" --arg dc "$dc" \
                --argjson ex "$exit_code" \
                '{ts:$ts, session_id:$sid, status:"fail", reason:"lucent-write", branch:$br, data_class:$dc, curl_exit:$ex, run_dir:$rd}')"
            case "$branch" in
                feedback) _kind="a memory of a preference or correction" ;;
                person)   _kind="a memory about a person" ;;
                *)        _kind="a memory about the system" ;;
            esac
            if [ $unwritten -eq 1 ]; then _why="the save could not be written on this machine, so it was never sent to the memory store"
            elif [ $exit_code -ne 0 ]; then _why="the memory store could not be reached or refused the save"
            else _why="the memory store said it saved it but named nothing that was saved"; fi
            _note "$_kind" "$_why"
            SAVE_FAILED=1
            return 1
        fi
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
            --arg br "$branch" --arg dc "$dc" --arg eid "$eid" --argjson dd "$dd" \
            '{ts:$ts, session_id:$sid, status:"pass", branch:$br, data_class:$dc, entry_id:$eid, deduped:$dd}')"
        SAVED_ANY=1
        return 0
    }

    # --- feedback branch ---
    FB_PRESENT=$(printf '%s' "$OLLAMA_RESP" | jq -r '.feedback.present // false' 2>/dev/null)
    FB_CONTENT=$(printf '%s' "$OLLAMA_RESP" | jq -r '.feedback.content // ""' 2>/dev/null)
    if [ "$FB_PRESENT" = "true" ] && [ -n "$FB_CONTENT" ]; then
        _store feedback "$FB_CONTENT" feedback
    fi

    # --- person branch ---
    P_PRESENT=$(printf '%s' "$OLLAMA_RESP" | jq -r '.person.present // false' 2>/dev/null)
    P_FITS=$(printf '%s' "$OLLAMA_RESP" | jq -r '.person.fits_schema // false' 2>/dev/null)
    P_NAME=$(printf '%s' "$OLLAMA_RESP" | jq -r '.person.name // ""' 2>/dev/null)
    P_PROSE=$(printf '%s' "$OLLAMA_RESP" | jq -r '.person.prose // ""' 2>/dev/null)
    # A name is short. One that is not is the model writing something else
    # there, and it is the one thing below that still travels as an argument.
    if [ "$P_PRESENT" = "true" ] && [ "$P_FITS" != "true" ] && [ -n "$P_NAME" ] && [ ${#P_NAME} -gt 200 ]; then
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" --argjson n "${#P_NAME}" \
            '{ts:$ts, session_id:$sid, status:"discard", branch:"person", reason:"name-too-long", name_chars:$n}')"
    elif [ "$P_PRESENT" = "true" ] && [ "$P_FITS" != "true" ] && [ -n "$P_NAME" ] && [ -n "$P_PROSE" ]; then
        # Naive entity_name lookup — proceed only if exactly one Person matches.
        # The name travels in the body — a query string put it in Zeek's
        # http.log, uvicorn's access log and Loki. `-f` so an unreachable or
        # refusing graph is distinguishable from a name that did not resolve:
        # curl without it exits 0 on a 404, jq reads no count, and the
        # observation is discarded under a reason that sends whoever reads
        # the log into the knowledge graph instead of at the route.
        PERSON_RESP=$(curl -sS -f -m 5 -X POST -H @<(_lucent_header) \
            -H "Content-Type: application/json" \
            --data-binary "$(jq -nc --arg n "$P_NAME" '{names:[$n], depth:1}')" \
            "$LUCENT_URL/graph/query" 2>/dev/null)
        PERSON_CURL=$?
        PERSON_COUNT=$(printf '%s' "$PERSON_RESP" | jq -r '.results[0].count // 0' 2>/dev/null)
        PERSON_TYPE=$(printf '%s' "$PERSON_RESP" | jq -r '.results[0].matches[0].properties.type // ""' 2>/dev/null)
        if [ "$PERSON_CURL" != "0" ]; then
            _note "a memory about a person" "the memory store could not say who the person is"
            SAVE_FAILED=1
            _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
                --arg nm "$P_NAME" --arg rc "$PERSON_CURL" \
                '{ts:$ts, session_id:$sid, status:"discard", branch:"person", reason:"graph-unreachable", name:$nm, curl_exit:$rc}')"
        elif [ "$PERSON_COUNT" = "1" ] && [ "$PERSON_TYPE" = "Person" ]; then
            P_TAGGED_CONTENT="[About $P_NAME] $P_PROSE"
            _store current-state "$P_TAGGED_CONTENT" person
        else
            _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" \
                --arg nm "$P_NAME" --arg ct "${PERSON_COUNT:-0}" --arg ty "$PERSON_TYPE" \
                '{ts:$ts, session_id:$sid, status:"discard", branch:"person", reason:"name-unresolved", name:$nm, count:$ct, type:$ty}')"
        fi
    fi

    # --- tech branch ---
    T_PRESENT=$(printf '%s' "$OLLAMA_RESP" | jq -r '.tech.present // false' 2>/dev/null)
    T_FITS=$(printf '%s' "$OLLAMA_RESP" | jq -r '.tech.fits_schema // false' 2>/dev/null)
    T_DC=$(printf '%s' "$OLLAMA_RESP" | jq -r '.tech.data_class // ""' 2>/dev/null)
    T_PROSE=$(printf '%s' "$OLLAMA_RESP" | jq -r '.tech.prose // ""' 2>/dev/null)
    if [ "$T_PRESENT" = "true" ] && [ "$T_FITS" != "true" ] && [ -n "$T_PROSE" ] \
       && { [ "$T_DC" = "current-state" ] || [ "$T_DC" = "future-state" ]; }; then
        _store "$T_DC" "$T_PROSE" tech
    fi

    # --- nothing saved → log + clean up ---
    if [ "$SAVED_ANY" = "0" ] && [ "$SAVE_FAILED" = "0" ]; then
        FB_REASON=$(printf '%s' "$OLLAMA_RESP" | jq -r '.feedback.reason // ""' 2>/dev/null)
        FB_REASON=${FB_REASON:0:500}
        _log "$(jq -nc --arg ts "$ISO_NOW" --arg sid "$SESSION_ID" --arg rs "$FB_REASON" \
            '{ts:$ts, session_id:$sid, status:"discard", reason:$rs}')"
        rm -rf "$RUN_DIR"
        exit 0
    fi

    # The evidence of a failed save is kept, not deleted with the good runs.
    [ "$SAVE_FAILED" = "0" ] && rm -rf "$RUN_DIR"
) > /dev/null 2>&1 &
disown
exit 0
