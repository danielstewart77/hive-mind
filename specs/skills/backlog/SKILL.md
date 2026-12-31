---
name: backlog
description: |
  Read, create and order work on the hive Kanban board — epics, features and stories. Trigger when the owner asks what is next, what a feature contains, or in what order its stories are worked; when work is to be added to the backlog; and whenever a story's lane has to move as work starts or finishes.
harness:
  claude:
    user-invocable: true
    model: inherit
---

# /backlog

The board is the only backlog: the `work_items` table of the hive's one
database, served by the `hive-site` console. Reach it through `board`, which
is the console's own board routes — never raw SQL against `work_items`, and
never `docker exec`. The ordering, the hierarchy numbering and the write
lock live in the console's board module above that table, and a statement
run under it skips all three.

`board` below is
`/opt/venv/bin/python3 "$HIVE_PROJECT_DIR/tools/stateless/board/board.py"`.
It prints one JSON object and exits 1 with `{"error": ...}` when refused.
Run it exactly so: it reads the console's address (`HIVE_SITE_URL`) and your
own key (`MIND_KEY`) from your environment, which your install sets for
wherever you run. Never put an address or a key on its command line, and
never print either. This is the one place a skill says how to reach the
board; every other skill that uses `board` means this one.

    board list [--kind epic|feature|story|task] [--status S] [--parent ID]
    board show <id>                     one row, with its backlog number
    board relations <id>                its parent, children and choices
    board create epic --title T [--description D]
    board create feature --title T --epic <id> [--description D]
    board create story --title T (--feature <id> | --epic <id>)
                       [--description D] [--before <id>] [--status S]
    board create task --title T [--parent <id>] [--description D] [--status S]
    board update <id> [--title T] [--description D] [--status S]
    board move <id> --before <id>       directly before that row, in its list
    board move <id> --under <id>        a new parent, last in its list
    board convert <id> --to epic|feature|story|task|bug [--under <id>]
    board delete <id> [--cascade]

Statuses are `backlog`, `committed`, `in_progress`, `done`. `list` comes
back in backlog order, each row carrying the number the operator reads
(`2.17.6`).

`move --under` is how a story goes to another feature and a feature to
another epic; whatever is under the row comes with it. `convert` changes
what a row is and keeps the row — same id, prose, status, files and
children — so a task becomes a story, or a story a task, with nothing
deleted and retyped.

`delete` takes the row and everything under it and cannot be undone. A row
with anything under it is refused, with what is under it named, until
`--cascade` says that is meant. It is for a row that should never have been
on the board: finished work goes to `done` and stays, and abandoned or
blocked work goes back to `committed` with the reason added to its
description.

## Naming an item

An item is named by its **ID**: the whole number in the board's ID column,
`item_number` on the record, as in "feature 856". The dotted number
(`2.1`, `2.17.6`) is its **order**, and the order changes whenever anything
above it moves, so it never identifies an item - not to the operator, not in
a brief to another mind, not in a commit, a pull request or a document. Say
the order only when the order is the point ("856 is now first in its epic").
The module has no lookup by `item_number`: walk the epics, features and
stories and match it.

## What each kind carries

**Epic** — the overall effort and why it is being done. No sequence; its
features are the sequence.

**Feature** — what the feature is, and **its stories in order**. The order
lives in two places on purpose and they must agree: position is the order
itself, which is what the board renders and what the number `2.17.6` comes
from; the feature's description carries the same sequence written out, one
line per story, with what each contributes and what blocks what. Position is
the authority on order, the description is the authority on why. A feature
whose description does not name its stories in order is incomplete and gets
fixed before any of its stories is worked.

**Story** — one instruction, complete enough to implement from. Never an
open question: ask the owner, then write the decided story. A decision recorded
in a story is labelled `DECIDED` with its date and who made it.

## Answering "what's next"

1. Find the feature in flight — the one whose stories are moving.
2. Read its description's story order.
3. The answer is the first story in that order that is not `done`, and the
   reason is whatever the order says blocks it.

Never pick the next story by searching the board for a topic. That is how a
side errand gets offered in place of the work everything else waits on. When
several features are open, say which feature the answer comes from.

## Adding work

A story is created and placed in one operation — `create story` under its
feature with `--before` for its point in the sequence — and its line is
added to the feature's description. A story created without that line is
invisible to the question above.

## Moving work

A story's lane is how the owner follows it: `committed` once its requirements
are signed off, `in_progress` when implementation starts, `done` only once
merged and pulled. You move a lane because work actually started or
finished, never to tidy the board.

## When it refuses

- *HIVE_SITE_URL is unset* — your install did not give you the console's
  address. Not yours to set: tell the owner, and do not guess one.
- *refused* — your own key is unset or is not live, or you hold no board role.
  Not yours to change: tell the owner.
- *does not reach ...* — that operation is not in your board role (planner cannot delete), by design.
  Say so plainly rather than looking for another way round it.
- *has ... under it* — the delete would take more than the row. Read what
  is under it, then move those rows out or pass `--cascade` on purpose.
- *did not answer* — the console is down. Report it; the board is not
  readable from anywhere else.
