from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from harness.release import preflight, verify_instance
from harness.runner import read, save


class Release(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.path = self.root / "release.json"
        self.script = self.repo / "main.py"
        self.script.write_text("def run(): return 42\n", encoding="utf8")
        (self.repo / "test_build.py").write_text(
            "import unittest\nfrom main import run\nclass C(unittest.TestCase):\n"
            "    def test_result(self): self.assertEqual(run(), 42)\n", encoding="utf8")
        def git(*args):
            return subprocess.check_output(["git", "-C", self.repo, *args]).strip().decode()
        git("init", "-q")
        git("add", "main.py", "test_build.py")
        git("-c", "user.name=Harness", "-c", "user.email=fixture.invalid", "commit", "-qm", "build")
        self.commit = git("rev-parse", "HEAD")
        self.script.write_text("raise RuntimeError('uncommitted')\n", encoding="utf8")
        self.task = dict(requirement="build", project="source", include=["*.py"],
                         command=["{python}", "-m", "unittest", "-v"],
                         release=dict(build=["{python}", "-m", "zipfile", "-c", "app.zip", "main.py"],
                                      artifact="app.zip"))
        save(self.path, self.task)

    def test_runtime_matrix(self):
        build, out = preflight(self.path, "HEAD")
        self.assertEqual(build["status"], "BUILT", build)
        self.assertEqual(build["commit"], self.commit)
        artifact = out / "artifact/app.zip"
        self.assertFalse((self.repo / "app.zip").exists())
        sample = dict(environment="test", version=self.commit, artifact_sha256=sha256(artifact.read_bytes()).hexdigest(),
                      documents=["doc"], cache_hit=False, calls=1, candidates=1, applied=True, reason=None)

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(self.server.payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/check"
        for change, expected in [
            ({"environment": "other"}, "ENVIRONMENT_MISMATCH"),
            ({"version": "old"}, "VERSION_MISMATCH"),
            ({"version": None}, "INCOMPLETE"),
            ({"artifact_sha256": "old"}, "ARTIFACT_MISMATCH"),
            ({"artifact_sha256": ""}, "INCOMPLETE"),
            ({"cache_hit": True}, "INCOMPLETE"),
            ({"documents": ["other"]}, "INCOMPLETE"),
            ({"applied": False, "reason": "timeout"}, "DEGRADED"),
            (None, "INCOMPLETE"), ({}, "PASS"),
        ]:
            server.payload = json.dumps(sample | change).encode() if change is not None else b"not-json"
            with self.subTest(change=change):
                result, folder = verify_instance(out, url, "test", "doc")
                self.assertEqual(result["status"], expected, result)
                self.assertEqual(read(folder / "verification.json"), result)
                self.assertTrue((folder / "report.md").exists())
                if expected not in {"PASS", "DEGRADED"}:
                    self.assertEqual(result["business"], "UNVERIFIED")
        artifact.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "产物已改变"):
            verify_instance(out, url, "test", "doc")

    def test_missing_artifact_or_failed_test(self):
        self.task["release"]["artifact"] = "missing.zip"
        save(self.path, self.task)
        result, out = preflight(self.path, "HEAD")
        self.assertEqual(result["status"], "INCOMPLETE")
        self.task["command"] = ["{python}", "-c", "raise SystemExit(4)"]
        save(self.path, self.task)
        result, out = preflight(self.path, "HEAD")
        self.assertEqual(result["status"], "COMMAND_FAILED")
        self.assertFalse((out / "build.log").exists())
        with self.assertRaisesRegex(ValueError, "缺少通过"):
            verify_instance(out, "http://127.0.0.1:1", "test", "doc")

    def _start_sequence_server(self):
        class QueueHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                queue = self.server.payloads
                payload = queue.pop(0) if len(queue) > 1 else queue[0]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), QueueHandler)
        server.payloads = [b"{}"]
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        return server, f"http://127.0.0.1:{server.server_port}/health"

    def test_generalized_assertions_without_document(self):
        build, out = preflight(self.path, "HEAD")
        self.assertEqual(build["status"], "BUILT", build)
        digest = sha256((out / "artifact/app.zip").read_bytes()).hexdigest()
        server, url = self._start_sequence_server()

        spec = {
            "require": [
                {"field": "status", "equals": "ok"},
                {"field": "metrics.latency_ms", "lte": 300},
                {"field": "items", "contains": "order-1"},
            ],
            "degraded_when": [
                {"field": "fallback", "equals": True},
            ],
        }
        healthy = dict(
            environment="staging", version=self.commit, artifact_sha256=digest,
            status="ok", metrics={"latency_ms": 85, "ignored": "secret"},
            items=["order-1", "order-2"], fallback=False, secret_token="do-not-save",
        )

        # Missing both document and assertions -> INCOMPLETE
        missing_cfg, _ = verify_instance(out, url, "staging")
        self.assertEqual(missing_cfg["status"], "INCOMPLETE")
        self.assertIn("--assertions", missing_cfg["detail"])

        # Healthy general web API payload -> PASS
        server.payloads = [json.dumps(healthy).encode()]
        res_pass, folder = verify_instance(out, url, "staging", assertions=spec)
        self.assertEqual(res_pass["status"], "PASS", res_pass)
        self.assertEqual(res_pass["business"], "PASS")
        self.assertEqual(len(res_pass["samples"]), 1)
        self.assertEqual(res_pass["canary"]["passed"], 1)
        obs = read(folder / "observation.json")
        self.assertEqual(obs["metrics"], {"latency_ms": 85})
        self.assertNotIn("secret_token", obs)

        # Degraded via degraded_when -> DEGRADED
        server.payloads = [json.dumps(healthy | {"fallback": True}).encode()]
        res_deg, _ = verify_instance(out, url, "staging", assertions=spec)
        self.assertEqual(res_deg["status"], "DEGRADED", res_deg)
        self.assertEqual(res_deg["business"], "DEGRADED")

        # Missing required nested field -> INCOMPLETE
        no_metrics = dict(healthy)
        no_metrics["metrics"] = {}
        server.payloads = [json.dumps(no_metrics).encode()]
        res_inc, _ = verify_instance(out, url, "staging", assertions=spec)
        self.assertEqual(res_inc["status"], "INCOMPLETE", res_inc)
        self.assertEqual(res_inc["business"], "UNVERIFIED")

    def test_multi_sample_canary_verdicts(self):
        build, out = preflight(self.path, "HEAD")
        self.assertEqual(build["status"], "BUILT", build)
        digest = sha256((out / "artifact/app.zip").read_bytes()).hexdigest()
        server, url = self._start_sequence_server()

        spec = {
            "require": [
                {"field": "status", "equals": "ok"},
                {"field": "metrics.latency_ms", "lte": 250},
            ],
            "degraded_when": [
                {"field": "fallback", "equals": True},
            ],
        }
        ok_payload = json.dumps(dict(
            environment="prod", version=self.commit, artifact_sha256=digest,
            status="ok", metrics={"latency_ms": 40}, fallback=False,
        )).encode()
        degraded_payload = json.dumps(dict(
            environment="prod", version=self.commit, artifact_sha256=digest,
            status="ok", metrics={"latency_ms": 40}, fallback=True,
        )).encode()
        wrong_ver_payload = json.dumps(dict(
            environment="prod", version="deadbeef", artifact_sha256=digest,
            status="ok", metrics={"latency_ms": 40}, fallback=False,
        )).encode()

        # Invalid samples / interval raise ValueError
        for bad_kwargs in ({"samples": 0}, {"samples": True}, {"interval": -0.1}, {"interval": False}):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(ValueError):
                    verify_instance(out, url, "prod", assertions=spec, **bad_kwargs)

        # 1. All pass across 3 samples with interval
        sleeps = []
        server.payloads = [ok_payload, ok_payload, ok_payload]
        res_all, folder_all = verify_instance(
            out, url, "prod", assertions=spec, samples=3, interval=0.5, sleep_fn=sleeps.append,
        )
        self.assertEqual(res_all["status"], "PASS", res_all)
        self.assertEqual(sleeps, [0.5, 0.5])
        self.assertEqual(res_all["canary"]["total"], 3)
        self.assertEqual(res_all["canary"]["passed"], 3)
        self.assertEqual(res_all["canary"]["failed"], 0)
        self.assertEqual(res_all["canary"]["max_consecutive_failures"], 0)
        self.assertEqual(len(res_all["samples"]), 3)
        report_md = (folder_all / "report.md").read_text(encoding="utf8")
        self.assertIn("金丝雀采样明细", report_md)
        self.assertIn("| 1 | PASS |", report_md)

        # 2. Consecutive failures -> DEGRADED
        server.payloads = [ok_payload, degraded_payload, degraded_payload]
        res_consec, _ = verify_instance(out, url, "prod", assertions=spec, samples=3)
        self.assertEqual(res_consec["status"], "DEGRADED", res_consec)
        self.assertEqual(res_consec["business"], "DEGRADED")
        self.assertEqual(res_consec["canary"]["max_consecutive_failures"], 2)
        self.assertEqual(res_consec["canary"]["failed"], 2)

        # 3. Isolated single transient blip -> INCOMPLETE (never falsely PASS)
        server.payloads = [ok_payload, degraded_payload, ok_payload]
        res_blip, _ = verify_instance(out, url, "prod", assertions=spec, samples=3)
        self.assertEqual(res_blip["status"], "INCOMPLETE", res_blip)
        self.assertEqual(res_blip["business"], "UNVERIFIED")
        self.assertEqual(res_blip["canary"]["max_consecutive_failures"], 1)
        self.assertIn("单次瞬态异常", res_blip["detail"])

        # 4. Mid-canary version mismatch -> VERSION_MISMATCH immediately
        server.payloads = [ok_payload, wrong_ver_payload, ok_payload]
        res_mis, _ = verify_instance(out, url, "prod", assertions=spec, samples=3)
        self.assertEqual(res_mis["status"], "VERSION_MISMATCH", res_mis)
        self.assertFalse(res_mis["version_match"])
        self.assertEqual(res_mis["business"], "UNVERIFIED")
        self.assertEqual(len(res_mis["samples"]), 2)
