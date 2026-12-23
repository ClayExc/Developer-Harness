import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from harness.metrics import (
    format_jobs_stats,
    format_task_stats,
    summarize_jobs,
    summarize_task_history,
)


class MetricsTests(unittest.TestCase):
    def test_summarize_task_history_counts_interceptions_reviews_and_verifications(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp) / "task.json"
            r1 = base / "20261220T010000.000000Z"
            r2 = base / "20261220T020000.000000Z"
            r3 = base / "20261220T030000.000000Z"
            for folder in (r1, r2, r3):
                folder.mkdir(parents=True)

            (r1 / "result.json").write_text(json.dumps({
                "id": r1.name, "status": "MISSING_FILES", "detail": "missing a.py",
                "check": {"duration": 0.5},
            }), encoding="utf8")
            (r2 / "result.json").write_text(json.dumps({
                "id": r2.name, "status": "PASS", "tests_ran": 10,
                "check": {"duration": 2.5},
            }), encoding="utf8")
            (r2 / "review.json").write_text(json.dumps({
                "verdict": "changes", "reviewer": "guard", "note": "SECRET blocked",
            }), encoding="utf8")
            (r3 / "result.json").write_text(json.dumps({
                "id": r3.name, "status": "PASS", "tests_ran": 12,
                "check": {"duration": 3.0},
            }), encoding="utf8")
            (r3 / "review.json").write_text(json.dumps({
                "verdict": "approve", "reviewer": "independent-codex", "note": "ok",
            }), encoding="utf8")
            (r3 / "acceptance.json").write_text(json.dumps({"status": "ACCEPTED"}), encoding="utf8")
            chk = r3 / "checks" / "20261220T030500.000000Z"
            chk.mkdir(parents=True)
            (chk / "verification.json").write_text(json.dumps({"status": "DEGRADED"}), encoding="utf8")

            stats = summarize_task_history(base)
            self.assertEqual(stats["runs_total"], 3)
            self.assertEqual(stats["intercepted_runs"], 1)
            self.assertAlmostEqual(stats["pass_rate"], 2 / 3, places=3)
            self.assertAlmostEqual(stats["interception_rate"], 1 / 3, places=3)
            self.assertEqual(stats["duration_total_s"], 6.0)
            self.assertEqual(stats["avg_duration_s"], 2.0)
            self.assertEqual(stats["max_duration_s"], 3.0)
            self.assertEqual(stats["tests_ran_total"], 22)
            self.assertEqual(stats["reviews"]["total"], 2)
            self.assertEqual(stats["reviews"]["guard_blocks"], 1)
            self.assertEqual(stats["reviews"]["block_rate"], 0.5)
            self.assertEqual(stats["accepted_runs"], 1)
            self.assertEqual(stats["verifications"]["total"], 1)
            self.assertEqual(stats["verifications"]["status_counts"]["DEGRADED"], 1)

            rendered = format_task_stats(stats)
            self.assertIn("运行统计（共 3 次）", rendered)
            self.assertIn("Guard 阻断 1", rendered)
            self.assertIn("DEGRADED=1", rendered)

            limited = summarize_task_history(base, limit=2)
            self.assertEqual(limited["runs_total"], 2)
            self.assertEqual(limited["intercepted_runs"], 0)

    def test_summarize_jobs_aggregates_tokens_calls_and_ledger(self):
        with TemporaryDirectory() as tmp:
            project = Path(tmp)
            j1 = project / ".harness" / "jobs" / "20261220T010000Z"
            j2 = project / ".harness" / "jobs" / "20261220T020000Z"
            j1.mkdir(parents=True)
            j2.mkdir(parents=True)

            (j1 / "team.json").write_text(json.dumps({
                "status": "ACCEPTED", "provider": "codex", "requirement": "req1",
            }), encoding="utf8")
            (j1 / "usage.json").write_text(json.dumps({
                "totals": {"calls": 4, "tokens": 12000, "unknown": 1},
                "wait_seconds": 1.5,
            }), encoding="utf8")
            (j1 / "reviews.json").write_text(json.dumps({
                "open": {}, "closed": {"R1": {"reason": "fixed"}},
            }), encoding="utf8")

            (j2 / "team.json").write_text(json.dumps({
                "status": "STOPPED", "provider": "deepseek", "requirement": "req2",
            }), encoding="utf8")
            (j2 / "usage.json").write_text(json.dumps({
                "totals": {"calls": 2, "tokens": 5000, "unknown": 0},
                "wait_seconds": 0.5,
            }), encoding="utf8")
            (j2 / "reviews.json").write_text(json.dumps({
                "open": {"R2": {"reason": "pending"}}, "closed": {},
            }), encoding="utf8")

            stats = summarize_jobs(project)
            self.assertEqual(stats["jobs_total"], 2)
            self.assertEqual(stats["calls_total"], 6)
            self.assertEqual(stats["tokens_total"], 17000)
            self.assertEqual(stats["unknown_token_calls"], 1)
            self.assertEqual(stats["wait_seconds_total"], 2.0)
            self.assertEqual(stats["review_ledger"], {"open_blockers": 1, "closed_blockers": 1})

            rendered = format_jobs_stats(stats)
            self.assertIn("多 Agent 任务统计（共 2 个）", rendered)
            self.assertIn("累计 17000", rendered)
            self.assertIn("已关闭阻塞 1 项 / 未关闭 1 项", rendered)

    def test_cli_history_and_jobs_stats_json(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_path = root / "task.json"
            task_path.write_text(json.dumps({
                "project": ".",
                "requirement": "metrics cli test",
                "include": ["a.py"],
                "command": [sys.executable, "-c", "print('ok')"],
            }), encoding="utf8")
            run_dir = root / ".harness" / "task.json" / "20261220T090000.000000Z"
            run_dir.mkdir(parents=True)
            (run_dir / "result.json").write_text(json.dumps({
                "id": run_dir.name, "status": "PASS", "tests_ran": 5, "check": {"duration": 1.2},
            }), encoding="utf8")

            job_dir = root / ".harness" / "jobs" / "20261220T090100Z"
            job_dir.mkdir(parents=True)
            (job_dir / "team.json").write_text(json.dumps({
                "status": "ACCEPTED", "provider": "codex", "requirement": "demo",
            }), encoding="utf8")
            (job_dir / "usage.json").write_text(json.dumps({
                "totals": {"calls": 3, "tokens": 9000, "unknown": 0}, "wait_seconds": 0.0,
            }), encoding="utf8")

            repo_root = Path(__file__).resolve().parent.parent
            env = dict(os.environ, PYTHONPATH=str(repo_root))
            hist_proc = subprocess.run(
                [sys.executable, "-m", "harness", "history", str(task_path), "--stats", "--json"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf8",
            )
            self.assertEqual(hist_proc.returncode, 0, hist_proc.stderr)
            hist_data = json.loads(hist_proc.stdout)
            self.assertEqual(hist_data["runs_total"], 1)
            self.assertEqual(hist_data["tests_ran_total"], 5)

            jobs_proc = subprocess.run(
                [sys.executable, "-m", "harness", "jobs", "--project", str(root), "--stats", "--json"],
                cwd=root, env=env, capture_output=True, text=True, encoding="utf8",
            )
            self.assertEqual(jobs_proc.returncode, 0, jobs_proc.stderr)
            jobs_data = json.loads(jobs_proc.stdout)
            self.assertEqual(jobs_data["jobs_total"], 1)
            self.assertEqual(jobs_data["tokens_total"], 9000)


if __name__ == "__main__":
    unittest.main()
