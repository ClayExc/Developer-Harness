"""Unit tests for harness.bootstrap zero-config discovery, L0-L3 scaffolding, and Skill export."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from harness.bootstrap import (
    DEFAULT_TASK_REL,
    detect_maturity_level,
    export_skill,
    generate_assertions_template,
    generate_schedule_template,
    infer_project_task,
    resolve_task,
)
from harness.evidence import evaluate_assertions, validate_assertions
from harness.integrations import ASSETS
from harness.runner import checked, read, save


def _make_python_project(root: Path, *, pytest_style: bool = False, with_pyproject: bool = False) -> Path:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf8")
    (root / "tests").mkdir(parents=True, exist_ok=True)
    if pytest_style:
        (root / "tests" / "test_demo.py").write_text("def test_ok():\n    assert True\n", encoding="utf8")
    else:
        (root / "tests" / "test_demo.py").write_text(
            "import unittest\n\nclass DemoTest(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n",
            encoding="utf8",
        )
    if with_pyproject:
        (root / "pyproject.toml").write_text(
            '[project]\nname = "My-Demo.Pkg"\nversion = "1.2.3"\n',
            encoding="utf8",
        )
    return root


def _minimal_task(project: str = "..", **extra) -> dict:
    base = {
        "project": project,
        "requirement": "测试任务",
        "include": ["pkg/**/*.py", "tests/**/*.py"],
        "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
    }
    base.update(extra)
    return base


class BootstrapResolveTaskTests(unittest.TestCase):
    def test_explicit_path_absolute_and_relative(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            explicit = root / "custom" / "task.json"
            resolved, kind = resolve_task(explicit, cwd=root)
            self.assertEqual((resolved, kind), (explicit, "explicit"))

            rel_resolved, rel_kind = resolve_task(Path("custom/task.json"), cwd=root)
            self.assertEqual((rel_resolved, rel_kind), (explicit, "explicit"))

    def test_priority_existing_default_over_repo_self(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            default_path = root / DEFAULT_TASK_REL
            default_path.parent.mkdir(parents=True)
            save(default_path, _minimal_task())
            self_path = root / "tasks" / "self.json"
            self_path.parent.mkdir(parents=True)
            save(self_path, _minimal_task())

            resolved, kind = resolve_task(None, cwd=root)
            self.assertEqual((resolved, kind), (default_path, "existing-default"))

    def test_priority_repo_self_over_other_tasks(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tasks_dir = root / "tasks"
            tasks_dir.mkdir(parents=True)
            self_path = tasks_dir / "self.json"
            save(self_path, _minimal_task())
            save(tasks_dir / "build.json", _minimal_task(requirement="构建任务"))

            resolved, kind = resolve_task(None, cwd=root)
            self.assertEqual((resolved, kind), (self_path, "repo-self"))

    def test_single_task_ignores_non_task_json(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tasks_dir = root / "tasks"
            tasks_dir.mkdir(parents=True)
            dev_path = tasks_dir / "dev.json"
            save(dev_path, _minimal_task())
            save(tasks_dir / "schedule.json", generate_schedule_template(dev_path, tasks_dir / "schedule.json"))
            save(tasks_dir / "assertions.json", generate_assertions_template())
            (tasks_dir / "broken.json").write_text("{not valid json", encoding="utf8")

            resolved, kind = resolve_task(None, cwd=root)
            self.assertEqual((resolved, kind), (dev_path, "single-task"))

    def test_multiple_ambiguous_tasks_raises_value_error(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tasks_dir = root / "tasks"
            tasks_dir.mkdir(parents=True)
            save(tasks_dir / "alpha.json", _minimal_task(requirement="任务 A"))
            save(tasks_dir / "beta.json", _minimal_task(requirement="任务 B"))

            with self.assertRaisesRegex(ValueError, "检测到多个任务清单.*alpha.json.*beta.json"):
                resolve_task(None, cwd=root, create_default=True)

    def test_zero_config_create_default_and_read_only_failure(self):
        with TemporaryDirectory() as tmp:
            root = _make_python_project(Path(tmp).resolve())
            with self.assertRaises(FileNotFoundError):
                resolve_task(None, cwd=root, create_default=False)

            created, kind = resolve_task(None, cwd=root, create_default=True)
            self.assertEqual(kind, "auto-created")
            self.assertEqual(created, root / DEFAULT_TASK_REL)
            data = checked(read(created))
            self.assertEqual(data["project"], "..")
            self.assertTrue(data["require_count"])

            again, kind2 = resolve_task(None, cwd=root, create_default=False)
            self.assertEqual((again, kind2), (created, "existing-default"))


class BootstrapInferTaskTests(unittest.TestCase):
    def test_detects_unittest_and_pytest_and_doc_files(self):
        with TemporaryDirectory() as tmp:
            uni_root = _make_python_project(Path(tmp).resolve() / "uni", pytest_style=False)
            (uni_root / "产品守则.md").write_text("# 守则\n", encoding="utf8")
            (uni_root / "AGENTS.md").write_text("# Agents\n", encoding="utf8")
            uni_task = infer_project_task(uni_root, task_parent=uni_root / ".harness")
            self.assertEqual(uni_task["project"], "..")
            self.assertIn("unittest", uni_task["command"])
            self.assertIn("产品守则.md", uni_task["include"])
            self.assertIn("AGENTS.md", uni_task["include"])
            self.assertEqual(uni_task["include"].count("产品守则.md"), 1)
            self.assertEqual(len(uni_task["acceptance"]), 2)
            checked(uni_task)

            pyt_root = _make_python_project(Path(tmp).resolve() / "pyt", pytest_style=True)
            pyt_task = infer_project_task(pyt_root)
            self.assertIn("pytest", pyt_task["command"])
            self.assertIn("--junitxml={junit}", pyt_task["command"])
            self.assertNotIn("产品守则.md", pyt_task["include"])
            checked(pyt_task)

    def test_ignores_symlink_principles_file(self):
        with TemporaryDirectory() as tmp:
            root = _make_python_project(Path(tmp).resolve() / "proj")
            outside = Path(tmp).resolve() / "outside.md"
            outside.write_text("# secret\n", encoding="utf8")
            link = root / "产品守则.md"
            try:
                os.symlink(outside, link)
            except OSError:
                link.write_text("# placeholder\n", encoding="utf8")
                orig_is_symlink = Path.is_symlink

                def fake_is_symlink(self_path: Path) -> bool:
                    if self_path.name == "产品守则.md":
                        return True
                    return orig_is_symlink(self_path)

                with mock.patch.object(Path, "is_symlink", fake_is_symlink):
                    task = infer_project_task(root)
            else:
                task = infer_project_task(root)
            self.assertNotIn("产品守则.md", task["include"])

    def test_relpath_fallback_when_cross_drive(self):
        with TemporaryDirectory() as tmp:
            root = _make_python_project(Path(tmp).resolve())
            with mock.patch("harness.bootstrap.os.path.relpath", side_effect=ValueError("cross-drive")):
                task = infer_project_task(root, task_parent=root / ".harness")
            self.assertEqual(task["project"], str(root))

    def test_with_release_parses_pyproject_uv_and_pip_fallback(self):
        with TemporaryDirectory() as tmp:
            root = _make_python_project(Path(tmp).resolve(), with_pyproject=True)
            with mock.patch("harness.bootstrap.shutil.which", return_value="/usr/bin/uv"):
                uv_task = infer_project_task(root, with_release=True)
            self.assertEqual(uv_task["release"]["build"], ["uv", "build", "--wheel", "--quiet"])
            self.assertEqual(uv_task["release"]["artifact"], "dist/my_demo_pkg-1.2.3-py3-none-any.whl")

            with mock.patch("harness.bootstrap.shutil.which", return_value=None):
                pip_task = infer_project_task(root, with_release=True)
            self.assertEqual(
                pip_task["release"]["build"],
                ["{python}", "-m", "pip", "wheel", "--no-deps", "-w", "dist", "."],
            )
            self.assertEqual(pip_task["release"]["artifact"], "dist/my_demo_pkg-1.2.3-py3-none-any.whl")

    def test_with_release_fails_cleanly_without_valid_pyproject(self):
        with TemporaryDirectory() as tmp:
            root = _make_python_project(Path(tmp).resolve(), with_pyproject=False)
            with self.assertRaisesRegex(ValueError, "pyproject.toml"):
                infer_project_task(root, with_release=True)

            (root / "pyproject.toml").write_text('[project]\nname = "only-name"\n', encoding="utf8")
            with self.assertRaisesRegex(ValueError, "name 或 version"):
                infer_project_task(root, with_release=True)


class BootstrapTemplatesTests(unittest.TestCase):
    def test_assertions_template_validates_and_evaluates(self):
        spec = generate_assertions_template()
        self.assertEqual(validate_assertions(spec), spec)
        status, _ = evaluate_assertions({"status": "ok", "cache_hit": False, "degraded": False}, spec)
        self.assertEqual(status, "PASS")
        deg_status, _ = evaluate_assertions({"status": "ok", "cache_hit": False, "degraded": True}, spec)
        self.assertEqual(deg_status, "DEGRADED")

    def test_schedule_template_relative_paths_and_defaults(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            task_path = root / "tasks" / "dev.json"
            sched_path = root / "tasks" / "schedule.json"
            sched = generate_schedule_template(task_path, sched_path)
            self.assertEqual(len(sched["checks"]), 1)
            entry = sched["checks"][0]
            self.assertEqual(entry["name"], "dev")
            self.assertEqual(entry["task"], "dev.json")
            self.assertEqual(entry["cron"], "0 9 * * mon-fri")
            self.assertEqual(entry["timezone"], "Asia/Shanghai")
            self.assertTrue(entry["enabled"])
            self.assertFalse(entry["notify"])
            self.assertFalse(entry["auto_repair"])

            nested = generate_schedule_template(root / DEFAULT_TASK_REL, sched_path, name="daily")
            self.assertEqual(nested["checks"][0]["name"], "daily")
            self.assertEqual(nested["checks"][0]["task"], "../.harness/default-task.json")
            self.assertEqual((sched_path.parent / nested["checks"][0]["task"]).resolve(), root / DEFAULT_TASK_REL)

            with self.assertRaises(ValueError):
                generate_schedule_template(task_path, sched_path, name="   ")


class BootstrapMaturityTests(unittest.TestCase):
    def test_l0_to_l3_transitions(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            default_path = root / DEFAULT_TASK_REL
            default_path.parent.mkdir(parents=True)
            base_task = _minimal_task()
            save(default_path, base_task)

            # L0: no task path or default-task.json
            m_none = detect_maturity_level(None, None, root, root)
            self.assertEqual(m_none["level"], "L0")
            self.assertEqual(m_none["next_level"], "L1")
            self.assertTrue(m_none["upgrade_hint"])

            m_l0 = detect_maturity_level(default_path, base_task, root, root)
            self.assertEqual(m_l0["level"], "L0")
            self.assertEqual(m_l0["next_level"], "L1")

            # L1: explicit persisted task file
            dev_path = root / "tasks" / "dev.json"
            dev_path.parent.mkdir(parents=True)
            save(dev_path, base_task)
            m_l1 = detect_maturity_level(dev_path, base_task, root, root)
            self.assertEqual(m_l1["level"], "L1")
            self.assertEqual(m_l1["next_level"], "L2")
            self.assertTrue(m_l1["upgrade_hint"])

            # Empty schedule registry does NOT promote to L3
            save(root / "tasks" / "schedule.json", {"checks": []})
            self.assertEqual(detect_maturity_level(dev_path, base_task, root, root)["level"], "L1")

            # L2 via release, repositories, assertions, or .harness/epics
            for extra in (
                {"release": {"build": ["echo", "ok"], "artifact": "dist/a.whl"}},
                {"repositories": {"sub": ["{python}", "-m", "unittest"]}},
                {"assertions": generate_assertions_template()},
            ):
                m_l2 = detect_maturity_level(dev_path, _minimal_task(**extra), root, root)
                self.assertEqual(m_l2["level"], "L2")
                self.assertEqual(m_l2["next_level"], "L3")
                self.assertTrue(m_l2["upgrade_hint"])

            (root / ".harness" / "epics").mkdir(parents=True)
            m_l2_epic = detect_maturity_level(dev_path, base_task, root, root)
            self.assertEqual(m_l2_epic["level"], "L2")

            # L3 via alerts config
            m_l3_cfg = detect_maturity_level(dev_path, _minimal_task(alerts={"failures": 2}), root, root)
            self.assertEqual(m_l3_cfg["level"], "L3")
            self.assertIsNone(m_l3_cfg["next_level"])
            self.assertIsNone(m_l3_cfg["upgrade_hint"])

            # L3 via schedule.json referencing a task
            save(root / "tasks" / "schedule.json", generate_schedule_template(dev_path, root / "tasks" / "schedule.json"))
            m_l3_sched = detect_maturity_level(dev_path, base_task, root, root)
            self.assertEqual(m_l3_sched["level"], "L3")
            self.assertIsNone(m_l3_sched["upgrade_hint"])

            # L3 via alerts.sqlite3 for the task
            (root / "tasks" / "schedule.json").unlink()
            db_path = dev_path.parent / ".harness" / dev_path.name / "alerts.sqlite3"
            db_path.parent.mkdir(parents=True, exist_ok=True)
            db_path.write_bytes(b"")
            m_l3_db = detect_maturity_level(dev_path, base_task, root, root)
            self.assertEqual(m_l3_db["level"], "L3")


class BootstrapExportSkillTests(unittest.TestCase):
    def test_export_skill_and_overwrite_guard(self):
        with TemporaryDirectory() as tmp:
            dest = Path(tmp).resolve() / ".agents" / "skills" / "developer-harness" / "SKILL.md"
            written = export_skill(dest)
            self.assertEqual(written, dest)
            content = dest.read_text(encoding="utf8")
            self.assertEqual(content, (ASSETS / "SKILL.md").read_text(encoding="utf8"))
            self.assertIn("name: developer-harness", content)
            for marker in ("Development Stage", "Release Stage", "Ops Stage", "readonly_files", "INCOMPLETE"):
                self.assertIn(marker, content)

            dest.write_text("custom local skill", encoding="utf8")
            with self.assertRaises(FileExistsError):
                export_skill(dest)
            self.assertEqual(dest.read_text(encoding="utf8"), "custom local skill")

            export_skill(dest, overwrite=True)
            self.assertEqual(dest.read_text(encoding="utf8"), content)


if __name__ == "__main__":
    unittest.main()
