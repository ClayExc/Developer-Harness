import io
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch

from harness.agents import Team, edit, job_dir, task_for
from harness.audit import audit
from harness.providers import Provider
from harness.runner import read, history
from harness.monitor import repair_incident
from harness.workflow import Workflow
from harness.runner import save
from harness.verdict import parse_verdict


def change(path, old, new):
    return {"edits": [{"path": path, "old": old, "new": new}]}


class Workers:
    name = "scripted"

    def __init__(self):
        self.barrier = Barrier(2, timeout=5)
        self.calls = []

    def __call__(self, role, prompt):
        self.calls.append(role)
        if role == "planner":
            return dict(files=["calc.py", "tests/test_existing.py"], steps=["implement", "test"],
                        acceptance=["double(3) == 6"])
        if role in {"developer", "tester"}:
            self.barrier.wait()
        if role == "tester":
            return change("tests/test_double.py", "", "import unittest\nfrom calc import double\n"
                          "class TestDouble(unittest.TestCase):\n"
                          "    def test_double(self): self.assertEqual(double(3), 6)\n")
        if role == "developer":
            return change("calc.py", "return n", "return 6")
        if role == "fixer":
            return change("calc.py", "return 6", "return n * 2")
        raise AssertionError(role)


class Reviewer:
    name = "separate"

    def __init__(self):
        self.calls = []

    def __call__(self, role, prompt):
        assert role in {"reviewer", "edge"} and "diff --git" in prompt and "test_double" in prompt
        self.calls.append(prompt)
        if "+    return 6" in prompt:
            return dict(gate="REVIEW_VERDICT: blocking=1", note="hardcoded")
        resolutions = []
        if "Prior issues: " in prompt:
            prior = json.loads(prompt.split("Prior issues: ")[1].splitlines()[0])
            resolutions = [dict(id=key, file="calc.py", snippet="return n * 2", evidence="general case")
                           for key in prior]
        return dict(gate="REVIEW_VERDICT: blocking=0", note="checked general case", resolutions=resolutions)


class Agents(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        subprocess.run(["git", "init", "-q", base], check=True)
        self.repo = base / "nested"
        (self.repo / "tests").mkdir(parents=True)
        self.source = self.repo / "calc.py"
        self.original = b"def double(n):\n    return n\n"
        self.source.write_bytes(self.original)
        (self.repo / "tests/test_existing.py").write_text(
            "import unittest\nclass Old(unittest.TestCase):\n    def test_ok(self): pass\n")
        self.task = task_for(self.repo, None, "double inputs")
        self.team = Team(job_dir(self.repo), Workers(), Reviewer())

    def test_nested_project_review_reject_fix_retest(self):
        acceptance = self.team.start(self.task)
        self.assertEqual(read(acceptance)["review"]["reviewer"], "independent-separate")
        self.assertIn("return n * 2", self.source.read_text())
        self.assertEqual(len(self.team.reviewer.calls), 4)
        self.assertIn("fixer", self.team.provider.calls)
        self.assertEqual(read(acceptance.parent / "result.json")["tests_ran"], 2)
        rows = list(history(self.team.root / ".harness/candidate.json"))
        self.assertEqual(rows[-2]["status"], "COMMAND_FAILED")
        self.assertEqual(rows[-1]["tests_ran"], 1)
        self.assertEqual(audit(self.team.root), acceptance)
        (self.team.root / "02-reviewer.json").write_text('{"gate":"REVIEW_VERDICT: blocking=0","note":"new"}')
        with self.assertRaisesRegex(ValueError, "发生变化"):
            audit(self.team.root)

    def test_failed_tests_go_to_fixer(self):
        worker = self.team.provider
        def respond(role, prompt):
            if role == "developer":
                worker.barrier.wait()
                return change("calc.py", "return n", "return 5")
            if role == "fixer":
                self.assertIn("AssertionError", prompt)
                return change("calc.py", "return 5", "return n * 2")
            return worker(role, prompt)
        respond.name = "script"
        self.team.provider = respond
        self.team.start(self.task)
        self.assertEqual(len(self.team.reviewer.calls), 2)

    def test_interrupted_recheck_preserves_fixes_and_blockers(self):
        reviewer = Reviewer()
        def limited(role, prompt):
            if "+    return 6" not in prompt:
                raise ValueError("429")
            return reviewer(role, prompt)
        limited.name = "limited"
        previous = None
        for i in range(2):
            team = Team(job_dir(self.repo), Workers(), limited)
            with self.assertRaisesRegex(ValueError, "429"):
                team.start(self.task, resume=previous)
            self.assertEqual(self.source.read_bytes(), self.original)
            self.assertEqual(len(read(team.root / "reviews.json")["open"]), 2)
            if i:
                self.assertEqual(team.provider.calls, [])
            previous = team.root
        resumed = Team(job_dir(self.repo), Workers(), Reviewer())
        acceptance = resumed.start(self.task, resume=previous)
        self.assertEqual(audit(resumed.root), acceptance)
        self.assertEqual(resumed.provider.calls, [])
        self.assertEqual(len(resumed.reviewer.calls), 2)
        self.assertEqual(len(read(resumed.root / "reviews.json")["rounds"][0]["closed"]), 2)

    def test_rejection_never_publishes(self):
        with self.assertRaisesRegex(ValueError, "hardcoded"):
            self.team.start(self.task, 0)
        self.assertEqual(self.source.read_bytes(), self.original)
        self.assertFalse((self.repo / "tests/test_double.py").exists())
        self.assertEqual(read(self.team.root / "team.json")["status"], "STOPPED")
        new = Team(job_dir(self.repo), Workers(), Reviewer())
        new.start(self.task, resume=self.team.root)
        self.assertEqual(new.provider.calls, ["fixer"])
        self.assertEqual(len(new.reviewer.calls), 4)

    def test_watch_repair_and_monitor(self):
        (self.repo / "tests/test_existing.py").write_text(
            "import unittest\nfrom calc import double\nclass Old(unittest.TestCase):\n"
            "    def test_old(self): self.assertEqual(double(3), 6)\n")
        path = self.repo.parent / "watch.json"
        save(path, self.task)
        flow = Workflow(path)
        failed, out = next(flow.watch(1, 1))
        self.assertEqual(failed["status"], "COMMAND_FAILED")
        self.assertIn("AssertionError", read(out / "incident.json")["evidence"])
        worker, reviewer = Workers(), Reviewer()
        def dispatch(role, prompt):
            return reviewer(role, prompt) if role in {"edge", "reviewer"} else worker(role, prompt)
        dispatch.name = "scripted"
        result, fixed = repair_incident(flow, out, dispatch)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(read(out / "repair.json")["retest"], str(fixed))
        monitor = read(flow.base / "monitor.json")
        self.assertEqual(monitor["lastSuccessfulTime"], result["id"])
        self.assertEqual([x["result"] for x in monitor["history"]], ["pass", "error"])

    def test_edge_reviewer_requests_supplement(self):
        worker, reviewer = Workers(), Reviewer()
        def dispatch(role, prompt):
            if role == "supplement":
                return change("tests/test_extra.py", "", "import unittest\nfrom calc import double\n"
                              "class Edge(unittest.TestCase):\n    def test_negative(self): self.assertEqual(double(-1), -2)\n")
            return worker(role, prompt)
        def inspect(role, prompt):
            if role == "edge" and "test_negative" not in prompt:
                return dict(gate="REVIEW_VERDICT: blocking=1", need_tests=True, note="negative inputs")
            return reviewer(role, prompt)
        dispatch.name = inspect.name = "scripted"
        accepted = Team(self.team.root, dispatch, inspect).start(self.task)
        self.assertEqual(read(accepted.parent / "result.json")["tests_ran"], 3)
        self.assertEqual(read(self.team.root / "02-workers.json")["supplement"]["status"], "SUCCEEDED")

    def test_review_gate(self):
        self.assertEqual(parse_verdict("~~~\nREVIEW_VERDICT: blocking=0\n~~~\n"
                                       "REVIEW_VERDICT: blocking=1 at=calc.py:2"), (1, ["calc.py:2"]))
        for value in ["", "REVIEW_VERDICT: blocking=0 at=a.py:1",
                      "REVIEW_VERDICT: blocking=0\nREVIEW_VERDICT: blocking=1"]:
            with self.assertRaises(ValueError):
                parse_verdict(value)

    def test_no_clobber(self):
        def review(role, prompt):
            self.source.write_bytes(b"# concurrent change")
            return dict(gate="REVIEW_VERDICT: blocking=0", note="ok")
        review.name = "review"
        self.team.reviewer = review
        with self.assertRaisesRegex(ValueError, "工作区已变化"):
            self.team.start(self.task)
        self.assertEqual(self.source.read_bytes(), b"# concurrent change")

    def test_edit_blocks_readonly_files(self):
        protected = dict(self.task, readonly_files=["calc.py"])
        with self.assertRaisesRegex(ValueError, "受保护只读文件"):
            edit(self.repo, protected, [{"path": "calc.py", "old": "return n", "new": "return n * 2"}], False)
        self.assertEqual(self.source.read_bytes(), self.original)

        glob_protected = dict(self.task, readonly_files=["*.py"])
        with self.assertRaisesRegex(ValueError, "受保护只读文件"):
            edit(self.repo, glob_protected, [{"path": "calc.py", "old": "return n", "new": "return n * 2"}], False)
        self.assertEqual(self.source.read_bytes(), self.original)

    def test_team_build_blocks_secret_and_passes_guard_warnings(self):
        raw_secret = "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2"
        worker = Workers()
        fixer_prompts = []

        def dev_worker(role, prompt):
            if role == "developer":
                worker.barrier.wait()
                return change("calc.py", "return n", f'token = "{raw_secret}"\n    return n * 2')
            if role == "fixer":
                fixer_prompts.append(prompt)
                return change(
                    "calc.py",
                    f'token = "{raw_secret}"\n    return n * 2',
                    "try:\n        return n * 2\n    except Exception: pass\n    return 0",
                )
            return worker(role, prompt)
        dev_worker.name = "scripted"

        reviewer_prompts = []
        def inspect(role, prompt):
            reviewer_prompts.append((role, prompt))
            return dict(gate="REVIEW_VERDICT: blocking=0", note="checked warning")
        inspect.name = "separate"

        accepted = Team(job_dir(self.repo), dev_worker, inspect).start(self.task)
        self.assertTrue(accepted.is_file())
        # Round 1 was blocked by guard before calling reviewers, so only round 2 called reviewer + edge
        self.assertEqual(len(fixer_prompts), 1)
        evidence_part = fixer_prompts[0].split("\nEvidence:\n", 1)[1]
        self.assertIn("SECRET", evidence_part)
        self.assertIn("sf-", evidence_part)
        self.assertNotIn(raw_secret, evidence_part)
        self.assertEqual(len(reviewer_prompts), 2)
        for _, prompt in reviewer_prompts:
            self.assertIn("## 变更安全与诚实门禁", prompt)
            self.assertIn("[RH-16]", prompt)
            self.assertNotIn(raw_secret, prompt)

    def test_team_build_injects_ast_context_into_planner_and_reviewers(self):
        (self.repo / "cli.py").write_text("from calc import double\n\ndef main():\n    return double(2)\n", encoding="utf8")
        worker = Workers()
        planner_prompts = []
        reviewer_prompts = []

        def dev_worker(role, prompt):
            if role == "planner":
                planner_prompts.append(prompt)
            if role == "developer":
                worker.barrier.wait()
                return change("calc.py", "return n", "return n * 2")
            return worker(role, prompt)
        dev_worker.name = "scripted"

        def inspect(role, prompt):
            reviewer_prompts.append((role, prompt))
            return dict(gate="REVIEW_VERDICT: blocking=0", note="checked callers and tests")
        inspect.name = "separate"

        accepted = Team(job_dir(self.repo), dev_worker, inspect).start(self.task)
        self.assertTrue(accepted.is_file())
        self.assertEqual(len(planner_prompts), 1)
        self.assertIn("## 关联上下文（依赖、调用方与测试）", planner_prompts[0])
        self.assertIn("`cli.py`", planner_prompts[0])
        self.assertEqual(len(reviewer_prompts), 2)
        for _, prompt in reviewer_prompts:
            self.assertIn("## 关联上下文（依赖、调用方与测试）", prompt)
            self.assertIn("`cli.py`", prompt)
            self.assertIn("`tests/test_double.py`", prompt)


class Providers(unittest.TestCase):
    @patch("harness.providers.os.environ", {"DEEPSEEK_API_KEY": "placeholder"})
    @patch("harness.providers.urlopen")
    def test_deepseek(self, request):
        request.return_value = io.BytesIO(json.dumps({"choices": [
            {"finish_reason": "stop", "message": {"content": '{"steps":["work"]}'}}]}).encode())
        self.assertEqual(Provider("deepseek")("planner", "task"), {"steps": ["work"]})
        args = request.call_args.args[0]
        self.assertEqual(args.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(json.loads(args.data)["response_format"]["type"], "json_object")
        self.assertNotIn(b"placeholder", args.data)

    @patch("harness.providers.os.environ", {"DEEPSEEK_API_KEY": ""})
    def test_missing_key(self):
        with self.assertRaisesRegex(ValueError, "DEEPSEEK_API_KEY"):
            Provider("deepseek")("planner", "task")
