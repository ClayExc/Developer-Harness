"""需求验收矩阵引擎：测试是证据，需求才是验收对象。

将任务中的验收条件（支持纯文字或带 tests / assertions / files 证据锚点的结构化对象）
与本轮真实执行的 JUnit、单测日志、业务观测断言和源码快照做确定性核验，
绝不允许未绑定证据或未运行的条件被口头标绿。
"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET

from .evidence import (
    Incomplete,
    _OPERATORS,
    _evaluate_rule,
    _validate_rule,
    resolve_field,
    validate_assertions,
)
from . import guard
from .source import relative

_CRITERION_KEYS = frozenset({
    "id", "title", "tests", "assertions", "files",
    "authorized_change", "change_reason", "supersedes",
})
_UNITTEST_HEAD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s+\(([^()\s]+)\)\s*(?:\.\.\.\s*(.+))?$")
_PYTEST_V_RE = re.compile(r"^(\S+?::\S+)\s+(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b")
_STATUS_LABEL = {
    "PASS": "✅ 通过",
    "FAILED": "❌ 未通过",
    "CONFLICT": "❌ 契约冲突",
    "AUTHORIZED_CHANGE": "🔄 授权变更",
    "UNVERIFIED": "⚠️ 未验证",
    "OUT_OF_SCOPE": "⏭️ 本轮未覆盖",
}


def _clean_str_list(value, field_name: str, index: int) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        raise Incomplete(f"验收条件 acceptance[{index}].{field_name} 必须是非空字符串列表")
    return [item.strip() for item in value]


def validate_acceptance(items) -> list[dict]:
    """校验并规范化 task['acceptance']（兼容纯字符串与结构化验收条件对象）。"""
    if items is None:
        return []
    if not isinstance(items, list):
        raise Incomplete("无效列表 acceptance")
    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for idx, raw in enumerate(items):
        if isinstance(raw, str):
            title = raw.strip()
            if not title:
                raise Incomplete("无效列表 acceptance")
            cid = f"AC-{idx + 1}"
            while cid in seen_ids:
                cid = f"{cid}-dup"
            seen_ids.add(cid)
            normalized.append({
                "id": cid,
                "title": title,
                "structured": False,
                "tests": [],
                "assertions": [],
                "files": [],
            })
            continue
        if not isinstance(raw, dict):
            raise Incomplete(f"验收条件 acceptance[{idx}] 必须是字符串或对象")
        unknown = set(raw) - _CRITERION_KEYS
        if unknown:
            raise Incomplete(f"验收条件 acceptance[{idx}] 包含不支持的字段: {', '.join(sorted(unknown))}")
        title = raw.get("title")
        if not isinstance(title, str) or not title.strip():
            raise Incomplete(f"验收条件 acceptance[{idx}] 缺少非空 title")
        cid_raw = raw.get("id")
        if cid_raw is not None:
            if not isinstance(cid_raw, str) or not cid_raw.strip():
                raise Incomplete(f"验收条件 acceptance[{idx}].id 必须是非空字符串")
            cid = cid_raw.strip()
        else:
            cid = f"AC-{idx + 1}"
        if cid in seen_ids:
            raise Incomplete(f"验收条件编号重复: {cid}")
        seen_ids.add(cid)
        files = _clean_str_list(raw.get("files"), "files", idx)
        norm_files = [relative(p).as_posix() for p in files]
        supersedes = _clean_str_list(raw.get("supersedes"), "supersedes", idx)
        auth_change = raw.get("authorized_change", False)
        if type(auth_change) is not bool:
            raise Incomplete(f"验收条件 acceptance[{idx}].authorized_change 必须为布尔值")
        change_reason = raw.get("change_reason", "")
        if not isinstance(change_reason, str):
            raise Incomplete(f"验收条件 acceptance[{idx}].change_reason 必须为字符串")
        change_reason = change_reason.strip()
        if (auth_change or supersedes) and not change_reason:
            raise Incomplete(f"验收条件 acceptance[{idx}] 声明业务变更或替代旧契约时必须提供 change_reason")
        normalized.append({
            "id": cid,
            "title": title.strip(),
            "structured": True,
            "tests": _clean_str_list(raw.get("tests"), "tests", idx),
            "assertions": _clean_str_list(raw.get("assertions"), "assertions", idx),
            "files": norm_files,
            "authorized_change": auth_change,
            "change_reason": change_reason,
            "supersedes": supersedes,
        })
    return normalized


def _parse_junit_outcomes(xml_path: Path) -> dict[str, str]:
    outcomes: dict[str, str] = {}
    if not xml_path.is_file():
        return outcomes
    try:
        root = ET.parse(xml_path).getroot()
    except (ET.ParseError, OSError):
        return outcomes
    for case in root.iter("testcase"):
        name = (case.get("name") or "").strip()
        if not name:
            continue
        cls = (case.get("classname") or "").strip()
        full = f"{cls}::{name}" if cls else name
        if case.find("failure") is not None or case.find("error") is not None:
            status = "FAILED"
        elif case.find("skipped") is not None:
            status = "SKIPPED"
        else:
            status = "PASS"
        outcomes[full] = status
    return outcomes


def _classify_unittest_tail(tail: str) -> str | None:
    low = tail.strip().lower()
    if low == "ok" or low.startswith("expected failure"):
        return "PASS"
    if low.startswith("fail") or low.startswith("error") or low.startswith("unexpected success"):
        return "FAILED"
    if low.startswith("skipped"):
        return "SKIPPED"
    return None


def _parse_log_outcomes(log_path: Path) -> dict[str, str]:
    outcomes: dict[str, str] = {}
    if not log_path.is_file():
        return outcomes
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return outcomes
    pending_key: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        pm = _PYTEST_V_RE.match(line)
        if pm:
            nodeid, raw_st = pm.group(1), pm.group(2)
            outcomes[nodeid] = "PASS" if raw_st in {"PASSED", "XFAIL"} else ("SKIPPED" if raw_st == "SKIPPED" else "FAILED")
            pending_key = None
            continue
        um = _UNITTEST_HEAD_RE.match(line)
        if um:
            key = um.group(2)
            tail = um.group(3)
            if tail is not None:
                st = _classify_unittest_tail(tail)
                if st:
                    outcomes[key] = st
                    pending_key = None
                else:
                    pending_key = key
            else:
                pending_key = key
            continue
        if pending_key:
            tail = line.rsplit("... ", 1)[-1] if "... " in line else line
            st = _classify_unittest_tail(tail)
            if st:
                outcomes[pending_key] = st
                pending_key = None
    return outcomes


def _collect_test_outcomes(out: Path, result: dict) -> tuple[dict[str, str], str]:
    junit_map = _parse_junit_outcomes(out / "tests.xml")
    if junit_map:
        return junit_map, "JUnit"
    log_map = _parse_log_outcomes(out / "command.log")
    if log_map:
        return log_map, "单测日志"
    passed = result.get("passed")
    if isinstance(passed, list) and passed:
        return {str(name): "PASS" for name in passed}, "JUnit"
    return {}, "无测试明细"


def _match_test_ref(ref: str, outcomes: dict[str, str]) -> tuple[str | None, str | None]:
    """返回 (matched_name, status)；若无法唯一匹配则返回 (None, reason)。"""
    if not outcomes:
        return None, "missing"
    if ref in outcomes:
        return ref, outcomes[ref]
    norm_ref = ref.replace("\\", "/")
    if norm_ref in outcomes:
        return norm_ref, outcomes[norm_ref]
    # Support dotted unittest or pytest-style suffix matching ONLY when unambiguous.
    suffixes = (f".{norm_ref}", f"::{norm_ref}")
    if "::" in norm_ref:
        mod_part, fn_part = norm_ref.split("::", 1)
        dot_form = f"{mod_part.replace('/', '.').removesuffix('.py')}.{fn_part}"
        suffixes = (*suffixes, dot_form, f".{dot_form}")
    hits = [
        name for name in outcomes
        if name == norm_ref or any(name.endswith(suf) for suf in suffixes)
    ]
    if len(hits) == 1:
        return hits[0], outcomes[hits[0]]
    if len(hits) > 1:
        return None, f"ambiguous:{len(hits)}"
    return None, "missing"


def _load_observation(out: Path) -> dict | None:
    obs_path = out / "observation.json"
    if not obs_path.is_file():
        return None
    try:
        data = json.loads(obs_path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _check_assertion_ref(ref: str, task: dict, observation: dict | None) -> tuple[str, str]:
    if observation is None:
        return "UNVERIFIED", f"缺少运行观测 observation.json（无法核验断言 {ref}）"
    spec = task.get("assertions")
    matched_rules = []
    if isinstance(spec, dict):
        try:
            validated = validate_assertions(spec)
        except Incomplete:
            validated = {"require": [], "degraded_when": []}
        for kind in ("degraded_when", "require"):
            for rule in validated[kind]:
                if rule.get("field") == ref or rule.get("label") == ref:
                    matched_rules.append((kind, rule))
    if matched_rules:
        passed_descs: list[str] = []
        for kind, rule in matched_rules:
            try:
                ok, desc = _evaluate_rule(observation, rule, strict_missing=(kind == "require"))
            except Incomplete as exc:
                return "UNVERIFIED", f"断言证据缺失: {exc}"
            if kind == "degraded_when" and ok:
                return "FAILED", f"命中降级断言: {desc}"
            if kind == "require" and not ok:
                return "FAILED", f"业务断言未通过: {desc}"
            if kind == "require" and ok:
                passed_descs.append(desc)
        if passed_descs:
            return "PASS", f"业务断言通过: {'；'.join(passed_descs)}"
        return "PASS", f"未命中降级断言: {ref}"

    found, value = resolve_field(observation, ref)
    if not found:
        return "UNVERIFIED", f"观测数据缺少字段 `{ref}`"
    if value is False or value is None:
        return "FAILED", f"观测字段 `{ref}` 为 {value!r}"
    return "PASS", f"观测字段 `{ref}`={value!r}"


def evaluate_acceptance(task: dict, result: dict, out: Path) -> dict | None:
    """对照本轮真实执行结果与产物，确定性评估每条需求验收条件。"""
    criteria = validate_acceptance(task.get("acceptance", []))
    if not criteria:
        return None

    outcomes, test_source = _collect_test_outcomes(Path(out), result)
    observation = _load_observation(Path(out))
    snapshot_files = result.get("files") if isinstance(result.get("files"), dict) else {}
    run_status = result.get("status")

    evaluated: list[dict] = []
    for item in criteria:
        evidence: list[str] = []
        failures: list[str] = []
        missing: list[str] = []
        has_anchors = bool(item["tests"] or item["assertions"] or item["files"])
        has_behavior_anchors = bool(item["tests"] or item["assertions"])

        if not has_anchors:
            missing.append("未绑定自动化测试、业务断言或文件证据")
        else:
            for rel in item["files"]:
                if rel in snapshot_files:
                    evidence.append(f"快照含文件 `{rel}`")
                else:
                    failures.append(f"快照缺少必需文件 `{rel}`")

            if item["structured"] and not has_behavior_anchors:
                missing.append("仅检查文件存在，缺少测试或运行断言证据")

            for ref in item["tests"]:
                matched_name, st = _match_test_ref(ref, outcomes)
                if matched_name is None:
                    if st and st.startswith("ambiguous:"):
                        missing.append(f"测试 `{ref}` 匹配不唯一（{st}）")
                    elif not outcomes:
                        missing.append(f"本轮未产出测试明细，无法核验测试 `{ref}`")
                    else:
                        missing.append(f"未在{test_source}中找到已执行测试 `{ref}`")
                elif st == "PASS":
                    evidence.append(f"{test_source}通过 `{matched_name}`")
                elif st == "SKIPPED":
                    missing.append(f"测试被跳过 `{matched_name}`")
                else:
                    failures.append(f"{test_source}失败 `{matched_name}`")

            for ref in item["assertions"]:
                st, detail = _check_assertion_ref(ref, task, observation)
                if st == "PASS":
                    evidence.append(detail)
                elif st == "FAILED":
                    failures.append(detail)
                else:
                    missing.append(detail)

        if failures:
            status = "FAILED"
        elif missing or not has_anchors:
            status = "UNVERIFIED"
        elif run_status == "MISSING_FILES":
            status = "FAILED"
            failures.append(f"本轮检查缺少必需文件：{result.get('detail', '')}")
        else:
            status = "PASS"

        evaluated.append({
            "id": item["id"],
            "title": item["title"],
            "structured": item["structured"],
            "status": status,
            "evidence": evidence,
            "failures": failures,
            "missing": missing,
        })

    passed = sum(1 for row in evaluated if row["status"] == "PASS")
    failed = sum(1 for row in evaluated if row["status"] == "FAILED")
    unverified = sum(1 for row in evaluated if row["status"] == "UNVERIFIED")
    structured_rows = [row for row in evaluated if row["structured"]]
    return {
        "total": len(evaluated),
        "passed": passed,
        "failed": failed,
        "unverified": unverified,
        "has_structured": bool(structured_rows),
        "structured_total": len(structured_rows),
        "structured_passed": sum(1 for row in structured_rows if row["status"] == "PASS"),
        "structured_failed": sum(1 for row in structured_rows if row["status"] == "FAILED"),
        "structured_unverified": sum(1 for row in structured_rows if row["status"] == "UNVERIFIED"),
        "items": evaluated,
    }


def _escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def format_acceptance_markdown(summary: dict | None) -> str:
    """将需求验收矩阵渲染为直观的 Markdown 表格。"""
    if not summary or not summary.get("items"):
        return ""
    lines = [
        "## 需求验收矩阵",
        "",
        (
            f"**结论：共 {summary['total']} 项验收条件 — "
            f"✅ 通过 {summary['passed']} 项 · ❌ 未通过 {summary['failed']} 项 · ⚠️ 未验证 {summary['unverified']} 项**"
        ),
        "",
        "| 编号 | 验收条件 | 结果 | 证据依据 |",
        "|---|---|---|---|",
    ]
    for row in summary["items"]:
        badge = _STATUS_LABEL.get(row["status"], row["status"])
        details = [*row.get("failures", ()), *row.get("missing", ()), *row.get("evidence", ())]
        basis = "；".join(details) if details else "—"
        lines.append(
            f"| {_escape_cell(row['id'])} | {_escape_cell(row['title'])} | {badge} | {_escape_cell(basis)} |"
        )
    if summary.get("has_structured") and (summary["structured_failed"] or summary["structured_unverified"]):
        lines.extend([
            "",
            "> 测试是证据，需求才是验收对象：尚有结构化验收条件未通过或缺少证据，建议补齐对应验证后再交付。",
        ])
    return "\n".join(lines) + "\n"


def format_plan_acceptance_markdown(items) -> str:
    """在 plan.md 中展示编码前冻结的需求验收条件及其已绑定证据锚点。"""
    criteria = validate_acceptance(items)
    if not criteria:
        return ""
    lines = [
        "## 需求验收条件（编码前冻结）",
        "",
        "| 编号 | 验收条件 | 已绑定证据锚点 |",
        "|---|---|---|",
    ]
    for item in criteria:
        anchors: list[str] = []
        if item["tests"]:
            anchors.append("测试: " + "、".join(f"`{t}`" for t in item["tests"]))
        if item["assertions"]:
            anchors.append("断言: " + "、".join(f"`{a}`" for a in item["assertions"]))
        if item["files"]:
            anchors.append("文件: " + "、".join(f"`{f}`" for f in item["files"]))
        anchor_text = "；".join(anchors) if anchors else "⚠️ 尚未绑定测试或断言（建议开发时补齐）"
        lines.append(
            f"| {_escape_cell(item['id'])} | {_escape_cell(item['title'])} | {_escape_cell(anchor_text)} |"
        )
    return "\n".join(lines) + "\n"


def contracts_path(repo: Path) -> Path:
    return Path(repo) / ".harness" / "contracts.json"


_SENSITIVE_FIELD_TOKENS = (
    "secret", "token", "password", "passwd", "api_key", "apikey",
    "credential", "private_key", "authorization", "cookie",
)


def _norm_title(text: str) -> str:
    return " ".join(str(text or "").strip().casefold().split())


def _canonical_value(value):
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, int):
        return ("int", value)
    if isinstance(value, float):
        return ("float", value)
    if isinstance(value, str):
        return ("str", value)
    if value is None:
        return ("none", None)
    if isinstance(value, list):
        return ("list", tuple(_canonical_value(x) for x in value))
    if isinstance(value, dict):
        return ("dict", tuple(sorted((str(k), _canonical_value(v)) for k, v in value.items())))
    return (type(value).__name__, repr(value))


def _is_sensitive_predicate(field: str, expected) -> bool:
    low = str(field or "").casefold()
    if any(tok in low for tok in _SENSITIVE_FIELD_TOKENS):
        return True
    values = expected if isinstance(expected, list) else [expected]
    for item in values:
        if isinstance(item, str) and guard._match_secret_line(item):
            return True
    return False


def _resolve_assertion_rules(task: dict, refs: list[str]) -> tuple[list[dict], list[str]]:
    """将验收条件引用的断言名解析为规范化判据列表（含分组、字段、操作符、期望值）。"""
    if not refs:
        return [], []
    spec = task.get("assertions")
    validated = {"require": [], "degraded_when": []}
    if isinstance(spec, dict):
        try:
            validated = validate_assertions(spec)
        except Incomplete:
            validated = {"require": [], "degraded_when": []}
    rules: list[dict] = []
    unpersistable: list[str] = []
    for ref in refs:
        matched: list[tuple[str, dict]] = []
        for kind in ("degraded_when", "require"):
            for rule in validated[kind]:
                if rule.get("field") == ref or rule.get("label") == ref:
                    matched.append((kind, rule))
        if matched:
            for kind, rule in matched:
                op = next(k for k in rule if k in _OPERATORS)
                expected = rule[op]
                if _is_sensitive_predicate(rule["field"], expected):
                    rules.append({
                        "ref": ref,
                        "section": kind,
                        "field": rule["field"],
                        "unpersistable_reason": "sensitive_predicate",
                    })
                    unpersistable.append(ref)
                    continue
                entry = {
                    "ref": ref,
                    "section": kind,
                    "field": rule["field"],
                    "operator": op,
                    "expected": expected,
                }
                if "label" in rule:
                    entry["label"] = rule["label"]
                rules.append(entry)
        else:
            if _is_sensitive_predicate(ref, None):
                rules.append({
                    "ref": ref,
                    "section": "implicit_truthy",
                    "field": ref,
                    "unpersistable_reason": "sensitive_predicate",
                })
                unpersistable.append(ref)
            else:
                rules.append({
                    "ref": ref,
                    "section": "implicit_truthy",
                    "field": ref,
                    "operator": "truthy",
                    "expected": True,
                })
    return rules, unpersistable


def _validate_saved_assertion_rules(raw_rules, cid: str) -> list[dict] | None:
    if raw_rules is None:
        return None
    if not isinstance(raw_rules, list):
        raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules 必须是列表")
    validated: list[dict] = []
    for idx, entry in enumerate(raw_rules):
        if not isinstance(entry, dict):
            raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 必须是对象")
        ref = entry.get("ref")
        section = entry.get("section")
        field = entry.get("field")
        if not isinstance(ref, str) or not ref.strip():
            raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 缺少有效 ref")
        if section not in {"require", "degraded_when", "implicit_truthy"}:
            raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 包含无效分组 {section!r}")
        if not isinstance(field, str) or not field.strip():
            raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 缺少有效 field")
        if entry.get("unpersistable_reason"):
            validated.append(dict(entry))
            continue
        op = entry.get("operator")
        if "expected" not in entry:
            raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 缺少 expected")
        expected = entry["expected"]
        if section == "implicit_truthy":
            if op != "truthy" or expected is not True:
                raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 隐式判据格式无效")
        else:
            if not isinstance(op, str) or op not in _OPERATORS:
                raise Incomplete(f"历史业务契约 {cid} 的 assertion_rules[{idx}] 操作符无效 {op!r}")
            probe = {"field": field, op: expected}
            if "label" in entry and entry["label"] is not None:
                probe["label"] = entry["label"]
            _validate_rule(probe, f"contracts.{cid}.{section}", idx)
        validated.append(dict(entry))
    return validated


def _canonical_predicate_set(item: dict):
    refs = list(item.get("assertions") or ())
    if not refs:
        return ()
    rules = item.get("assertion_rules")
    if not isinstance(rules, list) or not rules:
        return None
    by_ref: dict[str, list[dict]] = {}
    for r in rules:
        if not isinstance(r, dict) or r.get("unpersistable_reason"):
            return None
        by_ref.setdefault(str(r.get("ref") or ""), []).append(r)
    if any(ref not in by_ref for ref in refs):
        return None
    keys = [
        (
            r["section"],
            r["field"],
            r["operator"],
            _canonical_value(r["expected"]),
        )
        for r in rules
    ]
    return tuple(sorted(keys))


def _same_contract_semantics(old_item: dict, new_item: dict) -> bool:
    if not (
        _norm_title(old_item.get("title", "")) == _norm_title(new_item.get("title", ""))
        and sorted(old_item.get("tests") or ()) == sorted(new_item.get("tests") or ())
        and sorted(old_item.get("assertions") or ()) == sorted(new_item.get("assertions") or ())
        and sorted(old_item.get("files") or ()) == sorted(new_item.get("files") or ())
    ):
        return False
    old_preds = _canonical_predicate_set(old_item)
    new_preds = _canonical_predicate_set(new_item)
    if old_preds is None or new_preds is None:
        return False
    return old_preds == new_preds


def _check_saved_assertion_rules(item: dict, observation: dict | None) -> tuple[list[str], list[str], list[str]]:
    """按历史契约自身保存的判据核验观测数据，绝不借用当前任务阈值替代历史阈值。"""
    evidence: list[str] = []
    failures: list[str] = []
    missing: list[str] = []
    refs = list(item.get("assertions") or ())
    if not refs:
        return evidence, failures, missing
    cid = str(item.get("id") or "")
    saved_rules = item.get("assertion_rules")
    if saved_rules is None:
        ref_list = "、".join(f"`{r}`" for r in refs)
        missing.append(
            f"历史契约 `{cid}` 缺少已保存的断言判据定义（涉及 {ref_list}，旧版 contracts.json 不采用当前规则替代；请核对原判据后使用 authorized_change 与 change_reason 重新绑定）"
        )
        return evidence, failures, missing
    grouped: dict[str, list[dict]] = {}
    for r in saved_rules:
        grouped.setdefault(str(r.get("ref") or ""), []).append(r)

    for ref in refs:
        ref_rules = grouped.get(ref)
        if not ref_rules:
            missing.append(f"历史契约 `{cid}` 缺少断言 `{ref}` 的已保存判据定义（请重新绑定）")
            continue
        if any(r.get("unpersistable_reason") for r in ref_rules):
            missing.append(f"历史契约 `{cid}` 的断言 `{ref}` 含无法安全持久化的敏感判据，保持未验证")
            continue
        if observation is None:
            missing.append(f"缺少运行观测 observation.json，无法验证历史断言 `{ref}`")
            continue
        for r in ref_rules:
            section = r["section"]
            field = r["field"]
            if section == "implicit_truthy":
                found, value = resolve_field(observation, field)
                if not found:
                    missing.append(f"观测数据缺少字段 `{field}`")
                elif value is False or value is None:
                    failures.append(f"历史观测字段 `{field}` 为 {value!r}")
                else:
                    evidence.append(f"历史观测字段 `{field}`={value!r}")
                continue
            rule_obj = {"field": field, r["operator"]: r["expected"]}
            if r.get("label"):
                rule_obj["label"] = r["label"]
            try:
                ok, desc = _evaluate_rule(observation, rule_obj, strict_missing=(section == "require"))
            except Incomplete as exc:
                missing.append(f"历史断言 `{ref}` 证据缺失: {exc}")
                continue
            if section == "degraded_when" and ok:
                failures.append(f"命中历史降级断言: {desc}")
            elif section == "require" and not ok:
                failures.append(f"历史业务断言未通过: {desc}")
            elif section == "require" and ok:
                evidence.append(f"历史业务断言通过: {desc}")
            else:
                evidence.append(f"未命中历史降级断言: {field}")
    return evidence, failures, missing


def load_contracts_strict(path: Path) -> tuple[dict[str, dict], str | None]:
    """严格读取历史业务契约文件；不存在返回 ({}, None)，损坏或格式无效直接抛出 Incomplete。"""
    target = Path(path)
    if target.is_symlink() or (hasattr(target, "is_junction") and target.is_junction()):
        raise Incomplete(f"历史业务契约文件不允许使用软链接: {target}")
    if not target.exists():
        return {}, None
    if not target.is_file():
        raise Incomplete(f"历史业务契约路径不是常规文件: {target}")
    try:
        raw = target.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))
    except (OSError, ValueError, TypeError) as exc:
        raise Incomplete(f"历史业务契约文件损坏，无法确认历史业务约束: {exc}") from None
    contracts = data.get("contracts") if isinstance(data, dict) else None
    if not isinstance(contracts, dict):
        raise Incomplete("历史业务契约文件缺少有效的 contracts 映射")
    parsed: dict[str, dict] = {}
    for k, v in contracts.items():
        if not isinstance(v, dict) or not isinstance(v.get("title"), str) or not v["title"].strip():
            raise Incomplete(f"历史业务契约条目 {k!r} 格式无效")
        if "assertion_rules" in v:
            _validate_saved_assertion_rules(v.get("assertion_rules"), str(k))
        parsed[str(k)] = v
    return parsed, sha256(raw).hexdigest()


def load_contracts(repo: Path, *, contracts_file: Path | None = None) -> dict[str, dict]:
    path = Path(contracts_file) if contracts_file is not None else contracts_path(repo)
    data, _ = load_contracts_strict(path)
    return data


def contracts_fingerprint(repo: Path, *, contracts_file: Path | None = None) -> str | None:
    path = Path(contracts_file) if contracts_file is not None else contracts_path(repo)
    _, digest = load_contracts_strict(path)
    return digest


_UNSET = object()


def record_contracts(
    repo: Path,
    task: dict,
    result: dict,
    accepted_at: str,
    *,
    expected_pre_fingerprint=_UNSET,
) -> list[str]:
    """将本次已验收通过且绑定真实证据的结构化验收条件沉淀为项目活契约（拒绝未授权覆盖同名不同业务）。"""
    acc = result.get("acceptance")
    if not isinstance(acc, dict) or not acc.get("has_structured"):
        return []
    criteria = {item["id"]: item for item in validate_acceptance(task.get("acceptance", []))}
    passed_ids = {
        row["id"] for row in acc.get("items", ())
        if isinstance(row, dict) and row.get("structured") and row.get("status") == "PASS"
    }
    to_store: dict[str, dict] = {}
    superseded_map: dict[str, tuple[str, str]] = {}
    for cid in sorted(passed_ids):
        item = criteria.get(cid)
        if not item or not (item["tests"] or item["assertions"] or item["files"]):
            continue
        assertion_rules, _ = _resolve_assertion_rules(task, item["assertions"])
        rec = {
            "id": cid,
            "title": item["title"],
            "tests": list(item["tests"]),
            "assertions": list(item["assertions"]),
            "files": list(item["files"]),
            "source_requirement": str(task.get("requirement") or ""),
            "accepted_run": str(result.get("id") or ""),
            "accepted_at": str(accepted_at),
        }
        if item["assertions"]:
            rec["assertion_rules"] = assertion_rules
        if item.get("change_reason"):
            rec["change_reason"] = item["change_reason"]
        to_store[cid] = rec
        for old_id in item.get("supersedes") or ():
            superseded_map[old_id] = (cid, item["change_reason"])
    if not to_store:
        return []
    path = contracts_path(repo)
    if path.is_symlink():
        raise Incomplete("历史业务契约文件不允许使用软链接")
    existing, cur_fp = load_contracts_strict(path)
    if expected_pre_fingerprint is not _UNSET and cur_fp != expected_pre_fingerprint:
        raise ValueError("历史业务契约在写入前发生变化（疑似并发修改），已拒绝写入，请重新执行检查")
    for cid, new_rec in to_store.items():
        if cid in existing and not _same_contract_semantics(existing[cid], new_rec):
            item = criteria[cid]
            if not (item.get("authorized_change") and item.get("change_reason")):
                raise ValueError(
                    f"未授权覆盖历史业务契约 {cid}（原要求：{existing[cid]['title']}；新要求：{new_rec['title']}）"
                )
            new_rec["previous_title"] = existing[cid]["title"]
            if existing[cid].get("assertion_rules"):
                new_rec["previous_assertion_rules"] = existing[cid]["assertion_rules"]
    for old_id, (new_id, _reason) in superseded_map.items():
        if old_id in existing and old_id not in to_store:
            existing.pop(old_id, None)
            to_store[new_id].setdefault("superseded_ids", []).append(old_id)
    existing.update(to_store)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "contracts": dict(sorted(existing.items()))}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(path)
    return sorted(to_store)


def _test_ref_in_snapshot(ref: str, snapshot_files: dict[str, str]) -> bool:
    """判断测试用例引用所属的测试模块/文件是否存在于本次快照中。"""
    norm_ref = ref.strip().replace("\\", "/")
    if not norm_ref:
        return False
    snap_keys = set(snapshot_files.keys())
    snap_stems = {Path(k).stem for k in snap_keys}
    if "::" in norm_ref:
        head = norm_ref.split("::", 1)[0].strip()
        if head in snap_keys or head.lstrip("./") in snap_keys or Path(head).stem in snap_stems:
            return True
    if "." in norm_ref:
        parts = [p for p in norm_ref.split(".") if p]
        for idx in range(1, len(parts) + 1):
            if "/".join(parts[:idx]) + ".py" in snap_keys:
                return True
        for part in parts:
            if (part.startswith("test_") or part.endswith("_test")) and part in snap_stems:
                return True
    return False


def evaluate_contracts(
    repo: Path,
    task: dict,
    result: dict,
    out: Path,
    *,
    contracts_file: Path | None = None,
) -> dict | None:
    """对照项目已沉淀的历史业务契约检查本次改动是否造成回归、未验证或未授权同名冲突。"""
    source_path = contracts_file
    if source_path is None and isinstance(task.get("contracts_source"), str) and task["contracts_source"].strip():
        source_path = Path(task["contracts_source"])
    saved = load_contracts(repo, contracts_file=source_path)
    if not saved:
        return None
    current_items = validate_acceptance(task.get("acceptance", []))
    current_map = {item["id"]: item for item in current_items if item.get("structured")}
    superseded_by: dict[str, tuple[str, str]] = {}
    for item in current_items:
        for old_id in item.get("supersedes") or ():
            superseded_by[old_id] = (item["id"], item.get("change_reason", ""))

    outcomes, test_source = _collect_test_outcomes(Path(out), result)
    observation = _load_observation(Path(out))
    snapshot_files = result.get("files") if isinstance(result.get("files"), dict) else {}
    repo_root = Path(repo)

    task_assertion_keys: set[str] = set()
    if isinstance(task.get("assertions"), dict):
        try:
            validated_task_spec = validate_assertions(task["assertions"])
        except Incomplete:
            validated_task_spec = {"require": [], "degraded_when": []}
        for kind in ("require", "degraded_when"):
            for rule in validated_task_spec[kind]:
                task_assertion_keys.add(rule["field"])
                if rule.get("label"):
                    task_assertion_keys.add(rule["label"])

    evaluated: list[dict] = []
    for cid in sorted(saved):
        item = saved[cid]
        if cid in current_map:
            cur = current_map[cid]
            cur_rules, _ = _resolve_assertion_rules(task, cur["assertions"])
            cur_with_rules = dict(cur)
            if cur["assertions"]:
                cur_with_rules["assertion_rules"] = cur_rules
            if _same_contract_semantics(item, cur_with_rules):
                continue
            if cur.get("authorized_change") and cur.get("change_reason"):
                evaluated.append({
                    "id": cid,
                    "title": item["title"],
                    "status": "AUTHORIZED_CHANGE",
                    "evidence": [f"经授权变更（原因：{cur['change_reason']}；新要求：{cur['title']}）"],
                    "failures": [],
                    "missing": [],
                    "accepted_run": item.get("accepted_run", ""),
                })
                continue
            if (item.get("assertions") or ()) and _canonical_predicate_set(item) is None:
                evaluated.append({
                    "id": cid,
                    "title": item["title"],
                    "status": "UNVERIFIED",
                    "evidence": [],
                    "failures": [],
                    "missing": [
                        f"旧版历史契约 `{cid}` 缺少已保存的断言判据定义，无法确认当前规则是否等价；请核对原判据后使用 authorized_change 与 change_reason 重新绑定"
                    ],
                    "accepted_run": item.get("accepted_run", ""),
                })
                continue
            evaluated.append({
                "id": cid,
                "title": item["title"],
                "status": "CONFLICT",
                "evidence": [],
                "failures": [
                    f"未授权复用历史契约编号 `{cid}` 表示不同业务或变更了断言判据（原要求：{item['title']}；当前：{cur['title']}）"
                ],
                "missing": [],
                "accepted_run": item.get("accepted_run", ""),
            })
            continue
        if cid in superseded_by:
            new_id, reason = superseded_by[cid]
            evaluated.append({
                "id": cid,
                "title": item["title"],
                "status": "AUTHORIZED_CHANGE",
                "evidence": [f"经授权由 `{new_id}` 替代（原因：{reason}）"],
                "failures": [],
                "missing": [],
                "accepted_run": item.get("accepted_run", ""),
            })
            continue

        # 先计算该历史契约是否属于本次检查范围，再完整核对所有必需证据（禁止单份证据替代另一份）
        file_refs = list(item.get("files") or ())
        file_in_scope = any(
            rel in snapshot_files or not (repo_root / relative(rel)).is_file()
            for rel in file_refs
        )
        test_refs = list(item.get("tests") or ())
        test_matches: list[tuple[str, str | None, str | None]] = [
            (ref, *_match_test_ref(ref, outcomes)) for ref in test_refs
        ]
        tests_in_scope = any(
            matched is not None or _test_ref_in_snapshot(ref, snapshot_files)
            for ref, matched, _ in test_matches
        )
        assertion_refs = list(item.get("assertions") or ())
        obs_in_scope = False
        if observation is not None and assertion_refs:
            candidate_fields: set[str] = set()
            candidate_keys: set[str] = set(assertion_refs)
            for r in item.get("assertion_rules") or ():
                if isinstance(r, dict):
                    if isinstance(r.get("field"), str) and r["field"].strip():
                        candidate_fields.add(r["field"])
                        candidate_keys.add(r["field"])
                    if isinstance(r.get("label"), str) and r["label"].strip():
                        candidate_keys.add(r["label"])
            for ref in assertion_refs:
                if ref and all(seg for seg in ref.split(".")):
                    candidate_fields.add(ref)
            obs_has_field = False
            for fpath in candidate_fields:
                try:
                    found, _ = resolve_field(observation, fpath)
                except Incomplete:
                    found = False
                if found:
                    obs_has_field = True
                    break
            obs_in_scope = obs_has_field or bool(candidate_keys & task_assertion_keys)

        in_scope = file_in_scope or tests_in_scope or obs_in_scope
        if not in_scope:
            evaluated.append({
                "id": item["id"],
                "title": item["title"],
                "status": "OUT_OF_SCOPE",
                "evidence": ["契约关联文件、测试与观测字段均不在本次检查范围内"],
                "failures": [],
                "missing": [],
                "accepted_run": item.get("accepted_run", ""),
            })
            continue

        evidence: list[str] = []
        failures: list[str] = []
        missing: list[str] = []

        for rel in file_refs:
            if rel in snapshot_files:
                evidence.append(f"快照含文件 `{rel}`")
            elif not (repo_root / relative(rel)).is_file():
                failures.append(f"历史契约必需文件已缺失 `{rel}`")
            else:
                missing.append(f"历史契约必需文件未纳入本次快照 `{rel}`")

        for ref, matched_name, st in test_matches:
            if matched_name is None:
                if st and st.startswith("ambiguous:"):
                    missing.append(f"历史契约测试匹配存在歧义 `{ref}`（{st}）")
                else:
                    missing.append(f"范围内历史契约测试未运行 `{ref}`")
                continue
            if st == "PASS":
                evidence.append(f"{test_source}通过 `{matched_name}`")
            elif st == "SKIPPED":
                missing.append(f"历史契约测试被跳过 `{matched_name}`")
            else:
                failures.append(f"历史契约测试失败 `{matched_name}`")

        if assertion_refs:
            a_ev, a_fail, a_miss = _check_saved_assertion_rules(item, observation)
            evidence.extend(a_ev)
            failures.extend(a_fail)
            missing.extend(a_miss)
        elif not test_refs:
            missing.append("历史契约仅检查文件存在，缺少测试或运行断言证据")

        if failures:
            status = "FAILED"
        elif missing:
            status = "UNVERIFIED"
        else:
            status = "PASS"

        evaluated.append({
            "id": item["id"],
            "title": item["title"],
            "status": status,
            "evidence": evidence,
            "failures": failures,
            "missing": missing,
            "accepted_run": item.get("accepted_run", ""),
        })

    if not evaluated:
        return None
    conflicts = sum(1 for r in evaluated if r["status"] == "CONFLICT")
    return {
        "total": len(evaluated),
        "passed": sum(1 for r in evaluated if r["status"] == "PASS"),
        "failed": sum(1 for r in evaluated if r["status"] in {"FAILED", "CONFLICT"}),
        "conflicts": conflicts,
        "authorized_changes": sum(1 for r in evaluated if r["status"] == "AUTHORIZED_CHANGE"),
        "unverified": sum(1 for r in evaluated if r["status"] == "UNVERIFIED"),
        "out_of_scope": sum(1 for r in evaluated if r["status"] == "OUT_OF_SCOPE"),
        "items": evaluated,
    }


def format_contracts_markdown(summary: dict | None) -> str:
    """渲染历史已验收业务契约回归检查结果。"""
    if not summary or not summary.get("items"):
        return ""
    active = [row for row in summary["items"] if row["status"] != "OUT_OF_SCOPE"]
    lines = [
        "## 历史业务契约回归检查",
        "",
        (
            f"**已沉淀 {summary['total']} 项历史契约 — "
            f"✅ 保持有效 {summary['passed']} 项 · ❌ 被破坏 {summary['failed']} 项 · "
            f"⚠️ 未验证 {summary['unverified']} 项 · ⏭️ 本轮未覆盖 {summary['out_of_scope']} 项**"
        ),
    ]
    if active:
        lines.extend([
            "",
            "| 编号 | 历史业务要求 | 结果 | 依据 |",
            "|---|---|---|---|",
        ])
        for row in active:
            badge = _STATUS_LABEL.get(row["status"], row["status"])
            details = [*row.get("failures", ()), *row.get("missing", ()), *row.get("evidence", ())]
            basis = "；".join(details) if details else "—"
            lines.append(
                f"| {_escape_cell(row['id'])} | {_escape_cell(row['title'])} | {badge} | {_escape_cell(basis)} |"
            )
    if summary["failed"]:
        lines.extend([
            "",
            f"> ⚠️ 本次改动破坏了 {summary['failed']} 项此前已验收的历史业务契约，请修复后复测。",
        ])
    return "\n".join(lines) + "\n"
