"""Native stdlib ticket-tree store, dependency scheduler, and spec linter."""
from __future__ import annotations

from graphlib import CycleError, TopologicalSorter
import json
from pathlib import Path
import re

_VALID_STATUSES = frozenset({"ready", "in-progress", "blocked", "done"})
_REQ_ID_RE = re.compile(r"^\s*-\s*(R\d+)\s*:\s*(.+?)\s*$")


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "\\n")
    return f'"{escaped}"'


def _store_paths(root: Path) -> tuple[Path, Path, Path, Path]:
    folder = Path(root) / "epic-work"
    tdir = folder / "tickets"
    return folder, tdir, tdir / "tickets.json", tdir / "tickets.toml"


def _load_store(root: Path) -> dict:
    _, _, json_path, _ = _store_paths(root)
    if not json_path.is_file():
        return {"next_ref": 1, "tickets": []}
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("tickets"), list):
        raise ValueError("任务树存储格式损坏")
    return data


def _render_toml(store: dict) -> str:
    lines = ["# Developer Harness Ticket Tree", f"next_ref = {int(store['next_ref'])}", ""]
    for item in store["tickets"]:
        lines.append("[[tickets]]")
        lines.append(f"ref = {int(item['ref'])}")
        lines.append(f"type = {_toml_str(str(item.get('type', 'story')))}")
        lines.append(f"title = {_toml_str(str(item['title']))}")
        lines.append(f"status = {_toml_str(str(item['status']))}")
        after = ", ".join(str(int(x)) for x in item.get("after", []))
        covers = ", ".join(_toml_str(str(x)) for x in item.get("covers", []))
        lines.append(f"after = [{after}]")
        lines.append(f"covers = [{covers}]")
        lines.append(f"hitl = {'true' if item.get('hitl') else 'false'}")
        if item.get("blocked_reason"):
            lines.append(f"blocked_reason = {_toml_str(str(item['blocked_reason']))}")
        lines.append("")
    return "\n".join(lines)


def _save_store(root: Path, store: dict) -> None:
    _, tdir, json_path, toml_path = _store_paths(root)
    tdir.mkdir(parents=True, exist_ok=True)
    tmp = json_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(json_path)
    toml_path.write_text(_render_toml(store), encoding="utf8")


def _find_ticket(store: dict, ref_arg: str) -> dict:
    try:
        target = int(ref_arg)
    except (TypeError, ValueError):
        raise ValueError(f"无效任务编号: {ref_arg}") from None
    for item in store["tickets"]:
        if item["ref"] == target:
            return item
    raise ValueError(f"找不到任务卡 {target}")


def _card_path(root: Path, ref: int) -> Path:
    _, tdir, _, _ = _store_paths(root)
    return tdir / f"card-{ref}.md"


def _render_card_body(item: dict) -> str:
    covers = ", ".join(item.get("covers", [])) or "—"
    after = ", ".join(str(x) for x in item.get("after", [])) or "—"
    lines = [
        f"## Scope ({covers})",
        item["description"],
        "",
        "## Acceptance",
        item["verify"],
        "",
        f"Prerequisites: {after}",
    ]
    return "\n".join(lines).strip()


def _parse_declared_reqs(spec_path: Path) -> list[str]:
    if not spec_path.is_file():
        return []
    declared: list[str] = []
    for line in spec_path.read_text(encoding="utf-8-sig").splitlines():
        m = _REQ_ID_RE.match(line)
        if m:
            declared.append(m.group(1))
    return declared


def _action_add(root: Path, entry: dict | None) -> dict:
    if not isinstance(entry, dict):
        raise ValueError("add 需要任务卡 JSON 对象")
    for key in ("title", "description", "verify"):
        if not isinstance(entry.get(key), str) or not entry[key].strip():
            raise ValueError(f"任务卡缺少有效字段 {key}")
    after = entry.get("after", [])
    if not isinstance(after, list) or not all(type(x) is int and x >= 1 for x in after):
        raise ValueError("任务卡 after 必须是正整数列表")
    covers = entry.get("covers", [])
    if not isinstance(covers, list) or not all(isinstance(x, str) and x.strip() for x in covers):
        raise ValueError("任务卡 covers 必须是非空字符串列表")
    store = _load_store(root)
    ref = int(store["next_ref"])
    store["next_ref"] = ref + 1
    ticket = {
        "ref": ref,
        "type": str(entry.get("type") or "story"),
        "title": entry["title"].strip(),
        "description": entry["description"].strip(),
        "verify": entry["verify"].strip(),
        "covers": [x.strip() for x in covers],
        "after": list(after),
        "status": "ready",
        "hitl": bool(entry.get("hitl", False)),
        "blocked_reason": "",
    }
    store["tickets"].append(ticket)
    _save_store(root, store)
    return {"ref": ref, "status": ticket["status"]}


def _action_pull(root: Path, ref_arg: str) -> dict:
    store = _load_store(root)
    item = _find_ticket(store, ref_arg)
    body = _render_card_body(item)
    card = _card_path(root, item["ref"])
    card.parent.mkdir(parents=True, exist_ok=True)
    card.write_text(f"# {item['title']}\n\n{body}\n", encoding="utf8")
    return {"ref": item["ref"], "path": card.name}


def _action_body(root: Path, ref_arg: str) -> dict:
    store = _load_store(root)
    item = _find_ticket(store, ref_arg)
    card = _card_path(root, item["ref"])
    if card.is_file():
        raw = card.read_text(encoding="utf-8-sig")
        body = raw.split("\n\n", 1)[1].strip() if "\n\n" in raw else raw.strip()
    else:
        body = _render_card_body(item)
    return {"ref": item["ref"], "title": item["title"], "body": body}


def _action_mark(root: Path, args: tuple[str, ...]) -> dict:
    if len(args) < 2:
        raise ValueError("mark 需要任务编号和目标状态")
    ref_arg, new_status = args[0], args[1]
    if new_status not in _VALID_STATUSES:
        raise ValueError(f"不支持的任务状态: {new_status}")
    reason = ""
    rest = list(args[2:])
    if len(rest) >= 2 and rest[0] == "--blocked":
        reason = str(rest[1]).strip()
    store = _load_store(root)
    item = _find_ticket(store, ref_arg)
    item["status"] = new_status
    item["blocked_reason"] = reason if new_status == "blocked" else ""
    _save_store(root, store)
    return {"ref": item["ref"], "status": item["status"], "blocked_reason": item["blocked_reason"]}


def _action_status(root: Path) -> dict:
    store = _load_store(root)
    counts = {name: 0 for name in ("ready", "in-progress", "blocked", "done")}
    rows = []
    for item in store["tickets"]:
        st = item["status"]
        counts[st] = counts.get(st, 0) + 1
        rows.append({
            "ref": item["ref"],
            "title": item["title"],
            "status": st,
            "after": list(item.get("after", [])),
            "covers": list(item.get("covers", [])),
            "hitl": bool(item.get("hitl", False)),
            "blocked_reason": item.get("blocked_reason", ""),
        })
    return {"counts": counts, "tickets": rows}


def _action_next(root: Path) -> dict:
    store = _load_store(root)
    done = {item["ref"] for item in store["tickets"] if item["status"] == "done"}
    ready_to_start = []
    blocked = []
    for item in store["tickets"]:
        st = item["status"]
        if st in {"done", "in-progress"}:
            continue
        waiting = [dep for dep in item.get("after", []) if dep not in done]
        row = {
            "ref": item["ref"],
            "title": item["title"],
            "status": st,
            "waiting_on": waiting,
            "hitl": bool(item.get("hitl", False)),
            "blocked_reason": item.get("blocked_reason", ""),
        }
        if st == "blocked" or waiting:
            blocked.append(row)
        else:
            ready_to_start.append(row)
    return {"ready_to_start": ready_to_start, "blocked": blocked}


def _action_trace(root: Path) -> dict:
    folder, _, _, _ = _store_paths(root)
    declared = _parse_declared_reqs(folder / "epic-work.md")
    store = _load_store(root)
    covered_order: list[str] = []
    for item in store["tickets"]:
        for req_id in item.get("covers", []):
            if req_id not in covered_order:
                covered_order.append(req_id)
    declared_set = set(declared)
    covered_set = set(covered_order)
    uncovered = [rid for rid in declared if rid not in covered_set]
    orphan = [rid for rid in covered_order if rid not in declared_set]
    return {
        "clean": bool(declared) and not uncovered and not orphan,
        "declared_ids": declared,
        "covered_ids": covered_order,
        "uncovered_ids": uncovered,
        "orphan_ids": orphan,
    }


def _action_lint(root: Path) -> dict:
    folder, _, _, _ = _store_paths(root)
    spec_path = folder / "epic-work.md"
    issues: list[str] = []
    if not spec_path.is_file():
        issues.append("缺少 epic-work.md 需求规格文件")
    else:
        raw = spec_path.read_text(encoding="utf-8-sig")
        if not raw.startswith("---\n"):
            issues.append("epic-work.md 缺少 frontmatter 头")
        if not _parse_declared_reqs(spec_path):
            issues.append("epic-work.md 缺少 R<n> 需求声明")
    store = _load_store(root)
    refs = {item["ref"] for item in store["tickets"]}
    seen_titles: set[str] = set()
    graph: dict[int, list[int]] = {}
    for item in store["tickets"]:
        key = item["title"].strip().casefold()
        if key in seen_titles:
            issues.append(f"任务标题重复: {item['title']}")
        seen_titles.add(key)
        deps = list(item.get("after", []))
        unknown = [d for d in deps if d not in refs]
        if unknown:
            issues.append(f"任务 {item['ref']} 引用了未知前置依赖: {unknown}")
        graph[item["ref"]] = [d for d in deps if d in refs]
    try:
        list(TopologicalSorter(graph).static_order())
    except CycleError:
        issues.append("任务树依赖存在循环")
    trace = _action_trace(root)
    if not trace["clean"]:
        issues.append("需求追踪覆盖不完整")
    return {"clean": not issues, "issues": issues}


def dispatch(root: Path, action: str, *args: str, entry: dict | None = None) -> dict:
    """执行任务树操作（纯标准库进程内实现）。"""
    root_path = Path(root)
    if action == "add":
        return _action_add(root_path, entry)
    if action == "pull":
        if not args:
            raise ValueError("pull 需要任务编号")
        return _action_pull(root_path, args[0])
    if action == "body":
        if not args:
            raise ValueError("body 需要任务编号")
        return _action_body(root_path, args[0])
    if action == "mark":
        return _action_mark(root_path, args)
    if action == "status":
        return _action_status(root_path)
    if action == "next":
        return _action_next(root_path)
    if action == "trace":
        return _action_trace(root_path)
    if action == "lint":
        return _action_lint(root_path)
    raise ValueError(f"不支持的任务树操作: {action}")
