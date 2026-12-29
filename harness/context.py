"""确定性静态 AST 依赖分析与按角色装配上下文引擎（零外部依赖）。"""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re

from .source import relative

_STOP_WORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "are", "was", "were",
    "has", "have", "had", "not", "but", "can", "will", "should", "must", "use", "using",
    "used", "add", "fix", "update", "change", "changes", "make", "code", "file", "files",
    "test", "tests", "only", "all", "new", "when", "then", "than", "also", "more", "some",
    "any", "each", "other", "such", "ensure", "support", "check", "checks", "run", "runs", "py",
})
_CN_SPLIT_RE = re.compile(r"[的了和与在对把为中将并及或到从请]|进行|实现|添加|新增|修改|修复|优化|支持|问题|功能|代码|文件|测试")
_CAMEL_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\d|\b)|\d+")
_CONSTRAINT_FILES = ("AGENTS.md", "产品守则.md")


def _norm(path: str) -> str:
    text = str(path).strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _is_test_path(path: str) -> bool:
    p = Path(_norm(path))
    return (
        "tests" in p.parts
        or "__tests__" in p.parts
        or p.name.startswith("test_")
        or p.stem.endswith("_test")
        or ".test." in p.name
        or ".spec." in p.name
    )


def _stem(path: str) -> str:
    p = Path(_norm(path))
    if p.stem in {"__init__", "index", "mod"} and p.parent.name:
        return p.parent.name
    stem = p.stem
    for suffix in (".test", ".spec", "_test"):
        if stem.endswith(suffix) and len(stem) > len(suffix):
            return stem[: -len(suffix)]
    if stem.startswith("test_") and len(stem) > 5:
        return stem[5:]
    return stem


def _safe_repo_file(repo: Path, rel_path: str, base: Path | None = None) -> Path | None:
    norm = _norm(rel_path)
    if not norm:
        return None
    try:
        rel = relative(norm)
        if ".git" in rel.parts or rel.name == ".env" or (
            rel.name.startswith(".env.") and rel.name not in {".env.example", ".env.sample", ".env.template"}
        ):
            return None
        target = repo / rel
        if target.is_symlink() or (hasattr(target, "is_junction") and target.is_junction()):
            return None
        resolved = target.resolve()
        return resolved if resolved.is_relative_to(base or repo.resolve()) and resolved.is_file() else None
    except Exception:
        return None


def _read_json_safe(path: Path) -> dict | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _module_lookup(py_files: list[str]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for rel in py_files:
        parts = Path(rel).with_suffix("").parts
        if not parts:
            continue
        is_init = parts[-1] == "__init__"
        dotted = ".".join(parts[:-1] if is_init else parts)
        if dotted:
            lookup[dotted] = rel
        if is_init:
            lookup.setdefault(".".join(parts), rel)
        if parts[0] == "src" and len(parts) > 1:
            stripped = parts[1:-1] if is_init else parts[1:]
            if stripped:
                lookup.setdefault(".".join(stripped), rel)
    return lookup


def _resolve_dotted(name: str, lookup: dict[str, str]) -> str | None:
    parts = [p for p in name.split(".") if p]
    return next((lookup[".".join(parts[:i])] for i in range(len(parts), 0, -1) if ".".join(parts[:i]) in lookup), None)


def _resolve_imports(rel: str, tree: ast.AST, lookup: dict[str, str]) -> set[str]:
    pkg_parts, deps = Path(rel).parts[:-1], set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (hit := _resolve_dotted(alias.name, lookup)) and hit != rel:
                    deps.add(hit)
        elif isinstance(node, ast.ImportFrom):
            level = node.level or 0
            if level > 0:
                if level - 1 > len(pkg_parts):
                    continue
                base = pkg_parts[: len(pkg_parts) - (level - 1)]
                prefix_parts = (*base, *node.module.split(".")) if node.module else base
            else:
                prefix_parts = tuple(node.module.split(".")) if node.module else ()
            prefix = ".".join(p for p in prefix_parts if p)
            for alias in node.names:
                cand = f"{prefix}.{alias.name}" if prefix else alias.name
                hit = lookup.get(cand) if alias.name != "*" else None
                if not hit and prefix:
                    hit = _resolve_dotted(prefix, lookup)
                if hit and hit != rel:
                    deps.add(hit)
    return deps


def build_python_graph(repo: Path, files: list[str] | set[str]) -> dict:
    """构建仓库内 Python 文件的静态 AST 导入图、反向调用方与顶层符号表。"""
    repo_path, repo_base = Path(repo), Path(repo).resolve()
    py_files = sorted({_norm(f) for f in files if _norm(f).endswith(".py")})
    lookup = _module_lookup(py_files)
    imports: dict[str, list[str]] = {f: [] for f in py_files}
    callers: dict[str, set[str]] = {f: set() for f in py_files}
    symbols: dict[str, list[str]] = {f: [] for f in py_files}
    for rel in py_files:
        target = _safe_repo_file(repo_path, rel, repo_base)
        if not target:
            continue
        try:
            tree = ast.parse(target.read_text(encoding="utf-8-sig"), filename=rel)
        except (SyntaxError, OSError, UnicodeDecodeError, ValueError):
            continue
        deps = sorted(_resolve_imports(rel, tree, lookup))
        imports[rel] = deps
        for dep in deps:
            callers.setdefault(dep, set()).add(rel)
        syms = {
            n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        }
        for n in tree.body:
            if isinstance(n, ast.Assign):
                for tgt in n.targets:
                    if isinstance(tgt, ast.Name) and not tgt.id.startswith("_"):
                        syms.add(tgt.id)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name) and not n.target.id.startswith("_"):
                syms.add(n.target.id)
        symbols[rel] = sorted(syms)
    return {"imports": imports, "callers": {f: sorted(callers[f]) for f in py_files}, "symbols": symbols}


_JS_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
_JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]"""
    r"""|require\(\s*['"]([^'"]+)['"]\s*\)"""
    r"""|import\(\s*['"]([^'"]+)['"]\s*\)"""
)
_JS_SYMBOL_RE = re.compile(
    r"^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|class|const|let|type|interface)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
    re.M,
)
_GO_IMPORT_SINGLE_RE = re.compile(r'^\s*import\s+(?:[A-Za-z_.\w]+\s+)?"([^"]+)"', re.M)
_GO_IMPORT_BLOCK_RE = re.compile(r"^\s*import\s*\((.*?)\)", re.M | re.S)
_GO_STRING_RE = re.compile(r'"([^"]+)"')
_GO_SYMBOL_RE = re.compile(
    r"^\s*(?:func\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)|type\s+([A-Za-z_][A-Za-z0-9_]*)\s+(?:struct|interface))",
    re.M,
)
_RUST_MOD_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?mod\s+([A-Za-z_][A-Za-z0-9_]*)\s*;", re.M)
_RUST_USE_RE = re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?use\s+((?:crate|super|self)(?:::[A-Za-z_][A-Za-z0-9_]*)+)", re.M)
_RUST_SYMBOL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:fn|struct|enum|trait)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.M,
)


def _resolve_js_spec(rel: str, spec: str, file_set: set[str]) -> str | None:
    if not spec.startswith("."):
        return None
    base_dir = Path(rel).parent
    raw = (base_dir / spec).as_posix()
    # Normalize ../ and ./ deterministically without touching disk
    parts: list[str] = []
    for part in raw.split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if parts:
                parts.pop()
            else:
                return None
        else:
            parts.append(part)
    norm = "/".join(parts)
    if not norm:
        return None
    if norm in file_set:
        return norm
    # Strip .js/.mjs/.cjs extension (TypeScript ESM often imports ./foo.js for foo.ts)
    stem = norm
    for ext in (".js", ".jsx", ".mjs", ".cjs"):
        if norm.endswith(ext):
            stem = norm[: -len(ext)]
            break
    for ext in _JS_EXTS:
        if f"{stem}{ext}" in file_set:
            return f"{stem}{ext}"
    for ext in _JS_EXTS:
        if f"{norm}/index{ext}" in file_set:
            return f"{norm}/index{ext}"
    return None


def _extend_js_graph(repo_path: Path, repo_base: Path, file_list: list[str], imports: dict, callers: dict, symbols: dict) -> None:
    js_files = [f for f in file_list if Path(f).suffix.lower() in _JS_EXTS]
    if not js_files:
        return
    file_set = set(js_files)
    for rel in js_files:
        imports.setdefault(rel, [])
        callers.setdefault(rel, set())
        symbols.setdefault(rel, [])
        target = _safe_repo_file(repo_path, rel, repo_base)
        if not target:
            continue
        try:
            text = target.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        deps: set[str] = set()
        for m in _JS_IMPORT_RE.finditer(text):
            spec = m.group(1) or m.group(2) or m.group(3)
            if spec and (hit := _resolve_js_spec(rel, spec, file_set)) and hit != rel:
                deps.add(hit)
        imports[rel] = sorted(deps)
        for dep in deps:
            callers.setdefault(dep, set()).add(rel)
        symbols[rel] = sorted({m.group(1) for m in _JS_SYMBOL_RE.finditer(text)})


def _extend_go_graph(repo_path: Path, repo_base: Path, file_list: list[str], imports: dict, callers: dict, symbols: dict) -> None:
    go_files = [f for f in file_list if f.endswith(".go")]
    if not go_files:
        return
    dir_sources: dict[str, list[str]] = {}
    for rel in go_files:
        imports.setdefault(rel, [])
        callers.setdefault(rel, set())
        symbols.setdefault(rel, [])
        if not rel.endswith("_test.go"):
            dir_sources.setdefault(Path(rel).parent.as_posix(), []).append(rel)
    for rel in go_files:
        target = _safe_repo_file(repo_path, rel, repo_base)
        if not target:
            continue
        try:
            text = target.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        deps: set[str] = set()
        pkg_dir = Path(rel).parent.as_posix()
        # Same-package tests depend on sibling source files in the same Go package
        if rel.endswith("_test.go"):
            for sib in dir_sources.get(pkg_dir, ()):
                if sib != rel:
                    deps.add(sib)
        raw_imports = [m.group(1) for m in _GO_IMPORT_SINGLE_RE.finditer(text)]
        for block in _GO_IMPORT_BLOCK_RE.finditer(text):
            raw_imports.extend(m.group(1) for m in _GO_STRING_RE.finditer(block.group(1)))
        for imp in raw_imports:
            imp_norm = imp.strip("/")
            for d, srcs in dir_sources.items():
                if d in {"", "."}:
                    continue
                if imp_norm == d or imp_norm.endswith("/" + d):
                    for s in srcs:
                        if s != rel:
                            deps.add(s)
        imports[rel] = sorted(deps)
        for dep in deps:
            callers.setdefault(dep, set()).add(rel)
        syms = set()
        for m in _GO_SYMBOL_RE.finditer(text):
            name = m.group(1) or m.group(2)
            if name:
                syms.add(name)
        symbols[rel] = sorted(syms)


def _extend_rust_graph(repo_path: Path, repo_base: Path, file_list: list[str], imports: dict, callers: dict, symbols: dict) -> None:
    rs_files = [f for f in file_list if f.endswith(".rs")]
    if not rs_files:
        return
    file_set = set(rs_files)
    # Build crate::a::b lookup for src/...
    crate_lookup: dict[str, str] = {}
    for rel in rs_files:
        p = Path(rel).with_suffix("")
        parts = p.parts
        if parts and parts[0] == "src":
            parts = parts[1:]
        if parts and parts[-1] == "mod":
            parts = parts[:-1]
        if parts:
            crate_lookup["::".join(parts)] = rel
    for rel in rs_files:
        imports.setdefault(rel, [])
        callers.setdefault(rel, set())
        symbols.setdefault(rel, [])
        target = _safe_repo_file(repo_path, rel, repo_base)
        if not target:
            continue
        try:
            text = target.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        deps: set[str] = set()
        parent = Path(rel).parent
        for m in _RUST_MOD_RE.finditer(text):
            mod = m.group(1)
            for cand in (f"{parent.as_posix()}/{mod}.rs", f"{parent.as_posix()}/{mod}/mod.rs"):
                norm_c = _norm(cand)
                if norm_c in file_set and norm_c != rel:
                    deps.add(norm_c)
        for m in _RUST_USE_RE.finditer(text):
            segs = m.group(1).split("::")
            if segs[0] == "crate":
                rest = segs[1:]
                for i in range(len(rest), 0, -1):
                    key = "::".join(rest[:i])
                    if key in crate_lookup and crate_lookup[key] != rel:
                        deps.add(crate_lookup[key])
                        break
            elif segs[0] == "super" and len(segs) >= 2:
                cand_mod = segs[1]
                for base_dir in (parent, parent.parent):
                    for cand in (f"{base_dir.as_posix()}/{cand_mod}.rs", f"{base_dir.as_posix()}/{cand_mod}/mod.rs"):
                        norm_c = _norm(cand)
                        if norm_c in file_set and norm_c != rel:
                            deps.add(norm_c)
        imports[rel] = sorted(deps)
        for dep in deps:
            callers.setdefault(dep, set()).add(rel)
        symbols[rel] = sorted({m.group(1) for m in _RUST_SYMBOL_RE.finditer(text)})


def build_code_graph(repo: Path, files: list[str] | set[str]) -> dict:
    """构建跨语言（Python AST + TS/JS + Go + Rust 轻量静态解析）依赖图、调用方与符号表。"""
    repo_path, repo_base = Path(repo), Path(repo).resolve()
    file_list = sorted({_norm(f) for f in files if _norm(f)})
    py_graph = build_python_graph(repo_path, file_list)
    imports: dict[str, list[str]] = {k: list(v) for k, v in py_graph["imports"].items()}
    callers: dict[str, set[str]] = {k: set(v) for k, v in py_graph["callers"].items()}
    symbols: dict[str, list[str]] = {k: list(v) for k, v in py_graph["symbols"].items()}
    _extend_js_graph(repo_path, repo_base, file_list, imports, callers, symbols)
    _extend_go_graph(repo_path, repo_base, file_list, imports, callers, symbols)
    _extend_rust_graph(repo_path, repo_base, file_list, imports, callers, symbols)
    all_keys = sorted(imports.keys() | callers.keys() | symbols.keys())
    return {
        "imports": {k: imports.get(k, []) for k in all_keys},
        "callers": {k: sorted(callers.get(k, set())) for k in all_keys},
        "symbols": {k: symbols.get(k, []) for k in all_keys},
    }


def discover_related_tests(files: list[str] | set[str], target_files: list[str], graph: dict) -> list[str]:
    """通过静态反向依赖与跨语言命名约定发现目标文件的关联测试。"""
    test_files = sorted({_norm(f) for f in files if _norm(f) and _is_test_path(f)})
    test_set = set(test_files)
    targets = [_norm(t) for t in target_files if _norm(t)]
    target_set, callers_graph, found = set(targets), graph.get("callers") or {}, set()
    for target in targets:
        for caller in callers_graph.get(target, ()):
            norm_c = _norm(caller)
            if norm_c in test_set and norm_c not in target_set:
                found.add(norm_c)
    stems = {_stem(t) for t in targets if _stem(t)}
    for tf in test_files:
        if tf not in target_set and (
            _stem(tf) in stems
            or any(Path(tf).stem in {f"test_{s}", f"{s}_test", f"{s}.test", f"{s}.spec"} for s in stems)
        ):
            found.add(tf)
    return sorted(found)


def discover_history(base_dir: Path | None, plan_dir: Path | None, target_files: list[str]) -> dict:
    """提取最近一次非 PASS 运行摘要与 plan_dir 中未关闭的审查阻塞项。"""
    targets = {_norm(f) for f in target_files if _norm(f)}
    recent_failure: dict | None = None
    if base_dir is not None and Path(base_dir).is_dir():
        for result_path in sorted(Path(base_dir).glob("*/result.json"), reverse=True):
            data = _read_json_safe(result_path)
            if not data or not data.get("status") or data["status"] == "PASS":
                continue
            raw_files = data.get("files")
            known = {_norm(k) for k in raw_files} if isinstance(raw_files, (dict, list)) else set()
            recent_failure = {
                "run_id": str(data.get("id") or result_path.parent.name),
                "status": str(data["status"]),
                "detail": " ".join(str(data.get("detail") or "").split())[:300],
                "overlap_files": sorted(targets & known),
            }
            break
    open_blockers: list[dict] = []
    if plan_dir is not None and (ledger := _read_json_safe(Path(plan_dir) / "reviews.json")):
        raw_open = ledger.get("open")
        pairs = sorted(raw_open.items()) if isinstance(raw_open, dict) else [
            (item.get("id", ""), item) for item in (raw_open if isinstance(raw_open, list) else []) if isinstance(item, dict)
        ]
        for key, item in pairs:
            if isinstance(item, dict):
                open_blockers.append({
                    "id": str(key), "role": str(item.get("role") or ""),
                    "reason": " ".join(str(item.get("reason") or "").split())[:300],
                })
    return {"recent_failure": recent_failure, "open_blockers": open_blockers}


def _ident_parts(token: str) -> set[str]:
    out = {token.lower()}
    for part in token.split("_"):
        if part:
            out.add(part.lower())
            out.update(sub.lower() for sub in _CAMEL_RE.findall(part))
    return out


def extract_keywords(requirement: str) -> set[str]:
    """从需求文本提取英文标识符、snake/camel 子词、文件主干与中文词段。"""
    if not requirement:
        return set()
    tokens: set[str] = set()
    for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", requirement):
        tokens.update(t for t in _ident_parts(word) if len(t) >= 3 and t not in _STOP_WORDS)
    for stem in re.findall(r"([A-Za-z0-9_-]+)\.[A-Za-z0-9]+", requirement):
        tokens.update(t for p in re.split(r"[_-]+", stem) for t in _ident_parts(p) if len(t) >= 3 and t not in _STOP_WORDS)
        if len(stem) >= 3 and stem.lower() not in _STOP_WORDS:
            tokens.add(stem.lower())
    for span in re.findall(r"[\u4e00-\u9fff]{2,}", requirement):
        tokens.update(seg for seg in _CN_SPLIT_RE.split(span) if len(seg) >= 2)
    return tokens


def _rank_files_by_requirement(requirement: str, file_list: list[str], symbols: dict[str, list[str]], limit: int) -> list[str]:
    keywords, req_low = extract_keywords(requirement), requirement.lower()
    candidates = [f for f in file_list if not _is_test_path(f)] or list(file_list)
    scored: list[tuple[int, str]] = []
    for path in candidates:
        score = (10 if (path.lower() in req_low or Path(path).name.lower() in req_low) else 0)
        score += 6 if _stem(path).lower() in keywords else 0
        path_tokens = {t for seg in re.split(r"[/._-]+", path) if seg for t in _ident_parts(seg) if len(t) >= 3}
        score += 3 * len(path_tokens & keywords)
        for sym in symbols.get(path, ()):
            score += 5 if sym.lower() in keywords else 2 * len({t for t in _ident_parts(sym) if len(t) >= 3} & keywords)
        if score > 0:
            scored.append((score, path))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [path for _, path in scored[:limit]]


def assemble_context(
    repo: Path,
    task: dict,
    files: list[str] | dict[str, str],
    *,
    role: str = "reviewer",
    changed_files: list[str] | tuple[str, ...] = (),
    base_dir: Path | None = None,
    plan_dir: Path | None = None,
    max_files: int = 12,
) -> dict:
    """基于静态 AST 依赖图与角色优先级装配精简、透明的上下文文件集。"""
    repo_path, repo_base = Path(repo), Path(repo).resolve()
    file_list = sorted({_norm(f) for f in (files.keys() if isinstance(files, dict) else files) if _norm(f)})
    graph = build_code_graph(repo_path, file_list)
    changed = list(dict.fromkeys(_norm(f) for f in changed_files if _norm(f)))
    if changed:
        core_files = [f for f in changed if not _is_test_path(f)] or list(changed)
    else:
        req = str((task or {}).get("requirement") or "")
        core_files = _rank_files_by_requirement(req, file_list, graph["symbols"], min(5, max(1, max_files)))
    core_set, dep_by, caller_of = set(core_files), {}, {}
    for core in core_files:
        for dep in graph["imports"].get(core, ()):
            if dep not in core_set and not _is_test_path(dep):
                dep_by.setdefault(dep, []).append(core)
        for caller in graph["callers"].get(core, ()):
            if caller not in core_set and not _is_test_path(caller):
                caller_of.setdefault(caller, []).append(core)
    dependencies, callers = sorted(dep_by), sorted(caller_of)
    test_targets = list(dict.fromkeys([*core_files, *callers]))
    related_tests = discover_related_tests(file_list, test_targets, graph)
    constraints = [n for n in _CONSTRAINT_FILES if _safe_repo_file(repo_path, n, repo_base) is not None]
    history = discover_history(base_dir, plan_dir, core_files)
    primary = changed or core_files
    orders = {
        "developer": [("core", core_files), ("dep", dependencies), ("caller", callers), ("test", related_tests)],
        "planner": [("core", core_files), ("dep", dependencies), ("caller", callers), ("test", related_tests)],
        "tester": [("core", core_files), ("test", related_tests), ("caller", callers), ("dep", dependencies)],
        "reviewer": [("primary", primary), ("caller", callers), ("test", related_tests), ("dep", dependencies)],
        "edge": [("primary", primary), ("caller", callers), ("test", related_tests), ("dep", dependencies)],
        "investigator": [("primary", primary), ("dep", dependencies), ("caller", callers), ("test", related_tests)],
    }
    changed_set, selected, reasons, cap = set(changed), [], {}, max(0, max_files)
    for kind, items in orders.get(role, orders["reviewer"]):
        for path in items:
            if len(selected) >= cap or path in reasons:
                continue
            selected.append(path)
            if kind in {"core", "primary"}:
                reasons[path] = "本轮变更文件" if path in changed_set else "与需求关键词/符号匹配的核心文件"
            elif kind == "dep":
                reasons[path] = f"被 {', '.join(dep_by.get(path, ())[:3])} 直接依赖"
            elif kind == "caller":
                reasons[path] = f"调用/依赖 {', '.join(caller_of.get(path, ())[:3])}（受影响调用方）"
            else:
                direct = [t for t in test_targets if path in graph["callers"].get(t, ())]
                reasons[path] = f"导入并覆盖 {', '.join(direct[:3])} 的关联测试" if direct else "按命名约定匹配的关联测试"
    return {
        "role": role, "core_files": core_files, "dependencies": dependencies, "callers": callers,
        "related_tests": related_tests, "constraints": constraints, "history": history,
        "selected": selected, "reasons": reasons,
    }


def format_context_markdown(ctx: dict) -> str:
    """将关联上下文渲染为简洁中文 Markdown；无关联信号时返回空字符串。"""
    callers, deps = ctx.get("callers") or [], ctx.get("dependencies") or []
    tests, constraints = ctx.get("related_tests") or [], ctx.get("constraints") or []
    history = ctx.get("history") or {}
    failure, blockers = history.get("recent_failure"), history.get("open_blockers") or []
    if not (callers or deps or tests or failure or blockers):
        return ""
    lines = ["## 关联上下文（依赖、调用方与测试）", ""]
    for label, items in (("受影响调用方", callers), ("直接依赖", deps), ("关联测试", tests), ("项目规范", constraints)):
        if items:
            lines.append(f"- {label}：" + "、".join(f"`{p}`" for p in items))
    if isinstance(failure, dict):
        overlap = failure.get("overlap_files") or []
        suffix = f"（重叠：{'、'.join(overlap)}）" if overlap else ""
        lines.append(f"- 最近失败：`{failure.get('run_id', '')}` [{failure.get('status', '')}] {failure.get('detail', '')}{suffix}")
    if blockers:
        lines.append("- 未关闭审查阻塞：")
        lines.extend(f"  - `[{b.get('role', '')}]` `{b.get('id', '')}`: {b.get('reason', '')}" for b in blockers)
    return "\n".join(lines) + "\n"


def load_context_excerpts(
    repo: Path, paths: list[str], *, max_total_chars: int = 8000, max_per_file: int = 2000
) -> dict[str, str]:
    """安全读取受字符预算约束的仓库文件摘录（拒绝越界路径与软链接）。"""
    repo_path, repo_base = Path(repo), Path(repo).resolve()
    remaining, per_file, excerpts = max(0, max_total_chars), max(0, max_per_file), {}
    for raw in paths:
        if remaining <= 0 or per_file <= 0:
            break
        norm = _norm(raw)
        if not norm or norm in excerpts or not (target := _safe_repo_file(repo_path, norm, repo_base)):
            continue
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        budget = min(per_file, remaining)
        marker = "\n...[truncated]"
        if len(text) > budget:
            snippet = (text[: budget - len(marker)].rstrip() + marker) if budget > len(marker) + 4 else text[:budget]
        else:
            snippet = text
        excerpts[norm] = snippet
        remaining -= len(snippet)
    return excerpts
