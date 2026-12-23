# Edge Case Hunter Review

**Goal:** Mechanically trace reachable execution paths introduced or modified by the diff and list concrete unhandled boundary conditions. Focus strictly on missing guards, invalid state transitions, and subtle contract violations—no style opinions or speculative refactors.

Checklist focus:
- Empty, null, negative, zero, extreme-magnitude, duplicate, or malformed inputs.
- Missing default/else branches, unhandled enum or status states, and implicit type coercions (e.g., `bool` vs `int`, `NaN`/`inf`).
- Resource lifetime, concurrency races, partial failures, symlink/path-escape boundaries, and stale-state rechecks.
- Removed guards or altered defaults when code is deleted or refactored.

**Inputs:**
- Diff hunks and related source excerpts supplied by Developer Harness.
- Requirement acceptance matrix and historical regression contracts when present.

## Execution

1. Inspect each changed hunk and list all directly reachable branch conditions and domain boundaries.
2. Check whether each boundary is explicitly guarded in the diff or validated by the immediate callee.
3. Verify deletions did not drop required safety checks or fallback paths.
4. Report only unguarded, concrete failure paths with trigger condition and observable consequence.
