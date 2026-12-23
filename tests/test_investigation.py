import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from harness.investigation import (
    TOOL_OUTPUT_LIMIT,
    investigate,
    prevent_duplicate_tool_call,
    truncate_output,
)
from harness.monitor import repair_incident
from harness.runner import read, save
from harness.workflow import Workflow


class Investigation(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.root = root
        self.source = root / "check.py"
        self.path = root / "task.json"
        save(self.path, dict(project=".", requirement="check", include=["check.py"],
                             command=["{python}", "check.py"]))
        self.flow = Workflow(self.path)

    def check(self, value):
        self.source.write_text("import unittest\nclass Example(unittest.TestCase):\n"
                               f"    def test_sum(self): self.assertEqual({value}, 2)\nunittest.main()\n")
        return next(self.flow.watch(1, 1))

    def test_failure_identity_and_last_pass(self):
        good, _ = self.check(2)
        failure, first = self.check(3)
        repeated, _ = self.check(3)
        other, _ = self.check(4)
        self.assertEqual(repeated["occurrences"], 2)
        self.assertEqual(repeated["failure_id"], failure["failure_id"])
        self.assertNotEqual(failure["failure_id"], other["failure_id"])
        self.assertEqual(other["occurrences"], 1)
        facts = read(first / "diagnosis.json")["facts"]
        self.assertEqual(facts["last_pass"], good["id"])
        self.assertEqual(facts["changed_files"], ["check.py"])
        self.assertEqual(facts["category"], "TEST_FAILURE")

    def test_provider_cannot_invent_source(self):
        _, out = self.check(3)
        answer = {"hypotheses": [dict(claim="test", sources=["absent"], verify="check")]}
        with self.assertRaisesRegex(ValueError, "来源"):
            investigate(out, lambda *_: answer)
        answer["hypotheses"][0]["sources"] = ["failures"]
        self.assertEqual(investigate(out, lambda *_: answer)["hypotheses"], answer["hypotheses"])
        (out / "command.log").write_text("modified")
        with self.assertRaisesRegex(ValueError, "证据"):
            investigate(out)

    def test_do_not_edit_for_environment_error(self):
        self.source.write_text("import missing_harness_fixture_dependency\n")
        _, out = next(self.flow.watch(1, 1))
        self.assertEqual(read(out / "diagnosis.json")["facts"]["category"], "RUNNER_ERROR")
        provider = Mock()
        _, returned = repair_incident(self.flow, out, provider)
        self.assertEqual(out, returned)
        provider.assert_not_called()
        self.assertFalse((out / "repair.json").exists())

    def test_flaky_failure_no_dispatch(self):
        original, out = self.check(3)
        provider = Mock()
        with patch("harness.runner.run", return_value=(dict(original, status="PASS"), out)):
            repair_incident(self.flow, out, provider)
        self.assertFalse(read(out / "reproduction.json")["confirmed"])
        provider.assert_not_called()

    def test_multi_step_tool_calling_and_trace_recording(self):
        _, out = self.check(3)
        prompts = []
        replies = iter([
            {"tool": "search_log", "params": {"pattern": "AssertionError", "max_matches": 5}},
            {"tool": "read_file_excerpt", "params": {"path": "check.py", "start": 1, "end": 10}},
            {
                "hypotheses": [{
                    "claim": "check.py 中 test_sum 断言 3 == 2 失败",
                    "sources": ["tool:1", "tool:2"],
                    "verify": "检查 check.py 第 3 行并用同一版本复测",
                }]
            },
        ])

        def fake_provider(role, prompt):
            self.assertEqual(role, "investigator")
            prompts.append(prompt)
            return next(replies)

        diagnosis = investigate(out, fake_provider)
        self.assertEqual(len(prompts), 3)
        self.assertIn("tool:1", prompts[1])
        self.assertIn("AssertionError", prompts[1])
        self.assertIn("tool:2", prompts[2])
        self.assertIn("assertEqual(3, 2)", prompts[2])
        self.assertEqual(len(diagnosis["tool_trace"]), 2)
        self.assertEqual([t["receipt_id"] for t in diagnosis["tool_trace"]], ["tool:1", "tool:2"])
        self.assertEqual([t["status"] for t in diagnosis["tool_trace"]], ["ok", "ok"])
        saved = read(out / "diagnosis.json")
        self.assertEqual(saved["tool_trace"], diagnosis["tool_trace"])
        self.assertEqual(saved["hypotheses"], diagnosis["hypotheses"])
        md = (out / "diagnosis.md").read_text(encoding="utf8")
        self.assertIn("## 调查取证记录", md)
        self.assertIn("`tool:1` `search_log`", md)
        self.assertIn("`tool:2` `read_file_excerpt`", md)

    def test_duplicate_tool_call_safeguard(self):
        self.assertIsNone(prevent_duplicate_tool_call("search_log", {"pattern": "a"}, []))
        self.assertIsNotNone(
            prevent_duplicate_tool_call(
                "search_log",
                {"pattern": "a"},
                [{"tool": "search_log", "params": {"pattern": "a"}}],
            )
        )
        self.assertIsNone(
            prevent_duplicate_tool_call(
                "search_log",
                {"pattern": "b"},
                [{"tool": "search_log", "params": {"pattern": "a"}}],
            )
        )
        self.assertIsNotNone(
            prevent_duplicate_tool_call(
                "search_log",
                {"pattern": "a"},
                [{"tool_name": "search_log", "result": {"params": {"pattern": "a"}}}],
            )
        )

        _, out = self.check(3)
        prompts = []
        replies = iter([
            {"tool": "search_log", "params": {"pattern": "AssertionError"}},
            {"tool": "search_log", "params": {"pattern": "AssertionError"}},
            {
                "hypotheses": [{
                    "claim": "日志显示断言失败",
                    "sources": ["tool:1"],
                    "verify": "复测 test_sum",
                }]
            },
        ])

        def fake_provider(_role, prompt):
            prompts.append(prompt)
            return next(replies)

        diagnosis = investigate(out, fake_provider, max_steps=4)
        self.assertEqual(len(diagnosis["tool_trace"]), 2)
        self.assertEqual(diagnosis["tool_trace"][0]["status"], "ok")
        self.assertEqual(diagnosis["tool_trace"][1]["status"], "error")
        self.assertIn("already been called", diagnosis["tool_trace"][1]["summary"])
        self.assertIn("already been called", prompts[2])

    def test_security_boundaries_and_unknown_tools(self):
        secret = self.root / "secret.py"
        secret.write_text("SECRET_TOKEN_VALUE = 'top-secret'\n", encoding="utf8")
        outside = self.root.parent / "outside_secret_probe.txt"
        outside.write_text("OUTSIDE_SECRET_DATA\n", encoding="utf8")
        self.addCleanup(lambda: outside.unlink(missing_ok=True))

        _, out = self.check(3)
        prompts = []
        replies = iter([
            {"tool": "exec_shell", "params": {"cmd": "dir"}},
            {"tool": "read_file_excerpt", "params": {"path": "secret.py", "start": 1, "end": 5}},
            {"tool": "read_file_excerpt", "params": {"path": "../outside_secret_probe.txt", "start": 1, "end": 5}},
            {"tool": "read_file_excerpt", "params": {"path": "check.py", "start": 1, "end": 5}},
            {
                "hypotheses": [{
                    "claim": "断言失败",
                    "sources": ["failures"],
                    "verify": "核对失败用例",
                }]
            },
        ])

        def fake_provider(_role, prompt):
            prompts.append(prompt)
            return next(replies)

        real_check = self.source.resolve()

        def fake_reparse(path):
            return path.resolve(strict=False) == real_check

        with patch("harness.investigation._is_reparse_or_link", side_effect=fake_reparse):
            diagnosis = investigate(out, fake_provider, max_steps=6)

        self.assertEqual(len(diagnosis["tool_trace"]), 4)
        self.assertTrue(all(t["status"] == "error" for t in diagnosis["tool_trace"]))
        self.assertIn("未知只读工具", diagnosis["tool_trace"][0]["summary"])
        self.assertIn("不在本次快照允许列表中", diagnosis["tool_trace"][1]["summary"])
        self.assertIn("拒绝越权路径", diagnosis["tool_trace"][2]["summary"])
        self.assertIn("符号链接", diagnosis["tool_trace"][3]["summary"])
        joined_prompts = "\n".join(prompts)
        self.assertNotIn("SECRET_TOKEN_VALUE", joined_prompts)
        self.assertNotIn("OUTSIDE_SECRET_DATA", joined_prompts)

    def test_citation_enforcement_and_max_steps(self):
        _, out = self.check(3)
        # Non-existent tool receipt
        bad_nonexistent = {"hypotheses": [{"claim": "c", "sources": ["tool:99"], "verify": "v"}]}
        with self.assertRaisesRegex(ValueError, "来源"):
            investigate(out, lambda *_: bad_nonexistent)

        # Failed tool receipt cannot be cited
        failed_receipt_replies = iter([
            {"tool": "unknown_tool", "params": {}},
            {"hypotheses": [{"claim": "c", "sources": ["tool:1"], "verify": "v"}]},
        ])
        with self.assertRaisesRegex(ValueError, "来源"):
            investigate(out, lambda *_: next(failed_receipt_replies))

        # Exceeding max_steps without hypotheses raises explicit error
        step_counter = iter([
            {"tool": "read_log_tail", "params": {"lines": 5}},
            {"tool": "read_log_tail", "params": {"lines": 10}},
        ])
        with self.assertRaisesRegex(ValueError, "调查步数已用完"):
            investigate(out, lambda *_: next(step_counter), max_steps=2)

    def test_output_truncation_caps_oversized_log_search(self):
        self.assertEqual(truncate_output("hello", 10), "hello")
        capped = truncate_output("A" * 500, 80)
        self.assertLessEqual(len(capped), 80)
        self.assertIn("truncated", capped)

        self.source.write_text(
            "import unittest\n"
            "class Example(unittest.TestCase):\n"
            "    def test_big(self):\n"
            "        for i in range(120):\n"
            "            print(f'BIGLOG_MARKER_{i:03d} ' + 'Z' * 80)\n"
            "        self.assertEqual(1, 2)\n"
            "unittest.main()\n",
            encoding="utf8",
        )
        _, out = next(self.flow.watch(1, 1))
        prompts = []
        replies = iter([
            {"tool": "search_log", "params": {"pattern": "BIGLOG_MARKER_", "max_matches": 100}},
            {
                "hypotheses": [{
                    "claim": "输出大量日志后断言失败",
                    "sources": ["tool:1"],
                    "verify": "复测 test_big",
                }]
            },
        ])

        def fake_provider(_role, prompt):
            prompts.append(prompt)
            return next(replies)

        investigate(out, fake_provider)
        marker = "Tool observations:\n"
        self.assertIn(marker, prompts[1])
        obs_json = prompts[1].split(marker, 1)[1]
        observations = json.loads(obs_json)
        self.assertEqual(len(observations), 1)
        tool_out = observations[0]["output"]
        self.assertLessEqual(len(tool_out), TOOL_OUTPUT_LIMIT)
        self.assertIn("truncated", tool_out)

    def test_deterministic_alert_summary_and_read_only_tools(self):
        _, out = self.check(3)
        # watch() records alerts into alerts.sqlite3 alongside run dir
        db_path = out.parent / "alerts.sqlite3"
        self.assertTrue(db_path.is_file())
        facts = read(out / "diagnosis.json")["facts"]
        self.assertIsNotNone(facts["alert_summary"])
        self.assertGreaterEqual(facts["alert_summary"]["active_count"], 1)
        self.assertEqual(facts["alert_summary"]["events"][0]["kind"], "OPEN")
        self.assertEqual(facts["junit_tracebacks"], [])

        # Verify read_alert_history & read_log_tail tools return structured evidence
        prompts = []
        replies = iter([
            {"tool": "read_alert_history", "params": {"limit": 5}},
            {"tool": "read_log_tail", "params": {"lines": 20}},
            {
                "hypotheses": [{
                    "claim": "巡检告警已打开且日志显示断言失败",
                    "sources": ["alert_summary", "tool:1", "tool:2"],
                    "verify": "复测并核对告警状态",
                }]
            },
        ])
        diagnosis = investigate(out, lambda _, p: (prompts.append(p), next(replies))[1])
        obs_list = json.loads(prompts[1].split("Tool observations:\n", 1)[1])
        alert_payload = json.loads(obs_list[0]["output"])
        self.assertTrue(alert_payload["available"])
        self.assertGreaterEqual(alert_payload["active_count"], 1)
        self.assertEqual(len(diagnosis["tool_trace"]), 2)

        # When alerts.sqlite3 is absent, alert_summary is None and tool returns empty summary without creating DB
        db_path.unlink()
        diagnosis_no_db = investigate(out)
        self.assertIsNone(diagnosis_no_db["facts"]["alert_summary"])
        self.assertFalse(db_path.exists())
        no_db_prompts = []
        no_db_replies = iter([
            {"tool": "read_alert_history", "params": {"limit": 5}},
            {
                "hypotheses": [{
                    "claim": "无历史告警记录，仅依据失败列表",
                    "sources": ["failures", "tool:1"],
                    "verify": "复测确认",
                }]
            },
        ])
        investigate(out, lambda _, p: (no_db_prompts.append(p), next(no_db_replies))[1])
        no_db_obs = json.loads(no_db_prompts[1].split("Tool observations:\n", 1)[1])
        self.assertEqual(json.loads(no_db_obs[0]["output"]), {
            "available": False, "active_count": 0, "active": [], "events": []
        })
        self.assertFalse(db_path.exists())

    def test_junit_tracebacks_and_observation_tools(self):
        # Create a watch task that produces both tests.xml and observation.json
        probe = self.root / "probe.py"
        probe.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            "Path(sys.argv[1]).write_text(\n"
            "    '<testsuite tests=\"1\" failures=\"1\"><testcase classname=\"suite\" name=\"test_rank\">'\n"
            "    '<failure message=\"rank mismatch\">Traceback:\\n  File \"probe.py\", line 1\\nAssertionError: rank mismatch</failure>'\n"
            "    '</testcase></testsuite>', encoding='utf8')\n"
            "Path(sys.argv[2]).write_text(json.dumps({\n"
            "    'version': 'v1', 'cache_hit': False, 'candidates': 5, 'calls': 0, 'applied': False,\n"
            "    'reason': 'timeout', 'secret_token': 'must-not-leak'\n"
            "}), encoding='utf8')\n"
            "raise SystemExit(1)\n",
            encoding="utf8",
        )
        task_path = self.root / "obs_task.json"
        save(
            task_path,
            dict(
                project=".",
                requirement="obs check",
                include=["probe.py"],
                version="v1",
                document="doc-1",
                environment="staging",
                command=["{python}", "probe.py", "{junit}", "{observation}"],
            ),
        )
        flow = Workflow(task_path)
        _, out = next(flow.watch(1, 1))
        facts = read(out / "diagnosis.json")["facts"]
        self.assertEqual(len(facts["junit_tracebacks"]), 1)
        self.assertEqual(facts["junit_tracebacks"][0]["test"], "suite::test_rank")
        self.assertIn("AssertionError: rank mismatch", facts["junit_tracebacks"][0]["traceback"])
        self.assertEqual(facts["observation"]["reason"], "timeout")
        self.assertNotIn("secret_token", facts["observation"])

        prompts = []
        replies = iter([
            {"tool": "read_junit_failures", "params": {}},
            {"tool": "read_observation", "params": {}},
            {
                "hypotheses": [{
                    "claim": "精排超时且 JUnit 报告 rank mismatch",
                    "sources": ["junit_tracebacks", "tool:1", "tool:2"],
                    "verify": "复查同文档超时原因并复测",
                }]
            },
        ])
        investigate(out, lambda _, p: (prompts.append(p), next(replies))[1])
        obs_after_junit = json.loads(prompts[1].split("Tool observations:\n", 1)[1])
        self.assertIn("rank mismatch", obs_after_junit[0]["output"])
        obs_after_obs = json.loads(prompts[2].split("Tool observations:\n", 1)[1])
        obs_payload = json.loads(obs_after_obs[1]["output"])
        self.assertTrue(obs_payload["available"])
        self.assertEqual(obs_payload["observation"]["reason"], "timeout")
        self.assertNotIn("secret_token", obs_payload["observation"])
        self.assertNotIn("must-not-leak", prompts[2])

    def test_investigation_populates_related_context_for_multifile_project(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "svc"
            (repo / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "pkg" / "__init__.py").write_text("", encoding="utf8")
            (repo / "pkg" / "db.py").write_text("def fetch():\n    return 2\n", encoding="utf8")
            (repo / "pkg" / "core.py").write_text(
                "from .db import fetch\n\ndef compute():\n    return fetch()\n", encoding="utf8"
            )
            (repo / "pkg" / "api.py").write_text(
                "from .core import compute\n\ndef serve():\n    return compute()\n", encoding="utf8"
            )
            (repo / "tests" / "test_core.py").write_text(
                "import unittest\nfrom pkg.core import compute\n\n"
                "class CoreTest(unittest.TestCase):\n"
                "    def test_compute(self):\n        self.assertEqual(compute(), 2)\n",
                encoding="utf8",
            )
            task_path = base / "watch_task.json"
            save(
                task_path,
                dict(
                    project="svc",
                    requirement="巡检核心计算",
                    include=["pkg/**/*.py", "tests/**/*.py"],
                    require_count=True,
                    command=["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
                ),
            )
            flow = Workflow(task_path)
            good, _ = next(flow.watch(1, 1))
            self.assertEqual(good["status"], "PASS")

            # Introduce regression in pkg/core.py
            (repo / "pkg" / "core.py").write_text(
                "from .db import fetch\n\ndef compute():\n    return fetch() + 1\n", encoding="utf8"
            )
            bad, out = next(flow.watch(1, 1))
            self.assertEqual(bad["status"], "COMMAND_FAILED")

            facts = read(out / "diagnosis.json")["facts"]
            self.assertEqual(facts["changed_files"], ["pkg/core.py"])
            rel_ctx = facts["related_context"]
            self.assertIsNotNone(rel_ctx)
            self.assertEqual(rel_ctx["core_files"], ["pkg/core.py"])
            self.assertEqual(rel_ctx["dependencies"], ["pkg/db.py"])
            self.assertEqual(rel_ctx["callers"], ["pkg/api.py"])
            self.assertEqual(rel_ctx["related_tests"], ["tests/test_core.py"])

            answer = {
                "hypotheses": [{
                    "claim": "pkg/core.py 改动影响调用方 pkg/api.py 并导致 test_core 失败",
                    "sources": ["failures", "related_context"],
                    "verify": "复测 tests/test_core.py 并核对 pkg/core.py 改动",
                }]
            }
            diag = investigate(out, lambda *_: answer)
            self.assertEqual(diag["hypotheses"], answer["hypotheses"])
