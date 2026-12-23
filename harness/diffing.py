"""可靠的基线文件快照保存与统一代码差异（unified diff）重建引擎。"""
from __future__ import annotations

import difflib
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

from . import guard
from .evidence import Incomplete
from .source import git, prepare, relative

MAX_SNAPSHOT_BYTES = 512 * 1024
INCOMPLETE_NO_BASELINE = (
    "检测到文件变化但缺少可用的基线文件内容，无法生成可核验的代码差异"
    "（请重新 plan 或在 Git 仓库中运行）"
)


def _is_link(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _read_text_safe(root: Path, rel: str) -> str | None:
    """安全读取 root 下相对路径的 UTF-8 文本；链接、越界、超大或二进制文件返回 None。"""
    try:
        rel_path = relative(rel)
        root_path = Path(root)
        root_resolved = root_path.resolve()
        cur = root_path
        for part in rel_path.parts:
            cur = cur / part
            if _is_link(cur):
                return None
        if not cur.is_file():
            return None
        resolved = cur.resolve()
        if not resolved.is_relative_to(root_resolved) or resolved.stat().st_size > MAX_SNAPSHOT_BYTES:
            return None
        raw = resolved.read_bytes()
        if len(raw) > MAX_SNAPSHOT_BYTES or b"\x00" in raw:
            return None
        return raw.decode("utf-8")
    except (OSError, UnicodeDecodeError, Incomplete, ValueError):
        return None


def save_baseline_files(repo: Path, files: dict[str, str], dest_dir: Path) -> None:
    """将基线中安全可读的 UTF-8 文本文件复制到 dest_dir，供后续精确生成 diff。"""
    repo_path, dest_root = Path(repo), Path(dest_dir)
    dest_root.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_root.resolve()
    for rel in sorted(files):
        text = _read_text_safe(repo_path, rel)
        if text is None:
            continue
        target = dest_root / relative(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if _is_link(target) or not target.parent.resolve().is_relative_to(dest_resolved):
            continue
        target.write_bytes(text.encode("utf-8"))


def replace_snapshot_dir(repo: Path, files: dict[str, str], dest_dir: Path) -> None:
    """用最新快照安全替换目标快照目录（拒绝删除软链接）。"""
    dest = Path(dest_dir)
    if dest.exists() and not _is_link(dest):
        shutil.rmtree(dest)
    save_baseline_files(repo, files, dest)


def capture_incremental_diff(
    repo: Path,
    prev_dir: Path | None,
    prev_files: dict[str, str],
    current_files: dict[str, str],
) -> dict:
    """计算相对于上一轮审查快照的增量修复差异。"""
    repo_path = Path(repo)
    changed = sorted(
        p for p in prev_files.keys() | current_files.keys()
        if prev_files.get(p) != current_files.get(p)
    )
    if not changed:
        return {"changed": [], "diff": "", "incomplete_reason": None}
    new_texts = _read_texts(repo_path, changed, current_files)
    old_texts = _read_texts(Path(prev_dir), changed, prev_files) if prev_dir and Path(prev_dir).is_dir() else {}
    if any(p in prev_files and p not in old_texts and (p in new_texts or p not in current_files) for p in changed):
        return {"changed": changed, "diff": "", "incomplete_reason": INCOMPLETE_NO_BASELINE}
    return {
        "changed": changed,
        "diff": unified_diff_between(old_texts, new_texts, changed),
        "incomplete_reason": None,
    }


def _git_diff_header(path: str) -> str:
    if any(ch.isspace() or ch == '"' for ch in path):
        escaped = path.replace("\\", "\\\\").replace('"', '\\"')
        return f'diff --git "a/{escaped}" "b/{escaped}"\n'
    return f"diff --git a/{path} b/{path}\n"


def _emit_hunk_lines(raw_lines: list[str]) -> list[str]:
    out: list[str] = []
    for idx, line in enumerate(raw_lines):
        if idx < 2 or line.startswith("@@ "):
            out.append(line if line.endswith("\n") else line + "\n")
        elif line.endswith("\r\n"):
            out.append(line[:-2] + "\n")
        elif line.endswith("\n"):
            out.append(line)
        elif line.endswith("\r"):
            out.append(line[:-1] + "\n")
        else:
            out.extend((line + "\n", "\\ No newline at end of file\n"))
    return out


def unified_diff_between(old_texts: dict[str, str], new_texts: dict[str, str], paths: list[str]) -> str:
    """为发生变化的路径构建与 git/guard.parse_unified_diff 兼容的精确 unified diff。"""
    chunks: list[str] = []
    for path in paths:
        old, new = old_texts.get(path), new_texts.get(path)
        if old == new:
            continue
        norm = path.replace("\\", "/")
        chunks.append(_git_diff_header(norm))
        if old is None:
            chunks.append("new file mode 100644\n")
            if new == "":
                chunks.append(f"--- /dev/null\n+++ b/{norm}\n")
                continue
            raw = list(difflib.unified_diff([], new.splitlines(keepends=True), "/dev/null", f"b/{norm}", lineterm="\n"))
        elif new is None:
            chunks.append("deleted file mode 100644\n")
            if old == "":
                chunks.append(f"--- a/{norm}\n+++ /dev/null\n")
                continue
            raw = list(difflib.unified_diff(old.splitlines(keepends=True), [], f"a/{norm}", "/dev/null", lineterm="\n"))
        else:
            raw = list(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True), f"a/{norm}", f"b/{norm}", lineterm="\n"))
        chunks.extend(_emit_hunk_lines(raw))
    return "".join(chunks)


def _has_git_commit(repo: Path, ref: str = "HEAD") -> bool:
    # An extracted archive may live under an unrelated parent checkout.
    if not (repo / ".git").exists():
        return False
    try:
        git(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
        return True
    except (Incomplete, OSError, subprocess.SubprocessError):
        return False


def _normalize_git_crlf(old: str | None, new: str | None) -> tuple[str | None, str | None]:
    if old is not None and new is not None and ("\r\n" in old) != ("\r\n" in new):
        return old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    return old, new


def _read_texts(root: Path, paths: list[str], present: dict[str, str]) -> dict[str, str]:
    texts: dict[str, str] = {}
    for p in paths:
        if p in present and (text := _read_text_safe(root, p)) is not None:
            texts[p] = text
    return texts


def _collect_git_head_diff(repo: Path, task: dict, current_files: dict[str, str], prefix: str = "") -> tuple[list[str], dict[str, str], dict[str, str]]:
    if not _has_git_commit(repo, "HEAD"):
        return [], {}, {}
    with TemporaryDirectory(prefix="harness-diff-head-") as tmp:
        tmp_head, head_meta = Path(tmp) / "work", {}
        try:
            prepare(task, repo, "HEAD", tmp_head, head_meta)
        except Incomplete:
            if "commit" not in head_meta:
                return [], {}, {}
        head_files = head_meta.get("files", {})
        candidates = sorted(p for p in head_files.keys() | current_files.keys() if head_files.get(p) != current_files.get(p))
        changed, old_texts, new_texts = [], {}, {}
        for p in candidates:
            old_t = _read_text_safe(tmp_head, p) if p in head_files else None
            new_t = _read_text_safe(repo, p) if p in current_files else None
            old_t, new_t = _normalize_git_crlf(old_t, new_t)
            if old_t is not None and new_t is not None and old_t == new_t:
                continue
            full_p = f"{prefix}{p}"
            changed.append(full_p)
            if old_t is not None:
                old_texts[full_p] = old_t
            if new_t is not None:
                new_texts[full_p] = new_t
        return changed, old_texts, new_texts


def _capture_git_head(repo: Path, task: dict, current_files: dict[str, str]) -> dict | None:
    if "repositories" not in task:
        changed, old_texts, new_texts = _collect_git_head_diff(repo, task, current_files)
    else:
        changed, old_texts, new_texts = [], {}, {}
        for name in sorted(task["repositories"]):
            sub_repo = repo / name
            if _is_link(sub_repo) or not sub_repo.is_dir():
                continue
            sub_patterns = [
                Path(*relative(pat).parts[1:]).as_posix()
                for pat in task.get("include", [])
                if len(relative(pat).parts) >= 2 and relative(pat).parts[0] == name
            ]
            if not sub_patterns:
                continue
            sub_current = {p[len(name) + 1:]: h for p, h in current_files.items() if p.startswith(f"{name}/")}
            sc, so, sn = _collect_git_head_diff(sub_repo, {"include": sub_patterns}, sub_current, prefix=f"{name}/")
            changed.extend(sc)
            old_texts.update(so)
            new_texts.update(sn)
        changed.sort()
    if not changed:
        return None
    return {"source": "git-head", "changed": changed, "diff": unified_diff_between(old_texts, new_texts, changed), "incomplete_reason": None}


def capture_diff(
    repo: Path,
    task: dict,
    *,
    baseline_dir: Path | None,
    baseline_files: dict[str, str],
    current_files: dict[str, str],
    existing_patch: Path | None = None,
    baseline_commit: str | None = None,
) -> dict:
    """按确定性优先级重建统一代码差异，绝不在缺少基线内容时伪造空 diff。"""
    repo_path = Path(repo)
    plan_changed = sorted(p for p in baseline_files.keys() | current_files.keys() if baseline_files.get(p) != current_files.get(p))

    if existing_patch is not None and Path(existing_patch).is_file():
        text = Path(existing_patch).read_text(encoding="utf-8", errors="replace")
        patch_paths = {p for sec in guard.parse_unified_diff(text) for p in (sec.get("path"), sec.get("old_path")) if p}
        return {"source": "change.patch", "changed": sorted(patch_paths | set(plan_changed)), "diff": text, "incomplete_reason": None}

    if plan_changed:
        new_texts = _read_texts(repo_path, plan_changed, current_files)
        old_texts: dict[str, str] = {}
        source: str | None = None
        if baseline_dir is not None and Path(baseline_dir).is_dir():
            source = "baseline-snapshot"
            old_texts = _read_texts(Path(baseline_dir), plan_changed, baseline_files)
        elif baseline_commit and "repositories" not in task and _has_git_commit(repo_path, baseline_commit):
            with TemporaryDirectory(prefix="harness-diff-base-") as tmp:
                tmp_old, old_meta = Path(tmp) / "work", {}
                try:
                    prepare(task, repo_path, baseline_commit, tmp_old, old_meta)
                except Incomplete:
                    if "commit" in old_meta:
                        source = "git-commit"
                else:
                    source = "git-commit"
                if source == "git-commit":
                    old_texts = _read_texts(tmp_old, plan_changed, baseline_files)

        if any(p in baseline_files and p not in old_texts and (source is None or p in new_texts or p not in current_files) for p in plan_changed):
            return {"source": "none", "changed": plan_changed, "diff": "", "incomplete_reason": INCOMPLETE_NO_BASELINE}

        if source == "git-commit":
            for p in plan_changed:
                old_t, new_t = _normalize_git_crlf(old_texts.get(p), new_texts.get(p))
                if old_t is not None:
                    old_texts[p] = old_t
                if new_t is not None:
                    new_texts[p] = new_t

        return {"source": source or "baseline-snapshot", "changed": plan_changed, "diff": unified_diff_between(old_texts, new_texts, plan_changed), "incomplete_reason": None}

    if head_result := _capture_git_head(repo_path, task, current_files):
        return head_result
    return {"source": "none", "changed": [], "diff": "", "incomplete_reason": None}
