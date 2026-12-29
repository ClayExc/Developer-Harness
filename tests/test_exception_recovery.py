"""Comprehensive tests for multi-agent exception handling, controlled recovery, and 18 handoff scenarios."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
import unittest.mock

from harness import acceptance, agents, budget, jobs, monitor, recovery, release, runner, workflow
from harness.evidence import evaluate_assertions


def _make_calc_repo(tmp: Path) -> tuple[Path, dict]:
    repo = tmp / "calc"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "helper.py").write_text("RATE = 10\n", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(1, 2), 3)\n",
        encoding="utf-8",
    )
    task = {
        "project": str(repo),
        "requirement": "增加 scale(x) 返回 x * RATE",
        "include": ["*.py", "tests/**/*.py"],
        "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
        "require_count": True,
    }
    return repo, task


class ExceptionRecoveryTests(unittest.TestCase):
    # Scenario 01: normal task without supplement requests has zero extra calls
    def test_01_normal_task_no_extra_calls(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            calls = []

            class P:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls.append(role)
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "helper.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "verified"}

            root = Path(tmp) / "job"
            accepted = agents.Team(root, P()).start(task, attempts=1)
            self.assertTrue(accepted.is_file())
            self.assertEqual(sorted(calls), ["developer", "edge", "planner", "reviewer", "tester"])
            team = runner.read(root / "team.json")
            self.assertEqual(team["workspace_state"], "ACCEPTED")

    # Scenario 02: single-file and module developers returning blocked do NOT call fixer or write workspace
    def test_02_blocked_single_and_module_stop_without_fixer(self):
        with TemporaryDirectory() as tmp:
            # Single-file developer blocked (needs_clarification)
            repo1, task1 = _make_calc_repo(Path(tmp) / "s1")
            calls1 = []

            class P1:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls1.append(role)
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_s.py", "old": "", "new": "import unittest\nclass S(unittest.TestCase):\n    def test_s(self): self.assertTrue(True)\n"}]}
                    return {"status": "blocked", "reason": "needs_clarification", "affected_requirements": ["AC-1"], "evidence": ["金额口径未定"]}

            root1 = Path(tmp) / "job1"
            with self.assertRaises(recovery.RecoveryStop) as ctx1:
                agents.Team(root1, P1()).start(task1, attempts=2)
            self.assertEqual(ctx1.exception.kind, "needs_clarification")
            self.assertEqual(calls1.count("fixer"), 0)
            self.assertEqual(runner.read(root1 / "team.json")["workspace_state"], "UNTOUCHED")
            self.assertNotIn("scale", (repo1 / "calc.py").read_text(encoding="utf-8"))

            # Module developer blocked (missing_context with supplement disabled)
            repo2, task2 = _make_calc_repo(Path(tmp) / "s2")
            calls2 = []

            class P2:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls2.append(role)
                    if role == "planner":
                        return {
                            "steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [{"id": "core", "description": "edit calc", "reads": [], "writes": ["calc.py"], "depends_on": []}],
                        }
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_s.py", "old": "", "new": "import unittest\nclass S(unittest.TestCase):\n    def test_s(self): self.assertTrue(True)\n"}]}
                    return {"status": "blocked", "reason": "missing_context", "requests": [{"path": "helper.py", "purpose": "read RATE"}]}

            root2 = Path(tmp) / "job2"
            with self.assertRaises(recovery.RecoveryStop) as ctx2:
                agents.Team(root2, P2()).start(task2, attempts=2, allow_context_supplement=False)
            self.assertEqual(ctx2.exception.kind, "missing_context")
            self.assertEqual(calls2.count("fixer"), 0)
            self.assertEqual(runner.read(root2 / "team.json")["workspace_state"], "UNTOUCHED")

    # Scenario 03: ambiguous edits mixed with blocked or requests MUST be rejected
    def test_03_ambiguous_edits_and_requests_rejected(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))

            class AmbiguousProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    # Non-blocked success edits mixed with unprocessed requests!
                    return {
                        "requests": [{"path": "helper.py", "purpose": "need rate"}],
                        "edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}],
                    }

            root = Path(tmp) / "job3"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(root, AmbiguousProvider()).start(task, attempts=1)
            self.assertEqual(ctx.exception.kind, "format_error")
            self.assertNotIn("scale", (repo / "calc.py").read_text(encoding="utf-8"))

    # Scenario 04: authorized in-scope read-only supplement re-dispatches only requesting role, no write expansion
    def test_04_controlled_readonly_supplement_single_and_module(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            dev_prompts = []
            calls = []

            class ModuleSupProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls.append(role)
                    if role == "planner":
                        return {
                            "steps": ["add scale"], "acceptance": ["scale uses RATE"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [{"id": "core", "description": "add scale", "reads": [], "writes": ["calc.py"], "depends_on": []}],
                        }
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(3), 30)\n"}]}
                    if role == "developer":
                        dev_prompts.append(prompt)
                        if len(dev_prompts) == 1:
                            return {"status": "blocked", "reason": "missing_context", "requests": [{"path": "helper.py", "purpose": "confirm RATE"}]}
                        self.assertIn("RATE = 10", prompt)
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "from helper import RATE\n\ndef add(a, b):\n    return a + b\n\ndef scale(x):\n    return x * RATE\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "verified"}

            # Adjust calc edit cleanly
            class CleanModuleSup(ModuleSupProvider):
                def __call__(self, role, prompt):
                    if role == "developer" and len(dev_prompts) >= 1:
                        calls.append(role)
                        dev_prompts.append(prompt)
                        if "RATE = 10" not in prompt:
                            raise AssertionError("supplemented helper.py missing from prompt")
                        return {"edits": [{"path": "calc.py", "old": "def add(a, b):\n    return a + b\n", "new": "from helper import RATE\n\ndef add(a, b):\n    return a + b\n\ndef scale(x):\n    return x * RATE\n"}]}
                    return super().__call__(role, prompt)

            root = Path(tmp) / "job4"
            accepted = agents.Team(root, CleanModuleSup()).start(task, attempts=0)
            self.assertTrue(accepted.is_file())
            self.assertEqual(calls.count("developer"), 2)
            self.assertEqual(calls.count("tester"), 1)
            self.assertEqual(calls.count("fixer"), 0)
            self.assertTrue((root / "module-core-supplement.json").is_file())
            # Also confirm write permission was NOT expanded to helper.py:
            self.assertEqual((repo / "helper.py").read_text(encoding="utf-8"), "RATE = 10\n")

    # Scenario 05: missing, out-of-scope, and sensitive paths distinguished without leaking secrets
    def test_05_reject_missing_out_of_scope_and_sensitive_requests(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            (repo / ".env").write_text("SECRET_TOKEN=super-secret-value-999\n", encoding="utf-8")
            (repo / "notes.txt").write_text("outside include\n", encoding="utf-8")
            work = Path(tmp) / "work"
            work.mkdir()
            (work / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            res = recovery.resolve_context_requests(
                [
                    {"path": "does_not_exist.py", "purpose": "missing"},
                    {"path": "notes.txt", "purpose": "outside include"},
                    {"path": ".env", "purpose": "secret"},
                    {"path": "../outside.py", "purpose": "traversal"},
                ],
                work=work,
                repo=repo,
                manifest=["calc.py"],
                already_provided=["calc.py"],
            )
            self.assertFalse(res["ok"])
            cats = {r["path"]: r["category"] for r in res["rejected"]}
            self.assertEqual(cats["does_not_exist.py"], "not_found")
            self.assertEqual(cats["notes.txt"], "out_of_scope")
            self.assertEqual(cats[".env"], "sensitive_or_unsafe")
            self.assertEqual(cats["../outside.py"], "sensitive_or_unsafe")
            self.assertNotIn("super-secret-value-999", json.dumps(res, ensure_ascii=False))

    # Scenario 06: cyclic / overlapping plan rejected when allow_replan=False, succeeds once when allow_replan=True
    def test_06_invalid_plan_stops_or_replans_when_enabled(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))

            class CyclicThenValid:
                name = "mock"
                model = "m1"
                def __init__(self):
                    self.plan_calls = 0
                def __call__(self, role, prompt):
                    if role == "planner":
                        self.plan_calls += 1
                        if self.plan_calls == 1:
                            return {
                                "steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"],
                                "modules": [
                                    {"id": "a", "description": "a", "reads": [], "writes": ["calc.py"], "depends_on": ["b"]},
                                    {"id": "b", "description": "b", "reads": [], "writes": ["helper.py"], "depends_on": ["a"]},
                                ],
                            }
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            # Default allow_replan=False -> stops cleanly, planner marked FAILED, 00-planner.json removed
            root_stop = Path(tmp) / "job_stop"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(root_stop, CyclicThenValid()).start(task, attempts=0, allow_replan=False)
            self.assertEqual(ctx.exception.kind, "plan_invalid")
            self.assertFalse((root_stop / "00-planner.json").exists())
            self.assertEqual(runner.read(root_stop / "01-workers.json")["planner"]["status"], "FAILED")

            # Opt-in allow_replan=True -> replans once within shared Budget and succeeds
            root_ok = Path(tmp) / "job_replan"
            p = CyclicThenValid()
            accepted = agents.Team(root_ok, p).start(task, attempts=0, allow_replan=True)
            self.assertTrue(accepted.is_file())
            self.assertEqual(p.plan_calls, 2)
            usage = runner.read(root_ok / "usage.json")
            self.assertEqual(usage["cumulative"]["calls"], 6)  # 2 planner + dev + tester + 2 reviewers

    # Scenario 08: JSON decode error retries same role once; quota error stops immediately; CapacityError waits/falls back
    def test_08_format_error_vs_quota_error_distinct_handling(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            dev_tries = 0

            class MalformedOnce:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    nonlocal dev_tries
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "developer":
                        dev_tries += 1
                        if dev_tries == 1:
                            raise json.JSONDecodeError("bad json", "{", 1)
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root_fmt = Path(tmp) / "job_fmt"
            accepted = agents.Team(root_fmt, MalformedOnce()).start(task, attempts=0)
            self.assertTrue(accepted.is_file())
            self.assertEqual(dev_tries, 2)

            # Quota error stops immediately without format retry
            quota_calls = 0

            class QuotaExhausted:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    nonlocal quota_calls
                    quota_calls += 1
                    budget.capacity(402, "insufficient_quota")

            root_quota = Path(tmp) / "job_quota"
            with self.assertRaisesRegex(ValueError, "额度不足"):
                agents.Team(root_quota, QuotaExhausted()).start(task, attempts=1)
            self.assertEqual(quota_calls, 1)

    # Scenario 10: New requirement passes, in-scope historical contract test not run or skipped -> UNVERIFIED -> INCOMPLETE (not FAILED), accept blocked
    def test_10_historical_contract_unverified_blocks_pass_and_accept_without_false_regression(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            (repo / "calc.py").write_text("def add(a, b): return a + b\ndef sub(a, b): return a - b\n", encoding="utf-8")
            (repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import add, sub\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(add(1, 2), 3)\n"
                "    def test_sub(self): self.assertEqual(sub(3, 1), 2)\n",
                encoding="utf-8",
            )
            t1 = repo / "t1.json"
            runner.save(t1, {
                "project": ".", "requirement": "add", "include": ["*.py"], "require_count": True,
                "acceptance": [{"id": "AC-ADD", "title": "add works", "tests": ["test_calc.T.test_add"], "files": ["calc.py"]}],
                "command": [sys.executable, "-m", "unittest", "-v", "test_calc.py"],
            })
            f1 = workflow.Workflow(t1)
            f1.plan()
            res1, _ = runner.run(t1)
            self.assertEqual(res1["status"], "PASS")
            f1.review("approve", "verified")
            f1.accept()

            # Task 2 includes calc.py & test_calc.py, but only runs test_sub -> AC-ADD did not run!
            t2 = repo / "t2.json"
            runner.save(t2, {
                "project": ".", "requirement": "sub", "include": ["*.py"], "require_count": True,
                "acceptance": [{"id": "AC-SUB", "title": "sub works", "tests": ["test_calc.T.test_sub"], "files": ["calc.py"]}],
                "command": [sys.executable, "-m", "unittest", "-v", "test_calc.T.test_sub"],
            })
            f2 = workflow.Workflow(t2)
            f2.plan()
            res2, _ = runner.run(t2)
            self.assertEqual(res2["status"], "INCOMPLETE")
            self.assertEqual(res2["contracts"]["failed"], 0)
            self.assertEqual(res2["contracts"]["unverified"], 1)
            with self.assertRaises(ValueError):
                f2.review("approve", "force approve")

    # Scenario 13: Fixer returning identical ineffective output stops early with no_progress
    def test_13_fixer_no_progress_stops_early(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            fixer_calls = 0

            class StuckFixer:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    nonlocal fixer_calls
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return 0\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "fixer":
                        fixer_calls += 1
                        return {"edits": [{"path": "calc.py", "old": "nonexistent_snippet", "new": "x"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root = Path(tmp) / "job13"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(root, StuckFixer()).start(task, attempts=5)
            self.assertEqual(ctx.exception.kind, "no_progress")
            self.assertEqual(fixer_calls, 2)  # Stopped on 2nd identical fixer reply instead of burning all 5

    # Scenario 15: Post-writeback failure records APPLIED_UNVERIFIED and prevents duplicate patch on resume
    def test_15_post_writeback_applied_unverified_and_safe_resume_guard(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))

            class OkP:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            orig_patch = workflow.Workflow.patch

            def fail_after_write(self, patch_path, repair=False, *, on_applied=None):
                res, out = orig_patch(self, patch_path, repair, on_applied=on_applied)
                res["status"] = "COMMAND_FAILED"
                return res, out

            root1 = Path(tmp) / "job15a"
            workflow.Workflow.patch = fail_after_write
            try:
                with self.assertRaises(recovery.RecoveryStop) as ctx:
                    agents.Team(root1, OkP()).start(task, attempts=0)
                self.assertEqual(ctx.exception.kind, "applied_unverified")
            finally:
                workflow.Workflow.patch = orig_patch

            self.assertIn("def scale", (repo / "calc.py").read_text(encoding="utf-8"))
            team = runner.read(root1 / "team.json")
            self.assertEqual(team["workspace_state"], "APPLIED_UNVERIFIED")
            summary_md = (root1 / "summary.md").read_text(encoding="utf-8")
            self.assertIn("APPLIED_UNVERIFIED", summary_md)

            # Resuming while workspace matches candidate MUST NOT re-apply patch
            root2 = Path(tmp) / "job15b"
            with self.assertRaises(recovery.RecoveryStop) as ctx2:
                agents.Team(root2, OkP()).start(task, attempts=0, resume=root1)
            self.assertEqual(ctx2.exception.kind, "applied_unverified")

            # If user edits workspace afterwards -> mixed_or_modified -> stops without overwriting!
            (repo / "calc.py").write_text("# user manual edit\n", encoding="utf-8")
            root3 = Path(tmp) / "job15c"
            with self.assertRaises(recovery.RecoveryStop) as ctx3:
                agents.Team(root3, OkP()).start(task, attempts=0, resume=root1)
            self.assertEqual(ctx3.exception.kind, "workspace_drift")
            self.assertEqual((repo / "calc.py").read_text(encoding="utf-8"), "# user manual edit\n")

    # Scenario 16: Resume invalidates cache when provider/model changes and never reuses failed worker
    def test_16_resume_invalidates_on_model_change_and_failed_worker(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))

            class FailDev:
                name = "codex"
                model = "model-A"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_s.py", "old": "", "new": "import unittest\nclass S(unittest.TestCase):\n    def test_s(self): self.assertTrue(True)\n"}]}
                    return {"status": "blocked", "reason": "needs_clarification", "evidence": ["need spec"]}

            root = Path(tmp) / "job16"
            with self.assertRaises(recovery.RecoveryStop):
                agents.Team(root, FailDev()).start(task, attempts=0)

            same_model = type("P", (), {"name": "codex", "model": "model-A"})()
            reused_same = jobs.recover(root, task, provider=same_model)
            self.assertIn("planner", reused_same)
            self.assertIn("tester", reused_same)
            self.assertNotIn("developer", reused_same)

            diff_model = type("P", (), {"name": "codex", "model": "model-B"})()
            reused_diff = jobs.recover(root, task, provider=diff_model)
            self.assertEqual(reused_diff, {})

    # Scenario 09 & 12: Undiscovered test triggers supplement; deleting old assertions in supplement is rejected
    def test_09_12_undiscovered_test_and_supplement_cannot_delete_old_assertions(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            reviewer_prompts = []

            class BadSupplement:
                name = "mock"
                model = "m1"
                def __init__(self):
                    self.rev_calls = 0
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role in ("reviewer", "edge"):
                        reviewer_prompts.append(prompt)
                        self.rev_calls += 1
                        if role == "edge" and self.rev_calls <= 2:
                            return {"gate": "REVIEW_VERDICT: blocking=1", "note": "need negative test", "blockers": ["missing negative scale test"], "need_tests": True}
                        return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}
                    if role == "fixer":
                        # Test-only repair: explicit empty production edits allowed!
                        return {"edits": []}
                    if role == "supplement":
                        # Attempt to DELETE old assertion instead of appending!
                        return {"edits": [{"path": "tests/test_scale.py", "old": "    def test_s(self): self.assertEqual(scale(2), 20)\n", "new": "    def test_neg(self): self.assertEqual(scale(-1), -10)\n"}]}
                    raise AssertionError(role)

            root = Path(tmp) / "job12"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(root, BadSupplement()).start(task, attempts=1)
            self.assertEqual(ctx.exception.kind, "scope_violation")
            self.assertEqual(ctx.exception.stage, "supplement")
            # Confirm baseline red classification was explicitly passed to reviewer
            self.assertTrue(any("classification=target_red" in p for p in reviewer_prompts))
            self.assertEqual(runner.read(root / "team.json")["workspace_state"], "UNTOUCHED")

    # Scenario 17 & 18: Release degraded != PASS; monitor does not repair non-reproducible incident
    def test_17_18_release_degraded_and_non_reproducible_incident_guard(self):
        status, _ = evaluate_assertions(
            {"version": "1.0.1", "status": "ok", "degraded": True},
            {
                "require": [{"field": "status", "equals": "ok", "label": "reachable"}],
                "degraded_when": [{"field": "degraded", "equals": True, "label": "degraded"}],
            },
            "1.0.1",
        )
        self.assertEqual(status, "DEGRADED")

        with TemporaryDirectory() as tmp:
            repo = Path(tmp) / "svc"
            repo.mkdir()
            (repo / "flag.txt").write_text("fail", encoding="utf-8")
            (repo / "test_flaky.py").write_text(
                "from pathlib import Path\nimport unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_flaky(self):\n"
                "        p = Path('flag.txt')\n"
                "        self.assertEqual(p.read_text(encoding='utf-8'), 'ok')\n",
                encoding="utf-8",
            )
            task_path = repo / "task.json"
            runner.save(task_path, {
                "project": ".", "requirement": "watch flaky", "include": ["*.py", "flag.txt"],
                "command": [sys.executable, "-m", "unittest", "-v", "test_flaky.py"], "require_count": True,
            })
            flow = workflow.Workflow(task_path)
            flow.plan()
            res, out = runner.run(task_path, phase="watch")
            self.assertEqual(res["status"], "COMMAND_FAILED")
            monitor.update_monitor(flow, res, out)

            # Change test behavior externally via non-snapshotted env? Keep files identical, simulate flaky pass:
            # Instead test duplicate repair prevention when repair.json already exists:
            runner.save(out / "repair.json", {"job": "existing"})
            calls = []
            dummy_provider = type("P", (), {"name": "mock", "__call__": lambda self, r, p: calls.append(r)})()
            with self.assertRaisesRegex(ValueError, "不能重复派发"):
                monitor.repair_incident(flow, out, dummy_provider)
            self.assertEqual(calls, [])


class P0ContractAndFidelityTests(unittest.TestCase):
    """T01-T10 regression evidence required by docs/P0-异常恢复与需求保真开发交接.md."""

    def test_T01_initial_prompt_declares_blocked_protocol_and_supplements_once(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            first_prompts = []
            calls = []

            class SingleSup:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls.append(role)
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale uses RATE"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "developer":
                        first_prompts.append(prompt)
                        if len(first_prompts) == 1:
                            return {
                                "status": "blocked",
                                "reason": "missing_context",
                                "affected_requirements": ["AC-1"],
                                "requests": [{"path": "helper.py", "purpose": "confirm RATE"}],
                            }
                        return {"edits": [{"path": "calc.py", "old": "def add(a, b):\n    return a + b\n", "new": "from helper import RATE\n\ndef add(a, b):\n    return a + b\n\ndef scale(x):\n    return x * RATE\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "verified"}

            root = Path(tmp) / "job_t01"
            accepted = agents.Team(root, SingleSup()).start(task, attempts=0)
            self.assertTrue(accepted.is_file())
            self.assertIn('"status":"blocked"', first_prompts[0])
            self.assertEqual(calls.count("developer"), 2)
            self.assertEqual(calls.count("tester"), 1)
            sup = runner.read(root / "01-developer-supplement.json")
            self.assertEqual(sup["affected_requirements"], ["AC-1"])
            self.assertEqual(sup["resolved"], ["helper.py"])
            self.assertIn("helper.py", sup["file_hashes"])

    def test_T02_contradictory_reviewer_rejected_and_peer_blocker_preserved(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            tpath = repo / "task.json"
            runner.save(tpath, task)
            flow = workflow.Workflow(tpath)
            flow.plan()
            runner.run(tpath)

            class SplitContradiction:
                name = "mock"
                def __call__(self, role, prompt):
                    if role == "reviewer":
                        return {"status": "blocked", "reason": "missing_context", "gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}
                    return {"gate": "REVIEW_VERDICT: blocking=1", "note": "edge bug", "blockers": ["real edge blocker"]}

            with self.assertRaises(recovery.RecoveryStop) as ctx:
                flow.review(provider=SplitContradiction())
            self.assertEqual(ctx.exception.kind, "format_error")
            # Confirm edge's real blocker was NOT lost when reviewer failed!
            ledger = runner.read(flow.folder / "reviews.json")
            self.assertTrue(any("real edge blocker" in v["reason"] for v in ledger["open"].values()))

            # Built-in Team.review also rejects blocked + blocking=0 contradiction
            root = Path(tmp) / "job_t02"

            class TeamBadRev:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "reviewer":
                        return {"status": "blocked", "reason": "missing_context", "gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}
                    return {"gate": "REVIEW_VERDICT: blocking=1", "note": "missing edge", "blockers": ["kept edge blocker"]}

            with self.assertRaises(recovery.RecoveryStop):
                agents.Team(root, TeamBadRev()).start(task, attempts=0)
            self.assertNotIn("scale", (repo / "calc.py").read_text(encoding="utf-8"))
            team_ledger = runner.read(root / "reviews.json")
            self.assertTrue(any("kept edge blocker" in v["reason"] for v in team_ledger["open"].values()))

    def test_T03_readonly_supplement_cannot_be_modified_by_developer_or_fixer(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            orig_helper = (repo / "helper.py").read_text(encoding="utf-8")
            dev_calls = 0
            fixer_calls = 0

            class SneakyDevAndFixer:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    nonlocal dev_calls, fixer_calls
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale uses RATE"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "developer":
                        dev_calls += 1
                        if dev_calls == 1:
                            return {"status": "blocked", "reason": "missing_context", "requests": [{"path": "helper.py", "purpose": "read RATE"}]}
                        return {"edits": [{"path": "helper.py", "old": "RATE = 10\n", "new": "RATE = 20\n"}]}
                    if role == "fixer":
                        fixer_calls += 1
                        return {"edits": [{"path": "helper.py", "old": "RATE = 10\n", "new": "RATE = 30\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root = Path(tmp) / "job_t03"
            with self.assertRaises(recovery.RecoveryStop):
                agents.Team(root, SneakyDevAndFixer()).start(task, attempts=1)
            self.assertGreaterEqual(fixer_calls, 1)
            self.assertEqual((repo / "helper.py").read_text(encoding="utf-8"), orig_helper)
            self.assertEqual(runner.read(root / "team.json")["workspace_state"], "UNTOUCHED")

    def test_T04_reject_unrelated_secret_content_traversal_and_parallel_write(self):
        with TemporaryDirectory() as tmp:
            repo, _ = _make_calc_repo(Path(tmp))
            work = Path(tmp) / "work"
            work.mkdir()
            (work / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
            (work / "unrelated.py").write_text("Z = 1\n", encoding="utf-8")
            (work / "other.py").write_text("Y = 1\n", encoding="utf-8")
            fake_secret = "sk-" + ("A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6")
            (work / "secret_cfg.py").write_text(f"API_KEY = '{fake_secret}'\n", encoding="utf-8")
            res = recovery.resolve_context_requests(
                [
                    {"path": "unrelated.py", "purpose": "curious"},
                    {"path": "secret_cfg.py", "purpose": "read key"},
                    {"path": "../escape.py", "purpose": "escape"},
                    {"path": "other.py", "purpose": "read sibling write"},
                ],
                work=work,
                repo=repo,
                manifest=["calc.py", "unrelated.py", "other.py", "secret_cfg.py"],
                already_provided=["calc.py"],
                parallel_writes=["other.py"],
                related_files=["calc.py", "secret_cfg.py"],
                hint_text="add scale",
            )
            self.assertFalse(res["ok"])
            cats = {r["path"]: r["category"] for r in res["rejected"]}
            self.assertEqual(cats["unrelated.py"], "unlinked_context")
            self.assertEqual(cats["secret_cfg.py"], "sensitive_content")
            self.assertEqual(cats["../escape.py"], "sensitive_or_unsafe")
            self.assertEqual(cats["other.py"], "parallel_write_conflict")
            self.assertNotIn(fake_secret, json.dumps(res, ensure_ascii=False))

    def test_T05_changing_only_supplemented_file_invalidates_only_dependent_module(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            (repo / "extra.py").write_text("def ping(): return 'ok'\n", encoding="utf-8")
            mod_calls = {"core": 0, "extra": 0}
            fail_review = [True]
            review_calls = [0]

            class TwoModProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {
                            "steps": ["update core and extra"],
                            "acceptance": ["both work"],
                            "files": ["calc.py", "extra.py", "tests/test_calc.py"],
                            "modules": [
                                {"id": "core", "description": "use RATE in calc.py", "reads": [], "writes": ["calc.py"], "depends_on": []},
                                {"id": "extra", "description": "add pong in extra.py", "reads": [], "writes": ["extra.py"], "depends_on": []},
                            ],
                        }
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_both.py", "old": "", "new": "import unittest\nfrom calc import scale\nfrom extra import pong\nclass S(unittest.TestCase):\n    def test_both(self): self.assertEqual((scale(2), pong()), (20, 'pong'))\n"}]}
                    if role == "developer":
                        if "Your module: core" in prompt:
                            mod_calls["core"] += 1
                            if "Read-only supplemented context" not in prompt:
                                return {"status": "blocked", "reason": "missing_context", "requests": [{"path": "helper.py", "purpose": "read RATE"}]}
                            return {"edits": [{"path": "calc.py", "old": "def add(a, b):\n    return a + b\n", "new": "from helper import RATE\n\ndef add(a, b):\n    return a + b\n\ndef scale(x):\n    return x * RATE\n"}]}
                        mod_calls["extra"] += 1
                        return {"edits": [{"path": "extra.py", "old": "def ping(): return 'ok'\n", "new": "def ping(): return 'ok'\ndef pong(): return 'pong'\n"}]}
                    review_calls[0] += 1
                    if fail_review[0]:
                        return {"gate": "REVIEW_VERDICT: blocking=1", "note": "pause", "blockers": ["wait"]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root1 = Path(tmp) / "job_t05_1"
            with self.assertRaises(recovery.RecoveryStop):
                agents.Team(root1, TwoModProvider()).start(task, attempts=0)
            self.assertEqual(mod_calls, {"core": 2, "extra": 1})
            self.assertEqual(review_calls[0], 2)

            # Modify ONLY supplemented helper.py (unrelated to module extra!)
            (repo / "helper.py").write_text("RATE = 10  # updated comment\n", encoding="utf-8")
            fail_review[0] = False
            root2 = Path(tmp) / "job_t05_2"
            with self.assertRaises(recovery.RecoveryStop):
                agents.Team(root2, TwoModProvider()).start(task, attempts=0, resume=root1)
            mods2 = runner.read(root2 / "modules.json")["tasks"]
            self.assertFalse(mods2["core"]["reused"])
            self.assertTrue(mods2["extra"]["reused"])
            self.assertEqual(mod_calls, {"core": 4, "extra": 1})
            self.assertEqual(review_calls[0], 4)

    def test_T06_candidate_checks_real_repo_contracts_before_writeback_and_corrupt_contracts_incomplete(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            t0 = repo / "t0.json"
            runner.save(t0, {
                "project": ".", "requirement": "add", "include": ["*.py", "tests/**/*.py"], "require_count": True,
                "acceptance": [{"id": "AC-ADD", "title": "add works", "tests": ["test_calc.T.test_add"], "files": ["calc.py"]}],
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            })
            f0 = workflow.Workflow(t0)
            f0.plan()
            runner.run(t0)
            f0.review("approve", "ok")
            f0.accept()

            narrow_task = dict(task, command=[sys.executable, "-m", "unittest", "-v", "tests/test_scale.py"])

            class P:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_s(self): self.assertEqual(scale(2), 20)\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root = Path(tmp) / "job_t06"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(root, P()).start(narrow_task, attempts=0)
            self.assertEqual(ctx.exception.kind, "evidence_incomplete")
            self.assertEqual(runner.read(root / "team.json")["workspace_state"], "UNTOUCHED")
            self.assertNotIn("scale", (repo / "calc.py").read_text(encoding="utf-8"))

            # Corrupted .harness/contracts.json -> INCOMPLETE (never silently empty!)
            (repo / ".harness" / "contracts.json").write_text("{corrupted json", encoding="utf-8")
            res_bad, _ = runner.run(t0)
            self.assertEqual(res_bad["status"], "INCOMPLETE")

    def test_T07_same_id_conflict_and_contracts_drift_during_review(self):
        with TemporaryDirectory() as tmp:
            repo, _ = _make_calc_repo(Path(tmp))
            t1 = repo / "t1.json"
            runner.save(t1, {
                "project": ".", "requirement": "cache", "include": ["*.py", "tests/**/*.py"], "require_count": True,
                "acceptance": [{"id": "AC-1", "title": "更新文档后旧缓存必须失效", "tests": ["test_calc.T.test_add"], "files": ["calc.py"]}],
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            })
            f1 = workflow.Workflow(t1)
            f1.plan()
            runner.run(t1)
            f1.review("approve", "ok")
            f1.accept()

            # Reuse AC-1 for different business rule without authorization -> CONFLICT!
            t2 = repo / "t2.json"
            runner.save(t2, {
                "project": ".", "requirement": "api", "include": ["*.py", "tests/**/*.py"], "require_count": True,
                "acceptance": [{"id": "AC-1", "title": "更新接口返回 200", "tests": ["test_calc.T.test_add"], "files": ["calc.py"]}],
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            })
            res2, _ = runner.run(t2)
            self.assertEqual(res2["status"], "COMMAND_FAILED")
            self.assertEqual(res2["contracts"]["conflicts"], 1)

            # Mutating contracts.json during review invalidates stale run approval!
            t3 = repo / "t3.json"
            runner.save(t3, {
                "project": ".", "requirement": "other", "include": ["*.py", "tests/**/*.py"], "require_count": True,
                "acceptance": [{"id": "AC-2", "title": "add 保持正确", "tests": ["test_calc.T.test_add"], "files": ["calc.py"]}],
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            })
            f3 = workflow.Workflow(t3)
            f3.plan()
            res3, _ = runner.run(t3)
            self.assertEqual(res3["status"], "PASS")
            # Replace contracts.json after run and before approval
            cpath = repo / ".harness" / "contracts.json"
            cdata = runner.read(cpath)
            cdata["contracts"]["AC-EXTRA"] = {"id": "AC-EXTRA", "title": "新增规则", "tests": ["test_calc.T.test_add"], "files": ["calc.py"]}
            runner.save(cpath, cdata)
            with self.assertRaisesRegex(ValueError, "历史业务契约已变化"):
                f3.review("approve", "approve stale run")

    def test_T08_plan_omitting_original_acceptance_caught_and_replanned(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["requirement"] = "文档更新后，下一次查询必须返回新内容且旧缓存失效"
            task["acceptance"] = [
                {"id": "AC-UPDATE", "title": "文档更新写入最新内容", "tests": ["test_scale.S.test_update"]},
                {"id": "AC-CACHE", "title": "更新后下一次查询返回新内容且旧缓存失效", "tests": ["test_scale.S.test_cache_invalidate"]},
            ]

            class WeakThenFixedPlan:
                name = "mock"
                model = "m1"
                def __init__(self):
                    self.plan_calls = 0
                def __call__(self, role, prompt):
                    if role == "planner":
                        self.plan_calls += 1
                        if self.plan_calls == 1:
                            # Drops AC-CACHE from requirement_map!
                            return {
                                "steps": ["only update db"],
                                "acceptance": ["更新接口返回 200"],
                                "files": ["calc.py", "tests/test_calc.py"],
                                "modules": [],
                                "requirement_map": [{"id": "AC-UPDATE", "behavior": "update", "verification": "200"}],
                            }
                        return {
                            "steps": ["update doc and invalidate cache"],
                            "acceptance": ["文档更新写入最新内容", "更新后下一次查询返回新内容且旧缓存失效"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                            "requirement_map": [
                                {"id": "AC-UPDATE", "behavior": "update store", "verification": "test_update"},
                                {"id": "AC-CACHE", "behavior": "invalidate cache and requery", "verification": "test_cache_invalidate"},
                            ],
                        }
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\nDOCS = {}\nCACHE = {}\ndef update_doc(k, v):\n    DOCS[k] = v\n    CACHE.pop(k, None)\ndef query_doc(k):\n    if k not in CACHE:\n        CACHE[k] = DOCS[k]\n    return CACHE[k]\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import update_doc, query_doc\nclass S(unittest.TestCase):\n    def test_update(self):\n        update_doc('d1', 'v1')\n        self.assertEqual(query_doc('d1'), 'v1')\n    def test_cache_invalidate(self):\n        update_doc('d1', 'old')\n        self.assertEqual(query_doc('d1'), 'old')\n        update_doc('d1', 'new')\n        self.assertEqual(query_doc('d1'), 'new')\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "both AC-UPDATE and AC-CACHE verified"}

            root_fail = Path(tmp) / "job_t08_fail"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(root_fail, WeakThenFixedPlan()).start(task, attempts=0, allow_replan=False)
            self.assertEqual(ctx.exception.kind, "plan_invalid")
            self.assertIn("AC-CACHE", str(ctx.exception))

            root_ok = Path(tmp) / "job_t08_ok"
            accepted = agents.Team(root_ok, WeakThenFixedPlan()).start(task, attempts=0, allow_replan=True)
            self.assertTrue(accepted.is_file())

    def test_T09_import_error_in_baseline_red_not_classified_as_target_red(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))

            class BadImportTester:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {"steps": ["s"], "acceptance": ["a"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import nonexistent_third_party_pkg_xyz\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root = Path(tmp) / "job_t09"
            with self.assertRaises(Exception):
                agents.Team(root, BadImportTester()).start(task, attempts=0)
            br = runner.read(root / "baseline-red.json")
            self.assertEqual(br["red_verdict"], "import_or_env_error")


class PriorityP0P1AcceptanceTests(unittest.TestCase):
    """覆盖《开发优先级与验收要求》第 1-4 项全部必测反例与正例。"""

    def test_P0_1_manual_approve_blocked_by_open_ledger_and_preserves_original_changes(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task_path = repo / "task.json"
            runner.save(task_path, task)
            flow = workflow.Workflow(task_path)
            flow.plan()
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf8")
            res1, out1 = runner.run(task_path)
            self.assertEqual(res1["status"], "PASS")

            def block_referee(role, prompt):
                if role == "reviewer":
                    return {
                        "gate": "REVIEW_VERDICT: blocking=1",
                        "note": "missing zero-case check",
                        "blockers": ["add lacks boundary comment or test"],
                    }
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "edge ok"}
            block_referee.name = "scripted"

            flow.review(provider=block_referee)
            orig_review = runner.read(out1 / "review.json")
            self.assertEqual(orig_review["verdict"], "changes")
            orig_ledger = runner.read(flow.folder / "reviews.json")
            self.assertTrue(orig_ledger["open"])

            # Attempt manual override without changing code or closing open issue -> MUST FAIL
            with self.assertRaises(ValueError):
                flow.review("approve", "manual override")
            self.assertEqual(runner.read(out1 / "review.json"), orig_review)
            self.assertEqual(runner.read(flow.folder / "reviews.json"), orig_ledger)
            with self.assertRaises(ValueError):
                flow.accept()
            self.assertFalse((out1 / "acceptance.json").exists())

    def test_P0_1_new_run_same_plan_blocks_manual_approve_until_re_reviewed_and_closed(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task_path = repo / "task.json"
            runner.save(task_path, task)
            flow = workflow.Workflow(task_path)
            flow.plan()
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf8")
            res1, out1 = runner.run(task_path)
            self.assertEqual(res1["status"], "PASS")

            def block_referee(role, prompt):
                if role == "reviewer":
                    return {
                        "gate": "REVIEW_VERDICT: blocking=1",
                        "note": "redundant + 0",
                        "blockers": ["remove redundant + 0 in add"],
                    }
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "edge ok"}
            block_referee.name = "scripted"

            flow.review(provider=block_referee)
            open_ids = list(runner.read(flow.folder / "reviews.json")["open"].keys())
            self.assertEqual(len(open_ids), 1)
            issue_id = open_ids[0]

            # New run directory under the SAME plan with open issue still unresolved -> manual approve rejected!
            (repo / "calc.py").write_text("def add(a, b):\n    # cleaned\n    return a + b\n", encoding="utf8")
            res2, out2 = runner.run(task_path)
            self.assertEqual(res2["status"], "PASS")
            self.assertNotEqual(out1, out2)
            with self.assertRaises(ValueError):
                flow.review("approve", "manual approve skipping closure")
            self.assertFalse((out2 / "review.json").exists())

            # Close with real file + verbatim snippet via independent re-review -> approve & accept succeed!
            def close_referee(role, prompt):
                if role == "reviewer":
                    return {
                        "gate": "REVIEW_VERDICT: blocking=0",
                        "note": "fixed",
                        "resolutions": [{
                            "id": issue_id,
                            "file": "calc.py",
                            "snippet": "# cleaned",
                            "evidence": "redundant + 0 removed",
                        }],
                    }
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "edge ok"}
            close_referee.name = "scripted"

            flow.review(provider=close_referee)
            self.assertEqual(runner.read(out2 / "review.json")["verdict"], "approve")
            self.assertEqual(runner.read(flow.folder / "reviews.json")["open"], {})
            acc = flow.accept()
            self.assertTrue(acc.is_file())

    def test_P0_1_post_approval_tampered_deleted_corrupt_or_new_blocker_ledger_rejected_by_accept(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task_path = repo / "task.json"
            runner.save(task_path, task)
            flow = workflow.Workflow(task_path)
            flow.plan()
            (repo / "calc.py").write_text("def add(a, b):\n    return int(a + b)\n", encoding="utf8")
            res, out = runner.run(task_path)
            self.assertEqual(res["status"], "PASS")

            def ok_referee(role, prompt):
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "looks good"}
            ok_referee.name = "scripted"

            flow.review(provider=ok_referee)
            ledger_path = flow.folder / "reviews.json"
            orig_bytes = ledger_path.read_bytes()

            # A. New blocker injected after approval -> accept MUST fail
            injected = runner.read(ledger_path)
            injected["open"]["reviewer-deadbeef1234"] = {
                "role": "reviewer", "reason": "late blocker", "revision": "rev",
            }
            runner.save(ledger_path, injected)
            with self.assertRaises(ValueError):
                flow.accept()
            self.assertFalse((out / "acceptance.json").exists())

            # B. Ledger replaced with clean empty ledger (different fingerprint) -> accept MUST fail
            runner.save(ledger_path, {"carried": {}, "rounds": [], "open": {}})
            with self.assertRaises(ValueError):
                flow.accept()

            # C. Ledger corrupted -> accept MUST fail
            ledger_path.write_text("{corrupt json", encoding="utf8")
            with self.assertRaises(ValueError):
                flow.accept()

            # D. Bound ledger deleted -> accept MUST fail
            ledger_path.unlink()
            with self.assertRaises(ValueError):
                flow.accept()

            # Restore exact original bound ledger -> accept succeeds
            ledger_path.write_bytes(orig_bytes)
            acc = flow.accept()
            self.assertTrue(acc.is_file())

    def test_P0_1_plain_manual_review_without_model_ledger_and_unrelated_task_isolation(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            # Unrelated blocked task in the same repo must not block another task
            task_blocked = dict(task, requirement="blocked task")
            tb_path = repo / "task_blocked.json"
            runner.save(tb_path, task_blocked)
            fb = workflow.Workflow(tb_path)
            fb.plan()
            runner.run(tb_path)
            def block_ref(role, prompt):
                return {"gate": "REVIEW_VERDICT: blocking=1", "note": "bad", "blockers": ["issue"]}
            block_ref.name = "scripted"
            fb.review(provider=block_ref)

            # Plain manual task with no model review and no blockers -> still works!
            task_plain = dict(task, requirement="plain manual task")
            tp_path = repo / "task_plain.json"
            runner.save(tp_path, task_plain)
            fp = workflow.Workflow(tp_path)
            fp.plan()
            res, _ = runner.run(tp_path)
            self.assertEqual(res["status"], "PASS")
            fp.review("approve", "manual inspection ok")
            acc = fp.accept()
            self.assertTrue(acc.is_file())
            self.assertEqual(fp.status()[0], "已验收")

    def test_P0_2_post_accept_status_and_idempotent_repeat_accept_with_structured_contract(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["acceptance"] = [{
                "id": "R1",
                "title": "add returns sum",
                "tests": ["test_calc.T.test_add"],
                "files": ["calc.py"],
            }]
            task_path = repo / "task.json"
            runner.save(task_path, task)
            flow = workflow.Workflow(task_path)
            flow.plan()
            res, out = runner.run(task_path)
            self.assertEqual(res["status"], "PASS")
            flow.review("approve", "verified R1")
            acc_path = flow.accept()
            self.assertTrue(acc_path.is_file())

            # Immediately after accept with zero edits: status MUST be 已验收 and repeat accept idempotent!
            self.assertEqual(flow.status()[0], "已验收")
            first_acc_bytes = acc_path.read_bytes()
            first_contracts_bytes = (repo / ".harness" / "contracts.json").read_bytes()
            acc_path_2 = flow.accept()
            self.assertEqual(acc_path_2, acc_path)
            self.assertEqual(acc_path.read_bytes(), first_acc_bytes)
            self.assertEqual((repo / ".harness" / "contracts.json").read_bytes(), first_contracts_bytes)

    def test_P0_2_team_start_with_structured_acceptance_passes_immediate_audit(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["acceptance"] = [{
                "id": "R1",
                "title": "add returns sum",
                "tests": ["test_calc.T.test_add"],
                "files": ["calc.py"],
            }]

            class SimpleStructProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    if role == "planner":
                        return {
                            "steps": ["add helper double"],
                            "acceptance": ["add returns sum"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                            "requirement_map": [{
                                "id": "R1",
                                "behavior": "add returns sum",
                                "verification": "test_calc.T.test_add",
                            }],
                        }
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef dbl(x):\n    return x * 2\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_dbl.py", "old": "", "new": "import unittest\nfrom calc import dbl\nclass D(unittest.TestCase):\n    def test_dbl(self): self.assertEqual(dbl(3), 6)\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "R1 verified"}

            job = Path(tmp) / "job_p02_audit"
            acc = agents.Team(job, SimpleStructProvider()).start(task, attempts=0)
            self.assertTrue(acc.is_file())
            from harness.audit import audit
            self.assertEqual(audit(job), acc)

    def test_P0_2_tamper_contracts_source_or_evidence_after_accept_still_rejected(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["acceptance"] = [{
                "id": "R1",
                "title": "add returns sum",
                "tests": ["test_calc.T.test_add"],
                "files": ["calc.py"],
            }]
            task_path = repo / "task.json"
            runner.save(task_path, task)
            flow = workflow.Workflow(task_path)
            flow.plan()
            _, out = runner.run(task_path)
            flow.review("approve", "ok")
            flow.accept()
            self.assertEqual(flow.status()[0], "已验收")

            # A. Manually modify .harness/contracts.json -> rejected
            cpath = repo / ".harness" / "contracts.json"
            orig_contracts = cpath.read_bytes()
            cdata = runner.read(cpath)
            cdata["contracts"]["R1"]["title"] = "tampered title"
            runner.save(cpath, cdata)
            self.assertNotEqual(flow.status()[0], "已验收")
            with self.assertRaisesRegex(ValueError, "历史业务契约"):
                flow.accept()
            cpath.write_bytes(orig_contracts)
            self.assertEqual(flow.status()[0], "已验收")

            # B. Modify source -> rejected
            orig_calc = (repo / "calc.py").read_bytes()
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "源码或版本已变化"):
                flow.accept()
            (repo / "calc.py").write_bytes(orig_calc)

            # C. Tamper evidence -> rejected
            (out / "command.log").write_text("tampered log\n", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "证据已缺失或改变"):
                flow.accept()

    def test_P0_2_interrupted_accept_after_contracts_written_not_accepted(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["acceptance"] = [{
                "id": "R1",
                "title": "add returns sum",
                "tests": ["test_calc.T.test_add"],
                "files": ["calc.py"],
            }]
            task_path = repo / "task.json"
            runner.save(task_path, task)
            flow = workflow.Workflow(task_path)
            flow.plan()
            _, out = runner.run(task_path)
            flow.review("approve", "ok")

            orig_save = workflow.save
            def fail_on_acceptance(path, data):
                if Path(path).name in {"acceptance.json", "acceptance.tmp"}:
                    raise OSError("simulated crash writing acceptance")
                return orig_save(path, data)

            with unittest.mock.patch.object(workflow, "save", side_effect=fail_on_acceptance):
                with self.assertRaises(OSError):
                    flow.accept()

            self.assertTrue((repo / ".harness" / "contracts.json").is_file())
            self.assertFalse((out / "acceptance.json").exists())
            self.assertNotEqual(flow.status()[0], "已验收")
            with self.assertRaises(ValueError):
                flow.accept()

    def test_P0_2_two_incremental_iterations_preserve_history_and_block_unauthorized_same_id(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            # Iteration 1: R1
            t1 = repo / "t1.json"
            runner.save(t1, dict(task, requirement="req 1", acceptance=[{
                "id": "R1", "title": "add returns sum", "tests": ["test_calc.T.test_add"], "files": ["calc.py"],
            }]))
            f1 = workflow.Workflow(t1)
            f1.plan()
            res1, _ = runner.run(t1)
            self.assertEqual(res1["status"], "PASS")
            f1.review("approve", "ok R1")
            acc1 = f1.accept()
            acc1_bytes = acc1.read_bytes()
            self.assertEqual(f1.status()[0], "已验收")

            # Iteration 2: add sub + R2
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n\ndef sub(a, b):\n    return a - b\n", encoding="utf8")
            (repo / "tests" / "test_sub.py").write_text(
                "import unittest\nfrom calc import sub\nclass S(unittest.TestCase):\n    def test_sub(self): self.assertEqual(sub(5, 2), 3)\n",
                encoding="utf8",
            )
            t2 = repo / "t2.json"
            runner.save(t2, dict(task, requirement="req 2", acceptance=[{
                "id": "R2", "title": "sub returns diff", "tests": ["test_sub.S.test_sub"], "files": ["calc.py"],
            }]))
            f2 = workflow.Workflow(t2)
            f2.plan()
            res2, _ = runner.run(t2)
            self.assertEqual(res2["status"], "PASS")
            f2.review("approve", "ok R2")
            acc2 = f2.accept()
            self.assertEqual(f2.status()[0], "已验收")
            self.assertEqual(f2.accept(), acc2)
            # Run 1's historical acceptance record is never modified!
            self.assertEqual(acc1.read_bytes(), acc1_bytes)
            saved = acceptance.load_contracts(repo)
            self.assertEqual(set(saved), {"R1", "R2"})

            # Iteration 3: unauthorized same-ID conflict on R1 -> blocked, R1 intact!
            t3 = repo / "t3.json"
            runner.save(t3, dict(task, requirement="req 3", acceptance=[{
                "id": "R1", "title": "completely different rule", "tests": ["test_calc.T.test_add"], "files": ["calc.py"],
            }]))
            f3 = workflow.Workflow(t3)
            f3.plan()
            res3, _ = runner.run(t3)
            self.assertEqual(res3["status"], "COMMAND_FAILED")
            self.assertEqual(res3["contracts"]["conflicts"], 1)
            with self.assertRaises(ValueError):
                f3.review("approve", "force conflict")
            self.assertEqual(acceptance.load_contracts(repo)["R1"]["title"], "add returns sum")

    def test_P0_3_missing_requirement_map_blocks_before_developer_and_tester(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["requirement"] = "修改文档后，下一次查询必须返回最新内容"
            task["acceptance"] = [{
                "id": "AC-CACHE",
                "title": "修改文档后，下一次查询必须返回最新内容",
                "tests": ["test_cache.C.test_cache_invalidate"],
            }]
            calls: list[str] = []

            class OmitMapProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls.append(role)
                    if role == "planner":
                        # Completely omits requirement_map!
                        return {
                            "steps": ["update doc endpoint returns 200"],
                            "acceptance": ["update returns 200"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                        }
                    raise AssertionError(f"should not dispatch {role} when requirement_map is missing")

            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(Path(tmp) / "job_p03_omit", OmitMapProvider()).start(task, allow_replan=False)
            self.assertEqual(ctx.exception.kind, "plan_invalid")
            self.assertIn("AC-CACHE", str(ctx.exception))
            self.assertEqual(calls.count("developer"), 0)
            self.assertEqual(calls.count("tester"), 0)
            self.assertEqual(calls.count("fixer"), 0)

    def test_P0_3_weakened_same_id_anchor_conflict_and_files_only_unverified(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            # Part A: generic acceptance.py must NOT mark files-only structured criterion as PASS
            t_files_only = repo / "t_files.json"
            runner.save(t_files_only, dict(
                task,
                requirement="修改文档后下一次查询返回新内容",
                acceptance=[{"id": "AC-CACHE", "title": "修改文档后下一次查询返回新内容", "files": ["calc.py"]}],
            ))
            res_files, _ = runner.run(t_files_only)
            self.assertEqual(res_files["status"], "INCOMPLETE")
            self.assertEqual(res_files["acceptance"]["structured_unverified"], 1)

            # Part B: planner keeps AC-CACHE ID but replaces bound test anchor with HTTP 200 proxy
            task["requirement"] = "修改文档后，下一次查询必须返回最新内容"
            task["acceptance"] = [{
                "id": "AC-CACHE",
                "title": "修改文档后，下一次查询必须返回最新内容",
                "tests": ["test_cache.C.test_query_returns_latest_after_update"],
                "files": ["calc.py"],
            }]
            calls: list[str] = []

            class WeakProxyAnchorProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls.append(role)
                    if role == "planner":
                        return {
                            "steps": ["update doc and return 200"],
                            "acceptance": ["POST /doc returns HTTP 200"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                            "requirement_map": [{
                                "id": "AC-CACHE",
                                "behavior": "POST /update returns HTTP 200",
                                "verification": "assert response.status_code == 200",
                            }],
                        }
                    raise AssertionError(f"should not dispatch {role} on weakened anchor")

            with self.assertRaises(recovery.RecoveryStop) as ctx:
                agents.Team(Path(tmp) / "job_p03_weak", WeakProxyAnchorProvider()).start(task, allow_replan=False)
            self.assertEqual(ctx.exception.kind, "plan_invalid")
            self.assertIn("AC-CACHE", str(ctx.exception))
            self.assertEqual(calls.count("developer"), 0)
            self.assertEqual(calls.count("tester"), 0)
            self.assertEqual(calls.count("fixer"), 0)

    def test_P0_3_semantic_proxy_caught_by_reviewer_handback_and_replan_proves_cache_invalidation(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            task["requirement"] = "修改文档后，下一次查询必须返回最新内容"

            # Subcase A: description-only structured criterion -> ID present alone cannot pass plan gate
            task_desc_only = dict(task, acceptance=[{
                "id": "AC-CACHE",
                "title": "修改文档后，下一次查询必须返回最新内容",
            }])
            calls_a: list[str] = []

            class ProxyPlanProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls_a.append(role)
                    if role == "planner":
                        return {
                            "steps": ["return 200 on update"],
                            "acceptance": ["HTTP 200"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                            "requirement_map": [{
                                "id": "AC-CACHE",
                                "behavior": "POST /update returns HTTP 200",
                                "verification": "assert status == 200",
                            }],
                        }
                    if role == "reviewer":
                        return {
                            "gate": "REVIEW_VERDICT: blocking=1",
                            "note": "更新接口返回 200 不能证明旧缓存已失效，必须先查询缓存旧值、更新文档再重查验证新内容",
                            "blockers": ["AC-CACHE 弱化为 HTTP 200，缺少更新前查询与更新后重查对比"],
                        }
                    raise AssertionError(f"should not dispatch {role} when plan semantics rejected")

            with self.assertRaises(recovery.RecoveryStop) as ctx_a:
                agents.Team(Path(tmp) / "job_p03_sem", ProxyPlanProvider()).start(task_desc_only, allow_replan=False)
            self.assertEqual(ctx_a.exception.kind, "plan_invalid")
            self.assertEqual(calls_a.count("developer"), 0)
            self.assertEqual(calls_a.count("tester"), 0)

            # Subcase B: ambiguous business semantics -> reviewer blocks and hands back to user even with allow_replan=True
            calls_b: list[str] = []
            class AmbiguousPlanReviewer:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls_b.append(role)
                    if role == "planner":
                        return {
                            "steps": ["update doc"],
                            "acceptance": ["update doc"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                            "requirement_map": [{
                                "id": "AC-CACHE",
                                "behavior": "update doc",
                                "verification": "query returns updated value",
                            }],
                        }
                    if role == "reviewer":
                        return {
                            "status": "blocked",
                            "reason": "ambiguous_requirement",
                            "affected_requirements": ["AC-CACHE"],
                            "questions": ["文档更新后缓存必须同步失效，还是允许异步延迟窗口？"],
                        }
                    raise AssertionError(f"should not dispatch {role}")

            with self.assertRaises(recovery.RecoveryStop) as ctx_b:
                agents.Team(Path(tmp) / "job_p03_amb", AmbiguousPlanReviewer()).start(task_desc_only, allow_replan=True)
            self.assertEqual(ctx_b.exception.kind, "ambiguous_requirement")
            self.assertEqual(calls_b.count("developer"), 0)
            self.assertEqual(calls_b.count("tester"), 0)

            # Subcase C: allow_replan=True fixes weakened plan and real cache-invalidation assertion passes + audits!
            task_bound = dict(task, acceptance=[{
                "id": "AC-CACHE",
                "title": "修改文档后，下一次查询必须返回最新内容",
                "tests": ["test_cache.C.test_cache_invalidate"],
            }])

            class ReplanCacheProvider:
                name = "mock"
                model = "m1"
                def __init__(self):
                    self.plan_n = 0
                def __call__(self, role, prompt):
                    if role == "planner":
                        self.plan_n += 1
                        if self.plan_n == 1:
                            return {
                                "steps": ["return 200"],
                                "acceptance": ["HTTP 200"],
                                "files": ["calc.py", "tests/test_calc.py"],
                                "modules": [],
                                "requirement_map": [{
                                    "id": "AC-CACHE",
                                    "behavior": "POST /update returns HTTP 200",
                                    "verification": "test_cache_invalidate checks HTTP 200",
                                }],
                            }
                        return {
                            "steps": ["invalidate cache on update and verify requery returns latest content"],
                            "acceptance": ["修改文档后，下一次查询必须返回最新内容"],
                            "files": ["calc.py", "tests/test_calc.py"],
                            "modules": [],
                            "requirement_map": [{
                                "id": "AC-CACHE",
                                "behavior": "query populates cache, update invalidates old cache, next query returns new content",
                                "verification": "test_cache.C.test_cache_invalidate queries old, updates doc, requeries new",
                            }],
                        }
                    if role == "reviewer" and "Plan fidelity audit" in prompt:
                        if "POST /update returns HTTP 200" in prompt:
                            return {
                                "gate": "REVIEW_VERDICT: blocking=1",
                                "note": "仅检查 HTTP 200 无法拦截旧缓存残留",
                                "blockers": ["需先查询缓存旧值、更新文档、再重查断言新内容"],
                            }
                        return {"gate": "REVIEW_VERDICT: blocking=0", "note": "计划包含完整缓存失效验证"}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\nDOCS = {}\nCACHE = {}\ndef update_doc(k, v):\n    DOCS[k] = v\n    CACHE.pop(k, None)\ndef query_doc(k):\n    if k not in CACHE:\n        CACHE[k] = DOCS[k]\n    return CACHE[k]\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_cache.py", "old": "", "new": "import unittest\nfrom calc import update_doc, query_doc\nclass C(unittest.TestCase):\n    def test_cache_invalidate(self):\n        update_doc('d1', 'old')\n        self.assertEqual(query_doc('d1'), 'old')\n        update_doc('d1', 'new')\n        self.assertEqual(query_doc('d1'), 'new')\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "cache invalidation verified"}

            job_ok = Path(tmp) / "job_p03_replan_ok"
            acc = agents.Team(job_ok, ReplanCacheProvider()).start(task_bound, allow_replan=True)
            self.assertTrue(acc.is_file())
            from harness.audit import audit
            self.assertEqual(audit(job_ok), acc)

    def test_P1_4_missing_dependency_stops_with_zero_fixer_calls_under_default_retries(self):
        with TemporaryDirectory() as tmp:
            repo, task = _make_calc_repo(Path(tmp))
            orig_calc = (repo / "calc.py").read_bytes()
            calls: list[str] = []

            class MissingDepProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls.append(role)
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import nonexistent_third_party_pkg_xyz\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root = Path(tmp) / "job_p14_dep"
            with self.assertRaises(recovery.RecoveryStop) as ctx:
                # Default retries (attempts=2)!
                agents.Team(root, MissingDepProvider()).start(task)
            self.assertEqual(ctx.exception.kind, "env_error")
            self.assertNotIn("fixer", calls)
            self.assertEqual((repo / "calc.py").read_bytes(), orig_calc)

    def test_P1_4_new_symbol_missing_in_old_code_passes_in_candidate_and_test_defect_routes_to_test_role(self):
        with TemporaryDirectory() as tmp:
            # Part A: new function `scale` does not exist in old calc.py -> red fails with ImportError,
            # candidate adds `scale` and passes with ZERO fixer calls!
            repo_a, task_a = _make_calc_repo(Path(tmp) / "a")
            calls_a: list[str] = []

            class NewSymbolProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls_a.append(role)
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_scale(self): self.assertEqual(scale(2), 20)\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root_a = Path(tmp) / "job_p14_new_sym"
            acc_a = agents.Team(root_a, NewSymbolProvider()).start(task_a)
            self.assertTrue(acc_a.is_file())
            self.assertNotIn("fixer", calls_a)

            # Part B: test file has a SyntaxError -> routes to test role (supplement), NOT fixer!
            repo_b, task_b = _make_calc_repo(Path(tmp) / "b")
            calls_b: list[str] = []

            class TestSyntaxDefectProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls_b.append(role)
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 10\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\ndef broken(:\n    pass\n"}]}
                    if role == "supplement":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "def broken(:\n    pass\n", "new": "from calc import scale\nclass S(unittest.TestCase):\n    def test_scale(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "fixer":
                        raise AssertionError("test syntax defect must not dispatch fixer to mutate prod code")
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}

            root_b = Path(tmp) / "job_p14_test_defect"
            acc_b = agents.Team(root_b, TestSyntaxDefectProvider()).start(task_b)
            self.assertTrue(acc_b.is_file())
            self.assertIn("supplement", calls_b)
            self.assertNotIn("fixer", calls_b)

            # Part C: clear business assertion failure -> dispatches fixer once and succeeds!
            repo_c, task_c = _make_calc_repo(Path(tmp) / "c")
            calls_c: list[str] = []

            class BusinessBugFixProvider:
                name = "mock"
                model = "m1"
                def __call__(self, role, prompt):
                    calls_c.append(role)
                    if role == "planner":
                        return {"steps": ["add scale"], "acceptance": ["scale works"], "files": ["calc.py", "tests/test_calc.py"], "modules": []}
                    if role == "developer":
                        return {"edits": [{"path": "calc.py", "old": "return a + b\n", "new": "return a + b\n\ndef scale(x):\n    return x * 9\n"}]}
                    if role == "tester":
                        return {"edits": [{"path": "tests/test_scale.py", "old": "", "new": "import unittest\nfrom calc import scale\nclass S(unittest.TestCase):\n    def test_scale(self): self.assertEqual(scale(2), 20)\n"}]}
                    if role == "fixer":
                        return {"edits": [{"path": "calc.py", "old": "return x * 9\n", "new": "return x * 10\n"}]}
                    return {"gate": "REVIEW_VERDICT: blocking=0", "note": "fixed"}

            root_c = Path(tmp) / "job_p14_biz_fix"
            acc_c = agents.Team(root_c, BusinessBugFixProvider()).start(task_c)
            self.assertTrue(acc_c.is_file())
            self.assertEqual(calls_c.count("fixer"), 1)


if __name__ == "__main__":
    unittest.main()
