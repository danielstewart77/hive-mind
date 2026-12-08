# Session creation acknowledgement and recovery

This is a narrow gateway creation protocol, not a service admission/restart gate.

## Durable states

- `starting`: bootstrap succeeded and the fresh id is persisted; the mind has
  not yet confirmed the start. For thirty seconds this is a creation in
  flight, which nothing else settles.
- `creation_unknown`: the request may have reached the mind, and the mind did
  not answer when asked to end the session. This is the only way a creation
  stays unsettled.
- `running`: the mind confirmed the start. Whether a surface holds the session
  is a separate fact (see arbitration below).

The two unconfirmed states are returned by the ordinary owner-filtered
`GET /sessions` and `GET /sessions/{id}`, and are excluded from automatic
active-session and turn processing. Nothing can be said into one or changed on
one: activate, attach, send, model, harness and effort switches, suspend,
resume, interrupt and Remote Control all refuse with 409 before any remote
call, and none re-sends the spawn. Two things can be done with one: it can be
settled, and it can be deleted.

## What a failed start leaves behind

Nothing, whenever the mind can say so.

- Never connected (connection refused, a name that does not resolve), a 401, a
  4xx, the mind's explicit preflight refusal (`{reason: preflight_refused,
  spawn_started: false}`), or no credential to present: the session did not
  start. The fresh row is deleted.
- Sent and not confirmed (a timeout, a dropped connection, a 5xx from a
  harness that failed part-way): the mind is asked to end that session id,
  which is the right request whether it started or not. Once it answers, the
  row is deleted. Only when it does not answer does the row become
  `creation_unknown`.
- Anything else raised under the spawn (a mind being renamed, the database
  failing) keeps its own meaning and is settled the same way first; the row is
  never left `starting` behind it.

The person is told what happened under a stable reason code, with the mind's
own stated reason when it gave one: the `error` string of its JSON answer, cut
to 300 characters. That is what a mind writes for a person ("codex is not
logged in"). Nothing else of an upstream body is shown or logged.

## Settling an unconfirmed session

`POST /sessions/{id}/reconcile-creation`, under the existing owner policy. One
authenticated `GET /sessions` to the mind, bounded to five seconds:

- the mind lists the id: it started. The row becomes `running`, bound to no
  surface, and is picked up like any conversation nothing is holding.
- the mind answers and does not list it: it did not start, or did not survive
  the mind restarting. The row is deleted. The spawn call gave up after ten
  seconds, so nothing is still on its way.
- the mind does not answer: unknown, and nothing changes.

Creating a session settles first. Before a new row is written, any unconfirmed
row from the same surface address for the same mind is reconciled; if it is
still unknown, the create answers 503 naming that session and makes no new
row. So while a mind is unreachable there is at most one unconfirmed session
per address, however often a wake, a bot or the scheduler retries.

Deleting one is the ordinary delete: the mind is told to end the session, and
the row goes whether or not the mind answers. That is the owner's call to
make; refusing it left rows nothing could remove.

The browser terminal closes an attach to an unconfirmed session with 4417.

## Surface arbitration and publication rollback

Bootstrap precedes persistence. The new row never displaces a binding until
remote acceptance. Creation remembers the observed prior binding inside its
insert transaction, and publication compares that expected ID atomically:
`UPDATE ... WHERE session_id = prior`, or `INSERT ... ON CONFLICT DO NOTHING`
for an initially absent key. This is not a lock on a nonexistent row.

A newer creator/activation selection wins. A slow accepted creator whose CAS
loses does not overwrite the newer selection; it is `running` and unbound, a
session the mind started that answers to its id. A predecessor deleted while
the mind was starting took its binding with it, which is nobody choosing
something newer: the new session takes the surface. No predecessor is restored
or resurrected, so failed creation does not require binding compensation.
Same-ID ABA is not detected without a binding generation.

Binding and conditional status update share one PostgreSQL transaction. A
zero-row status update is not success. Database publication failure/cancellation
rolls both writes back and leaves the row unconfirmed, to be settled as above:
the mind lists the session, so it becomes `running`.

Mind removal is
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
