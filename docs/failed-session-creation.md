# Session creation acknowledgement and recovery

This is a narrow gateway creation protocol, not a service admission/restart gate.

## Durable states

- `starting`: bootstrap succeeded and the fresh UUID is persisted, but remote
  acceptance/publication has not completed. A gateway restart leaves this state
  discoverable; it is not treated as an ended conversation.
- `creation_unknown`: the POST outcome or publication outcome is uncertain.
- `accepted_unbound`: the authenticated mind confirmed this UUID in its actual
  `GET /sessions` adapter listing, but the gateway has not selected it on a
  surface. It remains unbound across gateway restarts.
- `running`: acknowledged and successfully selected on its surface.

All three creation states are returned by the ordinary owner-filtered
`GET /sessions` and `GET /sessions/{id}` APIs. They are excluded from automatic
active-session/turn processing. Starting/unknown cannot activate, attach, send,
switch model/harness, suspend, resume or delete. Accepted-unbound must be
explicitly activated after another read-only confirmation; attach/send remain
blocked until then. All three states reject interrupt, effort teardown/respawn,
and Remote Control start/stop before any remote call, RC teardown or CLI launch.
None of these operations silently re-POSTs a pending UUID.
A canceled state write can leave `starting` rather than `creation_unknown`; both
have the same discoverable, non-running recovery semantics.

## Safe recovery action

An authorized owner/mind uses `POST /sessions/{id}/reconcile-creation` with their
own gateway credential. The existing SessionAccess/UserAccess owner policy
applies. The action makes one authenticated `GET /sessions` to the recorded
mind, bounded to five seconds. This is the actual mind server listing of its
adapter session IDs and `status: running`, not a guessed health heuristic.

- If the UUID is present, it becomes `accepted_unbound`. No surface selection
  changes. The owner can then explicitly use the existing activation route.
  Activation read-confirms the identity again (including after a further
  gateway restart) and binds the already accepted process without a spawn.
  The no-kill/no-release recovery guarantee is for reconciliation and
  same-surface activation; ordinary cross-surface adoption retains its
  separately defined outgoing-terminal release semantics.
- If the query fails, is refused, is malformed, or does not list the UUID, the
  state remains unknown/starting. Absence does not establish no-start while a
  delayed POST may still arrive. The action never deletes, kills or retries the
  remote process. Another bounded read may be requested later; no retry loop or
  unattended recovery job is installed.

Creation HTTP 503 responses carry stable safe reason codes, and uncertain
outcomes include the generated `session_id` and reconciliation path. Bodies and
broker exception strings are never reflected into these responses. No upstream
body is logged by the spawn failure handler. Cleanup/state-write diagnostics
record identity and exception type only, not driver/provider diagnostic text.

## Refusal boundary

A connector/DNS failure, HTTP 401, or explicit 4xx refusal is treated as no-start
and deletes only the fresh UUID. The expected mind's preflight HTTP 503 contract
is `{reason: preflight_refused, spawn_started: false}` and is also definite
no-start: it is produced before adapter start. Arbitrary 5xx, timeout and reset
are not definite refusal. Older minds without the structured preflight contract
are conservatively retained for reconciliation. Definite-cleanup errors are
bounded to five seconds, separately logged, and do not replace the original
spawn exception; cancellation is never converted into a transport failure.

## Surface arbitration and publication rollback

Bootstrap precedes persistence. The new row never displaces a binding until
remote acceptance. Creation remembers the observed prior binding inside its
insert transaction, and publication compares that expected ID atomically:
`UPDATE ... WHERE session_id = prior`, or `INSERT ... ON CONFLICT DO NOTHING`
for an initially absent key. This is not a lock on a nonexistent row.

A newer creator/activation selection wins. A slow accepted creator whose CAS
loses stays `accepted_unbound`; it does not overwrite the newer selection.
No predecessor is restored or resurrected, so failed creation does not require
binding compensation. Same-ID ABA is not detected without a binding generation.

Binding and conditional status update share one PostgreSQL transaction. A
zero-row status update is not success. Database publication failure/cancellation
rolls both writes back and retains a discoverable identity for read-only
reconciliation. Unexpected programming errors still propagate; the surviving
`starting` identity remains discoverable rather than falsely `closed`.

The ordinary delete endpoint refuses unacknowledged creation states, preventing
an in-flight POST from outliving deletion of its only identity. Privileged
out-of-band SQL deletion is not fenced by this gateway protocol. Mind removal is
held by the existing session-to-mind RESTRICT foreign key. This change does not
provide distributed spawn admission or protect against arbitrary direct
privileged database mutations.

## Isolated validation

Run the versioned recipe on an authorized Docker host:

`sh nervous-system/tests/run_failed_creation_regressions.sh /absolute/isolated/checkout`

Use that checkout's tracked `modules/hive-data` and `modules/hive-surfaces`
source trees (not a separate reviewer's dependency snapshot).
The recipe creates a private test venv in the disposable runner, not a service
venv, and removes only its own uniquely named containers and network on exit.

The regression suite uses a uniquely named private PostgreSQL container and
network, with no published ports or production volumes. `comms_pg_fixture`
delegates to the shared claimed scratch database fixture; migrations and CAS/FK
checks run on real PostgreSQL. Gateway tests exercise the full actual ASGI app,
UserAccess and SessionAccess without service startup. Local HTTP mind doubles
record real POST/GET/DELETE traffic, including acceptance before dropped or
10-second-timeout responses. The actual mind ASGI endpoint and bearer middleware
are exercised for no-start preflight refusal. No provider/CLI is started and no
production database, process, held terminal, service or credential is used.
