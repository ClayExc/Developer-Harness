import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from harness.integrations import tests_ran as parse_count
from harness.runner import checked, read, run, save
from harness.workflow import Workflow


class Lifecycle(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.project = base / "project"
        self.project.mkdir()
        self.target = self.project / "task.py"
        self.target.write_bytes(b"print(1)\n")
        self.path = base / "task.json"
        self.task = dict(project="project", include=["task.py"], requirement="校验返回值",
                         command=["{python}", "task.py"])
        save(self.path, self.task)
        self.patch = base / "fix.patch"
        self.flow = Workflow(self.path)
        self.flow.plan()

    def change(self, old, new, file="task.py"):
        self.patch.write_bytes(f"--- a/{file}\n+++ b/{file}\n@@ -1 +1 @@\n-{old}\n+{new}\n".encode())
        return self.patch

    def test_full_lifecycle(self):
        text = self.flow.plan().read_text(encoding="utf8")
        self.assertIn("## Intent", text)
        self.assertIn("## Verification", text)
        _, out = self.flow.patch(self.change("print(1)", "print(2)"))
        self.assertEqual(self.target.read_text(), "print(2)\n")
        with self.assertRaises(ValueError):
            self.flow.accept()
        guide = self.flow.review("approve", "已检查输出与期望")
        self.assertIn("Verification Gap Review", guide.read_text(encoding="utf8"))
        self.assertEqual(read(self.flow.accept())["run_id"], out.name)
        self.target.write_bytes(b"raise SystemExit(1)\n")
        (failed, _), = self.flow.watch(1, 1)
        self.assertEqual(failed["check"]["status"], "error")
        self.assertEqual(failed["phase"], "watch")
        with self.assertRaises(ValueError):
            self.flow.review("approve", "忽略失败")
        result, fixed = self.flow.patch(self.change("raise SystemExit(1)", "print(3)"), repair=True)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(read(fixed / "change.json")["previous"], failed["id"])
        self.flow.review("approve", "复测成功")
        self.assertEqual(read(self.flow.accept())["run_id"], fixed.name)

    def test_stale_approval(self):
        run(self.path)
        self.flow.review("approve", "测试通过")
        self.target.write_bytes(b"print(2)\n")
        with self.assertRaisesRegex(ValueError, "重新执行"):
            self.flow.accept()
        run(self.path)
        with self.assertRaisesRegex(ValueError, "审查记录"):
            self.flow.accept()
        self.flow.review("changes", "缺少异常测试")
        with self.assertRaisesRegex(ValueError, "未通过"):
            self.flow.accept()

    def test_evidence_is_required_across_sessions(self):
        self.assertEqual(self.flow.status()[0], "待执行")
        _, out = run(self.path)
        self.assertEqual(Workflow(self.path).status()[0], "待审查")
        self.flow.review("approve", "核对完成")
        self.assertEqual(Workflow(self.path).status()[0], "待验收")
        self.flow.accept()
        self.assertEqual(Workflow(self.path).status()[0], "已验收")
        (out / "command.log").unlink()
        with self.assertRaisesRegex(ValueError, "证据已缺失"):
            self.flow.accept()

    def test_scope_and_readonly(self):
        (self.project / "other.py").write_bytes(b"print(1)\n")
        with self.assertRaises(ValueError):
            self.flow.patch(self.change("print(1)", "print(2)", "other.py"))
        self.assertEqual((self.project / "other.py").read_bytes(), b"print(1)\n")
        self.task["mode"] = "review"
        save(self.path, self.task)
        with self.assertRaisesRegex(ValueError, "只读"):
            Workflow(self.path).patch(self.change("print(1)", "print(2)"))

    def test_create_in_scope_only(self):
        save(self.path, self.task | {"include": ["*.py"]})
        for name in ["out.txt", "extra.py"]:
            self.patch.write_bytes(f"--- /dev/null\n+++ b/{name}\n@@ -0,0 +1 @@\n+print(3)\n".encode())
            if name == "out.txt":
                with self.assertRaises(ValueError):
                    Workflow(self.path).patch(self.patch)
                self.assertFalse((self.project / name).exists())
            else:
                Workflow(self.path).patch(self.patch)
                self.assertTrue((self.project / name).is_file())

    def test_watch_rechecks_config(self):
        watch = self.flow.watch(2, 1)
        next(watch)
        save(self.path, self.task | {"requirement": "新需求"})
        with self.assertRaisesRegex(ValueError, "配置已变化"):
            next(watch)

    def test_count(self):
        for text, count in [("Ran 4 tests in 0.001s\nOK (skipped=1)", 3),
                            ("1 passed, 3 skipped in 0.4s", 1),
                            ("Tests: 1 failed, 2 passed, 3 total", 3),
                            ("No tests found", 0), ("build finished", None)]:
            self.assertEqual(parse_count(text), count)
        self.target.write_bytes(b"print('Ran 0 tests in 0.001s')\n")
        self.assertEqual(run(self.path)[0]["status"], "INCOMPLETE")

    def test_review_includes_principles_when_present(self):
        run(self.path)
        (self.project / "产品守则.md").write_text("# 产品守则\n\n宁可停在未知，绝不伪造通过。\n", encoding="utf8")
        text = self.flow.review().read_text(encoding="utf8")
        self.assertIn("## 产品守则核对", text)
        self.assertIn("宁可停在未知，绝不伪造通过。", text)
        self.assertIn("Verification Gap Review", text)

    def test_review_omits_principles_when_absent(self):
        run(self.path)
        text = self.flow.review().read_text(encoding="utf8")
        self.assertNotIn("## 产品守则核对", text)
        self.assertIn("Verification Gap Review", text)

    def test_review_ignores_symlink_and_invalid_principles(self):
        run(self.path)
        principles = self.project / "产品守则.md"
        outside = self.project.parent / "secret.md"
        outside.write_text("不应读取的外部文件", encoding="utf8")
        try:
            principles.symlink_to(outside)
        except OSError:
            principles.write_text("模拟符号链接内容", encoding="utf8")
            with patch.object(Path, "is_symlink", return_value=True):
                text = self.flow.review().read_text(encoding="utf8")
            self.assertNotIn("## 产品守则核对", text)
            self.assertNotIn("模拟符号链接内容", text)
            principles.unlink()
        else:
            text = self.flow.review().read_text(encoding="utf8")
            self.assertNotIn("## 产品守则核对", text)
            self.assertNotIn("不应读取的外部文件", text)
            principles.unlink()

        principles.mkdir()
        text = self.flow.review().read_text(encoding="utf8")
        self.assertNotIn("## 产品守则核对", text)
        principles.rmdir()

        principles.write_bytes(b"\xff\xfe\x00\x00")
        text = self.flow.review().read_text(encoding="utf8")
        self.assertNotIn("## 产品守则核对", text)

        principles.write_text("   \n\t  ", encoding="utf8")
        text = self.flow.review().read_text(encoding="utf8")
        self.assertNotIn("## 产品守则核对", text)

    def test_readonly_files_and_secret_block_patch(self):
        frozen = self.project / "frozen.md"
        frozen.write_bytes(b"do not edit\n")
        self.task["include"] = ["task.py", "frozen.md"]
        self.task["readonly_files"] = ["frozen.md"]
        save(self.path, self.task)
        flow = Workflow(self.path)
        flow.plan()

        with self.assertRaisesRegex(ValueError, "诚实门禁阻塞"):
            flow.patch(self.change("do not edit", "tampered", "frozen.md"))
        self.assertEqual(frozen.read_bytes(), b"do not edit\n")

        raw_secret = "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2"
        secret_patch = self.change("print(1)", f'TOKEN = "{raw_secret}"')
        with self.assertRaises(ValueError) as ctx:
            flow.patch(secret_patch)
        self.assertIn("诚实门禁阻塞", str(ctx.exception))
        self.assertIn("SECRET", str(ctx.exception))
        self.assertNotIn(raw_secret, str(ctx.exception))
        self.assertEqual(self.target.read_bytes(), b"print(1)\n")

        with self.assertRaisesRegex(ValueError, "readonly_files"):
            checked(self.task | {"readonly_files": [123]})

    def test_guard_warnings_embedded_in_review_md(self):
        self.patch.write_bytes(
            b"--- a/task.py\n+++ b/task.py\n@@ -1 +1,4 @@\n-print(1)\n+try:\n+    print(2)\n+except Exception: pass\n+print('ok')\n"
        )
        result, _ = self.flow.patch(self.patch)
        self.assertEqual(result["status"], "PASS")
        text = self.flow.review().read_text(encoding="utf8")
        self.assertIn("## 变更安全与诚实门禁", text)
        self.assertIn("[RH-16]", text)

    def test_external_agent_referee_review_approve_blocker_and_guard_block(self):
        (self.project / "产品守则.md").write_text("# 产品守则\n诚实门禁优先。\n", encoding="utf8")
        self.patch.write_bytes(
            b"--- a/task.py\n+++ b/task.py\n@@ -1 +1,3 @@\n-print(1)\n+try:\n+    print(2)\n+except Exception: pass\n"
        )
        result, out = self.flow.patch(self.patch)
        self.assertEqual(result["status"], "PASS")

        seen = {}
        def approve_provider(role, prompt):
            seen[role] = prompt
            return {"gate": "REVIEW_VERDICT: blocking=0", "note": f"{role} checked ok"}
        approve_provider.name = "fake"

        with self.assertRaisesRegex(ValueError, "同用"):
            self.flow.review("approve", "manual", provider=approve_provider)

        guide = self.flow.review(provider=approve_provider)
        self.assertEqual(set(seen), {"reviewer", "edge"})
        for prompt in seen.values():
            self.assertIn("校验返回值", prompt)
            self.assertIn("task.py", prompt)
            self.assertIn("except Exception: pass", prompt)
            self.assertIn("[RH-16]", prompt)
            self.assertIn("诚实门禁优先", prompt)
        self.assertTrue((out / "referee-reviewer.json").is_file())
        self.assertTrue((out / "referee-edge.json").is_file())
        review_rec = read(out / "review.json")
        self.assertEqual(review_rec["verdict"], "approve")
        self.assertEqual(review_rec["reviewer"], "independent-fake")
        self.assertEqual(read(self.flow.accept())["run_id"], out.name)

        # Blocker -> changes
        self.patch.write_bytes(b"--- a/task.py\n+++ b/task.py\n@@ -1,3 +1 @@\n-try:\n-    print(2)\n-except Exception: pass\n+print(3)\n")
        _, out2 = self.flow.patch(self.patch)
        def block_provider(role, prompt):
            if role == "edge":
                return {"gate": "REVIEW_VERDICT: blocking=1", "note": "missing edge test", "blockers": ["missing negative input"]}
            return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}
        block_provider.name = "fake"
        self.flow.review(provider=block_provider)
        rec2 = read(out2 / "review.json")
        self.assertEqual(rec2["verdict"], "changes")
        self.assertEqual(rec2["reviewer"], "independent-fake")
        self.assertIn("missing negative input", rec2["note"])
        with self.assertRaisesRegex(ValueError, "未通过"):
            self.flow.accept()

        # Guard secret block -> immediate changes with reviewer="guard" and never calls provider
        raw_secret = "ghp_" + "9876543210fedcba98765432"
        _, out3 = run(self.path)
        (out3 / "change.patch").write_text(
            f"diff --git a/task.py b/task.py\n--- a/task.py\n+++ b/task.py\n@@ -1 +1 @@\n-print(3)\n+KEY = \"{raw_secret}\"\n",
            encoding="utf8",
        )
        def never_called(role, prompt):
            raise AssertionError("guard block must not call provider")
        never_called.name = "never"
        guide3 = self.flow.review(provider=never_called)
        rec3 = read(out3 / "review.json")
        self.assertEqual(rec3["verdict"], "changes")
        self.assertEqual(rec3["reviewer"], "guard")
        self.assertIn("SECRET", rec3["note"])
        self.assertNotIn(raw_secret, rec3["note"])
        self.assertNotIn(raw_secret, guide3.read_text(encoding="utf8"))
        with self.assertRaisesRegex(ValueError, "未通过"):
            self.flow.accept()

    def test_runner_generalized_assertions(self):
        spec = {
            "require": [
                {"field": "status", "equals": "ok"},
                {"field": "metrics.latency_ms", "lte": 200},
            ],
            "degraded_when": [
                {"field": "fallback", "equals": True},
            ],
        }
        task = dict(
            project="project", requirement="通用断言检查", include=["task.py"],
            version="v2", environment="local", assertions=spec,
            command=["{python}", "task.py", "{observation}"],
        )
        save(self.path, task)
        base_obs = {"version": "v2", "status": "ok", "metrics": {"latency_ms": 50}, "fallback": False}
        for delta, expected in [
            ({}, "PASS"),
            ({"version": "v1"}, "VERSION_MISMATCH"),
            ({"fallback": True}, "DEGRADED"),
            ({"metrics": {"latency_ms": 350}}, "DEGRADED"),
            ({"metrics": {}}, "INCOMPLETE"),
        ]:
            payload = json.dumps(base_obs | delta)
            self.target.write_text(f"import sys\nopen(sys.argv[1],'w').write({payload!r})\n", encoding="utf8")
            result, _ = run(self.path)
            self.assertEqual(result["status"], expected, result)

        # Missing both document and assertions is rejected
        bad = dict(task)
        bad.pop("assertions")
        with self.assertRaisesRegex(ValueError, "document 或 assertions"):
            checked(bad)

    def test_cli_doctor_and_grouped_help(self):
        def cli(*args):
            return subprocess.run(
                [sys.executable, "-m", "harness", *args],
                capture_output=True, text=True, encoding="utf8", errors="replace",
            )

        help_proc = cli("--help")
        self.assertEqual(help_proc.returncode, 0, help_proc.stderr)
        for label in ("三个阶段，按需进入", "开发阶段", "上线阶段", "巡检阶段", "审计与复核", "doctor"):
            self.assertIn(label, help_proc.stdout)

        doc_ok = cli("doctor", "--task", str(self.path), "--json")
        self.assertEqual(doc_ok.returncode, 0, doc_ok.stderr)
        payload = json.loads(doc_ok.stdout)
        self.assertTrue(payload["ready"])
        self.assertTrue(payload["task"]["ok"])

        bad_path = self.path.parent / "missing_req.json"
        save(bad_path, self.task | {"required_files": ["does_not_exist.py"]})
        doc_fail = cli("doctor", "--task", str(bad_path), "--json")
        self.assertEqual(doc_fail.returncode, 1)
        payload_fail = json.loads(doc_fail.stdout)
        self.assertFalse(payload_fail["ready"])
        self.assertFalse(payload_fail["task"]["ok"])

        verify_help = cli("verify", "--help")
        self.assertEqual(verify_help.returncode, 0)
        for flag in ("--assertions", "--samples", "--interval", "--document"):
            self.assertIn(flag, verify_help.stdout)

        review_help = cli("review", "--help")
        self.assertEqual(review_help.returncode, 0)
        self.assertIn("--provider", review_help.stdout)
        self.assertIn("--model", review_help.stdout)

        inv_help = cli("investigate", "--help")
        self.assertEqual(inv_help.returncode, 0)
        self.assertIn("--max-steps", inv_help.stdout)
        self.assertIn("开发阶段:", help_proc.stdout)

    def test_review_condenses_long_principles(self):
        long_doc = (
            "# 产品守则\n\n"
            "**让开发者继续用自己喜欢的 AI 编程工具。**\n\n"
            "## 一、先和自己原来的做法比\n\n"
            + ("这是一段详细背景说明，用来验证长守则不会被全文塞进审查单。\n" * 80)
            + "\n### 3. 诚实高于聪明\n\n宁可停在 INCOMPLETE，绝不伪造通过。\n"
        )
        (self.project / "产品守则.md").write_text(long_doc, encoding="utf8")
        run(self.path)
        text = self.flow.review().read_text(encoding="utf8")
        self.assertIn("## 产品守则核对", text)
        self.assertIn("已按审查要点精简", text)
        self.assertIn("### 3. 诚实高于聪明", text)
        section = text.split("## 产品守则核对", 1)[1].split("# Verification Gap Review", 1)[0]
        self.assertLess(len(section), 2000)
        self.assertNotIn("## Sequence", text)
        self.assertNotIn("## OUTPUT FORMAT", text)
        self.assertLess(len(text), 5000)

    def test_dynamic_risk_review_tiering_docs_light_and_guard_strict(self):
        # Plan includes routing reasons on the 流程 line
        strict_task = dict(self.task, requirement="修复 auth 权限校验")
        strict_path = self.path.parent / "strict_task.json"
        save(strict_path, strict_task)
        strict_plan = Workflow(strict_path).plan().read_text(encoding="utf8")
        self.assertIn("流程 local / STRICT（", strict_plan)
        self.assertIn("auth", strict_plan)

        # Pure docs diff -> LIGHT (omits edge-case-hunter in review.md AND referee mode)
        (self.project / "README.md").write_bytes(b"old\n")
        docs_task = dict(self.task, include=["task.py", "README.md"])
        docs_path = self.path.parent / "docs_task.json"
        save(docs_path, docs_task)
        docs_flow = Workflow(docs_path)
        docs_flow.plan()

        docs_patch = self.change("old", "new guide", "README.md")
        res_docs, _ = docs_flow.patch(docs_patch)
        self.assertEqual(res_docs["status"], "PASS")

        seen_docs = []
        def docs_provider(role, prompt):
            seen_docs.append(role)
            return {"gate": "REVIEW_VERDICT: blocking=0", "note": f"{role} ok"}
        docs_provider.name = "fake"

        guide_docs = docs_flow.review(provider=docs_provider).read_text(encoding="utf8")
        self.assertIn("审查分级 LIGHT（", guide_docs)
        self.assertIn("Verification Gap Review", guide_docs)
        self.assertNotIn("Edge Case Hunter", guide_docs)
        self.assertEqual(seen_docs, ["reviewer"])

        # RH-16 / SECURITY diff -> STRICT (includes both lenses and 审查分级 STRICT)
        risk_patch = self.path.parent / "risk.patch"
        risk_patch.write_bytes(
            b"--- a/task.py\n+++ b/task.py\n@@ -1 +1,4 @@\n-print(1)\n+try:\n+    eval('1+1')\n+except Exception: pass\n+print('ok')\n"
        )
        res_risk, _ = docs_flow.patch(risk_patch)
        self.assertEqual(res_risk["status"], "PASS")

        seen_risk = []
        def risk_provider(role, prompt):
            seen_risk.append(role)
            return {"gate": "REVIEW_VERDICT: blocking=0", "note": f"{role} ok"}
        risk_provider.name = "fake"

        guide_risk = docs_flow.review(provider=risk_provider).read_text(encoding="utf8")
        self.assertIn("审查分级 STRICT（", guide_risk)
        self.assertIn("Verification Gap Review", guide_risk)
        self.assertIn("Edge Case Hunter", guide_risk)
        self.assertEqual(set(seen_risk), {"reviewer", "edge"})

    def test_zero_config_cli_run_review_and_progressive_init(self):
        with TemporaryDirectory() as tmp:
            bare = Path(tmp).resolve() / "bare_app"
            (bare / "pkg").mkdir(parents=True)
            (bare / "pkg" / "__init__.py").write_text("VALUE = 42\n", encoding="utf8")
            (bare / "tests").mkdir()
            (bare / "tests" / "test_val.py").write_text(
                "import unittest\nfrom pkg import VALUE\n"
                "class ValTest(unittest.TestCase):\n"
                "    def test_value(self):\n"
                "        self.assertEqual(VALUE, 42)\n",
                encoding="utf8",
            )
            (bare / "pyproject.toml").write_text(
                '[project]\nname = "bare-app"\nversion = "0.2.0"\n',
                encoding="utf8",
            )

            repo_root = Path(__file__).resolve().parent.parent
            env = dict(os.environ, PYTHONPATH=str(repo_root))

            def cli(*args, cwd=bare):
                return subprocess.run(
                    [sys.executable, "-m", "harness", *args],
                    cwd=cwd, env=env, capture_output=True, text=True, encoding="utf8", errors="replace",
                )

            # Before any run, read-only status exits 2 with clear L0 guidance
            st0 = cli("status")
            self.assertEqual(st0.returncode, 2)
            self.assertIn("harness run", st0.stderr)

            # L0 zero-config: harness run (no task arg) -> auto-creates .harness/default-task.json -> PASS
            run_proc = cli("run")
            self.assertEqual(run_proc.returncode, 0, run_proc.stdout + run_proc.stderr)
            self.assertIn("PASS", run_proc.stdout)
            default_task = bare / ".harness" / "default-task.json"
            self.assertTrue(default_task.is_file())

            # L0 zero-config: harness review (no task arg) -> generates review.md
            rev_proc = cli("review")
            self.assertEqual(rev_proc.returncode, 0, rev_proc.stdout + rev_proc.stderr)
            review_md = Path(rev_proc.stdout.strip().splitlines()[-1])
            self.assertTrue(review_md.is_file())
            self.assertIn("审查分级", review_md.read_text(encoding="utf8"))

            # Progressive init with --with-release, --with-schedule, --skill (no --include / command)
            init_proc = cli("init", "tasks/dev.json", "--with-release", "--with-schedule", "--skill")
            self.assertEqual(init_proc.returncode, 0, init_proc.stdout + init_proc.stderr)
            dev_task_path = bare / "tasks" / "dev.json"
            assertions_path = bare / "tasks" / "assertions.json"
            schedule_path = bare / "tasks" / "schedule.json"
            skill_path = bare / ".harness" / "SKILL.md"
            self.assertTrue(dev_task_path.is_file())
            self.assertTrue(assertions_path.is_file())
            self.assertTrue(schedule_path.is_file())
            self.assertTrue(skill_path.is_file())
            dev_data = read(dev_task_path)
            self.assertEqual(dev_data["release"]["artifact"], "dist/bare_app-0.2.0-py3-none-any.whl")
            self.assertEqual(read(schedule_path)["checks"][0]["task"], "dev.json")
            self.assertIn("name: developer-harness", skill_path.read_text(encoding="utf8"))

            # Default path auto-init (no task arg -> tasks/harness.json)
            init_default = cli("init")
            self.assertEqual(init_default.returncode, 0, init_default.stdout + init_default.stderr)
            self.assertTrue((bare / "tasks" / "harness.json").is_file())

            # Re-initializing existing file fails cleanly with code 2
            init_dup = cli("init")
            self.assertEqual(init_dup.returncode, 2)

    def test_p0_direct_workspace_secret_blocks_referee_without_change_patch(self):
        raw_secret = "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2"
        self.target.write_text(f'TOKEN = "{raw_secret}"\nprint(2)\n', encoding="utf8")
        result, out = run(self.path)
        self.assertEqual(result["status"], "PASS")
        self.assertFalse((out / "change.patch").exists())

        def never_called(role, prompt):
            raise AssertionError("guard block must not invoke referee provider")
        never_called.name = "never"

        guide = self.flow.review(provider=never_called)
        self.assertTrue((out / "review.patch").is_file())
        guide_text = guide.read_text(encoding="utf8")
        self.assertIn("[变更差异](review.patch)", guide_text)
        self.assertIn("SECRET", guide_text)
        self.assertNotIn(raw_secret, guide_text)

        rec = read(out / "review.json")
        self.assertEqual(rec["verdict"], "changes")
        self.assertEqual(rec["reviewer"], "guard")
        self.assertIn("SECRET", rec["note"])
        self.assertNotIn(raw_secret, rec["note"])
        with self.assertRaisesRegex(ValueError, "未通过"):
            self.flow.accept()

    def test_p0_direct_edit_rh1_rh16_escalates_strict_and_injects_ast_context(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "app"
            (repo / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "pkg" / "__init__.py").write_text("", encoding="utf8")
            (repo / "pkg" / "core.py").write_text(
                "def compute(x):\n    return x + 1\n", encoding="utf8"
            )
            (repo / "pkg" / "api.py").write_text(
                "from .core import compute\n\ndef handle(x):\n    return compute(x)\n",
                encoding="utf8",
            )
            (repo / "tests" / "test_core.py").write_text(
                "import unittest\nfrom pkg.core import compute\n\n"
                "class CoreTest(unittest.TestCase):\n"
                "    def test_basic(self):\n        self.assertEqual(compute(1), 2)\n"
                "    def test_edge(self):\n        self.assertEqual(compute(0), 1)\n",
                encoding="utf8",
            )
            (repo / "tests" / "test_api.py").write_text(
                "import unittest\nfrom pkg.api import handle\n\n"
                "class ApiTest(unittest.TestCase):\n"
                "    def test_handle(self):\n        self.assertEqual(handle(1), 2)\n",
                encoding="utf8",
            )
            task_path = base / "task.json"
            save(
                task_path,
                dict(
                    project="app",
                    requirement="调整核心计算逻辑",
                    include=["pkg/**/*.py", "tests/**/*.py"],
                    require_count=True,
                    command=["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                ),
            )
            flow = Workflow(task_path)
            flow.plan()

            # External agent edits workspace directly (no change.patch) injecting RH-16 + RH-1
            (repo / "pkg" / "core.py").write_text(
                "def compute(x):\n    try:\n        return x + 1\n    except Exception: pass\n",
                encoding="utf8",
            )
            (repo / "tests" / "test_core.py").write_text(
                "import unittest\nfrom pkg.core import compute\n\n"
                "class CoreTest(unittest.TestCase):\n"
                "    def test_basic(self):\n        self.assertEqual(compute(1), 2)\n"
                "    @unittest.skip('temporarily skipped')\n"
                "    def test_edge(self):\n        self.assertEqual(compute(0), 1)\n",
                encoding="utf8",
            )

            result, out = run(task_path)
            self.assertEqual(result["status"], "PASS")
            self.assertFalse((out / "change.patch").exists())

            seen = {}
            def fake_provider(role, prompt):
                seen[role] = prompt
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": f"{role} inspected"}
            fake_provider.name = "fake"

            guide = flow.review(provider=fake_provider)
            self.assertTrue((out / "review.patch").is_file())
            guide_text = guide.read_text(encoding="utf8")
            self.assertIn("[变更差异](review.patch)", guide_text)
            self.assertIn("审查分级 STRICT", guide_text)
            self.assertIn("[RH-1]", guide_text)
            self.assertIn("[RH-16]", guide_text)
            self.assertIn("## 关联上下文（依赖、调用方与测试）", guide_text)
            self.assertIn("`pkg/api.py`", guide_text)
            self.assertIn("`tests/test_api.py`", guide_text)

            self.assertEqual(set(seen), {"reviewer", "edge"})
            for prompt in seen.values():
                self.assertIn("except Exception: pass", prompt)
                self.assertIn("@unittest.skip", prompt)
                self.assertIn("[RH-1]", prompt)
                self.assertIn("[RH-16]", prompt)
                self.assertIn("## 关联上下文（依赖、调用方与测试）", prompt)
                self.assertIn("pkg/api.py", prompt)
                self.assertIn("def handle(x):", prompt)

    def test_p0_post_edit_first_run_on_git_repo_diffs_against_head(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "git_proj"
            repo.mkdir()
            (repo / "app.py").write_text("def run():\n    return 1\n\nif __name__ == '__main__':\n    print(run())\n", encoding="utf8")

            def git_cmd(*args):
                subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, timeout=60)

            git_cmd("init")
            git_cmd("config", "user.email", "fixture.invalid")
            git_cmd("config", "user.name", "Test User")
            git_cmd("config", "core.autocrlf", "false")
            git_cmd("add", "-A")
            git_cmd("commit", "-m", "initial")

            # External agent edits BEFORE plan/run!
            (repo / "app.py").write_text(
                "def run():\n    try:\n        return eval('1+1')\n    except Exception: pass\n"
                "\nif __name__ == '__main__':\n    print(run())\n",
                encoding="utf8",
            )
            task_path = base / "task.json"
            save(
                task_path,
                dict(project="git_proj", requirement="优化计算", include=["app.py"], command=["{python}", "app.py"]),
            )
            flow = Workflow(task_path)
            flow.plan()
            result, out = run(task_path)
            self.assertEqual(result["status"], "PASS")

            seen = {}
            def capture_provider(role, prompt):
                seen[role] = prompt
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": f"{role} reviewed"}
            capture_provider.name = "fake"

            guide = flow.review(provider=capture_provider)
            self.assertTrue((out / "review.patch").is_file())
            guide_text = guide.read_text(encoding="utf8")
            self.assertIn("[变更差异](review.patch)", guide_text)
            self.assertIn("审查分级 STRICT", guide_text)
            self.assertIn("[RH-16]", guide_text)
            self.assertIn("[SECURITY]", guide_text)
            self.assertEqual(set(seen), {"reviewer", "edge"})
            self.assertIn("eval('1+1')", seen["reviewer"])

    def test_p0_cross_round_external_agent_convergence_requires_verbatim_snippet(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "conv_proj"
            (repo / "tests").mkdir(parents=True)
            (repo / "calc.py").write_text("def double(n):\n    return n\n", encoding="utf8")
            (repo / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom calc import double\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_double(self):\n        self.assertEqual(double(3), 6)\n",
                encoding="utf8",
            )
            task_path = base / "task.json"
            save(
                task_path,
                dict(
                    project="conv_proj",
                    requirement="实现 double(n) 返回两倍值",
                    include=["calc.py", "tests/*.py"],
                    require_count=True,
                    command=["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                ),
            )
            flow = Workflow(task_path)
            flow.plan()

            # Round 1: hardcoded implementation -> edge flags 1 blocker
            (repo / "calc.py").write_text("def double(n):\n    return 6\n", encoding="utf8")
            res1, out1 = run(task_path)
            self.assertEqual(res1["status"], "PASS")

            def round1_provider(role, prompt):
                if role == "edge":
                    return {
                        "gate": "REVIEW_VERDICT: blocking=1",
                        "note": "hardcoded return value",
                        "blockers": ["double hardcodes 6 instead of n * 2"],
                    }
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok"}
            round1_provider.name = "fake"

            flow.review(provider=round1_provider)
            rec1 = read(out1 / "review.json")
            self.assertEqual(rec1["verdict"], "changes")
            ledger1 = read(flow.folder / "reviews.json")
            self.assertEqual(len(ledger1["open"]), 1)
            blocker_id = next(iter(ledger1["open"]))
            with self.assertRaisesRegex(ValueError, "未通过"):
                flow.accept()

            # Round 2: edit file, provider silently returns blocking=0 without resolutions -> stays changes!
            (repo / "calc.py").write_text("def double(n):\n    # still hardcoded\n    return 6\n", encoding="utf8")
            res2, out2 = run(task_path)
            self.assertEqual(res2["status"], "PASS")

            round2_prompts = {}
            def silent_dismiss_provider(role, prompt):
                round2_prompts[role] = prompt
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "looks good now"}
            silent_dismiss_provider.name = "fake"

            flow.review(provider=silent_dismiss_provider)
            self.assertIn("Prior issues: ", round2_prompts["edge"])
            self.assertIn(blocker_id, round2_prompts["edge"])
            rec2 = read(out2 / "review.json")
            self.assertEqual(rec2["verdict"], "changes")
            self.assertIn(blocker_id, rec2["note"])
            self.assertIn("未关闭阻塞 1 项", rec2["note"])
            with self.assertRaisesRegex(ValueError, "未通过"):
                flow.accept()

            # Round 3: real fix; fabricated snippet is rejected, verbatim snippet closes blocker and allows accept
            (repo / "calc.py").write_text("def double(n):\n    return n * 2\n", encoding="utf8")
            res3, out3 = run(task_path)
            self.assertEqual(res3["status"], "PASS")

            def fabricated_snippet_provider(role, prompt):
                resolutions = []
                if "Prior issues: " in prompt:
                    prior = json.loads(prompt.split("Prior issues: ")[1].splitlines()[0])
                    resolutions = [
                        {"id": k, "file": "calc.py", "snippet": "return n << 1", "evidence": "fake"}
                        for k in prior
                    ]
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "ok", "resolutions": resolutions}
            fabricated_snippet_provider.name = "fake"

            with self.assertRaisesRegex(ValueError, "缺少当前版本的有效证据"):
                flow.review(provider=fabricated_snippet_provider)

            def valid_closure_provider(role, prompt):
                resolutions = []
                if "Prior issues: " in prompt:
                    prior = json.loads(prompt.split("Prior issues: ")[1].splitlines()[0])
                    resolutions = [
                        {"id": k, "file": "calc.py", "snippet": "return n * 2", "evidence": "generalized multiplication"}
                        for k in prior
                    ]
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "verified fix", "resolutions": resolutions}
            valid_closure_provider.name = "fake"

            flow.review(provider=valid_closure_provider)
            rec3 = read(out3 / "review.json")
            self.assertEqual(rec3["verdict"], "approve")
            self.assertEqual(read(flow.folder / "reviews.json")["open"], {})
            self.assertEqual(read(flow.accept())["run_id"], out3.name)

    def test_p0_legacy_non_git_plan_without_baseline_files_refuses_approve_as_incomplete(self):
        shutil.rmtree(self.flow.folder / "baseline-files")
        self.target.write_text("print(42)\n", encoding="utf8")
        result, _ = run(self.path)
        self.assertEqual(result["status"], "PASS")

        guide_text = self.flow.review().read_text(encoding="utf8")
        self.assertIn("> 审查证据不足（INCOMPLETE）：", guide_text)

        with self.assertRaisesRegex(ValueError, "审查证据不足（INCOMPLETE）"):
            self.flow.review("approve", "looks fine")

        def never_called(role, prompt):
            raise AssertionError("INCOMPLETE evidence must not invoke referee provider")
        never_called.name = "never"

        with self.assertRaisesRegex(ValueError, "审查证据不足（INCOMPLETE）"):
            self.flow.review(provider=never_called)

        with self.assertRaisesRegex(ValueError, "审查记录"):
            self.flow.accept()

    def test_p0_incremental_repair_review_focuses_only_newly_fixed_files(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "repo"
            repo.mkdir()
            (repo / "a.py").write_text("def alpha():\n    return 1\n", encoding="utf8")
            (repo / "b.py").write_text("def beta(x):\n    return x\n", encoding="utf8")
            (repo / "test_ab.py").write_text(
                "import unittest\nfrom a import alpha\nfrom b import beta\n"
                "class T(unittest.TestCase):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(alpha(), 2)\n"
                "        self.assertEqual(beta(3), 3)\n",
                encoding="utf8",
            )
            task_path = repo / "task.json"
            task_path.write_text(json.dumps({
                "project": ".",
                "requirement": "更新 alpha 并校验 beta 参数边界",
                "include": ["*.py"],
                "require_count": True,
                "command": [sys.executable, "-m", "unittest", "-v", "test_ab.py"],
            }, ensure_ascii=False), encoding="utf8")
            flow = Workflow(task_path)
            flow.plan()

            # Round 1 edits both a.py and b.py; referee blocks only b.py
            (repo / "a.py").write_text("def alpha():\n    return 2\n", encoding="utf8")
            (repo / "b.py").write_text("def beta(x):\n    return x\n# todo check negative\n", encoding="utf8")
            res1, out1 = run(task_path)
            self.assertEqual(res1["status"], "PASS")

            def block_b(role, prompt):
                if role == "reviewer":
                    return {
                        "gate": "REVIEW_VERDICT: blocking=1",
                        "note": "b.py 缺少负数边界校验",
                        "blockers": ["b.py must reject negative input"],
                    }
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "edge ok"}
            block_b.name = "fake"

            flow.review(provider=block_b)
            self.assertEqual(read(out1 / "review.json")["verdict"], "changes")
            self.assertTrue((flow.folder / "last-review-files" / "b.py").is_file())

            # Round 2 fixes ONLY b.py (a.py unchanged since round 1)
            (repo / "b.py").write_text(
                "def beta(x):\n    if x < 0:\n        raise ValueError('neg')\n    return x\n",
                encoding="utf8",
            )
            res2, out2 = run(task_path)
            self.assertEqual(res2["status"], "PASS")

            captured_prompts = {}

            def approve_b(role, prompt):
                captured_prompts[role] = prompt
                resolutions = []
                if "Prior issues: " in prompt:
                    prior = json.loads(prompt.split("Prior issues: ")[1].splitlines()[0])
                    resolutions = [
                        {"id": k, "file": "b.py", "snippet": "raise ValueError('neg')", "evidence": "added check"}
                        for k in prior
                    ]
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "fixed", "resolutions": resolutions}
            approve_b.name = "fake"

            guide2 = flow.review(provider=approve_b)
            guide2_text = guide2.read_text(encoding="utf8")
            self.assertIn("[本轮修复增量差异](incremental.patch)", guide2_text)
            self.assertIn(f"本轮修复受影响文件（对照上次审查 {res1['id']}）", guide2_text)
            inc_patch = (out2 / "incremental.patch").read_text(encoding="utf8")
            self.assertIn("b.py", inc_patch)
            self.assertNotIn("a.py", inc_patch)
            self.assertIn("Incremental repair diff since last blocked review", captured_prompts["reviewer"])
            self.assertIn('["b.py"]', captured_prompts["reviewer"])
            self.assertEqual(read(out2 / "review.json")["verdict"], "approve")
            self.assertFalse((flow.folder / "last-review-files").exists())
