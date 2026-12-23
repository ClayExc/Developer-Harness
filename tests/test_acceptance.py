import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from harness.acceptance import (
    contracts_path,
    evaluate_acceptance,
    evaluate_contracts,
    format_acceptance_markdown,
    format_contracts_markdown,
    format_plan_acceptance_markdown,
    load_contracts,
    validate_acceptance,
)
from harness.evidence import Incomplete
from harness.runner import read, run
from harness.workflow import Workflow


class AcceptanceUnitTests(unittest.TestCase):
    def test_validate_acceptance_supports_strings_and_structured_and_rejects_bad_schema(self):
        items = validate_acceptance([
            "纯文字条件",
            {"id": "AC-CACHE", "title": "缓存命中", "tests": ["tests.test_c::test_hit"], "files": ["app.py"]},
            {"title": "降级告警", "assertions": ["applied"]},
        ])
        self.assertEqual([i["id"] for i in items], ["AC-1", "AC-CACHE", "AC-3"])
        self.assertFalse(items[0]["structured"])
        self.assertTrue(items[1]["structured"])
        self.assertEqual(items[1]["tests"], ["tests.test_c::test_hit"])
        self.assertEqual(items[2]["assertions"], ["applied"])

        for bad in (
            "not-a-list",
            [""],
            [{"title": ""}],
            [{"title": "x", "unknown": 1}],
            [{"id": "A", "title": "1"}, {"id": "A", "title": "2"}],
            [{"title": "x", "tests": [""]}],
        ):
            with self.assertRaises(Incomplete):
                validate_acceptance(bad)

    def test_evaluate_acceptance_junit_unittest_assertions_and_files(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "tests.xml").write_text(
                '<?xml version="1.0" encoding="utf-8"?>'
                '<testsuite tests="3" failures="1" errors="0" skipped="1">'
                '<testcase classname="tests.test_cache" name="test_hit"/>'
                '<testcase classname="tests.test_cache" name="test_delete_invalidate"><failure message="stale"/></testcase>'
                '<testcase classname="tests.test_cache" name="test_isolation"><skipped message="todo"/></testcase>'
                "</testsuite>",
                encoding="utf8",
            )
            (out / "observation.json").write_text(json.dumps({
                "version": "v1",
                "applied": False,
                "candidates": 3,
            }), encoding="utf8")
            task = {
                "assertions": {
                    "require": [
                        {"field": "candidates", "gte": 1, "label": "有效候选"},
                        {"field": "applied", "equals": True, "label": "精排生效"},
                    ],
                    "degraded_when": [
                        {"field": "applied", "equals": False, "label": "精排降级"},
                    ],
                },
                "acceptance": [
                    {"id": "AC-1", "title": "相同查询命中缓存", "tests": ["tests.test_cache::test_hit"], "files": ["cache.py"]},
                    {"id": "AC-2", "title": "删除文档失效缓存", "tests": ["tests.test_cache::test_delete_invalidate"]},
                    {"id": "AC-3", "title": "跨用户隔离", "tests": ["tests.test_cache::test_isolation"]},
                    {"id": "AC-4", "title": "未绑定测试的口头条件"},
                    {"id": "AC-5", "title": "精排真实生效", "assertions": ["applied"]},
                    {"id": "AC-6", "title": "候选文档非空", "assertions": ["有效候选"]},
                ],
            }
            result = {"status": "COMMAND_FAILED", "files": {"cache.py": "abc"}}
            summary = evaluate_acceptance(task, result, out)
            self.assertEqual(summary["total"], 6)
            self.assertEqual(summary["passed"], 2)
            self.assertEqual(summary["failed"], 2)
            self.assertEqual(summary["unverified"], 2)
            by_id = {item["id"]: item for item in summary["items"]}
            self.assertEqual(by_id["AC-1"]["status"], "PASS")
            self.assertEqual(by_id["AC-2"]["status"], "FAILED")
            self.assertEqual(by_id["AC-3"]["status"], "UNVERIFIED")
            self.assertEqual(by_id["AC-4"]["status"], "UNVERIFIED")
            self.assertEqual(by_id["AC-5"]["status"], "FAILED")
            self.assertEqual(by_id["AC-6"]["status"], "PASS")

            md = format_acceptance_markdown(summary)
            self.assertIn("## 需求验收矩阵", md)
            self.assertIn("✅ 通过 2 项 · ❌ 未通过 2 项 · ⚠️ 未验证 2 项", md)
            self.assertIn("AC-1", md)
            self.assertIn("未绑定自动化测试、业务断言或文件证据", md)

            plan_md = format_plan_acceptance_markdown(task["acceptance"])
            self.assertIn("## 需求验收条件（编码前冻结）", plan_md)
            self.assertIn("⚠️ 尚未绑定测试或断言", plan_md)

    def test_unittest_verbose_log_parsing_and_ambiguity_rejection(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "command.log").write_text(
                "test_ok (test_a.SuiteA.test_ok) ... ok\n"
                "test_ok (test_b.SuiteB.test_ok) ... ok\n"
                "test_unique (test_a.SuiteA.test_unique) ... ok\n"
                "test_broken (test_a.SuiteA.test_broken) ... FAIL\n"
                "----------------------------------------------------------------------\n"
                "Ran 4 tests in 0.010s\n",
                encoding="utf8",
            )
            task = {
                "acceptance": [
                    {"id": "AC-1", "title": "唯一匹配", "tests": ["test_unique"]},
                    {"id": "AC-2", "title": "歧义短名拒绝假绿", "tests": ["test_ok"]},
                    {"id": "AC-3", "title": "全名精准匹配", "tests": ["test_a.SuiteA.test_ok"]},
                    {"id": "AC-4", "title": "失败单测", "tests": ["test_broken"]},
                ],
            }
            summary = evaluate_acceptance(task, {"status": "COMMAND_FAILED", "files": {}}, out)
            by_id = {item["id"]: item for item in summary["items"]}
            self.assertEqual(by_id["AC-1"]["status"], "PASS")
            self.assertEqual(by_id["AC-2"]["status"], "UNVERIFIED")
            self.assertIn("匹配不唯一", by_id["AC-2"]["missing"][0])
            self.assertEqual(by_id["AC-3"]["status"], "PASS")
            self.assertEqual(by_id["AC-4"]["status"], "FAILED")


class AcceptanceWorkflowIntegrationTests(unittest.TestCase):
    def test_structured_unverified_criterion_blocks_pass_and_accept_until_bound_test_added(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "app"
            repo.mkdir()
            (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf8")
            (repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_add_positive(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n",
                encoding="utf8",
            )
            task_path = repo / "task.json"
            task_path.write_text(json.dumps({
                "project": ".",
                "requirement": "实现加法并覆盖正数与负数场景",
                "include": ["*.py"],
                "require_count": True,
                "acceptance": [
                    {"id": "AC-1", "title": "正数相加正确", "tests": ["test_calc.CalcTest.test_add_positive"]},
                    {"id": "AC-2", "title": "负数相加正确", "tests": ["test_calc.CalcTest.test_add_negative"]},
                ],
                "command": [sys.executable, "-m", "unittest", "-v", "test_calc.py"],
            }, ensure_ascii=False), encoding="utf8")

            flow = Workflow(task_path)
            plan_text = flow.plan().read_text(encoding="utf8")
            self.assertIn("## 需求验收条件（编码前冻结）", plan_text)
            self.assertIn("AC-2", plan_text)

            # Round 1: test_add_positive passes, but AC-2's bound test does not exist -> honest INCOMPLETE!
            res1, out1 = run(task_path)
            self.assertEqual(res1["status"], "INCOMPLETE")
            self.assertIn("需求验收证据不足", res1["detail"])
            self.assertEqual(res1["acceptance"]["passed"], 1)
            self.assertEqual(res1["acceptance"]["unverified"], 1)
            report1 = (out1 / "report.md").read_text(encoding="utf8")
            self.assertIn("## 需求验收矩阵", report1)
            self.assertIn("✅ 通过 1 项 · ❌ 未通过 0 项 · ⚠️ 未验证 1 项", report1)

            guide1 = flow.review().read_text(encoding="utf8")
            self.assertIn("## 需求验收矩阵", guide1)
            with self.assertRaisesRegex(ValueError, "未通过的运行不能批准"):
                flow.review("approve", "looks ok")

            # Round 2: add the missing bound test -> PASS, review receives matrix, accept archives it!
            (repo / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\n"
                "class CalcTest(unittest.TestCase):\n"
                "    def test_add_positive(self):\n"
                "        self.assertEqual(add(1, 2), 3)\n"
                "    def test_add_negative(self):\n"
                "        self.assertEqual(add(-1, -2), -3)\n",
                encoding="utf8",
            )
            res2, out2 = run(task_path)
            self.assertEqual(res2["status"], "PASS")
            self.assertEqual(res2["acceptance"]["passed"], 2)
            self.assertEqual(res2["acceptance"]["unverified"], 0)

            seen_prompts = []

            def fake_referee(role, prompt):
                seen_prompts.append(prompt)
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "需求验收矩阵全过"}
            fake_referee.name = "fake"

            flow.review(provider=fake_referee)
            self.assertTrue(any("## 需求验收矩阵" in p for p in seen_prompts))
            acc_path = flow.accept()
            acc_data = read(acc_path)
            self.assertEqual(acc_data["status"], "ACCEPTED")
            self.assertEqual(acc_data["acceptance"]["passed"], 2)
            self.assertEqual(acc_data["recorded_contracts"], ["AC-1", "AC-2"])
            saved = load_contracts(repo)
            self.assertEqual(set(saved), {"AC-1", "AC-2"})

    def test_living_contracts_catch_future_regression_and_avoid_out_of_scope_false_positive(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve() / "kb_mini"
            repo.mkdir()
            (repo / "cache.py").write_text(
                "STORE = {}\n"
                "def put(k, v):\n    STORE[k] = v\n"
                "def invalidate(k):\n    STORE.pop(k, None)\n"
                "def get(k):\n    return STORE.get(k)\n",
                encoding="utf8",
            )
            (repo / "extra.py").write_text("def ping():\n    return 'pong'\n", encoding="utf8")
            (repo / "test_cache.py").write_text(
                "import unittest\nimport cache\n"
                "class CacheTest(unittest.TestCase):\n"
                "    def test_invalidate_on_update(self):\n"
                "        cache.put('doc1', 'v1')\n"
                "        cache.invalidate('doc1')\n"
                "        self.assertIsNone(cache.get('doc1'))\n",
                encoding="utf8",
            )
            (repo / "test_extra.py").write_text(
                "import unittest\nfrom extra import ping\n"
                "class ExtraTest(unittest.TestCase):\n"
                "    def test_ping(self):\n"
                "        self.assertEqual(ping(), 'pong')\n",
                encoding="utf8",
            )

            # Task 1: accept cache invalidation contract AC-CACHE
            task1 = repo / "task1.json"
            task1.write_text(json.dumps({
                "project": ".",
                "requirement": "增加文档更新缓存失效",
                "include": ["*.py"],
                "require_count": True,
                "acceptance": [
                    {
                        "id": "AC-CACHE",
                        "title": "更新文档后旧缓存必须失效",
                        "tests": ["test_cache.CacheTest.test_invalidate_on_update"],
                        "files": ["cache.py"],
                    }
                ],
                "command": [sys.executable, "-m", "unittest", "-v", "test_cache.py"],
            }, ensure_ascii=False), encoding="utf8")
            flow1 = Workflow(task1)
            flow1.plan()
            res1, _ = run(task1)
            self.assertEqual(res1["status"], "PASS")
            flow1.review("approve", "cache invalidation verified")
            flow1.accept()
            self.assertTrue(contracts_path(repo).is_file())
            self.assertIn("AC-CACHE", load_contracts(repo))

            # Task 2: unrelated narrow task only running test_extra.py -> OUT_OF_SCOPE (zero false positive!)
            task2 = repo / "task2.json"
            task2.write_text(json.dumps({
                "project": ".",
                "requirement": "确认 ping 探针正常",
                "include": ["*.py"],
                "require_count": True,
                "acceptance": [
                    {"id": "AC-PING", "title": "ping 返回 pong", "tests": ["test_extra.ExtraTest.test_ping"]},
                ],
                "command": [sys.executable, "-m", "unittest", "-v", "test_extra.py"],
            }, ensure_ascii=False), encoding="utf8")
            res2, _ = run(task2)
            self.assertEqual(res2["status"], "PASS")
            self.assertEqual(res2["contracts"]["failed"], 0)
            self.assertEqual(res2["contracts"]["passed"], 1)  # cache.py verified present in snapshot

            # Task 3: later refactor breaks cache.invalidate() while full suite runs -> contract regression flagged!
            (repo / "cache.py").write_text(
                "STORE = {}\n"
                "def put(k, v):\n    STORE[k] = v\n"
                "def invalidate(k):\n    pass\n"
                "def get(k):\n    return STORE.get(k)\n",
                encoding="utf8",
            )
            task3 = repo / "task3.json"
            task3.write_text(json.dumps({
                "project": ".",
                "requirement": "重构模块并跑全量回归",
                "include": ["*.py"],
                "require_count": True,
                "acceptance": [
                    {"id": "AC-PING-2", "title": "ping 保持正常", "tests": ["test_extra.ExtraTest.test_ping"]},
                ],
                "command": [sys.executable, "-m", "unittest", "discover", "-s", ".", "-v"],
            }, ensure_ascii=False), encoding="utf8")
            flow3 = Workflow(task3)
            flow3.plan()
            res3, out3 = run(task3)
            self.assertEqual(res3["status"], "COMMAND_FAILED")
            self.assertEqual(res3["contracts"]["failed"], 1)
            report3 = (out3 / "report.md").read_text(encoding="utf8")
            self.assertIn("## 历史业务契约回归检查", report3)
            self.assertIn("AC-CACHE", report3)
            self.assertIn("更新文档后旧缓存必须失效", report3)
            self.assertIn("本次改动破坏了 1 项此前已验收的历史业务契约", report3)
            review3 = flow3.review().read_text(encoding="utf8")
            self.assertIn("## 历史业务契约回归检查", review3)
            self.assertIn("AC-CACHE", review3)


if __name__ == "__main__":
    unittest.main()
