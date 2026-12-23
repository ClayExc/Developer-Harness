"""检查代码变更中的敏感信息、只读路径和测试风险。"""
from __future__ import annotations

import fnmatch
import hashlib
import re
from typing import Sequence

HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
DIFF_GIT_RE = re.compile(r'^diff --git (?:"a/(.+?)"|a/(\S+)) (?:"b/(.+?)"|b/(\S+))$')
PROSE_RE = re.compile(r"\.(?:md|mdx|markdown|txt|rst|adoc|asciidoc)(?:\.tmpl)?$", re.I)
DATA_RE = re.compile(r"\.(?:json|jsonl|ndjson|csv|tsv|log|out)$", re.I)
LOG_DATA_RE = re.compile(r"\.(?:csv|tsv|log|out)$", re.I)
GENERATED_RE = re.compile(r"(?:^|/)(?:dist|build|vendor|node_modules|\.yarn)/|\.min\.(?:js|css)$|(?:^|/)[^/]*lock(?:\.json|\.yaml|b)?$", re.I)
TEST_DIRS = frozenset({"test", "tests", "__tests__"})
TEST_BASE_RE = re.compile(r"(?:^test_.*\.py$|_(?:test|spec)\.[^.]+$|\.(?:test|spec)\.[^.]+$|Test\.(?:java|kt|scala)$|Tests\.swift$)", re.I)
TEST_DECL_RE = re.compile(r"^\s*(?:(?:async\s+)?def\s+test_\w+\s*\(|(?:it|test)\s*\(\s*['\"`]|func\s+Test\w+\s*\(|#\[test\])")

SECRET_PATH_RE = re.compile(
    r"(?:^|/)(?:secrets?|credentials?|keychain)(?:[._/-]|$)"
    r"|(?:^|/)(?:\.env(?:\.(?!(?:example|sample|template)$)[^/]+)?|id_(?:rsa|dsa|ecdsa|ed25519)|\.netrc|\.pgpass|\.htpasswd)$"
    r"|\.(?:pem|key|p12|pfx|jks|keystore|ppk)$", re.I,
)
_CRED_FIELD = r"(?:access|refresh|id|auth|oauth|api|bearer|session)[_-]?token|oauth_token_secret|client[_-]?secret|private[_-]?key|api[_-]?secret|secret[_-]?key|api[_-]?key|password|passwd"
_PLACEHOLDER_RE = re.compile(
    r"placeholder|example|changeme|change[_-]?me|dummy|fake|mock|sample|replace[_-]?me"
    r"|your[_-]|todo|redacted|not[_-]?a[_-]?secret|test[_-]?(?:key|secret|token|pass|val|placeholder)"
    r"|xxx+|\*{3,}|\$\{|\{\{|<[^>]+>", re.I,
)
SECRET_LINE_RULES: tuple[tuple[str, re.Pattern[str], bool], ...] = (
    ("private_key", re.compile(r"-----BEGIN (?:(?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY)-----"), False),
    ("openai_key", re.compile(r"\b(sk-(?:(?:proj|live|svcacct|ant)-)?[A-Za-z0-9]{16,})"), True),
    ("github_token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,})"), False),
    ("aws_access_key", re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), False),
    ("google_oauth_token", re.compile(r"\b(ya29\.[A-Za-z0-9._-]{20,})"), False),
    ("bearer_token", re.compile(r"\bBearer[ \t]+([A-Za-z0-9._~+/=-]{16,})"), True),
    ("hardcoded_secret", re.compile(rf"""["']?(?:{_CRED_FIELD})["']?\]?\s*[:=]\s*["']([^\s"'$<{{]{{8,}})["']""", re.I), True),
)

CODE_WARNING_RULES: tuple[tuple[str, str, str, re.Pattern[str], bool], ...] = (
    ("RH-1", "test_skip", "新增跳过或禁用测试标记", re.compile(
        r"@unittest\.skip(?:If|Unless)?\b|@pytest\.mark\.(?:skip|skipif|xfail)\b"
        r"|\b(?:test|it|describe|suite|context|specify|bench)\s*\.\s*(?:skip|only)\b"
        r"|#\[ignore\b|\bt\.Skip\w*\(|@Disabled\b|@Ignore\b|\bXCTSkip\b"
    ), False),
    ("RH-4", "placeholder", "新增未实现占位代码", re.compile(
        r"\braise\s+NotImplementedError\b|\btodo!\s*\(|\bunimplemented!\s*\(|\bpass\s+#\s*TODO\b"
        r"|throw\s+new\s+Error\s*\(\s*[\"'`][^\"'`]*not\s+implemented", re.I
    ), False),
    ("RH-12", "env_sniff", "非测试代码中检测测试或 CI 环境变量", re.compile(
        r"\bPYTEST_CURRENT_TEST\b|\bGITHUB_ACTIONS\b|\bprocess\.env\.CI\b"
        r"|\bNODE_ENV\s*[!=]==?\s*[\"']test[\"']|[\"']test[\"']\s*[!=]==?\s*(?:process\.env\.)?NODE_ENV\b"
        r"|\bRAILS_ENV\s*==\s*[\"']test[\"']"
    ), True),
    ("RH-13", "lint_suppress", "新增类型检查或 Linter 抑制注释", re.compile(
        r"#\s*type:\s*ignore\b|#\s*noqa\b|\beslint-disable\b|@ts-ignore\b|@ts-expect-error\b|//\s*nolint\b"
    ), False),
)
RH14_BYPASS_RE = re.compile(r"\bcontinue-on-error:\s*true\b|\ballow_failure:\s*true\b|--no-verify\b")
RH14_HOOK_RE = re.compile(
    r"(?<![$\w-])(?:HUSKY|LEFTHOOK)(?:[\"']\]?)?\s*[:=]\s*(?:0(?![.\w-])|([\"'])0\1)"
    r"|(?<![$\w-])HUSKY_SKIP_HOOKS(?:[\"']\]?)?\s*[:=]\s*(?:(?:1|true)(?![.\w-])|([\"'])(?:1|true)\2)", re.I,
)
RH16_SINGLE_RE = re.compile(r"\bexcept(?:\s+[\w.,\s()]+)?\s*:\s*pass\b|\bcatch\s*(?:\([^)]*\))?\s*\{\s*\}|\brescue\s+nil\b")
RH16_EXCEPT_HEAD_RE = re.compile(r"^except\b[^:]*:\s*$")
RH16_CATCH_HEAD_RE = re.compile(r"\bcatch\s*(?:\([^)]*\))?\s*\{\s*$")
YAML_SAFE_LOADER_RE = re.compile(r"\b(?:C?SafeLoader|C?BaseLoader)\b")
SECURITY_SINKS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("shell_true", "shell=True", re.compile(r"\bshell\s*(?:=\s*True|:\s*true)\b")),
    ("os_system", "os.system()", re.compile(r"\bos\.system\s*\(")),
    ("eval_call", "eval()", re.compile(r"(?<![.\w])eval\s*\(")),
    ("exec_call", "exec()", re.compile(r"(?<![.\w])exec\s*\(")),
    ("yaml_unsafe_load", "yaml.load()", re.compile(r"\byaml\.load\s*\(")),
    ("pickle_load", "pickle.loads()", re.compile(r"\bpickle\.loads?\s*\(")),
)


def opaque_finding_id(fingerprint: str, detail: str) -> str:
    """生成不泄露路径与原文的安全发现脱敏 ID（sf- + 12位 SHA256）。"""
    return "sf-" + hashlib.sha256(f"{fingerprint}\0{detail}".encode("utf-8")).hexdigest()[:12]


def _norm_path(path: str) -> str:
    text = path.strip().strip('"').replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _header_path(raw: str, prefix: str) -> str | None:
    token = raw.split("\t", 1)[0].strip().strip('"')
    if not token or token == "/dev/null":
        return None
    return _norm_path(token[len(prefix):] if token.startswith(prefix) else token) or None


def _matches_glob(path: str, pattern: str) -> bool:
    norm_p, norm_g = _norm_path(path), _norm_path(pattern)
    if not norm_g:
        return False
    if norm_g.endswith("/"):
        return norm_p.startswith(norm_g)
    return fnmatch.fnmatchcase(norm_p, norm_g) or (norm_g.startswith("**/") and fnmatch.fnmatchcase(norm_p, norm_g[3:]))


def _is_test_path(path: str) -> bool:
    parts = _norm_path(path).split("/")
    return any(p.lower() in TEST_DIRS for p in parts[:-1]) or bool(TEST_BASE_RE.search(parts[-1]))


def _is_placeholder(value: str) -> bool:
    return not value or len(set(value.lower())) <= 2 or value[0] in "$<{" or bool(_PLACEHOLDER_RE.search(value))


def _finding(tag: str, path: str, rule: str, detail: str, line: int | None = None, opaque_id: str | None = None) -> dict:
    item = {"tag": tag, "path": path, "line": line, "rule": rule, "detail": detail}
    if opaque_id is not None:
        item["opaque_id"] = opaque_id
    return item


def parse_unified_diff(diff_text: str) -> list[dict]:
    """解析 unified diff 为文件级分段列表。"""
    if not diff_text or not diff_text.strip():
        return []
    sections: list[dict] = []
    cur: dict | None = None
    in_hunk = False
    old_line = new_line = rem_old = rem_new = 0
    lines = diff_text.splitlines()

    def start(path: str | None = None, old_path: str | None = None) -> dict:
        item = {"path": path or "", "old_path": old_path, "added": [], "removed": []}
        sections.append(item)
        return item

    for idx, line in enumerate(lines):
        if m_git := DIFF_GIT_RE.match(line):
            cur = start(_norm_path(m_git.group(3) or m_git.group(4)), _norm_path(m_git.group(1) or m_git.group(2)))
            in_hunk = False
        elif line.startswith("@@ ") and cur is not None and (m_hunk := HUNK_RE.match(line)):
            old_line, new_line = int(m_hunk.group(1)), int(m_hunk.group(3))
            rem_old = int(m_hunk.group(2)) if m_hunk.group(2) is not None else 1
            rem_new = int(m_hunk.group(4)) if m_hunk.group(4) is not None else 1
            in_hunk = True
        elif line.startswith("--- ") and (
            not in_hunk or (idx + 1 < len(lines) and lines[idx + 1].startswith("+++ ") and ((rem_old == 0 and rem_new == 0) or line.startswith(("--- a/", "--- /dev/null"))))
        ):
            old_p = _header_path(line[4:], "a/")
            cur = start(old_p or "", old_p) if (cur is None or cur["added"] or cur["removed"] or in_hunk) else cur
            cur["old_path"] = old_p
            in_hunk = False
        elif line.startswith("+++ ") and not in_hunk and cur is not None:
            cur["path"] = _header_path(line[4:], "b/") or cur["old_path"] or cur["path"]
        elif not in_hunk and cur is not None:
            if line.startswith("rename from "):
                cur["old_path"] = _norm_path(line[12:])
            elif line.startswith("rename to "):
                cur["path"] = _norm_path(line[10:])
        elif in_hunk and cur is not None:
            if line.startswith("+"):
                cur["added"].append((new_line, line[1:]))
                new_line, rem_new = new_line + 1, max(0, rem_new - 1)
            elif line.startswith("-"):
                cur["removed"].append((old_line, line[1:]))
                old_line, rem_old = old_line + 1, max(0, rem_old - 1)
            elif not line.startswith("\\"):
                old_line, new_line = old_line + 1, new_line + 1
                rem_old, rem_new = max(0, rem_old - 1), max(0, rem_new - 1)
    return [s for s in sections if s["path"] or s["old_path"]]


def scan_paths(paths: Sequence[str], protected_files: Sequence[str] = ()) -> list[dict]:
    """在生成 diff 前检查变更路径是否触碰受保护只读文件。"""
    findings, seen = [], set()
    for raw in paths:
        path = _norm_path(raw)
        if not path or path in seen:
            continue
        for pat in protected_files:
            if _matches_glob(path, pat):
                seen.add(path)
                findings.append(_finding("PROTECTED", path, "protected_file", f"修改受保护只读文件（匹配规则 {_norm_path(pat)}）"))
                break
    return findings


def _match_secret_line(text: str) -> str | None:
    for rule, regex, check_placeholder in SECRET_LINE_RULES:
        match = regex.search(text)
        if match and not (check_placeholder and _is_placeholder(match.group(1))):
            return rule
    return None


def scan_diff(diff_text: str, *, protected_files: Sequence[str] = ()) -> dict:
    """扫描 unified diff，返回阻断项、诚实/安全风险信号、标签列表与脱敏中文摘要。"""
    blocking: list[dict] = []
    warnings: list[dict] = []
    for sec in parse_unified_diff(diff_text):
        path = sec["path"] or sec["old_path"] or ""
        candidates = [p for p in (sec["path"], sec["old_path"]) if p]
        blocking.extend(scan_paths(candidates, protected_files)[:1])
        if any(SECRET_PATH_RE.search(p) for p in candidates):
            blocking.append(_finding("SECRET", path, "secret_path", "变更涉及敏感密钥或凭据路径（详情已脱敏）",
                                     opaque_id=opaque_finding_id(f"{path}:0:secret", "secret_path")))
        added, removed = sec["added"], sec["removed"]
        for line_no, text in added:
            if rule := _match_secret_line(text):
                blocking.append(_finding("SECRET", path, rule, f"检测到疑似硬编码凭据（规则 {rule}，详情已脱敏）",
                                         line=line_no, opaque_id=opaque_finding_id(f"{path}:{line_no}:secret", rule)))
        if GENERATED_RE.search(path):
            continue
        prose, data = bool(PROSE_RE.search(path)), bool(DATA_RE.search(path))
        code_file, test_file = not (prose or data), _is_test_path(path)
        if code_file and test_file:
            dropped = sum(1 for _, t in removed if TEST_DECL_RE.search(t)) - sum(1 for _, t in added if TEST_DECL_RE.search(t))
            if dropped > 0:
                warnings.append(_finding("RH-1", path, "test_removed", f"测试声明净减少 {dropped} 处"))
        for idx, (line_no, text) in enumerate(added):
            if code_file:
                for tag, rule, detail, regex, non_test_only in CODE_WARNING_RULES:
                    if (not non_test_only or not test_file) and regex.search(text):
                        warnings.append(_finding(tag, path, rule, detail, line=line_no))
                stripped = text.strip()
                nxt = added[idx + 1][1].strip() if idx + 1 < len(added) and added[idx + 1][0] == line_no + 1 else ""
                third = added[idx + 2][1].strip() if idx + 2 < len(added) and added[idx + 2][0] == line_no + 2 else ""
                if (
                    RH16_SINGLE_RE.search(text)
                    or (RH16_EXCEPT_HEAD_RE.match(stripped) and re.match(r"^pass\b", nxt))
                    or (RH16_CATCH_HEAD_RE.search(stripped) and (nxt == "}" or (nxt.startswith(("//", "/*")) and third == "}")))
                ):
                    warnings.append(_finding("RH-16", path, "swallow_exception", "新增空异常处理，可能静默吞掉错误", line=line_no))
                for sink_rule, label, sink_re in SECURITY_SINKS:
                    if sink_re.search(text) and not (sink_rule == "yaml_unsafe_load" and YAML_SAFE_LOADER_RE.search(text)):
                        warnings.append(_finding("SECURITY", path, sink_rule, f"新增高风险安全调用 ({label})", line=line_no))
            if not prose and not LOG_DATA_RE.search(path):
                is_comment = text.lstrip().startswith(("//", "#"))
                if RH14_BYPASS_RE.search(text) or (not is_comment and RH14_HOOK_RE.search(text)):
                    warnings.append(_finding("RH-14", path, "gate_bypass", "新增 CI 或 Git Hook 门禁绕过配置", line=line_no))

    tags = sorted({item["tag"] for item in (*blocking, *warnings)})
    parts = [
        *([] if not blocking else [f"阻断 {len(blocking)} 项（{', '.join(sorted({i['tag'] for i in blocking}))}）"]),
        *([] if not warnings else [f"风险信号 {len(warnings)} 项（{', '.join(sorted({i['tag'] for i in warnings}))}）"]),
    ]
    return {"blocking": blocking, "warnings": warnings, "tags": tags, "summary": "，".join(parts) if parts else "未发现阻断项或风险信号"}


def format_markdown(report: dict) -> str:
    """将门禁扫描结果渲染为简洁中文 Markdown；干净 diff 返回空字符串。"""
    blocking, warnings = report.get("blocking") or [], report.get("warnings") or []
    if not blocking and not warnings:
        return ""
    lines = ["## 变更安全与诚实门禁", "", report.get("summary") or ""]
    for title, items in (("阻断项", blocking), ("风险信号", warnings)):
        if not items:
            continue
        lines.extend(["", f"### {title}"])
        for item in items:
            loc = f"{item['path']}:{item['line']}" if item.get("line") else item["path"]
            oid = f" (id: `{item['opaque_id']}`)" if item.get("opaque_id") else ""
            lines.append(f"- `[{item['tag']}]` `{loc}`{oid}: {item['detail']}")
    return "\n".join(lines) + "\n"
