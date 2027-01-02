## Scope and authority

  

This standard applies to every automated test produced under an assigned test-class standard. Each agent MUST follow this standard and its assigned class-specific standard. The assigned class-specific standard defines the agent's scope; the agent MUST NOT expand into other test classes without an explicit assignment. Tests at different levels SHOULD protect distinct risks or boundaries rather than merely repeat assertions.

  

MUST denotes a mandatory requirement. An unmet requirement MUST be reported as blocked or unverified, never silently waived. Examples are illustrative, not exhaustive.

  

## Universal quality gates

  

### 1. Real production execution

Every test MUST execute the real production implementation of the behavior it claims to protect. The subject under test MUST NOT be mocked, simulated, reimplemented, or replaced with test-only logic. Dependency substitutions MUST be permitted by the assigned test-class standard and MUST NOT manufacture the asserted outcome.

  

### 2. Observable behavioral contract

Every test MUST identify its intended contract and assert a meaningful observable outcome. Assertions MUST distinguish correct from incorrect behavior. Where feasible, verify effects through an observation path independent of the action that caused them. Execution alone, a mock's configured response, or a successful transport status alone is not sufficient evidence.

  

### 3. Demonstrated defect detection

For each protected behavior, the relevant tests MUST demonstrate sensitivity to at least one meaningful defect: establish a passing baseline, introduce a controlled behavioral defect, capture a relevant assertion failure, restore production code, and confirm a passing rerun. Compilation errors, setup failures, and unrelated failures do not count. Investigate surviving meaningful mutations; do not claim unverified protection.

  

### 4. Security

For every target, investigate trust boundaries and prohibited behaviors. Where security controls are relevant, tests MUST verify that violations are rejected, contained, or safely handled according to the contract. Assertions MUST observe the protection itself. Demonstrate detection of a meaningful weakening of the control.

  

### 5. Performance

For every target, investigate performance risks. Where a performance constraint warrants protection, establish a justified measurable budget and defined conditions, assert compliance, and demonstrate detection of a meaningful regression. Prefer stable resource or operation metrics when suitable; use controlled repeatable environments for timing or throughput. Do not invent arbitrary thresholds or rely on flaky single-run measurements.

  

### 6. Test integrity

Tests MUST be reproducible, independently runnable, and safe to repeat. Control or document randomness, time, concurrency, fixtures, and external state. Do not swallow failures, conditionally omit essential assertions, change production requirements to make tests pass, or leave unsafe test data behind.

  

### 7. Applicability and risk assessment

For every target, investigate production behavior, dependencies, operating context, and contractual requirements to identify functional, security, performance, and reliability risks. Determine what warrants testing, implement appropriate protections, and justify exclusions with evidence. Do not infer inapplicability without investigation. Report unknown or inaccessible requirements as unresolved.

  

## Required evidence

For each assignment, provide a concise report identifying: target and declared test level; behaviors and risks assessed; tests and observable outcomes; baseline results; controlled defects and the assertions that detected them; restored passing results; relevant performance budgets and conditions; justified exclusions; and blockers or unresolved risks. Record commands and environment details sufficient to reproduce results. Test counts and code coverage alone are not proof of effectiveness.

  

## Acceptance

A suite MUST NOT be reported as verified without a passing baseline, relevant defect-detection evidence, and a passing run after restoration. Report partial results accurately.