# Contributing

Thank you for your interest in **Developer Harness**.

Before proposing changes, please read [产品守则.md](产品守则.md) and [AGENTS.md](AGENTS.md). We prioritize **low-friction deterministic verification** and **honest gating** over feature bloat.

## Local Setup & Verification

Requires **Python 3.12+** and **Git** (core package has zero third-party dependencies):

```powershell
python -m pip install -e ".[schedule]"
python -m harness --version
python -m harness run examples/minimal-demo/task.json
python -m harness run tasks/self.json
```

## Pull Request Checklist

1. **Keep core stdlib-only**: do not add mandatory third-party dependencies to the core package.
2. **Honest tests**: every behavior change or bug fix must include regression tests; never weaken assertions or skip tests to pass CI.
3. **Respect read-only assets**: do not edit protected files under `harness/assets/` (`ORIGINS.md`, `*.LICENSE`, templates) unless explicitly required and documented.
4. **No secrets or local paths**: ensure diffs contain no tokens, credentials, or machine-specific paths.
5. **Run self-check**: verify `python -m harness run tasks/self.json` passes completely before opening a PR.
