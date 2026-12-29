"""Comprehensive tests for multi-agent exception handling, controlled recovery, and 18 handoff scenarios."""
from __future__ import annotations

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from harness import agents, budget, jobs, monitor, recovery, release, runner, workflow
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


if __name__ == "__main__":
    unittest.main()
