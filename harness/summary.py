"""GitHub Actions / PR Summary 渲染与写入（纯标准库，零外部依赖）。"""
from __future__ import annotations

import os
from pathlib import Path

from .acceptance import format_acceptance_markdown, format_contracts_markdown

_STATUS_BADGE = {
    "PASS": "✅ PASS",
    "BUILT": "✅ BUILT",
    "COMMAND_FAILED": "❌ COMMAND_FAILED",
    "INCOMPLETE": "⚠️ INCOMPLETE",
    "DEGRADED": "🚨 DEGRADED",
    "MISSING_FILES": "❌ MISSING_FILES",
    "VERSION_MISMATCH": "❌ VERSION_MISMATCH",
}


def render_github_summary(result: dict, out: Path | None = None, *, kind: str = "run") -> str:
    """将运行、发布预检或实例核验结果渲染为适合 GitHub Step Summary / PR Comment 的 Markdown。"""
    status = str(result.get("status") or "UNKNOWN")
    badge = _STATUS_BADGE.get(status, f"ℹ️ {status}")
    title = str(result.get("requirement") or result.get("environment") or kind)
    detail = str(result.get("detail") or "")
    lines = [
        f"## {badge} · {title}",
        "",
        f"> {detail}" if detail else "",
        "",
        "| 指标 | 值 |",
        "|---|---|",
        f"| 阶段 | `{kind}` |",
        f"| 来源 / 提交 | `{result.get('source', '—')}` / `{result.get('commit') or '—'}` |",
    ]
    if "tests_ran" in result and result["tests_ran"] is not None:
        lines.append(f"| 实测执行用例数 | `{result['tests_ran']}` |")
    if result.get("artifact_sha256"):
        lines.append(f"| 构建产物 SHA-256 | `{str(result['artifact_sha256'])[:16]}...` |")
    if result.get("environment"):
        lines.append(f"| 目标环境 | `{result['environment']}` |")
    if out is not None:
        lines.append(f"| 证据目录 | `{Path(out).name}` |")

    changes = result.get("changes")
    if isinstance(changes, dict):
        changed_files = changes.get("changed") or []
        lines.extend([
            "",
            "### 当前改动与门禁扫描",
            "",
            f"- 对比基准：`{changes.get('source', 'none')}`（变更 {len(changed_files)} 个文件）",
            f"- 诚实门禁：{changes.get('guard_summary', '未发现阻断项或风险信号')}",
        ])
        if changed_files:
            preview = "、".join(f"`{p}`" for p in changed_files[:12])
            if len(changed_files) > 12:
                preview += f" 等共 {len(changed_files)} 个文件"
            lines.append(f"- 变更文件：{preview}")
        if changes.get("affected_callers"):
            lines.append("- 受影响调用方：" + "、".join(f"`{p}`" for p in changes["affected_callers"][:10]))
        if changes.get("related_tests"):
            lines.append("- 关联测试：" + "、".join(f"`{p}`" for p in changes["related_tests"][:10]))

    acc_md = format_acceptance_markdown(result.get("acceptance"))
    if acc_md:
        lines.extend(["", acc_md.rstrip("\n")])
    contracts_md = format_contracts_markdown(result.get("contracts"))
    if contracts_md:
        lines.extend(["", contracts_md.rstrip("\n")])
    if result.get("retest"):
        lines.extend(["", "<details><summary>复测命令</summary>", "", "```powershell", str(result["retest"]), "```", "</details>"])
    return "\n".join(line for line in lines if line is not None).strip() + "\n"


def write_github_summary(markdown: str, dest: Path | None = None, *, out: Path | None = None) -> Path | None:
    """将摘要写入 out/github-summary.md（如提供 out）并追加到目标路径或 GITHUB_STEP_SUMMARY。"""
    saved: Path | None = None
    if out is not None:
        saved = Path(out) / "github-summary.md"
        saved.write_text(markdown, encoding="utf-8")
    target: Path | None = Path(dest) if dest is not None else None
    if target is None:
        env_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_path:
            target = Path(env_path)
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            if target.stat().st_size > 0:
                fh.write("\n")
            fh.write(markdown)
        return target
    return saved
