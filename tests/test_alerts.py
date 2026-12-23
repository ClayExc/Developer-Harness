from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from harness.alerts import deliver, overview, record
from harness.runner import save
from harness.workflow import Workflow


class Alerts(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "task.json"
        self.task = dict(project=".", requirement="private text", include=["check.py"],
                         command=["{python}", "check.py"])
        save(self.path, self.task)
        self.flow = Workflow(self.path)

    def check(self, code):
        (self.root / "check.py").write_text(f"print('private log')\nraise SystemExit({code})\n")
        return next(Workflow(self.path).watch(1, 1))[0]

    def test_long_sequence_and_restart(self):
        save(self.path, self.task | {"alerts": dict(failures=2, recoveries=2, cooldown_seconds=3600)})
        initial = datetime(2026, 1, 1, tzinfo=timezone.utc)
        def tick(i, failure):
            flow = Workflow(self.path)
            result = dict(id=f"{i:05d}", status="COMMAND_FAILED" if failure else "PASS", failure_id=failure,
                          task_id=flow.key, phase="watch", check=dict(status="error" if failure else "pass", duration=1))
            return record(flow, result, initial + timedelta(minutes=i))
        self.assertFalse(tick(0, "first"))
        self.assertEqual(tick(1, "first")[0]["message"], "OPEN COMMAND_FAILED")
        self.assertFalse(tick(1, "first"))
        for i in range(2, 61):
            self.assertFalse(tick(i, "first"))
        self.assertEqual(tick(61, "first")[0]["message"], "REMINDER COMMAND_FAILED")
        self.assertFalse(tick(62, None))
        self.assertFalse(tick(63, "other"))
        self.assertFalse(tick(64, None))
        self.assertEqual(tick(65, None)[0]["message"], "RECOVERED PASS")
        self.assertFalse(tick(66, None))
        state = overview(Workflow(self.path))
        self.assertFalse(state["active"])
        self.assertEqual([e["kind"] for e in state["events"]], ["RECOVERED", "REMINDER", "OPEN"])
        self.assertFalse(overview(self.flow)["events"])

    def test_different_errors_and_recovery(self):
        self.check(1)
        self.check(1)
        self.check(2)
        view = overview(self.flow)
        self.assertEqual(sorted(row["occurrences"] for row in view["active"]), [1, 2])
        self.assertEqual(len(view["events"]), 2)
        self.check(0)
        self.check(0)
        self.assertFalse(overview(self.flow)["active"])
        self.assertEqual(len(overview(self.flow)["events"]), 4)

    def test_retry_in_order_on_loopback(self):
        received = []
        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.headers["Idempotency-Key"],
                                 json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                self.send_response(503 if len(received) == 1 else 204)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}/alerts"
        with patch("harness.alerts.os.environ", {"HARNESS_WEBHOOK_URL": url}):
            # No subprocess inside this mock. Use stored records to simulate two checks.
            for i, state in enumerate(["COMMAND_FAILED", "PASS"]):
                record(self.flow, dict(id=str(i), phase="watch", task_id=self.flow.key,
                                       failure_id="fault" if i == 0 else None, status=state,
                                       detail="private log", check=dict(status="pass" if i else "error", duration=1)))
            self.assertFalse(received)
            with self.assertRaisesRegex(ValueError, "503"):
                deliver(self.flow)
            self.assertEqual(overview(self.flow)["events"][-1]["state"], "FAILED")
            self.assertEqual(deliver(self.flow), 2)
            self.assertEqual(deliver(self.flow), 0)
        self.assertEqual(received[0][0], received[1][0])
        self.assertNotIn("private", json.dumps(received))
        self.assertEqual([body["result"] for _, body in received], ["error", "error", "pass"])
        self.assertEqual([body["event_type"] for _, body in received], ["harness.check.result"] * 3)
        self.assertEqual([e["attempts"] for e in overview(self.flow)["events"]], [1, 2])

    def test_invalid_settings(self):
        for config in ({"failures": True}, {"recoveries": 0}, {"cooldown_seconds": -1}, {"url": "bad"}):
            save(self.path, self.task | {"alerts": config})
            with self.assertRaises(ValueError):
                Workflow(self.path)
