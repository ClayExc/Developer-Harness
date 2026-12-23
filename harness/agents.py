"""Requirement -> parallel implementation and tests -> independent review -> retest."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from . import context as ctx_engine
from . import guard
from .coordination import Round, load_coordinator
from .convergence import ReviewLedger
from .audit import bind
from .budget import Budget, Limits, Metered
from .integrations import ASSETS, route
from .jobs import recover, recover_candidate, summarize
from .modules import Board, parse_modules
from .verdict import parse_verdict
from .runner import checked, fingerprint, read, run, save
from .source import prepare, relative
from .workflow import Workflow, snapshot
from .workspace import revisions

EDIT_FORMAT = (
    'Output {"edits":[{"path":"relative/path.py","old":"unique exact substring",'
    '"new":"replacement"}]}. For a new file only use old="" and new=full file text. '
    "Use forward slashes. No line numbers. Preserve unrelated code. "
    "No command execution, network access, environment inspection, or changes to tooling."
)


def task_for(project, template, requirement):
    if template:
        task = checked(read(template))
        if task.get("mode") == "review":
            raise ValueError("只读任务不允许自动开发")
        repo = (template.parent / task["project"]).resolve()
    else:
        repo = project.resolve()
        if not (repo / "tests").is_dir():
            raise ValueError("无法识别测试目录，请用 --task 指定已有项目配置")
        python = repo / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        exe = str(python) if python.exists() else "{python}"
        command = [exe, "-m", "unittest", "discover", "-s", "tests", "-v"]
        if (repo / "pytest.ini").exists() or any(p.read_text(encoding="utf8").find("def test_") >= 0
                and "unittest.TestCase" not in p.read_text(encoding="utf8")
                for p in (repo / "tests").glob("test*.py")):
            command = [exe, "-m", "pytest", "tests", "-q", "--junitxml={junit}"]
        task = dict(include=["*.py", "tests/**/*.py", "pyproject.toml", "pytest.ini"],
                    command=command, require_count=True)
        task["include"].extend(f"{d.name}/**/*.py" for d in repo.iterdir()
                               if d.is_dir() and not d.name.startswith(".") and
                               (d.name == "src" or (d / "__init__.py").is_file()))
    if not requirement.strip():
        raise ValueError("需求不能为空")
    return checked(dict(task, requirement=requirement, project=str(repo), require_count=True))


def is_test(path):
    return ("tests" in path.parts or path.name.startswith("test_") or
            path.stem.endswith("_test") or ".test." in path.name or ".spec." in path.name)


def edit(work, task, edits, tests, append_to=()):
    if not isinstance(edits, list) or not edits:
        raise ValueError("Agent 没有返回可用改动")
    staged = {}
    readonly = task.get("readonly_files", ())
    for item in edits:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("path", "old", "new")):
            raise ValueError("Agent 改动格式错误")
        path = relative(item["path"])
        if readonly and guard.scan_paths([path.as_posix()], readonly):
            raise ValueError(f"禁止修改受保护只读文件 {path.as_posix()}")
        target = work / path
        if (not target.resolve().is_relative_to(work) or target.is_symlink()
                or any(p.startswith(".") or ":" in p for p in path.parts)
                or path.suffix not in {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java"}
                or is_test(path) != tests or path.name in {"conftest.py", "sitecustomize.py", "usercustomize.py"}):
            raise ValueError(f"超出角色写入范围 {path}")
        old, new = item["old"], item["new"]
        if target in staged or target.exists():
            if tests and target not in staged and path.as_posix() not in append_to:
                raise ValueError("测试 Agent 只能新增独立测试文件")
            text = staged[target] if target in staged else target.read_text(encoding="utf8")
            if not old or text.count(old) != 1:
                raise ValueError(f"{path} 替换位置必须唯一匹配")
            new = text.replace(old, new, 1)
            if tests and path.as_posix() in append_to and not new.startswith(text):
                raise ValueError("补测只能追加用例，不能覆盖原测试")
        elif old:
            raise ValueError(f"找不到要修改的文件 {path}")
        if not new.strip():
            raise ValueError("不允许清空文件")
        staged[target] = new
    with TemporaryDirectory() as tmp:
        probe = Path(tmp)
        for target in staged:
            item = probe / target.relative_to(work)
            item.parent.mkdir(parents=True, exist_ok=True)
            item.touch()
        allowed = {p.relative_to(probe) for pattern in task["include"] for p in probe.glob(pattern)}
        if not all(target.relative_to(work) in allowed for target in staged):
            raise ValueError("改动不在项目 include 范围内")
    for target, text in staged.items():
        target.parent.mkdir(exist_ok=True, parents=True)
        newline = "\r\n" if target.exists() and b"\r\n" in target.read_bytes() else "\n"
        target.write_text(text.replace("\r\n", "\n"), encoding="utf8", newline=newline)
    return [p.relative_to(work).as_posix() for p in staged]


def git(work, *args):
    proc = subprocess.run(["git", "-c", "core.autocrlf=false", *args], cwd=work,
                          capture_output=True, timeout=60)
    if proc.returncode:
        raise ValueError(proc.stderr.decode("utf8", "replace"))
    return proc.stdout


def context(work, names):
    files = {}
    for name in names:
        path = work / relative(name)
        if not path.resolve().is_relative_to(work) or not path.is_file() or ".git" in path.parts:
            raise ValueError(f"上下文文件无效 {name}")
        files[name] = path.read_text(encoding="utf8")
    if sum(map(len, files.values())) > 180000:
        raise ValueError("上下文过大，请收窄任务的 include")
    return json.dumps(files, ensure_ascii=False)


class Team:
    def __init__(self, root, provider, reviewer=None):
        self.root = root
        self.provider = provider
        self.reviewer = reviewer or provider

    def ask(self, role, prompt, tag):
        print(f"[{tag}] {role}", flush=True)
        self.round.start(role)
        model = self.reviewer if role in {"reviewer", "edge"} else self.provider
        reply = self.cached[role] if role in self.cached else model(role, prompt)
        save(self.root / f"{tag}-{role}.json", reply)
        if role not in {"reviewer", "edge"}:
            self.round.finish(role, f"{tag}-{role}.json")
        return reply

    def develop(self, task, work, modules, request):
        self.round.start("developer")
        board = Board(self.root, modules, self.resume)
        with TemporaryDirectory(prefix="harness-modules-") as tmp:
            integrated = Path(tmp) / "source"
            prepare(task, work, None, integrated, {})

            def prompt_for(row):
                names = set(row["reads"] + row["file_scope"])
                for dep in row["ancestors"]:
                    names.update(modules[dep]["changed"])
                files = context(integrated, sorted(n for n in names if (integrated / n).is_file()))
                return (request + "\nYour module: " + row["task_id"] + "\n" + row["description"]
                        + "\nEdit ONLY these paths: " + json.dumps(row["file_scope"])
                        + "\nCurrent files including completed dependencies: " + files + "\n" + EDIT_FORMAT)

            reply = board.execute(self.provider, prompt_for,
                                  lambda edits: edit(integrated, task, edits, False))
        save(self.root / "01-developer.json", reply)
        self.round.finish("developer", "modules.json")
        return reply

    def review(self, tag, request, work, names, diff, evidence, result):
        common = ("Review this candidate independently. Block concrete requirement failures, regressions, "
                  "missing regression tests and harmful side effects. Ignore speculative, out-of-scope changes. "
                  "No other reviewer's opinion is available. Return only JSON, required fields: "
                  '{"gate":"REVIEW_VERDICT: blocking=0","note":"specific evidence in the language of the request"}. '
                  "If blocked, set blocking to the number of fixes and include a blockers array of that many "
                  "distinct strings, one concrete issue per string. "
                  "If additional tests are necessary include a boolean field need_tests=true. "
                  "Review the candidate, not future deployment or final retest, which happens after approval. "
                  "Do not repeat the example if blocked.\n")
        files = context(work, names)
        prompts = {
            "reviewer": (ASSETS / "verification-gap.md").read_text(encoding="utf8").split("## Sequence")[0],
            "edge": (ASSETS / "edge-case-hunter.md").read_text(encoding="utf8").split("**Inputs:")[0],
        }
        decisions = {}
        self.need_tests = False
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {role: pool.submit(self.ask, role, common + guide + "\n" + request + self.ledger.prompt(role) +
                    "\nFiles: " + files + "\nDiff:\n" + diff.decode("utf8") +
                    "\nTest results:\n" + evidence, tag) for role, guide in prompts.items()}
            for role, job in jobs.items():
                verdict = job.result()
                count, _ = parse_verdict(verdict.get("gate"))
                if count and verdict.get("need_tests") is True:
                    self.need_tests = True
                note = verdict.get("note")
                if not isinstance(note, str) or not note.strip():
                    raise ValueError("审查缺少依据")
                decisions[role] = (count, verdict)
        pending = self.ledger.record(tag, fingerprint(result["files"]), result["id"], decisions, json.loads(files))
        for role in decisions:
            unresolved = [item["reason"] for item in pending.values() if item["role"] == role]
            self.round.finish(role, f"{tag}-{role}.json", "\n".join(unresolved) or None)
        if pending:
            return False, "\n".join(f"{k}: {item['reason']}" for k, item in pending.items())
        return True, "\n".join(role + " " + data["note"] for role, (_, data) in decisions.items())

    def build(self, flow, work, attempts):
        task = flow.task
        initial = {}
        commits = revisions(task, flow.repo)
        missing = prepare(task, flow.repo, None, work, initial)
        if missing:
            raise ValueError(missing)
        manifest = sorted(initial["files"])
        candidate = self.root / "candidate.json"
        command = [s.replace("{project}", str(flow.repo)) for s in task["command"]]
        spec = dict(task, project=str(work), command=command)
        if commits:
            spec["repositories"] = {name: [arg.replace("{project}", str(flow.repo / name)) for arg in argv]
                                    for name, argv in task["repositories"].items()}
        save(candidate, spec)
        baseline, _ = run(candidate, phase="baseline")
        request = (f"Requirement: {task['requirement']}\nAllowed glob patterns: {task['include']}\n"
                   f"Test runner: {task['command']}\nRequired behavior: {task.get('acceptance', [])}\n")
        if commits:
            request += ("Sibling Git repositories and their commands: " + json.dumps(task["repositories"]) +
                        ". Use repo-prefixed paths for all changes. Plan a module per affected repository, "
                        "including cross-repo dependencies. Add discoverable tests.\n")
        dev_ctx = ctx_engine.assemble_context(
            work, task, initial["files"], role="developer", base_dir=flow.base, plan_dir=flow.folder
        )
        dev_ctx_md = ctx_engine.format_context_markdown(dev_ctx)
        planner_hints = f"{dev_ctx_md}\n" if dev_ctx_md else ""
        plan = self.ask("planner", request + f"Files: {manifest}\n" + planner_hints +
                        'Decompose into coding and independent testing tasks. Output JSON '
                        '{"steps":["..."],"acceptance":["..."],"files":["existing paths needed for coding and testing"],'
                        '"modules":[{"id":"core","description":"...","reads":[],"writes":["exact/path.py"],'
                        '"depends_on":[]}]}. '
                        "Use modules=[] for a single production file. For changes to multiple production files, "
                        "split by file ownership into up to 12 modules with IDs matching [a-z][a-z0-9_-]*. "
                        "Specify exact project-relative paths. Never assign tests to modules. Each module sees only "
                        "its reads, writes and completed dependencies. Include dependencies for any overlapping "
                        "reads/writes. New files belong in writes, not files. "
                        "Select relevant text files only, including examples of tests. Specify exact public interface "
                        "and expected edge cases for both workers. Tests must be in a NEW test file. "
                        "Use the language of the requirement.", "00")
        for key in ("steps", "acceptance", "files"):
            if not isinstance(plan.get(key), list) or not plan[key] or not all(
                    isinstance(v, str) and v.strip() for v in plan[key]):
                raise ValueError(f"计划缺少 {key}")
        if not set(plan["files"]) <= set(manifest):
            raise ValueError("计划引用了不存在的源文件")
        modules = parse_modules(plan, task, manifest, self.coordinator)
        if commits and not modules:
            raise ValueError("跨仓库开发必须声明模块依赖")
        scope = {p for row in modules.values() for p in row["file_scope"]}
        if any(is_test(Path(name)) for name in scope):
            raise ValueError("模块不能写入测试文件")
        with (flow.folder / "plan.md").open("a", encoding="utf8") as file:
            file.write("\n## 自动拆解\n\n" + "\n".join(f"- {item}" for item in plan["steps"]))
            file.write("\n\n## 验收要求\n\n" + "\n".join(
                f"- AC-{i:02d} {text}" for i, text in enumerate(plan["acceptance"], 1)) + "\n")
        request += "Plan: " + json.dumps(plan, ensure_ascii=False)
        names = list(dict.fromkeys(plan["files"] + sorted({p for row in modules.values()
                                  for p in row["reads"] + row["file_scope"] if p in manifest})))
        prompt = request + "\nFiles: " + context(work, names)
        git(work, "init", "-q")
        git(work, "add", "-f", ".")
        tree = git(work, "write-tree").decode().strip()
        with ThreadPoolExecutor(max_workers=2) as pool:
            if modules:
                dev = pool.submit(self.develop, task, work, modules, request)
            else:
                dev = pool.submit(self.ask, "developer", prompt + "\nImplement production code only. " + EDIT_FORMAT, "01")
            qa = pool.submit(self.ask, "tester", prompt + "\nWrite independent regression tests in a NEW "
                             "discoverable test file only. No mocks of the behavior under test. "
                             "Do not edit any existing test. " + EDIT_FORMAT, "01")
            code, tests = dev.result(), qa.result()
        replay = recover_candidate(self.resume, initial["files"]) if self.cached.get("tester") else None
        if replay:
            for role, edits in replay["edits"]:
                (tests if role == "supplement" else code)["edits"].extend(edits)
            save(self.root / "replay.json", replay)
            save(self.root / "01-developer.json", code)
            save(self.root / "01-tester.json", tests)
        test_paths = edit(work, task, tests.get("edits"), True)
        names.extend(test_paths)
        red, _ = run(candidate, phase="regression-before")
        feedback = ""
        self.need_tests = False
        last_count = baseline.get("tests_ran") or 0
        for i in range(attempts + 1):
            tag = f"{i + 1:02d}"
            if i:
                self.round = Round(self.root, i+1, task["requirement"], self.coordinator, self.need_tests)
                fix_prompt = request + "\nCurrent files: " + context(work, names) + "\nEvidence:\n" + feedback
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fix = pool.submit(self.ask, "fixer", fix_prompt +
                        "\nFix production code only. Never edit tests. Return empty edits if only tests are needed. "
                        + EDIT_FORMAT, tag)
                    if self.need_tests:
                        qa = pool.submit(self.ask, "supplement", fix_prompt +
                            f"\nAdd missing regression tests. Append only to {test_paths} by replacing a unique "
                            "trailing substring with itself followed by new tests. Preserve ALL original text. "
                            "Alternatively add a NEW discoverable test file within scope. " + EDIT_FORMAT, tag)
                        extra = edit(work, task, qa.result().get("edits"), True, test_paths)
                        names = list(dict.fromkeys(names + extra))
                        test_paths = list(dict.fromkeys(test_paths + extra))
                    code = fix.result()
            self.round.start("test")
            try:
                if modules and any(e.get("path") not in scope for e in code.get("edits", [])):
                    raise ValueError("修复超出已规划的模块范围")
                changed = [] if self.need_tests and code.get("edits") == [] else edit(work, task, code.get("edits"), False)
            except ValueError as exc:
                feedback = str(exc)
                self.round.finish("test", f"{tag}-error.json", feedback)
                save(self.root / f"{tag}-error.json", {"error": feedback})
                continue
            if replay and i == 0:
                copied = {}
                with TemporaryDirectory() as tmp:
                    prepare(task, work, None, Path(tmp) / "replay", copied)
                if copied["files"] != replay["files"]:
                    raise ValueError("恢复结果与上次已测试的源码不符")
            names = list(dict.fromkeys(names + changed))
            git(work, "add", "-f", ".")
            diff = git(work, "diff", "--cached", "--binary", tree)
            patch = self.root / f"{tag}.patch"
            patch.write_bytes(diff)
            print(f"[{tag}] test", flush=True)
            result, out = run(candidate, phase="agent-test")
            log = out / "command.log"
            evidence = result["detail"] + "\n" + (log.read_text(encoding="utf8", errors="replace")[-8000:]
                                                   if log.exists() else "")
            if result["status"] != "PASS":
                self.round.finish("test", str(out.relative_to(self.root)), result["detail"])
                if result["status"] in {"INCOMPLETE", "VERSION_MISMATCH", "MISSING_FILES"}:
                    raise ValueError(f"检查未取得有效证据，不派发代码修复。{result['detail']}")
                feedback = evidence
                continue
            missed = []
            for name, before in baseline.get("suites", {}).items():
                prior = before.get("tests_ran") or 0
                current = result["suites"][name].get("tests_ran") or 0
                changed_tests = any(p.startswith(name + "/tests/") for p in test_paths)
                if current < prior or (changed_tests and current == prior):
                    missed.append(name)
            if (result.get("tests_ran") or 0) <= last_count or missed:
                feedback = "新增测试没有实际增加用例数，请补充可发现的测试 " + ", ".join(missed)
                self.need_tests = True
                self.round.finish("test", str(out.relative_to(self.root)), feedback)
                continue
            evidence += f"\nBaseline: {baseline['status']} ({baseline.get('tests_ran')}); " \
                        f"before production edits with new tests: {red['status']}."
            evidence += (f"\nWorkspace Git base: {initial.get('commit') or 'uncommitted'}. "
                         f"Baseline manifest: {fingerprint(initial['files'])}. "
                         f"Candidate manifest: {fingerprint(result['files'])}. "
                         "Tests ran on an isolated copy. Workspace write-back and retest require this review first. "
                         "The coordinator checks all file contents and test counts before acceptance, after this stage.")
            if baseline["files"] != initial["files"]:
                raise ValueError("基线副本指纹异常")
            guard_report = guard.scan_diff(diff.decode("utf8", "replace"),
                                           protected_files=task.get("readonly_files", ()))
            if guard_report["blocking"]:
                guard_md = guard.format_markdown(guard_report)
                feedback = guard_report["summary"] + ("\n" + guard_md if guard_md else "")
                self.round.finish("test", str(out.relative_to(self.root)), guard_report["summary"])
                save(self.root / f"{tag}-guard.json", guard_report)
                continue
            if guard_report["warnings"]:
                evidence += "\n" + guard.format_markdown(guard_report)
            changed_files = sorted(
                p for p in initial["files"].keys() | result["files"].keys()
                if initial["files"].get(p) != result["files"].get(p)
            )
            risk = route(task, changed_files=changed_files, guard_report=guard_report)
            risk_reasons = "；".join(str(r) for r in risk.get("reasons", []))
            evidence += f"\nRisk tier: {risk['tier']}" + (f" ({risk_reasons})" if risk_reasons else "")
            rev_ctx = ctx_engine.assemble_context(
                work, task, result["files"], role="reviewer",
                changed_files=changed_files, base_dir=flow.base, plan_dir=flow.folder,
            )
            rev_ctx_md = ctx_engine.format_context_markdown(rev_ctx)
            if rev_ctx_md:
                evidence += "\n" + rev_ctx_md.rstrip("\n")
            self.round.finish("test", str(out.relative_to(self.root)))
            if modules:
                evidence += "\nModule execution record (UTC): " + json.dumps(read(self.root / "modules.json"),
                                                                            ensure_ascii=False)
            if commits:
                evidence += "\nRepository bases: " + json.dumps(commits) + "\nSuites: " + json.dumps(result["suites"])
            approved, note = self.review(tag, request, work, names, diff, evidence, result)
            if not approved:
                if self.need_tests:
                    last_count = result["tests_ran"]
                feedback = note
                continue
            self.round.start("retest")
            self.receipt = bind(self.root, tag, out)
            current, missing = snapshot(task, flow.repo)
            if missing or current["files"] != initial["files"] or current.get("revisions", {}) != commits:
                raise ValueError("工作区已变化，未写入自动改动")
            print(f"[{tag}] apply + retest", flush=True)
            final, report = flow.patch(patch)
            if final["status"] != "PASS":
                raise ValueError(f"写入后的复测未通过，见 {report}")
            if final.get("revisions", {}) != commits or final.get("suites") != result.get("suites"):
                raise ValueError("子仓库版本或各套测试与审查时不符")
            if final.get("tests_ran") != result["tests_ran"] or final["files"] != result["files"]:
                raise ValueError("复测文件集或执行用例数与审查结果不符")
            if bind(self.root, tag, out) != self.receipt:
                raise ValueError("审查依据在复测期间发生变化")
            self.round.finish("retest", str(report.relative_to(self.root)))
            self.round.close()
            flow.review("approve", note, "independent-" + self.reviewer.name)
            return flow.accept()
        raise ValueError("自动修复次数已用完，保留工作区原状。\n" + feedback[-600:])

    def start(self, task, attempts=2, router=None, resume=None, *, limits=None, fallback=None, usage_from=None):
        self.root.mkdir(parents=True)
        path = self.root / "task.json"
        save(path, task)
        info = dict(provider=self.provider.name, reviewer=self.reviewer.name,
                    model=getattr(self.provider, "model", None), review_model=getattr(self.reviewer, "model", None),
                    requirement=task["requirement"], status="RUNNING")
        state = self.root / "team.json"
        save(state, info)
        primary, reviewer = self.provider, self.reviewer
        try:
            budget = Budget(self.root, limits or Limits(), fallback, usage_from or resume)
            self.provider = Metered(primary, budget, lambda: self.round)
            self.reviewer = Metered(reviewer, budget, lambda: self.round)
            self.resume = resume
            self.ledger = ReviewLedger(self.root, resume)
            self.cached = recover(resume, task) if resume else {}
            if self.cached.get("planner", {}).get("modules"):
                self.cached.pop("developer", None)
            if resume:
                info.update(resumed_from=str(resume), reused=sorted(self.cached))
            self.coordinator = load_coordinator(router)
            self.round = Round(self.root, 1, task["requirement"], self.coordinator)
            info["order"] = self.round.order
            info["coordinator"] = "external" if self.coordinator else "local"
            save(state, info)
            flow = Workflow(path)
            flow.plan(router)
            with TemporaryDirectory(prefix="harness-team-") as tmp:
                accepted = self.build(flow, Path(tmp) / "src", attempts)
            info.update(status="ACCEPTED", acceptance=str(accepted), receipt=self.receipt)
            return accepted
        except (Exception, KeyboardInterrupt) as exc:
            info.update(status="STOPPED", error=str(exc))
            if hasattr(self, "round"):
                self.round.stop(str(exc))
            raise
        finally:
            self.provider, self.reviewer = primary, reviewer
            save(state, info)
            print(summarize(self.root), flush=True)


def job_dir(repo):
    return repo / ".harness" / "jobs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
