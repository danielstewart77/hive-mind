# Session creation acknowledgement and recovery

This is a narrow gateway creation protocol, not a service admission/restart gate.

## Durable states

- `starting`: bootstrap succeeded and the fresh id is persisted; the mind has
  not yet confirmed the start. For thirty seconds this is a creation in
  flight, which nothing else settles.
- `creation_unknown`: the request may have reached the mind and nothing came
  back, or the mind said starting failed and could not then be told to end
  what it left.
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

- Never sent, or refused before anything started: a connection refused or a
  name that does not resolve, no credential to present, a mind being renamed,
  a 401, a 4xx, or the mind's explicit preflight refusal (`{reason:
  preflight_refused, spawn_started: false}`). The session did not start, and
  the fresh row is deleted.
- The mind answered that starting failed (any other status, such as a harness
  that died part-way): its handler has finished, so it is asked to end that
  session id, and the row is deleted once it says the session is gone (a 2xx
  or a 404). If it cannot be told, the row becomes `creation_unknown`.
- Sent, and nothing came back (a timeout, a dropped connection): the row
  becomes `creation_unknown` and the mind is not told to end anything. The
  mind's handler does not stop because the gateway stopped listening; it runs
  on and registers the session when the harness is up, and a mind asked to
  end a session it has not registered yet ends nothing. Deleting the row here
  would leave a running process nothing can find.

The person is told what happened under a stable reason code, with the mind's
own stated reason when it gave one: the `error` string of its JSON answer, cut
to 300 characters. That is what a mind writes for a person ("codex is not
logged in"). Nothing else of an upstream body is shown or logged.

Inside the gateway the spawn call reports a mind's refusal or failure as
`MindSpawnFailed`, a plain `RuntimeError` and deliberately not a
`MindCallFailed`. A turn, a rotation and a switch all respawn a conversation
and catch `MindCallFailed` to carry on with what was there; a spawn the mind
refused has to fail those loudly, as it always did. Creating a session is the
one caller that reads its `kind`.

## Settling an unconfirmed session

`POST /sessions/{id}/reconcile-creation`, under the existing owner policy. One
authenticated `GET /sessions` to the mind, bounded to five seconds:

- the mind lists the id: it started. The row becomes `running`, bound to no
  surface, and is picked up like any conversation nothing is holding.
- the mind answers and does not list it, two minutes or more after the row was
  written: it did not start, or did not survive the mind restarting. The mind
  is told to end it all the same, and the row is deleted.
- the mind answers and does not list it sooner than that: it may still be
  starting it. Unknown, and nothing changes.
- the mind does not answer: unknown, and nothing changes.

Creating a session settles first. Before a new row is written, any unconfirmed
row from the same surface address for the same mind is reconciled; if it is
still unknown, the create answers 503 naming that session and makes no new
row. So there is at most one unconfirmed session per address, however often a
wake, a bot or the scheduler retries, and a mind that is merely slow is not
sent a second start on top of the first. A session belongs to its mind's
owner, so the rows this settles are the caller's own.

Deleting one is the ordinary delete: the mind is told to end the session, and
the row goes whether or not the mind answers. That is the owner's call to
make; refusing it left rows nothing could remove. A session deleted while the
mind is still starting it is ended on the mind when the start completes.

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
