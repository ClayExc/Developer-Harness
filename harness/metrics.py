"""跨运行与跨多 Agent 任务的只读使用指标汇总（耗时、通过率、拦截率、审查阻断与 Token 消耗）。"""
from __future__ import annotations

import json
from pathlib import Path


def _read_json(path: Path) -> dict | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def summarize_task_history(base_dir: Path, *, limit: int | None = None) -> dict:
    """汇总单任务 .harness/<task> 目录下的历史运行、审查拦截、验收与发布核验统计。"""
    base = Path(base_dir)
    run_dirs: list[tuple[Path, dict]] = []
    if base.is_dir():
        for result_path in sorted(base.glob("*/result.json"), reverse=True):
            row = _read_json(result_path)
            if row is not None:
                run_dirs.append((result_path.parent, row))
                if limit is not None and len(run_dirs) >= limit:
                    break

    status_counts: dict[str, int] = {}
    durations: list[float] = []
    tests_counts: list[int] = []
    reviews_total = reviews_approve = reviews_changes = guard_blocks = 0
    accepted_runs = 0
    verify_counts: dict[str, int] = {}

    for folder, row in run_dirs:
        status = str(row.get("status") or "UNKNOWN")
        status_counts[status] = status_counts.get(status, 0) + 1
        check = row.get("check")
        if isinstance(check, dict) and isinstance(check.get("duration"), (int, float)):
            durations.append(float(check["duration"]))
        tests_ran = row.get("tests_ran")
        if type(tests_ran) is int and tests_ran >= 0:
            tests_counts.append(tests_ran)

        review = _read_json(folder / "review.json")
        if review is not None:
            reviews_total += 1
            verdict = review.get("verdict")
            if verdict == "approve":
                reviews_approve += 1
            elif verdict == "changes":
                reviews_changes += 1
                if review.get("reviewer") == "guard":
                    guard_blocks += 1

        acceptance = _read_json(folder / "acceptance.json")
        if acceptance is not None and acceptance.get("status") == "ACCEPTED":
            accepted_runs += 1

        checks_dir = folder / "checks"
        if checks_dir.is_dir():
            for vpath in sorted(checks_dir.glob("*/verification.json")):
                vrow = _read_json(vpath)
                if vrow is not None:
                    vstatus = str(vrow.get("status") or "UNKNOWN")
                    verify_counts[vstatus] = verify_counts.get(vstatus, 0) + 1

    total = len(run_dirs)
    passed = status_counts.get("PASS", 0)
    intercepted = total - passed
    return {
        "base_dir": str(base),
        "runs_total": total,
        "status_counts": status_counts,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "intercepted_runs": intercepted,
        "interception_rate": round(intercepted / total, 4) if total else 0.0,
        "duration_total_s": round(sum(durations), 3),
        "avg_duration_s": round(sum(durations) / len(durations), 3) if durations else 0.0,
        "max_duration_s": round(max(durations), 3) if durations else 0.0,
        "tests_ran_total": sum(tests_counts),
        "avg_tests_ran": round(sum(tests_counts) / len(tests_counts), 2) if tests_counts else 0.0,
        "reviews": {
            "total": reviews_total,
            "approve": reviews_approve,
            "changes": reviews_changes,
            "guard_blocks": guard_blocks,
            "block_rate": round(reviews_changes / reviews_total, 4) if reviews_total else 0.0,
        },
        "accepted_runs": accepted_runs,
        "verifications": {
            "total": sum(verify_counts.values()),
            "status_counts": verify_counts,
        },
    }


def summarize_jobs(project_dir: Path, *, limit: int | None = None) -> dict:
    """汇总项目 .harness/jobs 目录下的多 Agent 调用次数、Token 消耗、等待时长与阻塞统计。"""
    jobs_root = Path(project_dir) / ".harness" / "jobs"
    job_dirs: list[tuple[Path, dict]] = []
    if jobs_root.is_dir():
        for team_path in sorted(jobs_root.glob("*/team.json"), reverse=True):
            row = _read_json(team_path)
            if row is not None:
                job_dirs.append((team_path.parent, row))
                if limit is not None and len(job_dirs) >= limit:
                    break

    status_counts: dict[str, int] = {}
    providers: dict[str, int] = {}
    calls_total = tokens_total = unknown_calls = 0
    wait_seconds_total = 0.0
    open_blockers = closed_blockers = 0

    for folder, team in job_dirs:
        status = str(team.get("status") or "UNKNOWN")
        status_counts[status] = status_counts.get(status, 0) + 1
        prov = str(team.get("provider") or "").strip()
        if prov:
            providers[prov] = providers.get(prov, 0) + 1

        usage = _read_json(folder / "usage.json")
        if usage is not None:
            totals = usage.get("totals") or usage.get("cumulative") or {}
            if isinstance(totals, dict):
                if type(totals.get("calls")) is int:
                    calls_total += totals["calls"]
                if type(totals.get("tokens")) is int:
                    tokens_total += totals["tokens"]
                if type(totals.get("unknown")) is int:
                    unknown_calls += totals["unknown"]
            ws = usage.get("wait_seconds")
            if isinstance(ws, (int, float)) and not isinstance(ws, bool):
                wait_seconds_total += float(ws)

        ledger = _read_json(folder / "reviews.json")
        if ledger is not None:
            if isinstance(ledger.get("open"), dict):
                open_blockers += len(ledger["open"])
            if isinstance(ledger.get("closed"), dict):
                closed_blockers += len(ledger["closed"])

    total = len(job_dirs)
    return {
        "jobs_root": str(jobs_root),
        "jobs_total": total,
        "status_counts": status_counts,
        "providers": providers,
        "calls_total": calls_total,
        "tokens_total": tokens_total,
        "unknown_token_calls": unknown_calls,
        "wait_seconds_total": round(wait_seconds_total, 2),
        "avg_calls_per_job": round(calls_total / total, 2) if total else 0.0,
        "avg_tokens_per_job": round(tokens_total / total, 1) if total else 0.0,
        "review_ledger": {
            "open_blockers": open_blockers,
            "closed_blockers": closed_blockers,
        },
    }


def format_task_stats(stats: dict) -> str:
    """将单任务运行统计格式化为简洁中文摘要。"""
    status_text = "、".join(f"{k}={v}" for k, v in sorted(stats["status_counts"].items())) or "无"
    rev = stats["reviews"]
    ver = stats["verifications"]
    lines = [
        f"运行统计（共 {stats['runs_total']} 次）",
        f"- 状态分布: {status_text}",
        f"- 通过率: {stats['pass_rate'] * 100:.1f}% | 拦截率: {stats['interception_rate'] * 100:.1f}%（拦截 {stats['intercepted_runs']} 次）",
        f"- 耗时: 平均 {stats['avg_duration_s']:.2f}s / 最大 {stats['max_duration_s']:.2f}s / 累计 {stats['duration_total_s']:.2f}s",
        f"- 测试用例: 累计 {stats['tests_ran_total']} 项（平均 {stats['avg_tests_ran']:.1f} 项/次）",
        f"- 审查统计: 共 {rev['total']} 次（通过 {rev['approve']} / 打回 {rev['changes']} / Guard 阻断 {rev['guard_blocks']} / 阻断率 {rev['block_rate'] * 100:.1f}%）",
        f"- 已验收: {stats['accepted_runs']} 次",
    ]
    if ver["total"]:
        vtext = "、".join(f"{k}={v}" for k, v in sorted(ver["status_counts"].items()))
        lines.append(f"- 发布核验: 共 {ver['total']} 次（{vtext}）")
    return "\n".join(lines)


def format_jobs_stats(stats: dict) -> str:
    """将多 Agent 任务统计格式化为简洁中文摘要。"""
    status_text = "、".join(f"{k}={v}" for k, v in sorted(stats["status_counts"].items())) or "无"
    prov_text = "、".join(f"{k}={v}" for k, v in sorted(stats["providers"].items())) or "无"
    ledger = stats["review_ledger"]
    return "\n".join([
        f"多 Agent 任务统计（共 {stats['jobs_total']} 个）",
        f"- 状态分布: {status_text}",
        f"- 提供商分布: {prov_text}",
        f"- 模型调用: 累计 {stats['calls_total']} 次（平均 {stats['avg_calls_per_job']:.1f} 次/任务）",
        f"- Token 消耗: 累计 {stats['tokens_total']}（平均 {stats['avg_tokens_per_job']:.1f}/任务，未知计量调用 {stats['unknown_token_calls']} 次）",
        f"- 限流等待: 累计 {stats['wait_seconds_total']:.2f}s",
        f"- 审查台账: 已关闭阻塞 {ledger['closed_blockers']} 项 / 未关闭 {ledger['open_blockers']} 项",
    ])
