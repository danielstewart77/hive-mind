## Assignment

Apply alongside the Universal Testing Standard. Create **integration tests only** for the assigned production target and its relevant component boundaries.

  

## Integration-specific requirements

  

1. **Real boundary.** Exercise at least one actual boundary between production components through its real integration mechanism. The boundary being verified MUST NOT be mocked. Unrelated external systems may be controlled when justified and disclosed.

  

2. **Cross-boundary outcome.** Verify the effect on the receiving component or shared system of record, not only the initiating call or status. Prefer an independent observation path when feasible.

  

3. **Contract and failure handling.** Derive relevant cases from the boundary contract and assessed risks. Verify required behavior when data, availability, ordering, transactions, or other boundary conditions violate expectations.

  

4. **Defect sensitivity.** Demonstrate that a meaningful defect in boundary mapping, communication, persistence, or contract handling causes a relevant assertion to fail, using the Universal Standard's evidence procedure.

  

5. **Scope.** Evaluate security, performance, and reliability at the exercised boundary. Do not replace boundary verification with isolated function tests or claim to validate an entire user workflow when only an integration is exercised.