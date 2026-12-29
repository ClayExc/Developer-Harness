"""跨会话研发流程。开发者或 Codex 编写补丁和审查意见，程序核对证据。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import sleep
from typing import Any

from . import acceptance, context, diffing, guard, recovery
from .convergence import ReviewLedger, validate_plan_ledger
from .integrations import ASSETS, route
from .runner import checked, evidence_files, fingerprint, history, read, run, save
from .source import prepare, relative
from .verdict import parse_verdict
from .workspace import revisions


def now():
    return datetime.now(timezone.utc).isoformat()


def snapshot(task, repo, ref=None):
    record = {}
    if "repositories" in task:
        record["revisions"] = revisions(task, repo)
    with TemporaryDirectory(prefix="harness-check-") as tmp:
        missing = prepare(task, repo, ref, Path(tmp) / "work", record)
    return record, missing


def _read_principles(repo):
    path = repo / "产品守则.md"
    try:
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()) or not path.is_file():
            return None
        resolved = path.resolve()
        if not resolved.is_relative_to(repo.resolve()):
            return None
        text = resolved.read_text(encoding="utf8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def _summarize_principles(text, limit=1500):
    """Keep short guardrails verbatim; condense long constitutions for 30-second review scans."""
    if len(text) <= limit:
        return text
    picked = []
    size = 0
    for line in text.splitlines():
        s = line.strip()
        if not s or s == "---":
            continue
        if s.startswith(("# ", "## ", "### ", "> ", "**")):
            if size + len(line) + 1 > limit - 120:
                break
            picked.append(line)
            size += len(line) + 1
    body = "\n".join(picked).strip() if picked else text[: limit - 120].rstrip()
    return body + "\n\n（已按审查要点精简，完整全文见项目根目录 `产品守则.md`）"


def render_plan(task, base, policy):
    template = (ASSETS / "plan-template.md").read_text(encoding="utf8")
    criteria = acceptance.validate_acceptance(task.get("acceptance", []))
    acceptance_lines = [
        f"[{item['id']}] {item['title']}" if item["structured"] else item["title"]
        for item in criteria
    ]
    fields = {
        "Intent": task["requirement"],
        "Boundaries & Constraints": "源码范围 " + "、".join(task["include"]),
        "Code Map": "\n".join("- " + name for name in sorted(base["files"])),
        "Tasks & Acceptance": "\n".join("- " + item for item in
            [*task.get("required_files", []), *task.get("required_tests", []),
             *acceptance_lines, "检查命令成功，证据有效并完成审查"]),
        "Verification": subprocess.list2cmdline(task["command"]),
    }
    reasons = policy.get("reasons") or []
    flow_line = f"流程 {policy['provider']} / {policy['tier']}"
    if reasons:
        flow_line += f"（{'；'.join(str(r) for r in reasons)}）"
    header = [f"# {task['requirement']}", f"基准 {base.get('commit') or '工作区'}", flow_line]
    for repo, commit in base.get("revisions", {}).items():
        header.append(f"- {repo} · {commit} · {subprocess.list2cmdline(task['repositories'][repo])}")
    for heading in re.findall(r"^## (.+)$", template, re.M):
        if heading in fields:
            header.extend(["## " + heading, fields[heading]])
    plan_acc_md = acceptance.format_plan_acceptance_markdown(task.get("acceptance", []))
    if plan_acc_md:
        header.append(plan_acc_md.rstrip("\n"))
    return "\n\n".join(header) + "\n"


class Workflow:
    def __init__(self, path):
        self.path = path.resolve()
        self.task = checked(read(self.path))
        self.repo = (self.path.parent / self.task["project"]).resolve()
        self.base = self.path.parent / ".harness" / self.path.name
        self.key = fingerprint(self.task)
        self.folder = self.base / "plans" / self.key

    def plan(self, router=None):
        plan = self.folder / "plan.md"
        if plan.exists():
            return plan
        baseline, missing = snapshot(self.task, self.repo)
        policy = route(self.task, router)
        self.folder.mkdir(parents=True, exist_ok=True)
        save(self.folder / "baseline.json", dict(**baseline, missing=missing, route=policy, at=now()))
        diffing.save_baseline_files(self.repo, baseline["files"], self.folder / "baseline-files")
        save(self.folder / "task.json", self.task)
        plan.write_text(render_plan(self.task, baseline, policy), encoding="utf8")
        return plan

    def latest(self):
        if not (self.folder / "plan.md").exists():
            raise ValueError("请先为当前任务配置执行 plan")
        result = next(history(self.base), None)
        if not result or result["task_id"] != self.key or result["project"] != str(self.repo):
            raise ValueError("请按当前任务配置重新 run")
        return result, self.base / result["id"]

    def _read_last_review(self):
        last_review_path = self.folder / "last-review.json"
        if not last_review_path.exists():
            return None
        if last_review_path.is_symlink() or not last_review_path.is_file():
            raise ValueError("计划审查检查点 last-review.json 无效")
        try:
            data = read(last_review_path)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"计划审查检查点 last-review.json 已损坏: {exc}") from None
        if not isinstance(data, dict):
            raise ValueError("计划审查检查点 last-review.json 格式无效")
        return data

    def _verify_contracts_state(self, result, out):
        if "contracts_fingerprint" not in result:
            return
        pre_fp = result.get("contracts_fingerprint")
        cur_contracts, cur_cfp = acceptance.load_contracts_strict(acceptance.contracts_path(self.repo))
        acc_path = out / "acceptance.json"
        if not acc_path.exists():
            if cur_cfp != pre_fp:
                if any(
                    isinstance(c, dict) and c.get("accepted_run") == result["id"]
                    for c in cur_contracts.values()
                ):
                    raise ValueError(
                        "历史业务契约已写入本轮记录但缺少 acceptance.json（疑似写入中断），请核对 .harness/contracts.json 后重新执行检查"
                    )
                raise ValueError("历史业务契约已变化，需要重新执行检查")
            return
        if acc_path.is_symlink() or not acc_path.is_file():
            raise ValueError("验收记录 acceptance.json 无效")
        try:
            acc_data = read(acc_path)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"验收记录 acceptance.json 已损坏: {exc}") from None
        if not isinstance(acc_data, dict):
            raise ValueError("验收记录 acceptance.json 格式无效")
        review_path = out / "review.json"
        if not review_path.is_file():
            raise ValueError("缺少本轮审查记录，无法校验已验收的契约转换")
        try:
            review_data = read(review_path)
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"本轮审查记录已损坏: {exc}") from None
        expected_binding = fingerprint(result)
        if (
            acc_data.get("status") != "ACCEPTED"
            or acc_data.get("run_id") != result["id"]
            or acc_data.get("task_id") != self.key
            or acc_data.get("review") != review_data
            or review_data.get("verdict") != "approve"
            or review_data.get("binding") != expected_binding
        ):
            raise ValueError("验收记录与当前运行或审查绑定不一致，请重新核验")
        transition = acc_data.get("contracts_transition")
        if transition is not None:
            if not isinstance(transition, dict):
                raise ValueError("验收记录中的契约转换信息格式无效")
            rec_ids = transition.get("recorded_ids")
            if (
                transition.get("before_fingerprint") != pre_fp
                or transition.get("run_id") != result["id"]
                or transition.get("binding") != expected_binding
                or not isinstance(rec_ids, list)
                or cur_cfp != transition.get("after_fingerprint")
            ):
                raise ValueError("历史业务契约已变化，需要重新执行检查")
            for cid in rec_ids:
                entry = cur_contracts.get(cid)
                if not isinstance(entry, dict) or entry.get("accepted_run") != result["id"]:
                    raise ValueError("历史业务契约已变化，需要重新执行检查")
            return
        if cur_cfp != pre_fp:
            raise ValueError("历史业务契约已变化，需要重新执行检查")

    def current(self, result):
        out = self.base / result["id"]
        if evidence_files(out) != result.get("evidence"):
            raise ValueError("本轮证据已缺失或改变，请重新执行检查")
        ref = None if result["source"] == "工作区快照" else result["source"]
        state, missing = snapshot(self.task, self.repo, ref)
        if state.get("revisions") != result.get("revisions"):
            raise ValueError("子仓库版本已变化，需要重新执行检查")
        if missing or state["files"] != result.get("files") or state.get("commit") != result.get("commit"):
            raise ValueError("源码或版本已变化，需要重新执行检查")
        if fingerprint(read(self.path)) != result["task_id"]:
            raise ValueError("任务已变更，需要重新制定计划")
        self._verify_contracts_state(result, out)

    def _validate_approval_gate(
        self,
        result,
        out,
        *,
        guard_report=None,
        incomplete_reason=None,
        acc_summary=None,
        contracts_summary=None,
        review_record=None,
        for_manual_approve=False,
        fresh_ledger_fp=None,
    ):
        if result["status"] != "PASS":
            raise ValueError("未通过的运行不能批准" if for_manual_approve else "本轮测试未通过")
        self.current(result)
        if incomplete_reason:
            raise ValueError("审查证据不足（INCOMPLETE）：" + incomplete_reason)
        if guard_report is None:
            patch_file = out / "change.patch"
            if not patch_file.is_file():
                patch_file = out / "review.patch"
            readonly = self.task.get("readonly_files", ())
            if patch_file.is_file():
                patch_text = patch_file.read_text(encoding="utf8", errors="replace")
                guard_report = guard.scan_diff(patch_text, protected_files=readonly)
            else:
                baseline_path = self.folder / "baseline.json"
                if baseline_path.is_file():
                    base_files = read(baseline_path).get("files", {})
                    cur_files = result.get("files", {})
                    chg = sorted(
                        p for p in base_files.keys() | cur_files.keys()
                        if base_files.get(p) != cur_files.get(p)
                    )
                    blocks = guard.scan_paths(chg, readonly)
                    guard_report = {"blocking": blocks, "summary": f"阻断 {len(blocks)} 项" if blocks else ""}
        if isinstance(guard_report, dict) and guard_report.get("blocking"):
            raise ValueError("变更门禁存在阻断项，不能批准：" + str(guard_report.get("summary") or ""))
        eff_acc = acc_summary if acc_summary is not None else result.get("acceptance")
        if isinstance(eff_acc, dict) and eff_acc.get("has_structured"):
            if eff_acc.get("structured_failed") or eff_acc.get("structured_unverified"):
                raise ValueError("需求验收条件未全部通过或缺少证据，不能批准")
        eff_contracts = contracts_summary if contracts_summary is not None else result.get("contracts")
        if isinstance(eff_contracts, dict) and eff_contracts.get("failed"):
            raise ValueError("本次改动破坏了已验收的历史业务契约")
        if isinstance(eff_contracts, dict) and eff_contracts.get("unverified"):
            raise ValueError("范围内历史业务契约存在未验证项，不能整体验收通过")
        last_review = self._read_last_review()
        if for_manual_approve:
            existing_rev_path = out / "review.json"
            if existing_rev_path.is_file():
                try:
                    existing_rev = read(existing_rev_path)
                except (OSError, ValueError, TypeError) as exc:
                    raise ValueError(f"当前审查记录已损坏: {exc}") from None
                if isinstance(existing_rev, dict) and existing_rev.get("verdict") == "changes":
                    raise ValueError("当前运行存在未解决的审查阻塞（changes），禁止用手动批准覆盖，请修复并重新运行后复审")
            if (
                isinstance(last_review, dict)
                and last_review.get("verdict") == "changes"
                and last_review.get("files") == result.get("files")
            ):
                raise ValueError("自上次审查要求修改后源码未发生变化，不能手动批准")
        if fresh_ledger_fp is not None:
            return validate_plan_ledger(
                self.folder,
                require_present=True,
                expected_fp=fresh_ledger_fp,
                last_review=None,
                allow_open=False,
            )
        expected_fp = review_record.get("ledger_fingerprint") if isinstance(review_record, dict) else None
        return validate_plan_ledger(
            self.folder,
            require_present=bool(expected_fp),
            expected_fp=expected_fp,
            last_review=last_review,
            allow_open=False,
        )

    def status(self):
        if not (self.folder / "plan.md").exists():
            return "待计划", self.path
        result = next(history(self.base), None)
        if not result or result["task_id"] != self.key:
            return "待执行", self.folder / "plan.md"
        out = self.base / result["id"]
        if result["status"] != "PASS":
            return "待修复 " + result["status"], out / "report.md"
        try:
            self.current(result)
        except ValueError as exc:
            return str(exc), out / "report.md"
        if not (out / "review.json").exists():
            return "待审查", out / "report.md"
        try:
            review = read(out / "review.json")
        except (OSError, ValueError, TypeError) as exc:
            return f"审查记录已损坏: {exc}", out / "review.json"
        if review["verdict"] != "approve":
            return "审查要求修改", out / "review.json"
        if review["binding"] != fingerprint(result):
            return "审查依据已变化", out / "review.json"
        try:
            last_review = self._read_last_review()
            validate_plan_ledger(
                self.folder,
                require_present=bool(review.get("ledger_fingerprint")),
                expected_fp=review.get("ledger_fingerprint"),
                last_review=last_review,
                allow_open=False,
            )
        except ValueError as exc:
            return str(exc), out / "review.json"
        if (out / "acceptance.json").exists():
            return "已验收", out / "acceptance.json"
        return "待验收", out / "review.json"

    def _save_review_checkpoint(
        self,
        result,
        verdict,
        changed,
        *,
        ledger_established=None,
        ledger_fingerprint=None,
    ):
        prev = None
        last_path = self.folder / "last-review.json"
        if last_path.is_file():
            try:
                prev = read(last_path)
            except (OSError, ValueError, TypeError):
                prev = None
        established = bool(
            ledger_established
            or (isinstance(prev, dict) and prev.get("ledger_established"))
        )
        eff_fp = (
            ledger_fingerprint
            if ledger_fingerprint is not None
            else (prev.get("ledger_fingerprint") if isinstance(prev, dict) else None)
        )
        payload = dict(
            run_id=result["id"],
            verdict=verdict,
            files=result.get("files", {}),
            changed=list(changed),
            at=now(),
        )
        if established:
            payload["ledger_established"] = True
        if eff_fp is not None:
            payload["ledger_fingerprint"] = eff_fp
        save(last_path, payload)
        snap_dir = self.folder / "last-review-files"
        if verdict == "changes":
            diffing.replace_snapshot_dir(self.repo, result.get("files", {}), snap_dir)
        elif snap_dir.exists() and not diffing._is_link(snap_dir):
            shutil.rmtree(snap_dir)

    def review(self, verdict=None, note=None, reviewer="self", *, provider=None):
        if verdict and provider is not None:
            raise ValueError("自动独立审查不能与手动 --verdict 同用")
        result, out = self.latest()
        baseline = read(self.folder / "baseline.json")
        diff_info = diffing.capture_diff(
            self.repo,
            self.task,
            baseline_dir=self.folder / "baseline-files",
            baseline_files=baseline["files"],
            current_files=result.get("files", {}),
            existing_patch=out / "change.patch",
            baseline_commit=baseline.get("commit"),
        )
        changed = diff_info["changed"]
        patch_text = diff_info["diff"] or None
        incomplete_reason = diff_info["incomplete_reason"]
        diff_link = None
        if patch_text:
            if diff_info["source"] == "change.patch":
                diff_link = "[变更差异](change.patch)"
            else:
                (out / "review.patch").write_text(patch_text, encoding="utf8")
                diff_link = "[变更差异](review.patch)"
        prev_run_id = None
        inc_changed = []
        inc_patch = None
        inc_link = None
        last_review_path = self.folder / "last-review.json"
        if last_review_path.is_file():
            try:
                last_review = read(last_review_path)
            except (OSError, ValueError):
                last_review = None
            if (isinstance(last_review, dict)
                    and last_review.get("verdict") == "changes"
                    and last_review.get("run_id") != result["id"]
                    and isinstance(last_review.get("files"), dict)):
                inc_info = diffing.capture_incremental_diff(
                    self.repo,
                    self.folder / "last-review-files",
                    last_review["files"],
                    result.get("files", {}),
                )
                prev_run_id = last_review.get("run_id")
                inc_changed = inc_info["changed"]
                if inc_info["diff"]:
                    inc_patch = inc_info["diff"]
                    (out / "incremental.patch").write_text(inc_patch, encoding="utf8")
                    inc_link = "[本轮修复增量差异](incremental.patch)"
        readonly = self.task.get("readonly_files", ())
        if patch_text:
            guard_report = guard.scan_diff(patch_text, protected_files=readonly)
        else:
            path_blocks = guard.scan_paths(changed, readonly)
            tags = sorted({item["tag"] for item in path_blocks})
            guard_report = {
                "blocking": path_blocks,
                "warnings": [],
                "tags": tags,
                "summary": f"阻断 {len(path_blocks)} 项（{', '.join(tags)}）" if path_blocks else "未发现阻断项或风险信号",
            }
        guard_md = guard.format_markdown(guard_report)
        ctx = context.assemble_context(
            self.repo,
            self.task,
            result.get("files", {}),
            role="reviewer",
            changed_files=inc_changed or changed,
            base_dir=self.base,
            plan_dir=self.folder,
        )
        ctx_md = context.format_context_markdown(ctx)
        effective = route(self.task, changed_files=changed, guard_report=guard_report)
        base_route = baseline.get("route") or {}
        if base_route.get("provider") == "external" and effective["tier"] != "STRICT":
            effective_route = base_route
        else:
            effective_route = effective
        route_reasons = effective_route.get("reasons") or []
        tier_line = f"审查分级 {effective_route['tier']}" + (
            f"（{'；'.join(str(r) for r in route_reasons)}）" if route_reasons else ""
        )
        acc_summary = result.get("acceptance")
        if acc_summary is None and self.task.get("acceptance"):
            acc_summary = acceptance.evaluate_acceptance(self.task, result, out)
        acc_md = acceptance.format_acceptance_markdown(acc_summary)
        contracts_summary = result.get("contracts")
        if contracts_summary is None:
            contracts_summary = acceptance.evaluate_contracts(self.repo, self.task, result, out)
        contracts_md = acceptance.format_contracts_markdown(contracts_summary)
        active_diff_text = inc_patch if inc_patch else (patch_text or "")
        active_cap = 10000 if inc_patch else diffing.DEFAULT_REVIEW_DIFF_CHARS
        active_coverage = diffing.pack_diff_for_review(
            active_diff_text,
            max_chars=active_cap,
            guard_report=guard_report,
            priority_files=inc_changed or changed,
        )
        diff_cov_md = diffing.format_diff_coverage_markdown(active_coverage)
        guide = out / "review.md"
        parts = ["# 审查工作单", self.task["requirement"], f"运行 {result['id']} · {result['status']}",
                 tier_line, "[测试报告](report.md)", f"[计划](../plans/{self.key}/plan.md)"]
        if inc_link:
            parts.append(inc_link)
        if diff_link:
            parts.append(diff_link)
        if incomplete_reason:
            parts.append(f"> 审查证据不足（INCOMPLETE）：{incomplete_reason}")
        if diff_cov_md:
            parts.append(diff_cov_md.rstrip("\n"))
        if acc_md:
            parts.append(acc_md.rstrip("\n"))
        if contracts_md:
            parts.append(contracts_md.rstrip("\n"))
        if prev_run_id and inc_changed:
            parts.extend([f"本轮修复受影响文件（对照上次审查 {prev_run_id}）", *inc_changed])
        parts.extend(["对照计划起点发生变化的文件" if changed else "未发现输入文件变化", *changed])
        if guard_md:
            parts.append(guard_md.rstrip("\n"))
        if ctx_md:
            parts.append(ctx_md.rstrip("\n"))
        principles = _read_principles(self.repo)
        review_principles = _summarize_principles(principles) if principles else None
        if review_principles:
            parts.append("## 产品守则核对\n\n来源：`产品守则.md`\n\n" + review_principles)
        for lens, marker in (("verification-gap", "## Sequence"), ("edge-case-hunter", "**Inputs:")):
            if lens == "edge-case-hunter" and effective_route["tier"] == "LIGHT":
                continue
            raw_lens = (ASSETS / (lens + ".md")).read_text(encoding="utf8")
            parts.append(raw_lens.split(marker, 1)[0].strip() + f"\n\n（完整审查指南见内置资产 `harness/assets/{lens}.md`）")
        guide.write_text("\n\n".join(parts), encoding="utf8")
        if provider is not None:
            if result["status"] != "PASS":
                raise ValueError("未通过的运行不能自动审查")
            self.current(result)
            if (out / "acceptance.json").exists():
                raise ValueError("验收已归档，请重新 run")
            if incomplete_reason:
                raise ValueError("审查证据不足（INCOMPLETE）：" + incomplete_reason)
            if guard_report["blocking"]:
                details = []
                for item in guard_report["blocking"]:
                    loc = f"{item['path']}:{item['line']}" if item.get("line") else item["path"]
                    oid = f" ({item['opaque_id']})" if item.get("opaque_id") else ""
                    details.append(f"[{item['tag']}] {loc}{oid}: {item['detail']}")
                block_note = guard_report["summary"] + ("；" + "; ".join(details) if details else "")
                save(out / "review.json", dict(
                    verdict="changes", note=block_note, reviewer="guard",
                    at=now(), run_id=result["id"], binding=fingerprint(result),
                ))
                self._save_review_checkpoint(result, "changes", changed)
                return guide
            prior_last = self._read_last_review()
            validate_plan_ledger(self.folder, last_review=prior_last, allow_open=True)
            ledger = ReviewLedger(
                self.folder,
                resume=self.folder if (self.folder / "reviews.json").is_file() else None,
            )
            common = (
                "Review this run independently as an external-agent referee. Block concrete requirement failures, "
                "regressions, missing regression tests, security/honesty violations, and harmful side effects. "
                "Ignore speculative, out-of-scope changes. No other reviewer's opinion is available. "
                "Return only JSON, required fields: "
                '{"gate":"REVIEW_VERDICT: blocking=0","note":"specific evidence in the language of the request"}. '
                "If blocked, set blocking to the number of fixes and include a blockers array of that many "
                "distinct strings, one concrete issue per string. "
                "Do not repeat the example if blocked. "
                + recovery.BLOCKED_PROTOCOL_HINT + "\n"
            )
            prompts = {
                "reviewer": (ASSETS / "verification-gap.md").read_text(encoding="utf8").split("## Sequence")[0],
            }
            if effective_route["tier"] != "LIGHT" or any(item.get("role") == "edge" for item in ledger.open.values()):
                prompts["edge"] = (ASSETS / "edge-case-hunter.md").read_text(encoding="utf8").split("**Inputs:")[0]
            log_path = out / "command.log"
            log_tail = log_path.read_text(encoding="utf8", errors="replace")[-4000:] if log_path.is_file() else ""
            test_summary = f"Status: {result['status']} | {result['detail']} | tests_ran={result.get('tests_ran')}"
            if log_tail:
                test_summary += "\n" + log_tail
            context_parts = [
                f"Requirement: {self.task['requirement']}",
                f"Review tier: {effective_route['tier']}" + (f" ({'; '.join(str(r) for r in route_reasons)})" if route_reasons else ""),
                f"Acceptance: {json.dumps(self.task.get('acceptance', []), ensure_ascii=False)}",
                f"Changed files: {json.dumps(changed, ensure_ascii=False)}",
                f"Test summary:\n{test_summary}",
            ]
            if acc_md:
                context_parts.append(
                    "Requirement acceptance matrix (ground truth; tests are evidence, requirements are the acceptance target; "
                    "never treat UNVERIFIED or FAILED criteria as satisfied):\n" + acc_md.rstrip("\n")
                )
            if contracts_md:
                context_parts.append(
                    "Previously accepted business contracts regression check:\n" + contracts_md.rstrip("\n")
                )
            if inc_patch:
                context_parts.append(
                    f"Repair round scope (focus review on these newly changed files and verify open ledger blockers): "
                    f"{json.dumps(inc_changed, ensure_ascii=False)}\n"
                    f"Incremental repair diff since last blocked review (run {prev_run_id}):\n{active_coverage['text']}"
                )
            if patch_text:
                if inc_patch:
                    ref_cov = diffing.pack_diff_for_review(
                        patch_text, max_chars=4000, guard_report=guard_report, priority_files=inc_changed or changed
                    )
                    context_parts.append(f"Full baseline diff reference:\n{ref_cov['text']}")
                else:
                    context_parts.append(f"Diff excerpt:\n{active_coverage['text']}")
            if diff_cov_md:
                context_parts.append(diff_cov_md.rstrip("\n"))
            if guard_md:
                context_parts.append(guard_md.rstrip("\n"))
            if ctx_md:
                context_parts.append(ctx_md.rstrip("\n"))
            excerpts = context.load_context_excerpts(
                self.repo, ctx["selected"], max_total_chars=6000, max_per_file=1500
            )
            if excerpts:
                excerpt_blocks = [f"--- {path} ---\n{body}" for path, body in excerpts.items()]
                context_parts.append("Related source excerpts:\n" + "\n\n".join(excerpt_blocks))
            if review_principles:
                context_parts.append(f"Project principles (产品守则.md):\n{review_principles}")
            context_body = "\n\n".join(context_parts)

            def _invoke_referee_role(role: str, full_prompt: str, suffix: str) -> tuple[str, Any]:
                attempts_left = 1
                active_prompt = full_prompt
                while True:
                    try:
                        reply = provider(role, active_prompt)
                        outcome = recovery.inspect_worker_reply(role, reply)
                        if outcome["kind"] == "blocked":
                            save(out / f"referee-{role}{suffix}-blocked.json", reply)
                            return ("blocked", outcome)
                        count, _ = parse_verdict(reply.get("gate"))
                        save(out / f"referee-{role}{suffix}.json", reply)
                        return ("ok", (count, reply))
                    except (json.JSONDecodeError, recovery.RecoveryStop, ValueError) as exc:
                        is_format = isinstance(exc, json.JSONDecodeError) or (
                            isinstance(exc, recovery.RecoveryStop) and exc.kind == "format_error"
                        )
                        if is_format and attempts_left > 0:
                            attempts_left -= 1
                            active_prompt = (
                                full_prompt
                                + f"\nPrevious review response failed contract validation ({exc}). "
                                "Return a valid JSON review verdict OR a valid status='blocked' object without gate."
                            )
                            continue
                        save(out / f"referee-{role}{suffix}-error.json", {"role": role, "error": str(exc)})
                        return ("error", exc)

            def _run_referee_pass(body: str, suffix: str = "") -> tuple[dict, list[tuple[str, str, Any]]]:
                pass_decisions = {}
                pass_issues: list[tuple[str, str, Any]] = []
                with ThreadPoolExecutor(max_workers=len(prompts)) as pool:
                    jobs = {
                        role: pool.submit(
                            _invoke_referee_role,
                            role,
                            common + lens_text + ledger.prompt(role) + "\n" + body,
                            suffix,
                        )
                        for role, lens_text in prompts.items()
                    }
                    for role, job in jobs.items():
                        kind, payload = job.result()
                        if kind == "ok":
                            pass_decisions[role] = payload
                        else:
                            pass_issues.append((role, kind, payload))
                return pass_decisions, pass_issues

            decisions, pass_issues = _run_referee_pass(context_body)
            covered_files = set(active_coverage["included_files"]) | set(active_coverage["truncated_files"])
            remaining_code = list(active_coverage["omitted_code_files"])
            chunks_reviewed = 1
            while not pass_issues and remaining_code and chunks_reviewed < diffing.MAX_REVIEW_DIFF_CHUNKS:
                next_cov = diffing.pack_diff_for_review(
                    active_diff_text,
                    max_chars=active_cap,
                    guard_report=guard_report,
                    priority_files=remaining_code,
                    skip_files=covered_files,
                )
                if not next_cov["text"] or not (next_cov["included_files"] or next_cov["truncated_files"]):
                    break
                chunks_reviewed += 1
                chunk_files = [*next_cov["included_files"], *next_cov["truncated_files"]]
                chunk_body = "\n\n".join([
                    f"Requirement: {self.task['requirement']}",
                    f"Additional diff chunk {chunks_reviewed} (files not covered in previous pass): "
                    f"{json.dumps(chunk_files, ensure_ascii=False)}",
                    f"Test summary:\n{test_summary}",
                    f"Diff chunk:\n{next_cov['text']}",
                ])
                chunk_decisions, chunk_issues = _run_referee_pass(chunk_body, suffix=f"-chunk{chunks_reviewed}")
                for role, (c_count, c_reply) in chunk_decisions.items():
                    base_count, base_reply = decisions[role]
                    merged_count = base_count + c_count
                    merged_reply = dict(base_reply)
                    if c_count:
                        merged_blockers = list(base_reply.get("blockers") or [])
                        merged_blockers.extend(c_reply.get("blockers") or [])
                        merged_reply["blockers"] = merged_blockers
                        merged_reply["gate"] = f"REVIEW_VERDICT: blocking={merged_count}"
                        merged_reply["note"] = f"{base_reply['note'].strip()} | [chunk {chunks_reviewed}] {c_reply['note'].strip()}"
                    decisions[role] = (merged_count, merged_reply)
                if chunk_issues:
                    pass_issues.extend(chunk_issues)
                    break
                covered_files.update(chunk_files)
                remaining_code = list(next_cov["omitted_code_files"])

            current_texts = {
                p: diffing._read_text_safe(self.repo, p) or ""
                for p in result.get("files", {})
            }
            open_issues = ledger.record(
                result["id"],
                fingerprint(result.get("files", {})),
                result["id"],
                decisions,
                current_texts,
            ) if decisions else dict(ledger.open)
            ledger_fp = (
                fingerprint(read(self.folder / "reviews.json"))
                if (self.folder / "reviews.json").is_file()
                else None
            )
            if pass_issues:
                (out / "review.json").unlink(missing_ok=True)
                role, kind, payload = pass_issues[0]
                if kind == "blocked":
                    msg = recovery.format_blocked_message(role, payload)
                    rec = dict(
                        verdict="changes", note=msg, reviewer=f"independent-{getattr(provider, 'name', 'provider')}",
                        at=now(), run_id=result["id"], binding=fingerprint(result), blocked_role=role,
                    )
                    if ledger_fp is not None:
                        rec["ledger_fingerprint"] = ledger_fp
                    save(out / "review.json", rec)
                    self._save_review_checkpoint(
                        result, "changes", changed,
                        ledger_established=ledger_fp is not None,
                        ledger_fingerprint=ledger_fp,
                    )
                    raise recovery.RecoveryStop(
                        msg, kind=payload["reason"], stage=role,
                        affected_requirements=payload["affected_requirements"],
                        requests=payload["requests"], evidence=payload["evidence"],
                    )
                if ledger_fp is not None:
                    self._save_review_checkpoint(
                        result, "changes", changed,
                        ledger_established=True,
                        ledger_fingerprint=ledger_fp,
                    )
                if isinstance(payload, Exception):
                    raise payload
                raise recovery.RecoveryStop(str(payload), kind="format_error", stage=role)
            final_verdict = "changes" if (open_issues or remaining_code) else "approve"
            if final_verdict == "approve":
                self._validate_approval_gate(
                    result,
                    out,
                    guard_report=guard_report,
                    incomplete_reason=incomplete_reason,
                    acc_summary=acc_summary,
                    contracts_summary=contracts_summary,
                    for_manual_approve=False,
                    fresh_ledger_fp=ledger_fp,
                )
            note_lines = []
            for role, (count, data) in decisions.items():
                detail = data["note"].strip()
                if count:
                    blockers = data.get("blockers")
                    if isinstance(blockers, list) and blockers:
                        joined = "; ".join(str(b).strip() for b in blockers if str(b).strip())
                        if joined:
                            detail = f"{detail} ({joined})"
                    note_lines.append(f"[{role} blocking={count}] {detail}")
                else:
                    note_lines.append(f"{role}: {detail}")
            if open_issues:
                open_summary = "; ".join(
                    f"{issue_id}: {item['reason']}" for issue_id, item in sorted(open_issues.items())
                )
                note_lines.append(f"未关闭阻塞 {len(open_issues)} 项（{open_summary}）")
            if remaining_code:
                note_lines.append(
                    f"PARTIAL_DIFF: 以下变更代码文件超出分块审查上限（{chunks_reviewed} 轮）未能完整审查："
                    + "、".join(remaining_code)
                    + "（禁止静默批准，请拆分改动或人工复核）"
                )
            provider_name = getattr(provider, "name", "provider")
            review_record = dict(
                verdict=final_verdict,
                note="\n".join(note_lines),
                reviewer=f"independent-{provider_name}",
                at=now(),
                run_id=result["id"],
                binding=fingerprint(result),
            )
            if ledger_fp is not None:
                review_record["ledger_fingerprint"] = ledger_fp
            if active_coverage["is_partial"] or chunks_reviewed > 1:
                review_record["diff_coverage"] = dict(
                    chunks_reviewed=chunks_reviewed,
                    total_files=active_coverage["total_files"],
                    covered_files=sorted(covered_files),
                    truncated_files=active_coverage["truncated_files"],
                    unreviewed_code_files=remaining_code,
                    partial_diff=bool(remaining_code),
                )
            save(out / "review.json", review_record)
            self._save_review_checkpoint(
                result,
                final_verdict,
                changed,
                ledger_established=ledger_fp is not None,
                ledger_fingerprint=ledger_fp,
            )
            return guide
        if verdict:
            if verdict not in {"approve", "changes"} or not note or not note.strip():
                raise ValueError("需要审查结论和具体依据")
            ledger_fp = None
            if verdict == "approve":
                _, ledger_fp = self._validate_approval_gate(
                    result,
                    out,
                    guard_report=guard_report,
                    incomplete_reason=incomplete_reason,
                    acc_summary=acc_summary,
                    contracts_summary=contracts_summary,
                    for_manual_approve=True,
                )
            if (out / "acceptance.json").exists():
                raise ValueError("验收已归档，请重新 run")
            rec = dict(verdict=verdict, note=note, reviewer=reviewer,
                       at=now(), run_id=result["id"], binding=fingerprint(result))
            if ledger_fp is not None:
                rec["ledger_fingerprint"] = ledger_fp
            save(out / "review.json", rec)
            self._save_review_checkpoint(result, verdict, changed)
        return guide

    def accept(self):
        result, out = self.latest()
        if not (out / "review.json").exists():
            raise ValueError("缺少本轮审查记录")
        try:
            review = read(out / "review.json")
        except (OSError, ValueError, TypeError) as exc:
            raise ValueError(f"本轮审查记录已损坏: {exc}") from None
        if (
            not isinstance(review, dict)
            or result["status"] != "PASS"
            or review.get("verdict") != "approve"
            or review.get("binding") != fingerprint(result)
        ):
            raise ValueError("本轮测试或审查未通过")
        self._validate_approval_gate(result, out, review_record=review)
        path = out / "acceptance.json"
        if path.exists():
            try:
                existing_acc = read(path)
            except (OSError, ValueError, TypeError) as exc:
                raise ValueError(f"验收记录 acceptance.json 已损坏: {exc}") from None
            if (
                not isinstance(existing_acc, dict)
                or existing_acc.get("status") != "ACCEPTED"
                or existing_acc.get("run_id") != result["id"]
                or existing_acc.get("task_id") != self.key
                or existing_acc.get("review") != review
            ):
                raise ValueError("既有验收记录与当前审查或运行不一致")
            return path
        acc = result.get("acceptance")
        accepted_at = now()
        pre_fp = result.get("contracts_fingerprint")
        payload = dict(at=accepted_at, run_id=result["id"], task_id=self.key,
                       commit=result.get("commit"), review=review, status="ACCEPTED")
        if acc is not None:
            payload["acceptance"] = acc
        recorded = acceptance.record_contracts(
            self.repo,
            self.task,
            result,
            accepted_at,
            expected_pre_fingerprint=pre_fp,
        )
        post_fp = acceptance.contracts_fingerprint(self.repo)
        if recorded or post_fp != pre_fp:
            payload["recorded_contracts"] = recorded
            payload["contracts_transition"] = dict(
                before_fingerprint=pre_fp,
                after_fingerprint=post_fp,
                recorded_ids=recorded,
                run_id=result["id"],
                binding=fingerprint(result),
            )
        tmp = out / "acceptance.tmp"
        save(tmp, payload)
        tmp.replace(path)
        return path

    def patch(self, patch, repair=False, *, on_applied=None):
        """显式应用开发者提供的 Git 补丁。先在选定源码副本试用，拒绝越界。"""
        self.plan()
        if read(self.folder / "baseline.json")["route"]["tier"] == "LIGHT":
            raise ValueError("只读审查任务不能应用补丁")
        previous = None
        if repair:
            result, out = self.latest()
            rejected = (out / "review.json").exists() and read(out / "review.json")["verdict"] == "changes"
            if result["status"] == "PASS" and not rejected:
                raise ValueError("当前没有待修复失败或审查意见")
            if result["source"] != "工作区快照":
                raise ValueError("请先复现到工作区后再修复")
            previous = result["id"]
        data = patch.read_bytes()
        with TemporaryDirectory(prefix="harness-patch-") as tmp:
            work = Path(tmp) / "work"
            before = {}
            prepare(self.task, self.repo, None, work, before)
            if repair and result.get("files") != before["files"]:
                raise ValueError("失败后源码已改变，先复测")
            def apply(folder, *args):
                # A project can be nested inside a larger checkout. Git otherwise
                # silently skips patch paths outside the parent repo's prefix.
                env = dict(os.environ, GIT_CEILING_DIRECTORIES=str(folder.parent))
                proc = subprocess.run(["git", "-c", "core.autocrlf=false", "apply", *args, "-"],
                                      cwd=folder, input=data, env=env, capture_output=True, timeout=60)
                if proc.returncode:
                    raise ValueError(proc.stderr.decode("utf8", "replace"))
                return proc.stdout
            paths = apply(work, "--numstat", "-z").decode("utf8").split("\0")
            entries = [item.split("\t", 2) for item in paths if item]
            if not entries or any(len(item) != 3 or not item[2] for item in entries):
                raise ValueError("需要普通文件补丁，暂不支持重命名或复制")
            names = {relative(item[2]).as_posix() for item in entries}
            readonly = self.task.get("readonly_files", ())
            path_blocks = guard.scan_paths(sorted(names), readonly)
            diff_report = guard.scan_diff(data.decode("utf8", "replace"), protected_files=readonly)
            if path_blocks or diff_report["blocking"]:
                summary = diff_report["summary"] if diff_report["blocking"] else f"阻断 {len(path_blocks)} 项（PROTECTED）"
                raise ValueError("补丁触发诚实门禁阻塞：" + summary)
            apply(work)
            if any(not (work / name).is_file() or (work / name).is_symlink() for name in names):
                raise ValueError("补丁不能删除文件或改为链接")
            selected = {f.relative_to(work).as_posix() for pattern in self.task["include"]
                        for f in work.glob(pattern) if f.is_file()}
            for name in names:
                target = self.repo / name
                if (name not in selected or not target.resolve().is_relative_to(self.repo)
                        or {".git", ".harness", ".venv", "__pycache__"} & set(target.relative_to(self.repo).parts)
                        or target.name == ".env" or target.name.startswith(".env.")):
                    raise ValueError(f"文件不在可修改范围 {name}")
            apply(self.repo, "--check")
            apply(self.repo)
            if on_applied is not None:
                on_applied(sorted(names))
        result, out = run(self.path, phase="repair" if repair else "implement")
        (out / "change.patch").write_bytes(data)
        save(out / "change.json", dict(previous=previous, paths=sorted(names)))
        return result, out

    def watch(self, count, interval):
        if count < 0 or interval <= 0:
            raise ValueError("count 必须非负，interval 必须为正数")
        self.plan()
        i = 0
        while count == 0 or i < count:
            if fingerprint(read(self.path)) != self.key:
                raise ValueError("任务配置已变化，停止本轮巡检")
            result, out = run(self.path, phase="watch")
            from .monitor import update_monitor
            update_monitor(self, result, out)
            yield result, out
            i += 1
            if count == 0 or i < count:
                sleep(interval)
