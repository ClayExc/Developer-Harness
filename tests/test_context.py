import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from harness.context import (
    assemble_context,
    build_python_graph,
    discover_history,
    discover_related_tests,
    extract_keywords,
    format_context_markdown,
    load_context_excerpts,
)


def _write(root: Path, rel: str, content: str) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


class TestBuildPythonGraph(unittest.TestCase):
    def test_imports_callers_symbols_and_syntax_error_resilience(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write(repo, "pkg/__init__.py", "VERSION = '1.0'\nfrom . import a\n")
            _write(
                repo,
                "pkg/a.py",
                "def helper():\n    return 1\n\nasync def fetch_data():\n    return 2\n",
            )
            _write(
                repo,
                "pkg/b.py",
                "from .a import helper\n\nclass Engine:\n    pass\n",
            )
            _write(
                repo,
                "pkg/sub/__init__.py",
                "",
            )
            _write(
                repo,
                "pkg/sub/c.py",
                "from ..b import Engine\nfrom .. import a\n\ndef run():\n    return Engine, a\n",
            )
            _write(
                repo,
                "app.py",
                "import pkg\nfrom pkg import b\nfrom pkg.sub.c import run\n",
            )
            _write(
                repo,
                "broken.py",
                "def oops(:\n    pass\n",
            )
            files = [
                "pkg/__init__.py",
                "pkg/a.py",
                "pkg/b.py",
                "pkg/sub/__init__.py",
                "pkg/sub/c.py",
                "app.py",
                "broken.py",
                "README.md",
            ]
            graph = build_python_graph(repo, files)

            self.assertEqual(graph["imports"]["pkg/__init__.py"], ["pkg/a.py"])
            self.assertEqual(graph["imports"]["pkg/b.py"], ["pkg/a.py"])
            self.assertEqual(graph["imports"]["pkg/sub/c.py"], ["pkg/a.py", "pkg/b.py"])
            self.assertEqual(
                graph["imports"]["app.py"],
                ["pkg/__init__.py", "pkg/b.py", "pkg/sub/c.py"],
            )
            self.assertEqual(graph["imports"]["broken.py"], [])

            self.assertEqual(
                graph["callers"]["pkg/a.py"],
                ["pkg/__init__.py", "pkg/b.py", "pkg/sub/c.py"],
            )
            self.assertEqual(graph["callers"]["pkg/b.py"], ["app.py", "pkg/sub/c.py"])
            self.assertEqual(graph["symbols"]["pkg/a.py"], ["fetch_data", "helper"])
            self.assertEqual(graph["symbols"]["pkg/b.py"], ["Engine"])
            self.assertEqual(graph["symbols"]["broken.py"], [])
            self.assertNotIn("README.md", graph["imports"])


class TestDiscoverRelatedTests(unittest.TestCase):
    def test_discovers_by_ast_import_and_naming_convention(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write(repo, "pkg/billing.py", "def charge():\n    return True\n")
            _write(repo, "pkg/foo.py", "def compute():\n    return 42\n")
            _write(
                repo,
                "tests/test_checkout_flow.py",
                "from pkg.billing import charge\n\ndef test_charge():\n    assert charge()\n",
            )
            _write(repo, "tests/test_foo.py", "def test_placeholder():\n    pass\n")
            _write(repo, "foo_test.py", "def test_alt():\n    pass\n")
            _write(repo, "tests/test_unrelated.py", "def test_other():\n    pass\n")

            files = [
                "pkg/billing.py",
                "pkg/foo.py",
                "tests/test_checkout_flow.py",
                "tests/test_foo.py",
                "foo_test.py",
                "tests/test_unrelated.py",
            ]
            graph = build_python_graph(repo, files)

            billing_tests = discover_related_tests(files, ["pkg/billing.py"], graph)
            self.assertEqual(billing_tests, ["tests/test_checkout_flow.py"])

            foo_tests = discover_related_tests(files, ["pkg/foo.py"], graph)
            self.assertEqual(foo_tests, ["foo_test.py", "tests/test_foo.py"])


class TestAssembleContextAndRoles(unittest.TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.repo = Path(self._tmp.name)
        _write(self.repo, "AGENTS.md", "# Rules\n")
        _write(self.repo, "产品守则.md", "# Constitution\n")
        _write(self.repo, "pkg/__init__.py", "")
        _write(self.repo, "pkg/db.py", "def query_invoice():\n    return []\n")
        _write(
            self.repo,
            "pkg/core.py",
            "from .db import query_invoice\n\ndef calculate_discount(total):\n    return total * 0.9\n",
        )
        _write(
            self.repo,
            "pkg/api.py",
            "from .core import calculate_discount\n\ndef handle_order(total):\n    return calculate_discount(total)\n",
        )
        _write(
            self.repo,
            "tests/test_core.py",
            "from pkg.core import calculate_discount\n\ndef test_discount():\n    assert calculate_discount(10) == 9\n",
        )
        self.files = [
            "pkg/__init__.py",
            "pkg/db.py",
            "pkg/core.py",
            "pkg/api.py",
            "tests/test_core.py",
        ]

    def tearDown(self):
        self._tmp.cleanup()

    def test_role_prioritization(self):
        task = {"requirement": "Adjust discount calculation"}

        dev_ctx = assemble_context(
            self.repo, task, self.files, role="developer", changed_files=["pkg/core.py"]
        )
        self.assertEqual(dev_ctx["dependencies"], ["pkg/db.py"])
        self.assertEqual(dev_ctx["callers"], ["pkg/api.py"])
        self.assertEqual(dev_ctx["related_tests"], ["tests/test_core.py"])
        self.assertEqual(dev_ctx["constraints"], ["AGENTS.md", "产品守则.md"])
        self.assertEqual(
            dev_ctx["selected"],
            ["pkg/core.py", "pkg/db.py", "pkg/api.py", "tests/test_core.py"],
        )

        tester_ctx = assemble_context(
            self.repo, task, self.files, role="tester", changed_files=["pkg/core.py"]
        )
        self.assertEqual(
            tester_ctx["selected"],
            ["pkg/core.py", "tests/test_core.py", "pkg/api.py", "pkg/db.py"],
        )

        reviewer_ctx = assemble_context(
            self.repo, task, self.files, role="reviewer", changed_files=["pkg/core.py"]
        )
        self.assertEqual(
            reviewer_ctx["selected"],
            ["pkg/core.py", "pkg/api.py", "tests/test_core.py", "pkg/db.py"],
        )
        self.assertEqual(set(reviewer_ctx["reasons"]), set(reviewer_ctx["selected"]))

        capped_ctx = assemble_context(
            self.repo, task, self.files, role="reviewer", changed_files=["pkg/core.py"], max_files=2
        )
        self.assertEqual(capped_ctx["selected"], ["pkg/core.py", "pkg/api.py"])

        edge_ctx = assemble_context(
            self.repo, task, self.files, role="edge", changed_files=["pkg/core.py"]
        )
        self.assertEqual(edge_ctx["selected"], reviewer_ctx["selected"])

        inv_ctx = assemble_context(
            self.repo, task, self.files, role="investigator", changed_files=["pkg/core.py"]
        )
        self.assertEqual(
            inv_ctx["selected"],
            ["pkg/core.py", "pkg/db.py", "pkg/api.py", "tests/test_core.py"],
        )

        test_only_ctx = assemble_context(
            self.repo, task, self.files, role="reviewer", changed_files=["tests/test_core.py"]
        )
        self.assertEqual(test_only_ctx["core_files"], ["tests/test_core.py"])
        self.assertEqual(test_only_ctx["dependencies"], ["pkg/core.py"])
        self.assertEqual(test_only_ctx["related_tests"], [])

    def test_pre_coding_keyword_and_symbol_matching(self):
        task = {"requirement": "Fix calculate_discount rounding bug for negative totals"}
        file_hashes = {f: "deadbeef" for f in self.files}
        ctx = assemble_context(self.repo, task, file_hashes, role="developer", changed_files=())
        self.assertIn("pkg/core.py", ctx["core_files"])
        self.assertEqual(ctx["core_files"][0], "pkg/core.py")
        self.assertIn("pkg/db.py", ctx["dependencies"])
        self.assertIn("pkg/api.py", ctx["callers"])
        self.assertIn("tests/test_core.py", ctx["related_tests"])


class TestHistoryKeywordsMarkdownAndExcerpts(unittest.TestCase):
    def test_discover_history_extracts_failure_and_open_blockers(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_dir = root / ".harness" / "task.json"
            plan_dir = root / "plan"
            _write(
                base_dir,
                "20260101T000001.000000Z/result.json",
                json.dumps({
                    "id": "20260101T000001.000000Z",
                    "status": "COMMAND_FAILED",
                    "detail": "命令退出码 1，请检查 command.log",
                    "files": {"pkg/core.py": "h1", "pkg/other.py": "h2"},
                }),
            )
            _write(
                base_dir,
                "20260101T000002.000000Z/result.json",
                json.dumps({
                    "id": "20260101T000002.000000Z",
                    "status": "PASS",
                    "detail": "ok",
                    "files": {"pkg/core.py": "h3"},
                }),
            )
            _write(base_dir, "20260101T000003.000000Z/result.json", "{broken json")
            _write(
                plan_dir,
                "reviews.json",
                json.dumps({
                    "open": {
                        "reviewer-123456789abc": {
                            "role": "reviewer",
                            "reason": "Missing boundary check for empty payload",
                            "revision": "rev1",
                        }
                    },
                    "rounds": [],
                }),
            )

            hist = discover_history(base_dir, plan_dir, ["pkg/core.py", "pkg/new.py"])
            self.assertIsNotNone(hist["recent_failure"])
            self.assertEqual(hist["recent_failure"]["run_id"], "20260101T000001.000000Z")
            self.assertEqual(hist["recent_failure"]["status"], "COMMAND_FAILED")
            self.assertEqual(hist["recent_failure"]["overlap_files"], ["pkg/core.py"])
            self.assertEqual(
                hist["open_blockers"],
                [
                    {
                        "id": "reviewer-123456789abc",
                        "role": "reviewer",
                        "reason": "Missing boundary check for empty payload",
                    }
                ],
            )

    def test_extract_keywords_handles_english_snake_camel_and_chinese(self):
        kw = extract_keywords("修复 guard.py 的 ReviewLedger 和 scan_diff 密钥检测")
        self.assertIn("guard", kw)
        self.assertIn("reviewledger", kw)
        self.assertIn("review", kw)
        self.assertIn("ledger", kw)
        self.assertIn("scan_diff", kw)
        self.assertIn("scan", kw)
        self.assertIn("diff", kw)
        self.assertIn("密钥检测", kw)
        self.assertNotIn("the", kw)

    def test_format_context_markdown_zero_noise_and_populated(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _write(repo, "AGENTS.md", "# rules\n")
            _write(repo, "solo.py", "def alone():\n    return 1\n")
            trivial = assemble_context(
                repo, {"requirement": "touch solo"}, ["solo.py"], changed_files=["solo.py"]
            )
            self.assertEqual(format_context_markdown(trivial), "")

        rich = {
            "callers": ["harness/workflow.py", "harness/agents.py"],
            "dependencies": ["harness/source.py"],
            "related_tests": ["tests/test_guard.py"],
            "constraints": ["AGENTS.md"],
            "history": {
                "recent_failure": {
                    "run_id": "20260101T000001Z",
                    "status": "COMMAND_FAILED",
                    "detail": "exit 1",
                    "overlap_files": ["harness/guard.py"],
                },
                "open_blockers": [
                    {"id": "edge-aaa", "role": "edge", "reason": "Handle empty diff"}
                ],
            },
        }
        md = format_context_markdown(rich)
        self.assertIn("## 关联上下文（依赖、调用方与测试）", md)
        self.assertIn("`harness/workflow.py`", md)
        self.assertIn("`harness/source.py`", md)
        self.assertIn("`tests/test_guard.py`", md)
        self.assertIn("`AGENTS.md`", md)
        self.assertIn("20260101T000001Z", md)
        self.assertIn("Handle empty diff", md)

    def test_load_context_excerpts_respects_budget_and_safety(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _write(repo, "a.py", "A" * 500)
            _write(repo, "b.py", "B" * 500)
            _write(repo, ".env", "SECRET=do_not_read")
            _write(Path(tmp), "outside.py", "OUTSIDE")

            excerpts = load_context_excerpts(
                repo,
                ["a.py", "b.py", ".env", "../outside.py", "missing.py"],
                max_total_chars=250,
                max_per_file=150,
            )
            self.assertEqual(list(excerpts.keys()), ["a.py", "b.py"])
            self.assertLessEqual(len(excerpts["a.py"]), 150)
            self.assertLessEqual(sum(len(v) for v in excerpts.values()), 250)
            self.assertIn("...[truncated]", excerpts["a.py"])
            self.assertNotIn(".env", excerpts)
            self.assertNotIn("../outside.py", excerpts)


class TestRealRepoSmoke(unittest.TestCase):
    def test_developer_harness_guard_change_discovers_callers_and_tests(self):
        repo = Path(__file__).resolve().parent.parent
        files = sorted(
            p.relative_to(repo).as_posix()
            for folder in ("harness", "tests")
            for p in (repo / folder).rglob("*.py")
            if "__pycache__" not in p.parts
        )
        ctx = assemble_context(
            repo,
            {"requirement": "加强 guard.py 的密钥扫描规则"},
            files,
            role="reviewer",
            changed_files=["harness/guard.py"],
        )
        self.assertIn("harness/workflow.py", ctx["callers"])
        self.assertIn("harness/agents.py", ctx["callers"])
        self.assertIn("tests/test_guard.py", ctx["related_tests"])
        expected_constraints = [n for n in ("AGENTS.md", "产品守则.md") if (repo / n).is_file()]
        self.assertEqual(ctx["constraints"], expected_constraints)
        self.assertEqual(ctx["selected"][0], "harness/guard.py")

        md = format_context_markdown(ctx)
        self.assertIn("## 关联上下文（依赖、调用方与测试）", md)
        self.assertIn("`harness/workflow.py`", md)
        self.assertIn("`harness/agents.py`", md)
        self.assertIn("`tests/test_guard.py`", md)


if __name__ == "__main__":
    unittest.main()
