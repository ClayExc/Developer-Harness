from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from harness.agents import task_for
from harness.budget import Limits
from harness.epic import execute, tickets, validate
from harness.runner import read


class Stories:
    name = "scripted"

    def __init__(self):
        self.plans = []

    def __call__(self, role, prompt):
        if role == "product-owner":
            return {"stories": [dict(title=f"Card {n}", description=f"Implement number {n}",
                                     verify=f"When called the system shall return {n}", after=[1] if n == 2 else [])
                                for n in [1, 2]]}
        n = 1 if "R1 Card 1" in prompt else 2
        if role == "planner":
            self.plans.append(n)
            return dict(steps=["do"], acceptance=["test"], files=["value.py", "tests/test_default.py"])
        if role == "developer":
            return dict(edits=[dict(path="value.py", old=f"v{n} = 0", new=f"v{n} = {n}")])
        if role == "tester":
            return dict(edits=[dict(path=f"tests/test_{n}.py", old="", new=
                f"import unittest, value\nclass C(unittest.TestCase):\n    def test_{n}(self): self.assertEqual(value.v{n}, {n})\n")])
        if role in ("reviewer", "edge"):
            return dict(gate="REVIEW_VERDICT: blocking=0", note="checked")
        raise AssertionError(role)


class EpicTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name).resolve()
        self.root = self.repo / ".harness/epics/test"
        (self.repo / "tests").mkdir()
        (self.repo / "value.py").write_text("v1 = 0\nv2 = 0\n")
        (self.repo / "tests/test_default.py").write_text(
            "import unittest\nclass Test(unittest.TestCase):\n    def test_default(self): pass\n")
        self.task = task_for(self.repo, None, "two features")
        self.provider = Stories()

    def test_plan_budget_block_and_continue(self):
        execute(self.root, self.provider, self.provider, task=self.task, plan_only=True)
        board = tickets(self.root, "next")
        self.assertEqual(board["blocked"][0]["waiting_on"], [1])
        self.assertEqual(tickets(self.root, "trace")["declared_ids"], ["R1", "R2"])
        with self.assertRaisesRegex(ValueError, "预算"):
            execute(self.root, self.provider, self.provider, limits=Limits(calls=6))
        failed = read(self.root / "epic.json")
        self.assertEqual(failed["jobs"]["1"]["status"], "ACCEPTED")
        self.assertEqual(failed["jobs"]["2"]["status"], "STOPPED")
        self.assertEqual(self.provider.plans, [1])
        execute(self.root, self.provider, self.provider, limits=Limits(calls=11))
        self.assertEqual(self.provider.plans, [1, 2])
        state = read(self.root / "epic.json")
        self.assertEqual(state["status"], "ACCEPTED")
        self.assertEqual(tickets(self.root, "status")["counts"]["done"], 2)
        self.assertEqual(read(Path(state["budget_from"]) / "usage.json")["cumulative"]["calls"], 11)
        self.assertEqual(read(self.root / ".harness/task.json" / state["final"] / "result.json")["tests_ran"], 3)

    def test_invalid_dependencies(self):
        with self.assertRaises(ValueError):
            validate([dict(title="x", description="x", verify="x", after=[1])])

    def test_native_ticket_lint_and_cycle_detection(self):
        execute(self.root, self.provider, self.provider, task=self.task, plan_only=True)
        lint_ok = tickets(self.root, "lint")
        self.assertTrue(lint_ok["clean"])
        self.assertTrue((self.root / "epic-work" / "tickets" / "tickets.toml").is_file())
        body1 = tickets(self.root, "body", "1")
        self.assertEqual(body1["title"], "Card 1")
        self.assertIn("Implement number 1", body1["body"])
        # Inject duplicate title and verify lint flags it
        tickets(self.root, "add", entry=dict(
            type="story", title="Card 1", description="dup", verify="dup", covers=["R1"], after=[2],
        ))
        lint_bad = tickets(self.root, "lint")
        self.assertFalse(lint_bad["clean"])
        self.assertTrue(any("标题重复" in issue for issue in lint_bad["issues"]))
