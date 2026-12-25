import argparse
import json
import math
import os
from pathlib import Path
import sys
import subprocess

from . import __version__
from .runner import checked, history, read, run
from .workflow import Workflow

HELP_EPILOG = """三个阶段，按需进入：
  开发阶段: harness run [--changes] -> harness review [--provider codex|deepseek] -> harness accept
  上线阶段: harness preflight --ref HEAD -> harness verify <run-dir> --url ... --environment ... --assertions ...
  巡检阶段: harness watch / harness schedule -> harness alerts -> harness investigate

核心主路径：
  run          零配置验收当前项目或指定任务（支持目录路径、--changes 改动门禁、--github-summary）
  review       生成风险分级审查工作单、登记结论或启动外部独立裁判
  accept       复核当前版本、测试与审查后验收，并自动沉淀历史业务契约
  preflight    在指定 Git 提交独立测试并构建产物（防漏交文件）
  verify       只读核对运行实例、构建产物及声明式业务断言
  watch        持续巡检（默认执行一次）

常用辅助：
  doctor       检查本机运行环境、阶段成熟度与任务清单就绪度
  init         生成任务清单模板（支持 --with-release / --with-schedule / --skill）
  setup        向 7 款 AI 编程宿主安装、查看或卸载 Skill 与薄指针
  status       查看当前任务进度与下一步
  history      只读查看历史运行结果与统计（--stats）
  investigate  只读调查巡检失败证据并生成根因报告

进阶与运维（按需使用，运行 harness <command> --help 查看详情）：
  流程控制: plan · implement · repair
  多智能体与拆分: auto · resume · jobs · epic · epic-resume · board
  巡检与审计与复核: schedule · alerts · audit
"""


def positive_integer(value):
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是正整数") from None
    if number <= 0:
        raise argparse.ArgumentTypeError("必须是正整数")
    return number


def non_negative_float(value):
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是非负数字") from None
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError("必须是非负数字")
    return number


def _resolve_cli_task(task_arg, action):
    from .bootstrap import resolve_task
    try:
        return resolve_task(task_arg, Path.cwd(), create_default=action in {"plan", "run", "watch"})
    except FileNotFoundError:
        raise ValueError("未找到任务清单，请先运行 harness run（L0 零配置）或指定任务文件路径") from None


def main():
    parser = argparse.ArgumentParser(
        prog="harness",
        usage="harness [-h] [-V] <command> ...",
        description="在独立源码副本中执行项目验收",
        epilog=HELP_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-V", "--version", action="version", version=f"developer-harness {__version__}")
    commands = parser.add_subparsers(dest="action", required=True, metavar="<command>", help=argparse.SUPPRESS)
    doctor_cmd = commands.add_parser("doctor")
    doctor_cmd.add_argument("--task", type=Path, help="同时检查指定任务清单的就绪状态")
    doctor_cmd.add_argument("--json", action="store_true", help="以 JSON 格式输出诊断结果")
    setup_cmd = commands.add_parser("setup")
    setup_cmd.add_argument("--host", action="append", default=[],
                           help="目标宿主（auto / all / antigravity / codex / claude / cursor / gemini / opencode / copilot），可重复指定")
    setup_cmd.add_argument("--scope", choices=["project", "global"], default="project",
                           help="安装作用域：project（当前项目内，默认）或 global（本机用户目录）")
    setup_cmd.add_argument("--project", type=Path, default=Path.cwd(), help="项目根目录（project 作用域使用）")
    setup_cmd.add_argument("--pointer", action="store_true", help="在 project 作用域同步写入薄规则指针（CLAUDE.md / GEMINI.md / .cursor/rules）")
    setup_mode = setup_cmd.add_mutually_exclusive_group()
    setup_mode.add_argument("--status", action="store_true", help="只读查看各 AI 宿主的检测与安装状态")
    setup_mode.add_argument("--uninstall", action="store_true", help="按 SHA-256 台账安全卸载，保留用户改过的文件")
    setup_cmd.add_argument("--dry-run", action="store_true", help="仅预览将写入或移除的路径，不改动磁盘")
    setup_cmd.add_argument("--force", action="store_true", help="允许覆盖已有非台账文件")
    setup_cmd.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    alerts = commands.add_parser("alerts")
    alerts.add_argument("task", type=Path, nargs="?", default=None)
    alerts.add_argument("--limit", type=positive_integer, default=20)
    alerts.add_argument("--deliver", action="store_true", help="向 HARNESS_WEBHOOK_URL 投递未发送的告警")
    preflight = commands.add_parser("preflight")
    preflight.add_argument("task", type=Path, nargs="?", default=None)
    preflight.add_argument("--ref", default="HEAD")
    preflight.add_argument("--github-summary", action="store_true", help="输出 GitHub Actions Step Summary（同步保存 github-summary.md）")
    verify = commands.add_parser("verify")
    verify.add_argument("run_dir", type=Path)
    verify.add_argument("--url", required=True)
    verify.add_argument("--environment", required=True)
    verify.add_argument("--document")
    verify.add_argument("--assertions", type=Path, help="声明式业务断言 JSON 文件路径")
    verify.add_argument("--samples", type=positive_integer, default=1, help="金丝雀连续采样次数")
    verify.add_argument("--interval", type=non_negative_float, default=0.0, help="多次采样间隔秒数")
    verify.add_argument("--github-summary", action="store_true", help="输出 GitHub Actions Step Summary（同步保存 github-summary.md）")
    investigate_cmd = commands.add_parser("investigate")
    investigate_cmd.add_argument("run_dir", type=Path)
    investigate_cmd.add_argument("--provider", choices=["codex", "deepseek"])
    investigate_cmd.add_argument("--max-steps", type=positive_integer, default=4, help="只读调查最大步骤数")
    schedule = commands.add_parser("schedule")
    schedule.add_argument("registry", type=Path)
    behavior = schedule.add_mutually_exclusive_group()
    behavior.add_argument("--once", action="store_true", help="立即执行所有启用项后退出")
    behavior.add_argument("--preview", action="store_true", help="仅显示下一次执行时间")
    schedule.add_argument("--allow-repair", action="store_true", help="允许配置中显式启用的自动修复")
    schedule.add_argument("--allow-notify", action="store_true", help="允许配置中显式启用的告警投递")
    auto = commands.add_parser("auto")
    auto.add_argument("requirement")
    source = auto.add_mutually_exclusive_group()
    source.add_argument("--project", type=Path, default=Path.cwd())
    source.add_argument("--task", type=Path)
    auto.add_argument("--provider", choices=["codex", "deepseek"], default="codex")
    auto.add_argument("--model")
    auto.add_argument("--review-provider", choices=["codex", "deepseek"])
    auto.add_argument("--review-model")
    auto.add_argument("--retries", type=int, default=2, choices=range(6))
    auto.add_argument("--router", type=Path)
    resume = commands.add_parser("resume")
    resume.add_argument("job", type=Path)
    resume.add_argument("--router", type=Path)
    resume.add_argument("--retries", type=int, choices=range(6), default=2)
    resume.add_argument("--provider", choices=["codex", "deepseek"])
    resume.add_argument("--review-provider", choices=["codex", "deepseek"])
    epic = commands.add_parser("epic")
    epic.add_argument("requirement")
    targets = epic.add_mutually_exclusive_group()
    targets.add_argument("--project", type=Path, default=Path.cwd())
    targets.add_argument("--task", type=Path)
    epic.add_argument("--plan-only", action="store_true")
    follow = commands.add_parser("epic-resume")
    follow.add_argument("root", type=Path)
    board = commands.add_parser("board")
    board.add_argument("root", type=Path)
    board.add_argument("view", choices=["status", "next", "trace", "lint"], default="status", nargs="?")
    for command in (epic, follow):
        command.add_argument("--provider", choices=["codex", "deepseek"])
        command.add_argument("--review-provider", choices=["codex", "deepseek"])
        command.add_argument("--router", type=Path)
        command.add_argument("--retries", type=int, choices=range(6), default=2)
    for command in (auto, resume, epic, follow):
        command.add_argument("--fallback-provider", choices=["codex", "deepseek"],
                             help="仅在服务限流或过载时允许切换到此提供商")
        command.add_argument("--max-calls", type=positive_integer, help="累计模型请求次数上限")
        command.add_argument("--token-limit", type=positive_integer, help="已知 Token 总量达到阈值后停止派发")
        command.add_argument("--deadline", type=positive_integer, help="本次模型调用时间预算（秒）")
        command.add_argument("--retry-wait", type=positive_integer, help="本次共享的限流等待预算（秒）")
    jobs = commands.add_parser("jobs")
    jobs.add_argument("--project", type=Path, default=Path.cwd())
    jobs.add_argument("--limit", type=positive_integer, help="只统计或显示最近 N 个任务")
    jobs.add_argument("--stats", action="store_true", help="汇总跨任务调用次数、Token 与阻塞统计")
    jobs.add_argument("--json", action="store_true", help="与 --stats 配合以 JSON 格式输出")
    audit_cmd = commands.add_parser("audit")
    audit_cmd.add_argument("job", type=Path)
    init = commands.add_parser("init")
    init.add_argument("--project", type=Path, default=Path.cwd())
    init.add_argument("--requirement", default=None)
    init.add_argument("--include", action="append", default=None)
    init.add_argument("--test", action="append", default=[])
    init.add_argument("--file", action="append", default=[])
    init.add_argument("--with-release", action="store_true", help="同时生成 release 构建配置与 assertions.json 模板（L2）")
    init.add_argument("--with-schedule", action="store_true", help="同时生成 schedule.json 巡检模板（L3）")
    init.add_argument("--skill", action="store_true", help="导出可供 Coding Agent 使用的 .harness/SKILL.md")
    init.add_argument("task", type=Path, nargs="?", default=Path("tasks/harness.json"))
    init.add_argument("command", nargs="*")
    check = commands.add_parser("run")
    check.add_argument("task", type=Path, nargs="?", default=None, help="任务清单路径或项目目录（省略时自动推断当前目录）")
    check.add_argument("--ref", help="从 Git 提交导出源码，默认使用工作区")
    check.add_argument("--changes", action="store_true", help="同步扫描当前未推送/未提交 Git 改动的门禁风险与受影响调用方")
    check.add_argument("--github-summary", action="store_true", help="输出 GitHub Actions Step Summary（同步保存 github-summary.md）")
    show = commands.add_parser("history")
    show.add_argument("task", type=Path, nargs="?", default=None)
    show.add_argument("--limit", type=positive_integer, help="只显示最近 N 次运行")
    show.add_argument("--stats", action="store_true", help="汇总该任务历史通过率、拦截率、耗时与审查阻断")
    show.add_argument("--json", action="store_true", help="与 --stats 配合以 JSON 格式输出")
    for name, desc_text in [
        ("plan", "冻结需求、输入基准及验收条件"),
        ("status", "检查当前进度与下一步"),
        ("implement", "应用限定范围的 Git 补丁并测试"),
        ("review", "生成审查工作单或登记审查结论"),
        ("accept", "复核当前版本、运行和审查后验收"),
        ("watch", "定期巡检，默认执行一次"),
        ("repair", "关联失败记录、应用补丁并复测"),
    ]:
        action = commands.add_parser(name, description=desc_text)
        if name in {"implement", "repair"}:
            action.add_argument("task", type=Path)
            action.add_argument("patch", type=Path)
        else:
            action.add_argument("task", type=Path, nargs="?", default=None)
        if name == "plan":
            action.add_argument("--router", type=Path, help="可信的本地路由脚本")
        if name == "review":
            action.add_argument("--verdict", choices=["approve", "changes"])
            action.add_argument("--note")
            action.add_argument("--reviewer", default="self")
            action.add_argument("--provider", choices=["codex", "deepseek"], help="启用外部独立裁判自动审查")
            action.add_argument("--model", help="外部独立裁判使用的模型名称")
        if name == "watch":
            action.add_argument("--auto-repair", action="store_true", help="按本轮真实测试失败发起一次自动修复")
            action.add_argument("--provider", choices=["codex", "deepseek"], default="codex")
            action.add_argument("--router", type=Path)
            action.add_argument("--count", type=int, default=1, help="0 持续运行")
            action.add_argument("--interval", type=int, default=300, help="间隔秒数")
    args = parser.parse_args()
    try:
        if args.action in ("auto", "resume", "epic", "epic-resume"):
            from .budget import Limits
            from .providers import Provider
            limits = Limits(args.max_calls, args.token_limit, args.deadline, args.retry_wait or 0)
            fallback = Provider(args.fallback_provider) if args.fallback_provider else None
        if args.action == "doctor":
            from .doctor import diagnose, format_report
            report = diagnose(args.task, cwd=Path.cwd())
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                print(format_report(report))
            ok = bool(report["ready"] and (not args.task or (report["task"] and report["task"]["ok"])))
            return 0 if ok else 1
        if args.action == "board":
            from .epic import tickets
            print(json.dumps(tickets(args.root.resolve(), args.view), ensure_ascii=False, indent=2))
            return 0
        if args.action in ("epic", "epic-resume"):
            from .agents import job_dir, task_for
            from .epic import execute
            if args.action == "epic":
                task = task_for(args.project, args.task, args.requirement)
                root = Path(task["project"]) / ".harness" / "epics" / job_dir(Path(task["project"])).name
                info = {}
            else:
                task = None
                root = args.root.resolve()
                info = read(root / "epic.json")
            provider = Provider(args.provider or info.get("provider", "codex"))
            reviewer = Provider(args.review_provider or info.get("reviewer", provider.name))
            print(root, flush=True)
            print(execute(root, provider, reviewer, task=task, limits=limits, fallback=fallback,
                          retries=args.retries, router=args.router, plan_only=getattr(args, "plan_only", False)))
            return 0
        if args.action == "preflight":
            from .release import preflight
            path, _ = _resolve_cli_task(args.task, args.action)
            row, out = preflight(path, args.ref)
            if args.github_summary or os.environ.get("HARNESS_GITHUB_SUMMARY") == "1":
                from .summary import render_github_summary, write_github_summary
                write_github_summary(render_github_summary(row, out, kind="preflight"), out=out)
            print(row["status"], row["detail"], out / "preflight.md")
            return int(row["status"] != "BUILT")
        if args.action == "verify":
            from .release import verify_instance
            if not args.document and not args.assertions:
                raise ValueError("verify 需要指定 --document 或 --assertions")
            assertions = read(args.assertions.resolve()) if args.assertions else None
            row, out = verify_instance(
                args.run_dir.resolve(), args.url, args.environment, args.document,
                assertions=assertions, samples=args.samples, interval=args.interval,
            )
            if args.github_summary or os.environ.get("HARNESS_GITHUB_SUMMARY") == "1":
                from .summary import render_github_summary, write_github_summary
                write_github_summary(render_github_summary(row, out, kind="verify"), out=out)
            print(row["status"], row["detail"], out / "report.md")
            return int(row["status"] != "PASS")
        if args.action == "investigate":
            from .investigation import investigate
            from .providers import Provider
            path = args.run_dir.resolve()
            investigate(path, Provider(args.provider) if args.provider else None, max_steps=args.max_steps)
            print(path / "diagnosis.md")
            return 0
        if args.action == "schedule":
            from .scheduler import SchedulerManager
            manager = SchedulerManager(args.registry, allow_repair=args.allow_repair, allow_notify=args.allow_notify)
            if args.preview:
                print(json.dumps(manager.preview(), ensure_ascii=False, indent=2))
                return 0
            return manager.run(once=args.once)
        if args.action == "audit":
            from .audit import audit
            print("PASS", audit(args.job.resolve()))
            return 0
        if args.action == "setup":
            from .hosts import format_status, hosts_status, install_hosts, uninstall_hosts
            if args.status:
                report = hosts_status(project=args.project)
                print(json.dumps(report, ensure_ascii=False, indent=2) if args.json else format_status(report))
                return 0
            if args.uninstall:
                out = uninstall_hosts(args.host or None, scope=args.scope, project=args.project, dry_run=args.dry_run)
            else:
                out = install_hosts(
                    args.host or ["auto"], scope=args.scope, project=args.project,
                    pointer=args.pointer, dry_run=args.dry_run, force=args.force,
                )
            if args.json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                prefix = "[dry-run] " if args.dry_run else ""
                for item in out["results"]:
                    extra = f" ({item['reason']})" if item.get("reason") else ""
                    print(f"{prefix}{item['action']:18s} [{item['host']}:{item['kind']}] {item['path']}{extra}")
            return 0
        if args.action == "jobs":
            if args.stats:
                from .metrics import format_jobs_stats, summarize_jobs
                stats = summarize_jobs(args.project, limit=args.limit)
                print(json.dumps(stats, ensure_ascii=False, indent=2) if args.json else format_jobs_stats(stats))
                return 0
            for number, state in enumerate(sorted((args.project / ".harness/jobs").glob("*/team.json"), reverse=True), 1):
                row = read(state)
                print(state.parent.name, row["status"], row["requirement"].splitlines()[0][:100])
                if number == args.limit:
                    break
            return 0
        if args.action == "resume":
            from .agents import Team, job_dir
            from .providers import Provider
            old = args.job.resolve()
            task = checked(read(old / "task.json"))
            info = read(old / "team.json")
            root = job_dir(Path(task["project"]))
            provider = Provider(args.provider or info["provider"], None if args.provider else info.get("model"))
            reviewer = Provider(args.review_provider or info["reviewer"],
                                None if args.review_provider else info.get("review_model"))
            print(root, flush=True)
            print(Team(root, provider, reviewer).start(task, args.retries, args.router, old,
                                                      limits=limits, fallback=fallback))
            return 0
        if args.action == "auto":
            from .agents import Team, job_dir, task_for
            from .providers import Provider
            template = args.task
            if not template and args.project.resolve() == Path(__file__).resolve().parent.parent:
                default = args.project / "tasks/self.json"
                if default.is_file():
                    template = default
            task = task_for(args.project, template, args.requirement)
            root = job_dir(Path(task["project"]))
            provider = Provider(args.provider, args.model)
            reviewer = Provider(args.review_provider or args.provider, args.review_model or (
                args.model if not args.review_provider else None))
            print(root, flush=True)
            print(Team(root, provider, reviewer).start(task, args.retries, args.router,
                                                      limits=limits, fallback=fallback))
            return 0
        if args.action == "init":
            path = args.task.resolve()
            project = args.project.resolve()
            command = args.command[1:] if args.command and args.command[0] == "--" else list(args.command)
            if args.include or command:
                try:
                    root = os.path.relpath(project, path.parent)
                except ValueError:
                    root = str(project)
                task = checked(dict(
                    project=root,
                    requirement=args.requirement,
                    include=args.include or [],
                    required_files=args.file,
                    required_tests=args.test,
                    command=command,
                ))
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf8") as f:
                    print(json.dumps(task, ensure_ascii=False, indent=2), file=f)
                print(path)
            else:
                from .bootstrap import (
                    export_skill,
                    generate_assertions_template,
                    generate_schedule_template,
                    infer_project_task,
                )
                task = infer_project_task(
                    project,
                    requirement=args.requirement or "固化项目验收基线与回归检查",
                    task_parent=path.parent,
                    with_release=args.with_release,
                )
                if args.file:
                    task["required_files"] = args.file
                if args.test:
                    task["required_tests"] = args.test
                task = checked(task)
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("x", encoding="utf8") as f:
                    print(json.dumps(task, ensure_ascii=False, indent=2), file=f)
                print(path)
                if args.with_release:
                    assertions_path = path.parent / "assertions.json"
                    if not assertions_path.exists():
                        assertions_path.write_text(
                            json.dumps(generate_assertions_template(), ensure_ascii=False, indent=2) + "\n",
                            encoding="utf8",
                        )
                    print(assertions_path)
                if args.with_schedule:
                    schedule_path = path.parent / "schedule.json"
                    if not schedule_path.exists():
                        schedule_path.write_text(
                            json.dumps(generate_schedule_template(path, schedule_path), ensure_ascii=False, indent=2) + "\n",
                            encoding="utf8",
                        )
                    print(schedule_path)
                if args.skill:
                    skill_path = export_skill(project / ".harness" / "SKILL.md", overwrite=True)
                    print(skill_path)
            return 0
        if args.action in {"implement", "repair"}:
            path, resolve_kind = args.task.resolve(), "explicit"
        else:
            path, resolve_kind = _resolve_cli_task(args.task, args.action)
        if args.action == "alerts":
            from .alerts import deliver, overview
            flow = Workflow(path)
            if args.deliver:
                print("已投递", deliver(flow, args.limit))
            print(json.dumps(overview(flow, args.limit), ensure_ascii=False, indent=2))
            return 0
        if args.action == "history":
            base_dir = path.parent / ".harness" / path.name
            if args.stats:
                from .metrics import format_task_stats, summarize_task_history
                stats = summarize_task_history(base_dir, limit=args.limit)
                print(json.dumps(stats, ensure_ascii=False, indent=2) if args.json else format_task_stats(stats))
                return 0
            for number, row in enumerate(history(base_dir), 1):
                print(row["id"], row["source"], row["status"], row["detail"])
                if number == args.limit:
                    break
        elif args.action == "run":
            if resolve_kind in {"auto-created", "existing-default"}:
                flow = Workflow(path)
                if not (flow.folder / "plan.md").exists():
                    flow.plan()
            result, out = run(path, args.ref, scan_changes=bool(getattr(args, "changes", False)))
            if getattr(args, "github_summary", False) or os.environ.get("HARNESS_GITHUB_SUMMARY") == "1":
                from .summary import render_github_summary, write_github_summary
                write_github_summary(render_github_summary(result, out, kind="run"), out=out)
            print(result["status"], result["detail"])
            print(out / "report.md")
            return 0 if result["status"] == "PASS" else 1
        else:
            flow = Workflow(path)
            if args.action == "plan":
                print(flow.plan(args.router))
            elif args.action == "status":
                print(*flow.status())
            elif args.action == "review":
                if args.model and not args.provider:
                    raise ValueError("--model 需要配合 --provider 使用")
                if args.provider:
                    from .providers import Provider
                    guide = flow.review(args.verdict, args.note, args.reviewer,
                                        provider=Provider(args.provider, args.model))
                    rec = read(guide.parent / "review.json")
                    print(rec["verdict"], rec["reviewer"], guide)
                    return int(rec["verdict"] != "approve")
                print(flow.review(args.verdict, args.note, args.reviewer))
            elif args.action == "accept":
                print(flow.accept())
            elif args.action == "watch":
                failed = False
                for row, out in flow.watch(args.count, args.interval):
                    print(row["status"], row["detail"], out / "report.md", flush=True)
                    if args.auto_repair and row["status"] == "COMMAND_FAILED" and row["occurrences"] == 1:
                        from .monitor import repair_incident
                        from .providers import Provider
                        row, out = repair_incident(flow, out, Provider(args.provider), args.router)
                        print("复测", row["status"], out / "report.md", flush=True)
                    failed |= row["status"] != "PASS"
                return int(failed)
            else:
                result, out = flow.patch(args.patch, args.action == "repair")
                print(result["status"], result["detail"], out / "report.md")
                return int(result["status"] != "PASS")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(exc, file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
