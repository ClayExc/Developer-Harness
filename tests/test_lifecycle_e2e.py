"""End-to-end L0 -> L1 -> L2 -> L3 progressive lifecycle tests via real CLI & APIs."""
from __future__ import annotations

from hashlib import file_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import find_spec
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from harness.agents import task_for
from harness.epic import execute as execute_epic
from harness.investigation import investigate
from harness.runner import read
from harness.workflow import Workflow

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(
    args: list[str],
    cwd: Path,
    *,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else str(REPO_ROOT)
    )
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("DEEPSEEK_API_KEY", None)
    env.pop("HARNESS_WEBHOOK_URL", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-B", "-m", "harness", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
    )


def _extract_path(stdout: str, root: Path) -> Path:
    marker = str(root)
    for line in reversed(stdout.splitlines()):
        idx = line.rfind(marker)
        if idx != -1:
            return Path(line[idx:].strip())
    raise AssertionError(f"path under {root} not found in output:\n{stdout}")


def _run_git(cwd: Path, *args: str) -> str:
    env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(cwd.parent))
    proc = subprocess.run(
        [
            "git",
            "-c",
            "user.name=HarnessE2E",
            "-c",
            "user.email=fixture.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.autocrlf=false",
            *args,
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr or proc.stdout}")
    return proc.stdout.strip()


def _create_sample_project(repo: Path) -> None:
    (repo / "pyproject.toml").write_text(
        "[build-system]\n"
        'requires = ["setuptools>=68"]\n'
        'build-backend = "setuptools.build_meta"\n\n'
        "[project]\n"
        'name = "sample-svc"\n'
        'version = "0.1.0"\n'
        'description = "Sample service for lifecycle E2E test"\n'
        'requires-python = ">=3.12"\n\n'
        "[tool.setuptools]\n"
        'py-modules = ["app"]\n',
        encoding="utf-8",
    )
    (repo / "app.py").write_text(
        "def greet(name: str) -> str:\n"
        '    return f"hello, {name}"\n',
        encoding="utf-8",
    )
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_app.py").write_text(
        "import unittest\n\n"
        "import app\n\n\n"
        "class AppTests(unittest.TestCase):\n"
        "    def test_greet(self):\n"
        '        self.assertEqual(app.greet("world"), "hello, world")\n',
        encoding="utf-8",
    )
    (repo / "README.md").write_text(
        "# sample-svc\n\nInitial documentation.\n",
        encoding="utf-8",
    )
    (repo / "产品守则.md").write_text(
        "# 产品守则\n\n"
        "1. 诚实高于聪明：宁可停在 INCOMPLETE，绝不伪造通过。\n"
        "2. 非侵入与可逆：验证通过前绝不污染工作区。\n",
        encoding="utf-8",
    )


def _start_json_server(payload_provider) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(payload_provider()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}/health"


def _start_webhook_server(received: list[dict]) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            received.append(
                {
                    "idempotency_key": self.headers.get("Idempotency-Key"),
                    "raw": raw.decode("utf-8", "replace"),
                    "json": json.loads(raw.decode("utf-8")),
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}/webhook"


class _RefereeProvider:
    name = "referee-stub"

    def __init__(self):
        self.roles: list[str] = []

    def __call__(self, role: str, prompt: str) -> dict:
        self.roles.append(role)
        return {
            "gate": "REVIEW_VERDICT: blocking=0",
            "note": f"独立审查 {role} 已核对变更与回归测试",
        }


class _InvestigatorProvider:
    name = "investigator-stub"

    def __init__(self):
        self.steps = 0

    def __call__(self, role: str, prompt: str) -> dict:
        self.steps += 1
        if self.steps == 1:
            return {"tool": "search_log", "params": {"pattern": "AssertionError"}}
        if "tool:1" not in prompt:
            raise AssertionError("expected tool:1 observation in second step prompt")
        return {
            "hypotheses": [
                {
                    "claim": "app.greet 返回前缀变更导致 test_greet 断言失败",
                    "sources": ["tool:1", "failures"],
                    "verify": "恢复 app.py 中 greet 返回值并运行复测",
                }
            ]
        }


class _EpicStoriesProvider:
    name = "epic-stub"

    def __call__(self, role: str, prompt: str) -> dict:
        if role == "product-owner":
            return {
                "stories": [
                    {
                        "title": "Feature One",
                        "description": "Set feature_one to 1 in app.py",
                        "verify": "app.feature_one equals 1",
                        "after": [],
                    },
                    {
                        "title": "Feature Two",
                        "description": "Set feature_two to 2 in app.py",
                        "verify": "app.feature_two equals 2",
                        "after": [1],
                    },
                ]
            }
        idx = 1 if "R1 Feature One" in prompt else 2
        if role == "planner":
            return {
                "steps": [f"implement feature {idx}"],
                "acceptance": [f"feature {idx} tested"],
                "files": ["app.py", "tests/test_app.py"],
            }
        if role == "developer":
            target = "feature_one" if idx == 1 else "feature_two"
            return {"edits": [{"path": "app.py", "old": f"{target} = 0", "new": f"{target} = {idx}"}]}
        if role == "tester":
            target = "feature_one" if idx == 1 else "feature_two"
            return {
                "edits": [
                    {
                        "path": f"tests/test_feature_{idx}.py",
                        "old": "",
                        "new": (
                            "import unittest\n"
                            "import app\n\n"
                            f"class Feature{idx}Tests(unittest.TestCase):\n"
                            f"    def test_feature_{idx}(self):\n"
                            f"        self.assertEqual(app.{target}, {idx})\n"
                        ),
                    }
                ]
            }
        if role in ("reviewer", "edge"):
            return {"gate": "REVIEW_VERDICT: blocking=0", "note": f"{role} verified story {idx}"}
        raise AssertionError(f"unexpected role: {role}")


class ProgressiveLifecycleE2ETests(unittest.TestCase):
    def test_full_l0_to_l3_lifecycle_on_single_project(self):
        with TemporaryDirectory(prefix="harness-e2e-") as tmp:
            repo = Path(tmp).resolve() / "sample-svc"
            repo.mkdir(parents=True)
            _create_sample_project(repo)

            # ------------------------------------------------------------------
            # L0: Zero-config doctor -> run -> review
            # ------------------------------------------------------------------
            doc_l0 = _run_cli(["doctor", "--json"], repo)
            self.assertEqual(doc_l0.returncode, 0, doc_l0.stderr + doc_l0.stdout)
            report_l0 = json.loads(doc_l0.stdout)
            self.assertTrue(report_l0["ready"])
            self.assertTrue(report_l0["task"]["inferred"])
            self.assertEqual(report_l0["maturity"]["level"], "L0")
            self.assertTrue(any("harness run" in step for step in report_l0["next_steps"]))
            self.assertFalse((repo / ".harness").exists(), "doctor L0 must remain read-only")

            run_l0 = _run_cli(["run"], repo)
            self.assertEqual(run_l0.returncode, 0, run_l0.stderr + run_l0.stdout)
            self.assertIn("PASS", run_l0.stdout)
            self.assertTrue((repo / ".harness" / "default-task.json").is_file())

            rev_l0 = _run_cli(["review"], repo)
            self.assertEqual(rev_l0.returncode, 0, rev_l0.stderr + rev_l0.stdout)
            rev_l0_path = _extract_path(rev_l0.stdout, repo)
            self.assertTrue(rev_l0_path.is_file(), f"missing L0 review.md: {rev_l0_path}")
            self.assertIn("## 产品守则核对", rev_l0_path.read_text(encoding="utf-8"))

            # ------------------------------------------------------------------
            # L0 -> L1: init --skill, pure docs LIGHT review, secret guard block,
            #           feature implement, external-agent referee review, accept
            # ------------------------------------------------------------------
            init_l1 = _run_cli(["init", "tasks/app.json", "--skill"], repo)
            self.assertEqual(init_l1.returncode, 0, init_l1.stderr + init_l1.stdout)
            app_task = repo / "tasks" / "app.json"
            self.assertTrue(app_task.is_file())
            self.assertTrue((repo / ".harness" / "SKILL.md").is_file())

            doc_l1 = _run_cli(["doctor", "--task", "tasks/app.json", "--json"], repo)
            self.assertEqual(doc_l1.returncode, 0, doc_l1.stderr + doc_l1.stdout)
            self.assertEqual(json.loads(doc_l1.stdout)["maturity"]["level"], "L1")

            # Pure docs edit -> plan -> edit README.md -> run -> review (LIGHT)
            plan_l1 = _run_cli(["plan", "tasks/app.json"], repo)
            self.assertEqual(plan_l1.returncode, 0, plan_l1.stderr + plan_l1.stdout)

            (repo / "README.md").write_text(
                "# sample-svc\n\nInitial documentation.\n\nUpdated quickstart notes.\n",
                encoding="utf-8",
            )
            run_docs = _run_cli(["run", "tasks/app.json"], repo)
            self.assertEqual(run_docs.returncode, 0, run_docs.stderr + run_docs.stdout)
            self.assertIn("PASS", run_docs.stdout)

            rev_docs = _run_cli(["review", "tasks/app.json"], repo)
            self.assertEqual(rev_docs.returncode, 0, rev_docs.stderr + rev_docs.stdout)
            rev_docs_path = _extract_path(rev_docs.stdout, repo)
            rev_docs_text = rev_docs_path.read_text(encoding="utf-8")
            self.assertIn("审查分级 LIGHT", rev_docs_text)
            self.assertNotIn("Edge Case Hunter Review", rev_docs_text)

            # Secret-leaking patch -> blocked with exit 2 BEFORE modifying app.py
            raw_secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
            secret_patch = repo / "secret.patch"
            secret_patch.write_text(
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n"
                "+++ b/app.py\n"
                "@@ -1,2 +1,4 @@\n"
                " def greet(name: str) -> str:\n"
                '     return f"hello, {name}"\n'
                "+\n"
                f'+TOKEN = "{raw_secret}"\n',
                encoding="utf-8",
            )
            app_before = (repo / "app.py").read_text(encoding="utf-8")
            imp_secret = _run_cli(["implement", "tasks/app.json", "secret.patch"], repo)
            self.assertEqual(imp_secret.returncode, 2, imp_secret.stderr + imp_secret.stdout)
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), app_before)
            self.assertNotIn(raw_secret, imp_secret.stdout)
            self.assertNotIn(raw_secret, imp_secret.stderr)
            self.assertIn("SECRET", imp_secret.stderr)

            # Valid feature patch -> implement PASS -> referee review -> accept -> status 已验收
            feature_patch = repo / "feature.patch"
            feature_patch.write_text(
                "diff --git a/app.py b/app.py\n"
                "--- a/app.py\n"
                "+++ b/app.py\n"
                "@@ -1,2 +1,6 @@\n"
                " def greet(name: str) -> str:\n"
                '     return f"hello, {name}"\n'
                "+\n"
                "+\n"
                "+def add(a: int, b: int) -> int:\n"
                "+    return a + b\n"
                "diff --git a/tests/test_app.py b/tests/test_app.py\n"
                "--- a/tests/test_app.py\n"
                "+++ b/tests/test_app.py\n"
                "@@ -6,3 +6,6 @@\n"
                " class AppTests(unittest.TestCase):\n"
                "     def test_greet(self):\n"
                '         self.assertEqual(app.greet("world"), "hello, world")\n'
                "+\n"
                "+    def test_add(self):\n"
                "+        self.assertEqual(app.add(2, 3), 5)\n",
                encoding="utf-8",
            )
            imp_ok = _run_cli(["implement", "tasks/app.json", "feature.patch"], repo)
            self.assertEqual(imp_ok.returncode, 0, imp_ok.stderr + imp_ok.stdout)
            self.assertIn("PASS", imp_ok.stdout)

            referee = _RefereeProvider()
            guide = Workflow(app_task).review(provider=referee)
            self.assertEqual(sorted(referee.roles), ["edge", "reviewer"])
            review_rec = read(guide.parent / "review.json")
            self.assertEqual(review_rec["verdict"], "approve")
            self.assertEqual(review_rec["reviewer"], "independent-referee-stub")

            acc_l1 = _run_cli(["accept", "tasks/app.json"], repo)
            self.assertEqual(acc_l1.returncode, 0, acc_l1.stderr + acc_l1.stdout)
            status_l1 = _run_cli(["status", "tasks/app.json"], repo)
            self.assertEqual(status_l1.returncode, 0, status_l1.stderr + status_l1.stdout)
            self.assertIn("已验收", status_l1.stdout)

            # ------------------------------------------------------------------
            # L1 -> L2: init --with-release, git commit in temp repo, preflight
            #           real wheel + SHA-256, canary verify PASS & DEGRADED
            # ------------------------------------------------------------------
            init_l2 = _run_cli(["init", "tasks/release.json", "--with-release"], repo)
            self.assertEqual(init_l2.returncode, 0, init_l2.stderr + init_l2.stdout)
            release_task = repo / "tasks" / "release.json"
            assertions_file = repo / "tasks" / "assertions.json"
            self.assertTrue(release_task.is_file())
            self.assertTrue(assertions_file.is_file())
            self.assertIn("release", read(release_task))

            doc_l2 = _run_cli(["doctor", "--task", "tasks/release.json", "--json"], repo)
            self.assertEqual(doc_l2.returncode, 0, doc_l2.stderr + doc_l2.stdout)
            self.assertEqual(json.loads(doc_l2.stdout)["maturity"]["level"], "L2")

            _run_git(repo, "init")
            _run_git(repo, "add", "pyproject.toml", "app.py", "tests/test_app.py", "README.md", "产品守则.md")
            _run_git(repo, "commit", "-m", "initial sample-svc release")
            head_commit = _run_git(repo, "rev-parse", "HEAD")

            pre = _run_cli(["preflight", "tasks/release.json", "--ref", "HEAD"], repo)
            self.assertEqual(pre.returncode, 0, pre.stderr + pre.stdout)
            self.assertIn("BUILT", pre.stdout)
            preflight_md = _extract_path(pre.stdout, repo)
            preflight_dir = preflight_md.parent
            build_rec = read(preflight_dir / "build.json")
            self.assertEqual(build_rec["status"], "BUILT")
            self.assertEqual(build_rec["commit"], head_commit)
            wheel_path = preflight_dir / build_rec["artifact"]["path"]
            self.assertTrue(wheel_path.is_file())
            self.assertTrue(wheel_path.name.endswith(".whl"))
            with wheel_path.open("rb") as fh:
                actual_sha = file_digest(fh, "sha256").hexdigest()
            self.assertEqual(actual_sha, build_rec["artifact"]["sha256"])

            health_state = {
                "environment": "staging",
                "version": head_commit,
                "artifact_sha256": actual_sha,
                "status": "ok",
                "cache_hit": False,
                "degraded": False,
            }
            health_server, health_url = _start_json_server(lambda: dict(health_state))
            try:
                ver_ok = _run_cli(
                    [
                        "verify",
                        str(preflight_dir),
                        "--url",
                        health_url,
                        "--environment",
                        "staging",
                        "--assertions",
                        "tasks/assertions.json",
                        "--samples",
                        "3",
                        "--interval",
                        "0",
                    ],
                    repo,
                )
                self.assertEqual(ver_ok.returncode, 0, ver_ok.stderr + ver_ok.stdout)
                self.assertIn("PASS", ver_ok.stdout)
                ver_ok_report = _extract_path(ver_ok.stdout, repo)
                ver_ok_rec = read(ver_ok_report.parent / "verification.json")
                self.assertEqual(ver_ok_rec["status"], "PASS")
                self.assertEqual(ver_ok_rec["canary"]["total"], 3)
                self.assertEqual(ver_ok_rec["canary"]["passed"], 3)

                health_state["degraded"] = True
                ver_deg = _run_cli(
                    [
                        "verify",
                        str(preflight_dir),
                        "--url",
                        health_url,
                        "--environment",
                        "staging",
                        "--assertions",
                        "tasks/assertions.json",
                        "--samples",
                        "3",
                        "--interval",
                        "0",
                    ],
                    repo,
                )
                self.assertEqual(ver_deg.returncode, 1, ver_deg.stderr + ver_deg.stdout)
                self.assertIn("DEGRADED", ver_deg.stdout)
                ver_deg_report = _extract_path(ver_deg.stdout, repo)
                ver_deg_rec = read(ver_deg_report.parent / "verification.json")
                self.assertEqual(ver_deg_rec["status"], "DEGRADED")
                self.assertEqual(ver_deg_rec["canary"]["failed"], 3)
            finally:
                health_server.shutdown()
                health_server.server_close()

            # ------------------------------------------------------------------
            # L2 -> L3: init --with-schedule, schedule preview/once, watch fail,
            #           webhook OPEN, multi-step read-only investigate, repair,
            #           watch PASS, webhook RECOVERED
            # ------------------------------------------------------------------
            init_l3 = _run_cli(["init", "tasks/ops.json", "--with-schedule"], repo)
            self.assertEqual(init_l3.returncode, 0, init_l3.stderr + init_l3.stdout)
            ops_task = repo / "tasks" / "ops.json"
            schedule_file = repo / "tasks" / "schedule.json"
            self.assertTrue(ops_task.is_file())
            self.assertTrue(schedule_file.is_file())

            doc_l3 = _run_cli(["doctor", "--task", "tasks/ops.json", "--json"], repo)
            self.assertEqual(doc_l3.returncode, 0, doc_l3.stderr + doc_l3.stdout)
            self.assertEqual(json.loads(doc_l3.stdout)["maturity"]["level"], "L3")

            if find_spec("apscheduler") is not None:
                sched_prev = _run_cli(["schedule", "tasks/schedule.json", "--preview"], repo)
                self.assertEqual(sched_prev.returncode, 0, sched_prev.stderr + sched_prev.stdout)
                self.assertIn("ops", json.loads(sched_prev.stdout))

                sched_once = _run_cli(["schedule", "tasks/schedule.json", "--once"], repo)
                self.assertEqual(sched_once.returncode, 0, sched_once.stderr + sched_once.stdout)
                self.assertIn('"status": "PASS"', sched_once.stdout)

            # Break app.py -> watch fails -> opens alert in alerts.sqlite3
            broken_code = (repo / "app.py").read_text(encoding="utf-8").replace(
                'return f"hello, {name}"',
                'return f"broken, {name}"',
            )
            (repo / "app.py").write_text(broken_code, encoding="utf-8")

            watch_fail = _run_cli(["watch", "tasks/ops.json", "--count", "1"], repo)
            self.assertEqual(watch_fail.returncode, 1, watch_fail.stderr + watch_fail.stdout)
            self.assertIn("COMMAND_FAILED", watch_fail.stdout)
            failed_report_path = _extract_path(watch_fail.stdout, repo)
            failed_run_dir = failed_report_path.parent
            alerts_db = repo / "tasks" / ".harness" / "ops.json" / "alerts.sqlite3"
            self.assertTrue(alerts_db.is_file())

            # Deliver OPEN alert to local loopback webhook; assert Idempotency-Key & zero raw log/secret
            webhook_events: list[dict] = []
            webhook_server, webhook_url = _start_webhook_server(webhook_events)
            canary_secret = "private-fixture-" + "x" * 24
            webhook_env = {
                "HARNESS_WEBHOOK_URL": webhook_url,
                "DEEPSEEK_API_KEY": canary_secret,
            }
            try:
                deliver_open = _run_cli(["alerts", "tasks/ops.json", "--deliver"], repo, extra_env=webhook_env)
                self.assertEqual(deliver_open.returncode, 0, deliver_open.stderr + deliver_open.stdout)
                self.assertEqual(len(webhook_events), 1)
                open_event = webhook_events[0]
                self.assertTrue(open_event["idempotency_key"] and len(open_event["idempotency_key"]) == 64)
                self.assertEqual(open_event["json"]["message"], "OPEN COMMAND_FAILED")
                self.assertEqual(open_event["json"]["check_name"], "ops")
                for forbidden in ("AssertionError", "test_greet", "Traceback", canary_secret):
                    self.assertNotIn(forbidden, open_event["raw"])

                # Multi-step read-only investigation citing tool:1
                inv_provider = _InvestigatorProvider()
                diag = investigate(failed_run_dir, provider=inv_provider)
                self.assertEqual(inv_provider.steps, 2)
                diag_json = read(failed_run_dir / "diagnosis.json")
                diag_md = (failed_run_dir / "diagnosis.md").read_text(encoding="utf-8")
                self.assertEqual(len(diag_json["tool_trace"]), 1)
                self.assertEqual(diag_json["tool_trace"][0]["receipt_id"], "tool:1")
                self.assertEqual(diag_json["tool_trace"][0]["tool"], "search_log")
                self.assertEqual(diag_json["tool_trace"][0]["status"], "ok")
                self.assertIsNotNone(diag_json["facts"]["alert_summary"])
                self.assertEqual(diag_json["facts"]["alert_summary"]["active_count"], 1)
                self.assertEqual(diag["hypotheses"][0]["sources"][0], "tool:1")
                self.assertIn("## 调查取证记录", diag_md)
                self.assertIn("tool:1", diag_md)

                # Apply fix via repair -> watch PASS -> deliver RECOVERED
                fix_patch = repo / "fix.patch"
                fix_patch.write_text(
                    "diff --git a/app.py b/app.py\n"
                    "--- a/app.py\n"
                    "+++ b/app.py\n"
                    "@@ -1,3 +1,3 @@\n"
                    " def greet(name: str) -> str:\n"
                    '-    return f"broken, {name}"\n'
                    '+    return f"hello, {name}"\n'
                    " \n",
                    encoding="utf-8",
                )
                rep = _run_cli(["repair", "tasks/ops.json", "fix.patch"], repo)
                self.assertEqual(rep.returncode, 0, rep.stderr + rep.stdout)
                self.assertIn("PASS", rep.stdout)

                watch_ok = _run_cli(["watch", "tasks/ops.json", "--count", "1"], repo)
                self.assertEqual(watch_ok.returncode, 0, watch_ok.stderr + watch_ok.stdout)
                self.assertIn("PASS", watch_ok.stdout)

                deliver_rec = _run_cli(["alerts", "tasks/ops.json", "--deliver"], repo, extra_env=webhook_env)
                self.assertEqual(deliver_rec.returncode, 0, deliver_rec.stderr + deliver_rec.stdout)
                self.assertEqual(len(webhook_events), 2)
                rec_event = webhook_events[1]
                self.assertTrue(rec_event["idempotency_key"] and len(rec_event["idempotency_key"]) == 64)
                self.assertEqual(rec_event["json"]["message"], "RECOVERED PASS")
                self.assertNotIn(canary_secret, rec_event["raw"])
            finally:
                webhook_server.shutdown()
                webhook_server.server_close()

    def test_epic_delivery_and_board_progress(self):
        with TemporaryDirectory(prefix="harness-epic-e2e-") as tmp:
            repo = Path(tmp).resolve() / "epic-svc"
            (repo / "tests").mkdir(parents=True)
            (repo / "app.py").write_text("feature_one = 0\nfeature_two = 0\n", encoding="utf-8")
            (repo / "tests" / "test_app.py").write_text(
                "import unittest\n\n"
                "class BaseTests(unittest.TestCase):\n"
                "    def test_smoke(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            (repo / "产品守则.md").write_text("# 产品守则\n\n诚实门禁。\n", encoding="utf-8")

            init_res = _run_cli(["init", "tasks/app.json"], repo)
            self.assertEqual(init_res.returncode, 0, init_res.stderr + init_res.stdout)

            doc_before = _run_cli(["doctor", "--task", "tasks/app.json", "--json"], repo)
            self.assertEqual(doc_before.returncode, 0, doc_before.stderr + doc_before.stdout)
            self.assertEqual(json.loads(doc_before.stdout)["maturity"]["level"], "L1")

            epic_root = repo / ".harness" / "epics" / "e2e-epic"
            epic_task = task_for(repo, None, "交付两个依赖顺序特性")
            provider = _EpicStoriesProvider()
            summary_path = execute_epic(epic_root, provider, provider, task=epic_task)
            self.assertTrue(summary_path.is_file())
            self.assertEqual(read(epic_root / "epic.json")["status"], "ACCEPTED")

            board_status = _run_cli(["board", str(epic_root), "status"], repo)
            self.assertEqual(board_status.returncode, 0, board_status.stderr + board_status.stdout)
            status_data = json.loads(board_status.stdout)
            self.assertEqual(status_data["counts"]["done"], 2)

            board_trace = _run_cli(["board", str(epic_root), "trace"], repo)
            self.assertEqual(board_trace.returncode, 0, board_trace.stderr + board_trace.stdout)
            trace_data = json.loads(board_trace.stdout)
            self.assertTrue(trace_data["clean"])
            self.assertEqual(trace_data["declared_ids"], ["R1", "R2"])

            doc_after = _run_cli(["doctor", "--task", "tasks/app.json", "--json"], repo)
            self.assertEqual(doc_after.returncode, 0, doc_after.stderr + doc_after.stdout)
            after_data = json.loads(doc_after.stdout)
            self.assertEqual(after_data["maturity"]["level"], "L2")
            self.assertIn("复杂需求任务树 (epics)", after_data["maturity"]["unlocked"])


if __name__ == "__main__":
    unittest.main()
