"""Check local tools and task readiness without executing external binaries."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import urlsplit

from .bootstrap import detect_maturity_level, infer_project_task, resolve_task
from .runner import checked, read
from .source import relative
from .workflow import Workflow, _read_principles, snapshot

CLI_GROUPS: dict[str, tuple[str, ...]] = {
    "vcs": ("git",), "packaging": ("uv",),
    "agents": ("codex", "claude"), "testing": ("pytest",),
}
OPTIONAL_EXTRAS: dict[str, tuple[str, ...]] = {
    "schedule": ("apscheduler", "tzdata"), "epic": ("yaml",),
}
HARNESS_ENV_HINTS: tuple[tuple[str, str], ...] = (
    ("ANTIGRAVITY_CLI", "antigravity"), ("ANTIGRAVITY_VERSION", "antigravity"),
    ("CLAUDECODE", "claude-code"), ("CLAUDE_CODE_ENTRYPOINT", "claude-code"),
    ("CODEX_HOME", "codex"), ("CODEX_SANDBOX", "codex"),
    ("CURSOR_TRACE_ID", "cursor"), ("CURSOR_AGENT", "cursor"),
    ("OPENCODE", "opencode"), ("OPENCODE_CONFIG", "opencode"),
)
_ENV_PREFIX_HINTS: tuple[tuple[str, str], ...] = (
    ("ANTIGRAVITY_", "antigravity"), ("CLAUDE_CODE_", "claude-code"),
    ("CODEX_", "codex"), ("CURSOR_", "cursor"), ("OPENCODE", "opencode"),
)
HARNESS_ROOT_HINTS: tuple[tuple[str, str], ...] = (
    (".gemini", "antigravity"), (".claude", "claude-code"),
    (".codex", "codex"), (".cursor", "cursor"), (".opencode", "opencode"),
)
_LOCAL_WEBHOOK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _classify_webhook_url(raw: str) -> str:
    """Validate HARNESS_WEBHOOK_URL with the same rule as alerts.deliver."""
    url = raw.strip()
    if not url:
        return "unset"
    if any(ch.isspace() for ch in url):
        return "invalid"
    try:
        parts = urlsplit(url)
        _ = parts.port
    except ValueError:
        return "invalid"
    valid = (
        bool(parts.hostname) and parts.username is None and parts.password is None
        and not parts.fragment
        and (parts.scheme == "https" or (parts.scheme == "http" and parts.hostname in _LOCAL_WEBHOOK_HOSTS))
    )
    return "valid" if valid else "invalid"


def _detect_host_hints(cwd: Path) -> list[str]:
    found: list[str] = []
    for var, slug in HARNESS_ENV_HINTS:
        if os.environ.get(var, "").strip() and slug not in found:
            found.append(slug)
    for var in os.environ:
        if not os.environ.get(var, "").strip():
            continue
        for prefix, slug in _ENV_PREFIX_HINTS:
            if var.startswith(prefix) and slug not in found:
                found.append(slug)
    parts = {part.lower() for part in cwd.parts}
    for marker, slug in HARNESS_ROOT_HINTS:
        if slug in found:
            continue
        try:
            if marker in parts or (cwd / marker).is_dir():
                found.append(slug)
        except OSError:
            pass
    return found


def detect_environment(cwd: Path | None = None) -> dict[str, Any]:
    """Run deterministic offline checks without invoking external binaries or exposing secrets."""
    base_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    ver = sys.version_info
    python_info = {
        "version": f"{ver[0]}.{ver[1]}.{ver[2]}",
        "executable": sys.executable,
        "supported": ver[:2] >= (3, 12),
    }
    by_group: dict[str, dict[str, dict[str, Any]]] = {}
    available: dict[str, bool] = {}
    for group, names in CLI_GROUPS.items():
        by_group[group] = {}
        for name in names:
            resolved = shutil.which(name)
            available[name] = resolved is not None
            by_group[group][name] = {"available": resolved is not None, "path": resolved}
    extras = {
        extra: {"available": not missing, "missing": missing}
        for extra, mods in OPTIONAL_EXTRAS.items()
        for missing in ([m for m in mods if importlib.util.find_spec(m) is None],)
    }
    credentials = {
        "deepseek_api_key_set": bool(os.environ.get("DEEPSEEK_API_KEY", "").strip()),
        "webhook_url": _classify_webhook_url(os.environ.get("HARNESS_WEBHOOK_URL", "")),
    }
    providers_ready = [
        name for name, ok in (("codex", available["codex"]), ("deepseek", credentials["deepseek_api_key_set"])) if ok
    ]
    return {
        "python": python_info,
        "clis": {"by_group": by_group, "available": available},
        "extras": extras,
        "credentials": credentials,
        "host_hints": _detect_host_hints(base_cwd),
        "ready": bool(python_info["supported"] and available["git"]),
        "providers_ready": providers_ready,
    }


def _inspect_task(task_path: Path) -> tuple[dict[str, Any], dict[str, Any] | None, Path | None]:
    resolved = Path(task_path).resolve()
    info: dict[str, Any] = {
        "ok": False, "path": str(task_path), "project": None, "files_count": 0,
        "missing": [], "has_principles": False, "status": None, "artifact": None, "error": None,
    }
    try:
        task = checked(read(resolved))
    except (OSError, ValueError) as exc:
        info["error"] = str(exc)
        return info, None, None
    repo = (resolved.parent / task["project"]).resolve()
    info["project"] = str(repo)
    if not repo.is_dir():
        info["error"] = f"找不到项目目录: {repo}"
        return info, task, None
    info["has_principles"] = _read_principles(repo) is not None
    try:
        record, missing_msg = snapshot(task, repo)
        files = record.get("files", {})
        info["files_count"] = len(files)
        missing_list = [p for p in task.get("required_files", []) if relative(p).as_posix() not in files]
        info["missing"] = missing_list or ([missing_msg] if missing_msg else [])
        status, artifact = Workflow(resolved).status()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        info["error"] = str(exc)
        return info, task, repo
    info["status"], info["artifact"] = status, str(artifact)
    if info["missing"]:
        info["error"] = missing_msg or ("缺少必需文件 " + ", ".join(info["missing"]))
        return info, task, repo
    info["ok"] = True
    return info, task, repo


def _check_task(task_path: Path) -> dict[str, Any]:
    return _inspect_task(task_path)[0]


def _build_next_steps(
    env: dict[str, Any],
    task: dict[str, Any] | None,
    task_path: Path | str | None,
    cwd: Path,
    disambiguation_hint: str | None = None,
) -> list[str]:
    steps: list[str] = []
    if not env["python"]["supported"]:
        steps.append("请升级到 Python 3.12+ 后再运行 harness")
    if not env["clis"]["available"]["git"]:
        steps.append("请安装 git 并加入 PATH，以启用快照与补丁检查")
    if task is not None and task.get("inferred"):
        if task["ok"]:
            steps.append("harness run")
        else:
            steps.append("修复自动推断检查问题后运行：harness run")
    elif task is not None and task_path is not None:
        target = str(task_path)
        if not task["ok"]:
            if task["missing"]:
                steps.append(f"补齐缺失文件（{', '.join(task['missing'])}）后复测：harness run {target}")
            else:
                steps.append(f"修复任务清单错误后复测：harness run {target}")
        else:
            status = task["status"] or ""
            if status == "待计划" or "重新制定计划" in status:
                steps.append(f"harness plan {target}")
            elif status in {"待执行", "审查依据已变化"} or "重新执行" in status:
                steps.append(f"harness run {target}")
            elif status == "待审查":
                steps.append(f"harness review {target}")
            elif status == "待验收":
                steps.append(f"harness accept {target}")
            elif status == "已验收":
                steps.append(f"任务已验收；如有新改动可复测：harness run {target}")
            elif status.startswith("待修复") or status == "审查要求修改":
                steps.append(f"按报告或审查意见修复后复测：harness run {target}")
            else:
                steps.append(f"harness status {target}")
    elif disambiguation_hint:
        steps.append(disambiguation_hint)
    elif env["ready"]:
        steps.append("harness run tasks/self.json" if (cwd / "tasks" / "self.json").is_file() else "harness run <task.json>")
    if env["credentials"]["webhook_url"] == "invalid":
        steps.append("修正 HARNESS_WEBHOOK_URL（仅支持 https:// 或本机 http://127.0.0.1|localhost|::1，且不含凭据或片段）")
    if not env["providers_ready"]:
        steps.append("如需启用自动编码/双审，请安装并登录 codex CLI 或设置环境变量 DEEPSEEK_API_KEY")
    missing_extras = [name for name, item in env["extras"].items() if not item["available"]]
    if missing_extras:
        spec = ",".join(missing_extras)
        steps.append(f'如需启用可选扩展（{spec}）：python -m pip install ".[{spec}]"')
    return steps


def diagnose(task_path: Path | None = None, cwd: Path | None = None) -> dict[str, Any]:
    """Inspect local environment readiness and optional task manifest health."""
    base_cwd = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    env = detect_environment(base_cwd)
    task: dict[str, Any] | None = None
    maturity: dict[str, Any] | None = None
    display_task_path: Path | str | None = task_path
    disambiguation_hint: str | None = None

    if task_path is not None:
        task, task_obj, repo = _inspect_task(task_path)
        if task_obj is not None and repo is not None:
            maturity = detect_maturity_level(Path(task_path).resolve(), task_obj, repo, base_cwd)
    else:
        try:
            resolved_path, _ = resolve_task(None, base_cwd, create_default=False)
        except FileNotFoundError:
            try:
                inferred_task = infer_project_task(base_cwd)
            except ValueError:
                inferred_task = None
            if inferred_task is not None:
                has_principles = _read_principles(base_cwd) is not None
                try:
                    record, _ = snapshot(inferred_task, base_cwd)
                    files = record.get("files", {})
                    task = {
                        "ok": True,
                        "inferred": True,
                        "path": "<自动推断 L0>",
                        "project": str(base_cwd),
                        "files_count": len(files),
                        "missing": [],
                        "has_principles": has_principles,
                        "status": "L0 就绪（零配置）",
                        "artifact": None,
                        "error": None,
                    }
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    task = {
                        "ok": False,
                        "inferred": True,
                        "path": "<自动推断 L0>",
                        "project": str(base_cwd),
                        "files_count": 0,
                        "missing": [],
                        "has_principles": has_principles,
                        "status": "L0 不可用",
                        "artifact": None,
                        "error": str(exc),
                    }
                maturity = detect_maturity_level(None, inferred_task, base_cwd, base_cwd)
        except ValueError as exc:
            disambiguation_hint = str(exc)
        else:
            try:
                display_task_path = resolved_path.relative_to(base_cwd).as_posix()
            except ValueError:
                display_task_path = str(resolved_path)
            task, task_obj, repo = _inspect_task(resolved_path)
            task["path"] = str(display_task_path)
            if task_obj is not None and repo is not None:
                maturity = detect_maturity_level(resolved_path, task_obj, repo, base_cwd)

    return {
        "ready": bool(env["ready"] and (task is None or task["ok"])),
        "environment": env,
        "task": task,
        "maturity": maturity,
        "next_steps": _build_next_steps(env, task, display_task_path, base_cwd, disambiguation_hint),
    }


def format_report(report: dict[str, Any]) -> str:
    """Render a concise Chinese terminal summary readable in under 10 seconds."""
    env = report["environment"]
    py, clis, creds = env["python"], env["clis"]["available"], env["credentials"]
    flag = lambda ok: "OK" if ok else "缺失"
    extras = ", ".join(
        f"{k}=OK" if v["available"] else f"{k}=缺失({','.join(v['missing'])})"
        for k, v in env["extras"].items()
    )
    lines = [
        f"Developer Harness 诊断 · {'READY' if report['ready'] else 'NOT READY'}",
        "[环境]",
        f"- Python: {py['version']} ({'OK' if py['supported'] else '需 >=3.12'})",
        f"- 工具: git={flag(clis['git'])}, uv={flag(clis['uv'])}, pytest={flag(clis['pytest'])}, "
        f"codex={flag(clis['codex'])}, claude={flag(clis['claude'])}",
        f"- 可选扩展: {extras}",
        f"- 凭据: DEEPSEEK_API_KEY={'已设置' if creds['deepseek_api_key_set'] else '未设置'}, "
        f"HARNESS_WEBHOOK_URL={creds['webhook_url']}",
        f"- 可用提供商: {', '.join(env['providers_ready']) if env['providers_ready'] else '无（仅本地检查模式）'}",
    ]
    if env["host_hints"]:
        lines.append(f"- 宿主提示: {', '.join(env['host_hints'])}")
    task = report.get("task")
    if task is not None:
        lines.append(f"[任务] {task['path']}")
        if task["ok"]:
            lines.append(f"- 状态: {task['status']} (OK)")
            lines.append(f"- 快照: {task['files_count']} 个文件，缺失必需文件 0 个")
            lines.append(f"- 产品守则: {'已检测到 产品守则.md' if task['has_principles'] else '未发现（可选）'}")
        else:
            lines.append(f"- 状态: {task['status'] or '不可用'} (NOT READY)")
            if task["missing"]:
                lines.append(f"- 缺失必需文件: {', '.join(task['missing'])}")
            if task["error"]:
                lines.append(f"- 错误: {task['error']}")
    maturity = report.get("maturity")
    if maturity is not None:
        lines.append(f"[成熟度] {maturity['level']} · {maturity['label']}")
        if maturity.get("upgrade_hint"):
            lines.append(f"- 升级建议: {maturity['upgrade_hint']}")
    if report.get("next_steps"):
        lines.append("[下一步]")
        lines.extend(f"{i}. {step}" for i, step in enumerate(report["next_steps"], 1))
    return "\n".join(lines)
