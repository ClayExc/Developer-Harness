import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from harness.runner import run, save, read, history
from harness.evidence import health, Incomplete


class Project(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "项目 A"
        self.repo.mkdir()
        self.script = self.repo / "check.py"
        self.script.write_text("print('ok')", encoding="utf8")
        self.path = self.repo.parent / "check.json"
        self.task = dict(project=self.repo.name, requirement="检查工程", include=["*.py"],
                         command=["{python}", "check.py"])

    def check(self, expected):
        save(self.path, self.task)
        result, out = run(self.path)
        self.assertEqual(expected, result["status"], result)
        self.assertEqual(read(out / "result.json"), result)
        self.assertEqual(read(out / "task.json"), self.task)
        self.assertIn(expected, (out / "report.md").read_text(encoding="utf8"))
        return out

    def test_init_run_history(self):
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "harness", *args], capture_output=True)
        args = ("init", "--project", str(self.repo), "--requirement", "检查", "--include", "*.py",
                str(self.path), "--", "{python}", "check.py")
        self.assertEqual(cli(*args).returncode, 0)
        self.assertEqual(cli(*args).returncode, 2)
        self.assertEqual(cli("run", str(self.path)).returncode, 0)
        self.assertIn(b"PASS", cli("history", str(self.path)).stdout)

    def test_retest_after_change(self):
        self.script.write_text("raise SystemExit(3)")
        failed = self.check("COMMAND_FAILED")
        self.script.write_text("from pathlib import Path\nPath('check.py').unlink()")
        passed = self.check("PASS")
        self.assertTrue(self.script.exists())
        self.assertNotEqual(failed, passed)
        report = (passed / "report.md").read_text(encoding="utf8")
        self.assertIn(failed.name, report)
        self.assertIn("check.py", report)
        self.assertEqual([r["status"] for r in history(passed.parent)], ["PASS", "COMMAND_FAILED"])

    def test_ref_does_not_include_local_fix(self):
        def git(*args):
            return subprocess.check_output(["git", "-C", self.repo, *args]).strip().decode()
        git("init", "-q")
        git("add", "check.py")
        git("-c", "user.name=Test", "-c", "user.email=fixture.invalid", "commit", "-qm", "test")
        self.script.write_text("raise SystemExit(3)")
        self.check("COMMAND_FAILED")
        result, _ = run(self.path, "HEAD")
        self.assertEqual(result["commit"], git("rev-parse", "HEAD"))
        self.assertEqual(result["status"], "PASS")
        self.task["required_files"] = ["extra.py"]
        (self.repo / "extra.py").touch()
        save(self.path, self.task)
        self.assertEqual(run(self.path, "HEAD")[0]["status"], "MISSING_FILES")
        self.assertEqual(self.script.read_text(), "raise SystemExit(3)")

    def test_missing_file_stops_command(self):
        self.task["required_files"] = ["extra.py"]
        first = self.check("MISSING_FILES")
        self.assertFalse((first / "command.log").exists())
        second = read(self.check("MISSING_FILES") / "result.json")
        self.assertEqual(second["first_seen"], first.name)
        self.assertEqual(second["occurrences"], 2)
        self.task["requirement"] = "修改验收要求"
        self.assertEqual(read(self.check("MISSING_FILES") / "result.json")["occurrences"], 1)

    def test_environment_and_excluded_files(self):
        self.task.update(include=["*"], env={"HARNESS_TEST": "ok"})
        (self.repo / ".env").touch()
        self.script.write_text("import os\nassert os.environ['HARNESS_TEST'] == 'ok'\n"
                               "assert not os.path.exists('.env')")
        self.check("PASS")

    def test_timeout(self):
        self.task["timeout"] = 1
        self.script.write_text("import time; time.sleep(15)")
        self.check("INCOMPLETE")

    def test_invalid_path(self):
        self.task["include"] = ["../*.py"]
        self.check("INCOMPLETE")

    def test_junit_must_be_fresh_and_complete(self):
        self.task.update(required_tests=["a::b"], command=["{python}", "check.py", "{junit}"])
        case = '<testcase classname="a" name="b"/>'
        for xml, expected in [(case, "PASS"), ("", "INCOMPLETE"), (case * 2, "INCOMPLETE"),
                              (case.replace("a\"", "x\""), "INCOMPLETE"),
                              (case.replace("/>", "><skipped/></testcase>"), "INCOMPLETE")]:
            self.script.write_text(f"import sys\nopen(sys.argv[1],'w').write('<testsuite>{xml}</testsuite>')")
            self.check(expected)
        self.script.write_text("pass")
        self.check("INCOMPLETE")

    def test_health(self):
        self.task.update(version="v2", environment="local", document="doc",
                         command=["{python}", "check.py", "{observation}"])
        sample = dict(version="v2", cache_hit=False, candidates=1, documents=["doc"],
                      calls=1, applied=True, reason=None)
        for change, status in [({"version": "v1"}, "VERSION_MISMATCH"),
                               ({"applied": False, "reason": "timeout"}, "DEGRADED"),
                               ({"cache_hit": True}, "INCOMPLETE"), ({}, "PASS")]:
            payload = json.dumps(sample | change)
            self.script.write_text(f"import sys\nopen(sys.argv[1],'w').write({payload!r})")
            self.check(status)
        for bad in ({"documents": []}, {"calls": 0}, {"reason": "timeout"}, {"candidates": False}):
            with self.assertRaises(Incomplete):
                health(sample | bad, "v2", "doc")
