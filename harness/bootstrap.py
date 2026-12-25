"""Zero-config bootstrap, progressive L0-L3 task scaffolding, and Skill export."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import tomllib
from typing import Any

from .agents import task_for
from .evidence import validate_assertions
from .integrations import ASSETS
from .runner import checked, read, save

DEFAULT_TASK_REL = Path(".harness") / "default-task.json"
DEFAULT_REQUIREMENT = "本地快速检查与改动验收"
DEFAULT_ACCEPTANCE = [
    "修改范围内全部自动化测试真实执行且通过",
    "无密钥泄漏、无测试弱化或越界改动",
]
_DOC_FILES = ("README.md", "产品守则.md", "AGENTS.md")


def _is_regular_project_file(repo: Path, name: str) -> bool:
    path = repo / name
    try:
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()) or not path.is_file():
            return False
        return path.resolve().is_relative_to(repo)
    except OSError:
        return False


def _relpath_str(target: Path, start: Path) -> str:
    try:
        return Path(os.path.relpath(target, start)).as_posix()
    except ValueError:
        return str(target)


def _resolve_from(path: Path, base: Path) -> Path:
    raw = Path(path)
    return raw.resolve() if raw.is_absolute() else (base / raw).resolve()


def _is_task_manifest(path: Path) -> bool:
    try:
        data = read(path)
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and isinstance(data.get("requirement"), str) and bool(data["requirement"].strip())
        and isinstance(data.get("command"), list) and bool(data["command"])
    )


def _build_release_config(repo: Path) -> dict[str, Any]:
    if not _is_regular_project_file(repo, "pyproject.toml"):
        raise ValueError("自动生成 release 配置需要项目根目录存在 pyproject.toml")
    try:
        data = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8-sig"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"无法解析 pyproject.toml: {exc}") from exc
    meta = data.get("project") if isinstance(data, dict) else None
    name = meta.get("name") if isinstance(meta, dict) else None
    version = meta.get("version") if isinstance(meta, dict) else None
    if not isinstance(name, str) or not name.strip() or not isinstance(version, str) or not version.strip():
        raise ValueError("pyproject.toml 缺少有效的 [project] name 或 version")
    norm_name = re.sub(r"[-_.]+", "_", name.strip()).lower()
    build_cmd = (
        ["uv", "build", "--wheel", "--quiet"]
        if shutil.which("uv")
        else ["{python}", "-m", "pip", "wheel", "--no-deps", "-w", "dist", "."]
    )
    return {"build": build_cmd, "artifact": f"dist/{norm_name}-{version.strip()}-py3-none-any.whl"}


def _infer_polyglot_task(repo: Path, requirement: str) -> dict[str, Any] | None:
    """当项目没有传统 Python tests/ 目录时，自动推断根目录 Python 测试或 Node/TS/Go/Rust 项目。"""
    root_py_tests = sorted(
        p.name for p in repo.iterdir()
        if p.is_file() and (p.name.startswith("test_") or p.name.endswith("_test.py")) and p.suffix == ".py"
    )
    if root_py_tests:
        python = repo / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        exe = str(python) if python.exists() else "{python}"
        use_pytest = (repo / "pytest.ini").exists() or any(
            "def test_" in (repo / name).read_text(encoding="utf-8", errors="replace")
            and "unittest.TestCase" not in (repo / name).read_text(encoding="utf-8", errors="replace")
            for name in root_py_tests
        )
        command = [exe, "-m", "pytest", "-q", "--junitxml={junit}"] if use_pytest else [
            exe, "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py", "-v"
        ]
        include = ["*.py", "pyproject.toml", "pytest.ini"]
        include.extend(
            f"{d.name}/**/*.py" for d in repo.iterdir()
            if d.is_dir() and not d.name.startswith(".") and (d.name == "src" or (d / "__init__.py").is_file())
        )
        return dict(requirement=requirement, project=str(repo), include=include, command=command, require_count=True)

    pkg_json = repo / "package.json"
    if pkg_json.is_file():
        try:
            pkg = json.loads(pkg_json.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            pkg = {}
        scripts = pkg.get("scripts") if isinstance(pkg, dict) else None
        test_script = scripts.get("test") if isinstance(scripts, dict) else None
        has_valid_script = (
            isinstance(test_script, str)
            and bool(test_script.strip())
            and "no test specified" not in test_script.lower()
        )
        include = ["package.json", "tsconfig.json", "*.ts", "*.tsx", "*.js", "*.jsx", "*.mjs", "*.cjs"]
        for sub in ("src", "lib", "tests", "__tests__"):
            if (repo / sub).is_dir():
                include.append(f"{sub}/**/*")
        cmd = ["npm", "test"] if has_valid_script else ["node", "--test"]
        return dict(requirement=requirement, project=str(repo), include=include, command=cmd, require_count=True)

    if (repo / "go.mod").is_file():
        return dict(
            requirement=requirement,
            project=str(repo),
            include=["go.mod", "go.sum", "*.go", "**/*.go"],
            command=["go", "test", "-v", "./..."],
            require_count=True,
        )

    if (repo / "Cargo.toml").is_file():
        include = ["Cargo.toml", "Cargo.lock", "src/**/*.rs"]
        if (repo / "tests").is_dir():
            include.append("tests/**/*.rs")
        return dict(
            requirement=requirement,
            project=str(repo),
            include=include,
            command=["cargo", "test"],
            require_count=True,
        )
    return None


def infer_project_task(
    project: Path,
    *,
    requirement: str = DEFAULT_REQUIREMENT,
    task_parent: Path | None = None,
    with_release: bool = False,
) -> dict[str, Any]:
    """Infer a validated task manifest from a Python, Node/TS, Go, or Rust project's layout."""
    repo = Path(project).resolve()
    try:
        task = task_for(repo, None, requirement)
    except ValueError:
        poly = _infer_polyglot_task(repo, requirement)
        if poly is None:
            raise
        task = poly
    if task_parent is not None:
        task["project"] = _relpath_str(repo, Path(task_parent).resolve())
    include = list(task["include"])
    for name in _DOC_FILES:
        if _is_regular_project_file(repo, name) and name not in include:
            include.append(name)
    task["include"] = include
    task["acceptance"] = list(DEFAULT_ACCEPTANCE)
    if with_release:
        task["release"] = _build_release_config(repo)
        if _is_regular_project_file(repo, "LICENSE") and "LICENSE" not in include:
            include.append("LICENSE")
    return checked(task)


def resolve_task(
    task_arg: Path | None,
    cwd: Path | None = None,
    *,
    create_default: bool = False,
) -> tuple[Path, str]:
    """Resolve an explicit or convention-based task manifest path (also accepts a project directory)."""
    base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    if task_arg is not None:
        resolved = _resolve_from(task_arg, base)
        if resolved.is_dir():
            return resolve_task(None, cwd=resolved, create_default=create_default)
        return resolved, "explicit"
    default_path = base / DEFAULT_TASK_REL
    if default_path.is_file():
        return default_path.resolve(), "existing-default"
    self_path = base / "tasks" / "self.json"
    if self_path.is_file():
        return self_path.resolve(), "repo-self"
    tasks_dir = base / "tasks"
    if tasks_dir.is_dir():
        candidates = [p for p in sorted(tasks_dir.glob("*.json")) if p.is_file() and _is_task_manifest(p)]
        if len(candidates) == 1:
            return candidates[0].resolve(), "single-task"
        if len(candidates) > 1:
            names = "、".join(p.relative_to(base).as_posix() for p in candidates)
            raise ValueError(f"检测到多个任务清单（{names}），请显式指定任务文件路径")
    root_task = base / "task.json"
    if root_task.is_file() and _is_task_manifest(root_task):
        return root_task.resolve(), "single-task"
    if create_default:
        task = infer_project_task(base, task_parent=default_path.parent)
        default_path.parent.mkdir(parents=True, exist_ok=True)
        save(default_path, task)
        return default_path.resolve(), "auto-created"
    raise FileNotFoundError("未找到任务清单，且未启用自动创建")


def generate_assertions_template() -> dict[str, Any]:
    """Return a validated declarative business assertions template."""
    return validate_assertions({
        "require": [
            {"field": "status", "equals": "ok", "label": "服务健康状态"},
            {"field": "cache_hit", "equals": False, "label": "未命中缓存"},
        ],
        "degraded_when": [
            {"field": "degraded", "equals": True, "label": "服务降级标记"},
        ],
    })


def generate_schedule_template(
    task_path: Path,
    schedule_path: Path,
    *,
    name: str | None = None,
) -> dict[str, Any]:
    """Generate a local cron schedule registry referencing task_path."""
    resolved_task = Path(task_path).resolve()
    resolved_schedule = Path(schedule_path).resolve()
    check_name = (name if name is not None else resolved_task.stem).strip()
    if not check_name:
        raise ValueError("巡检名称不能为空")
    return {
        "checks": [{
            "name": check_name,
            "task": _relpath_str(resolved_task, resolved_schedule.parent),
            "cron": "0 9 * * mon-fri",
            "timezone": "Asia/Shanghai",
            "enabled": True,
            "notify": False,
            "auto_repair": False,
        }]
    }


def _has_schedule_registry(task_path: Path | None, repo: Path, cwd: Path) -> bool:
    candidates = [repo / "tasks" / "schedule.json", cwd / "tasks" / "schedule.json"]
    if task_path is not None:
        candidates.append(task_path.parent / "schedule.json")
    seen: set[Path] = set()
    for path in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen or not resolved.is_file():
            continue
        seen.add(resolved)
        try:
            data = read(resolved)
        except (OSError, ValueError):
            continue
        checks = data.get("checks") if isinstance(data, dict) else None
        if isinstance(checks, list) and any(
            isinstance(item, dict) and isinstance(item.get("task"), str) and item["task"].strip()
            for item in checks
        ):
            return True
    return False


def detect_maturity_level(
    task_path: Path | None,
    task: dict[str, Any] | None,
    repo: Path,
    cwd: Path,
) -> dict[str, Any]:
    """Classify project Harness maturity across L0 -> L1 -> L2 -> L3."""
    repo_dir, cwd_dir = Path(repo).resolve(), Path(cwd).resolve()
    resolved_task = _resolve_from(task_path, cwd_dir) if task_path is not None else None
    data = task if isinstance(task, dict) else {}

    default_candidates = {(repo_dir / DEFAULT_TASK_REL).resolve(), (cwd_dir / DEFAULT_TASK_REL).resolve()}
    has_explicit_task = bool(
        resolved_task is not None and resolved_task.is_file() and resolved_task not in default_candidates
    )

    l2_signals = [
        label for cond, label in (
            (isinstance(data.get("release"), dict) and bool(data["release"]), "发布前构建 (release)"),
            (isinstance(data.get("repositories"), dict) and bool(data["repositories"]), "跨仓库验收 (repositories)"),
            (isinstance(data.get("assertions"), dict) and bool(data["assertions"]), "声明式业务断言 (assertions)"),
            ((repo_dir / ".harness" / "epics").is_dir(), "复杂需求任务树 (epics)"),
        ) if cond
    ]
    l3_signals = [
        label for cond, label in (
            (_has_schedule_registry(resolved_task, repo_dir, cwd_dir), "定时巡检配置 (schedule)"),
            (isinstance(data.get("alerts"), dict), "告警策略配置 (alerts)"),
            (
                resolved_task is not None
                and (resolved_task.parent / ".harness" / resolved_task.name / "alerts.sqlite3").is_file(),
                "本地告警台账 (alerts.sqlite3)",
            ),
        ) if cond
    ]

    unlocked = ["本地快照验收 (doctor / run)"]
    if has_explicit_task or l2_signals or l3_signals:
        unlocked.append("持久化任务清单 (plan / review / accept)")
    unlocked.extend([*l2_signals, *l3_signals])

    if l3_signals:
        return {"level": "L3", "label": "巡检阶段（持续看护与可观测运维）", "unlocked": unlocked, "next_level": None, "upgrade_hint": None}
    if l2_signals:
        return {
            "level": "L2",
            "label": "上线阶段（提交构建与实例核验）",
            "unlocked": unlocked,
            "next_level": "L3",
            "upgrade_hint": "服务上线后可运行 harness init --with-schedule 或 harness watch 进入巡检阶段",
        }
    if has_explicit_task:
        return {
            "level": "L1",
            "label": "开发阶段（契约审查与验收）",
            "unlocked": unlocked,
            "next_level": "L2",
            "upgrade_hint": "准备发版时可运行 harness init --with-release 或 harness preflight 进入上线阶段",
        }
    return {
        "level": "L0",
        "label": "开发阶段（零配置快速起步）",
        "unlocked": unlocked,
        "next_level": "L1",
        "upgrade_hint": "如需固定项目验收契约，可运行 harness init tasks/dev.json 持久化任务清单",
    }


def export_skill(dest: Path, *, overwrite: bool = False) -> Path:
    """Export the bundled host AI Coding Agent SKILL.md to dest."""
    source = ASSETS / "SKILL.md"
    if not source.is_file():
        raise FileNotFoundError(f"内置 Skill 模板缺失: {source}")
    target = Path(dest)
    if target.exists() and not overwrite:
        raise FileExistsError(f"目标文件已存在（如需覆盖请设置 overwrite=True）: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target.resolve()
