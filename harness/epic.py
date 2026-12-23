"""Dependency-ordered ticket-tree workflow for multi-story acceptance."""
import json
from pathlib import Path
from types import SimpleNamespace

from .agents import Team, job_dir
from .audit import audit
from .budget import Budget, Limits
from .runner import fingerprint, read, run, save
from .scheduler import exclusive
from .tickets import dispatch as tickets
from .workflow import snapshot


def validate(stories):
    if not isinstance(stories, list) or not 1 <= len(stories) <= 12:
        raise ValueError("规划应包含 1 至 12 张任务卡")
    titles = set()
    for n, item in enumerate(stories, 1):
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k].strip()
                                                 for k in ("title", "description", "verify")):
            raise ValueError(f"任务 {n} 缺少标题、描述或验收条件")
        title = item["title"].strip().casefold()
        if title in titles or len(title) > 80 or "\n" in title or "\r" in title:
            raise ValueError(f"任务 {n} 的标题重复、过长或跨行")
        titles.add(title)
        deps = item.get("after", [])
        if not isinstance(deps, list) or not all(type(i) is int and 1 <= i < n for i in deps):
            raise ValueError(f"任务 {n} 的 after 只能引用较早任务编号")


def create_tree(root, task, stories):
    validate(stories)
    folder = root / "epic-work"
    (folder / "tickets").mkdir(parents=True)
    spec = ["---", "type: epic", 'title: "Developer Harness"', "---", "# Requirements", "",
            "## Requirements", ""]
    for n, story in enumerate(stories, 1):
        spec.append(f"- R{n}: " + " ".join(story["verify"].split()))
    (folder / "epic-work.md").write_text("\n".join(spec) + "\n", encoding="utf8")
    save(root / "task.json", task)
    for n, story in enumerate(stories, 1):
        entry = {k: story[k] for k in ("title", "description", "verify")}
        entry.update(type="story", covers=[f"R{n}"], after=story.get("after", []))
        tickets(root, "add", entry=entry)
        tickets(root, "pull", str(n))
    trace = tickets(root, "trace")
    if not trace["clean"] or set(trace["declared_ids"]) != {f"R{n}" for n in range(1, len(stories)+1)}:
        raise ValueError("需求覆盖检查失败")
    save(root / "trace.json", trace)
    save(root / "lint.json", tickets(root, "lint"))
    return fingerprint([task, stories])


def report(root, state):
    lines = ["# " + state["requirement"], "", f"**{state['status']}**", "",
             "[需求追踪](trace.json) · [规格检查](lint.json) · [任务树](epic-work/tickets/tickets.toml)",
             "", "| 需求 | 开发任务 | 依赖 | 验收记录 |", "|---|---|---|---|"]
    for n, story in enumerate(state["stories"], 1):
        job = state["jobs"].get(str(n))
        status = job["status"] if job else "等待"
        link = f"[{status}]({Path(job['path']).relative_to(root).as_posix()}/summary.md)" if job else status
        lines.append(f"| R{n} | {story['title']} | {story.get('after', []) or '—'} | {link} |")
    if state.get("error"):
        lines.extend(["", state["error"]])
    if state.get("final"):
        lines.extend(["", f"[整体回归](.harness/task.json/{state['final']}/report.md)"])
    (root / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf8")
    save(root / "epic.json", state)


def execute(root, provider, reviewer, *, task=None, limits=None, fallback=None, retries=2,
            router=None, plan_only=False):
    root.mkdir(parents=True, exist_ok=True)
    limits = limits or Limits()
    with exclusive(root / "epic.lock"):
        if task is not None:
            if (root / "epic.json").exists():
                raise ValueError("已有任务树，不能覆盖")
            initial, missing = snapshot(task, Path(task["project"]))
            if missing:
                raise ValueError(missing)
            budget = Budget(root, limits, fallback)
            stage = SimpleNamespace(path=root / "00-workers.json", backend=None)
            plan = budget.invoke("product-owner",
                "Split the request into the smallest independently testable stories, in dependency order. "
                "Each story must deliver working code plus new regression tests. Do not split coding from testing. "
                'Return JSON {"stories":[{"title":"short distinct title","description":"exact scope and interface",'
                '"verify":"observable acceptance criteria","after":[]}]}. '
                "after contains 1-based integer IDs of earlier prerequisites. Maximum 12 stories. "
                "Use the language of the request.\nRequest: " + task["requirement"] +
                "\nFiles: " + json.dumps(sorted(initial["files"])), provider, stage)
            stories = plan.get("stories")
            key = create_tree(root, task, stories)
            state = dict(key=key, requirement=task["requirement"], status="PLANNED", stories=stories,
                         jobs={}, budget_from=str(root), provider=provider.name, reviewer=reviewer.name)
            report(root, state)
            if plan_only:
                return root / "summary.md"
        else:
            state = read(root / "epic.json")
            task = read(root / "task.json")
            if state["key"] != fingerprint([task, state["stories"]]) or state["status"] == "ACCEPTED":
                raise ValueError("任务已验收或原始需求已变化")
        state.pop("error", None)
        state["status"] = "RUNNING"
        report(root, state)
        try:
            while True:
                status = tickets(root, "status")
                ready = tickets(root, "next")
                done = {str(t["ref"]) for t in status["tickets"] if t["status"] == "done"}
                accepted = {k for k, v in state["jobs"].items() if v["status"] == "ACCEPTED"}
                if done != accepted or len(status["tickets"]) != len(state["stories"]):
                    raise ValueError("任务树状态和验收记录不一致")
                if len(done) == len(state["stories"]):
                    break
                blocked = [t for t in ready["blocked"] if t["status"] == "blocked" and not t.get("waiting_on")]
                available = blocked + ready["ready_to_start"]
                if not available:
                    raise ValueError("没有可执行的任务，请检查依赖和未完成记录")
                ticket = available[0]
                key = str(ticket["ref"])
                spec = state["stories"][int(key)-1]
                if ticket["hitl"] or not all(str(n) in done for n in spec.get("after", [])):
                    raise ValueError("任务需要人工确认或依赖尚未验收")
                card = tickets(root, "body", key)
                if card["title"] != spec["title"] or spec["description"] not in card["body"] or spec["verify"] not in card["body"]:
                    raise ValueError("任务卡与规划内容不一致")
                story = dict(task, requirement=f"R{key} {card['title']}\n{card['body']}",
                             acceptance=[*task.get("acceptance", []), spec["verify"]])
                old = state["jobs"].get(key)
                prior = Path(old["path"]) if old and old["status"] == "STOPPED" else None
                job = job_dir(root)
                tickets(root, "mark", key, "in-progress")
                state["jobs"][key] = dict(path=str(job), status="RUNNING")
                report(root, state)
                try:
                    team = Team(job, provider, reviewer)
                    team.start(story, retries, router, prior, limits=limits, fallback=fallback,
                               usage_from=Path(state["budget_from"]))
                    acceptance = audit(job)
                    tickets(root, "mark", key, "done")
                    state["jobs"][key].update(status="ACCEPTED", acceptance=str(acceptance))
                except (Exception, KeyboardInterrupt) as exc:
                    state["jobs"][key]["status"] = "STOPPED"
                    tickets(root, "mark", key, "blocked", "--blocked", str(exc)[:300] or "interrupted")
                    raise
                finally:
                    if (job / "usage.json").exists():
                        state["budget_from"] = str(job)
                    report(root, state)
            trace = tickets(root, "trace")
            save(root / "trace.json", trace)
            if not trace["clean"]:
                raise ValueError("最终需求追踪检查失败")
            result, _ = run(root / "task.json", phase="epic-final")
            state["final"] = result["id"]
            if result["status"] != "PASS":
                raise ValueError("整体回归失败")
            state["status"] = "ACCEPTED"
        except (Exception, KeyboardInterrupt) as exc:
            state.update(status="STOPPED", error=str(exc))
            raise
        finally:
            report(root, state)
    return root / "summary.md"
