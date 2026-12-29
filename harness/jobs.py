"""Local job index, fresh evidence and selective recovery of role output."""
from pathlib import Path
from .recovery import RecoveryStop, inspect_worker_reply
from .runner import evidence_files, fingerprint, history, read
from .workflow import snapshot


def _worker_succeeded(workers: dict | None, role: str) -> bool:
    if not isinstance(workers, dict):
        return True
    entry = workers.get(role)
    return isinstance(entry, dict) and entry.get("status") == "SUCCEEDED"


def _supplement_hashes_valid(path: Path, current_files: dict[str, str]) -> bool:
    if not path.is_file():
        return True
    try:
        sup = read(path)
    except (OSError, ValueError):
        return False
    hashes = sup.get("file_hashes")
    if not isinstance(hashes, dict) or not hashes:
        return not bool(sup.get("resolved"))
    return all(current_files.get(rel) == digest for rel, digest in hashes.items())


def recover(root, task, provider=None):
    state = read(root / "team.json")
    if state["status"] != "STOPPED":
        raise ValueError("只允许从已停止的任务重建")
    if provider is not None:
        if (state.get("provider"), state.get("model")) != (provider.name, getattr(provider, "model", None)):
            return {}
    plan_path = root / "00-planner.json"
    if not plan_path.is_file():
        return {}
    workers_path = root / "01-workers.json"
    workers = read(workers_path) if workers_path.is_file() else None
    if not _worker_succeeded(workers, "planner"):
        return {}
    baseline_path = root / ".harness/task.json/plans" / fingerprint(task) / "baseline.json"
    if not baseline_path.is_file():
        return {}
    baseline = read(baseline_path)
    plan = read(plan_path)
    try:
        if inspect_worker_reply("planner", plan)["kind"] != "ok":
            return {}
    except RecoveryStop:
        return {}
    current, _ = snapshot(task, Path(task["project"]))
    watched = set(plan.get("files", []))
    for mod in plan.get("modules", []) or ():
        if isinstance(mod, dict):
            watched.update(p for p in (mod.get("reads") or ()) if isinstance(p, str))
            watched.update(p for p in (mod.get("writes") or ()) if isinstance(p, str))
    for name in watched:
        if baseline["files"].get(name) != current["files"].get(name):
            return {}
    reusable = {"planner": plan}
    for role in ("developer", "tester"):
        path = root / f"01-{role}.json"
        if not path.is_file() or not _worker_succeeded(workers, role):
            continue
        if role == "developer" and not _supplement_hashes_valid(root / "01-developer-supplement.json", current["files"]):
            continue
        data = read(path)
        try:
            if inspect_worker_reply(role, data)["kind"] == "ok":
                reusable[role] = data
        except RecoveryStop:
            continue
    return reusable


def recover_candidate(root, initial):
    """Replay only the most recent tested candidate, never a prior approval."""
    if not root:
        return None
    for sup_path in [root / "01-developer-supplement.json", *sorted(root.glob("module-*-supplement.json"))]:
        if not _supplement_hashes_valid(sup_path, initial):
            return None
    base = root / ".harness/candidate.json"
    prior = list(history(base))
    if not prior or prior[-1].get("phase") != "baseline" or prior[-1].get("files") != initial:
        return None
    result = prior[0]
    if result.get("phase") != "agent-test" or result.get("status") != "PASS":
        return None
    if result["evidence"] != evidence_files(base / result["id"]):
        raise ValueError("恢复所需的候选证据已改变")
    repairs = []
    if (root / "replay.json").exists() and (root / "modules.json").exists():
        # Modules restore their own output. Carry integrated fixes separately.
        repairs.extend((role, edits) for role, edits in read(root / "replay.json")["edits"]
                       if role == "fixer")
    for path in sorted(root.glob("*-workers.json")):
        tag = path.name.split("-")[0]
        check = read(path).get("test", {})
        if (check.get("artifact") or "").endswith("-error.json"):
            return None
        if tag != "01":
            for role in ("supplement", "fixer"):
                source = root / f"{tag}-{role}.json"
                if source.is_file():
                    repairs.append((role, read(source)["edits"]))
        if Path(check.get("artifact") or "").name == result["id"] and (repairs or (root / "replay.json").exists()):
            return dict(candidate=result["id"], files=result["files"], edits=repairs)
    return None


def _workspace_label(root: Path, state: dict) -> str:
    ws = state.get("workspace_state")
    journal_path = root / "apply-journal.json"
    if journal_path.is_file():
        j = read(journal_path)
        jstate = j.get("state")
        if jstate == "ACCEPTED":
            return "已写入并完成验收"
        if jstate in {"APPLIED_UNVERIFIED", "APPLYING"}:
            touched = "、".join(j.get("touched_files") or ())
            return f"已写入工作区但未验收（{jstate}，涉及：{touched or '见 apply-journal.json'}）"
    if state.get("status") == "ACCEPTED" or ws == "ACCEPTED":
        return "已写入并完成验收"
    if ws == "APPLIED_UNVERIFIED":
        return "已写入工作区但未验收（APPLIED_UNVERIFIED）"
    return "工作区未写入"


def summarize(root):
    state = read(root / "team.json")
    lines = ["# " + state["requirement"], "", "**" + state["status"] + "**", "",
             f"实现 {state['provider']} · 审查 {state['reviewer']} · 调度 {state.get('coordinator', '未知')}", ""]
    ws_text = _workspace_label(root, state)
    overview = ["## 状态总览", "", f"- 工作区状态：{ws_text}"]
    if state.get("failed_stage") or state.get("failure_kind"):
        overview.append(
            f"- 停止位置：{state.get('failed_stage') or '未指定'}（分类：`{state.get('failure_kind') or 'stopped'}`）"
        )
    latest_run = next(history(root / ".harness" / "task.json"), None) or next(history(root / ".harness" / "candidate.json"), None)
    if isinstance(latest_run, dict):
        acc = latest_run.get("acceptance")
        if isinstance(acc, dict) and acc.get("has_structured"):
            overview.append(
                f"- 新需求验收：通过 {acc.get('structured_passed', 0)}/{acc.get('structured_total', 0)}，"
                f"失败 {acc.get('structured_failed', 0)}，未验证 {acc.get('structured_unverified', 0)}"
            )
        contracts = latest_run.get("contracts")
        if isinstance(contracts, dict) and contracts.get("total"):
            overview.append(
                f"- 历史业务契约：通过 {contracts.get('passed', 0)}，失败 {contracts.get('failed', 0)}，"
                f"未验证 {contracts.get('unverified', 0)}，范围外 {contracts.get('out_of_scope', 0)}"
            )
    if state.get("status") != "ACCEPTED":
        if "APPLIED_UNVERIFIED" in ws_text:
            overview.append("- 建议下一步：先核对 `apply-journal.json` 与工作区文件，确认无第三方改动后直接复测，切勿重复套补丁。")
        else:
            overview.append("- 建议下一步：按停止原因补齐输入、确认需求或修复问题后执行 `harness resume`。")
    lines.extend([*overview, ""])
    if state.get("resumed_from"):
        lines.extend([f"恢复自 {state['resumed_from']}，复用 {', '.join(state['reused']) or '无'}", ""])
    if (root / "replay.json").exists():
        lines.extend([f"从上次已测试版本 {read(root / 'replay.json')['candidate']} 重建并重新验证。", ""])
    if state.get("error"):
        lines.extend(["## 停止原因", "", state["error"], ""])
    if (root / "usage.json").is_file():
        usage = read(root / "usage.json")
        total = usage["cumulative"]
        lines.extend(["## 模型用量", "",
                      f"含已记录的历史运行共 {total['calls']} 次请求，已知 {total['tokens']} Token，"
                      f"{total['unknown']} 次未取得用量。[调用明细](usage.json)", "",
                      "| 轮次 | 角色 | 提供商 | 状态 | Token |", "|---|---|---|---|---|"])
        for entry in usage["attempts"]:
            tokens = sum(entry["usage"].values()) if entry.get("usage") else "未知"
            lines.append(f"| {entry['round']} | {entry['role']} | {entry['provider']} | {entry['status']} | {tokens} |")
        lines.append("")
    for path in root.glob(".harness/task.json/plans/*/plan.md"):
        lines.append(f"[需求与拆解]({path.relative_to(root).as_posix()})")
    board = root / "modules.json"
    if board.is_file():
        modules = read(board)
        lines.extend(["", "## 模块任务", "", "最长依赖链 " + " → ".join(modules["critical_path"]), "",
                      "| 模块 | 依赖 | 写入范围 | 结果 |", "|---|---|---|---|"])
        for key, row in modules["tasks"].items():
            label = f"[{key}](module-{key}.json)" if row.get("output") else key
            result = "已复用" if row.get("reused") else row["status"]
            lines.append(f"| {label} | {', '.join(row['depends_on']) or '—'} | {', '.join(row['file_scope'])} | {result} |")
    lines.extend(["", "## 分工与审查", ""])
    if (root / "reviews.json").is_file():
        ledger = read(root / "reviews.json")
        lines.extend(["[历轮问题与关闭依据](reviews.json)", "",
                      "| 轮次 | 新增 | 已验证关闭 | 剩余 |", "|---|---|---|---|"])
        for row in ledger["rounds"]:
            lines.append(f"| {row['tag']} | {len(row['added'])} | {len(row['closed'])} | {len(row['remaining'])} |")
        lines.append("")
    for path in sorted(root.glob("*-workers.json")):
        tag = path.name.split("-")[0]
        lines.append(f"### 第 {int(tag)} 轮")
        for role, data in read(path).items():
            artifact = data.get("artifact", "")
            link = f"[{role}]({artifact})" if artifact and (root / artifact).is_file() else role
            lines.append(f"- {link} · {data['status']}")
        for role in ("reviewer", "edge"):
            note = root / f"{tag}-{role}.json"
            if note.is_file():
                result = read(note)
                lines.extend(["", f"**{role}** {result.get('gate', '')}  {result.get('note', '')}"])
        if (root / f"{tag}.patch").exists():
            lines.extend(["", f"[本轮差异]({tag}.patch)"])
        lines.append("")
    lines.extend(["## 实际测试", "", "| 阶段 | 状态 | 执行数 | 详情 |", "|---|---|---|---|"])
    for name in ("candidate.json", "task.json"):
        for result in reversed(list(history(root / ".harness" / name))):
            folder = f".harness/{name}/{result['id']}"
            lines.append(f"| {result['phase']} | {result['status']} | {result.get('tests_ran') or '—'} | "
                         f"[报告]({folder}/report.md) |")
    if state.get("acceptance"):
        link = Path(state["acceptance"]).relative_to(root).as_posix()
        lines.extend(["", f"[验收记录]({link})"])
    target = root / "summary.md"
    target.write_text("\n".join(lines) + "\n", encoding="utf8")
    return target
