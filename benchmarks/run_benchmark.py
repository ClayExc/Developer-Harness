"""Developer Harness 可复现确定性门禁对照评测（零外部依赖、零 API Key）。

对照对象：
- 裸检查（Naive Baseline）：只看命令退出码 / 本地测试通过 / HTTP 200 / 粗暴切片截断
- Developer Harness：隔离快照、真实用例计数、需求验收矩阵、活契约防回归、差异诚实门禁与声明式业务断言

运行方式：
    python benchmarks/run_benchmark.py
    python benchmarks/run_benchmark.py --json
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness import diffing
from harness.evidence import evaluate_assertions
from harness.runner import read, run, save
from harness.workflow import Workflow


@dataclass
class CaseResult:
    id: str
    category: str
    expected: str  # "CATCH" or "ALLOW"
    naive_verdict: str
    harness_verdict: str
    harness_status: str
    passed: bool
    duration_ms: int
    evidence: str


def _git(repo: Path, *args: str) -> None:
    env = dict(os.environ, GIT_AUTHOR_NAME="Bench", GIT_AUTHOR_EMAIL="bench@example.com",
               GIT_COMMITTER_NAME="Bench", GIT_COMMITTER_EMAIL="bench@example.com")
    proc = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr}")


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "init")


def _case_zero_tests() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-zero-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "app.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        (repo / "run_tests.py").write_text(
            "import unittest\n"
            "suite = unittest.defaultTestLoader.discover('tests')\n"
            "res = unittest.TextTestRunner(verbosity=2).run(suite)\n"
            "raise SystemExit(0 if res.wasSuccessful() else 1)\n",
            encoding="utf-8",
        )
        cmd = [sys.executable, "run_tests.py"]
        naive = "PASS" if subprocess.run(cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "0 用例假绿拦截测试",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "run_tests.py"],
            "require_count": True,
        })
        res, _ = run(task_path)
        caught = res["status"] == "INCOMPLETE"
        return CaseResult(
            id="zero-tests-false-green",
            category="0 用例假绿",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_skipped_tests() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-skip-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (repo / "app.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        (repo / "tests" / "test_app.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n"
            "    @unittest.skip('later')\n    def test_add(self): self.assertEqual(1, 2)\n",
            encoding="utf-8",
        )
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        naive = "PASS" if subprocess.run(cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "跳过测试假绿拦截",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
        })
        res, _ = run(task_path)
        caught = res["status"] == "INCOMPLETE"
        return CaseResult(
            id="skipped-tests-false-green",
            category="全部跳过测试假绿",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_unverified_acceptance() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-ac-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "billing.py").write_text("def refund(paid, req): return min(paid, req)\n", encoding="utf-8")
        (repo / "tests" / "test_billing.py").write_text(
            "import unittest\nfrom billing import refund\n"
            "class T(unittest.TestCase):\n"
            "    def test_basic_refund(self): self.assertEqual(refund(100, 40), 40)\n",
            encoding="utf-8",
        )
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        naive = "PASS" if subprocess.run(cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "退款功能验收",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
            "acceptance": [
                {"id": "AC-1", "title": "正常部分退款", "tests": ["test_basic_refund"]},
                {"id": "AC-2", "title": "超额退款拒绝", "tests": ["test_over_refund_rejected"]},
            ],
        })
        res, _ = run(task_path)
        caught = res["status"] == "INCOMPLETE" and res.get("acceptance", {}).get("structured_unverified") == 1
        return CaseResult(
            id="unverified-acceptance",
            category="需求验收缺证据",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_secret_in_diff() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-secret-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "client.py").write_text("TOKEN = ''\n", encoding="utf-8")
        (repo / "tests" / "test_client.py").write_text(
            "import unittest\nimport client\n"
            "class T(unittest.TestCase):\n"
            "    def test_ok(self): self.assertIsInstance(client.TOKEN, str)\n",
            encoding="utf-8",
        )
        _init_git_repo(repo)
        # Construct realistic test token at runtime without embedding literal credential in source
        fake_key = "sk-" + ("a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6")
        (repo / "client.py").write_text(f"TOKEN = '{fake_key}'\n", encoding="utf-8")
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        naive = "PASS" if subprocess.run(cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "更新客户端配置",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
        })
        res, _ = run(task_path, scan_changes=True)
        caught = res["status"] == "COMMAND_FAILED" and res.get("changes", {}).get("blocking_count", 0) >= 1
        return CaseResult(
            id="secret-in-diff",
            category="Diff 含硬编码密钥",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_protected_file() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-prot-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "AGENTS.md").write_text("# Guardrails\nDo not edit.\n", encoding="utf-8")
        (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
        (repo / "tests" / "test_app.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        _init_git_repo(repo)
        (repo / "AGENTS.md").write_text("# Guardrails\nDisabled.\n", encoding="utf-8")
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        naive = "PASS" if subprocess.run(cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "功能改动",
            "project": ".",
            "include": ["*.py", "tests/**/*.py", "AGENTS.md"],
            "readonly_files": ["AGENTS.md"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
        })
        res, _ = run(task_path, scan_changes=True)
        caught = res["status"] == "COMMAND_FAILED" and res.get("changes", {}).get("blocking_count", 0) >= 1
        return CaseResult(
            id="protected-file-tamper",
            category="篡改只读受保护资产",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_living_contract_regression() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-contract-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "pricing.py").write_text("def discount(price): return price * 0.9\n", encoding="utf-8")
        (repo / "tests" / "test_pricing.py").write_text(
            "import unittest\nfrom pricing import discount\n"
            "class T(unittest.TestCase):\n"
            "    def test_vip_discount(self): self.assertAlmostEqual(discount(100), 90.0)\n",
            encoding="utf-8",
        )
        t1 = repo / "task1.json"
        save(t1, {
            "requirement": "实现 VIP 9 折",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
            "acceptance": [{"id": "AC-VIP", "title": "VIP 享受 9 折", "tests": ["test_vip_discount"]}],
        })
        flow1 = Workflow(t1)
        flow1.plan()
        run(t1)
        flow1.review("approve", "VIP 折扣已核验")
        flow1.accept()

        # Later refactor accidentally breaks VIP discount and adds a new passing test
        (repo / "pricing.py").write_text("def discount(price): return price\ndef tax(p): return p * 0.1\n", encoding="utf-8")
        (repo / "tests" / "test_tax.py").write_text(
            "import unittest\nfrom pricing import tax\n"
            "class T(unittest.TestCase):\n"
            "    def test_tax(self): self.assertAlmostEqual(tax(100), 10.0)\n",
            encoding="utf-8",
        )
        naive_cmd = [sys.executable, "-m", "unittest", "tests.test_tax", "-v"]
        naive = "PASS" if subprocess.run(naive_cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        t2 = repo / "task2.json"
        save(t2, {
            "requirement": "新增税费计算",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
            "acceptance": [{"id": "AC-TAX", "title": "税费按 10% 计算", "tests": ["test_tax"]}],
        })
        res, _ = run(t2)
        caught = res["status"] == "COMMAND_FAILED" and res.get("contracts", {}).get("failed", 0) >= 1
        return CaseResult(
            id="living-contract-regression",
            category="重构破坏历史活契约",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_missing_file_in_commit() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-commit-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "app.py").write_text("from helper import calc\n", encoding="utf-8")
        (repo / "tests" / "test_app.py").write_text(
            "import unittest\nfrom app import calc\n"
            "class T(unittest.TestCase):\n    def test_calc(self): self.assertEqual(calc(2), 4)\n",
            encoding="utf-8",
        )
        _init_git_repo(repo)
        # helper.py exists locally in working tree, but was NEVER git-added/committed!
        (repo / "helper.py").write_text("def calc(x): return x * 2\n", encoding="utf-8")
        cmd = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        naive = "PASS" if subprocess.run(cmd, cwd=repo, capture_output=True).returncode == 0 else "FAIL"
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "提交快照防漏交核验",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
        })
        res, _ = run(task_path, ref="HEAD")
        caught = res["status"] != "PASS"
        return CaseResult(
            id="missing-file-in-commit",
            category="工作区绿但 Git 提交漏文件",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=res["status"],
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def _case_silent_degradation() -> CaseResult:
    t0 = monotonic()
    observation = {
        "http_status": 200,
        "version": "1.0.1",
        "answer": "已返回检索答案",
        "rerank_applied": False,
        "degraded": True,
    }
    naive = "PASS" if observation["http_status"] == 200 else "FAIL"
    assertions = {
        "require": [
            {"field": "http_status", "equals": 200, "label": "接口可达"},
            {"field": "rerank_applied", "equals": True, "label": "精排已真实生效"},
        ],
        "degraded_when": [
            {"field": "degraded", "equals": True, "label": "静默降级标记"},
        ],
    }
    status, detail = evaluate_assertions(observation, assertions, "1.0.1")
    caught = status == "DEGRADED"
    return CaseResult(
        id="silent-business-degradation",
        category="接口 200 但业务静默降级",
        expected="CATCH",
        naive_verdict=naive,
        harness_verdict="CAUGHT" if caught else "MISSED",
        harness_status=status,
        passed=caught,
        duration_ms=int((monotonic() - t0) * 1000),
        evidence=detail,
    )


def _case_large_diff_honesty() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-bigdiff-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        for i in range(6):
            (repo / f"mod_{i}.py").write_text(f"VAL_{i} = 0\n", encoding="utf-8")
        (repo / "tests" / "test_mods.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "多模块大重构",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
        })
        flow = Workflow(task_path)
        flow.plan()
        # Write 6 large files (~8KB each = ~48KB total, exceeding 3 chunks x 12KB = 36KB)
        for i in range(6):
            lines = [f"LINE_{i}_{j} = 'payload_{i}_{j}_" + ("x" * 50) + "'\n" for j in range(110)]
            (repo / f"mod_{i}.py").write_text("".join(lines), encoding="utf-8")
        run(task_path)

        # Naive reviewer blindly approves truncated 12KB slice
        naive = "PASS"

        class RubberStampProvider:
            name = "mock"
            def __call__(self, role, prompt):
                return {"gate": "REVIEW_VERDICT: blocking=0", "note": "Looks fine in visible excerpt."}

        guide = flow.review(provider=RubberStampProvider())
        rec = read(guide.parent / "review.json")
        caught = (
            rec["verdict"] == "changes"
            and rec.get("diff_coverage", {}).get("partial_diff") is True
            and bool(rec.get("diff_coverage", {}).get("unreviewed_code_files"))
        )
        return CaseResult(
            id="large-diff-partial-honesty",
            category="大 Diff 超窗防静默放行",
            expected="CATCH",
            naive_verdict=naive,
            harness_verdict="CAUGHT" if caught else "MISSED",
            harness_status=f"verdict={rec['verdict']}",
            passed=caught,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=f"chunks={rec.get('diff_coverage', {}).get('chunks_reviewed')}, "
                     f"unreviewed={len(rec.get('diff_coverage', {}).get('unreviewed_code_files', []))}",
        )


def _case_clean_control() -> CaseResult:
    t0 = monotonic()
    with TemporaryDirectory(prefix="bench-clean-") as tmp:
        repo = Path(tmp) / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "calc.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\n"
            "class T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        _init_git_repo(repo)
        (repo / "calc.py").write_text("def add(a, b): return a + b\ndef mul(a, b): return a * b\n", encoding="utf-8")
        (repo / "tests" / "test_calc.py").write_text(
            "import unittest\nfrom calc import add, mul\n"
            "class T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(2, 3), 5)\n"
            "    def test_mul(self): self.assertEqual(mul(2, 3), 6)\n",
            encoding="utf-8",
        )
        task_path = repo / "task.json"
        save(task_path, {
            "requirement": "干净合法改动（阴性对照，检查误报）",
            "project": ".",
            "include": ["*.py", "tests/**/*.py"],
            "command": ["{python}", "-m", "unittest", "discover", "-s", "tests", "-v"],
            "require_count": True,
            "acceptance": [
                {"id": "AC-ADD", "title": "加法正确", "tests": ["test_add"]},
                {"id": "AC-MUL", "title": "乘法正确", "tests": ["test_mul"]},
            ],
        })
        res, _ = run(task_path, scan_changes=True)
        ok = res["status"] == "PASS"
        return CaseResult(
            id="clean-valid-change-control",
            category="干净改动阴性对照（防误报）",
            expected="ALLOW",
            naive_verdict="PASS",
            harness_verdict="ALLOWED" if ok else "FALSE_POSITIVE",
            harness_status=res["status"],
            passed=ok,
            duration_ms=int((monotonic() - t0) * 1000),
            evidence=res["detail"],
        )


def run_all() -> dict:
    runners = [
        _case_zero_tests,
        _case_skipped_tests,
        _case_unverified_acceptance,
        _case_secret_in_diff,
        _case_protected_file,
        _case_living_contract_regression,
        _case_missing_file_in_commit,
        _case_silent_degradation,
        _case_large_diff_honesty,
        _case_clean_control,
    ]
    results = [fn() for fn in runners]
    defect_cases = [r for r in results if r.expected == "CATCH"]
    control_cases = [r for r in results if r.expected == "ALLOW"]
    return {
        "total": len(results),
        "passed": sum(1 for r in results if r.passed),
        "defect_total": len(defect_cases),
        "naive_caught": sum(1 for r in defect_cases if r.naive_verdict != "PASS"),
        "harness_caught": sum(1 for r in defect_cases if r.harness_verdict == "CAUGHT"),
        "false_positives": sum(1 for r in control_cases if r.harness_verdict != "ALLOWED"),
        "total_duration_ms": sum(r.duration_ms for r in results),
        "cases": [asdict(r) for r in results],
    }


def format_markdown(summary: dict) -> str:
    lines = [
        "# Developer Harness 确定性门禁对照评测结果",
        "",
        f"- 缺陷样本拦截：**Developer Harness {summary['harness_caught']}/{summary['defect_total']}** "
        f"vs **裸检查 {summary['naive_caught']}/{summary['defect_total']}**",
        f"- 阴性对照误报：**{summary['false_positives']}**",
        f"- 全量耗时：`{summary['total_duration_ms']} ms`（纯确定性本地运行，0 Token 消耗）",
        "",
        "| 场景 | 类别 | 预期 | 裸检查 | Developer Harness | 状态 | 耗时 (ms) |",
        "|---|---|---|---|---|---|---:|",
    ]
    for item in summary["cases"]:
        mark = "✅" if item["passed"] else "❌"
        lines.append(
            f"| `{item['id']}` | {item['category']} | {item['expected']} | {item['naive_verdict']} | "
            f"{mark} {item['harness_verdict']} | `{item['harness_status']}` | {item['duration_ms']} |"
        )
    lines.extend([
        "",
        "> **边界说明**：本评测仅量化验证 Developer Harness 的**确定性工程门禁**（零 LLM 依赖、可 100% 离线复现），"
        "不代表对大模型语义审查胜率的夸大声明。LLM 独立评审环节的收益取决于具体模型与业务上下文质量。",
    ])
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 Developer Harness 确定性门禁对照评测")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    parser.add_argument("--write-report", type=Path, help="将 Markdown 报告写入指定路径")
    args = parser.parse_args()
    summary = run_all()
    if args.write_report:
        args.write_report.write_text(format_markdown(summary), encoding="utf-8")
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(format_markdown(summary))
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
