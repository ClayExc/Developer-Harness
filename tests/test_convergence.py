from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from harness.convergence import ReviewLedger, verify_ledger
from harness.runner import fingerprint, save


class LedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = ReviewLedger(self.root)
        self.blocker = {"note": "missing validation", "gate": "REVIEW_VERDICT: blocking=1"}
        self.clear = {"note": "checked", "gate": "REVIEW_VERDICT: blocking=0"}
        issues = self.ledger.record("01", "original", "run1",
                                    {"edge": (1, self.blocker), "reviewer": (0, self.clear)}, {})
        self.key = next(iter(issues))
        self.files = {"calc.py": "if value < 0: raise ValueError"}
        self.closure = dict(id=self.key, file="calc.py", snippet="raise ValueError", evidence="rejects negative")

    def test_silent_approval_keeps_issue_open(self):
        issues = self.ledger.record("02", "new", "run2", {"edge": (0, self.clear)}, self.files)
        self.assertIn(self.key, issues)
        with self.assertRaisesRegex(ValueError, "停止重复"):
            self.ledger.record("03", "new", "run3", {"edge": (0, self.clear)}, self.files)

    def test_reject_stale_or_unrelated_closures(self):
        for revision, role, change in [("original", "edge", {}), ("new", "reviewer", {}),
                                       ("new", "edge", {"snippet": "absent"}), ("new", "edge", {"file": "x"})]:
            result = dict(self.clear, resolutions=[self.closure | change])
            with self.subTest(change=change, role=role), self.assertRaises(ValueError):
                self.ledger.record("02", revision, "run2", {role: (0, result)}, self.files)
            self.assertIn(self.key, self.ledger.open)

    def test_bound_closure_and_historical_tampering(self):
        fixed = dict(self.clear, resolutions=[self.closure])
        for tag, edge in (("01", self.blocker), ("02", fixed)):
            save(self.root / f"{tag}-reviewer.json", self.clear)
            save(self.root / f"{tag}-edge.json", edge)
        issues = self.ledger.record("02", fingerprint(self.files), "run2",
                                    {"edge": (0, fixed), "reviewer": (0, self.clear)}, self.files)
        self.assertFalse(issues)
        result = dict(id="run2", files=self.files)
        self.assertTrue(verify_ledger(self.root, "02", result))
        save(self.root / "01-edge.json", self.clear)
        with self.assertRaisesRegex(ValueError, "发生变化"):
            verify_ledger(self.root, "02", result)

    def test_resume_does_not_erase_blockers(self):
        resumed = ReviewLedger(self.root / "new", self.root)
        self.assertIn(self.key, resumed.open)
        self.assertNotIn(self.key, resumed.prompt("reviewer"))
        self.assertIn(self.key, resumed.prompt("edge"))
