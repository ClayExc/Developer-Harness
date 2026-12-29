import json
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic
from tempfile import TemporaryDirectory
from datetime import datetime, timezone
from xml.etree.ElementTree import ParseError

from .acceptance import (
    contracts_fingerprint,
    evaluate_acceptance,
    evaluate_contracts,
    format_acceptance_markdown,
    format_contracts_markdown,
    validate_acceptance,
)
from .source import prepare
from .evidence import Incomplete, evaluate_assertions, health, junit, validate_assertions
from .integrations import response, tests_ran
from .investigation import failure_identity
from .workspace import validate, revisions, run_checks


def save(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def checked(task):
    if not isinstance(task, dict):
        raise Incomplete("任务必须是 JSON 对象")
    for key in ("requirement", "project"):
        if not isinstance(task.get(key), str) or not task[key].strip():
            raise Incomplete(f"缺少 {key}")
    for key in ("include", "command", "required_files", "required_tests", "readonly_files"):
        value = task.get(key, [])
        if (not isinstance(value, list) or not all(isinstance(i, str) and i for i in value)
                or (not value and key in ("command", "include"))):
            raise Incomplete(f"无效列表 {key}")
    if "acceptance" in task:
        validate_acceptance(task["acceptance"])
    if type(task.get("timeout", 180)) is not int or task.get("timeout", 180) <= 0:
        raise Incomplete("timeout 必须为正整数秒")
    if type(task.get("require_count", False)) is not bool:
        raise Incomplete("require_count 必须为布尔值")
    env = task.get("env", {})
    if not isinstance(env, dict) or not all(isinstance(v, str) for v in env.values()):
        raise Incomplete("env 必须是字符串映射")
    if "assertions" in task:
        validate_assertions(task["assertions"])
    if task.get("required_tests") and not any("{junit}" in arg for arg in task["command"]):
        raise Incomplete("必跑用例需要 {junit} 参数")
    if any("{observation}" in arg for arg in task["command"]):
        for key in ("version", "environment"):
            if not isinstance(task.get(key), str) or not task[key].strip():
                raise Incomplete(f"业务检查需要 {key}")
        has_doc = isinstance(task.get("document"), str) and bool(task["document"].strip())
        if not has_doc and "assertions" not in task:
            raise Incomplete("业务检查需要 document 或 assertions")
    if "alerts" in task:
        from .alerts import policy
        policy(task)
    if "repositories" in task:
        validate(task)
    return task


def execute(task, repo, work, out, record):
    values = {"{python}": sys.executable, "{project}": str(repo),
              "{junit}": str(out / "tests.xml"), "{observation}": str(out / "observation.json")}
    argv = task["command"].copy()
    for token, value in values.items():
        argv = [s.replace(token, value) for s in argv]
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1", PYTHONPATH="")
    env.update(task.get("env", {}))
    env.pop("DEEPSEEK_API_KEY", None)
    env.pop("HARNESS_WEBHOOK_URL", None)
    with (out / "command.log").open("wb") as log:
        proc = subprocess.run(argv, cwd=work, stdout=log, stderr=subprocess.STDOUT,
                              env=env, timeout=task.get("timeout", 180))
    record["exit_code"] = proc.returncode
    if proc.returncode:
        return "COMMAND_FAILED", f"命令退出码 {proc.returncode}，请检查 command.log"
    if any("{junit}" in arg for arg in task["command"]):
        record["passed"] = junit(out / "tests.xml", task.get("required_tests", []))
        record["tests_ran"] = len(record["passed"])
    else:
        with (out / "command.log").open("rb") as log:
            log.seek(max(0, log.seek(0, 2) - 65536))
            count = tests_ran(log.read().decode("utf8", "replace"))
        record["tests_ran"] = count
        if count == 0 or (task.get("require_count") and not count):
            raise Incomplete("没有可确认的已执行测试")
    if any("{observation}" in arg for arg in task["command"]):
        obs = read(out / "observation.json")
        if task.get("assertions") is not None:
            return evaluate_assertions(obs, task["assertions"], task["version"])
        return health(obs, task["version"], task["document"])
    if "passed" in record:
        return "PASS", f"JUnit 核验通过，共 {len(record['passed'])} 项"
    if record["tests_ran"]:
        return "PASS", f"命令成功，日志显示执行 {record['tests_ran']} 项测试"
    return "PASS", "命令退出码为 0，未配置用例级或业务核验"


def history(base):
    for path in sorted(base.glob("*/result.json"), reverse=True):
        yield read(path)


def report(out, task, result, prior):
    status = result["status"]
    old = prior.get("files", {})
    new = result.get("files", {})
    changes = sorted(p for p in old.keys() | new.keys() if old.get(p) != new.get(p)) if prior and new else []
    lines = [f"# {status} · {task['requirement']}", "", result["detail"], "",
             f"- 运行时间（UTC） {result['id']}",
             f"- 项目 {result['project']}",
             f"- 来源 {result['source']}，Git 基准 {result.get('commit') or '无'}",
             f"- 命令退出码 {result.get('exit_code', '未取得')}",
             f"- 环境 {task.get('environment', '本地源码检查')}",
             "- [任务快照](task.json) · [文件指纹和结果](result.json)"]
    for name in ("command.log", "tests.xml", "observation.json"):
        if (out / name).exists():
            lines.append(f"- [{name}]({name})")
    if prior:
        lines.extend(["", f"上次 [{prior['status']}](../{prior['id']}/report.md)"])
        if result["task_id"] != prior.get("task_id"):
            lines.append("任务配置发生变化，请核对需求和验收条件后再比较。")
        if changes:
            lines.append("与上次相比变更的输入文件 " + "、".join(changes))
    if result.get("changes"):
        chg = result["changes"]
        changed_list = chg.get("changed") or []
        lines.extend([
            "",
            "## 当前改动与门禁扫描",
            "",
            f"- 对比基准：`{chg.get('source', 'none')}`"
            + (f"（`{chg['base_ref'][:12]}`）" if chg.get("base_ref") else ""),
            f"- 变更文件数：{len(changed_list)}",
            f"- 诚实门禁：{chg.get('guard_summary', '未发现阻断项或风险信号')}",
        ])
        if (out / "changes.patch").exists():
            lines.append("- 差异补丁：[changes.patch](changes.patch)")
        if changed_list:
            lines.append("- 变更文件：" + "、".join(f"`{p}`" for p in changed_list))
        if chg.get("affected_callers"):
            lines.append("- 受影响调用方：" + "、".join(f"`{p}`" for p in chg["affected_callers"]))
        if chg.get("related_tests"):
            lines.append("- 关联测试：" + "、".join(f"`{p}`" for p in chg["related_tests"]))
        if chg.get("guard_markdown"):
            lines.extend(["", chg["guard_markdown"].rstrip("\n")])
    acc_md = format_acceptance_markdown(result.get("acceptance"))
    if acc_md:
        lines.extend(["", acc_md.rstrip("\n")])
    contracts_md = format_contracts_markdown(result.get("contracts"))
    if contracts_md:
        lines.extend(["", contracts_md.rstrip("\n")])
    if result.get("passed"):
        lines.extend(["", "## 已通过用例", "", *["- " + n for n in result["passed"]]])
    if result.get("suites"):
        lines.extend(["", "## 跨仓库检查", "", "| 仓库 | 基准提交 | 状态 | 执行数 |",
                      "|---|---|---|---|"])
        for name, suite in result["suites"].items():
            commit = result.get("revisions", {}).get(name, "—")
            lines.append(f"| [{name}](suites/{name}/command.log) | {commit} | {suite['status']} | {suite.get('tests_ran', '—')} |")
    if status != "PASS":
        lines.extend(["", "## 修复任务", "", {
            "MISSING_FILES": "核对源文件是否已提交及 include 是否包含所需路径。",
            "VERSION_MISMATCH": "核对目标环境和实际运行版本，再验证业务。",
            "DEGRADED": "检查精排调用和回退原因，保留本轮观测并复查同一文档。",
            "COMMAND_FAILED": "检查日志中的首个错误，修复命令或项目后复测。",
            "INCOMPLETE": "补齐缺失证据或修复检查程序，当前无法确认通过。",
        }[status]])
        lines.extend(["", f"连续相同异常 {result['occurrences']} 次，首次记录 {result['first_seen']}。"])
        if result["phase"] == "watch":
            lines.extend(["", "[故障调查](diagnosis.md) · [巡检记录](incident.json)"])
    lines.extend(["", "## 复测（使用当前任务配置）", "", "~~~powershell",
                  result["retest"], "~~~", ""])
    (out / "report.md").write_text("\n".join(lines), encoding="utf8")


def fingerprint(task):
    return hashlib.sha256(json.dumps(task, sort_keys=True).encode()).hexdigest()


def evidence_files(out):
    files = [out / name for name in ("command.log", "task.json", "tests.xml", "observation.json", "report.md")]
    return {p.relative_to(out).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in [*files, *out.glob("suites/*/*")]
            if p.is_file()}


def run(path, ref=None, *, phase="run", scan_changes=False):
    start = monotonic()
    task = checked(read(path))
    repo = (path.parent / task["project"]).resolve()
    base = path.parent / ".harness" / path.name
    source = ref or "工作区快照"
    prior = next((r for r in history(base) if r["source"] == source and
                  (phase != "watch" or r.get("phase") == "watch")), {})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    out = base / stamp
    out.mkdir(parents=True)
    save(out / "task.json", task)
    task_id = fingerprint(task)
    result = dict(id=stamp, source=source, project=str(repo), requirement=task["requirement"],
                  task_id=task_id, phase=phase)
    try:
        if not repo.is_dir():
            raise Incomplete(f"找不到项目目录 {repo}")
        if "repositories" in task:
            if ref:
                raise Incomplete("跨仓库任务使用各自工作区版本，不能使用单一 --ref")
            if phase not in {"baseline", "regression-before", "agent-test"}:
                result["revisions"] = revisions(task, repo)
        with TemporaryDirectory(prefix="harness-") as tmp:
            work = Path(tmp) / "work"
            missing = prepare(task, repo, ref, work, result)
            if missing:
                status, detail = "MISSING_FILES", missing
            elif "repositories" in task:
                status, detail = run_checks(task, repo, work, out, result, execute)
            else:
                status, detail = execute(task, repo, work, out, result)
    except (OSError, ValueError, ParseError, subprocess.SubprocessError) as exc:
        status, detail = "INCOMPLETE", str(exc)
    result.update(status=status, detail=detail)
    if scan_changes and ref is None and repo.is_dir():
        from . import context as ctx_mod
        from . import diffing as diff_mod
        from . import guard as guard_mod

        chg_info = diff_mod.capture_unpushed_diff(repo, task, result.get("files", {}))
        chg_diff = chg_info.get("diff") or ""
        chg_files = list(chg_info.get("changed") or [])
        readonly = task.get("readonly_files", ())
        if chg_diff:
            (out / "changes.patch").write_text(chg_diff, encoding="utf8")
            guard_rep = guard_mod.scan_diff(chg_diff, protected_files=readonly)
        else:
            path_blocks = guard_mod.scan_paths(chg_files, readonly)
            tags = sorted({item["tag"] for item in path_blocks})
            guard_rep = {
                "blocking": path_blocks,
                "warnings": [],
                "tags": tags,
                "summary": f"阻断 {len(path_blocks)} 项（{', '.join(tags)}）" if path_blocks else "未发现阻断项或风险信号",
            }
        ctx = ctx_mod.assemble_context(
            repo,
            task,
            result.get("files", {}),
            role="reviewer",
            changed_files=chg_files,
            base_dir=base,
        )
        result["changes"] = {
            "source": chg_info.get("source", "none"),
            "base_ref": chg_info.get("base_ref"),
            "changed": chg_files,
            "guard_summary": guard_rep["summary"],
            "blocking_count": len(guard_rep["blocking"]),
            "warning_count": len(guard_rep["warnings"]),
            "affected_callers": ctx.get("callers") or [],
            "related_tests": ctx.get("related_tests") or [],
            "guard_markdown": guard_mod.format_markdown(guard_rep),
        }
        if status == "PASS" and guard_rep["blocking"]:
            status = "COMMAND_FAILED"
            detail = "当前改动触发诚实门禁阻断：" + guard_rep["summary"]
            result.update(status=status, detail=detail)
    acc_summary = evaluate_acceptance(task, result, out)
    if acc_summary is not None:
        result["acceptance"] = acc_summary
        if status == "PASS" and acc_summary["has_structured"]:
            if acc_summary["structured_failed"]:
                status = "DEGRADED" if any("{observation}" in arg for arg in task["command"]) else "COMMAND_FAILED"
                detail = f"需求验收条件未通过（失败 {acc_summary['structured_failed']} 项 / 共 {acc_summary['structured_total']} 项）"
                result.update(status=status, detail=detail)
            elif acc_summary["structured_unverified"]:
                status = "INCOMPLETE"
                detail = f"需求验收证据不足（{acc_summary['structured_unverified']} 项结构化验收条件未验证）"
                result.update(status=status, detail=detail)
    contracts_source = (
        Path(task["contracts_source"])
        if isinstance(task.get("contracts_source"), str) and task["contracts_source"].strip()
        else None
    )
    try:
        result["contracts_fingerprint"] = contracts_fingerprint(repo, contracts_file=contracts_source)
        contracts_summary = evaluate_contracts(repo, task, result, out, contracts_file=contracts_source)
    except Incomplete as exc:
        contracts_summary = None
        if status == "PASS":
            status = "INCOMPLETE"
            detail = str(exc)
            result.update(status=status, detail=detail)
    if contracts_summary is not None:
        result["contracts"] = contracts_summary
        if status == "PASS" and contracts_summary["failed"]:
            if contracts_summary.get("conflicts"):
                status = "COMMAND_FAILED"
                detail = f"存在未授权的历史业务契约冲突（冲突 {contracts_summary['conflicts']} 项）"
            else:
                status = "DEGRADED" if any("{observation}" in arg for arg in task["command"]) else "COMMAND_FAILED"
                detail = f"破坏历史已验收业务契约（失败 {contracts_summary['failed']} 项）"
            result.update(status=status, detail=detail)
        elif status == "PASS" and contracts_summary["unverified"]:
            status = "INCOMPLETE"
            detail = f"历史已验收业务契约缺少验证证据（未验证 {contracts_summary['unverified']} 项，未判为回归）"
            result.update(status=status, detail=detail)
    result["check"] = response(status, detail, monotonic() - start)
    if status != "PASS":
        result["failure_id"] = fingerprint(failure_identity(out, result))
        repeated = all(prior.get(k) == result[k] for k in ("status", "failure_id", "task_id", "project"))
        result["first_seen"] = prior["first_seen"] if repeated else stamp
        result["occurrences"] = prior["occurrences"] + 1 if repeated else 1
    quoted = str(path).replace("'", "''")
    python = sys.executable.replace("'", "''")
    result["retest"] = f"& '{python}' -m harness run '{quoted}'"
    if ref:
        result["retest"] += " --ref '" + ref.replace("'", "''") + "'"
    report(out, task, result, prior)
    result["evidence"] = evidence_files(out)
    save(out / "result.tmp", result)
    (out / "result.tmp").replace(out / "result.json")
    return result, out
