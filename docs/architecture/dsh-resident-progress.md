# DSH resident progress ownership

Resident stdout lives across requests and idle/background work. A tool start
(`tool`) or completion (`tool_done`) must carry a nonempty outer string `id`
matching a pending request. The nested tool `id` is the call ID, not its owner.
An explicit `unsolicited: true` tool event never belongs to a pending request,
even if it also carries that request's ID. An unsolicited tool event is dropped quietly: the runner has said it is
nobody's. From a runner whose ready line lists `tool_owner` in `reports`,
unknown, retired, malformed and untagged tool events are discarded with a
protocol warning, not attributed to the current turn.

A runner whose ready line does not list `tool_owner` is one built before tool
lines were tagged. Its untagged tool events go to the turn in hand, as they
always did. The adapter loads when a mind restarts and the runner changes when
the harness is rebuilt, so the two never switch together, and an adapter that
dropped an older runner's lines would leave every turn with no progress and
stop a mind working in silence as stalled.

A delegate's tool events arrive tagged with the request the delegate was
started under, and are that request's progress.

Valid owned tool starts still stream immediately as non-observer assistant
frames and feed the silence watchdog with the producer's effective command
limit; owned completions record completion and restart silence accounting.
The producer must tag events truthfully with their original request ownership;
the receiver cannot detect an old call falsely stamped with a new request ID.
Producer-side late-call correlation is a separate required paired fix.

Explicit request IDs on deltas and goal progress are preserved and matched to
pending requests rather than discarded. Existing untagged resident prose,
goal progress and request-refusal routing remains compatible. Completed
messages, reports, readiness, stderr and unsolicited message delivery retain
their existing paths. This contract does not change one-shot goal dispatch:
its dedicated process may still emit untagged tool start/completion lines.
