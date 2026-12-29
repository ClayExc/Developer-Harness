"""多智能体异常分类、结构化阻塞协议、受控只读补读与写回状态台账。"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from typing import Any, Sequence

from .runner import read, save
from .source import relative

KNOWN_BLOCKED_REASONS = frozenset({
    "missing_context",
    "needs_clarification",
    "needs_dependency",
    "scope_violation",
    "out_of_scope",
    "plan_invalid",
    "blocked",
})
_SAFE_ENV_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
MAX_SUPPLEMENT_BYTES = 60000


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class RecoveryStop(ValueError):
    """结构化停止异常（继承 ValueError，兼容现有 CLI 与调用方捕获逻辑）。"""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "stopped",
        stage: str | None = None,
        affected_requirements: Sequence[str] = (),
        requests: Sequence[dict[str, Any]] = (),
        evidence: Sequence[str] = (),
    ):
        super().__init__(message)
        self.kind = kind
        self.stage = stage
        self.affected_requirements = list(affected_requirements)
        self.requests = list(requests)
        self.evidence = list(evidence)


def _norm_str_list(raw: Any, field: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) and item.strip() for item in raw):
        raise RecoveryStop(f"{field} 必须为非空字符串列表", kind="format_error")
    return [item.strip() for item in raw]


def _normalize_requests(raw: Any) -> list[dict[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise RecoveryStop("requests/need_files 必须为列表", kind="format_error")
    items: list[dict[str, str]] = []
    for entry in raw:
        if isinstance(entry, str) and entry.strip():
            items.append({"path": entry.strip(), "purpose": ""})
        elif isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry["path"].strip():
            purpose = entry.get("purpose", "")
            if not isinstance(purpose, str):
                raise RecoveryStop("requests[].purpose 必须为字符串", kind="format_error")
            items.append({"path": entry["path"].strip(), "purpose": purpose.strip()})
        else:
            raise RecoveryStop("requests 条目必须为非空路径或包含 path 的对象", kind="format_error")
    return items


def _has_nonempty_edits(data: dict[str, Any]) -> bool:
    edits = data.get("edits")
    return isinstance(edits, list) and len(edits) > 0


def _validate_edits_field(
    data: dict[str, Any],
    *,
    allow_empty: bool,
    require_edit_body: bool = True,
) -> list[dict[str, str]]:
    edits = data.get("edits")
    if not isinstance(edits, list):
        raise RecoveryStop("输出缺少有效的 edits 列表", kind="format_error")
    if not edits and not allow_empty:
        raise RecoveryStop("Agent 没有返回可用改动", kind="format_error")
    req_keys = ("path", "old", "new") if require_edit_body else ("path",)
    for item in edits:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in req_keys):
            raise RecoveryStop("Agent 改动格式错误", kind="format_error")
    return edits


def inspect_worker_reply(
    role: str,
    data: Any,
    *,
    allow_empty_edits: bool = False,
    require_edit_body: bool = True,
) -> dict[str, Any]:
    """统一校验角色返回协议，识别正常成功输出、合法阻塞输出与歧义/畸形输出。"""
    if not isinstance(data, dict):
        raise RecoveryStop(f"{role} 必须返回 JSON 对象", kind="format_error", stage=role)

    raw_status = data.get("status")
    if raw_status is not None and (not isinstance(raw_status, str) or raw_status not in {"ok", "completed", "blocked"}):
        raise RecoveryStop(
            f"{role} 返回未知状态字段 status={raw_status!r}",
            kind="format_error",
            stage=role,
        )

    raw_requests = data.get("requests")
    raw_need_files = data.get("need_files")
    requests = _normalize_requests(raw_requests) if raw_requests is not None else []
    if raw_need_files is not None:
        requests.extend(_normalize_requests(raw_need_files))

    if raw_status == "blocked":
        if _has_nonempty_edits(data):
            raise RecoveryStop(
                f"{role} 同时返回 status=blocked 与非空 edits，拒绝应用歧义输出",
                kind="format_error",
                stage=role,
            )
        reason = data.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise RecoveryStop(f"{role} 返回 blocked 但缺少 reason", kind="format_error", stage=role)
        reason = reason.strip()
        affected = _norm_str_list(data.get("affected_requirements"), "affected_requirements")
        evidence = _norm_str_list(data.get("evidence"), "evidence")
        if reason == "missing_context" and not requests:
            raise RecoveryStop(
                f"{role} 声明 missing_context 但未提供具体 requests",
                kind="format_error",
                stage=role,
            )
        return {
            "kind": "blocked",
            "reason": reason,
            "affected_requirements": affected,
            "requests": requests,
            "evidence": evidence,
        }

    # Non-blocked path: reject any unprocessed supplement requests mixed with success edits
    if requests:
        raise RecoveryStop(
            f"{role} 在非阻塞输出中混入了未处理的补充文件请求（requests/need_files），拒绝应用歧义输出",
            kind="format_error",
            stage=role,
            requests=requests,
        )

    if role == "planner":
        for key in ("steps", "acceptance", "files"):
            value = data.get(key)
            if not isinstance(value, list) or not value or not all(isinstance(v, str) and v.strip() for v in value):
                raise RecoveryStop(f"计划缺少 {key}", kind="format_error", stage="planner")
        return {"kind": "ok"}

    if role in {"developer", "tester", "fixer", "supplement"}:
        _validate_edits_field(data, allow_empty=allow_empty_edits, require_edit_body=require_edit_body)
        return {"kind": "ok"}

    return {"kind": "ok"}


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _is_sensitive_parts(parts: Sequence[str]) -> bool:
    for part in parts:
        low = part.lower()
        if part in {".git", ".harness", ".venv", "__pycache__"}:
            return True
        if low == ".env" or (low.startswith(".env.") and low not in _SAFE_ENV_NAMES):
            return True
        if part.startswith(".") and part not in {".", ".."}:
            return True
    return False


def resolve_context_requests(
    requests: Sequence[dict[str, str]],
    *,
    work: Path,
    repo: Path,
    manifest: Sequence[str],
    already_provided: Sequence[str],
    parallel_writes: Sequence[str] = (),
    remaining_budget: int = MAX_SUPPLEMENT_BYTES,
) -> dict[str, Any]:
    """在本次允许快照范围内解析只读补读请求，严格区分缺失、越界、敏感与并行写冲突。"""
    work_root = Path(work).resolve()
    repo_root = Path(repo).resolve()
    manifest_set = set(manifest)
    provided_set = set(already_provided)
    parallel_set = {p.casefold() for p in parallel_writes}

    resolved: dict[str, str] = {}
    rejected: list[dict[str, str]] = []
    skipped_already: list[str] = []
    budget = max(0, int(remaining_budget))

    for item in requests:
        raw_path = item["path"]
        if "\x00" in raw_path or raw_path.startswith(("/", "\\")):
            rejected.append({"path": raw_path, "category": "sensitive_or_unsafe", "detail": "拒绝绝对路径或非法字符"})
            continue
        p = Path(raw_path)
        if p.is_absolute() or p.drive or p.anchor or ".." in p.parts:
            rejected.append({"path": raw_path, "category": "sensitive_or_unsafe", "detail": "拒绝越界或父目录跳转路径"})
            continue
        try:
            rel = relative(raw_path)
        except ValueError:
            rejected.append({"path": raw_path, "category": "sensitive_or_unsafe", "detail": "拒绝非法相对路径"})
            continue
        if _is_sensitive_parts(rel.parts):
            rejected.append({"path": raw_path, "category": "sensitive_or_unsafe", "detail": "拒绝读取隐藏目录或敏感配置文件"})
            continue
        norm = rel.as_posix()
        if norm.casefold() in parallel_set:
            rejected.append({
                "path": norm,
                "category": "parallel_write_conflict",
                "detail": "该文件由并行模块写入，须通过规划依赖排序后读取，不能直接补读旧副本",
            })
            continue
        if norm in provided_set or norm in resolved:
            skipped_already.append(norm)
            continue

        # Check symlink chain in work and repo without ever reading out-of-scope contents
        cur_repo = repo_root
        is_repo_link = False
        for part in rel.parts:
            cur_repo = cur_repo / part
            if _is_link(cur_repo):
                is_repo_link = True
                break
        if is_repo_link:
            rejected.append({"path": norm, "category": "sensitive_or_unsafe", "detail": "拒绝读取符号链接或挂载点"})
            continue

        if norm not in manifest_set:
            exists_outside = cur_repo.is_file() and cur_repo.resolve().is_relative_to(repo_root)
            if exists_outside:
                rejected.append({"path": norm, "category": "out_of_scope", "detail": "文件存在但超出任务 include 授权范围"})
            else:
                rejected.append({"path": norm, "category": "not_found", "detail": "仓库中不存在该文件"})
            continue

        cur_work = work_root
        is_work_link = False
        for part in rel.parts:
            cur_work = cur_work / part
            if _is_link(cur_work):
                is_work_link = True
                break
        if is_work_link or not cur_work.is_file() or not cur_work.resolve().is_relative_to(work_root):
            rejected.append({"path": norm, "category": "not_found", "detail": "快照中不存在安全可读的该文件"})
            continue
        try:
            raw_bytes = cur_work.read_bytes()
            if b"\x00" in raw_bytes:
                rejected.append({"path": norm, "category": "unreadable", "detail": "文件为二进制内容，无法作为文本补读"})
                continue
            text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            rejected.append({"path": norm, "category": "unreadable", "detail": "文件无法按 UTF-8 读取"})
            continue
        if len(text) > budget:
            rejected.append({"path": norm, "category": "budget_exceeded", "detail": "补读内容超出上下文字符预算"})
            continue
        resolved[norm] = text
        budget -= len(text)

    return {
        "resolved": resolved,
        "rejected": rejected,
        "skipped_already": skipped_already,
        "ok": bool(resolved) and not rejected,
    }


def format_blocked_message(role: str, blocked: dict[str, Any], resolution: dict[str, Any] | None = None) -> str:
    parts = [f"{role} 主动阻塞（reason={blocked['reason']}）"]
    if blocked.get("affected_requirements"):
        parts.append("受影响需求：" + "、".join(blocked["affected_requirements"]))
    if blocked.get("evidence"):
        parts.append("依据：" + "；".join(blocked["evidence"]))
    if resolution and resolution.get("rejected"):
        details = "; ".join(f"{r['path']} [{r['category']}: {r['detail']}]" for r in resolution["rejected"])
        parts.append("补读被拒绝：" + details)
    elif blocked.get("requests"):
        req_desc = "; ".join(
            f"{r['path']}({r['purpose']})" if r.get("purpose") else r["path"]
            for r in blocked["requests"]
        )
        parts.append("请求补充：" + req_desc)
    return "。".join(parts)


def _file_sha256(path: Path) -> str | None:
    if not path.is_file() or _is_link(path):
        return None
    return sha256(path.read_bytes()).hexdigest()


def write_apply_journal(
    root: Path,
    *,
    tag: str,
    patch_path: Path,
    touched_files: Sequence[str],
    initial_files: dict[str, str],
    candidate_files: dict[str, str],
) -> dict[str, Any]:
    touched = sorted(set(touched_files))
    payload = {
        "state": "APPLYING",
        "tag": tag,
        "patch": patch_path.name,
        "patch_sha256": sha256(patch_path.read_bytes()).hexdigest(),
        "touched_files": touched,
        "created_files": [p for p in touched if p not in initial_files],
        "original_files": {p: initial_files.get(p) for p in touched},
        "candidate_files": {p: candidate_files.get(p) for p in touched},
        "updated_at": _utc_now(),
    }
    save(root / "apply-journal.json", payload)
    return payload


def update_apply_journal_state(root: Path, state: str, *, note: str | None = None) -> dict[str, Any] | None:
    path = root / "apply-journal.json"
    if not path.is_file():
        return None
    payload = read(path)
    payload["state"] = state
    payload["updated_at"] = _utc_now()
    if note:
        payload["note"] = note
    save(path, payload)
    return payload


def inspect_apply_journal(root: Path | None, repo: Path) -> dict[str, Any] | None:
    """核对 apply-journal.json 与当前工作区真实文件状态，绝不覆盖用户后续编辑。"""
    if not root:
        return None
    path = Path(root) / "apply-journal.json"
    if not path.is_file():
        return None
    journal = read(path)
    repo_root = Path(repo).resolve()
    touched = journal.get("touched_files") or []
    original = journal.get("original_files") or {}
    candidate = journal.get("candidate_files") or {}
    current = {p: _file_sha256(repo_root / relative(p)) for p in touched}

    if journal.get("state") == "ACCEPTED":
        match = "accepted"
    elif all(current.get(p) == candidate.get(p) for p in touched):
        match = "matches_candidate"
    elif all(current.get(p) == original.get(p) for p in touched):
        match = "matches_original"
    else:
        match = "mixed_or_modified"

    return {
        "state": journal.get("state"),
        "match": match,
        "touched_files": touched,
        "created_files": journal.get("created_files") or [],
        "patch": journal.get("patch"),
        "current_files": current,
    }
