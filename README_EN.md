# Developer Harness

[![Harness checks](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml/badge.svg)](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Zero Core Deps](https://img.shields.io/badge/core%20deps-stdlib%20only-brightgreen.svg)](pyproject.toml)

[中文](README.md) · **English**

**Verify AI-written changes with real evidence: every new requirement checked, previously accepted behavior kept intact.**

**Developer Harness** is a zero-dependency (Python 3.12+ stdlib) **independent referee, requirement acceptance matrix, and living business contract watchdog** for AI-assisted development. Keep coding with your preferred AI coding agent (Codex, Claude Code, Cursor, Antigravity, etc.); Developer Harness binds requirement criteria, real diffs, isolated test runs, and runtime checks into verifiable evidence across three independent stages: **Development**, **Release**, and **Ops**.

Maintained by [ClayExc](https://github.com/ClayExc).

---

## Core Philosophy: Tests Are Evidence, Requirements Are the Acceptance Target

Instead of stopping at "exit code 0", every run produces a deterministic **Requirement Acceptance Matrix** and checks previously accepted **Living Business Contracts** (`.harness/contracts.json`):

```markdown
## 需求验收矩阵

**结论：共 3 项验收条件 — ✅ 通过 3 项 · ❌ 未通过 0 项 · ⚠️ 未验证 0 项**

| 编号 | 验收条件 | 结果 | 证据依据 |
|---|---|---|---|
| AC-1 | Standard discount deduction | ✅ 通过 | `calculator.py` + `test_standard_discount` |
| AC-2 | Floor at zero when discount exceeds total | ✅ 通过 | `test_discount_clamps_at_zero` |
| AC-3 | Reject negative discounts with ValueError | ✅ 通过 | `test_negative_discount_rejected` |
```

- Missing or skipped bound tests **automatically fail as `INCOMPLETE`**—no LLM can verbally mark an unverified requirement green.
- Breaking a previously accepted contract in a later refactor is explicitly called out in both `report.md` and `review.md`.

---

## 60-Second Quickstart

Requires **Python 3.12+** and **Git**.

```bash
# Install from source (zero core third-party dependencies)
python -m pip install .
harness --version

# Run the built-in 3-file demo
harness run examples/minimal-demo/task.json

# Or start zero-config in any Python project with a tests/ directory
harness doctor
harness run
harness review
```

Install the Developer Harness Skill across up to 7 AI coding hosts (Antigravity, Codex, Claude Code, Cursor, Gemini CLI, OpenCode, Copilot) with SHA-256 ledger tracking and clean uninstall:

```bash
harness setup --status
harness setup --host all --scope project --pointer
```

---

## Three Independent Stages

| Stage | Core Question | Commands |
|---|---|---|
| **Development** | Does the change satisfy every requirement without regressions or secret leaks? | `harness doctor` → `harness run` → `harness review [--provider codex\|deepseek]` → `harness accept` (optional `auto` / `epic`) |
| **Release** | Is this commit buildable, and is the live instance running the verified artifact? | `harness preflight --ref HEAD` → `harness verify <run-dir> --assertions rules.json --samples 3` |
| **Ops** | Is the running service silently degrading? | `harness watch` / `harness schedule` → `harness alerts` → `harness investigate <run-dir>` → `harness repair` |

---

## Key Engineering Highlights

- **Real-Diff Referee & Guardrails**: Automatically reconstructs unified diffs (`review.patch`) and cross-round repair incremental diffs (`incremental.patch`), scanning for hardcoded secrets, `readonly_files` tampering, and honesty/security signals (`RH-*`, `SECURITY`) with 3-tier risk routing (`LIGHT` / `STANDARD` / `STRICT`).
- **Deterministic AST Context Assembly**: Pure-stdlib Python AST graph resolves direct dependencies, affected callers, related tests, project constraints, and recent failure/blocker history per role.
- **Cross-Round Blocker Convergence (`ReviewLedger`)**: Dual independent reviewers (verification-gap + edge-case-hunter) require verbatim code snippets from the current version to close prior blockers.
- **Commit-to-Canary Release Verification**: Builds from clean Git commits with SHA-256 artifact digests and verifies live endpoints using declarative assertions and multi-sample Canary checks.
- **Bounded Read-Only Forensics (`investigate`)**: Multi-step JSON tool calling over 6 read-only tools with duplicate-call blocking, output truncation, and mandatory `tool:N` evidence citations.

---

## Safety, Documentation & License

- **Non-intrusive**: Never auto-runs `git commit`, `git push`, or remote deployments; strips provider API keys and webhook URLs from child processes.
- **Full Documentation (Chinese source of truth)**: [Usage Manual](docs/使用手册.md) · [Multi-Agent Workflow](docs/多Agent工作流.md) · [Release Verification](docs/发布核验.md) · [Cross-Repo & Alerts](docs/跨仓库与告警.md) · [Product Principles](产品守则.md)
- **Security & Contributing**: [SECURITY.md](SECURITY.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [CHANGELOG.md](CHANGELOG.md)
- **License**: Original code is licensed under the [MIT License](LICENSE). Third-party adapted components retain their respective licenses in [harness/assets/ORIGINS.md](harness/assets/ORIGINS.md).
