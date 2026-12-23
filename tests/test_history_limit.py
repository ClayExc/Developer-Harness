import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class HistoryLimitTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.task = Path(temporary.name) / "history task.json"
        self.history_root = self.task.parent / ".harness" / self.task.name
        self.history_root.mkdir(parents=True)
        self.rows = [
            dict(id="20260101-000001", source="workspace", status="PASS", detail="first run"),
            dict(id="20260101-000002", source="HEAD", status="COMMAND_FAILED", detail="second run"),
            dict(id="20260101-000003", source="workspace", status="INCOMPLETE", detail="third run"),
            dict(id="20260101-000004", source="HEAD", status="PASS", detail="fourth run"),
        ]

    def create_history(self):
        # Creation order deliberately differs from chronological order.
        for index in (2, 0, 3, 1):
            row = self.rows[index]
            directory = self.history_root / row["id"]
            directory.mkdir()
            result = directory / "result.json"
            result.write_text(json.dumps(row), encoding="utf8")
            timestamp = 1767225600 + index
            os.utime(result, (timestamp, timestamp))
            os.utime(directory, (timestamp, timestamp))

    def cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-m", "harness", "history", str(self.task), *arguments],
            capture_output=True,
            text=True,
        )

    def assert_history(self, result, expected):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout.splitlines(),
            [" ".join(row[key] for key in ("id", "source", "status", "detail"))
             for row in expected],
        )

    def test_default_displays_all_in_original_order(self):
        self.create_history()
        self.assert_history(self.cli(), self.rows[::-1])

    def test_limit_selects_most_recent_runs_in_original_order(self):
        self.create_history()
        for limit in (1, 2, 3):
            with self.subTest(limit=limit):
                self.assert_history(
                    self.cli("--limit", str(limit)), self.rows[::-1][:limit]
                )

    def test_limit_at_or_above_history_size_displays_all(self):
        self.create_history()
        for limit in (4, 5, 18446744073709551616, sys.maxsize + 1):
            with self.subTest(limit=limit):
                self.assert_history(self.cli("--limit", str(limit)), self.rows[::-1])

    def test_empty_history(self):
        for arguments in ((), ("--limit", "1"), ("--limit", "18446744073709551616")):
            with self.subTest(arguments=arguments):
                self.assert_history(self.cli(*arguments), [])

    def test_invalid_limits_are_argparse_errors(self):
        self.create_history()
        for value in ("0", "-1", "1.5", "abc", ""):
            with self.subTest(value=value):
                result = self.cli("--limit", value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertIn("usage:", result.stderr)
                self.assertIn("error:", result.stderr)
                self.assertIn("argument --limit:", result.stderr)

    def test_missing_limit_value_is_argparse_error(self):
        self.create_history()
        result = self.cli("--limit")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("usage:", result.stderr)
        self.assertIn("error:", result.stderr)
        self.assertIn("argument --limit: expected one argument", result.stderr)


if __name__ == "__main__":
    unittest.main()
