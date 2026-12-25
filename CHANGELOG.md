# Changelog

All notable changes to **Developer Harness** are documented in this file.

## [1.0.1] - 2026-12-25

Focused hardening release improving diff review honesty, cross-language support, zero-config ergonomics, and CI/benchmark transparency.

### Added
- **Prioritized Diff Packaging, Bounded Chunk Review & Partial-Diff Honesty Gate** (`harness/diffing.py`, `harness/workflow.py`): replaces silent `12KB` diff slicing with file-level risk prioritization (guard hits → changed source → tests → lockfiles/docs), bounded multi-chunk referee review (up to 3 passes), explicit `PARTIAL_DIFF` coverage reporting in `review.md` / `review.json`, and automatic rejection of silent auto-approval when changed code files exceed the review window.
- **Polyglot Lightweight Code Graph & Zero-Config Auto-Detection** (`harness/context.py`, `harness/bootstrap.py`, `harness/integrations.py`): extends dependency/caller/test discovery and zero-config task inference beyond Python to TypeScript/JavaScript, Go, and Rust (plus flat root-level Python test layouts) with zero third-party dependencies, and adds `tests_ran` parsers for `go test`, `cargo test`, and `node --test`.
- **One-Command Current-Changes Scan & Directory Target** (`harness/runner.py`, `harness/diffing.py`, `harness/__main__.py`): `harness run [dir] --changes` automatically captures unpushed commits + uncommitted working tree changes (`@{upstream}` fallback `HEAD`), runs static secret/readonly guardrails and caller impact analysis alongside isolated snapshot tests; `harness --help` is streamlined to highlight the 3-stage core path.
- **GitHub Actions Step Summary & Template** (`harness/summary.py`, `examples/github-actions/harness-check.yml`): adds `--github-summary` (and `HARNESS_GITHUB_SUMMARY=1`) to `run`, `preflight`, and `verify` to render the Requirement Acceptance Matrix, Living Contracts, and diff guardrails directly into `$GITHUB_STEP_SUMMARY` and `github-summary.md`.
- **Reproducible Deterministic Gate Benchmark** (`benchmarks/run_benchmark.py`, `benchmarks/README.md`): 10 offline failure-injection & negative-control scenarios comparing naive exit-code/HTTP-200 checks against Developer Harness (9/9 defects caught vs 0/9 naive, 0 false positives, 0 LLM tokens).

## [1.0.0] - 2026-12-25

First public MIT open-source release.

### Highlights
- **Requirement Acceptance Matrix & Living Business Contracts** (`harness/acceptance.py`): bind structured `acceptance` criteria to real tests, declarative runtime assertions, and required snapshot files; block `PASS` as `INCOMPLETE` when structured evidence is missing, and persist accepted contracts to `.harness/contracts.json` for cross-iteration regression checks.
- **External Coding Agent Real-Diff Referee** (`harness/diffing.py`, `harness/guard.py`, `harness/convergence.py`): reconstruct verified unified diffs (`review.patch` + cross-round repair `incremental.patch`), enforce deterministic secret/readonly/honesty guardrails, risk-based tiering (`LIGHT` / `STANDARD` / `STRICT`), and cross-round blocker closure via `ReviewLedger`.
- **Deterministic Context Assembly** (`harness/context.py`): zero-dependency Python AST dependency/caller/test discovery, project constraints, and bounded per-role context assembly.
- **Native Zero-Dependency Ticket Engine** (`harness/tickets.py`, `harness/epic.py`): in-process stdlib dependency-ordered story tree, trace check, and linter with zero third-party dependencies.
- **Release & Ops Watchdog** (`harness/release.py`, `harness/scheduler.py`, `harness/alerts.py`, `harness/investigation.py`): clean Git commit `preflight`, multi-sample Canary `verify`, local SQLite alert tracking + webhook delivery (`harness.check.result`), and 6-tool bounded read-only failure investigation.
- **Multi-Host Skill Setup & Usage Metrics** (`harness/hosts.py`, `harness/metrics.py`): SHA-256 ledger installation/uninstallation across 7 AI coding hosts, `harness history --stats` / `harness jobs --stats`, `harness --version`, and `examples/minimal-demo/`.
