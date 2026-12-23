"""Register and remove host skills using a ledger of file fingerprints."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from typing import Any

from .integrations import ASSETS

BLOCK_BEGIN = "<!-- developer-harness:begin -->"
BLOCK_END = "<!-- developer-harness:end -->"
SKILL_DIR_NAME = "developer-harness"


@dataclass(frozen=True)
class HostSpec:
    name: str
    display_name: str
    binaries: tuple[str, ...]
    env_prefixes: tuple[str, ...]
    project_skill_rel: str
    global_skill_rel: str
    global_env_home: str | None = None
    global_marker_rel: str = ""
    pointer_rel: str | None = None
    pointer_kind: str = "markdown"


HOSTS: dict[str, HostSpec] = {
    "antigravity": HostSpec(
        name="antigravity",
        display_name="Antigravity",
        binaries=("agy", "antigravity"),
        env_prefixes=("ANTIGRAVITY_",),
        project_skill_rel=".agents/skills/developer-harness/SKILL.md",
        global_skill_rel=".gemini/config/skills/developer-harness/SKILL.md",
        global_marker_rel=".gemini/antigravity",
        pointer_rel="GEMINI.md",
    ),
    "codex": HostSpec(
        name="codex",
        display_name="OpenAI Codex CLI",
        binaries=("codex",),
        env_prefixes=("CODEX_",),
        project_skill_rel=".codex/skills/developer-harness/SKILL.md",
        global_skill_rel="skills/developer-harness/SKILL.md",
        global_env_home="CODEX_HOME",
        global_marker_rel=".codex",
        pointer_rel=None,  # Codex reads AGENTS.md natively
    ),
    "claude": HostSpec(
        name="claude",
        display_name="Claude Code",
        binaries=("claude",),
        env_prefixes=("CLAUDECODE", "CLAUDE_CODE_"),
        project_skill_rel=".claude/skills/developer-harness/SKILL.md",
        global_skill_rel=".claude/skills/developer-harness/SKILL.md",
        global_marker_rel=".claude",
        pointer_rel="CLAUDE.md",
        pointer_kind="claude",
    ),
    "cursor": HostSpec(
        name="cursor",
        display_name="Cursor",
        binaries=("cursor",),
        env_prefixes=("CURSOR_",),
        project_skill_rel=".cursor/skills/developer-harness/SKILL.md",
        global_skill_rel=".cursor/skills/developer-harness/SKILL.md",
        global_marker_rel=".cursor",
        pointer_rel=".cursor/rules/developer-harness.mdc",
        pointer_kind="cursor_mdc",
    ),
    "gemini": HostSpec(
        name="gemini",
        display_name="Gemini CLI",
        binaries=("gemini",),
        env_prefixes=("GEMINI_CLI",),
        project_skill_rel=".gemini/skills/developer-harness/SKILL.md",
        global_skill_rel=".gemini/skills/developer-harness/SKILL.md",
        global_marker_rel=".gemini/settings.json",
        pointer_rel="GEMINI.md",
    ),
    "opencode": HostSpec(
        name="opencode",
        display_name="OpenCode",
        binaries=("opencode",),
        env_prefixes=("OPENCODE",),
        project_skill_rel=".opencode/skills/developer-harness/SKILL.md",
        global_skill_rel=".config/opencode/skills/developer-harness/SKILL.md",
        global_marker_rel=".config/opencode",
        pointer_rel=None,  # OpenCode reads AGENTS.md natively
    ),
    "copilot": HostSpec(
        name="copilot",
        display_name="GitHub Copilot CLI",
        binaries=("copilot",),
        env_prefixes=("COPILOT_",),
        project_skill_rel=".github/skills/developer-harness/SKILL.md",
        global_skill_rel=".copilot/skills/developer-harness/SKILL.md",
        global_marker_rel=".copilot",
        pointer_rel=".github/copilot-instructions.md",
    ),
}

HOST_ORDER = tuple(HOSTS.keys())


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _skill_bytes() -> bytes:
    source = ASSETS / "SKILL.md"
    if not source.is_file():
        raise FileNotFoundError(f"内置 Skill 模板缺失: {source}")
    return source.read_bytes()


def _host_global_root(spec: HostSpec, home: Path, env: dict[str, str]) -> Path:
    if spec.global_env_home:
        override = env.get(spec.global_env_home, "").strip()
        if override:
            return Path(override).expanduser()
        return home / spec.global_marker_rel
    return home


def skill_target(host: str, scope: str, project: Path, home: Path, env: dict[str, str]) -> Path:
    spec = HOSTS[host]
    if scope == "project":
        return project / spec.project_skill_rel
    if scope == "global":
        return _host_global_root(spec, home, env) / spec.global_skill_rel
    raise ValueError(f"不支持的作用域: {scope}")


def pointer_target(host: str, scope: str, project: Path) -> Path | None:
    if scope != "project":
        return None
    rel = HOSTS[host].pointer_rel
    return (project / rel) if rel else None


def ledger_path(scope: str, project: Path, home: Path) -> Path:
    if scope == "project":
        return project / ".harness" / "hosts-ledger.json"
    if scope == "global":
        return home / ".harness" / "hosts-ledger.json"
    raise ValueError(f"不支持的作用域: {scope}")


def _read_ledger(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema_version": 1, "entries": {}}
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or not isinstance(data.get("entries"), dict):
        raise ValueError(f"宿主安装台账格式损坏: {path}")
    return data


def _write_ledger(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    tmp.replace(path)


def _pointer_block(spec: HostSpec) -> str:
    if spec.pointer_kind == "claude":
        body = "@AGENTS.md\n\n使用 Developer Harness 时请按 `.claude/skills/developer-harness/SKILL.md` 执行开发/上线/巡检核验。"
    elif spec.pointer_kind == "cursor_mdc":
        body = (
            "---\n"
            "description: Developer Harness 统一规则薄指针\n"
            "alwaysApply: true\n"
            "---\n"
            "请以根目录 `AGENTS.md` 与 `产品守则.md` 为唯一规范真源，按 `.cursor/skills/developer-harness/SKILL.md` 执行 Developer Harness 核验。"
        )
    else:
        body = (
            "请以根目录 `AGENTS.md` 与 `产品守则.md` 为唯一规范真源，"
            f"使用 Developer Harness 时遵循 `{spec.project_skill_rel}` 的开发/上线/巡检三阶段核验。"
        )
    return f"{BLOCK_BEGIN}\n{body}\n{BLOCK_END}\n"


def detect_hosts(
    *,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    which_fn=None,
) -> dict[str, dict[str, Any]]:
    """Deterministically detect installed AI Coding Agent hosts on this machine."""
    home_dir = Path(home).resolve() if home is not None else Path.home().resolve()
    environ = dict(os.environ) if env is None else dict(env)
    which = which_fn or shutil.which
    found: dict[str, dict[str, Any]] = {}
    for name in HOST_ORDER:
        spec = HOSTS[name]
        reasons: list[str] = []
        for binary in spec.binaries:
            if which(binary):
                reasons.append(f"cli:{binary}")
                break
        for prefix in spec.env_prefixes:
            if any(k.startswith(prefix) and environ.get(k, "").strip() for k in environ):
                reasons.append(f"env:{prefix}")
                break
        marker = _host_global_root(spec, home_dir, environ) if spec.global_env_home else (home_dir / spec.global_marker_rel)
        try:
            if spec.global_marker_rel and marker.exists():
                reasons.append(f"dir:{marker.name}")
        except OSError:
            pass
        found[name] = {
            "name": name,
            "display_name": spec.display_name,
            "detected": bool(reasons),
            "signals": reasons,
        }
    return found


def resolve_targets(hosts: list[str], *, detected: dict[str, dict[str, Any]]) -> list[str]:
    if not hosts:
        hosts = ["auto"]
    selected: list[str] = []
    for item in hosts:
        key = item.strip().lower()
        if key == "all":
            for name in HOST_ORDER:
                if name not in selected:
                    selected.append(name)
        elif key == "auto":
            for name in HOST_ORDER:
                if detected[name]["detected"] and name not in selected:
                    selected.append(name)
        elif key in HOSTS:
            if key not in selected:
                selected.append(key)
        else:
            valid = ", ".join(("auto", "all", *HOST_ORDER))
            raise ValueError(f"未知宿主 {item}，支持: {valid}")
    return selected


def _is_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    if hasattr(path, "is_junction"):
        try:
            return path.is_junction()
        except OSError:
            return False
    return False


def _install_file(
    target: Path,
    payload: bytes,
    entries: dict[str, Any],
    *,
    host: str,
    kind: str,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    key = str(target.resolve())
    desired_hash = _digest(payload)
    existing_entry = entries.get(key)
    if target.exists() or _is_link(target):
        if _is_link(target) or target.is_dir():
            return {"host": host, "kind": kind, "path": str(target), "action": "skipped_unowned", "reason": "目标不是普通文件"}
        current = target.read_bytes()
        current_hash = _digest(current)
        if current_hash == desired_hash:
            if not dry_run:
                entries[key] = {
                    "host": host, "kind": kind, "mode": "file",
                    "sha256": desired_hash, "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            return {"host": host, "kind": kind, "path": str(target), "action": "unchanged"}
        owned = existing_entry and existing_entry.get("mode") == "file" and existing_entry.get("sha256") == current_hash
        if not owned and not force:
            return {
                "host": host, "kind": kind, "path": str(target),
                "action": "skipped_unowned", "reason": "目标文件已存在且不由当前台账管理（可用 --force 覆盖）",
            }
        action = "updated"
    else:
        action = "installed"
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        entries[key] = {
            "host": host, "kind": kind, "mode": "file",
            "sha256": desired_hash, "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    return {"host": host, "kind": kind, "path": str(target), "action": action}


def _install_pointer(
    target: Path,
    spec: HostSpec,
    entries: dict[str, Any],
    *,
    dry_run: bool,
    force: bool,
) -> dict[str, Any]:
    block = _pointer_block(spec)
    key = str(target.resolve())
    if target.exists() or _is_link(target):
        if _is_link(target) or target.is_dir():
            return {"host": spec.name, "kind": "pointer", "path": str(target), "action": "skipped_unowned", "reason": "目标不是普通文件"}
        text = target.read_text(encoding="utf8")
        if BLOCK_BEGIN in text and BLOCK_END in text:
            start = text.index(BLOCK_BEGIN)
            end = text.index(BLOCK_END) + len(BLOCK_END)
            tail = text[end + 1:] if text[end:end + 1] == "\n" else text[end:]
            new_text = text[:start] + block + tail
            if new_text == text:
                if not dry_run:
                    entries[key] = {
                        "host": spec.name, "kind": "pointer", "mode": "block",
                        "sha256": _digest(block.encode("utf8")),
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                    }
                return {"host": spec.name, "kind": "pointer", "path": str(target), "action": "unchanged"}
            if not dry_run:
                target.write_text(new_text, encoding="utf8", newline="\n")
                entries[key] = {
                    "host": spec.name, "kind": "pointer", "mode": "block",
                    "sha256": _digest(block.encode("utf8")),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            return {"host": spec.name, "kind": "pointer", "path": str(target), "action": "updated"}
        if spec.pointer_kind == "cursor_mdc" and not force:
            return {
                "host": spec.name, "kind": "pointer", "path": str(target),
                "action": "skipped_unowned", "reason": "规则文件已存在且不含标记块（可用 --force 覆盖）",
            }
        sep = "" if (not text or text.endswith("\n\n")) else ("\n" if text.endswith("\n") else "\n\n")
        new_text = block if spec.pointer_kind == "cursor_mdc" else (text + sep + block)
        mode = "file" if spec.pointer_kind == "cursor_mdc" else "block"
        if not dry_run:
            target.write_text(new_text, encoding="utf8", newline="\n")
            entries[key] = {
                "host": spec.name, "kind": "pointer", "mode": mode,
                "sha256": _digest((new_text if mode == "file" else block).encode("utf8")),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        return {"host": spec.name, "kind": "pointer", "path": str(target), "action": "updated"}
    if not dry_run:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(block, encoding="utf8", newline="\n")
        entries[key] = {
            "host": spec.name, "kind": "pointer", "mode": "file",
            "sha256": _digest(block.encode("utf8")),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    return {"host": spec.name, "kind": "pointer", "path": str(target), "action": "installed"}


def install_hosts(
    hosts: list[str],
    *,
    scope: str = "project",
    project: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    pointer: bool = False,
    dry_run: bool = False,
    force: bool = False,
    which_fn=None,
) -> dict[str, Any]:
    """Install Developer Harness SKILL.md (and optional thin pointers) into selected AI hosts."""
    project_dir = Path(project).resolve() if project is not None else Path.cwd().resolve()
    home_dir = Path(home).resolve() if home is not None else Path.home().resolve()
    environ = dict(os.environ) if env is None else dict(env)
    detected = detect_hosts(home=home_dir, env=environ, which_fn=which_fn)
    targets = resolve_targets(hosts, detected=detected)
    if not targets:
        raise ValueError("未检测到已安装的受支持 AI 宿主，请显式指定 --host all 或具体宿主名")
    lpath = ledger_path(scope, project_dir, home_dir)
    ledger = _read_ledger(lpath)
    entries = ledger["entries"]
    payload = _skill_bytes()
    results: list[dict[str, Any]] = []
    seen_pointers: set[Path] = set()
    for host in targets:
        skill_path = skill_target(host, scope, project_dir, home_dir, environ)
        results.append(_install_file(
            skill_path, payload, entries, host=host, kind="skill", dry_run=dry_run, force=force,
        ))
        if pointer:
            p_path = pointer_target(host, scope, project_dir)
            if p_path is not None and p_path.resolve() not in seen_pointers:
                seen_pointers.add(p_path.resolve())
                results.append(_install_pointer(p_path, HOSTS[host], entries, dry_run=dry_run, force=force))
    if not dry_run:
        _write_ledger(lpath, ledger)
    return {
        "scope": scope,
        "hosts": targets,
        "dry_run": dry_run,
        "ledger": str(lpath),
        "results": results,
    }


def _prune_empty_dirs(start: Path, stop_at: Path) -> None:
    cur = start
    stop = stop_at.resolve()
    while cur.resolve() != stop and cur.resolve().is_relative_to(stop):
        try:
            cur.rmdir()
        except OSError:
            break
        cur = cur.parent


def uninstall_hosts(
    hosts: list[str] | None = None,
    *,
    scope: str = "project",
    project: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Reversibly remove files tracked in the SHA-256 ledger without deleting user-edited files."""
    project_dir = Path(project).resolve() if project is not None else Path.cwd().resolve()
    home_dir = Path(home).resolve() if home is not None else Path.home().resolve()
    lpath = ledger_path(scope, project_dir, home_dir)
    ledger = _read_ledger(lpath)
    entries = ledger["entries"]
    host_filter = None
    if hosts and "all" not in {h.strip().lower() for h in hosts}:
        host_filter = set()
        for h in hosts:
            key = h.strip().lower()
            if key not in HOSTS:
                raise ValueError(f"未知宿主 {h}")
            host_filter.add(key)
    stop_root = project_dir if scope == "project" else home_dir
    results: list[dict[str, Any]] = []
    for key, entry in list(entries.items()):
        if host_filter is not None and entry.get("host") not in host_filter:
            continue
        target = Path(key)
        if not target.exists():
            if not dry_run:
                entries.pop(key, None)
            results.append({"host": entry.get("host"), "kind": entry.get("kind"), "path": key, "action": "already_absent"})
            continue
        if _is_link(target) or target.is_dir():
            results.append({"host": entry.get("host"), "kind": entry.get("kind"), "path": key, "action": "preserved_modified"})
            continue
        if entry.get("mode") == "block":
            text = target.read_text(encoding="utf8")
            if BLOCK_BEGIN not in text or BLOCK_END not in text:
                results.append({"host": entry.get("host"), "kind": entry.get("kind"), "path": key, "action": "preserved_modified"})
                continue
            start = text.index(BLOCK_BEGIN)
            end = text.index(BLOCK_END) + len(BLOCK_END)
            tail = text[end + 1:] if text[end:end + 1] == "\n" else text[end:]
            new_text = (text[:start].rstrip("\n") + ("\n\n" + tail.lstrip("\n") if tail.strip() else "\n")).lstrip("\n")
            if not dry_run:
                if new_text.strip():
                    target.write_text(new_text, encoding="utf8", newline="\n")
                else:
                    target.unlink()
                    _prune_empty_dirs(target.parent, stop_root)
                entries.pop(key, None)
            results.append({"host": entry.get("host"), "kind": entry.get("kind"), "path": key, "action": "removed"})
        else:
            current_hash = _digest(target.read_bytes())
            if current_hash != entry.get("sha256"):
                results.append({
                    "host": entry.get("host"), "kind": entry.get("kind"),
                    "path": key, "action": "preserved_modified",
                    "reason": "文件已被用户修改，按安全守则保留不删除",
                })
                continue
            if not dry_run:
                target.unlink()
                _prune_empty_dirs(target.parent, stop_root)
                entries.pop(key, None)
            results.append({"host": entry.get("host"), "kind": entry.get("kind"), "path": key, "action": "removed"})
    if not dry_run and lpath.exists():
        if entries:
            _write_ledger(lpath, ledger)
        else:
            lpath.unlink()
    return {"scope": scope, "dry_run": dry_run, "ledger": str(lpath), "results": results}


def hosts_status(
    *,
    project: Path | None = None,
    home: Path | None = None,
    env: dict[str, str] | None = None,
    which_fn=None,
) -> dict[str, Any]:
    """Read-only status report across all supported AI hosts (project and global scopes)."""
    project_dir = Path(project).resolve() if project is not None else Path.cwd().resolve()
    home_dir = Path(home).resolve() if home is not None else Path.home().resolve()
    environ = dict(os.environ) if env is None else dict(env)
    detected = detect_hosts(home=home_dir, env=environ, which_fn=which_fn)
    skill_hash = _digest(_skill_bytes())
    rows: list[dict[str, Any]] = []
    for name in HOST_ORDER:
        p_path = skill_target(name, "project", project_dir, home_dir, environ)
        g_path = skill_target(name, "global", project_dir, home_dir, environ)
        def _state(p: Path) -> str:
            if not p.is_file():
                return "not_installed"
            return "installed" if _digest(p.read_bytes()) == skill_hash else "modified"
        rows.append({
            "host": name,
            "display_name": HOSTS[name].display_name,
            "detected": detected[name]["detected"],
            "signals": detected[name]["signals"],
            "project": {"status": _state(p_path), "path": str(p_path)},
            "global": {"status": _state(g_path), "path": str(g_path)},
        })
    return {"project": str(project_dir), "hosts": rows}


def format_status(report: dict[str, Any]) -> str:
    lines = ["Developer Harness 多宿主接入状态", ""]
    for row in report["hosts"]:
        det = "已检测" if row["detected"] else "未检测"
        sig = f" ({', '.join(row['signals'])})" if row["signals"] else ""
        lines.append(
            f"- {row['host']:11s} [{det}]{sig} | project={row['project']['status']} | global={row['global']['status']}"
        )
    lines.extend([
        "",
        "安装命令示例：",
        "  项目内全部宿主: harness setup --host all --scope project --pointer",
        "  本机全局全部宿主: harness setup --host all --scope global",
        "  按已检测宿主安装: harness setup --host auto --scope global",
    ])
    return "\n".join(lines)
