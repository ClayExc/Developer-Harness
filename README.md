# Developer Harness

[![Harness checks](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml/badge.svg)](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Zero Core Deps](https://img.shields.io/badge/core%20deps-stdlib%20only-brightgreen.svg)](pyproject.toml)

**中文** · [English](README_EN.md)

**面向 AI 辅助研发的确定性验收引擎与持续回归门禁：将需求契约、代码差异、隔离测试与运行观测绑定为可复核证据链。**

Developer Harness 基于 Python 3.12+ 标准库实现（核心零第三方依赖），作为独立于编码 Agent 的验证与治理层，与 Codex、Claude Code、Cursor、Antigravity 等工具协同工作，覆盖**开发验收、发布核验、运行巡检**三个可独立启用的阶段。

由 [ClayExc](https://github.com/ClayExc) 设计与维护。

[产品守则](产品守则.md) · [协作规范](AGENTS.md) · [确定性对照评测](benchmarks/README.md) · [完整操作手册](docs/使用手册.md) · [多 Agent 工作流](docs/多Agent工作流.md) · [发布核验](docs/发布核验.md) · [更新日志](CHANGELOG.md)

---

## 验收输出示例

核心约束：**测试作为证据，需求作为验收对象**。执行 `harness run` 与 `harness review` 后，报告基于隔离快照中的真实测试输出与文件指纹生成结构化验收矩阵，并自动校验历史已验收契约是否发生回归：

```markdown
## 需求验收矩阵

**结论：共 3 项验收条件 — ✅ 通过 3 项 · ❌ 未通过 0 项 · ⚠️ 未验证 0 项**

| 编号 | 验收条件 | 结果 | 证据依据 |
|---|---|---|---|
| AC-1 | 正常金额扣减固定折扣 | ✅ 通过 | 快照含文件 `calculator.py`；单测日志通过 `test_calculator.DiscountTests.test_standard_discount` |
| AC-2 | 折扣超过总额时结果最低归零 | ✅ 通过 | 单测日志通过 `test_calculator.DiscountTests.test_discount_clamps_at_zero` |
| AC-3 | 传入负数折扣时抛出 ValueError | ✅ 通过 | 单测日志通过 `test_calculator.DiscountTests.test_negative_discount_rejected` |

## 历史业务契约回归检查

**已沉淀 2 项历史契约 — ✅ 保持有效 2 项 · ❌ 被破坏 0 项 · ⚠️ 未验证 0 项 · ⏭️ 本轮未覆盖 0 项**
```

- 任一结构化验收条件所绑定的测试未执行、被跳过或匹配歧义时，运行状态确定性收敛为 `INCOMPLETE`，阻断后续 `accept`。
- 通过 `harness accept` 归档的结构化条件自动沉淀至 `.harness/contracts.json`，后续迭代破坏历史契约时在 `report.md` 与 `review.md` 中显式阻断。

---

## 快速开始

环境要求：**Python 3.12+**、**Git**。

### 安装

可从 [GitHub Releases](https://github.com/ClayExc/Developer-Harness/releases) 下载构建产物 `.whl`，或从源码安装：

~~~powershell
# 核心安装（零第三方依赖）
python -m pip install .

# 使用 uv tool 安装并启用定时调度可选扩展
uv tool install ".[schedule]"
uv tool update-shell

harness --version
~~~

### 运行内置示例与离线对照评测

使用 [examples/minimal-demo](examples/minimal-demo/) 验证需求验收矩阵，或运行 10 场景离线对照评测（零 API Key、纯确定性门禁）：

~~~powershell
harness run examples/minimal-demo
python benchmarks/run_benchmark.py
~~~

> 离线确定性评测实测结果（详情见 [benchmarks/README.md](benchmarks/README.md)）：9 类典型假绿/泄漏/回归/漏交/降级/大 Diff 超窗缺陷中 **Developer Harness 拦截 9/9**（裸检查 0/9），阴性对照误报 **0**，全程约 5.5 秒、0 Token 消耗。

### 零配置接入现有项目

在任意 Python / TypeScript / JavaScript / Go / Rust 仓库根目录执行（未安装时可用 `python -m harness` 替代）：

~~~powershell
harness doctor
harness run --changes               # 隔离测试 + 未推送/未提交改动门禁 + 影响调用方分析
harness review
~~~

首次执行 `harness run` 时自动推断源码范围与测试命令，并生成 `.harness/default-task.json`；在 GitHub Actions 中附加 `--github-summary` 即可将需求验收矩阵与历史契约回归表直接写入 PR / Step Summary（模板见 [examples/github-actions/harness-check.yml](examples/github-actions/harness-check.yml)）。

---

## 三阶段架构与命令入口

三个阶段相互解耦，按项目形态独立启用并复用现有测试与发布脚本（个人本地研发默认只用**开发阶段**；常驻运行服务按需叠加**上线阶段**与**巡检阶段**）：

| 阶段 | 适用场景 | 验证目标 | 主路径命令 | 渐进配置入口 |
|---|---|---|---|---|
| **开发阶段** | 个人与团队日常研发（默认入口） | 源码隔离测试、差异门禁、需求验收与独立评审 | `harness doctor` → `harness run [--changes]` → `harness review [--provider codex]` → `harness accept` | 零配置运行，或 `harness init tasks/dev.json` 固化任务契约 |
| **上线阶段** | 发版交付与版本对账 | Git 提交一致性、构建产物指纹与运行实例核验 | `harness preflight --ref HEAD` → `harness verify <run-dir> --assertions ... --samples 3` | `harness init tasks/release.json --with-release` |
| **巡检阶段** | 7×24 常驻线上/企业生产服务 | 定时业务探活、告警收敛与只读多步故障取证 | `harness watch` / `harness schedule` → `harness alerts` → `harness investigate` → `harness repair` | `harness init tasks/ops.json --with-schedule` |

### 多宿主 Skill 集成

通过 SHA-256 文件台账支持 7 款 AI 编程宿主（Antigravity、Codex、Claude Code、Cursor、Gemini CLI、OpenCode、Copilot）的 Skill 安装、状态检查与无损卸载（保留用户本地修改；模板位于 [harness/assets/SKILL.md](harness/assets/SKILL.md)）：

~~~powershell
harness setup --status                             # 检查本机宿主检测与安装状态
harness setup --host all --scope project --pointer # 项目级安装并生成薄规则指针
harness setup --host all --scope global            # 用户目录全局安装
harness setup --uninstall --scope project          # 按 SHA-256 台账安全卸载
~~~

---

## 核心工程机制

- **差异重建、大 Diff 分块与静态安全门禁（`diffing.py` / `guard.py`）**：按 `change.patch` → 计划基线快照 `baseline-files/` → `Git HEAD` 优先级重建统一差异（`review.patch`），跨轮修复时额外生成增量差异（`incremental.patch`），`run --changes` 支持一键扫描未推送与未提交改动。大 Diff 按文件风险优先级打包并执行有界分块审查（最多 3 轮），超出窗口的代码文件显式输出 `PARTIAL_DIFF` 并禁止自动批准，杜绝静默截断。
- **需求验收矩阵与活契约（`acceptance.py`）**：将结构化 `acceptance` 条目硬绑定至 JUnit XML、`unittest -v` / `pytest -v` 执行结果、声明式业务断言与源码快照文件清单，区分 `PASS` / `FAILED` / `UNVERIFIED`；已验收条目持久化至 `.harness/contracts.json` 参与后续变更回归校验。
- **跨语言静态上下文装配与跨轮评审收敛（`context.py` / `convergence.py`）**：零依赖支持 Python AST 及 TypeScript/JavaScript、Go、Rust 轻量导入/调用方/关联测试解析，结合项目规范与历史失败/阻塞记录按角色装配有界上下文。`review --provider codex|deepseek` 并发执行验证缺口与边界条件双视角独立审查，并通过持久化台账（`reviews.json`）校验原角色提交的当前文件逐字代码片段后方可关闭历史阻塞。
- **内置多 Agent 编排与零依赖任务树（Opt-in 可选实验层：`agents.py` / `modules.py` / `tickets.py` / `epic.py`）**：默认主路径推荐由外部强 Coding Agent 编码、Harness 担任独立裁判；如需端到端无人值守演示或参考实现，可按需启用 `harness auto` / `resume`（DAG 拓扑调度、读写冲突检测、指纹断点复用与预算管理）及纯标准库任务树 `harness epic` / `board` / `epic-resume`。
- **发布一致性核验与只读故障取证（`release.py` / `evidence.py` / `alerts.py` / `investigation.py`）**：`preflight --ref HEAD` 在隔离 Git 提交副本中测试并构建产物、记录 SHA-256 摘要；`verify` 核对实例环境、提交号、产物指纹及声明式多采样 Canary 断言；`watch` / `schedule` / `alerts` 维护本地 SQLite 告警状态机与 `harness.check.result` Webhook 投递；`investigate` 通过 6 个受限只读工具执行有界多步 JSON Tool Calling，强制防重复调用、输出截断与 `tool:N` 证据引用校验。
- **跨运行指标统计（`metrics.py`）**：`harness history [task] --stats [--json]` 与 `harness jobs --stats [--json]` 只读汇总历史通过率、拦截率、耗时、Guard 阻断与 Token 消耗。

---

## 本地自检

~~~powershell
harness plan tasks/self.json
harness run tasks/self.json
harness review tasks/self.json
~~~

自检套件全部运行在临时源码副本与本机回环 HTTP 服务中，不依赖外部模型密钥或网络连接。

---

## 安全边界

- **非侵入约束**：绝不自动执行 `git commit`、`git push`、远端发布或向未配置端点外发源码与日志；子进程环境变量默认剥离 `DEEPSEEK_API_KEY` 与 `HARNESS_WEBHOOK_URL`。
- **执行信任边界**：源码副本用于隔离工作区文件变更，任务命令仍以当前操作系统账户权限执行；仅运行受信任的仓库、任务配置与补丁，禁止在任务清单中写入凭据。安全漏洞披露流程见 [SECURITY.md](SECURITY.md)。

## 许可与声明

- Developer Harness 原创代码采用 [MIT License](LICENSE) 开源。
- 少量改写自第三方开源项目的组件保留各自的版权与许可协议，详见 [harness/assets/ORIGINS.md](harness/assets/ORIGINS.md)（[gstack MIT](harness/assets/gstack.LICENSE)、[HolmesGPT Apache-2.0](harness/assets/holmesgpt.LICENSE)）。
- 贡献规范见 [CONTRIBUTING.md](CONTRIBUTING.md)。
