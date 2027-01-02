## Assignment

Apply alongside the Universal Testing Standard. Create **end-to-end tests only** for the assigned business workflows and declared system boundary.

  

## End-to-end-specific requirements

  

1. **Real entry point.** Start through a supported public interface used by actual consumers, such as a browser or public API. Do not bypass application behavior by calling internal services directly.

  

2. **Complete workflow.** Execute a meaningful business process across the real application components inside the declared system boundary. Verify the final business outcome, including resulting state or availability to the next actor when relevant, rather than merely an intermediate success response.

  

3. **No manufactured success.** Do not skip required workflow steps, mutate internal state to fabricate a successful outcome, or mock the application behavior being tested. Setup fixtures and controlled third-party systems are permitted only with explicit boundaries and disclosed limitations.

  

4. **Workflow risks.** Derive relevant cases from business requirements and assessed risks, including meaningful failure paths, permissions, and recovery or consistency expectations.

  

5. **Defect sensitivity.** Demonstrate that a meaningful workflow or final-outcome defect causes a relevant assertion to fail, using the Universal Standard's evidence procedure.

  

6. **Scope.** Evaluate security, performance, and reliability at the workflow level. Do not duplicate lower-level checks unless the end-to-end test establishes additional workflow-level protection.