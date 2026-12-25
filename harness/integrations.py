# HolmesGPT (Apache-2.0). Modified by ClayExc for Developer Harness.
"""内置风险路由、测试计数解析与结构化结果适配。"""
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
import re
import runpy

ASSETS = Path(__file__).parent / "assets"


class CheckStatus(str, Enum):
    """Health check result."""

    PASS = "pass"
    FAIL = "fail"
    ERROR = "error"


@dataclass(frozen=True)
class CheckResponse:
    status: CheckStatus
    message: str
    duration: float
    rationale: str | None = None
    error: str | None = None


def response(status, detail, duration):
    if status == "PASS":
        kind = CheckStatus.PASS
    elif status in {"DEGRADED", "VERSION_MISMATCH", "MISSING_FILES"}:
        kind = CheckStatus.FAIL
    else:
        kind = CheckStatus.ERROR
    return asdict(CheckResponse(kind, detail, round(duration, 4), rationale=status,
                                error=detail if kind == CheckStatus.ERROR else None))


# Adds unittest, quiet pytest, Go, Rust, Node test runner, and tracks skipped unittest cases.
def tests_ran(tail):
    lines = tail.splitlines()
    go_executed = sum(1 for line in lines if re.match(r"^\s*--- (?:PASS|FAIL):\s+", line))
    node_pass = re.search(r"^[ℹ#]\s+pass\s+(\d+)\b", tail, re.M)
    node_fail = re.search(r"^[ℹ#]\s+fail\s+(\d+)\b", tail, re.M)
    for line in reversed(lines):
        line = line.strip()
        if re.match(r"^(No tests found|No test files found|no tests ran\b)", line):
            return 0
        if re.match(r"^(Tests:\s+.*\d+ total|Tests\s+\d+ .*\(\d+\)$)", line):
            return sum(int(n) for n in re.findall(r"(\d+) (?:passed|failed)\b", line))
        rust_match = re.match(r"^test result:\s+(?:ok|FAILED)\.\s+(\d+)\s+passed;\s+(\d+)\s+failed;", line)
        if rust_match:
            return int(rust_match[1]) + int(rust_match[2])
        if re.match(r"^(?:=+ )?(?:no tests ran|\d+ \w+).* in [\d.]+s(?: \([^)]*\))?(?: =+)?$", line):
            return sum(int(n) for n in re.findall(r"(\d+) (?:passed|failed|errors?|xfailed|xpassed)\b", line))
        if re.match(r"^\d+ examples?, \d+ failures?", line):
            pending = re.search(r"(\d+) pending", line)
            return int(line.split()[0]) - (int(pending[1]) if pending else 0)
        match = re.fullmatch(r"Ran (\d+) tests? in [\d.]+s", line)
        if match:
            skipped = re.search(r"^OK \(skipped=(\d+)", tail, re.M)
            return int(match[1]) - (int(skipped[1]) if skipped else 0)
    if node_pass or node_fail:
        return (int(node_pass[1]) if node_pass else 0) + (int(node_fail[1]) if node_fail else 0)
    if go_executed:
        return go_executed
    return None


_HIGH_RISK_GUARD_TAGS = frozenset({"SECURITY", "RH-1", "RH-14", "RH-16"})
_DOC_FILE_RE = re.compile(r"[^/\\]\.(?:md|mdx|markdown|txt|rst|adoc)$", re.IGNORECASE)
_HIGH_RISK_EN_RE = re.compile(
    r"(?<![A-Za-z])(auth|oauth|jwt|token|secret|password|payment|billing"
    r"|migration|ddl|deploy|production|release)(?![A-Za-z])",
    re.IGNORECASE,
)
_HIGH_RISK_ZH_RE = re.compile(
    r"(权限|认证|鉴权|支付|资金|退款|加密|密钥|密码|数据库迁移|发版|发布|生产)"
)


def _is_doc_file(path):
    text = str(path).strip().replace("\\", "/")
    return bool(text) and not text.endswith("/") and bool(_DOC_FILE_RE.search(text))


def _match_high_risk_keywords(requirement):
    if not requirement:
        return []
    hits = [match.group(1).lower() for match in _HIGH_RISK_EN_RE.finditer(requirement)]
    hits.extend(match.group(1) for match in _HIGH_RISK_ZH_RE.finditer(requirement))
    return list(dict.fromkeys(hits))


def _inspect_guard(guard_report):
    if not isinstance(guard_report, dict):
        return [], [], False
    blocking = list(guard_report.get("blocking") or [])
    warnings = list(guard_report.get("warnings") or [])
    raw_tags = {str(tag) for tag in (guard_report.get("tags") or []) if tag}
    blocking_tags = sorted(
        {str(item.get("tag")) for item in blocking if isinstance(item, dict) and item.get("tag")}
    )
    warning_tags = {
        str(item.get("tag")) for item in warnings if isinstance(item, dict) and item.get("tag")
    }
    high_risk_tags = sorted((warning_tags | raw_tags) & _HIGH_RISK_GUARD_TAGS)
    other_warning_tags = sorted((warning_tags | raw_tags) - set(blocking_tags) - _HIGH_RISK_GUARD_TAGS)

    strict_reasons = []
    if blocking:
        detail = f"（{', '.join(blocking_tags)}）" if blocking_tags else ""
        strict_reasons.append(f"变更门禁存在阻断项{detail}")
    if high_risk_tags:
        strict_reasons.append(f"变更门禁命中高风险信号（{', '.join(high_risk_tags)}）")
    has_findings = bool(blocking or warnings or raw_tags)
    return strict_reasons, other_warning_tags, has_findings


def route(task, router=None, *, changed_files=None, guard_report=None):
    mode = task.get("mode", "development")
    if mode not in {"review", "development", "qa"}:
        raise ValueError("mode 仅支持 review、development 或 qa")
    if router:
        policy = runpy.run_path(str(router))["resolve_lifecycle_policy"]
        kind = {"review": "inline-review", "development": "backend", "qa": "fullstack-qa"}[mode]
        resolved = policy(str(task.get("requirement", "")).lower(), kind, "FULL", ["backend"],
                          mode == "review")
        tier = resolved["depth_tier"]
        raw_reasons = resolved.get("reasons")
        reasons = [str(item) for item in raw_reasons if item] if isinstance(raw_reasons, (list, tuple)) else []
        if not reasons:
            reasons = [f"外部路由器判定为 {tier}"]
        return {"provider": "external", "tier": tier, "reasons": reasons}

    guard_strict_reasons, other_warning_tags, has_guard_findings = _inspect_guard(guard_report)
    if mode == "review":
        if guard_strict_reasons:
            return {"provider": "local", "tier": "STRICT", "reasons": guard_strict_reasons}
        return {"provider": "local", "tier": "LIGHT", "reasons": ["只读审查模式（review），走轻量路由"]}

    strict_reasons = list(guard_strict_reasons)
    if "repositories" in task and task["repositories"] is not None:
        strict_reasons.append("跨仓库协同任务（repositories），自动升级为严格路由")
    if "release" in task and task["release"] is not None:
        strict_reasons.append("包含发布核验配置（release），自动升级为严格路由")
    keywords = _match_high_risk_keywords(str(task.get("requirement") or ""))
    if keywords:
        strict_reasons.append(f"需求命中高风险领域关键词（{', '.join(keywords)}）")
    if strict_reasons:
        return {"provider": "local", "tier": "STRICT", "reasons": strict_reasons}

    if changed_files is None:
        files = []
    elif isinstance(changed_files, (str, Path)):
        files = [changed_files]
    else:
        files = list(changed_files)
    if files and all(_is_doc_file(path) for path in files) and not has_guard_findings:
        return {"provider": "local", "tier": "LIGHT", "reasons": ["仅涉及纯文档变更且门禁无风险信号，走轻量路由"]}

    reasons = ["常规验证任务（qa），未触发高风险升级条件" if mode == "qa" else "常规开发任务，未触发高风险升级条件"]
    if other_warning_tags:
        reasons.append(f"变更门禁存在非阻断提示（{', '.join(other_warning_tags)}），保持标准路由")
    return {"provider": "local", "tier": "STANDARD", "reasons": reasons}
