import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from harness.doctor import _classify_webhook_url, detect_environment, diagnose, format_report
from harness.runner import run, save
from harness.workflow import Workflow


class DoctorEnvironmentTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = Path(tmp.name)

    def test_offline_detection_and_zero_secret_leakage(self):
        api_secret = uuid4().hex
        hook_marker = uuid4().hex
        webhook_secret = f"https://hooks.example.com/services/{hook_marker}"
        host_secret = uuid4().hex
        fake_bins = {
            "git": "/usr/bin/git",
            "uv": None,
            "codex": "/usr/local/bin/codex",
            "claude": None,
            "pytest": "/usr/bin/pytest",
        }
        fake_specs = {"apscheduler": object(), "tzdata": None, "yaml": object()}
        fake_env = {
            "DEEPSEEK_API_KEY": api_secret,
            "HARNESS_WEBHOOK_URL": webhook_secret,
            "ANTIGRAVITY_CLI": host_secret,
            "CODEX_SANDBOX": "read-only",
            "CLAUDECODE": "1",
            "CURSOR_TRACE_ID": "trace-xyz",
            "OPENCODE_CONFIG": "/tmp/opencode.json",
        }
        with (
            patch("shutil.which", side_effect=lambda name: fake_bins.get(name)),
            patch("importlib.util.find_spec", side_effect=lambda name: fake_specs.get(name)),
            patch("os.environ", fake_env),
            patch("subprocess.run", side_effect=AssertionError("detect_environment must not execute binaries")),
        ):
            report = diagnose(cwd=self.cwd)
            rendered = format_report(report)

        env = report["environment"]
        self.assertTrue(report["ready"])
        self.assertTrue(env["ready"])
        self.assertTrue(env["python"]["supported"])
        self.assertEqual(env["clis"]["by_group"]["vcs"]["git"], {"available": True, "path": "/usr/bin/git"})
        self.assertEqual(env["clis"]["by_group"]["packaging"]["uv"], {"available": False, "path": None})
        self.assertEqual(env["clis"]["by_group"]["agents"]["codex"], {"available": True, "path": "/usr/local/bin/codex"})
        self.assertEqual(env["clis"]["by_group"]["agents"]["claude"], {"available": False, "path": None})
        self.assertEqual(env["clis"]["by_group"]["testing"]["pytest"], {"available": True, "path": "/usr/bin/pytest"})

        self.assertFalse(env["extras"]["schedule"]["available"])
        self.assertEqual(env["extras"]["schedule"]["missing"], ["tzdata"])
        self.assertTrue(env["extras"]["epic"]["available"])

        self.assertTrue(env["credentials"]["deepseek_api_key_set"])
        self.assertEqual(env["credentials"]["webhook_url"], "valid")
        self.assertEqual(env["providers_ready"], ["codex", "deepseek"])
        self.assertEqual(env["host_hints"], ["antigravity", "claude-code", "codex", "cursor", "opencode"])

        serialized = json.dumps(report, ensure_ascii=False)
        for secret in (api_secret, webhook_secret, hook_marker, host_secret, "trace-xyz"):
            self.assertNotIn(secret, serialized)
            self.assertNotIn(secret, rendered)
        self.assertIn("Developer Harness 诊断 · READY", rendered)
        self.assertIn("schedule=缺失(tzdata)", rendered)
        self.assertIn("epic=OK", rendered)

    def test_not_ready_when_python_or_git_missing(self):
        with (
            patch.object(sys, "version_info", (3, 11, 9)),
            patch("shutil.which", return_value=None),
            patch("importlib.util.find_spec", return_value=None),
            patch("os.environ", {}),
        ):
            report = diagnose(cwd=self.cwd)
            rendered = format_report(report)

        self.assertFalse(report["ready"])
        self.assertFalse(report["environment"]["python"]["supported"])
        self.assertEqual(report["environment"]["providers_ready"], [])
        self.assertEqual(report["environment"]["host_hints"], [])
        self.assertIn("NOT READY", rendered)
        joined = "\n".join(report["next_steps"])
        self.assertIn("Python 3.12+", joined)
        self.assertIn("git", joined)
        self.assertIn("DEEPSEEK_API_KEY", joined)
        self.assertIn('pip install ".[schedule]"', joined)

    def test_root_hint_detection(self):
        (self.cwd / ".codex").mkdir()
        with (
            patch("shutil.which", return_value="/usr/bin/git"),
            patch("importlib.util.find_spec", return_value=object()),
            patch("os.environ", {"CLAUDECODE": "   "}),
        ):
            env = detect_environment(cwd=self.cwd)
        self.assertEqual(env["host_hints"], ["codex"])

    def test_webhook_url_validation(self):
        cases = [
            ("", "unset"),
            ("   ", "unset"),
            ("https://hooks.example.com/token/abc", "valid"),
            ("http://127.0.0.1:8080/hook", "valid"),
            ("http://localhost:9000/hook", "valid"),
            ("http://[::1]:9000/hook", "valid"),
            ("http://example.com/hook", "invalid"),
            ("https://user:pass" + chr(64) + "example.com/hook", "invalid"),
            ("https://user" + chr(64) + "example.com/hook", "invalid"),
            ("https://example.com/hook#frag", "invalid"),
            ("ftp://example.com/hook", "invalid"),
            ("https://example.com:badport/hook", "invalid"),
            ("https://example.com/has space", "invalid"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(_classify_webhook_url(raw), expected)

        with (
            patch("shutil.which", side_effect=lambda name: "/usr/bin/git" if name == "git" else None),
            patch("importlib.util.find_spec", return_value=object()),
            patch("os.environ", {"HARNESS_WEBHOOK_URL": "http://example.com/insecure"}),
        ):
            report = diagnose(cwd=self.cwd)
        self.assertEqual(report["environment"]["credentials"]["webhook_url"], "invalid")
        self.assertTrue(any("HARNESS_WEBHOOK_URL" in step for step in report["next_steps"]))
        self.assertNotIn("example.com/insecure", json.dumps(report, ensure_ascii=False))


class DoctorTaskReadinessTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.project = self.base / "project"
        self.project.mkdir()
        (self.project / "app.py").write_text("print('ok')\n", encoding="utf8")
        self.task_path = self.base / "task.json"
        self.task = {
            "project": "project",
            "requirement": "验证诊断与状态流转",
            "include": ["*.py", "产品守则.md"],
            "required_files": ["app.py"],
            "command": ["{python}", "-c", "print('Ran 1 test in 0.001s')"],
        }
        save(self.task_path, self.task)

    def _mock_ready_env(self):
        return (
            patch("shutil.which", side_effect=lambda name: f"/bin/{name}" if name in {"git", "codex"} else None),
            patch("importlib.util.find_spec", return_value=object()),
            patch("os.environ", {}),
        )

    def test_healthy_task_with_principles(self):
        (self.project / "产品守则.md").write_text("# 产品守则\n诚实门禁。\n", encoding="utf8")
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            report = diagnose(self.task_path, cwd=self.base)
            rendered = format_report(report)

        self.assertTrue(report["ready"])
        task = report["task"]
        self.assertTrue(task["ok"])
        self.assertEqual(task["files_count"], 2)
        self.assertEqual(task["missing"], [])
        self.assertTrue(task["has_principles"])
        self.assertEqual(task["status"], "待计划")
        self.assertIsNone(task["error"])
        self.assertIn("已检测到 产品守则.md", rendered)

    def test_missing_required_files_marks_not_ready(self):
        save(self.task_path, self.task | {"required_files": ["app.py", "missing.py"]})
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            report = diagnose(self.task_path, cwd=self.base)
            rendered = format_report(report)

        self.assertFalse(report["ready"])
        task = report["task"]
        self.assertFalse(task["ok"])
        self.assertEqual(task["missing"], ["missing.py"])
        self.assertIn("missing.py", task["error"])
        self.assertIn("NOT READY", rendered)
        self.assertIn("missing.py", rendered)

    def test_invalid_json_task_reports_clear_error(self):
        bad_path = self.base / "broken.json"
        bad_path.write_text("{not valid json", encoding="utf8")
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            report = diagnose(bad_path, cwd=self.base)
            rendered = format_report(report)

        self.assertFalse(report["ready"])
        self.assertFalse(report["task"]["ok"])
        self.assertTrue(report["task"]["error"])
        self.assertIn("NOT READY", rendered)

    def test_missing_project_directory_reports_error(self):
        save(self.task_path, self.task | {"project": "nonexistent_dir"})
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            report = diagnose(self.task_path, cwd=self.base)
        self.assertFalse(report["ready"])
        self.assertFalse(report["task"]["ok"])
        self.assertIn("找不到项目目录", report["task"]["error"])

    def test_next_steps_across_workflow_states(self):
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            r_plan = diagnose(self.task_path, cwd=self.base)
            self.assertEqual(r_plan["task"]["status"], "待计划")
            self.assertEqual(r_plan["next_steps"][0], f"harness plan {self.task_path}")

            flow = Workflow(self.task_path)
            flow.plan()
            r_run = diagnose(self.task_path, cwd=self.base)
            self.assertEqual(r_run["task"]["status"], "待执行")
            self.assertEqual(r_run["next_steps"][0], f"harness run {self.task_path}")

            result, _ = run(self.task_path)
            self.assertEqual(result["status"], "PASS")
            r_review = diagnose(self.task_path, cwd=self.base)
            self.assertEqual(r_review["task"]["status"], "待审查")
            self.assertEqual(r_review["next_steps"][0], f"harness review {self.task_path}")

            flow.review("approve", "已核对所有输出")
            r_accept = diagnose(self.task_path, cwd=self.base)
            self.assertEqual(r_accept["task"]["status"], "待验收")
            self.assertEqual(r_accept["next_steps"][0], f"harness accept {self.task_path}")

            flow.accept()
            r_done = diagnose(self.task_path, cwd=self.base)
            self.assertEqual(r_done["task"]["status"], "已验收")
            self.assertIn(f"harness run {self.task_path}", r_done["next_steps"][0])

    def test_real_unmocked_smoke(self):
        report = diagnose(self.task_path, cwd=self.base)
        self.assertTrue(report["task"]["ok"])
        self.assertIn("python", report["environment"])
        rendered = format_report(report)
        self.assertIn("[环境]", rendered)
        self.assertIn("[任务]", rendered)
        self.assertIn("[下一步]", rendered)

        repo_root = Path(__file__).resolve().parent.parent
        self_task = repo_root / "tasks" / "self.json"
        if self_task.is_file():
            self_report = diagnose(self_task, cwd=repo_root)
            self.assertTrue(self_report["task"]["ok"])
            self.assertTrue(self_report["task"]["has_principles"])
            self.assertEqual(self_report["task"]["missing"], [])
            self.assertGreater(self_report["task"]["files_count"], 10)
            self.assertIsNotNone(self_report["maturity"])

    def test_zero_config_doctor_bare_python_project_read_only_l0(self):
        bare = self.base / "bare_py"
        (bare / "pkg").mkdir(parents=True)
        (bare / "pkg" / "__init__.py").write_text("X = 1\n", encoding="utf8")
        (bare / "tests").mkdir()
        (bare / "tests" / "test_pkg.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.assertEqual(1, 1)\n",
            encoding="utf8",
        )
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            report = diagnose(cwd=bare)
            rendered = format_report(report)

        self.assertTrue(report["ready"])
        self.assertFalse((bare / ".harness").exists(), "doctor L0 preview must not write to disk")
        task = report["task"]
        self.assertIsNotNone(task)
        self.assertTrue(task["ok"])
        self.assertTrue(task["inferred"])
        self.assertEqual(task["path"], "<自动推断 L0>")
        self.assertEqual(task["status"], "L0 就绪（零配置）")
        self.assertEqual(task["files_count"], 2)
        self.assertEqual(report["maturity"]["level"], "L0")
        self.assertEqual(report["next_steps"][0], "harness run")
        self.assertIn("[成熟度] L0 · 开发阶段（零配置快速起步）", rendered)
        self.assertIn("升级建议:", rendered)

    def test_doctor_maturity_progression_and_ambiguous_tasks(self):
        p1, p2, p3 = self._mock_ready_env()
        with p1, p2, p3:
            # L1: explicit task
            r_l1 = diagnose(self.task_path, cwd=self.base)
            self.assertEqual(r_l1["maturity"]["level"], "L1")
            rendered_l1 = format_report(r_l1)
            self.assertIn("[成熟度] L1 · 开发阶段（契约审查与验收）", rendered_l1)
            self.assertIn("升级建议:", rendered_l1)

            # L2: task with release
            l2_path = self.base / "l2.json"
            save(l2_path, self.task | {"release": {"build": ["echo", "ok"], "artifact": "dist/a.whl"}})
            r_l2 = diagnose(l2_path, cwd=self.base)
            self.assertEqual(r_l2["maturity"]["level"], "L2")
            rendered_l2 = format_report(r_l2)
            self.assertIn("[成熟度] L2 · 上线阶段（提交构建与实例核验）", rendered_l2)
            self.assertIn("升级建议:", rendered_l2)

            # L3: task with alerts config (no upgrade_hint)
            l3_path = self.base / "l3.json"
            save(l3_path, self.task | {"alerts": {"failures": 2}})
            r_l3 = diagnose(l3_path, cwd=self.base)
            self.assertEqual(r_l3["maturity"]["level"], "L3")
            rendered_l3 = format_report(r_l3)
            self.assertIn("[成熟度] L3 · 巡检阶段（持续看护与可观测运维）", rendered_l3)
            self.assertNotIn("升级建议:", rendered_l3)

            # Ambiguous multiple tasks in tasks/
            amb = self.base / "ambiguous"
            (amb / "tasks").mkdir(parents=True)
            save(amb / "tasks" / "a.json", self.task | {"project": ".."})
            save(amb / "tasks" / "b.json", self.task | {"project": "..", "requirement": "任务 B"})
            r_amb = diagnose(cwd=amb)
            self.assertTrue(r_amb["ready"])
            self.assertIsNone(r_amb["task"])
            self.assertIsNone(r_amb["maturity"])
            self.assertTrue(any("检测到多个任务清单" in s for s in r_amb["next_steps"]))

    def test_cli_version_flag(self):
        from harness import __version__
        repo_root = Path(__file__).resolve().parent.parent
        for flag in ("--version", "-V"):
            proc = subprocess.run(
                [sys.executable, "-m", "harness", flag],
                cwd=repo_root, capture_output=True, text=True, encoding="utf8",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), f"developer-harness {__version__}")


if __name__ == "__main__":
    unittest.main()
