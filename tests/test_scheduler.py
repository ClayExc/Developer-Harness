from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest

from harness.runner import read, save
from harness.scheduler import SchedulerManager, exclusive


@unittest.skipUnless(find_spec("apscheduler"), "install developer-harness[schedule]")
class ScheduledChecks(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.config = self.root / "schedule.json"
        self.checks = []
        for name, code in [("a", "print('ok')"), ("b", "raise SystemExit(4)")]:
            (self.root / f"{name}.py").write_text(code, encoding="utf8")
            save(self.root / f"{name}.json", dict(project=".", requirement=name, include=[name+".py"],
                                                  command=["{python}", name+".py"]))
            self.checks.append(dict(task=name+".json", name=name, cron="0 8 * * *", timezone="Asia/Shanghai"))
        save(self.config, dict(checks=self.checks))
        self.manager = SchedulerManager(self.config)

    def test_preview_once_and_error_isolation(self):
        self.assertIn("08:00:00+08:00", self.manager.preview()["a"])
        self.assertEqual(self.manager.run(once=True), 1)
        events = [read(f) for f in (self.manager.base / "events").glob("*.json")]
        self.assertEqual({e["status"] for e in events}, {"PASS", "COMMAND_FAILED"})
        for event in events:
            self.assertTrue(Path(event["report"]).is_file())
        self.checks[1]["enabled"] = False
        save(self.config, dict(checks=self.checks))
        self.assertEqual(self.manager.run(once=True), 0)

    def test_real_trigger_update_disable(self):
        from apscheduler.events import EVENT_JOB_EXECUTED
        finished = Event()
        scheduler = self.manager.scheduler
        scheduler.add_listener(lambda event: finished.set() if event.retval else None, EVENT_JOB_EXECUTED)
        self.manager.reconcile(self.manager.load())
        scheduler.start()
        try:
            scheduler.modify_job("a", next_run_time=datetime.now(timezone.utc))
            self.assertTrue(finished.wait(10))
            self.checks[0]["cron"] = "15 10 * * *"
            self.checks[1]["enabled"] = False
            save(self.config, dict(checks=self.checks))
            self.manager.reconcile(self.manager.load())
            self.assertIsNone(scheduler.get_job("b"))
            self.assertEqual(scheduler.get_job("a").next_run_time.minute, 15)
            self.assertTrue(scheduler.get_job("a").coalesce)
            self.assertEqual(scheduler.get_job("a").max_instances, 1)
        finally:
            scheduler.shutdown(wait=True)

    def test_lock_and_repair_opt_in(self):
        with exclusive(self.manager.base / "scheduler.lock"):
            with self.assertRaisesRegex(ValueError, "已有进程"):
                self.manager.run(once=True)
        self.checks[0]["auto_repair"] = True
        save(self.config, dict(checks=self.checks))
        with self.assertRaisesRegex(ValueError, "allow-repair"):
            self.manager.load()

    def test_invalid_schedule_and_duplicates(self):
        for change in (dict(cron="bad"), dict(timezone="unknown-zone"), dict(task="b.json"), dict(name="b")):
            save(self.config, dict(checks=[self.checks[0] | change, self.checks[1]]))
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.manager.load()
