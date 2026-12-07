# DSH resident progress ownership

Resident stdout lives across requests and idle/background work. A tool start
(`tool`) or completion (`tool_done`) must carry a nonempty outer string `id`
matching a pending request. The nested tool `id` is the call ID, not its owner.
An explicit `unsolicited: true` tool event never belongs to a pending request,
even if it also carries that request's ID. Unknown, retired, malformed and
untagged tool events are discarded with a protocol warning, not attributed to
the current turn. No legacy resident tool fallback is enabled: ownership cannot
be inferred safely from the currently active request.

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
