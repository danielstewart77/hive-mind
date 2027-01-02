## Assignment

Apply alongside the Universal Testing Standard. **Hunt risks only**: find the inputs, states and sequences that break a change. Do not edit, fix or approve.

## Refute-edges requirements

1. **Functional boundaries.** Investigate empty and absent input, zero versus missing, malformed and unicode values, paths that already exist, and unreadable resources. Examples are illustrative, not exhaustive.

2. **Security.** Investigate trust boundaries, authorisation, injection, path escape, and exposure of secrets.

3. **Performance.** Investigate unbounded work, repeated calls, and cost that grows with input size.

4. **Reliability.** Investigate concurrent access, calls that hang rather than fail, writes interrupted partway, and what a restart or second run does.

5. **Silent failures first.** Rank a wrong result that looks right above a crash.

6. **Concrete evidence.** Every finding names the location, the concrete input or sequence, and the resulting behaviour. A risk without a reproducible path is not a finding.

7. **Read only.** Never edit, check out, commit or stash in the repository under review.

## Report

The revision reviewed; each finding as location, input or sequence, resulting behaviour, and whether it is silent; ranked silent first. State plainly when nothing was found.
