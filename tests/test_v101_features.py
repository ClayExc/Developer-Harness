"""Tests for v1.0.1 features: diff coverage honesty, polyglot context/bootstrap, --changes, and GitHub summary."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from harness import bootstrap, context, diffing, integrations, summary
from harness.runner import read, run, save
from harness.workflow import Workflow


def _git(repo: Path, *args: str) -> None:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    proc = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


class DiffHonestyTests(unittest.TestCase):
    def test_pack_diff_prioritizes_guard_and_source_over_lockfile(self):
        lock_body = "\n".join(f"+lock_line_{i} = {'x' * 60}" for i in range(60))
        src_body = "+def charge(amount):\n+    return amount\n"
        guard_body = "+API_KEY = 'sk-test'\n"
        diff_text = (
            f"diff --git a/package-lock.json b/package-lock.json\n"
            f"--- a/package-lock.json\n+++ b/package-lock.json\n@@ -1 +1,60 @@\n{lock_body}\n"
            f"diff --git a/src/billing.py b/src/billing.py\n"
            f"--- a/src/billing.py\n+++ b/src/billing.py\n@@ -1 +1,2 @@\n{src_body}"
            f"diff --git a/src/config.py b/src/config.py\n"
            f"--- a/src/config.py\n+++ b/src/config.py\n@@ -1 +1 @@\n{guard_body}"
        )
        cov = diffing.pack_diff_for_review(
            diff_text,
            max_chars=1000,
            guard_report={"blocking": [{"path": "src/config.py"}], "warnings": []},
        )
        self.assertTrue(cov["is_partial"])
        self.assertEqual(cov["included_files"], ["src/config.py", "src/billing.py"])
        self.assertEqual(cov["omitted_files"], ["package-lock.json"])
        self.assertEqual(cov["omitted_code_files"], [])

    def test_review_chunks_medium_diff_and_blocks_excessive_unreviewed_code(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "tests").mkdir(parents=True)
            for i in range(6):
                (repo / f"mod_{i}.py").write_text(f"V = {i}\n", encoding="utf-8")
            (repo / "tests" / "test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            task_path = repo / "task.json"
            save(task_path, {
                "requirement": "大重构诚实门禁测试",
                "project": ".",
                "include": ["*.py", "tests/**/*.py"],
                "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "require_count": True,
            })
            flow = Workflow(task_path)
            flow.plan()
            for i in range(6):
                body = "".join(f"ITEM_{i}_{j} = '{'a' * 60}'\n" for j in range(110))
                (repo / f"mod_{i}.py").write_text(body, encoding="utf-8")
            run(task_path)

            seen_calls = []

            class MockProvider:
                name = "mock"
                def __call__(self, role, prompt):
                    seen_calls.append(role)
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "reviewed chunk"}

            guide = flow.review(provider=MockProvider())
            review_md = guide.read_text(encoding="utf-8")
            self.assertIn("PARTIAL_DIFF", review_md)
            rec = read(guide.parent / "review.json")
            self.assertEqual(rec["verdict"], "changes")
            self.assertIn("PARTIAL_DIFF", rec["note"])
            self.assertEqual(rec["diff_coverage"]["chunks_reviewed"], diffing.MAX_REVIEW_DIFF_CHUNKS)
            self.assertTrue(rec["diff_coverage"]["partial_diff"])
            self.assertTrue(rec["diff_coverage"]["unreviewed_code_files"])
            # 2 roles x 3 chunks = 6 calls
            self.assertEqual(len(seen_calls), 6)


class PolyglotContextAndBootstrapTests(unittest.TestCase):
    def test_ts_go_rust_code_graph_and_related_tests(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            # TypeScript files
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "auth.ts").write_text(
                "export function verifyToken(t: string) { return t.length > 0; }\n", encoding="utf-8"
            )
            (repo / "src" / "server.ts").write_text(
                "import { verifyToken } from './auth';\nexport const handle = () => verifyToken('x');\n",
                encoding="utf-8",
            )
            (repo / "src" / "auth.test.ts").write_text(
                "import { verifyToken } from './auth';\ntest('ok', () => verifyToken('a'));\n",
                encoding="utf-8",
            )
            # Go files
            (repo / "pkg" / "cache").mkdir(parents=True)
            (repo / "pkg" / "cache" / "store.go").write_text(
                "package cache\nfunc Get(k string) string { return k }\n", encoding="utf-8"
            )
            (repo / "pkg" / "cache" / "store_test.go").write_text(
                "package cache\nfunc TestGet() {}\n", encoding="utf-8"
            )
            (repo / "cmd").mkdir(parents=True)
            (repo / "cmd" / "main.go").write_text(
                'package main\nimport "example.com/app/pkg/cache"\nfunc main() { _ = cache.Get("a") }\n',
                encoding="utf-8",
            )
            # Rust files
            (repo / "crates" / "src").mkdir(parents=True)
            (repo / "src" / "parser.rs").write_text("pub fn parse_input() {}\n", encoding="utf-8")
            (repo / "src" / "lib.rs").write_text("mod parser;\npub fn run() { parser::parse_input(); }\n", encoding="utf-8")

            files = [
                "src/auth.ts", "src/server.ts", "src/auth.test.ts",
                "pkg/cache/store.go", "pkg/cache/store_test.go", "cmd/main.go",
                "src/parser.rs", "src/lib.rs",
            ]
            graph = context.build_code_graph(repo, files)
            self.assertIn("src/auth.ts", graph["imports"]["src/server.ts"])
            self.assertIn("src/server.ts", graph["callers"]["src/auth.ts"])
            self.assertIn("verifyToken", graph["symbols"]["src/auth.ts"])
            self.assertIn("src/auth.test.ts", context.discover_related_tests(files, ["src/auth.ts"], graph))

            self.assertIn("pkg/cache/store.go", graph["imports"]["cmd/main.go"])
            self.assertIn("pkg/cache/store_test.go", context.discover_related_tests(files, ["pkg/cache/store.go"], graph))
            self.assertIn("Get", graph["symbols"]["pkg/cache/store.go"])

            self.assertIn("src/parser.rs", graph["imports"]["src/lib.rs"])
            self.assertIn("src/lib.rs", graph["callers"]["src/parser.rs"])

    def test_tests_ran_parses_go_rust_and_node(self):
        go_out = "=== RUN   TestA\n--- PASS: TestA (0.00s)\n=== RUN   TestB\n--- PASS: TestB (0.00s)\nPASS\nok  \tpkg/a\t0.01s\n"
        self.assertEqual(integrations.tests_ran(go_out), 2)
        rust_out = "running 3 tests\ntest result: ok. 3 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
        self.assertEqual(integrations.tests_ran(rust_out), 3)
        node_out = "ℹ tests 4\nℹ pass 4\nℹ fail 0\n"
        self.assertEqual(integrations.tests_ran(node_out), 4)

    def test_bootstrap_infers_root_python_go_node_rust_and_directory_target(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            # Root-level Python tests (no tests/ subdir)
            py_repo = base / "py-flat"
            py_repo.mkdir()
            (py_repo / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            (py_repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_a(self): self.assertEqual(add(1,2), 3)\n",
                encoding="utf-8",
            )
            py_task = bootstrap.infer_project_task(py_repo)
            self.assertIn("*.py", py_task["include"])
            self.assertIn("unittest", py_task["command"])

            # Go repo
            go_repo = base / "go-proj"
            go_repo.mkdir()
            (go_repo / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
            go_task = bootstrap.infer_project_task(go_repo)
            self.assertEqual(go_task["command"], ["go", "test", "-v", "./..."])

            # Node repo
            node_repo = base / "node-proj"
            node_repo.mkdir()
            (node_repo / "package.json").write_text('{"name":"demo","scripts":{"test":"vitest run"}}', encoding="utf-8")
            node_task = bootstrap.infer_project_task(node_repo)
            self.assertEqual(node_task["command"], ["npm", "test"])

            # Rust repo
            rs_repo = base / "rs-proj"
            rs_repo.mkdir()
            (rs_repo / "Cargo.toml").write_text('[package]\nname="demo"\nversion="0.1.0"\n', encoding="utf-8")
            rs_task = bootstrap.infer_project_task(rs_repo)
            self.assertEqual(rs_task["command"], ["cargo", "test"])

            # Directory target resolution finds task.json inside dir
            demo_dir = base / "demo-dir"
            demo_dir.mkdir()
            save(demo_dir / "task.json", {
                "requirement": "dir demo",
                "project": ".",
                "include": ["*.py"],
                "command": ["{python}", "-m", "unittest"],
            })
            resolved, kind = bootstrap.resolve_task(demo_dir, cwd=base)
            self.assertEqual(resolved, (demo_dir / "task.json").resolve())
            self.assertEqual(kind, "single-task")


class ChangesScanAndGithubSummaryTests(unittest.TestCase):
    def test_run_changes_detects_callers_and_writes_github_summary(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "tests").mkdir(parents=True)
            (repo / "core.py").write_text("def double(x): return x * 2\n", encoding="utf-8")
            (repo / "service.py").write_text("from core import double\ndef run(x): return double(x)\n", encoding="utf-8")
            (repo / "tests" / "test_core.py").write_text(
                "import unittest\nfrom core import double\n"
                "class T(unittest.TestCase):\n    def test_double(self): self.assertEqual(double(3), 6)\n",
                encoding="utf-8",
            )
            _git(repo, "init")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            (repo / "core.py").write_text("def double(x): return x + x\n", encoding="utf-8")
            task_path = repo / "task.json"
            save(task_path, {
                "requirement": "改动扫描与 GitHub Summary 验证",
                "project": ".",
                "include": ["*.py", "tests/**/*.py"],
                "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                "require_count": True,
                "acceptance": [{"id": "AC-1", "title": "double 返回二倍", "tests": ["test_double"]}],
            })

            summary_file = Path(tmp) / "step-summary.md"
            repo_root = str(Path(__file__).resolve().parent.parent)
            env = dict(os.environ, GITHUB_STEP_SUMMARY=str(summary_file), PYTHONPATH=repo_root)
            proc = subprocess.run(
                [sys.executable, "-m", "harness", "run", str(repo), "--changes", "--github-summary"],
                cwd=repo,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(summary_file.is_file())
            md = summary_file.read_text(encoding="utf-8")
            self.assertIn("✅ PASS", md)
            self.assertIn("当前改动与门禁扫描", md)
            self.assertIn("core.py", md)
            self.assertIn("service.py", md)
            self.assertIn("需求验收矩阵", md)


if __name__ == "__main__":
    unittest.main()
