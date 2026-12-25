# Developer Harness

[![Harness checks](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml/badge.svg)](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Zero Core Deps](https://img.shields.io/badge/core%20deps-stdlib%20only-brightgreen.svg)](pyproject.toml)

[中文](README.md) · **English**

**A deterministic verification engine and living-contract gate for AI-assisted development—binding requirement criteria, code diffs, isolated test runs, and runtime observations into auditable evidence.**

Built on the Python 3.12+ standard library (zero mandatory third-party dependencies), **Developer Harness** operates as an independent verification and governance layer alongside Codex, Claude Code, Cursor, Antigravity, and other AI coding tools across three decoupled stages: **Development**, **Release**, and **Ops**.

Maintained by [ClayExc](https://github.com/ClayExc).

---

## Verification Output Model

Core invariant: **tests provide evidence; requirements are the acceptance target**. Every `harness run` and `harness review` evaluates structured acceptance criteria against isolated test output and checks previously accepted contracts in `.harness/contracts.json`:

```markdown
## 需求验收矩阵

**结论：共 3 项验收条件 — ✅ 通过 3 项 · ❌ 未通过 0 项 · ⚠️ 未验证 0 项**

| 编号 | 验收条件 | 结果 | 证据依据 |
|---|---|---|---|
| AC-1 | Standard discount deduction | ✅ 通过 | `calculator.py` + `test_standard_discount` |
| AC-2 | Floor at zero when discount exceeds total | ✅ 通过 | `test_discount_clamps_at_zero` |
| AC-3 | Reject negative discounts with ValueError | ✅ 通过 | `test_negative_discount_rejected` |
```

- Any structured criterion whose bound test did not run, was skipped, or matched ambiguously deterministically resolves to `INCOMPLETE` and blocks `accept`.
- Accepted structured criteria persist to `.harness/contracts.json` and trigger explicit regression gates in `report.md` and `review.md` if violated by subsequent changes.

---

## Quickstart

Requires **Python 3.12+** and **Git**.

```bash
# Install core package (stdlib-only)
python -m pip install .
harness --version

# Run the built-in minimal demo & offline deterministic benchmark (0 API keys)
harness run examples/minimal-demo
python benchmarks/run_benchmark.py

# Zero-config verification in Python / TS / JS / Go / Rust repos (with diff guard & caller impact)
harness doctor
harness run --changes --github-summary
harness review
```

Install the Skill across up to 7 AI coding hosts (Antigravity, Codex, Claude Code, Cursor, Gemini CLI, OpenCode, Copilot) with SHA-256 ledger tracking and safe uninstall:

```bash
harness setup --status
harness setup --host all --scope project --pointer
```

---

## Three Decoupled Stages

Stages are independent and opt-in by workload (personal local development defaults to **Development**; always-on production services layer **Release** and **Ops**):

| Stage | Target Workload | Verification Target | Primary Commands |
|---|---|---|---|
| **Development** | Daily personal & team coding (default) | Isolated snapshot tests, diff guardrails, requirement acceptance, dual review | `harness doctor` → `harness run [--changes]` → `harness review [--provider codex\|deepseek]` → `harness accept` |
| **Release** | Versioned artifact & deploy verification | Git commit integrity, SHA-256 artifact digests, live instance & Canary assertions | `harness preflight --ref HEAD` → `harness verify <run-dir> --assertions rules.json --samples 3` |
| **Ops** | 24×7 always-on & enterprise services | Scheduled health checks, SQLite alert state machine, bounded read-only forensics | `harness watch` / `harness schedule` → `harness alerts` → `harness investigate <run-dir>` → `harness repair` |

---

## Architecture & Engineering Mechanisms

- **Diff Reconstruction, Chunked Review & Static Guardrails (`diffing.py`, `guard.py`)**: Reconstructs verified unified diffs (`review.patch`, `incremental.patch`, and unpushed+uncommitted `--changes` diffs), enforces secret/credential blocking and `readonly_files` protection, prioritizes high-risk code files over lockfiles/docs, runs bounded multi-chunk review on large diffs, and blocks silent auto-approval (`PARTIAL_DIFF`) when code files exceed the review window.
- **Polyglot Static Context & Cross-Round Convergence (`context.py`, `convergence.py`)**: Zero-dependency Python AST plus TypeScript/JavaScript, Go, and Rust import/caller/test graph discovery, paired with `reviews.json` verbatim-snippet closure for prior blockers.
- **GitHub Actions Step Summary & Deterministic Benchmark (`summary.py`, `benchmarks/run_benchmark.py`)**: Publishes Requirement Acceptance Matrices and Living Contract tables directly to `$GITHUB_STEP_SUMMARY` ([workflow template](examples/github-actions/harness-check.yml)), backed by a reproducible 10-case offline benchmark ([benchmarks/README.md](benchmarks/README.md): 9/9 defects caught vs 0/9 naive checks, 0 false positives).
- **Built-in Multi-Agent DAG & Stdlib Ticket Engine (Opt-in Experimental Layer: `agents.py`, `modules.py`, `tickets.py`, `epic.py`)**: The primary path pairs external coding agents with Harness as an independent referee; optional `auto` / `resume` / `epic` / `board` commands remain available as an opt-in reference orchestrator with DAG conflict checks, fingerprint resume, and shared call/token/timeout budgets.
- **Release Verification & Bounded Forensics (`release.py`, `evidence.py`, `alerts.py`, `investigation.py`)**: Verifies clean Git commit builds, artifact SHA-256 digests, declarative multi-sample Canary assertions, local SQLite alert deduplication (`harness.check.result`), and 6-tool read-only JSON tool calling with duplicate-call guards, output truncation, and `tool:N` citation enforcement.
- **Cross-Run Metrics (`metrics.py`)**: `harness history --stats` and `harness jobs --stats` summarize pass/interception rates, latency, guard blocks, and token usage.

---

## Security, Documentation & License

- **Non-Intrusive Boundary**: Never auto-runs `git commit`, `git push`, or remote deployments; strips `DEEPSEEK_API_KEY` and `HARNESS_WEBHOOK_URL` from subprocess environments.
- **Documentation (Chinese primary reference)**: [Usage Manual](docs/使用手册.md) · [Multi-Agent Workflow](docs/多Agent工作流.md) · [Release Verification](docs/发布核验.md) · [Cross-Repo & Alerts](docs/跨仓库与告警.md) · [Product Principles](产品守则.md)
- **Security & Contributing**: [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md)
- **License**: Original code is licensed under the [MIT License](LICENSE). Third-party adapted components retain their respective licenses in [harness/assets/ORIGINS.md](harness/assets/ORIGINS.md).
