from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest

from harness.agents import Team, job_dir, task_for
from harness.audit import audit
from harness.modules import Board, parse_modules
from harness.runner import read, save


def module(name, *deps, writes=None, reads=None):
    return dict(id=name, description="implement " + name, writes=writes or [name + ".py"],
                reads=reads or [], depends_on=list(deps))


class Modules(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        (self.repo / "tests").mkdir()
        for name in ["a", "b", "both"]:
            (self.repo / f"{name}.py").write_text("value = 0\n", encoding="utf8")
        (self.repo / "tests/test_old.py").write_text(
            "import unittest\nclass Old(unittest.TestCase):\n    def test_ok(self): pass\n")
        self.task = task_for(self.repo, None, "combine values")
        self.modules = [module("a"), module("b"), module("both", "a", "b")]
        self.files = ["a.py", "b.py", "both.py", "tests/test_old.py"]
        self.sync = Barrier(3, timeout=5)
        self.calls = []
        self.incorrect = False
        self.team = Team(job_dir(self.repo), self.respond)

    def respond(self, role, prompt):
        self.calls.append(role)
        if role == "planner":
            return dict(files=self.files, steps=["compose"], acceptance=["both.value == 3"], modules=self.modules)
        if role == "tester":
            self.sync.wait()
            return {"edits": [dict(path="tests/test_new.py", old="", new=(
                "import unittest\nimport both\nclass New(unittest.TestCase):\n"
                "    def test_combine(self): self.assertEqual(both.value, 3)\n"))]}
        if role == "developer":
            key = prompt.split("Your module: ")[1].splitlines()[0]
            self.calls.append(key)
            if key in ("a", "b"):
                self.sync.wait()
                change = "value = 1" if key == "a" else "value = 2"
                if self.incorrect and key == "a":
                    key = "b"
            else:
                self.assertIn("value = 1", prompt)
                self.assertIn("value = 2", prompt)
                change = "import a, b\nvalue = a.value + b.value"
            return {"edits": [dict(path=key + ".py", old="value = 0", new=change)]}
        self.assertIn(role, ("reviewer", "edge"))
        self.assertIn("value = a.value + b.value", prompt)
        return {"gate": "REVIEW_VERDICT: blocking=0", "note": "checked"}

    respond.name = "scripted"

    def test_parallel_dependency_and_audit(self):
        result = self.team.start(self.task)
        root = self.team.root
        self.assertEqual(audit(root), result)
        board = read(root / "modules.json")
        self.assertEqual(board["critical_path"], ["a", "both"])
        self.assertEqual(board["remaining"], [])
        rows = board["tasks"]
        for key in ("a", "b"):
            self.assertLessEqual(rows[key]["ended"], rows["both"]["started"])
        save(root / "module-a.json", {})
        with self.assertRaisesRegex(ValueError, "模块交付"):
            audit(root)

    def test_failure_blocks_dependents_and_resume_reuses_peer(self):
        self.incorrect = True
        with self.assertRaisesRegex(ValueError, "范围"):
            self.team.start(self.task)
        rows = read(self.team.root / "modules.json")["tasks"]
        self.assertEqual(rows["both"]["status"], "BLOCKED")
        self.assertNotIn("both", self.calls)
        self.assertEqual((self.repo / "b.py").read_text(), "value = 0\n")
        self.incorrect = False
        self.sync = Barrier(1)
        self.calls.clear()
        resumed = Team(job_dir(self.repo), self.respond)
        resumed.start(self.task, resume=self.team.root)
        self.assertNotIn("b", self.calls)
        self.assertIn("both", self.calls)
        self.assertTrue(read(resumed.root / "modules.json")["tasks"]["b"]["reused"])

    def test_reject_invalid_graph(self):
        invalid = [[module("a", "b")], [module("a", "b"), module("b", "a")],
                   [module("a"), module("a")], [module("x", writes=["../x.py"])],
                   [module("x", writes=["a.py"]), module("b", reads=["a.py"])],
                   [module("a"), module("b", writes=["a.py"])],
                   [module("a", writes=["unselected/file.py"])], [module("a", reads=["missing.py"])]]
        for rows in invalid:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                parse_modules(dict(modules=rows), self.task, self.files)

    def test_transitive_read_and_serial_writes(self):
        rows = [module("first", writes=["new.py"]), module("second", "first", reads=["new.py"]),
                module("third", "second", writes=["new.py"])]
        tasks = parse_modules(dict(modules=rows), self.task, self.files)
        self.assertEqual(tasks["third"]["ancestors"], ["first", "second"])

    def test_slow_peer_does_not_block_independent_chain(self):
        graph = parse_modules(dict(modules=[module("a"), module("b"), module("both", "a")]),
                              self.task, self.files)
        started = Event()
        def dispatch(role, key):
            if key == "b":
                self.assertTrue(started.wait(3))
            if key == "both":
                started.set()
            return {"edits": [{"path": key + ".py"}]}
        dispatch.name = "scripted"
        Board(self.repo, graph).execute(dispatch, lambda t: t["task_id"], lambda edits: [edits[0]["path"]])
        self.assertTrue(started.is_set())
