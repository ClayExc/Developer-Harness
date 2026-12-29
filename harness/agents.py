"""Requirement -> parallel implementation and tests -> independent review -> retest."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from . import acceptance
from . import context as ctx_engine
from . import guard
from . import investigation
from . import recovery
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


def edit(work, task, edits, tests, append_to=(), extra_readonly=(), allow_repair_new_tests=()):
    if not isinstance(edits, list) or not edits:
        raise ValueError("Agent 没有返回可用改动")
    staged = {}
    readonly = task.get("readonly_files", ())
    extra_ro = {relative(p).as_posix().casefold() for p in (extra_readonly or ()) if p}
    repair_new = {relative(p).as_posix() for p in (allow_repair_new_tests or ()) if p}
    for item in edits:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("path", "old", "new")):
            raise ValueError("Agent 改动格式错误")
        path = relative(item["path"])
        if readonly and guard.scan_paths([path.as_posix()], readonly):
            raise ValueError(f"禁止修改受保护只读文件 {path.as_posix()}")
        if path.as_posix().casefold() in extra_ro:
            raise recovery.RecoveryStop(
                f"禁止修改仅通过补读获取的只读文件 {path.as_posix()}（需要改写时请先回到规划核对授权）",
                kind="scope_violation",
            )
        target = work / path
        if (not target.resolve().is_relative_to(work) or target.is_symlink()
                or any(p.startswith(".") or ":" in p for p in path.parts)
                or path.suffix not in {".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java"}
                or is_test(path) != tests or path.name in {"conftest.py", "sitecustomize.py", "usercustomize.py"}):
            raise ValueError(f"超出角色写入范围 {path}")
        old, new = item["old"], item["new"]
        if target in staged or target.exists():
            if tests and target not in staged and path.as_posix() not in append_to and path.as_posix() not in repair_new:
                raise ValueError("测试 Agent 只能新增独立测试文件")
            text = staged[target] if target in staged else target.read_text(encoding="utf8")
            if not old or text.count(old) != 1:
                raise ValueError(f"{path} 替换位置必须唯一匹配")
            new = text.replace(old, new, 1)
            if tests and path.as_posix() in append_to and path.as_posix() not in repair_new and not new.startswith(text):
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

    def ask(self, role, prompt, tag, *, validate=None, format_retries=1, finish_on_ok=True):
        print(f"[{tag}] {role}", flush=True)
        self.round.start(role)
        model = self.reviewer if role in {"reviewer", "edge"} else self.provider
        from_cache = role in self.cached
        active_prompt = prompt
        attempts_left = 0 if from_cache else max(0, int(format_retries))
        while True:
            try:
                reply = self.cached[role] if from_cache else model(role, active_prompt)
                if validate is not None:
                    validate(reply)
                break
            except (json.JSONDecodeError, recovery.RecoveryStop) as exc:
                is_format = isinstance(exc, json.JSONDecodeError) or exc.kind == "format_error"
                if is_format and attempts_left > 0:
                    attempts_left -= 1
                    active_prompt = (
                        prompt
                        + f"\nPrevious response failed format/contract check ({exc}). "
                        "Return a single valid JSON object matching the required schema."
                    )
                    continue
                err_file = f"{tag}-{role}-error.json"
                save(self.root / err_file, {"role": role, "error": str(exc)})
                self.round.finish(role, err_file, str(exc))
                if isinstance(exc, json.JSONDecodeError):
                    raise recovery.RecoveryStop(f"{role} 返回了无效 JSON: {exc}", kind="format_error", stage=role) from exc
                raise
            except Exception as exc:
                err_file = f"{tag}-{role}-error.json"
                save(self.root / err_file, {"role": role, "error": str(exc)})
                self.round.finish(role, err_file, str(exc))
                raise
        save(self.root / f"{tag}-{role}.json", reply)
        if finish_on_ok and role not in {"reviewer", "edge"}:
            self.round.finish(role, f"{tag}-{role}.json")
        return reply

    def develop(
        self,
        task,
        work,
        modules,
        request,
        *,
        repo=None,
        manifest=(),
        code_graph=None,
        hint_text="",
        readonly_supplements=None,
        allow_context_supplement=True,
    ):
        self.round.start("developer")
        sup_set = readonly_supplements if readonly_supplements is not None else set()
        with TemporaryDirectory(prefix="harness-modules-") as tmp:
            integrated = Path(tmp) / "source"
            prepare(task, work, None, integrated, {})
            board = Board(self.root, modules, self.resume, snapshot_dir=integrated)

            def prompt_for(row):
                names = set(row["reads"] + row["file_scope"])
                for dep in row["ancestors"]:
                    names.update(modules[dep]["changed"])
                files = context(integrated, sorted(n for n in names if (integrated / n).is_file()))
                return (request + "\nYour module: " + row["task_id"] + "\n" + row["description"]
                        + "\nEdit ONLY these paths: " + json.dumps(row["file_scope"])
                        + "\nCurrent files including completed dependencies: " + files
                        + "\n" + EDIT_FORMAT + "\n" + recovery.BLOCKED_PROTOCOL_HINT)

            def supplement_for(row, blocked):
                key = row["task_id"]
                already = set(row["reads"] + row["file_scope"])
                for dep in row["ancestors"]:
                    already.update(modules[dep].get("changed") or ())
                parallel_writes = [
                    p for other_id, other in modules.items()
                    if other_id != key and other_id not in row["ancestors"]
                    for p in other["file_scope"]
                ]
                related = set(already)
                if isinstance(code_graph, dict):
                    for f in list(already):
                        related.update(code_graph.get("imports", {}).get(f, ()))
                        related.update(code_graph.get("callers", {}).get(f, ()))
                    related.update(ctx_engine.discover_related_tests(manifest, sorted(already), code_graph))
                res = recovery.resolve_context_requests(
                    blocked["requests"],
                    work=integrated,
                    repo=repo or work,
                    manifest=manifest,
                    already_provided=sorted(already),
                    parallel_writes=parallel_writes,
                    related_files=sorted(related),
                    symbols_by_file=(code_graph or {}).get("symbols"),
                    hint_text=hint_text + "\n" + row["description"],
                )
                save(self.root / f"module-{key}-supplement.json", {
                    "module": key,
                    "consumer_role": f"developer/{key}",
                    "affected_requirements": blocked["affected_requirements"],
                    "blocked": blocked,
                    "resolved": sorted(res["resolved"]),
                    "file_hashes": res["file_hashes"],
                    "rejected": res["rejected"],
                    "skipped_already": res["skipped_already"],
                })
                if not res["ok"]:
                    kind = res["rejected"][0]["category"] if res["rejected"] else "missing_context"
                    raise recovery.RecoveryStop(
                        recovery.format_blocked_message(f"developer/{key}", blocked, res),
                        kind=kind,
                        stage=f"developer/{key}",
                        affected_requirements=blocked["affected_requirements"],
                        requests=blocked["requests"],
                        evidence=blocked["evidence"],
                    )
                for rel in res["resolved"]:
                    if rel not in row["file_scope"]:
                        sup_set.add(rel)
                base_prompt = prompt_for(row)
                extra_json = json.dumps(res["resolved"], ensure_ascii=False)
                return (
                    base_prompt
                    + "\nRead-only supplemented context (DO NOT edit these files; write scope remains unchanged): "
                    + extra_json,
                    res["file_hashes"],
                )

            try:
                reply = board.execute(
                    self.provider,
                    prompt_for,
                    lambda edits: edit(integrated, task, edits, False, extra_readonly=sup_set),
                    supplement_for=supplement_for if allow_context_supplement else None,
                )
            except Exception as exc:
                self.round.finish("developer", "modules.json", str(exc))
                raise
        save(self.root / "01-developer.json", reply)
        self.round.finish("developer", "modules.json")
        return reply

    def review(self, tag, request, work, names, diff, evidence, result):
        common = ("Review this candidate independently. Block concrete requirement failures, regressions, "
                  "missing regression tests, plan/requirement drift (e.g. weaker proxy checks replacing original "
                  "behavioral requirements), and harmful side effects. Ignore speculative, out-of-scope changes. "
                  "No other reviewer's opinion is available. Return only JSON, required fields: "
                  '{"gate":"REVIEW_VERDICT: blocking=0","note":"specific evidence in the language of the request"}. '
                  "If blocked, set blocking to the number of fixes and include a blockers array of that many "
                  "distinct strings, one concrete issue per string. "
                  "If additional tests are necessary include a boolean field need_tests=true. "
                  "Review the candidate, not future deployment or final retest, which happens after approval. "
                  "Do not repeat the example if blocked. "
                  + recovery.BLOCKED_PROTOCOL_HINT + "\n")
        files = context(work, names)
        prompts = {
            "reviewer": (ASSETS / "verification-gap.md").read_text(encoding="utf8").split("## Sequence")[0],
            "edge": (ASSETS / "edge-case-hunter.md").read_text(encoding="utf8").split("**Inputs:")[0],
        }
        decisions = {}
        role_issues = []
        self.need_tests = False

        def _ask_reviewer(role, guide):
            verdict = self.ask(
                role,
                common + guide + "\n" + request + self.ledger.prompt(role)
                + "\nFiles: " + files + "\nDiff:\n" + diff.decode("utf8")
                + "\nTest results:\n" + evidence,
                tag,
                validate=lambda data: recovery.inspect_worker_reply(role, data),
                finish_on_ok=False,
            )
            outcome = recovery.inspect_worker_reply(role, verdict)
            if outcome["kind"] == "blocked":
                (self.root / f"{tag}-{role}.json").unlink(missing_ok=True)
                msg = recovery.format_blocked_message(role, outcome)
                save(self.root / f"{tag}-{role}-blocked.json", verdict)
                self.round.finish(role, f"{tag}-{role}-blocked.json", msg)
                return ("blocked", outcome)
            count, _ = parse_verdict(verdict.get("gate"))
            return ("ok", (count, verdict))

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {role: pool.submit(_ask_reviewer, role, guide) for role, guide in prompts.items()}
            for role, job in jobs.items():
                try:
                    kind, payload = job.result()
                except Exception as exc:
                    role_issues.append((role, "error", exc))
                    continue
                if kind == "ok":
                    count, verdict = payload
                    if count and verdict.get("need_tests") is True:
                        self.need_tests = True
                    decisions[role] = (count, verdict)
                else:
                    role_issues.append((role, "blocked", payload))

        pending = (
            self.ledger.record(tag, fingerprint(result["files"]), result["id"], decisions, json.loads(files))
            if decisions else dict(self.ledger.open)
        )
        for role in decisions:
            unresolved = [item["reason"] for item in pending.values() if item["role"] == role]
            self.round.finish(role, f"{tag}-{role}.json", "\n".join(unresolved) or None)
        if role_issues:
            role, kind, payload = role_issues[0]
            if kind == "blocked":
                raise recovery.RecoveryStop(
                    recovery.format_blocked_message(role, payload),
                    kind=payload["reason"],
                    stage=role,
                    affected_requirements=payload["affected_requirements"],
                    requests=payload["requests"],
                    evidence=payload["evidence"],
                )
            raise payload
        if pending:
            return False, "\n".join(f"{k}: {item['reason']}" for k, item in pending.items())
        return True, "\n".join(role + " " + data["note"] for role, (_, data) in decisions.items())

    def build(self, flow, work, attempts, *, allow_context_supplement=True, allow_replan=False):
        task = flow.task
        initial = {}
        commits = revisions(task, flow.repo)
        missing = prepare(task, flow.repo, None, work, initial)
        if missing:
            raise ValueError(missing)
        manifest = sorted(initial["files"])
        frozen_contracts, frozen_contracts_fp = acceptance.load_contracts_strict(acceptance.contracts_path(flow.repo))
        frozen_contracts_path = None
        if frozen_contracts:
            frozen_contracts_path = self.root / "contracts-frozen.json"
            save(frozen_contracts_path, {"version": 1, "contracts": frozen_contracts})
        original_acceptance = acceptance.validate_acceptance(task.get("acceptance", []))
        code_graph = ctx_engine.build_code_graph(work, manifest)
        candidate = self.root / "candidate.json"
        command = [s.replace("{project}", str(flow.repo)) for s in task["command"]]
        spec = dict(task, project=str(work), command=command)
        if frozen_contracts_path is not None:
            spec["contracts_source"] = str(frozen_contracts_path)
        if commits:
            spec["repositories"] = {name: [arg.replace("{project}", str(flow.repo / name)) for arg in argv]
                                    for name, argv in task["repositories"].items()}
        save(candidate, spec)
        baseline, _ = run(candidate, phase="baseline")
        request = (f"Requirement: {task['requirement']}\nAllowed glob patterns: {task['include']}\n"
                   f"Test runner: {task['command']}\nRequired behavior (immutable): {json.dumps(task.get('acceptance', []), ensure_ascii=False)}\n")
        if frozen_contracts:
            compact_contracts = [
                {"id": cid, "title": c["title"], "files": c.get("files", []), "tests": c.get("tests", [])}
                for cid, c in sorted(frozen_contracts.items())
            ]
            request += "Frozen historical project contracts (must remain valid unless explicitly authorized): " + json.dumps(compact_contracts, ensure_ascii=False) + "\n"
        if commits:
            request += ("Sibling Git repositories and their commands: " + json.dumps(task["repositories"]) +
                        ". Use repo-prefixed paths for all changes. Plan a module per affected repository, "
                        "including cross-repo dependencies. Add discoverable tests.\n")
        dev_ctx = ctx_engine.assemble_context(
            work, task, initial["files"], role="developer", base_dir=flow.base, plan_dir=flow.folder
        )
        dev_ctx_md = ctx_engine.format_context_markdown(dev_ctx)
        planner_hints = f"{dev_ctx_md}\n" if dev_ctx_md else ""
        planner_prompt = (
            request + f"Files: {manifest}\n" + planner_hints +
            'Decompose into coding and independent testing tasks. Output JSON '
            '{"steps":["..."],"acceptance":["..."],"files":["existing paths needed for coding and testing"],'
            '"modules":[{"id":"core","description":"...","reads":[],"writes":["exact/path.py"],'
            '"depends_on":[]}],"requirement_map":[{"id":"AC-1","behavior":"...","verification":"..."}]}. '
            "Use modules=[] for a single production file. For changes to multiple production files, "
            "split by file ownership into up to 12 modules with IDs matching [a-z][a-z0-9_-]*. "
            "Specify exact project-relative paths. Never assign tests to modules. Each module sees only "
            "its reads, writes and completed dependencies. Include dependencies for any overlapping "
            "reads/writes. New files belong in writes, not files. "
            "Preserve every original acceptance criterion and frozen historical contract; never drop, weaken, or redefine them. "
            "Select relevant text files only, including examples of tests. Specify exact public interface "
            "and expected edge cases for both workers. Tests must be in a NEW test file. "
            "Use the language of the requirement. " + recovery.BLOCKED_PROTOCOL_HINT
        )

        def _validate_plan(candidate_plan):
            outcome = recovery.inspect_worker_reply("planner", candidate_plan)
            if outcome["kind"] == "blocked":
                raise recovery.RecoveryStop(
                    recovery.format_blocked_message("planner", outcome),
                    kind=outcome["reason"],
                    stage="planner",
                    affected_requirements=outcome["affected_requirements"],
                    requests=outcome["requests"],
                    evidence=outcome["evidence"],
                )
            if not set(candidate_plan["files"]) <= set(manifest):
                raise recovery.RecoveryStop("计划引用了不存在的源文件", kind="plan_invalid", stage="planner")
            try:
                parsed = parse_modules(candidate_plan, task, manifest, self.coordinator)
            except ValueError as exc:
                raise recovery.RecoveryStop(str(exc), kind="plan_invalid", stage="planner") from exc
            if commits and not parsed:
                raise recovery.RecoveryStop("跨仓库开发必须声明模块依赖", kind="plan_invalid", stage="planner")
            mod_scope = {p for row in parsed.values() for p in row["file_scope"]}
            if any(is_test(Path(name)) for name in mod_scope):
                raise recovery.RecoveryStop("模块不能写入测试文件", kind="plan_invalid", stage="planner")
            # Plan-fidelity mechanical checks (P0-3 / P0-4): preserve original structured acceptance & evidence anchors
            req_map = candidate_plan.get("requirement_map")
            orig_struct = {item["id"]: item for item in original_acceptance if item.get("structured")}
            if orig_struct and (not isinstance(req_map, list) or not req_map):
                raise recovery.RecoveryStop(
                    f"任务包含结构化验收条件（{', '.join(sorted(orig_struct))}），但计划缺少 requirement_map 映射",
                    kind="plan_invalid",
                    stage="planner",
                    affected_requirements=sorted(orig_struct),
                )
            if req_map is not None:
                if not isinstance(req_map, list) or not all(isinstance(r, dict) for r in req_map):
                    raise recovery.RecoveryStop("计划 requirement_map 格式无效", kind="plan_invalid", stage="planner")
                seen_map_ids = set()
                by_id = {}
                for entry in req_map:
                    rid = entry.get("id")
                    if not isinstance(rid, str) or not rid.strip():
                        raise recovery.RecoveryStop("计划 requirement_map 条目缺少 id", kind="plan_invalid", stage="planner")
                    rid = rid.strip()
                    if rid in seen_map_ids:
                        raise recovery.RecoveryStop(f"计划 requirement_map 存在重复编号 {rid}", kind="plan_invalid", stage="planner")
                    seen_map_ids.add(rid)
                    if orig_struct and rid not in orig_struct and rid not in frozen_contracts:
                        raise recovery.RecoveryStop(f"计划 requirement_map 引用了未知原始编号 {rid}", kind="plan_invalid", stage="planner")
                    if orig_struct and rid in orig_struct:
                        beh = entry.get("behavior")
                        ver = entry.get("verification")
                        if not isinstance(beh, str) or not beh.strip():
                            raise recovery.RecoveryStop(
                                f"计划 requirement_map 条目 {rid} 缺少具体业务行为 behavior",
                                kind="plan_invalid", stage="planner", affected_requirements=[rid],
                            )
                        if not isinstance(ver, str) or not ver.strip():
                            raise recovery.RecoveryStop(
                                f"计划 requirement_map 条目 {rid} 缺少具体验证方式 verification",
                                kind="plan_invalid", stage="planner", affected_requirements=[rid],
                            )
                    by_id[rid] = entry
                missing_ids = sorted(set(orig_struct) - seen_map_ids)
                if missing_ids:
                    raise recovery.RecoveryStop(
                        f"计划遗漏原始结构化验收条件：{', '.join(missing_ids)}",
                        kind="plan_invalid",
                        stage="planner",
                        affected_requirements=missing_ids,
                    )
                plan_all_files = set(candidate_plan.get("files") or ()) | mod_scope | {
                    p for row in parsed.values() for p in row.get("reads", ())
                }
                for rid, orig in orig_struct.items():
                    entry = by_id[rid]
                    ver_text = str(entry.get("verification") or "")
                    entry_tests = entry.get("tests") if isinstance(entry.get("tests"), list) else None
                    entry_assertions = entry.get("assertions") if isinstance(entry.get("assertions"), list) else None
                    entry_files = entry.get("files") if isinstance(entry.get("files"), list) else None
                    for tref in orig.get("tests") or ():
                        leaf = tref.rsplit("::", 1)[-1].rsplit(".", 1)[-1]
                        if entry_tests is not None:
                            if not any(tref == t or leaf in str(t) for t in entry_tests):
                                raise recovery.RecoveryStop(
                                    f"计划弱化或删除了验收条件 {rid} 已绑定的测试证据：{tref}",
                                    kind="plan_invalid", stage="planner", affected_requirements=[rid],
                                )
                        elif tref not in ver_text and leaf not in ver_text:
                            raise recovery.RecoveryStop(
                                f"计划弱化或替换了验收条件 {rid} 已绑定的测试证据：{tref}",
                                kind="plan_invalid", stage="planner", affected_requirements=[rid],
                            )
                    for aref in orig.get("assertions") or ():
                        if entry_assertions is not None:
                            if aref not in entry_assertions:
                                raise recovery.RecoveryStop(
                                    f"计划弱化或删除了验收条件 {rid} 已绑定的运行断言：{aref}",
                                    kind="plan_invalid", stage="planner", affected_requirements=[rid],
                                )
                        elif aref not in ver_text:
                            raise recovery.RecoveryStop(
                                f"计划弱化或替换了验收条件 {rid} 已绑定的运行断言：{aref}",
                                kind="plan_invalid", stage="planner", affected_requirements=[rid],
                            )
                    for fref in orig.get("files") or ():
                        if entry_files is not None and fref not in entry_files:
                            raise recovery.RecoveryStop(
                                f"计划删除了验收条件 {rid} 绑定的必需文件约束：{fref}",
                                kind="plan_invalid", stage="planner", affected_requirements=[rid],
                            )
                        if fref in manifest and fref not in plan_all_files:
                            raise recovery.RecoveryStop(
                                f"计划未包含验收条件 {rid} 绑定的必需文件：{fref}",
                                kind="plan_invalid", stage="planner", affected_requirements=[rid],
                            )
            return parsed

        def _audit_plan_semantics(candidate_plan):
            orig_struct = {item["id"]: item for item in original_acceptance if item.get("structured")}
            if not orig_struct:
                return
            audit_prompt = (
                "Plan fidelity audit (pre-coding gate): Verify that the proposed plan and requirement_map "
                "faithfully preserve the observable business behavior of every original structured acceptance criterion "
                "and frozen historical contract. Do NOT treat matching IDs or string similarity as semantic equivalence. "
                "Block proxy checks (e.g. verifying only HTTP 200 when the requirement demands cache invalidation and "
                "subsequent query returning updated content) with concrete counterexamples. "
                "If business semantics are genuinely underspecified (e.g. sync vs delayed invalidation), return "
                '{"status":"blocked","reason":"ambiguous_requirement","affected_requirements":[...],"questions":[...]} '
                "instead of guessing. Otherwise return JSON "
                '{"gate":"REVIEW_VERDICT: blocking=0","note":"..."} or blocking>=1 with blockers array.\n'
                f"Original requirement: {task['requirement']}\n"
                f"Original structured acceptance: {json.dumps(list(orig_struct.values()), ensure_ascii=False)}\n"
                f"Proposed plan: {json.dumps(candidate_plan, ensure_ascii=False)}\n"
                + recovery.BLOCKED_PROTOCOL_HINT
            )
            reply = self.reviewer("reviewer", audit_prompt)
            outcome = recovery.inspect_worker_reply("reviewer", reply)
            save(self.root / "00-plan-review.json", reply)
            if outcome["kind"] == "blocked":
                raise recovery.RecoveryStop(
                    recovery.format_blocked_message("reviewer", outcome),
                    kind=outcome["reason"],
                    stage="planner",
                    affected_requirements=outcome["affected_requirements"],
                    requests=outcome["requests"],
                    evidence=outcome["evidence"],
                )
            count, _ = parse_verdict(reply.get("gate"))
            if count > 0:
                blockers = reply.get("blockers") if isinstance(reply.get("blockers"), list) else []
                detail = "; ".join(str(b).strip() for b in blockers if str(b).strip()) or str(reply.get("note") or "")
                raise recovery.RecoveryStop(
                    f"计划语义偏离原始验收条件，已拦截进入开发：{detail}",
                    kind="plan_invalid",
                    stage="planner",
                    affected_requirements=sorted(orig_struct),
                )

        plan = self.ask("planner", planner_prompt, "00",
                        validate=lambda data: recovery.inspect_worker_reply("planner", data),
                        finish_on_ok=False)
        try:
            modules = _validate_plan(plan)
            _audit_plan_semantics(plan)
        except recovery.RecoveryStop as exc:
            if exc.kind == "plan_invalid" and allow_replan and "planner" not in self.cached:
                replan_prompt = (
                    planner_prompt
                    + f"\nPrevious plan failed validation: {exc}. "
                    "Fix the dependency cycle, file conflict, invalid path, or weakened requirement mapping "
                    "while preserving all original requirements and real observable verification."
                )
                plan = self.provider("planner", replan_prompt)
                try:
                    modules = _validate_plan(plan)
                    _audit_plan_semantics(plan)
                except recovery.RecoveryStop as exc2:
                    (self.root / "00-planner.json").unlink(missing_ok=True)
                    save(self.root / "00-planner-error.json", {"error": str(exc2), "kind": exc2.kind})
                    self.round.finish("planner", "00-planner-error.json", str(exc2))
                    raise
                save(self.root / "00-planner.json", plan)
            else:
                (self.root / "00-planner.json").unlink(missing_ok=True)
                save(self.root / "00-planner-error.json", {"error": str(exc), "kind": exc.kind})
                self.round.finish("planner", "00-planner-error.json", str(exc))
                raise
        self.round.finish("planner", "00-planner.json")
        scope = {p for row in modules.values() for p in row["file_scope"]}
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

        readonly_supplements: set[str] = set()
        if self.resume:
            for sup_file in [self.resume / "01-developer-supplement.json", *sorted(self.resume.glob("module-*-supplement.json"))]:
                if sup_file.is_file():
                    try:
                        sup_data = read(sup_file)
                    except (OSError, ValueError) as exc:
                        raise Incomplete(f"补充上下文记录损坏，无法恢复只读边界：{sup_file.name}: {exc}") from exc
                    for p in sup_data.get("resolved") or ():
                        if isinstance(p, str) and p not in plan["files"] and p not in scope:
                            readonly_supplements.add(p)
        hint_text = (
            str(task["requirement"]) + "\n"
            + json.dumps(task.get("acceptance", []), ensure_ascii=False) + "\n"
            + json.dumps(plan, ensure_ascii=False)
        )

        def _run_single_developer():
            dev_prompt = (
                prompt + "\nImplement production code only. " + EDIT_FORMAT + "\n" + recovery.BLOCKED_PROTOCOL_HINT
            )
            reply = self.ask(
                "developer",
                dev_prompt,
                "01",
                validate=lambda data: recovery.inspect_worker_reply("developer", data),
                finish_on_ok=False,
            )
            outcome = recovery.inspect_worker_reply("developer", reply)
            if outcome["kind"] == "blocked":
                if outcome["reason"] == "missing_context" and allow_context_supplement:
                    related = set(names)
                    for f in list(names):
                        related.update(code_graph.get("imports", {}).get(f, ()))
                        related.update(code_graph.get("callers", {}).get(f, ()))
                    related.update(ctx_engine.discover_related_tests(manifest, names, code_graph))
                    res = recovery.resolve_context_requests(
                        outcome["requests"],
                        work=work,
                        repo=flow.repo,
                        manifest=manifest,
                        already_provided=names,
                        related_files=sorted(related),
                        symbols_by_file=code_graph.get("symbols"),
                        hint_text=hint_text,
                    )
                    save(self.root / "01-developer-supplement.json", {
                        "consumer_role": "developer",
                        "affected_requirements": outcome["affected_requirements"],
                        "blocked": outcome,
                        "resolved": sorted(res["resolved"]),
                        "file_hashes": res["file_hashes"],
                        "rejected": res["rejected"],
                        "skipped_already": res["skipped_already"],
                    })
                    if not res["ok"]:
                        (self.root / "01-developer.json").unlink(missing_ok=True)
                        kind = res["rejected"][0]["category"] if res["rejected"] else "missing_context"
                        msg = recovery.format_blocked_message("developer", outcome, res)
                        self.round.finish("developer", "01-developer-supplement.json", msg)
                        raise recovery.RecoveryStop(
                            msg, kind=kind, stage="developer",
                            affected_requirements=outcome["affected_requirements"],
                            requests=outcome["requests"], evidence=outcome["evidence"],
                        )
                    for rel in res["resolved"]:
                        if rel not in plan["files"]:
                            readonly_supplements.add(rel)
                    sup_prompt = (
                        dev_prompt
                        + "\nRead-only supplemented context (STRICTLY READ-ONLY; DO NOT edit these files): "
                        + json.dumps(res["resolved"], ensure_ascii=False)
                    )
                    reply = self.provider("developer", sup_prompt)
                    outcome2 = recovery.inspect_worker_reply("developer", reply)
                    if outcome2["kind"] == "blocked":
                        (self.root / "01-developer.json").unlink(missing_ok=True)
                        msg = recovery.format_blocked_message("developer", outcome2)
                        self.round.finish("developer", "01-developer-supplement.json", msg)
                        raise recovery.RecoveryStop(
                            msg, kind=outcome2["reason"], stage="developer",
                            affected_requirements=outcome2["affected_requirements"],
                            requests=outcome2["requests"], evidence=outcome2["evidence"],
                        )
                    save(self.root / "01-developer.json", reply)
                else:
                    (self.root / "01-developer.json").unlink(missing_ok=True)
                    msg = recovery.format_blocked_message("developer", outcome)
                    save(self.root / "01-developer-blocked.json", outcome)
                    self.round.finish("developer", "01-developer-blocked.json", msg)
                    raise recovery.RecoveryStop(
                        msg, kind=outcome["reason"], stage="developer",
                        affected_requirements=outcome["affected_requirements"],
                        requests=outcome["requests"], evidence=outcome["evidence"],
                    )
            self.round.finish("developer", "01-developer.json")
            return reply

        def _run_initial_tester():
            qa_prompt = (
                prompt + "\nWrite independent regression tests in a NEW discoverable test file only. "
                "No mocks of the behavior under test. Do not edit any existing test. "
                + EDIT_FORMAT + "\n" + recovery.BLOCKED_PROTOCOL_HINT
            )
            reply = self.ask(
                "tester",
                qa_prompt,
                "01",
                validate=lambda data: recovery.inspect_worker_reply("tester", data),
                finish_on_ok=False,
            )
            outcome = recovery.inspect_worker_reply("tester", reply)
            if outcome["kind"] == "blocked":
                (self.root / "01-tester.json").unlink(missing_ok=True)
                msg = recovery.format_blocked_message("tester", outcome)
                save(self.root / "01-tester-blocked.json", outcome)
                self.round.finish("tester", "01-tester-blocked.json", msg)
                raise recovery.RecoveryStop(
                    msg, kind=outcome["reason"], stage="tester",
                    affected_requirements=outcome["affected_requirements"],
                    requests=outcome["requests"], evidence=outcome["evidence"],
                )
            self.round.finish("tester", "01-tester.json")
            return reply

        with ThreadPoolExecutor(max_workers=2) as pool:
            if modules:
                dev = pool.submit(
                    self.develop, task, work, modules, request,
                    repo=flow.repo, manifest=manifest, code_graph=code_graph,
                    hint_text=hint_text, readonly_supplements=readonly_supplements,
                    allow_context_supplement=allow_context_supplement,
                )
            else:
                dev = pool.submit(_run_single_developer)
            qa = pool.submit(_run_initial_tester)
            code, tests = dev.result(), qa.result()
        replay = recover_candidate(self.resume, initial["files"]) if self.cached.get("tester") else None
        if replay:
            for role, edits in replay["edits"]:
                (tests if role == "supplement" else code)["edits"].extend(edits)
            save(self.root / "replay.json", replay)
            save(self.root / "01-developer.json", code)
            save(self.root / "01-tester.json", tests)
        planned_paths = sorted(
            set(names)
            | set(scope)
            | {
                e.get("path")
                for e in (code.get("edits") or ())
                if isinstance(e, dict) and isinstance(e.get("path"), str)
            }
        )
        test_paths = edit(work, task, tests.get("edits"), True)
        new_test_files = [p for p in test_paths if p not in initial["files"]]
        names.extend(test_paths)
        red, red_out = run(candidate, phase="regression-before")
        red_facts = investigation.gather(red_out, red)
        red_verdict = recovery.classify_red_run(
            red,
            red_out,
            baseline=baseline,
            work=work,
            planned_paths=planned_paths,
        )
        save(self.root / "baseline-red.json", {
            "baseline_status": baseline["status"],
            "baseline_failure_id": baseline.get("failure_id"),
            "red_status": red["status"],
            "red_category": red_facts["category"],
            "red_verdict": red_verdict,
        })
        feedback = ""
        self.need_tests = False
        test_only_repair = False
        last_count = baseline.get("tests_ran") or 0
        seen_fix_signatures: set[str] = set()
        for i in range(attempts + 1):
            tag = f"{i + 1:02d}"
            if i:
                self.round = Round(
                    self.root, i + 1, task["requirement"], self.coordinator,
                    self.need_tests, fix_prod=not test_only_repair,
                )
                ro_note = (
                    f"\nRead-only supplemented files (DO NOT edit): {sorted(readonly_supplements)}"
                    if readonly_supplements else ""
                )
                fix_prompt = request + "\nCurrent files: " + context(work, names) + ro_note + "\nEvidence:\n" + feedback
                if test_only_repair:
                    qa_prompt = (
                        fix_prompt
                        + f"\nFix syntax/defect ONLY in the newly created test files {new_test_files}. "
                        "Do not modify production files or pre-existing tests. "
                        + EDIT_FORMAT + "\n" + recovery.BLOCKED_PROTOCOL_HINT
                    )
                    sup_reply = self.ask(
                        "supplement",
                        qa_prompt,
                        tag,
                        validate=lambda data: recovery.inspect_worker_reply("supplement", data),
                        finish_on_ok=False,
                    )
                    sup_out = recovery.inspect_worker_reply("supplement", sup_reply)
                    if sup_out["kind"] == "blocked":
                        msg = recovery.format_blocked_message("supplement", sup_out)
                        self.round.finish("supplement", f"{tag}-supplement.json", msg)
                        raise recovery.RecoveryStop(
                            msg, kind=sup_out["reason"], stage="supplement",
                            affected_requirements=sup_out["affected_requirements"],
                            requests=sup_out["requests"], evidence=sup_out["evidence"],
                        )
                    sup_sig = fingerprint({"edits": sup_reply.get("edits"), "feedback": feedback[:400]})
                    if sup_sig in seen_fix_signatures:
                        self.round.finish("supplement", f"{tag}-supplement.json", "no_progress")
                        raise recovery.RecoveryStop(
                            "测试修复角色连续返回相同无效改动，无进展，已停止重试（工作区未写入）",
                            kind="no_progress",
                            stage="supplement",
                        )
                    seen_fix_signatures.add(sup_sig)
                    try:
                        extra = edit(
                            work, task, sup_reply.get("edits"), True,
                            append_to=test_paths, allow_repair_new_tests=new_test_files,
                        )
                    except ValueError as exc:
                        self.round.finish("supplement", f"{tag}-supplement.json", str(exc))
                        raise recovery.RecoveryStop(str(exc), kind="scope_violation", stage="supplement") from exc
                    self.round.finish("supplement", f"{tag}-supplement.json")
                    names = list(dict.fromkeys(names + extra))
                    test_paths = list(dict.fromkeys(test_paths + extra))
                    new_test_files = list(dict.fromkeys(new_test_files + [p for p in extra if p not in initial["files"]]))
                    code = {"edits": []}
                else:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        fix = pool.submit(
                            self.ask,
                            "fixer",
                            fix_prompt + "\nFix production code only. Never edit tests or read-only supplemented files. "
                            "Return empty edits if only tests are needed. " + EDIT_FORMAT + "\n" + recovery.BLOCKED_PROTOCOL_HINT,
                            tag,
                            validate=lambda data: recovery.inspect_worker_reply("fixer", data, allow_empty_edits=self.need_tests),
                            finish_on_ok=False,
                        )
                        if self.need_tests:
                            qa = pool.submit(
                                self.ask,
                                "supplement",
                                fix_prompt + f"\nAdd missing regression tests. Append only to {test_paths} by replacing a unique "
                                "trailing substring with itself followed by new tests. Preserve ALL original text. "
                                "Alternatively add a NEW discoverable test file within scope. "
                                + EDIT_FORMAT + "\n" + recovery.BLOCKED_PROTOCOL_HINT,
                                tag,
                                validate=lambda data: recovery.inspect_worker_reply("supplement", data),
                                finish_on_ok=False,
                            )
                            sup_reply = qa.result()
                            sup_out = recovery.inspect_worker_reply("supplement", sup_reply)
                            if sup_out["kind"] == "blocked":
                                msg = recovery.format_blocked_message("supplement", sup_out)
                                self.round.finish("supplement", f"{tag}-supplement.json", msg)
                                raise recovery.RecoveryStop(
                                    msg, kind=sup_out["reason"], stage="supplement",
                                    affected_requirements=sup_out["affected_requirements"],
                                    requests=sup_out["requests"], evidence=sup_out["evidence"],
                                )
                            try:
                                extra = edit(work, task, sup_reply.get("edits"), True, test_paths)
                            except ValueError as exc:
                                self.round.finish("supplement", f"{tag}-supplement.json", str(exc))
                                raise recovery.RecoveryStop(str(exc), kind="scope_violation", stage="supplement") from exc
                            self.round.finish("supplement", f"{tag}-supplement.json")
                            names = list(dict.fromkeys(names + extra))
                            test_paths = list(dict.fromkeys(test_paths + extra))
                        code = fix.result()
                    fix_out = recovery.inspect_worker_reply("fixer", code, allow_empty_edits=self.need_tests)
                    if fix_out["kind"] == "blocked":
                        msg = recovery.format_blocked_message("fixer", fix_out)
                        self.round.finish("fixer", f"{tag}-fixer.json", msg)
                        raise recovery.RecoveryStop(
                            msg, kind=fix_out["reason"], stage="fixer",
                            affected_requirements=fix_out["affected_requirements"],
                            requests=fix_out["requests"], evidence=fix_out["evidence"],
                        )
                    self.round.finish("fixer", f"{tag}-fixer.json")
                    edits_fp = fingerprint(code.get("edits"))
                    fix_sig = fingerprint({"edits": code.get("edits"), "feedback": feedback[:400]})
                    if fix_sig in seen_fix_signatures or (not self.need_tests and edits_fp in seen_fix_signatures):
                        raise recovery.RecoveryStop(
                            "修复角色连续返回相同无效改动，无进展，已停止重试（工作区未写入）",
                            kind="no_progress",
                            stage="fixer",
                        )
                    seen_fix_signatures.add(fix_sig)
                    if not self.need_tests:
                        seen_fix_signatures.add(edits_fp)
            self.round.start("test")
            try:
                if modules and any(e.get("path") not in scope for e in code.get("edits", [])):
                    raise ValueError("修复超出已规划的模块范围")
                changed = (
                    [] if (self.need_tests or test_only_repair) and code.get("edits") == []
                    else edit(work, task, code.get("edits"), False, extra_readonly=readonly_supplements)
                )
            except ValueError as exc:
                feedback = str(exc)
                test_only_repair = False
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
                diag = recovery.classify_test_failure(
                    result,
                    out,
                    baseline=baseline,
                    test_paths=test_paths,
                    work=work,
                    planned_paths=planned_paths,
                )
                save(self.root / f"{tag}-failure-classification.json", {
                    k: v for k, v in diag.items() if k != "facts"
                })
                self.round.finish("test", str(out.relative_to(self.root)), result["detail"])
                if diag["action"] in {"stop_incomplete", "stop_env", "stop_baseline", "stop_unattributed"}:
                    raise recovery.RecoveryStop(
                        f"{diag['reason']}\n建议核验：{diag['guidance']}",
                        kind=diag["kind"],
                        stage="test",
                    )
                if diag["action"] == "route_test":
                    self.need_tests = True
                    test_only_repair = True
                    feedback = diag["reason"] + "\n" + evidence
                    continue
                test_only_repair = False
                feedback = evidence
                continue
            test_only_repair = False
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
                        f"before production edits with new tests: {red['status']} (classification={red_verdict})."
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
                raise recovery.RecoveryStop("工作区已变化，未写入自动改动", kind="workspace_drift", stage="retest")
            if acceptance.contracts_fingerprint(flow.repo) != frozen_contracts_fp:
                raise recovery.RecoveryStop("历史业务契约在执行期间已变化，未写入自动改动", kind="workspace_drift", stage="retest")
            print(f"[{tag}] apply + retest", flush=True)
            recovery.write_apply_journal(
                self.root,
                tag=tag,
                patch_path=patch,
                touched_files=changed_files,
                initial_files=initial["files"],
                candidate_files=result["files"],
            )
            final, report = flow.patch(
                patch,
                on_applied=lambda _names: recovery.update_apply_journal_state(self.root, "APPLIED_UNVERIFIED"),
            )
            if final["status"] != "PASS":
                raise recovery.RecoveryStop(
                    f"补丁已写入工作区但复测未通过（APPLIED_UNVERIFIED），见 {report}",
                    kind="applied_unverified",
                    stage="retest",
                )
            if final.get("revisions", {}) != commits or final.get("suites") != result.get("suites"):
                raise recovery.RecoveryStop("补丁已写入工作区但子仓库版本或各套测试与审查时不符（APPLIED_UNVERIFIED）",
                                            kind="applied_unverified", stage="retest")
            if final.get("tests_ran") != result["tests_ran"] or final["files"] != result["files"]:
                raise recovery.RecoveryStop("补丁已写入工作区但复测文件集或执行用例数与审查结果不符（APPLIED_UNVERIFIED）",
                                            kind="applied_unverified", stage="retest")
            if bind(self.root, tag, out) != self.receipt:
                raise recovery.RecoveryStop("审查依据在复测期间发生变化（APPLIED_UNVERIFIED）",
                                            kind="applied_unverified", stage="retest")
            self.round.finish("retest", str(report.relative_to(self.root)))
            self.round.close()
            flow.review("approve", note, "independent-" + self.reviewer.name)
            accepted_path = flow.accept()
            recovery.update_apply_journal_state(self.root, "ACCEPTED")
            return accepted_path
        raise recovery.RecoveryStop("自动修复次数已用完，保留工作区原状。\n" + feedback[-600:], kind="retries_exhausted", stage="fixer")

    def start(
        self,
        task,
        attempts=2,
        router=None,
        resume=None,
        *,
        limits=None,
        fallback=None,
        usage_from=None,
        allow_context_supplement=True,
        allow_replan=False,
    ):
        self.root.mkdir(parents=True)
        path = self.root / "task.json"
        save(path, task)
        info = dict(provider=self.provider.name, reviewer=self.reviewer.name,
                    model=getattr(self.provider, "model", None), review_model=getattr(self.reviewer, "model", None),
                    requirement=task["requirement"], status="RUNNING", workspace_state="UNTOUCHED")
        state = self.root / "team.json"
        save(state, info)
        primary, reviewer = self.provider, self.reviewer
        try:
            if resume:
                prior_apply = recovery.inspect_apply_journal(resume, Path(task["project"]))
                if prior_apply and prior_apply["state"] in {"APPLYING", "APPLIED_UNVERIFIED"}:
                    if prior_apply["match"] == "mixed_or_modified":
                        raise recovery.RecoveryStop(
                            "上次写回后工作区发生混合或第三方修改，禁止自动覆盖，请先人工核对工作区",
                            kind="workspace_drift",
                            stage="resume",
                        )
                    if prior_apply["match"] == "matches_candidate":
                        raise recovery.RecoveryStop(
                            "上次补丁已写入工作区且当前内容与候选版本一致（APPLIED_UNVERIFIED），不重复套补丁，请直接复测验收",
                            kind="applied_unverified",
                            stage="resume",
                        )
            budget = Budget(self.root, limits or Limits(), fallback, usage_from or resume)
            self.provider = Metered(primary, budget, lambda: self.round)
            self.reviewer = Metered(reviewer, budget, lambda: self.round)
            self.resume = resume
            self.ledger = ReviewLedger(self.root, resume)
            self.cached = recover(resume, task, provider=primary) if resume else {}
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
                accepted = self.build(
                    flow,
                    Path(tmp) / "src",
                    attempts,
                    allow_context_supplement=allow_context_supplement,
                    allow_replan=allow_replan,
                )
            info.update(status="ACCEPTED", workspace_state="ACCEPTED", acceptance=str(accepted), receipt=self.receipt)
            return accepted
        except (Exception, KeyboardInterrupt) as exc:
            journal_path = self.root / "apply-journal.json"
            ws_state = "UNTOUCHED"
            if journal_path.is_file():
                jstate = read(journal_path).get("state")
                if jstate == "APPLIED_UNVERIFIED":
                    ws_state = "APPLIED_UNVERIFIED"
                elif jstate == "APPLYING":
                    checked_j = recovery.inspect_apply_journal(self.root, Path(task["project"]))
                    if checked_j and checked_j["match"] == "matches_original":
                        recovery.update_apply_journal_state(self.root, "ABORTED_BEFORE_WRITE")
                        ws_state = "UNTOUCHED"
                    else:
                        recovery.update_apply_journal_state(self.root, "APPLIED_UNVERIFIED")
                        ws_state = "APPLIED_UNVERIFIED"
                elif jstate == "ACCEPTED":
                    ws_state = "ACCEPTED"
            failed_stage = exc.stage if isinstance(exc, recovery.RecoveryStop) and exc.stage else None
            if not failed_stage and hasattr(self, "round"):
                failed_stage = next((r for r, s in self.round.state.items() if s.get("status") == "RUNNING"), None)
            info.update(
                status="STOPPED",
                error=str(exc),
                workspace_state=ws_state,
                failure_kind=exc.kind if isinstance(exc, recovery.RecoveryStop) else "stopped",
                failed_stage=failed_stage,
            )
            if hasattr(self, "round"):
                self.round.stop(str(exc))
            raise
        finally:
            self.provider, self.reviewer = primary, reviewer
            save(state, info)
            print(summarize(self.root), flush=True)


def job_dir(repo):
    return repo / ".harness" / "jobs" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
