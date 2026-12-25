---
name: developer-harness
description: >-
  Run Developer Harness as an independent referee and watchdog across three
  independent stages (Development, Release, Ops): requirement acceptance
  matrices, living business contract regression checks, isolated snapshot tests,
  independent code review, release/canary verification, and scheduled ops
  without memorizing CLI flags.
---

# Developer Harness Skill

Use Developer Harness as the **independent referee and living business contract gate**. Keep coding inside your host AI Coding Agent, hide CLI/JSON plumbing from the user, and always center reporting on **tests are evidence, requirements are the acceptance target**.

Prefer `harness ...` (or `python -m harness ...` / `.venv\Scripts\python.exe -m harness ...` if not on PATH).

## Seamless Default Loop (What the User Sees)

When the user asks to implement, verify, or review a requirement:

1. **Before coding — surface missing business boundaries (3-5 criteria)**:
   - Inspect relevant code/tests and existing project contracts (`.harness/contracts.json` if present).
   - Propose 3-5 concrete, business-facing acceptance criteria (including easy-to-miss edge cases like cache invalidation, delete consistency, fallback/recovery) and bind each to verifiable `tests` / `assertions` / `files` in the task's `acceptance` list:
     ```json
     {"id": "AC-1", "title": "更新文档后旧检索缓存必须失效", "tests": ["tests.test_cache::test_invalidate_on_update"]}
     ```
2. **During coding — implement code + bound verification tests**:
   - Write the feature and add real tests matching every structured criterion.
3. **After coding — run independent evidence check & review**:
   - Run `harness run [task.json]` and `harness review [task.json] [--provider codex|deepseek]`.
   - Never hide `INCOMPLETE`, `FAILED`, `UNVERIFIED`, guard blockers, or broken historical contracts.
4. **Report in plain language (Requirement Acceptance Matrix first)**:
   - Present the **需求验收矩阵** (`✅ 通过 / ❌ 未通过 / ⚠️ 未验证` + exact test/assertion evidence) and whether any **历史业务契约** regressed — do NOT dump raw JSON internals unless asked.
   - Only run `harness accept [task.json]` once all structured criteria pass and review is approved; accepted structured criteria are automatically saved to `.harness/contracts.json` to guard future refactors.

## Three Independent Stages

### 1. Development Stage (Zero-Config Start -> Contracted Review & Acceptance)
Start immediately in a project root without authoring JSON first:
- `harness doctor` — check Python >= 3.12, `git`, optional extras, providers, and current stage readiness.
- `harness run [dir|task.json] [--changes] [--github-summary]` — auto-detect Python/TS/JS/Go/Rust projects, run tests in an isolated source snapshot, verify non-zero test execution, optionally scan unpushed+uncommitted diffs (`--changes`), evaluate the Requirement Acceptance Matrix, and check historical `.harness/contracts.json` regressions.
- `harness review [task.json] [--provider codex|deepseek]` — capture real diff (`review.patch` + cross-round `incremental.patch`), run static honesty/secret guardrails, risk-based tiering (`LIGHT`/`STANDARD`/`STRICT`), polyglot dependency/caller context, bounded multi-chunk review (`PARTIAL_DIFF` honesty gate), and generate `review.md` (or run external independent dual review with `ReviewLedger`).
- `harness history [task.json] --stats` / `harness jobs --stats` — summarize pass rate, interception rate, latency, guard blocks, and token usage.
- Graduate to a persisted contract when repeatable gating is needed:
  - `harness init [tasks/dev.json]` -> `harness plan` -> `harness run` -> `harness review` -> `harness accept`
  - Optional built-in multi-agent loop: `harness auto "<requirement>" [--task <task>]`

### 2. Release Stage (Commit Preflight & Live Instance Verification)
Enter when shipping artifacts or verifying a deployed instance:
- `harness init tasks/release.json --with-release` — scaffold `release` build config from `pyproject.toml` + starter `assertions.json`.
- `harness preflight [task] --ref HEAD` — test a specific Git commit cleanly and build + SHA-256 hash the release artifact.
- `harness verify <preflight-run-dir> --url <http-url> --environment <env> --assertions <assertions.json> --samples 3 --interval 5` — verify running version, artifact digest, and declarative/canary health assertions without deploying.
- Optional complex multi-story delivery (`developer-harness[epic]`): `harness epic` / `harness epic-resume` / `harness board`.

### 3. Ops Stage (Continuous Watch, Alerts & Read-Only Forensics)
Enter when monitoring a live service or recurring checks:
- `harness init tasks/ops.json --with-schedule` — scaffold `schedule.json`.
- `harness watch [task]` — run one-shot or periodic health checks and record local incidents.
- `harness schedule <schedule.json> --preview | --once` — manage multi-project cron checks (`--allow-notify` / `--allow-repair` must be opted in explicitly).
- `harness alerts [task] [--deliver]` — inspect local SQLite incident state or deliver webhook alerts via `HARNESS_WEBHOOK_URL`.
- `harness investigate <run-dir> [--provider codex|deepseek]` — run multi-step read-only failure forensics and write `diagnosis.md`.

## Hard Rules (from `产品守则.md`)

1. **Tests Are Evidence, Requirements Are the Acceptance Target**:
   Never verbally mark an `UNVERIFIED` criterion as passed. Distinguish strictly between *exit code 0* != *tests actually ran* != *acceptance covered* != *artifact deliverable* != *live instance healthy*.
2. **Separate Facts, Hypotheses, and Next Commands**:
   When reporting results to the user, clearly list verified command outputs & artifact paths, any hypotheses separately, and the exact next verification command.
3. **Non-Intrusive & Reversible**:
   **Never** auto-run `git commit`, `git push`, publish/deploy, or send secrets/logs to unconfigured endpoints. Always obtain explicit developer authorization before irreversible actions.
4. **Respect Protected Files**:
   Never edit paths listed in `readonly_files`. Preserve read-only templates, licenses, and notices under `harness/assets/`.
5. **Enter Only the Stage You Need**:
   Do not force multi-agent workflows, release checks, or schedules onto trivial edits; rely on risk-based tiering and opt-in extensions.
