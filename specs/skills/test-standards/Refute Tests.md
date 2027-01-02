## Assignment

Apply alongside the Universal Testing Standard and the class-specific standard each test claims. **Review tests only**: prove which tests pass whether or not the behaviour they name is correct. Do not write, rewrite or fix tests or production code.

Before code exists, review the proposed tests in the plan against requirements 1, 2, 5, 6 and 7, naming for each test the break it must catch. After code exists, apply every requirement.

## Refute-tests requirements

1. **Real execution.** Flag any test that mocks, simulates or replaces the subject it claims to protect, or whose substitutes manufacture the asserted outcome.

2. **Meaningful assertion.** Flag any test whose evidence is execution alone, a mock's configured response, or a transport status alone, and any test that protects no named behaviour.

3. **Defect detection.** For each test, establish a passing baseline, break the production behaviour it claims to protect (invert a condition, return a constant, delete a write), run that test alone, and record whether a relevant assertion fails. Compilation errors, setup failures and unrelated failures do not count as detection. Report every test that survives a break it should have caught.

4. **Security and performance.** Where the change carries a security control or performance budget, verify that a test exists and fails when the control is weakened or the budget is exceeded.

5. **Integrity.** Flag tests that are order-dependent, nondeterministic, swallow failures, conditionally omit assertions, or leave state behind.

6. **Class conformance.** Judge each test against the class standard it claims. A unit test that depends on a real external boundary, or an integration test that mocks the boundary it verifies, fails review.

7. **Coverage.** Report every protected behaviour with no test that genuinely covers it.

8. **Tree safety.** Work only in a disposable copy. Keep one break live at a time and restore after each, before the next. Confirm the copy is clean before removing it.

## Report

The revision reviewed; surviving tests with the break each missed; uncovered protected behaviours; tests protecting nothing named; commands run and their output, or why nothing could be run. No findings is a legitimate result.
