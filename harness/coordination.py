"""Use local WorkerCoordinator when configured, with a portable DAG fallback."""
from graphlib import TopologicalSorter
import runpy
import sys
from threading import Lock

from .runner import save
from .workflow import now


def load_coordinator(router):
    if not router:
        return None
    path = router.resolve().with_name("worker_coordinator.py")
    sys.path.insert(0, str(path.parent))
    try:
        return runpy.run_path(str(path))
    finally:
        sys.path.pop(0)


def stages(retry, supplement=False, fix_prod=True):
    if retry:
        first = {"fixer": []} if fix_prod else {}
    else:
        first = {"planner": [], "developer": ["planner"], "tester": ["planner"]}
    if supplement:
        first["supplement"] = []
    return {**first, "test": list(first) if retry else ["developer", "tester"],
            "reviewer": ["test"], "edge": ["test"], "retest": ["reviewer", "edge"]}


class Round:
    """Each agent returns data. Only the parent process edits a source snapshot."""
    def __init__(self, root, number, requirement, coordinator, supplement=False, fix_prod=True):
        self.lock = Lock()
        self.path = root / f"{number:02d}-workers.json"
        self.tasks = stages(number > 1, supplement, fix_prod)
        self.order = list(TopologicalSorter(self.tasks).static_order())
        self.backend = None
        self.state = {name: {"status": "PENDING", "depends_on": deps} for name, deps in self.tasks.items()}
        if coordinator:
            # External lease backends target multi-worktree edits; here workers
            # are read-only JSON producers executing against temp snapshots.
            self.backend = coordinator["WorkerCoordinator"](root / f"{number:02d}-coordinator.json",
                                                             require_isolation=False)
            self.backend.init_run(f"{root.name}-{number}", requirement, requires_approval=False)
            roles = {"developer": "dev", "fixer": "dev", "planner": "product",
                     "reviewer": "verifier", "edge": "verifier"}
            self.backend.plan_tasks([
                dict(task_id=role, agent_role=role, role_kind=roles.get(role, "qa"),
                     description=role, depends_on=deps, read_only=True)
                for role, deps in self.tasks.items()
            ])
        save(self.path, self.state)

    def start(self, role):
        with self.lock:
            if self.state[role]["status"] != "PENDING" or any(
                    self.state[d]["status"] != "SUCCEEDED" for d in self.tasks[role]):
                raise ValueError(f"{role} 前置任务未通过或已运行")
            if self.backend:
                self.backend.start_task(role)
            self.state[role].update(status="RUNNING", started=now())
            save(self.path, self.state)

    def finish(self, role, artifact, error=None):
        with self.lock:
            if self.state[role]["status"] != "RUNNING":
                raise ValueError(f"{role} 没有运行")
            if self.backend:
                if error:
                    self.backend.fail_task(role, "worker_failed", error, [artifact])
                else:
                    self.backend.complete_task(role, f"{role} completed", [artifact])
            self.state[role].update(status="FAILED" if error else "SUCCEEDED", ended=now(),
                                    artifact=artifact, error=error)
            save(self.path, self.state)

    def close(self):
        if any(s["status"] != "SUCCEEDED" for s in self.state.values()):
            raise ValueError("仍有未通过的任务")
        if self.backend:
            self.backend.finalize_run("Independent reviews and verified retest completed")

    def stop(self, reason):
        for role, state in self.state.items():
            if state["status"] == "RUNNING":
                self.finish(role, "team.json", reason)
