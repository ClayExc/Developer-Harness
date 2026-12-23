# HolmesGPT (Apache-2.0). Modified by ClayExc for Developer Harness.
"""Persistent incident tracking and ordered webhook delivery."""
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import sqlite3
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener, Request

from .release import NoRedirect


def policy(task):
    settings = task.get("alerts", {})
    if not isinstance(settings, dict):
        raise ValueError("alerts 必须是对象")
    defaults = {"failures": 1, "recoveries": 1, "cooldown_seconds": 3600}
    if settings.keys() - defaults.keys():
        raise ValueError("未知告警设置")
    options = defaults | settings
    for key, value in options.items():
        if type(value) is not int or value < (0 if key == "cooldown_seconds" else 1):
            raise ValueError(f"无效告警设置 {key}")
    return options


@contextmanager
def database(base):
    base.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(base / "alerts.sqlite3", timeout=20)
    db.row_factory = sqlite3.Row
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS issues(
              id TEXT PRIMARY KEY, task TEXT, failure TEXT, status TEXT, first_run TEXT,
              last_run TEXT, occurrences INTEGER, streak INTEGER, passes INTEGER,
              last_alert TEXT, resolved_run TEXT);
            CREATE INDEX IF NOT EXISTS active ON issues(task, resolved_run, failure);
            CREATE TABLE IF NOT EXISTS runs(task TEXT PRIMARY KEY, latest TEXT);
            CREATE TABLE IF NOT EXISTS events(
              id INTEGER PRIMARY KEY, issue TEXT, run TEXT, kind TEXT, payload TEXT,
              state TEXT, attempts INTEGER DEFAULT 0, error TEXT, destination TEXT);
        """)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def in_cooldown(last_trigger, seconds, now):
    if seconds <= 0 or not last_trigger:
        return False
    last = datetime.fromisoformat(last_trigger)
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (now - last).total_seconds() < seconds


def payload(flow, result, issue, kind, now):
    # Keep v1 webhook payload keys. Never forward logs, environment values or paths.
    return {
        "schema_version": 1,
        "event_type": "harness.check.result",
        "timestamp": now.isoformat(),
        "issue_id": issue,
        "check_name": flow.path.stem,
        "namespace": flow.task.get("environment", "local"),
        "result": result["check"]["status"],
        "message": f"{kind} {result['status']}",
        "rationale": result["status"],
        "model_used": None,
        "duration_seconds": result["check"]["duration"],
        "status_url": None,
        "error": result["check"].get("error"),
    }


def record(flow, result, now=None):
    cfg = policy(flow.task)
    now = now or datetime.now(timezone.utc)
    stamp = result["id"]
    if result["phase"] != "watch" or flow.key != result["task_id"]:
        raise ValueError("巡检记录和任务配置不一致")
    emitted = []
    with database(flow.base) as db:
        prior = db.execute("SELECT latest FROM runs WHERE task=?", (flow.key,)).fetchone()
        if prior and prior["latest"] >= stamp:
            return []
        db.execute("INSERT OR REPLACE INTO runs VALUES (?,?)", (flow.key, stamp))
        rows = db.execute("SELECT * FROM issues WHERE task=? AND resolved_run IS NULL",
                          (flow.key,)).fetchall()
        failure = result.get("failure_id")
        if failure and not any(item["failure"] == failure for item in rows):
            rows.append(dict(id=stamp, task=flow.key, failure=failure, status=result["status"],
                             first_run=stamp, last_run=stamp, occurrences=0, streak=0,
                             passes=0, last_alert=None, resolved_run=None))
        for row in rows:
            item = dict(row)
            kind = None
            if result["status"] == "PASS":
                item["streak"] = 0
                item["passes"] += 1
                if not item["last_alert"] or item["passes"] >= cfg["recoveries"]:
                    item["resolved_run"] = stamp
                    if item["last_alert"]:
                        kind = "RECOVERED"
            elif item["failure"] == failure:
                item["last_run"] = stamp
                item["occurrences"] += 1
                item["streak"] += 1
                item["passes"] = 0
                if item["streak"] >= cfg["failures"] and not in_cooldown(
                        item["last_alert"], cfg["cooldown_seconds"], now):
                    kind = "REMINDER" if item["last_alert"] else "OPEN"
            else:
                item.update(streak=0, passes=0)
            if kind:
                body = payload(flow, result, item["id"], kind, now)
                db.execute("INSERT INTO events(issue,run,kind,payload,state) VALUES (?,?,?,?,'LOCAL')",
                           (item["id"], stamp, kind, json.dumps(body, ensure_ascii=False)))
                emitted.append(body)
                item["last_alert"] = now.isoformat()
            db.execute("""INSERT OR REPLACE INTO issues VALUES
                (:id,:task,:failure,:status,:first_run,:last_run,:occurrences,:streak,
                 :passes,:last_alert,:resolved_run)""", item)
    return emitted


def overview(flow, limit=20):
    with database(flow.base) as db:
        active = db.execute("""SELECT * FROM issues WHERE task=? AND resolved_run IS NULL
                              ORDER BY last_run DESC""", (flow.key,))
        events = db.execute("""SELECT e.id,e.issue,e.kind,e.run,e.state,e.attempts,e.error
                               FROM events e JOIN issues i ON i.id=e.issue WHERE i.task=?
                               ORDER BY e.id DESC LIMIT ?""", (flow.key, min(limit, 2**63 - 1)))
        return {"active": [dict(row) for row in active], "events": [dict(row) for row in events]}


def deliver(flow, limit=20):
    """Explicit opt-in. At-least-once delivery with stable retry IDs, in order."""
    url = os.environ.get("HARNESS_WEBHOOK_URL", "")
    parts = urlsplit(url)
    if (not parts.hostname or parts.username is not None or parts.password is not None
            or parts.fragment or (parts.scheme != "https" and not (
                parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"}))):
        raise ValueError("请用 HARNESS_WEBHOOK_URL 设置 HTTPS 地址或本机 HTTP 地址")
    destination = sha256(url.encode()).hexdigest()
    sent = 0
    for _ in range(limit):
        with database(flow.base) as db:
            row = db.execute("""SELECT e.* FROM events e JOIN issues i ON e.issue=i.id
                                WHERE i.task=? AND e.state!='SENT' ORDER BY e.id LIMIT 1""",
                             (flow.key,)).fetchone()
            if not row:
                break
            if row["destination"] and row["destination"] != destination:
                raise ValueError("重试目标与首次投递地址不一致")
            event_id = sha256(row["payload"].encode()).hexdigest()
            request = Request(url, data=row["payload"].encode("utf8"),
                              headers={"Content-Type": "application/json", "Idempotency-Key": event_id})
            error = None
            try:
                with build_opener(NoRedirect).open(request, timeout=10) as response:
                    if not 200 <= response.status < 300:
                        error = f"HTTP {response.status}"
            except HTTPError as exc:
                error = f"HTTP {exc.code}"
                exc.close()
            except OSError as exc:
                error = type(exc).__name__
            db.execute("""UPDATE events SET attempts=attempts+1, state=?,error=?,destination=?
                          WHERE id=?""", ("FAILED" if error else "SENT", error, destination, row["id"]))
        if error:
            raise ValueError(f"告警投递失败 {error}，待重试")
        sent += 1
    return sent
