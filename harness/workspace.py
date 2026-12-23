"""Run per-repository checks against one integrated tree of sibling repositories."""
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from xml.etree.ElementTree import ParseError

from .source import git, relative


def validate(task):
    repos = task["repositories"]
    if not isinstance(repos, dict) or len(repos) < 2:
        raise ValueError("repositories 至少需要两个仓库")
    for key, command in repos.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", key) or key.endswith("."):
            raise ValueError(f"仓库目录名无效 {key}")
        if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
            raise ValueError(f"缺少仓库检查命令 {key}")
        if any("{observation}" in arg for arg in command):
            raise ValueError("业务观测应放入顶层集成命令")
    if len({name.casefold() for name in repos}) != len(repos):
        raise ValueError("仓库目录名存在大小写冲突")
    for pattern in task["include"]:
        parts = relative(pattern).parts
        if len(parts) < 2 or parts[0] not in repos:
            raise ValueError("跨仓库 include 必须显式以仓库目录名开头")
    for key in repos:
        if not any(relative(p).parts[0] == key for p in task["include"]):
            raise ValueError(f"未选择仓库源码 {key}")


def revisions(task, repo):
    commits = {}
    for name in task.get("repositories", {}):
        target = repo / name
        if target.resolve() != target or not (target / ".git").exists():
            raise ValueError(f"需要独立的 Git 工作区 {name}")
        commits[name] = git(target, "rev-parse", "--verify", "HEAD")
    return commits


def run_checks(task, repo, work, out, record, execute):
    """A suite never observes files written by a previous suite."""
    from .source import prepare
    suites = record["suites"] = {}
    failures = []
    with (out / "command.log").open("wb") as combined:
        for name, command in [*task["repositories"].items(), (None, task["command"])]:
            label = name or "_integration"
            logs = out / "suites" / label
            logs.mkdir(parents=True)
            row = suites[label] = {}
            with TemporaryDirectory(prefix="suite-") as tmp:
                tree = Path(tmp) / "tree"
                meta = {}
                if prepare(task, work, None, tree, meta) or meta["files"] != record["files"]:
                    raise ValueError("子项目检查前源码已变化")
                cwd = tree / name if name else tree
                settings = dict(task, command=command, require_count=True)
                if name:
                    settings.pop("required_tests", None)
                try:
                    status, detail = execute(settings, repo / name if name else repo, cwd, logs, row)
                except (ValueError, OSError, ParseError, subprocess.SubprocessError) as exc:
                    status, detail = "INCOMPLETE", str(exc)
            row.update(status=status, detail=detail)
            combined.write(f"\n--- {label} {status} ---\n".encode())
            if (logs / "command.log").exists():
                combined.write((logs / "command.log").read_bytes())
            if status != "PASS":
                failures.append((status, f"{label} {detail}"))
    record["tests_ran"] = sum(s.get("tests_ran") or 0 for s in suites.values())
    record["exit_code"] = next((s["exit_code"] for s in suites.values() if s.get("exit_code")), 0)
    if failures:
        status = "INCOMPLETE" if any(s == "INCOMPLETE" for s, _ in failures) else failures[0][0]
        return status, "，".join(detail for _, detail in failures)
    return "PASS", f"{len(suites)-1} 个仓库和集成检查通过，共执行 {record['tests_ran']} 项"
