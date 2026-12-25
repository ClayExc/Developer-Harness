# Developer Harness

[![Harness checks](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml/badge.svg)](https://github.com/ClayExc/Developer-Harness/actions/workflows/checks.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Zero Core Deps](https://img.shields.io/badge/core%20deps-stdlib%20only-brightgreen.svg)](pyproject.toml)

**中文** · [English](README_EN.md)

**帮你替 AI 写的代码把关：新需求按条验实，老功能不被改坏，拿真实测试和运行证据说话。**

Developer Harness 是面向 AI 编程的**独立裁判、需求验收矩阵与活契约看门狗**（Python 3.12+ 纯标准库零核心依赖）。你可以继续使用熟悉的 AI 编程工具（Codex / Claude Code / Cursor / Antigravity 等），把需求验收条件、真实源码差异、隔离测试和运行观测关联成不可伪造的证据链，按需进入**开发验收、上线核验、持续巡检**三个独立阶段。

由 [ClayExc](https://github.com/ClayExc) 设计与维护。

[产品守则](产品守则.md) · [协作规范](AGENTS.md) · [完整操作手册](docs/使用手册.md) · [多 Agent 工作流](docs/多Agent工作流.md) · [发布核验](docs/发布核验.md) · [更新日志](CHANGELOG.md)

---

## 10 秒看懂实际效果

核心原则：**测试是证据，需求才是验收对象**。跑完 `harness run` 与 `harness review`，报告顶部直接回答“哪几条需求真过了、哪几条缺证据、历史已验收业务有没有被改坏”：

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

如果任何结构化验收条件绑定的测试未执行或被跳过，Harness 会直接阻断为 `INCOMPLETE`，不允许口头标绿；如果后续重构破坏了此前 `harness accept` 沉淀到 `.harness/contracts.json` 的历史业务契约，会当场点名拦截。

---

## 60 秒快速启动

需要 **Python 3.12+** 和 **Git**。

### 1. 安装（推荐从 [GitHub Releases](https://github.com/ClayExc/Developer-Harness/releases) 下载 wheel，或从源码安装）

~~~powershell
# 源码安装（核心零外部依赖）
python -m pip install .

# 或使用 uv tool 全局安装（含定时调度扩展）
uv tool install ".[schedule]"
uv tool update-shell

harness --version
~~~

### 2. 一条命令体验内置极简示例（[examples/minimal-demo](examples/minimal-demo/)）

~~~powershell
harness run examples/minimal-demo/task.json
~~~

### 3. 在任意带 `tests/` 的 Python 项目中零配置起步

~~~powershell
harness doctor
harness run
harness review
~~~

未安装时可在仓库根目录用 `python -m harness` 替代 `harness`。首次运行 `harness run` 会自动推断源码范围与测试命令并生成 `.harness/default-task.json`。

---

## 三个阶段，按需进入

三个阶段彼此独立——日常开发只停在开发阶段即可，无需预先配置整套流水线，也优先复用项目已有的测试、CI 和发布脚本：

| 阶段 | 要回答的核心问题 | 常用命令 | 按需配置入口 |
|---|---|---|---|
| **开发阶段** | 改动符合项目约定吗？用户要的行为做对了吗？ | `harness doctor` → `harness run` → `harness review [--provider codex]` → `harness accept`（可选 `auto`） | 零配置直接用，或 `harness init tasks/dev.json` 固化契约 |
| **上线阶段** | 这版能发吗？线上跑的是验过的那版吗？ | `harness preflight --ref HEAD` → `harness verify <run-dir> --assertions ... --samples 3`（可选 `epic` / `board`） | `harness init tasks/release.json --with-release` |
| **巡检阶段** | 服务还在跑吗？关键业务有没有静默降级？ | `harness watch` / `harness schedule` → `harness alerts` → `harness investigate` → `harness repair` | `harness init tasks/ops.json --with-schedule` |

### 一键接入 7 款主流 AI 编程工具

支持通过 SHA-256 台账安全安装/卸载全局或项目级 Skill（Antigravity、Codex、Claude Code、Cursor、Gemini CLI、OpenCode、Copilot），不覆盖用户自改文件（源文件见 [harness/assets/SKILL.md](harness/assets/SKILL.md)）：

~~~powershell
harness setup --status                             # 只读查看本机检测到的 AI 宿主与安装状态
harness setup --host all --scope project --pointer # 当前项目接入全部宿主并写入薄指针
harness setup --host all --scope global            # 本机用户目录一次装齐全部宿主
harness setup --uninstall --scope project          # 按台账干净卸载，保留用户改过的文件
~~~

---

## 核心能力一览

- **真实差异与诚实门禁**：无论改动来自补丁还是外部 Coding Agent 直接编辑工作区，`review` 自动重建统一差异（`review.patch`）与跨轮修复增量差异（`incremental.patch`），执行硬编码密钥、`readonly_files`、`RH-*` 风险信号扫描与三级风险路由（`LIGHT` / `STANDARD` / `STRICT`）；缺失基线内容时诚实停在 `INCOMPLETE`。
- **需求验收矩阵与活契约防回归**：`acceptance` 支持绑定 `tests` / `assertions` / `files` 证据锚点；`accept` 通过的结构化需求自动沉淀至 `.harness/contracts.json`，后续迭代自动防回归。
- **确定性上下文装配与双视角独立评审**：纯标准库 Python AST 解析直接依赖、受影响调用方与关联测试，按角色裁剪有界上下文；`review --provider codex|deepseek` 启用验证缺口 + 边界猎手双视角独立评审，并通过跨轮 `ReviewLedger` 台账要求给出当前文件逐字修复代码方可关闭阻塞。
- **可选内置多 Agent 与任务树**：支持 `harness auto` / `resume`（DAG 并行、文件读写冲突检测、断点复用、Token/调用次数/超时预算管控与限流切换）及零外部依赖的 `harness epic` / `board` / `epic-resume` 依赖任务树。
- **上线一致性核验与只读故障调查**：`preflight --ref HEAD` 在干净 Git 提交构建并计算产物 SHA-256；`verify` 支持通用声明式断言与多采样 Canary；`watch` / `schedule` / `alerts` 持续巡检并记录本地告警，`investigate` 提供 6 个受限只读工具多步取证并强制校验 `tool:N` 证据引用。
- **跨运行使用统计**：`harness history [task] --stats` 与 `harness jobs --stats` 只读汇总通过率、拦截率、耗时、Guard 阻断与 Token 消耗。

---

## 在本仓库自检

~~~powershell
harness plan tasks/self.json
harness run tasks/self.json
harness review tasks/self.json
~~~

自检全部使用临时项目与本机回环 HTTP 服务，无需模型密钥或外网。

---

## 安全与边界

- **非侵入与可逆**：绝不自动执行 `git commit`、`git push`、发布上线或外发源码/日志。
- **信任边界**：源码副本用于隔离文件改动，但任务命令仍以当前账户权限运行；请仅运行你信任的配置、项目与补丁，切勿将密钥或隐私数据写入任务配置。安全漏洞请通过 [SECURITY.md](SECURITY.md) 私密渠道反馈。

## 许可与致谢

- Developer Harness 原创代码采用 [MIT License](LICENSE) 开源。
- 少量改写自开源项目的组件保留各自的版权与许可声明，详见 [harness/assets/ORIGINS.md](harness/assets/ORIGINS.md)（含 [gstack MIT](harness/assets/gstack.LICENSE) 与 [HolmesGPT Apache-2.0](harness/assets/holmesgpt.LICENSE)）。
- 参与贡献请见 [CONTRIBUTING.md](CONTRIBUTING.md)。
