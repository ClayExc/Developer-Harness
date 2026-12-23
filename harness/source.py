"""在临时目录准备指定范围的源码，执行过程不切换用户分支。"""
import hashlib
from pathlib import Path
import shutil
import subprocess
import tarfile

from .evidence import Incomplete


def git(repo, *args):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, timeout=60)
    if proc.returncode:
        raise Incomplete(proc.stderr.decode("utf8", "replace").strip() or "Git 命令失败")
    return proc.stdout.decode("utf8").strip()


def relative(name):
    path = Path(name)
    if path.anchor or ".." in path.parts or not path.parts:
        raise Incomplete(f"必须为项目相对路径 {name}")
    return path


def prepare(task, repo, ref, work, record):
    patterns = [relative(p).as_posix() for p in task["include"]]
    source = repo
    if ref:
        if not (repo / ".git").exists():
            raise Incomplete("目标目录不是独立 Git 工作区，无法验证指定提交")
        revision = git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
        record["commit"] = revision
        archive = work.parent / "source.tar"
        git(repo, "archive", "--format=tar", f"--output={archive}", revision)
        source = work.parent / "export"
        try:
            with tarfile.open(archive) as tar:
                tar.extractall(source, members=(m for m in tar if m.isfile()), filter="data")
        except tarfile.TarError as exc:
            raise Incomplete("无法读取目标提交的 Git 归档") from exc
    elif (repo / ".git").exists():
        try:
            record["commit"] = git(repo, "rev-parse", "--verify", "HEAD")
        except Incomplete:
            record["commit"] = None

    work.mkdir()
    files = {}
    for pattern in patterns:
        for path in source.glob(pattern):
            rel = path.relative_to(source)
            if (not path.is_file() or {".git", ".harness", ".venv", "__pycache__"} & set(rel.parts)
                    or path.name == ".env" or path.name.startswith(".env.")):
                continue
            if path.is_symlink() or not path.resolve().is_relative_to(source):
                raise Incomplete(f"拒绝复制链接 {rel}")
            dest = work / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
            files[rel.as_posix()] = hashlib.sha256(dest.read_bytes()).hexdigest()
    record["files"] = files
    missing = [p for p in task.get("required_files", []) if relative(p).as_posix() not in files]
    if missing:
        return "缺少必需文件 " + ", ".join(missing)
    if not files:
        raise Incomplete("未找到匹配的源码")
    return None
