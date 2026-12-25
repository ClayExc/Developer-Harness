# Changelog

All notable changes to **Developer Harness** are documented in this file.

## [1.0.0] - 2026-12-25

First public MIT open-source release.

### Highlights
- **Requirement Acceptance Matrix & Living Business Contracts** (`harness/acceptance.py`): bind structured `acceptance` criteria to real tests, declarative runtime assertions, and required snapshot files; block `PASS` as `INCOMPLETE` when structured evidence is missing, and persist accepted contracts to `.harness/contracts.json` for cross-iteration regression checks.
- **External Coding Agent Real-Diff Referee** (`harness/diffing.py`, `harness/guard.py`, `harness/convergence.py`): reconstruct verified unified diffs (`review.patch` + cross-round repair `incremental.patch`), enforce deterministic secret/readonly/honesty guardrails, risk-based tiering (`LIGHT` / `STANDARD` / `STRICT`), and cross-round blocker closure via `ReviewLedger`.
- **Deterministic Context Assembly** (`harness/context.py`): zero-dependency Python AST dependency/caller/test discovery, project constraints, and bounded per-role context assembly.
- **Native Zero-Dependency Ticket Engine** (`harness/tickets.py`, `harness/epic.py`): in-process stdlib dependency-ordered story tree, trace check, and linter with zero third-party dependencies.
- **Release & Ops Watchdog** (`harness/release.py`, `harness/scheduler.py`, `harness/alerts.py`, `harness/investigation.py`): clean Git commit `preflight`, multi-sample Canary `verify`, local SQLite alert tracking + webhook delivery (`harness.check.result`), and 6-tool bounded read-only failure investigation.
- **Multi-Host Skill Setup & Usage Metrics** (`harness/hosts.py`, `harness/metrics.py`): SHA-256 ledger installation/uninstallation across 7 AI coding hosts, `harness history --stats` / `harness jobs --stats`, `harness --version`, and `examples/minimal-demo/`.
