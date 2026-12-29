"""多智能体异常分类、结构化阻塞协议、受控只读补读与写回状态台账。"""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
from typing import Any, Sequence

from . import guard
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
MAX_SUPPLEMENT_CHARS = 60000
MAX_SUPPLEMENT_TOKENS = 16000

BLOCKED_PROTOCOL_HINT = (
    'If blocked by missing authorized context, requirement ambiguity, or scope conflict, '
    'do NOT guess, emit edits, or approve; instead return '
    '{"status":"blocked","reason":"missing_context|needs_clarification|scope_violation",'
    '"affected_requirements":["AC-..."],"requests":[{"path":"rel/path","purpose":"why needed"}],'
    '"evidence":["concrete observation"]}.'
)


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
    """统一校验所有角色（含规划、编码、测试、修复、补测、评审）的成功与阻塞协议。"""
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
        if role in {"reviewer", "edge"}:
            if data.get("gate") is not None or data.get("resolutions"):
                raise RecoveryStop(
                    f"{role} 同时返回 status=blocked 与 gate/resolutions，拒绝矛盾审查输出",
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

    # Non-blocked path: reject unprocessed supplement requests mixed with normal outputs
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

    if role in {"reviewer", "edge"}:
        if not isinstance(data.get("gate"), str) or not data["gate"].strip():
            raise RecoveryStop(f"{role} 缺少有效的 gate 字段", kind="format_error", stage=role)
        if not isinstance(data.get("note"), str) or not data["note"].strip():
            raise RecoveryStop(f"{role} 审查缺少依据", kind="format_error", stage=role)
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


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 2) // 3) if text else 0


def _contains_secret(text: str) -> bool:
    for line in text.splitlines():
        if guard._match_secret_line(line):
            return True
    return False


def _has_task_relevance(
    norm: str,
    *,
    related_files: set[str] | None,
    hint_text: str,
    file_symbols: Sequence[str] = (),
) -> bool:
    if related_files is None:
        return True
    if norm in related_files:
        return True
    p = Path(norm)
    low_hint = hint_text.lower()
    if norm.lower() in low_hint or p.name.lower() in low_hint:
        return True
    stem = p.stem.lower()
    if len(stem) >= 3 and re.search(rf"(?<![a-z0-9_]){re.escape(stem)}(?![a-z0-9_])", low_hint):
        return True
    for sym in file_symbols:
        s = sym.lower()
        if len(s) >= 3 and re.search(rf"(?<![a-z0-9_]){re.escape(s)}(?![a-z0-9_])", low_hint):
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
    related_files: Sequence[str] | None = None,
    symbols_by_file: dict[str, list[str]] | None = None,
    hint_text: str = "",
    remaining_bytes: int = MAX_SUPPLEMENT_BYTES,
    remaining_chars: int = MAX_SUPPLEMENT_CHARS,
    remaining_tokens: int = MAX_SUPPLEMENT_TOKENS,
    remaining_budget: int | None = None,
) -> dict[str, Any]:
    """在本次允许快照范围内解析只读补读请求：先核对安全、关联性、大小预算与凭据，再返回只读文本与指纹。"""
    work_root = Path(work).resolve()
    repo_root = Path(repo).resolve()
    manifest_set = set(manifest)
    provided_set = set(already_provided)
    parallel_set = {p.casefold() for p in parallel_writes}
    related_set = set(related_files) if related_files is not None else None
    sym_map = symbols_by_file or {}

    if remaining_budget is not None:
        remaining_bytes = min(remaining_bytes, int(remaining_budget))
        remaining_chars = min(remaining_chars, int(remaining_budget))

    bytes_left = max(0, int(remaining_bytes))
    chars_left = max(0, int(remaining_chars))
    tokens_left = max(0, int(remaining_tokens))

    resolved: dict[str, str] = {}
    file_hashes: dict[str, str] = {}
    rejected: list[dict[str, str]] = []
    skipped_already: list[str] = []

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

        if not _has_task_relevance(
            norm,
            related_files=related_set,
            hint_text=hint_text,
            file_symbols=sym_map.get(norm, ()),
        ):
            rejected.append({
                "path": norm,
                "category": "unlinked_context",
                "detail": "文件与当前需求、静态依赖、测试或报错无明确关联依据，不能仅凭自述目的补读",
            })
            continue

        try:
            file_size = cur_work.stat().st_size
        except OSError:
            rejected.append({"path": norm, "category": "unreadable", "detail": "无法读取文件大小"})
            continue
        if file_size > bytes_left:
            rejected.append({"path": norm, "category": "budget_exceeded", "detail": f"文件字节数（{file_size}B）超出剩余补读预算"})
            continue

        try:
            raw_bytes = cur_work.read_bytes()
            if len(raw_bytes) > bytes_left or b"\x00" in raw_bytes:
                rejected.append({"path": norm, "category": "unreadable", "detail": "文件超限或为二进制内容"})
                continue
            text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            rejected.append({"path": norm, "category": "unreadable", "detail": "文件无法按 UTF-8 读取"})
            continue

        if _contains_secret(text):
            rejected.append({
                "path": norm,
                "category": "sensitive_content",
                "detail": "文件内容命中疑似凭据规则，拒绝补读与写入提示",
            })
            continue

        est_tokens = _estimate_tokens(text)
        if len(text) > chars_left or est_tokens > tokens_left:
            rejected.append({"path": norm, "category": "budget_exceeded", "detail": "补读内容超出字符或 Token 预算"})
            continue

        resolved[norm] = text
        file_hashes[norm] = sha256(raw_bytes).hexdigest()
        bytes_left -= len(raw_bytes)
        chars_left -= len(text)
        tokens_left -= est_tokens

    return {
        "resolved": resolved,
        "file_hashes": file_hashes,
        "rejected": rejected,
        "skipped_already": skipped_already,
        "ok": bool(resolved) and not rejected,
        "budget_remaining": {"bytes": bytes_left, "chars": chars_left, "tokens": tokens_left},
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


_MODULE_NOT_FOUND_RE = re.compile(r"ModuleNotFoundError:\s+No module named ['\"]([^'\"]+)['\"]")
_TRACEBACK_FILE_RE = re.compile(r'File\s+"([^"]+)"')
_IMPORT_FROM_RE = re.compile(r"ImportError:\s+cannot import name ['\"][^'\"]+['\"] from ['\"]([^'\"]+)['\"]")


def _is_local_module(mod_name: str, work: Path, planned_paths: Sequence[str] = ()) -> bool:
    top = mod_name.strip().split(".", 1)[0]
    if not top:
        return False
    work_root = Path(work)
    if (work_root / f"{top}.py").is_file() or (work_root / top).is_dir():
        return True
    for raw in planned_paths or ():
        parts = Path(str(raw).replace("\\", "/")).parts
        if not parts:
            continue
        if parts[0] == top or parts[0] == f"{top}.py" or Path(parts[-1]).stem == top:
            return True
    return False


def _traceback_hits_test_file(log_text: str, test_paths: Sequence[str], work: Path) -> bool:
    if not test_paths:
        return False
    norm_tests = {str(p).replace("\\", "/").casefold() for p in test_paths if p}
    work_posix = Path(work).resolve().as_posix().casefold()
    matched_any = False
    for raw_file in _TRACEBACK_FILE_RE.findall(log_text):
        p = raw_file.replace("\\", "/").casefold()
        rel = p[len(work_posix):].lstrip("/") if p.startswith(work_posix) else p
        if rel in norm_tests or any(p.endswith("/" + t) or p == t for t in norm_tests):
            matched_any = True
    return matched_any


def _traceback_hits_prod_file(log_text: str, test_paths: Sequence[str], work: Path) -> bool:
    norm_tests = {str(p).replace("\\", "/").casefold() for p in test_paths if p}
    work_posix = Path(work).resolve().as_posix().casefold()
    for raw_file in _TRACEBACK_FILE_RE.findall(log_text):
        p = raw_file.replace("\\", "/").casefold()
        if p.startswith(work_posix):
            rel = p[len(work_posix):].lstrip("/")
            if rel and rel not in norm_tests:
                return True
    return False


def classify_red_run(
    red: dict[str, Any],
    red_out: Path,
    *,
    baseline: dict[str, Any],
    work: Path,
    planned_paths: Sequence[str] = (),
) -> str:
    """区分基线红灯：目标红灯、基线既有失败、导入/环境错误或已通过。"""
    from . import investigation

    if red.get("status") in {"INCOMPLETE", "MISSING_FILES", "VERSION_MISMATCH"}:
        return "env_blocked"
    if red.get("status") == "PASS":
        return "already_passed"
    if baseline.get("status") != "PASS" and red.get("failure_id") == baseline.get("failure_id"):
        return "baseline_preexisting_failure"
    log_path = Path(red_out) / "command.log"
    red_log = log_path.read_text(encoding="utf8", errors="replace") if log_path.is_file() else ""
    facts = investigation.gather(red_out, red)
    for missing_mod in _MODULE_NOT_FOUND_RE.findall(red_log):
        if not _is_local_module(missing_mod, work, planned_paths):
            return "import_or_env_error"
    if any(tok in red_log for tok in ("PermissionError:", "OSError: [Errno 13]", "SyntaxError:", "IndentationError:", "TabError:")):
        return "import_or_env_error"
    if facts["category"] == "RUNNER_ERROR" and "FileNotFoundError:" in red_log:
        return "import_or_env_error"
    return "target_red"


def classify_test_failure(
    result: dict[str, Any],
    out: Path,
    *,
    baseline: dict[str, Any],
    test_paths: Sequence[str],
    work: Path,
    planned_paths: Sequence[str] = (),
) -> dict[str, Any]:
    """根据基线、日志与调查事实对候选测试失败分类，直接决定后续派发动作。"""
    from . import investigation

    facts = investigation.gather(out, result)
    status = result.get("status")
    if status in {"INCOMPLETE", "VERSION_MISMATCH", "MISSING_FILES"}:
        return {
            "category": "evidence_incomplete",
            "action": "stop_incomplete",
            "kind": "evidence_incomplete",
            "reason": f"检查未取得有效证据，不派发代码修复。{result.get('detail', '')}",
            "guidance": "请先补齐缺失文件、测试计数或结构化验收证据后再重跑。",
            "facts": facts,
        }
    if facts["category"] == "TIMEOUT":
        return {
            "category": "timeout",
            "action": "stop_env",
            "kind": "env_error",
            "reason": "测试执行超时，暂停派发业务代码修复。",
            "guidance": "请核验运行环境负载、死锁或 timeout 配置。",
            "facts": facts,
        }
    if baseline.get("status") != "PASS" and result.get("failure_id") == baseline.get("failure_id"):
        return {
            "category": "baseline_preexisting_failure",
            "action": "stop_baseline",
            "kind": "baseline_failure",
            "reason": "当前失败与基线既有失败一致（非本次改动引入），停止派发修复角色。",
            "guidance": "请先对照基线修复或隔离既有失败后再继续本任务。",
            "facts": facts,
        }
    log_path = Path(out) / "command.log"
    log_text = log_path.read_text(encoding="utf8", errors="replace") if log_path.is_file() else ""

    for missing_mod in _MODULE_NOT_FOUND_RE.findall(log_text):
        if not _is_local_module(missing_mod, work, planned_paths):
            return {
                "category": "missing_dependency",
                "action": "stop_env",
                "kind": "env_error",
                "reason": f"检测到缺少第三方依赖 `{missing_mod}`，不派发业务代码修复（工作区未写入）。",
                "guidance": f"请在对应环境中手工核验依赖 `{missing_mod}` 是否安装；Harness 不会自动安装依赖。",
                "facts": facts,
            }

    if "PermissionError:" in log_text or "OSError: [Errno 13]" in log_text:
        return {
            "category": "permission_error",
            "action": "stop_env",
            "kind": "env_error",
            "reason": "检测到运行环境权限故障，不派发业务代码修复（工作区未写入）。",
            "guidance": "请核验测试所需目录、文件或运行权限。",
            "facts": facts,
        }

    if any(tok in log_text for tok in ("SyntaxError:", "IndentationError:", "TabError:")):
        if _traceback_hits_test_file(log_text, test_paths, work) and not _traceback_hits_prod_file(log_text, test_paths, work):
            return {
                "category": "test_syntax_defect",
                "action": "route_test",
                "kind": "test_defect",
                "reason": "新增测试文件自身存在语法错误，交回测试角色修复，不改动生产代码。",
                "guidance": "仅修复本次新增测试文件的语法错误，不得削弱或删除已有测试断言。",
                "facts": facts,
            }
        return {
            "category": "prod_syntax_defect",
            "action": "route_fixer",
            "kind": "business_failure",
            "reason": "生产代码存在语法错误，交由修复角色修正。",
            "guidance": "修复生产代码语法错误并重新验证。",
            "facts": facts,
        }

    contracts_failed = isinstance(result.get("contracts"), dict) and bool(result["contracts"].get("failed"))
    acc_failed = isinstance(result.get("acceptance"), dict) and bool(result["acceptance"].get("structured_failed"))
    local_import_err = any(
        _is_local_module(mod, work, planned_paths)
        for mod in (*_IMPORT_FROM_RE.findall(log_text), *_MODULE_NOT_FOUND_RE.findall(log_text))
    )
    has_assertion_or_test_fail = (
        facts["category"] == "TEST_FAILURE"
        or "AssertionError" in log_text
        or "FAIL:" in log_text
        or contracts_failed
        or acc_failed
        or local_import_err
        or _traceback_hits_prod_file(log_text, test_paths, work)
    )
    if has_assertion_or_test_fail:
        return {
            "category": "business_failure",
            "action": "route_fixer",
            "kind": "business_failure",
            "reason": "检测到明确的业务断言、历史契约或生产代码执行失败，交由修复角色有限修复。",
            "guidance": "按失败证据修复生产代码，不得削弱已有测试。",
            "facts": facts,
        }

    return {
        "category": "unattributed",
        "action": "stop_unattributed",
        "kind": "unattributed_failure",
        "reason": "测试非零退出但无法归因到明确业务断言或生产代码错误，保留未验证状态且不派发代码修复。",
        "guidance": "请查看 command.log 排查环境或测试脚本异常后再重试。",
        "facts": facts,
    }
