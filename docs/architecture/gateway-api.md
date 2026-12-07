# Gateway API

The FastAPI gateway (`hive-comms`, built from `nervous-system/comms/server.py`, host port 8426) is the single entry point for all clients. Discord, Telegram, the scheduler, and any REST consumer all talk to it — never directly to Claude.

## Endpoints

### Sessions

| Method | Path | Purpose |
|--------|------|---------|
| `POST` | `/sessions` | Create a new session |
| `GET` | `/sessions` | List active sessions |
| `GET` | `/sessions/{id}` | Get session detail |
| `DELETE` | `/sessions/{id}` | Kill a session |
| `POST` | `/sessions/{id}/message` | Send a message (SSE streaming response) |
| `POST` | `/sessions/{id}/activate` | Activate session on a surface |
| `POST` | `/sessions/{id}/model` | Switch model mid-session |
| `WS` | `/sessions/{id}/stream` | WebSocket bidirectional stream |

### Other

| Method | Path | Purpose |
|--------|------|---------|
| `GET` | `/models` | List available models |
| `GET` | `/roles/{slug}/holders` | The minds holding a role right now: `{"role", "exists", "minds": [{"mind_id", "name"}]}`. Read live, id and name only. A mind's credential is told only the minds of its own owner; the admin credential is told all; a caller with no owner and no admin right gets an empty list. A role nobody holds, or that does not exist (`exists` false), answers 200 with an empty list |
| `POST` | `/command` | Route slash commands (`/new`, `/clear`, `/model`, etc.) |

HITL approval is not a gateway endpoint — it's handled by `hive-tools`'
own server (`GET /hitl/{request_id}`, `POST /hitl/{request_id}/respond`),
called directly by the bot that needs approval (see
[hive-tools.md](hive-tools.md)).

## Creating a Session

```http
POST /sessions
Content-Type: application/json

{
  "surface": "terminal",
  "surface_id": "alice",
  "client_ref": "terminal-1",
  "model": "sonnet",
  "surface_prompt": "Optional context prepended to the session",
  "allowed_directories": ["<external-project-path>"],
  "name": "CoS: Session names",
  "color": "#5c913b"
}
```

`allowed_directories` grants Claude Code access to paths outside the default working directory (`/usr/src/app`). See [Directory Access](#directory-access) below.

`name` and `color` label the conversation, and are stamped on the row as it is
created — a mind opening a conversation for a job should not have to name it
with a second call, because a second call is one that can be skipped or lost
with the turn that was going to make it, leaving a row every picker draws as
the mind's own name. The name is trimmed and cut to 40 characters, so read the
stored value back off the response rather than assuming what was sent: that is
also the only way to tell a gateway that understood these fields from an older
one, which ignores them and answers 200 with `"name": null`.

Both are guarded by the same credential as `PUT /sessions/{id}/name` — the
rename token, or the admin token presented the ordinary way in
`Authorization`. A create carrying neither field needs no such credential.
An invalid `color` is refused with 400 and no session is created.

## Sending a Message

```http
POST /sessions/{id}/message
Content-Type: application/json

{
  "content": "Your message here"
}
```

Response is an SSE stream. Each event is a JSON object with `type` and `content` fields. The stream closes when Claude finishes responding.

A turn ends on a `result` event. When somebody called `POST /sessions/{id}/interrupt` while the turn was running and the mind carried the interrupt out, the gateway ends the turn on a `result` carrying `"stopped_on_request": true` (with `"stop_reason": "stopped"`, `"is_error": false`), whether the mind sent its own result or only closed the stream. A stream that ends with no `result` and no such field is a connection that dropped, and a surface shows it as a fault. The interrupt is recorded in the gateway's memory only: a gateway restart between the interrupt and the end of the stream loses it, and that turn reads as a dropped connection.

## Slash Commands

`POST /command` handles slash commands routed from clients:

| Command | Effect |
|---|---|
| `/new [dir...]` | Kill active session, create a new one |
| `/clear [dir...]` | Alias for `/new` |
| `/model [name]` | Switch model on the active session, or list available models with no argument |
| `/sessions` | List selectable sessions |
| `/switch <id\|number>` | Activate a different session on this surface |
| `/kill <id\|number>` | Kill a specific session |
| `/prune` | Kill every session for this owner except the active one |
| `/status` | Session counts (total / running) |
| `/remember` | Points at the automatic memory pipeline — no direct action |

## Directory Access

Claude Code sessions use a two-layer model to access directories outside `/usr/src/app`:

**Layer 1 — Bind mount** (the mind's own `container/compose.yaml` fragment): the host path must be mounted into the mind's container at the same path on both sides, so `--allowedDirectory` values match on the host and inside the container. There's no fixed set of mount env vars — add whatever bind mount your use case needs to the fragment (see `minds/example/container/compose.yaml` for the pattern: `${HOST_PROJECT_DIR:-.}:/usr/src/app:rw` is the one every mind already gets).

**Layer 2 — Per-session permission** (`--allowedDirectory`): Bind mounts alone do not grant Claude Code access. Each session must explicitly request permission at creation time via `allowed_directories`, or via the `/new` command:

```
/new <external-project-path>
```

Both layers are required. Neither works without the other.

## Session Model

Each session is a Claude CLI (or Codex CLI) subprocess managed by `nervous-system/comms/sessions.py`. Sessions are stored in the hive's Postgres, reached through `hive_data`. The session manager handles:

- **Process pool**: one subprocess per active session
- **Explicit ends only**: a session is suspended or closed when somebody asks
  for it — `/kill`, `/prune`, `POST /sessions/{id}/suspend`, a rotation
  retiring its own row. Nothing ends a conversation on a timer. Inactivity is
  not evidence of abandonment, and a channel that fires weekly or a pane left
  open over a holiday are both ordinary.
- **Last-active tracking**: updated on every streamed event, and by
  `record_turn`, which is the only write a browser terminal's turn ever makes
- **Resume**: sessions can be resumed by passing `resume_session_id` at creation
