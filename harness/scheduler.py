# HolmesGPT (Apache-2.0). Modified by ClayExc for Developer Harness.
"""Schedule project checks and reload changes from a local registry."""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from threading import Event
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .runner import fingerprint, read, save
from .workflow import Workflow, now


@contextmanager
def exclusive(file):
    """OS releases the lock on exit, including after process interruption."""
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise ValueError(f"已有进程在执行 {file.parent}") from exc
        yield


class SchedulerManager:
    def __init__(self, path, *, allow_repair=False, allow_notify=False):
        try:
            from apscheduler.jobstores.memory import MemoryJobStore
            from apscheduler.schedulers.background import BackgroundScheduler
            from apscheduler.triggers.cron import CronTrigger
        except ImportError:
            raise ValueError("请先安装调度扩展 python -m pip install 'developer-harness[schedule]'") from None
        self.registry = path.resolve()
        self.base = self.registry.parent / ".harness" / self.registry.name
        self.allow_repair = allow_repair
        self.allow_notify = allow_notify
        self.cron = CronTrigger
        self.scheduler = BackgroundScheduler(
            timezone=timezone.utc,
            jobstores={"default": MemoryJobStore()},
            job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 300},
        )
        self.job_registry = {}

    def load(self):
        data = read(self.registry)
        if not isinstance(data, dict) or not isinstance(data.get("checks"), list):
            raise ValueError("调度配置缺少 checks 数组")
        jobs = {}
        seen = set()
        for item in data["checks"]:
            if not isinstance(item, dict) or type(item.get("enabled", True)) is not bool:
                raise ValueError("调度任务格式错误")
            if not item.get("enabled", True):
                continue
            name, task = item.get("name"), item.get("task")
            if not isinstance(name, str) or not name.strip() or name in jobs or not isinstance(task, str):
                raise ValueError("检查名称重复或项目路径缺失")
            path = (self.registry.parent / task).resolve()
            if path in seen:
                raise ValueError("同一个任务不能注册两次")
            seen.add(path)
            flow = Workflow(path)
            try:
                zone = ZoneInfo(item.get("timezone", "UTC"))
                trigger = self.cron.from_crontab(item["cron"], timezone=zone)
            except (KeyError, ValueError, AttributeError, TypeError, ZoneInfoNotFoundError) as exc:
                raise ValueError(f"{name} 的 cron 或时区无效 {exc}") from exc
            if type(item.get("auto_repair", False)) is not bool:
                raise ValueError("auto_repair 必须为布尔值")
            if item.get("provider", "codex") not in {"codex", "deepseek"}:
                raise ValueError("模型提供商无效")
            if item.get("auto_repair") and not self.allow_repair:
                raise ValueError(f"{name} 配置了写入修复，启动时须显式指定 --allow-repair")
            if type(item.get("notify", False)) is not bool:
                raise ValueError("notify 必须为布尔值")
            if item.get("notify") and not self.allow_notify:
                raise ValueError(f"{name} 配置了外部告警，启动时须显式指定 --allow-notify")
            jobs[name] = (flow, trigger, item)
        return jobs

    def execute(self, name, flow, spec):
        started = now()
        try:
            with exclusive(flow.base / "watch.lock"):
                result, out = next(flow.watch(1, 1))
                if spec.get("auto_repair") and result["status"] == "COMMAND_FAILED" and result["occurrences"] == 1:
                    from .monitor import repair_incident
                    from .providers import Provider
                    result, out = repair_incident(flow, out, Provider(spec.get("provider", "codex")))
                record = dict(status=result["status"], detail=result["detail"], report=str(out / "report.md"))
        except Exception as exc:
            record = dict(status="INCOMPLETE", detail=str(exc))
        if self.allow_notify and spec.get("notify") and "report" in record:
            from .alerts import deliver
            try:
                record["notifications_sent"] = deliver(flow)
            except (ValueError, OSError) as exc:
                record["notification_error"] = str(exc)
        record.update(name=name, started=started, ended=now(), task=str(flow.path))
        directory = self.base / "events"
        directory.mkdir(parents=True, exist_ok=True)
        event = directory / (fingerprint(record) + ".json")
        save(event, record)
        print(json.dumps(record, ensure_ascii=False), flush=True)
        return record["status"] == "PASS" and "notification_error" not in record

    def reconcile(self, jobs):
        for key in self.job_registry.keys() - jobs.keys():
            self.scheduler.remove_job(key)
            del self.job_registry[key]
        for name, (flow, trigger, item) in jobs.items():
            identity = fingerprint([item, flow.key])
            if self.job_registry.get(name) == identity:
                continue
            self.scheduler.add_job(self.execute, trigger=trigger, args=(name, flow, item),
                                   id=name, replace_existing=True, name=name)
            self.job_registry[name] = identity

    def run(self, once=False, stop=None, refresh=5):
        stop = stop or Event()
        with exclusive(self.base / "scheduler.lock"):
            jobs = self.load()
            if once:
                if not jobs:
                    raise ValueError("没有启用的检查")
                results = [self.execute(k, flow, item) for k, (flow, _, item) in jobs.items()]
                return int(not all(results))
            self.reconcile(jobs)
            self.scheduler.start()
            try:
                print(f"已注册 {len(jobs)} 项巡检，Ctrl+C 停止", flush=True)
                while not stop.wait(refresh):
                    try:
                        self.reconcile(self.load())
                    except (ValueError, OSError) as exc:
                        # Do not continue dispatching stale commands during invalid edits.
                        self.reconcile({})
                        print(f"暂停派发，等待有效配置 {exc}", flush=True)
            except KeyboardInterrupt:
                pass
            finally:
                self.scheduler.shutdown(wait=True)
        return 0

    def preview(self):
        timestamp = datetime.now(timezone.utc)
        return {name: str(trigger.get_next_fire_time(None, timestamp))
                for name, (_, trigger, _) in self.load().items()}
