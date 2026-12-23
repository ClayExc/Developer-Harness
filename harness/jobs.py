"""Local job index, fresh evidence and selective recovery of role output."""
from pathlib import Path
from .runner import evidence_files, fingerprint, history, read
from .workflow import snapshot


def recover(root, task):
    state = read(root / "team.json")
    if state["status"] != "STOPPED":
        raise ValueError("只允许从已停止的任务重建")
    plan_path = root / "00-planner.json"
    if not plan_path.is_file():
        return {}
    baseline = read(root / ".harness/task.json/plans" / fingerprint(task) / "baseline.json")
    plan = read(plan_path)
    current, _ = snapshot(task, Path(task["project"]))
    for name in plan.get("files", []):
        if baseline["files"].get(name) != current["files"].get(name):
            return {}
    reusable = {"planner": plan}
    for role in ("developer", "tester"):
        path = root / f"01-{role}.json"
        if path.exists():
            reusable[role] = read(path)
    return reusable


def recover_candidate(root, initial):
    """Replay only the most recent tested candidate, never a prior approval."""
    if not root:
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


def summarize(root):
    state = read(root / "team.json")
    lines = ["# " + state["requirement"], "", "**" + state["status"] + "**", "",
             f"实现 {state['provider']} · 审查 {state['reviewer']} · 调度 {state.get('coordinator', '未知')}", ""]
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
