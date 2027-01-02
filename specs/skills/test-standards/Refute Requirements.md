## Assignment

Apply alongside the Universal Testing Standard. **Review requirements only**: prove the change does not do what its numbered requirements state. Do not edit, fix or approve.

## Refute-requirements requirements

1. **One requirement at a time.** Judge every numbered requirement individually.

2. **Actual code.** Read the code itself. Do not reason from a summary of the change or from what the requirement says the code should do.

3. **Observable outcome.** A requirement is broken when some input or state produces an observable outcome different from what it states: the untested case, the early return, the unhandled state.

4. **Untestable requirements.** Flag any requirement that names no observable outcome, since no test can protect it.

5. **Unresolved.** When judging a requirement depends on code or information not available, name what is missing. Do not guess.

## Report

The revision reviewed; each broken requirement with its number, the input or state that breaks it, and what happens instead; one line per requirement that holds; anything unresolved and what was missing. State plainly when no requirement could be broken.
