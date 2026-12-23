# HolmesGPT (Apache-2.0). Modified by ClayExc for Developer Harness.
"""Per-job provider metering. Shared across parallel calls and repair rounds."""
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import math
from threading import Lock
from time import monotonic, sleep

from .runner import read, save


class CapacityError(ValueError):
    def __init__(self, message, wait=None):
        self.wait = wait
        super().__init__(message)


def retry_after(headers):
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    for key, divisor in (("retry-after-ms", 1000), ("retry-after", 1)):
        if key not in headers:
            continue
        try:
            seconds = float(headers[key]) / divisor
        except ValueError:
            if key == "retry-after-ms":
                continue
            try:
                when = parsedate_to_datetime(headers[key])
                seconds = (when - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(seconds):
            return max(0, seconds)
    return None


def capacity(status, message, headers=None):
    if any(s in message.lower() for s in ("account limit has been reached", "insufficient_quota",
                                          "usage_limit_reached", "insufficient balance")):
        raise ValueError("模型账户额度不足")
    if status in {429, 502, 503, 504, 529}:
        raise CapacityError(f"模型暂不可用 HTTP {status}", retry_after(headers))


_current = ContextVar("usage", default=None)
_timeout = ContextVar("timeout", default=None)


def timeout(requested):
    return min(requested, _timeout.get() or requested)


def record_tokens(data):
    bucket = _current.get()
    if bucket is None or not isinstance(data, dict):
        return
    incoming = data.get("input_tokens", data.get("prompt_tokens"))
    outgoing = data.get("output_tokens", data.get("completion_tokens"))
    cached = data.get("cached_input_tokens", data.get("prompt_cache_hit_tokens", 0))
    if not all(type(n) is int and n >= 0 for n in (incoming, outgoing, cached)) or cached > incoming:
        return
    for key, n in (("uncached_input", incoming - cached), ("cached_input", cached), ("output_tokens", outgoing)):
        bucket[key] = bucket.get(key, 0) + n


@dataclass
class Limits:
    calls: int | None = None
    tokens: int | None = None
    seconds: int | None = None
    wait: int = 0


class Budget:
    def __init__(self, root, limits, fallback=None, resume=None):
        self.path = root / "usage.json"
        self.lock = Lock()
        self.start = monotonic()
        self.fallback = fallback
        self.limits = limits
        self.entries = []
        self.wait = 0
        self.tokens = 0
        self.unknown = 0
        self.prior = {}
        if resume and (resume / "usage.json").exists():
            data = read(resume / "usage.json")
            self.prior = data["cumulative"]
            for key in ("calls", "tokens"):
                if getattr(limits, key) is None:
                    setattr(limits, key, data["limits"].get(key))
        self.persist()

    def persist(self):
        totals = {"calls": len(self.entries), "tokens": self.tokens, "unknown": self.unknown}
        cumulative = {k: n + self.prior.get(k, 0) for k, n in totals.items()}
        state = dict(limits=vars(self.limits), totals=totals, cumulative=cumulative,
                     wait_seconds=self.wait, attempts=self.entries)
        temp = self.path.with_suffix(".tmp")
        save(temp, state)
        temp.replace(self.path)

    def reserve(self, role, provider, tag):
        with self.lock:
            if self.limits.calls and self.prior.get("calls", 0) + len(self.entries) >= self.limits.calls:
                raise ValueError("模型调用预算已用完")
            if self.limits.tokens and self.prior.get("tokens", 0) + self.tokens >= self.limits.tokens:
                raise ValueError("已达到 Token 停止阈值")
            remaining = None
            if self.limits.seconds:
                remaining = self.limits.seconds - (monotonic() - self.start)
                if remaining <= 0:
                    raise ValueError("模型调用时间预算已用完")
            row = dict(role=role, round=tag, provider=provider.name, model=getattr(provider, "model", None),
                       status="running", started=datetime.now(timezone.utc).isoformat())
            self.entries.append(row)
            self.persist()
            return row, remaining

    def invoke(self, role, prompt, provider, stage):
        selected = provider
        retried = False
        while True:
            tag = stage.path.name.split("-")[0]
            row, remaining = self.reserve(role, selected, tag)
            usage = {}
            token = _current.set(usage)
            timer = _timeout.set(remaining)
            started = monotonic()
            transient = None
            try:
                reply = selected(role, prompt)
            except CapacityError as exc:
                transient = exc
                status = "capacity"
            except BaseException as exc:
                status = type(exc).__name__
                raise
            else:
                status = "ok"
            finally:
                _timeout.reset(timer)
                _current.reset(token)
                with self.lock:
                    row.update(status=status, elapsed=round(monotonic() - started, 3), usage=usage or None)
                    self.tokens += sum(usage.values())
                    self.unknown += int(not usage)
                    self.persist()
                if usage and stage.backend:
                    with stage.lock:
                        stage.backend.record_token_usage(role, model_name=row["model"] or selected.name,
                                                         data_source=selected.name, **usage)
            if not transient:
                if self.limits.tokens and not usage:
                    raise ValueError("模型未返回用量，无法按 Token 阈值继续")
                return reply
            delay = max(1, transient.wait if transient.wait is not None else 2)
            with self.lock:
                can_wait = (not retried and self.wait + delay <= self.limits.wait and
                            (not self.limits.seconds or monotonic() - self.start + delay < self.limits.seconds))
                if can_wait:
                    self.wait += delay
                    self.persist()
            if can_wait:
                retried = True
                sleep(delay)
            elif self.fallback and selected is provider and self.fallback.name != provider.name:
                selected = self.fallback
            else:
                raise transient


class Metered:
    def __init__(self, provider, budget, stage):
        self.provider = provider
        self.name = provider.name
        self.model = getattr(provider, "model", None)
        self.budget = budget
        self.stage = stage

    def __call__(self, role, prompt):
        return self.budget.invoke(role, prompt, self.provider, self.stage())
