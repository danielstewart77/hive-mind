## Assignment

Apply alongside the Universal Testing Standard. Create **unit tests only** for the assigned production target.

  

## Unit-specific requirements

  

1. **Actual unit execution.** Invoke the real production function, method, or class through an appropriate callable interface. Direct import is not mandatory when a public interface executes the actual target implementation.

  

2. **Isolation.** Isolate the unit from external effects where needed. Mock or fake dependencies only; never replace the unit's behavior or configure substitutes to predetermine its asserted result.

  

3. **Behavioral coverage.** Derive tests from the intended contract and assessed risks, including representative normal, boundary, invalid, and failure conditions. Avoid copying implementation logic into expected values.

  

4. **Unit-level evidence.** Verify return values, state changes, exceptions, or other effects owned by the unit. Assertions about dependency interactions are appropriate only when those interactions are themselves part of the unit's contract.

  

5. **Defect sensitivity.** Demonstrate that a meaningful change to the unit's production logic causes a relevant behavioral assertion to fail, using the Universal Standard's evidence procedure.

  

6. **Scope.** Security and performance belong here when the unit owns the corresponding rule or constraint. Do not call a test a unit test if its purpose depends on a real external integration boundary or a complete deployed workflow.