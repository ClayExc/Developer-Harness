from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from harness.agents import Team, job_dir, task_for
from harness.audit import audit
from harness.runner import read, run, save
from harness.workflow import Workflow


class Workspace(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.task = self.root / "workspace.json"
        for repo, source in [("pricing", "def amount(x): return x\n"),
                             ("consumer", "def display(x): return str(x)\n")]:
            path = self.root / repo
            (path / "tests").mkdir(parents=True)
            (path / "__init__.py").touch()
            (path / "api.py").write_text(source)
            (path / "tests/test_api.py").write_text(
                "import unittest\nimport api\nclass Existing(unittest.TestCase):\n"
                "    def test_api(self): self.assertTrue(hasattr(api, '__file__'))\n")
            if repo == "consumer":
                (path / "test_contract.py").write_text(
                    "import unittest\nfrom pricing.api import amount\nfrom consumer.api import display\n"
                    "class Contract(unittest.TestCase):\n"
                    "    def test_compatible(self): self.assertEqual(display(amount(3)), '3')\n")
            for args in [["init", "-q"], ["add", "."], ["-c", "user.name=Tests", "-c",
                         "user.email=fixture.invalid", "commit", "-qm", "baseline"]]:
                subprocess.run(["git", "-C", path, *args], check=True)
        cmd = ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"]
        self.config = dict(project=".", requirement="change API", repositories={"pricing": cmd, "consumer": cmd},
                           include=["pricing/**/*.py", "consumer/**/*.py"],
                           command=["{python}", "-m", "unittest", "consumer.test_contract", "-v"])
        save(self.task, self.config)

    def provider(self, role, prompt):
        if role == "planner":
            return dict(files=["pricing/api.py", "consumer/api.py", "consumer/test_contract.py"],
                        steps=["price", "display"], acceptance=["display(3, True) == '6'"],
                        modules=[dict(id="pricing", description="double", writes=["pricing/api.py"]),
                                 dict(id="consumer", description="format", depends_on=["pricing"],
                                      writes=["consumer/api.py"])])
        if role == "developer":
            if "Your module: pricing" in prompt:
                return {"edits":[dict(path="pricing/api.py", old="def amount(x): return x",
                                      new="def amount(x, double=False): return x*2 if double else x")]}
            self.assertIn("def amount(x, double=False)", prompt)
            return {"edits":[dict(path="consumer/api.py", old="def display(x): return str(x)",
                                  new="def display(x, double=False):\n    from pricing.api import amount\n"
                                      "    return str(amount(x, double))")]}
        if role == "tester":
            return {"edits":[dict(path="consumer/tests/test_new.py", old="",
                                  new="import unittest,sys\nsys.path.insert(0, '..')\nfrom consumer.api import display\n"
                                      "class TestNew(unittest.TestCase):\n"
                                      "    def test_new(self): self.assertEqual(display(3, True), '6')\n")]}
        self.assertIn(role, {"reviewer", "edge"})
        return {"gate":"REVIEW_VERDICT: blocking=0", "note":"verified"}

    provider.name = "script"

    def test_two_repos_and_integration(self):
        team = Team(job_dir(self.root), self.provider)
        task = task_for(self.root, self.task, "change API")
        accepted = team.start(task)
        self.assertEqual(audit(team.root), accepted)
        record = read(accepted.parent / "result.json")
        self.assertEqual(set(record["revisions"]), {"consumer", "pricing"})
        self.assertEqual(set(record["suites"]), {"consumer", "pricing", "_integration"})
        self.assertEqual(record["tests_ran"], 4)
        subprocess.run(["git", "-C", self.root / "pricing", "-c", "user.name=Test", "-c",
                        "user.email=fixture.invalid", "commit", "--allow-empty", "-qm", "other"], check=True)
        with self.assertRaisesRegex(ValueError, "子仓库版本"):
            audit(team.root)

    def test_one_failure_blocks_whole(self):
        (self.root / "pricing/tests/test_api.py").write_text("raise AssertionError('failure')")
        result, out = run(self.task)
        self.assertEqual(result["status"], "COMMAND_FAILED")
        self.assertEqual(result["suites"]["_integration"]["status"], "PASS")
        self.assertTrue((out / "suites/pricing/command.log").is_file())

    def test_ambiguous_scope_rejected(self):
        save(self.task, dict(self.config, include=["**/*.py"]))
        with self.assertRaisesRegex(ValueError, "显式"):
            Workflow(self.task)
        save(self.task, self.config)
        result, _ = run(self.task, "HEAD")
        self.assertEqual(result["status"], "INCOMPLETE")
