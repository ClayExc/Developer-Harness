from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from harness import guard
from harness.diffing import (
    INCOMPLETE_NO_BASELINE,
    MAX_SNAPSHOT_BYTES,
    _read_text_safe,
    capture_diff,
    capture_incremental_diff,
    replace_snapshot_dir,
    save_baseline_files,
    unified_diff_between,
)
from harness.source import prepare


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=60,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    _git(repo, "init")
    _git(repo, "config", "user.email", "fixture.invalid")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "core.autocrlf", "false")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial commit")
    return _git(repo, "rev-parse", "HEAD")


def _snapshot_files(task: dict, repo: Path) -> dict[str, str]:
    meta: dict = {}
    with TemporaryDirectory(prefix="test-diff-snap-") as tmp:
        prepare(task, repo, None, Path(tmp) / "work", meta)
    return meta["files"]


class TestUnifiedDiffAndSafety(unittest.TestCase):
    def test_extracted_project_does_not_inherit_parent_git_history(self):
        with TemporaryDirectory() as tmp:
            parent = Path(tmp).resolve()
            (parent / "outside.py").write_text("outside = True\n", encoding="utf8")
            _init_git_repo(parent)
            child = parent / "download"
            child.mkdir()
            (child / "app.py").write_text("ok = True\n", encoding="utf8")
            task = {"include": ["*.py"]}
            files = _snapshot_files(task, child)
            diff = capture_diff(child, task, baseline_dir=None, baseline_files=files,
                                current_files=files)
            self.assertEqual(diff["source"], "none")
            self.assertEqual(diff["changed"], [])
            with self.assertRaisesRegex(ValueError, "Git 工作区"):
                prepare(task, child, "HEAD", parent / "check", {})

    def test_unified_diff_handles_modified_added_deleted_no_trailing_newline_and_spaces(self):
        old_texts = {
            "mod.py": "a = 1\nb = 2",
            "gone.py": "bye = 1",
            "empty_gone.py": "",
            "sub dir/my file.py": "x = 1\n",
        }
        new_texts = {
            "mod.py": "a = 1\nb = 3\nc = 4",
            "added.py": "hello = True",
            "empty_added.py": "",
            "sub dir/my file.py": "x = 2\n",
        }
        paths = sorted(old_texts.keys() | new_texts.keys())
        diff_text = unified_diff_between(old_texts, new_texts, paths)
        self.assertIn("\\ No newline at end of file", diff_text)

        sections = {sec["path"]: sec for sec in guard.parse_unified_diff(diff_text)}
        self.assertEqual(set(sections.keys()), set(paths))

        self.assertEqual(sections["mod.py"]["removed"], [(2, "b = 2")])
        self.assertEqual(sections["mod.py"]["added"], [(2, "b = 3"), (3, "c = 4")])

        self.assertIsNone(sections["added.py"]["old_path"])
        self.assertEqual(sections["added.py"]["added"], [(1, "hello = True")])

        self.assertEqual(sections["gone.py"]["old_path"], "gone.py")
        self.assertEqual(sections["gone.py"]["removed"], [(1, "bye = 1")])
        self.assertEqual(sections["gone.py"]["added"], [])

        self.assertIsNone(sections["empty_added.py"]["old_path"])
        self.assertEqual(sections["empty_added.py"]["added"], [])
        self.assertEqual(sections["empty_gone.py"]["old_path"], "empty_gone.py")

        self.assertEqual(sections["sub dir/my file.py"]["removed"], [(1, "x = 1")])
        self.assertEqual(sections["sub dir/my file.py"]["added"], [(1, "x = 2")])

    def test_read_text_safe_and_save_baseline_skip_binary_oversized_and_escape(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (root / "outside.py").write_bytes(b"secret = 1\n")
            (repo / "ok.py").write_bytes(b"print('ok')\n")
            (repo / "bin.dat").write_bytes(b"\x89PNG\r\n\x1a\n\x00\xff\xfe")
            (repo / "nullbyte.txt").write_bytes(b"abc\x00def")
            (repo / "big.txt").write_bytes(b"a" * (MAX_SNAPSHOT_BYTES + 1))

            self.assertEqual(_read_text_safe(repo, "ok.py"), "print('ok')\n")
            self.assertIsNone(_read_text_safe(repo, "bin.dat"))
            self.assertIsNone(_read_text_safe(repo, "nullbyte.txt"))
            self.assertIsNone(_read_text_safe(repo, "big.txt"))
            self.assertIsNone(_read_text_safe(repo, "../outside.py"))
            self.assertIsNone(_read_text_safe(repo, "missing.py"))

            dest = root / "baseline-files"
            files = {name: "dummy" for name in ("ok.py", "bin.dat", "nullbyte.txt", "big.txt")}
            save_baseline_files(repo, files, dest)
            self.assertEqual((dest / "ok.py").read_bytes(), b"print('ok')\n")
            self.assertFalse((dest / "bin.dat").exists())
            self.assertFalse((dest / "nullbyte.txt").exists())
            self.assertFalse((dest / "big.txt").exists())


class TestCaptureDiff(unittest.TestCase):
    def test_existing_patch_takes_priority(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "app.py").write_bytes(b"x = 1\n")
            task = {"include": ["*.py"]}
            baseline_files = _snapshot_files(task, repo)
            baseline_dir = root / "baseline-files"
            save_baseline_files(repo, baseline_files, baseline_dir)

            (repo / "app.py").write_bytes(b"x = 2\n")
            current_files = _snapshot_files(task, repo)

            patch_file = root / "change.patch"
            patch_text = (
                "diff --git a/patched.py b/patched.py\n"
                "--- a/patched.py\n"
                "+++ b/patched.py\n"
                "@@ -1 +1 @@\n"
                "-old = 1\n"
                "+new = 2\n"
            )
            patch_file.write_bytes(patch_text.encode("utf-8"))

            res = capture_diff(
                repo,
                task,
                baseline_dir=baseline_dir,
                baseline_files=baseline_files,
                current_files=current_files,
                existing_patch=patch_file,
            )
            self.assertEqual(res["source"], "change.patch")
            self.assertEqual(res["changed"], ["app.py", "patched.py"])
            self.assertEqual(res["diff"], patch_text)
            self.assertIsNone(res["incomplete_reason"])

    def test_non_git_baseline_snapshot_detects_modified_added_deleted_and_guard_findings(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "app.py").write_bytes(b"def greet():\n    return 'hi'\n")
            (repo / "test_app.py").write_bytes(b"import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n")
            (repo / "obsolete.py").write_bytes(b"LEGACY = True\n")

            task = {"include": ["*.py"]}
            baseline_files = _snapshot_files(task, repo)
            baseline_dir = root / "baseline-files"
            save_baseline_files(repo, baseline_files, baseline_dir)

            # Direct workspace edits (no `harness implement <patch>`)
            fake_key = b"sk-" + b"live1234567890abcdef123456"
            (repo / "app.py").write_bytes(
                b"def greet():\n    api_key = '" + fake_key + b"'\n    return api_key\n"
            )
            (repo / "test_app.py").write_bytes(
                b"import unittest\n\nclass T(unittest.TestCase):\n    @unittest.skip('flaky')\n    def test_ok(self):\n        self.assertTrue(True)\n"
            )
            (repo / "new_feature.py").write_bytes(b"VALUE = 42\n")
            (repo / "obsolete.py").unlink()

            current_files = _snapshot_files(task, repo)
            res = capture_diff(
                repo,
                task,
                baseline_dir=baseline_dir,
                baseline_files=baseline_files,
                current_files=current_files,
            )
            self.assertEqual(res["source"], "baseline-snapshot")
            self.assertIsNone(res["incomplete_reason"])
            self.assertEqual(res["changed"], ["app.py", "new_feature.py", "obsolete.py", "test_app.py"])

            sections = {s["path"]: s for s in guard.parse_unified_diff(res["diff"])}
            self.assertEqual(set(sections), set(res["changed"]))
            self.assertEqual(sections["app.py"]["added"][0][0], 2)
            self.assertEqual(sections["test_app.py"]["added"], [(4, "    @unittest.skip('flaky')")])
            self.assertIsNone(sections["new_feature.py"]["old_path"])
            self.assertEqual(sections["new_feature.py"]["added"], [(1, "VALUE = 42")])
            self.assertEqual(sections["obsolete.py"]["removed"], [(1, "LEGACY = True")])

            report = guard.scan_diff(res["diff"])
            self.assertIn("SECRET", {item["tag"] for item in report["blocking"]})
            self.assertIn("RH-1", {item["tag"] for item in report["warnings"]})

    def test_git_post_edit_first_run_detects_staged_unstaged_untracked_and_deleted(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            (repo / "app.py").write_bytes(b"def run():\n    return 1\n")
            (repo / "staged.py").write_bytes(b"MODE = 'v1'\n")
            (repo / "gone.py").write_bytes(b"OLD = True\n")
            head = _init_git_repo(repo)

            # External agent edits workspace BEFORE running plan/run
            (repo / "app.py").write_bytes(
                b"def run():\n    try:\n        return 1 / 0\n    except Exception: pass\n"
            )
            (repo / "staged.py").write_bytes(b"MODE = 'v2'\n")
            _git(repo, "add", "staged.py")
            fake_tok = b"ghp_" + b"1234567890abcdefghijklmnop"
            (repo / "untracked.py").write_bytes(
                b"TOKEN = '" + fake_tok + b"'\n"
            )
            (repo / "gone.py").unlink()
            (repo / "out_of_scope.txt").write_bytes(b"ignored\n")

            task = {"include": ["*.py"]}
            # Post-edit first run: baseline_files == current_files
            current_files = _snapshot_files(task, repo)
            res = capture_diff(
                repo,
                task,
                baseline_dir=root / "baseline-files",
                baseline_files=dict(current_files),
                current_files=current_files,
                baseline_commit=head,
            )
            self.assertEqual(res["source"], "git-head")
            self.assertIsNone(res["incomplete_reason"])
            self.assertEqual(res["changed"], ["app.py", "gone.py", "staged.py", "untracked.py"])
            self.assertNotIn("out_of_scope.txt", res["changed"])

            sections = {s["path"]: s for s in guard.parse_unified_diff(res["diff"])}
            self.assertEqual(set(sections), set(res["changed"]))
            self.assertEqual(sections["staged.py"]["added"], [(1, "MODE = 'v2'")])
            self.assertEqual(sections["gone.py"]["removed"], [(1, "OLD = True")])
            self.assertIsNone(sections["untracked.py"]["old_path"])

            report = guard.scan_diff(res["diff"])
            self.assertIn("SECRET", {item["tag"] for item in report["blocking"]})
            self.assertIn("RH-16", {item["tag"] for item in report["warnings"]})

    def test_clean_git_workspace_returns_none(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "app.py").write_bytes(b"print('clean')\n")
            head = _init_git_repo(repo)
            task = {"include": ["*.py"]}
            files = _snapshot_files(task, repo)

            res = capture_diff(
                repo,
                task,
                baseline_dir=None,
                baseline_files=dict(files),
                current_files=files,
                baseline_commit=head,
            )
            self.assertEqual(res, {"source": "none", "changed": [], "diff": "", "incomplete_reason": None})

            # Windows CRLF working tree against LF commit blob should not false-positive
            (repo / "app.py").write_bytes(b"print('clean')\r\n")
            crlf_files = _snapshot_files(task, repo)
            res_crlf = capture_diff(
                repo,
                task,
                baseline_dir=None,
                baseline_files=dict(crlf_files),
                current_files=crlf_files,
                baseline_commit=head,
            )
            self.assertEqual(res_crlf, {"source": "none", "changed": [], "diff": "", "incomplete_reason": None})

            # Symmetric Windows case: git archive HEAD exports CRLF while worktree is LF
            (repo / "crlf_blob.py").write_bytes(b"x = 1\r\ny = 2\r\n")
            _git(repo, "add", "crlf_blob.py")
            _git(repo, "commit", "-m", "add crlf blob")
            head2 = _git(repo, "rev-parse", "HEAD").strip()
            (repo / "app.py").write_bytes(b"print('clean')\n")
            (repo / "crlf_blob.py").write_bytes(b"x = 1\ny = 2\n")
            lf_files = _snapshot_files(task, repo)
            res_sym = capture_diff(
                repo,
                task,
                baseline_dir=None,
                baseline_files=dict(lf_files),
                current_files=lf_files,
                baseline_commit=head2,
            )
            self.assertEqual(res_sym, {"source": "none", "changed": [], "diff": "", "incomplete_reason": None})

    def test_legacy_plan_without_baseline_dir_in_non_git_returns_incomplete(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "app.py").write_bytes(b"x = 1\n")
            task = {"include": ["*.py"]}
            baseline_files = _snapshot_files(task, repo)

            (repo / "app.py").write_bytes(b"x = 2\n")
            current_files = _snapshot_files(task, repo)

            res = capture_diff(
                repo,
                task,
                baseline_dir=None,
                baseline_files=baseline_files,
                current_files=current_files,
            )
            self.assertEqual(res["source"], "none")
            self.assertEqual(res["changed"], ["app.py"])
            self.assertEqual(res["diff"], "")
            self.assertEqual(res["incomplete_reason"], INCOMPLETE_NO_BASELINE)

    def test_git_commit_fallback_when_legacy_plan_has_no_baseline_dir(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "app.py").write_bytes(b"x = 1\n")
            head = _init_git_repo(repo)
            task = {"include": ["*.py"]}
            baseline_files = _snapshot_files(task, repo)

            (repo / "app.py").write_bytes(b"x = 99\n")
            current_files = _snapshot_files(task, repo)

            res = capture_diff(
                repo,
                task,
                baseline_dir=None,
                baseline_files=baseline_files,
                current_files=current_files,
                baseline_commit=head,
            )
            self.assertEqual(res["source"], "git-commit")
            self.assertEqual(res["changed"], ["app.py"])
            self.assertIsNone(res["incomplete_reason"])
            sections = guard.parse_unified_diff(res["diff"])
            self.assertEqual(sections[0]["added"], [(1, "x = 99")])

    def test_cross_repo_git_head_capture(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            repo_a = root / "repo_a"
            repo_b = root / "repo_b"
            repo_a.mkdir(parents=True)
            repo_b.mkdir(parents=True)
            (repo_a / "a.py").write_bytes(b"A = 1\n")
            (repo_b / "b.py").write_bytes(b"B = 1\n")
            _init_git_repo(repo_a)
            _init_git_repo(repo_b)

            # Edit only repo_a before plan
            (repo_a / "a.py").write_bytes(b"A = 2\n")
            task = {
                "repositories": {"repo_a": ["python", "-V"], "repo_b": ["python", "-V"]},
                "include": ["repo_a/*.py", "repo_b/*.py"],
            }
            files = _snapshot_files(task, root)
            res = capture_diff(
                root,
                task,
                baseline_dir=None,
                baseline_files=dict(files),
                current_files=files,
            )
            self.assertEqual(res["source"], "git-head")
            self.assertEqual(res["changed"], ["repo_a/a.py"])
            self.assertIsNone(res["incomplete_reason"])
            sections = guard.parse_unified_diff(res["diff"])
            self.assertEqual(len(sections), 1)
            self.assertEqual(sections[0]["path"], "repo_a/a.py")
            self.assertEqual(sections[0]["added"], [(1, "A = 2")])

    def test_incremental_diff_and_replace_snapshot_dir(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            snap = root / "last-review-files"
            repo.mkdir()
            (repo / "a.py").write_bytes(b"A = 1\n")
            (repo / "b.py").write_bytes(b"B = 1\n")
            task = {"include": ["*.py"]}
            round1_files = _snapshot_files(task, repo)
            replace_snapshot_dir(repo, round1_files, snap)

            # Round 2 edits only b.py; a.py stays identical to round 1
            (repo / "b.py").write_bytes(b"B = 2\n")
            round2_files = _snapshot_files(task, repo)
            inc = capture_incremental_diff(repo, snap, round1_files, round2_files)
            self.assertIsNone(inc["incomplete_reason"])
            self.assertEqual(inc["changed"], ["b.py"])
            sections = guard.parse_unified_diff(inc["diff"])
            self.assertEqual([s["path"] for s in sections], ["b.py"])
            self.assertEqual(sections[0]["added"], [(1, "B = 2")])

            # Replacing snapshot dir drops files deleted from workspace
            (repo / "a.py").unlink()
            round3_files = _snapshot_files(task, repo)
            replace_snapshot_dir(repo, round3_files, snap)
            self.assertFalse((snap / "a.py").exists())
            self.assertTrue((snap / "b.py").is_file())


if __name__ == "__main__":
    unittest.main()
