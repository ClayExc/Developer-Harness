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
                "include": ["extra.py", "test_extra.py"],
                "require_count": True,
                "acceptance": [
                    {"id": "AC-PING", "title": "ping 返回 pong", "tests": ["test_extra.ExtraTest.test_ping"]},
                ],
                "command": [sys.executable, "-m", "unittest", "-v", "test_extra.py"],
            }, ensure_ascii=False), encoding="utf8")
            res2, _ = run(task2)
            self.assertEqual(res2["status"], "PASS")
            self.assertEqual(res2["contracts"]["failed"], 0)
            self.assertEqual(res2["contracts"]["out_of_scope"], 1)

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


def _setup_calc_obs_repo(tmp: Path) -> tuple[Path, Path]:
    """创建隔离临时项目（calc.py + tests/test_calc.py + 可写观测的运行包装脚本）。"""
    repo = tmp.resolve() / "calc_obs_app"
    (repo / "tests").mkdir(parents=True)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf8")
    (repo / "extra.py").write_text("def ping():\n    return 'pong'\n", encoding="utf8")
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\n"
        "from calc import add\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(1, 2), 3)\n",
        encoding="utf8",
    )
    (repo / "tests" / "test_extra.py").write_text(
        "import unittest\n"
        "from extra import ping\n"
        "class E(unittest.TestCase):\n"
        "    def test_ping(self):\n"
        "        self.assertEqual(ping(), 'pong')\n",
        encoding="utf8",
    )
    helper = tmp.resolve() / "run_with_obs.py"
    helper.write_text(
        "import json, pathlib, subprocess, sys\n"
        "obs_path = pathlib.Path(sys.argv[1])\n"
        "payload = json.loads(sys.argv[2])\n"
        "obs_path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf8')\n"
        "cmd = sys.argv[3:]\n"
        "if cmd:\n"
        "    raise SystemExit(subprocess.call(cmd))\n"
        "print('Ran 1 test in 0.001s\\n\\nOK')\n",
        encoding="utf8",
    )
    return repo, helper


def _save_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    return path


class P0AMultiEvidenceContractsTests(unittest.TestCase):
    """P0-A 回归表 A1–A6：旧要求绑定多种证据时，缺一项不能算通过。"""

    def _accept_round1_r1(self, tmp: Path, repo: Path, helper: Path, *, extra_assertions=None, obs_payload=None):
        assertions_refs = ["active", *(extra_assertions or ())]
        require_rules = [{"field": "active", "equals": True}]
        for extra in (extra_assertions or ()):
            require_rules.append({"field": extra, "equals": True})
        payload = obs_payload if obs_payload is not None else {
            "version": "1",
            **{k: True for k in assertions_refs},
        }
        t1 = _save_json(tmp / "round1.json", {
            "project": str(repo),
            "requirement": "加法正确且功能启用",
            "include": ["*.py", "tests/**/*.py"],
            "acceptance": [{
                "id": "R1",
                "title": "加法正确且功能启用",
                "tests": ["test_calc.T.test_add"],
                "assertions": assertions_refs,
            }],
            "assertions": {"require": require_rules},
            "environment": "dev",
            "version": "1",
            "require_count": True,
            "command": [
                sys.executable, str(helper), "{observation}", json.dumps(payload),
                sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
            ],
        })
        flow1 = Workflow(t1)
        flow1.plan()
        res1, _ = run(t1)
        self.assertEqual(res1["status"], "PASS", res1)
        flow1.review("approve", "Round 1 verified test + observation")
        acc1 = flow1.accept()
        self.assertTrue(acc1.is_file())
        self.assertIn("R1", load_contracts(repo))
        return t1, flow1, acc1

    def test_A1_bound_test_and_assertion_missing_observation_is_unverified_and_incomplete(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_round1_r1(root, repo, helper)
            orig_contracts = contracts_path(repo).read_bytes()
            orig_calc = (repo / "calc.py").read_bytes()

            # Round 2: same project & source scope, runs unittest ONLY (no observation.json), does not re-declare R1
            t2 = _save_json(root / "round2.json", {
                "project": str(repo),
                "requirement": "常规单元测试复核",
                "include": ["*.py", "tests/**/*.py"],
                "require_count": True,
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v"],
            })
            flow2 = Workflow(t2)
            flow2.plan()
            res2, out2 = run(t2)
            self.assertEqual(res2["status"], "INCOMPLETE")
            self.assertEqual(res2["contracts"]["passed"], 0)
            self.assertEqual(res2["contracts"]["failed"], 0)
            self.assertEqual(res2["contracts"]["unverified"], 1)
            r1_row = res2["contracts"]["items"][0]
            self.assertEqual(r1_row["status"], "UNVERIFIED")
            self.assertTrue(any("active" in m for m in r1_row["missing"]), r1_row)
            report2 = (out2 / "report.md").read_text(encoding="utf8")
            self.assertIn("⚠️ 未验证", report2)
            self.assertIn("active", report2)
            review2 = flow2.review().read_text(encoding="utf8")
            self.assertIn("⚠️ 未验证", review2)
            with self.assertRaises(ValueError):
                flow2.review("approve", "force approve without observation")
            with self.assertRaises(ValueError):
                flow2.accept()
            self.assertEqual(contracts_path(repo).read_bytes(), orig_contracts)
            self.assertEqual((repo / "calc.py").read_bytes(), orig_calc)

    def test_A2_observation_present_but_bound_test_missing_or_skipped_is_unverified(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_round1_r1(root, repo, helper)

            # Subcase 1: observation hits active=true, bound test_add is NOT run
            t2a = _save_json(root / "round2_obs_only.json", {
                "project": str(repo),
                "requirement": "仅观测业务字段",
                "include": ["calc.py"],
                "assertions": {"require": [{"field": "active", "equals": True}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True})],
            })
            f2a = Workflow(t2a)
            f2a.plan()
            res2a, _ = run(t2a)
            self.assertEqual(res2a["status"], "INCOMPLETE")
            self.assertEqual(res2a["contracts"]["passed"], 0)
            self.assertEqual(res2a["contracts"]["unverified"], 1)
            self.assertTrue(any("test_calc.T.test_add" in m for m in res2a["contracts"]["items"][0]["missing"]))
            with self.assertRaises(ValueError):
                f2a.review("approve", "obs only")

            # Subcase 2: observation hits active=true, bound test_add is SKIPPED
            (repo / "tests" / "test_calc.py").write_text(
                "import unittest\n"
                "class T(unittest.TestCase):\n"
                "    @unittest.skip('temp skip')\n"
                "    def test_add(self):\n"
                "        self.assertEqual(1 + 2, 3)\n",
                encoding="utf8",
            )
            t2b = _save_json(root / "round2_skipped.json", {
                "project": str(repo),
                "requirement": "观测通过但旧测试跳过",
                "include": ["*.py", "tests/**/*.py"],
                "assertions": {"require": [{"field": "active", "equals": True}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v",
                ],
            })
            res2b, _ = run(t2b)
            self.assertEqual(res2b["status"], "INCOMPLETE")
            self.assertEqual(res2b["contracts"]["unverified"], 1)
            self.assertTrue(any("跳过" in m for m in res2b["contracts"]["items"][0]["missing"]))

    def test_A3_multiple_assertions_one_missing_names_missing_field(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_round1_r1(root, repo, helper, extra_assertions=["latency_ok"])

            t2 = _save_json(root / "round2_partial_obs.json", {
                "project": str(repo),
                "requirement": "部分观测缺失 latency_ok",
                "include": ["*.py", "tests/**/*.py"],
                "assertions": {"require": [{"field": "active", "equals": True}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res2, _ = run(t2)
            self.assertEqual(res2["status"], "INCOMPLETE")
            self.assertEqual(res2["contracts"]["passed"], 0)
            self.assertEqual(res2["contracts"]["unverified"], 1)
            r1_row = res2["contracts"]["items"][0]
            self.assertTrue(any("latency_ok" in m for m in r1_row["missing"]), r1_row)

    def test_A4_one_evidence_failed_and_another_missing_reports_failed_with_both_reasons(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_round1_r1(root, repo, helper)
            # Break add() so test_add fails, AND omit observation.json!
            (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf8")

            t2 = _save_json(root / "round2_fail_and_missing.json", {
                "project": str(repo),
                "requirement": "测试失败且缺观测",
                "include": ["*.py", "tests/**/*.py"],
                "require_count": True,
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v"],
            })
            res2, out2 = run(t2)
            self.assertEqual(res2["status"], "COMMAND_FAILED")
            self.assertEqual(res2["contracts"]["failed"], 1)
            r1_row = res2["contracts"]["items"][0]
            self.assertEqual(r1_row["status"], "FAILED")
            self.assertTrue(r1_row["failures"], r1_row)
            self.assertTrue(any("active" in m for m in r1_row["missing"]), r1_row)
            report2 = (out2 / "report.md").read_text(encoding="utf8")
            self.assertIn("active", report2)
            self.assertIn("test_add", report2)

    def test_A5_unrelated_task_and_unrelated_service_observation_are_out_of_scope(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_round1_r1(root, repo, helper)

            # Unrelated unit test task
            t_extra = _save_json(root / "unrelated_test.json", {
                "project": str(repo),
                "requirement": "验证无关模块 ping",
                "include": ["extra.py", "tests/test_extra.py"],
                "require_count": True,
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_extra.py", "-v"],
            })
            res_extra, _ = run(t_extra)
            self.assertEqual(res_extra["status"], "PASS")
            self.assertEqual(res_extra["contracts"]["passed"], 0)
            self.assertEqual(res_extra["contracts"]["unverified"], 0)
            self.assertEqual(res_extra["contracts"]["out_of_scope"], 1)

            # Unrelated service observation probe (different metric, no R1 files/tests/fields)
            t_svc = _save_json(root / "unrelated_obs.json", {
                "project": str(repo),
                "requirement": "巡检无关服务 ping_ok",
                "include": ["extra.py"],
                "assertions": {"require": [{"field": "ping_ok", "equals": True}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "ping_ok": True})],
            })
            res_svc, _ = run(t_svc)
            self.assertEqual(res_svc["status"], "PASS")
            self.assertEqual(res_svc["contracts"]["passed"], 0)
            self.assertEqual(res_svc["contracts"]["unverified"], 0)
            self.assertEqual(res_svc["contracts"]["out_of_scope"], 1)

    def test_A6_all_evidence_restored_passes_while_prior_incomplete_record_preserved(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_round1_r1(root, repo, helper)

            # Round 2 incomplete (missing observation)
            t2 = _save_json(root / "round2.json", {
                "project": str(repo),
                "requirement": "缺观测运行",
                "include": ["*.py", "tests/**/*.py"],
                "require_count": True,
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v"],
            })
            res2, out2 = run(t2)
            self.assertEqual(res2["status"], "INCOMPLETE")
            out2_result_bytes = (out2 / "result.json").read_bytes()

            # Round 3 restores both test_add and active=true observation -> PASS, prior record preserved!
            t3 = _save_json(root / "round3.json", {
                "project": str(repo),
                "requirement": "恢复完整证据",
                "include": ["*.py", "tests/**/*.py"],
                "assertions": {"require": [{"field": "active", "equals": True}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res3, _ = run(t3)
            self.assertEqual(res3["status"], "PASS")
            self.assertEqual(res3["contracts"]["passed"], 1)
            self.assertEqual(res3["contracts"]["unverified"], 0)
            self.assertEqual((out2 / "result.json").read_bytes(), out2_result_bytes)


class P0BAssertionPredicateContractsTests(unittest.TestCase):
    """P0-B 回归表 B1–B6：保存并比对业务断言的实际判据，防止同名规则悄悄改变含义。"""

    def _accept_r1(
        self,
        root: Path,
        repo: Path,
        helper: Path,
        *,
        assertions_spec: dict,
        criterion_assertions: list[str],
        obs_payload: dict,
        include_test: bool = True,
    ):
        acc_item = {
            "id": "R1",
            "title": "业务规则保持生效",
            "assertions": criterion_assertions,
        }
        cmd = [sys.executable, str(helper), "{observation}", json.dumps(obs_payload)]
        if include_test:
            acc_item["tests"] = ["test_calc.T.test_add"]
            cmd.extend([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v"])
        t1 = _save_json(root / "b_round1.json", {
            "project": str(repo),
            "requirement": "业务规则保持生效",
            "include": ["*.py", "tests/**/*.py"],
            "acceptance": [acc_item],
            "assertions": assertions_spec,
            "environment": "dev",
            "version": "1",
            "require_count": True,
            "command": cmd,
        })
        flow1 = Workflow(t1)
        flow1.plan()
        res1, _ = run(t1)
        self.assertEqual(res1["status"], "PASS", res1)
        flow1.review("approve", "R1 verified")
        acc1 = flow1.accept()
        return t1, flow1, acc1

    def test_B1_same_id_same_field_equals_true_to_false_unauthorized_conflict_and_equivalent_recheck(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "active", "equals": True}]},
                criterion_assertions=["active"],
                obs_payload={"version": "1", "active": True},
            )
            orig_contracts = contracts_path(repo).read_bytes()

            # Flip equals: true -> false with same ID R1, no authorized_change -> CONFLICT!
            t2 = _save_json(root / "b1_conflict.json", {
                "project": str(repo),
                "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{
                    "id": "R1",
                    "title": "业务规则保持生效",
                    "tests": ["test_calc.T.test_add"],
                    "assertions": ["active"],
                }],
                "assertions": {"require": [{"field": "active", "equals": False}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": False}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            f2 = Workflow(t2)
            f2.plan()
            res2, _ = run(t2)
            self.assertNotEqual(res2["status"], "PASS")
            self.assertIsNotNone(res2.get("contracts"))
            self.assertEqual(res2["contracts"]["conflicts"], 1)
            with self.assertRaises(ValueError):
                f2.review("approve", "force approve conflict")
            with self.assertRaises(ValueError):
                f2.accept()
            self.assertEqual(contracts_path(repo).read_bytes(), orig_contracts)

            # Completely equivalent same-ID recheck MUST still PASS!
            t_eq = _save_json(root / "b1_equiv.json", {
                "project": str(repo),
                "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{
                    "id": "R1",
                    "title": "业务规则保持生效",
                    "tests": ["test_calc.T.test_add"],
                    "assertions": ["active"],
                }],
                "assertions": {"require": [{"field": "active", "equals": True}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res_eq, _ = run(t_eq)
            self.assertEqual(res_eq["status"], "PASS")

    def test_B2_different_id_task_evaluates_old_contract_against_saved_true_predicate(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "active", "equals": True}]},
                criterion_assertions=["active"],
                obs_payload={"version": "1", "active": True},
            )

            # New task with DIFFERENT ID R2 expects active=false; observation returns false -> R2 PASS, old R1 FAILED!
            t2 = _save_json(root / "b2_diff_id.json", {
                "project": str(repo),
                "requirement": "新任务要求关闭开关",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{
                    "id": "R2",
                    "title": "新规则要求 active 为 false",
                    "tests": ["test_calc.T.test_add"],
                    "assertions": ["active"],
                }],
                "assertions": {"require": [{"field": "active", "equals": False}]},
                "environment": "dev",
                "version": "1",
                "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": False}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            f2 = Workflow(t2)
            f2.plan()
            res2, _ = run(t2)
            self.assertEqual(res2["acceptance"]["passed"], 1)
            self.assertNotEqual(res2["status"], "PASS")
            self.assertEqual(res2["contracts"]["failed"], 1)
            self.assertEqual(res2["contracts"]["items"][0]["id"], "R1")
            self.assertEqual(res2["contracts"]["items"][0]["status"], "FAILED")
            with self.assertRaises(ValueError):
                f2.review("approve", "ignore old R1 failure")

    def test_B3_threshold_relaxed_section_flipped_type_changed_and_label_field_switched(self):
        # 1. Numeric threshold relaxed (gte 0.9 -> gte 0.5)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "score", "gte": 0.9}]},
                criterion_assertions=["score"],
                obs_payload={"version": "1", "score": 0.95},
            )
            t_relax = _save_json(root / "b3_relax.json", {
                "project": str(repo), "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{"id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"], "assertions": ["score"]}],
                "assertions": {"require": [{"field": "score", "gte": 0.5}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "score": 0.6}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res_relax, _ = run(t_relax)
            self.assertEqual(res_relax["contracts"]["conflicts"], 1)

        # 2. Type distinction (bool True vs int 1)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "active", "equals": True}]},
                criterion_assertions=["active"],
                obs_payload={"version": "1", "active": True},
            )
            t_type = _save_json(root / "b3_type.json", {
                "project": str(repo), "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{"id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"], "assertions": ["active"]}],
                "assertions": {"require": [{"field": "active", "equals": 1}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": 1}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res_type, _ = run(t_type)
            self.assertEqual(res_type["contracts"]["conflicts"], 1)

        # 3. Rule group flipped (require -> degraded_when)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "active", "equals": True}]},
                criterion_assertions=["active"],
                obs_payload={"version": "1", "active": True},
            )
            t_flip = _save_json(root / "b3_flip.json", {
                "project": str(repo), "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{"id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"], "assertions": ["active"]}],
                "assertions": {
                    "require": [{"field": "ok", "equals": True}],
                    "degraded_when": [{"field": "active", "equals": True}],
                },
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "ok": True, "active": False}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res_flip, _ = run(t_flip)
            self.assertEqual(res_flip["contracts"]["conflicts"], 1)

        # 4. Same label switched to a different field
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "rerank_applied", "equals": True, "label": "核心指标"}]},
                criterion_assertions=["核心指标"],
                obs_payload={"version": "1", "rerank_applied": True},
            )
            t_label = _save_json(root / "b3_label.json", {
                "project": str(repo), "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{"id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"], "assertions": ["核心指标"]}],
                "assertions": {"require": [{"field": "fallback_ok", "equals": True, "label": "核心指标"}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "fallback_ok": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res_label, _ = run(t_label)
            self.assertEqual(res_label["contracts"]["conflicts"], 1)

    def test_B4_key_order_change_and_unrelated_rules_do_not_false_positive(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "active", "equals": True}]},
                criterion_assertions=["active"],
                obs_payload={"version": "1", "active": True},
            )
            # Reordered keys + unrelated rule added -> NO conflict!
            t2 = _save_json(root / "b4_equiv.json", {
                "project": str(repo), "requirement": "业务规则保持生效",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{"id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"], "assertions": ["active"]}],
                "assertions": {
                    "require": [
                        {"gte": 1, "field": "unrelated_count"},
                        {"equals": True, "field": "active"},
                    ],
                },
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True, "unrelated_count": 5}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res2, _ = run(t2)
            self.assertEqual(res2["status"], "PASS")
            self.assertIsNone(res2.get("contracts"))

    def test_B5_authorized_change_requires_passing_new_rule_and_subsequent_round_uses_new_rule(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            _, _, acc1 = self._accept_r1(
                root, repo, helper,
                assertions_spec={"require": [{"field": "active", "equals": True}]},
                criterion_assertions=["active"],
                obs_payload={"version": "1", "active": True},
            )
            acc1_bytes = acc1.read_bytes()
            orig_contracts = contracts_path(repo).read_bytes()

            # Subcase 1: authorized_change declared, but new requirement FAILS -> MUST NOT overwrite contracts!
            t_fail = _save_json(root / "b5_auth_fail.json", {
                "project": str(repo), "requirement": "授权切换 active 为 false",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{
                    "id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"],
                    "assertions": ["active"], "authorized_change": True, "change_reason": "产品关闭旧开关",
                }],
                "assertions": {"require": [{"field": "active", "equals": False}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            f_fail = Workflow(t_fail)
            f_fail.plan()
            res_fail, _ = run(t_fail)
            self.assertNotEqual(res_fail["status"], "PASS")
            with self.assertRaises(ValueError):
                f_fail.review("approve", "new rule did not pass")
            self.assertEqual(contracts_path(repo).read_bytes(), orig_contracts)

            # Subcase 2: authorized_change PASSES -> updates contract, keeps history, Round 3 validates with NEW rule!
            t_ok = _save_json(root / "b5_auth_ok.json", {
                "project": str(repo), "requirement": "授权切换 active 为 false",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{
                    "id": "R1", "title": "业务规则保持生效", "tests": ["test_calc.T.test_add"],
                    "assertions": ["active"], "authorized_change": True, "change_reason": "产品关闭旧开关",
                }],
                "assertions": {"require": [{"field": "active", "equals": False}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": False}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            f_ok = Workflow(t_ok)
            f_ok.plan()
            res_ok, _ = run(t_ok)
            self.assertEqual(res_ok["status"], "PASS", res_ok)
            self.assertEqual(res_ok["contracts"]["authorized_changes"], 1)
            f_ok.review("approve", "authorized change verified")
            acc2 = f_ok.accept()
            self.assertEqual(f_ok.status()[0], "已验收")
            self.assertEqual(f_ok.accept(), acc2)
            self.assertEqual(acc1.read_bytes(), acc1_bytes)
            saved_r1 = load_contracts(repo)["R1"]
            self.assertEqual(saved_r1["change_reason"], "产品关闭旧开关")
            self.assertTrue(saved_r1.get("previous_assertion_rules"))

            # Round 3: verify against NEW rule (active == false passes; active == true fails!)
            t3_pass = _save_json(root / "b5_round3_pass.json", {
                "project": str(repo), "requirement": "验证新规则生效",
                "include": ["*.py", "tests/**/*.py"],
                "assertions": {"require": [{"field": "active", "equals": False}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": False}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res3_pass, _ = run(t3_pass)
            self.assertEqual(res3_pass["status"], "PASS")
            self.assertEqual(res3_pass["contracts"]["passed"], 1)

            t3_fail = _save_json(root / "b5_round3_fail.json", {
                "project": str(repo), "requirement": "验证旧值不再被新规则接受",
                "include": ["*.py", "tests/**/*.py"],
                "assertions": {"require": [{"field": "active", "equals": True}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": True}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res3_fail, _ = run(t3_fail)
            self.assertNotEqual(res3_fail["status"], "PASS")
            self.assertEqual(res3_fail["contracts"]["failed"], 1)

    def test_B6_legacy_contracts_without_assertion_rules_and_corrupted_contracts_incomplete(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, helper = _setup_calc_obs_repo(root)
            cpath = contracts_path(repo)
            cpath.parent.mkdir(parents=True, exist_ok=True)
            # Legacy v1 contracts.json with assertions=["active"] and NO assertion_rules!
            _save_json(cpath, {
                "version": 1,
                "contracts": {
                    "R1": {
                        "id": "R1",
                        "title": "旧版断言契约",
                        "tests": ["test_calc.T.test_add"],
                        "assertions": ["active"],
                        "files": [],
                        "accepted_run": "legacy-run-1",
                    }
                },
            })

            # Must NOT guess or adopt current task's threshold -> INCOMPLETE with recovery hint!
            t2 = _save_json(root / "b6_legacy.json", {
                "project": str(repo), "requirement": "新任务复核旧契约",
                "include": ["*.py", "tests/**/*.py"],
                "assertions": {"require": [{"field": "active", "equals": False}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "active": False}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            res2, _ = run(t2)
            self.assertEqual(res2["status"], "INCOMPLETE")
            self.assertEqual(res2["contracts"]["unverified"], 1)
            self.assertTrue(any("判据" in m for m in res2["contracts"]["items"][0]["missing"]), res2["contracts"])

            # Malformed assertion_rules -> INCOMPLETE
            _save_json(cpath, {
                "version": 1,
                "contracts": {
                    "R1": {
                        "id": "R1",
                        "title": "损坏判据契约",
                        "tests": ["test_calc.T.test_add"],
                        "assertions": ["active"],
                        "assertion_rules": [{"ref": "active", "section": "require", "field": "active", "operator": "bad_op", "expected": True}],
                    }
                },
            })
            res_malformed, _ = run(t2)
            self.assertEqual(res_malformed["status"], "INCOMPLETE")

            # Corrupted contracts.json -> INCOMPLETE
            cpath.write_text("{broken json", encoding="utf8")
            res_bad, _ = run(t2)
            self.assertEqual(res_bad["status"], "INCOMPLETE")

            # Sensitive predicate is never persisted in plaintext and stays UNVERIFIED
            cpath.unlink()
            secret_val = "ghp_" + "1234567890abcdef12345678"
            t_sec = _save_json(root / "b6_secret.json", {
                "project": str(repo), "requirement": "敏感字段不得落盘",
                "include": ["*.py", "tests/**/*.py"],
                "acceptance": [{"id": "R-SEC", "title": "敏感令牌校验", "tests": ["test_calc.T.test_add"], "assertions": ["api_token"]}],
                "assertions": {"require": [{"field": "api_token", "equals": secret_val}]},
                "environment": "dev", "version": "1", "require_count": True,
                "command": [
                    sys.executable, str(helper), "{observation}", json.dumps({"version": "1", "api_token": secret_val}),
                    sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v",
                ],
            })
            f_sec = Workflow(t_sec)
            f_sec.plan()
            res_sec, _ = run(t_sec)
            self.assertEqual(res_sec["status"], "PASS")
            f_sec.review("approve", "ok")
            f_sec.accept()
            raw_contracts = cpath.read_text(encoding="utf8")
            self.assertNotIn(secret_val, raw_contracts)
            self.assertIn("sensitive_predicate", raw_contracts)
            # Subsequent run evaluates sensitive saved contract honestly as UNVERIFIED (INCOMPLETE)
            t_sec2 = _save_json(root / "b6_secret2.json", {
                "project": str(repo), "requirement": "复核敏感契约",
                "include": ["*.py", "tests/**/*.py"],
                "require_count": True,
                "command": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", "test_calc.py", "-v"],
            })
            res_sec2, _ = run(t_sec2)
            self.assertEqual(res_sec2["status"], "INCOMPLETE")
            self.assertEqual(res_sec2["contracts"]["unverified"], 1)


if __name__ == "__main__":
    unittest.main()
