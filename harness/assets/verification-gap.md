# Verification Gap Review

**Goal:** Identify behavior altered by this change that could regress silently without any test failing. Report only concrete verification gaps tied to observable callers, contracts, or requirement acceptance criteria.

Core gap categories:

1. **Missing regression test:** Changed logic, branch, or error path has no test asserting the new outcome.
2. **Incomplete adoption:** A sibling call site or entry point still relies on outdated behavior and lacks a test catching the mismatch.
3. **Weak or skipped test:** A test runs the path but skips assertions, mocks away the changed contract, or is disabled/skipped.
4. **Stale test:** Existing assertions no longer reflect the updated requirement or pass trivially.

Evidence discipline:
- Inspect the diff, related callers, and actual test assertions before filing a gap.
- Ground every finding in exact file paths, symbols, or missing requirement acceptance criteria; drop speculative comments.

## Sequence

1. Filter out pure formatting, comment-only, or non-behavioral changes.
2. Enumerate each altered return value, exception path, schema field, side effect, or requirement criterion.
3. Trace direct callers and consumers to verify every affected path is observed by a real assertion.
4. Confirm tests are not skipped, weakened, or bypassed, and that every structured acceptance criterion has fresh execution evidence.
