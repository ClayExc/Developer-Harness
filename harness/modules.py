"""Plan a bounded dependency graph of production edits and integrate by dependency."""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from graphlib import TopologicalSorter
from hashlib import sha256
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from .recovery import RecoveryStop, format_blocked_message, inspect_worker_reply
from .runner import fingerprint, read, save
from .source import relative
from .workflow import now


# Keys are module IDs. The single project scope needs no epic reference mapping.
def longest_remaining_chain(tasks):
    remaining = {k: t for k, t in tasks.items() if t["status"] != "SUCCEEDED"}
    memo = {}

    def chain(k):
        if k in memo:
            return memo[k]
        best = []
        for dep in remaining[k]["depends_on"]:
            if dep in remaining:
                c = chain(dep)
                if len(c) > len(best):
                    best = c
        memo[k] = best + [k]
        return memo[k]

    return max((chain(k) for k in remaining), key=len, default=[])


def parse_modules(plan, task, manifest, coordinator=None):
    rows = plan.get("modules", [])
    if not isinstance(rows, list) or len(rows) > 12:
        raise ValueError("modules 应为最多 12 个模块的列表")
    tasks = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("模块格式无效")
        key = row.get("id")
        if not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", key) or key in tasks:
            raise ValueError(f"模块编号无效或重复 {key}")
        desc = row.get("description")
        if not isinstance(desc, str) or not desc.strip():
            raise ValueError(f"模块 {key} 缺少任务描述")
        for field in ("depends_on", "writes", "reads"):
            items = row.get(field, [])
            if (not isinstance(items, list) or not all(isinstance(i, str) and i for i in items)
                    or len(items) != len(set(items))):
                raise ValueError(f"模块 {key} 的 {field} 无效")
        writes = row.get("writes", [])
        if not writes or any(relative(p).as_posix() != p or any(ch in p for ch in "*?[]:\\")
                             or any(part.startswith(".") for part in Path(p).parts) for p in writes):
            raise ValueError(f"模块 {key} 必须指定具体的写入文件")
        tasks[key] = dict(task_id=key, description=desc, depends_on=row.get("depends_on", []),
                          file_scope=writes, reads=row.get("reads", []), status="PENDING")
    if not tasks:
        return {}
    deps = {k: v["depends_on"] for k, v in tasks.items()}
    if any(set(d) - tasks.keys() for d in deps.values()):
        raise ValueError("模块引用了未知依赖")
    order = list(TopologicalSorter(deps).static_order())
    if coordinator:
        coordinator["validate_dag"](list(tasks.values()))
        conflicts = coordinator["detect_concurrent_file_conflicts"](tasks)
        if conflicts:
            raise ValueError(f"并行模块写入冲突 {conflicts[0]['path_a']}")
    # Validate new files using the same glob semantics as prepare(), without
    # creating anything in the user's tree.
    paths = {p for t in tasks.values() for p in t["file_scope"]}
    folded = {p.casefold() for p in paths}
    if len(folded) != len(paths):
        raise ValueError("模块路径大小写冲突")
    with TemporaryDirectory() as tmp:
        base = Path(tmp)
        for p in paths:
            (base / p).parent.mkdir(exist_ok=True, parents=True)
            (base / p).touch()
        selected = {p.relative_to(base).as_posix() for pat in task["include"]
                    for p in base.glob(relative(pat).as_posix()) if p.is_file()}
        if not paths <= selected:
            raise ValueError(f"模块路径超出 include {sorted(paths - selected)}")
    for index, key in enumerate(order):
        item = tasks[key]
        ancestors = set(deps[key])
        for dep in deps[key]:
            ancestors.update(tasks[dep]["ancestors"])
        item["ancestors"] = sorted(ancestors)
        available = set(manifest)
        for name in ancestors:
            available.update(tasks[name]["file_scope"])
        if not set(item["reads"]) <= available:
            raise ValueError(f"模块 {key} 读取文件不存在或缺少前置依赖")
        observed = {p.casefold() for p in item["file_scope"] + item["reads"]}
        for other in set(order[:index]) - ancestors:
            # Any concurrent write/read or write/write overlap needs ordering.
            prev = tasks[other]
            touched = {p.casefold() for p in prev["file_scope"]}
            reads = {p.casefold() for p in prev["reads"]}
            if observed & touched or reads & {p.casefold() for p in item["file_scope"]}:
                raise ValueError(f"并行模块读写冲突 {other} / {key}")
    return tasks


class Board:
    def __init__(self, root, tasks, resume=None, *, snapshot_dir=None):
        self.root = root
        self.tasks = tasks
        self.old = resume
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir is not None else None
        self.previous = read(resume / "modules.json")["tasks"] if resume and (resume / "modules.json").exists() else {}
        self.chain = longest_remaining_chain(tasks)
        self.persist()

    def persist(self):
        save(self.root / "modules.json", dict(tasks=self.tasks, critical_path=self.chain,
                                               remaining=longest_remaining_chain(self.tasks)))

    def _supplement_still_valid(self, previous: dict) -> bool:
        sup_files = previous.get("supplement_files")
        if not sup_files:
            return True
        if not isinstance(sup_files, dict) or self.snapshot_dir is None:
            return False
        for rel, expected in sup_files.items():
            p = self.snapshot_dir / relative(rel)
            if not p.is_file() or p.is_symlink():
                return False
            if sha256(p.read_bytes()).hexdigest() != expected:
                return False
        return True

    def invoke(self, key, provider, prompt):
        previous = self.previous.get(key, {})
        digest = fingerprint([provider.name, getattr(provider, "model", None), prompt])
        artifact = f"module-{key}.json"
        if (previous.get("status") == "SUCCEEDED"
                and (previous.get("base_input") == digest or previous.get("input") == digest)
                and self._supplement_still_valid(previous)
                and (self.old / artifact).is_file()):
            data = read(self.old / artifact)
            if fingerprint(data) == previous.get("output"):
                try:
                    if inspect_worker_reply("developer", data, require_edit_body=False)["kind"] == "ok":
                        return data, previous.get("input", digest), digest, previous.get("supplement_files") or {}, True
                except RecoveryStop:
                    pass
        try:
            data = provider("developer", prompt)
            inspect_worker_reply("developer", data, require_edit_body=False)
        except (json.JSONDecodeError, RecoveryStop) as exc:
            if isinstance(exc, RecoveryStop) and exc.kind != "format_error":
                raise
            retry_prompt = (
                prompt
                + f"\nPrevious output failed contract validation ({exc}). "
                "Return a single valid JSON object with edits or a valid status='blocked' object."
            )
            data = provider("developer", retry_prompt)
        return data, digest, digest, {}, False

    def execute(self, provider, prompt_for, apply, *, supplement_for=None):
        graph = TopologicalSorter({k: v["depends_on"] for k, v in self.tasks.items()})
        graph.prepare()
        merged = []
        jobs = {}
        failures = []
        ready = []
        with ThreadPoolExecutor(max_workers=4) as pool:
            while graph.is_active():
                ready.extend(sorted(graph.get_ready()))
                while ready and len(jobs) < 4:
                    key = ready.pop(0)
                    row = self.tasks[key]
                    try:
                        prompt = prompt_for(row)
                    except Exception as exc:
                        row.update(status="FAILED", error=str(exc), ended=now())
                        failures.append(exc)
                        continue
                    row.update(status="RUNNING", started=now())
                    print(f"[01] developer/{key}", flush=True)
                    jobs[pool.submit(self.invoke, key, provider, prompt)] = key
                self.persist()
                if not jobs:
                    break
                done, _ = wait(jobs, return_when=FIRST_COMPLETED)
                for job in sorted(done, key=jobs.get):
                    key = jobs.pop(job)
                    row = self.tasks[key]
                    try:
                        data, final_digest, base_digest, sup_hashes, reused = job.result()
                        outcome = inspect_worker_reply("developer", data, require_edit_body=False)
                        if outcome["kind"] == "blocked":
                            if outcome["reason"] == "missing_context" and supplement_for is not None:
                                sup_res = supplement_for(row, outcome)
                                if isinstance(sup_res, tuple):
                                    sup_prompt, sup_hashes = sup_res
                                else:
                                    sup_prompt, sup_hashes = sup_res, {}
                                final_digest = fingerprint([provider.name, getattr(provider, "model", None), sup_prompt])
                                data = provider("developer", sup_prompt)
                                outcome2 = inspect_worker_reply("developer", data, require_edit_body=False)
                                if outcome2["kind"] == "blocked":
                                    raise RecoveryStop(
                                        format_blocked_message(f"developer/{key}", outcome2),
                                        kind=outcome2["reason"],
                                        stage=f"developer/{key}",
                                        affected_requirements=outcome2["affected_requirements"],
                                        requests=outcome2["requests"],
                                        evidence=outcome2["evidence"],
                                    )
                            else:
                                raise RecoveryStop(
                                    format_blocked_message(f"developer/{key}", outcome),
                                    kind=outcome["reason"],
                                    stage=f"developer/{key}",
                                    affected_requirements=outcome["affected_requirements"],
                                    requests=outcome["requests"],
                                    evidence=outcome["evidence"],
                                )
                        edits = data.get("edits") if isinstance(data, dict) else None
                        if (not isinstance(edits, list) or not edits or any(
                                not isinstance(e, dict) or e.get("path") not in row["file_scope"] for e in edits)):
                            raise RecoveryStop(
                                f"模块 {key} 未返回有效改动或写入超出范围",
                                kind="scope_violation",
                                stage=f"developer/{key}",
                            )
                        changed = apply(edits)
                        save(self.root / f"module-{key}.json", data)
                        row.update(status="SUCCEEDED", input=final_digest, base_input=base_digest,
                                   output=fingerprint(data), reused=reused, changed=changed)
                        if sup_hashes:
                            row["supplement_files"] = sup_hashes
                        graph.done(key)
                        merged.extend(edits)
                    except Exception as exc:
                        row.update(status="FAILED", error=str(exc))
                        failures.append(exc)
                    row.update(ended=now())
                    self.persist()
        if failures:
            for item in self.tasks.values():
                if item["status"] == "PENDING":
                    item.update(status="BLOCKED")
            self.persist()
            raise failures[0]
        return {"edits": merged}
