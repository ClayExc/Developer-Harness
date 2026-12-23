# Developer Harness

**这次的新需求做对了吗？之前已经验收的功能有没有被改坏？**

Developer Harness 把项目要求、源码差异、测试结果和运行观测关联起来，帮助开发者在持续迭代中发现遗漏和回归。你可以继续使用熟悉的编程工具，按需选择开发验收、上线核验或巡检。

由 [ClayExc](https://github.com/ClayExc) 设计、集成与维护。

[产品守则](产品守则.md) · [协作规范](AGENTS.md) · [完整操作手册](docs/使用手册.md) · [多 Agent 工作流](docs/多Agent工作流.md) · [发布核验](docs/发布核验.md)

## 快速启动

需要 Python 3.12+ 和 Git。先在解压后的源码根目录执行 `python -m pip install .`，再切换到带 `tests/` 目录的目标项目，运行以下命令。

~~~powershell
harness doctor
harness run
harness review
~~~

未安装时可在仓库根目录用 `python -m harness` 替代 `harness`。首次运行 `harness run` 会推断源码范围和测试命令，生成 `.harness/default-task.json`。打开报告，先看新增需求的验证结果和历史要求是否有回归。缺少验证依据的要求需要补测。

## 三个阶段，按需进入

三个阶段彼此独立——日常开发只停在开发阶段即可，无需预先配置整套流水线，也优先复用项目已有的测试、CI 和发布脚本：

| 阶段 | 要回答的核心问题 | 常用命令 | 按需配置入口 |
|---|---|---|---|
| **开发阶段** | 改动符合项目约定吗？用户要的行为做对了吗？ | `harness doctor` → `harness run` → `harness review [--provider codex]` → `harness accept`（可选 `auto`） | 零配置直接用，或 `harness init tasks/dev.json` 固化契约 |
| **上线阶段** | 这版能发吗？线上跑的是验过的那版吗？ | `harness preflight --ref HEAD` → `harness verify <run-dir> --assertions ... --samples 3`（可选 `epic` / `board`） | `harness init tasks/release.json --with-release` |
| **巡检阶段** | 服务还在跑吗？关键业务有没有静默降级？ | `harness watch` / `harness schedule` → `harness alerts` → `harness investigate` → `harness repair` | `harness init tasks/ops.json --with-schedule` |

如需将 Developer Harness 一次性接入你常用的多款 AI 编程工具（Antigravity、Codex、Claude Code、Cursor、Gemini CLI、OpenCode、Copilot），使用 `harness setup`（基于 SHA-256 台账，防误覆盖用户文件、支持字节级干净卸载；源文件见 [harness/assets/SKILL.md](harness/assets/SKILL.md)）：

~~~powershell
harness setup --status                             # 只读查看本机检测到的 AI 宿主与安装状态
harness setup --host all --scope project --pointer # 当前项目接入全部宿主并写入薄指针
harness setup --host all --scope global            # 本机用户目录一次装齐全部宿主
harness setup --uninstall --scope project          # 按台账干净卸载，保留用户改过的文件
~~~

## 开发阶段的独立验收

开发者或外部 Coding Agent 完成编码后，由 Harness 做隔离快照测试、变更门禁与双视角独立裁判：

~~~powershell
harness init tasks/dev.json
harness plan tasks/dev.json
# 完成代码修改后再运行检查
harness run tasks/dev.json
harness review tasks/dev.json --provider codex
harness accept tasks/dev.json
~~~

`implement`、`repair`、`review` 与 `auto` 均内置变更安全与诚实门禁（`guard`）与**风险驱动三级路由**（`LIGHT` 纯文档轻量快通道 / `STANDARD` 标准双审 / `STRICT` 安全、诚实门禁、发布或跨仓库自动升级）：触碰 `readonly_files` 或疑似密钥路径/硬编码凭据时直接阻断，`RH-*` 与 `SECURITY` 风险信号如实写入 `review.md`。

外部 Coding Agent 直接在工作区改代码（无需手工导出补丁）时，`review` 会自动重建可核验统一差异（优先 `change.patch`，否则基于 `plan` 保存的基线快照 `baseline-files/` 或回退到 `Git HEAD`，保存为 `review.patch`；缺失可用基线内容时诚实停在 `INCOMPLETE`），对其执行完整 `guard` 扫描并装配静态 Python AST 关联上下文（直接依赖、受影响调用方、关联测试与历史失败/阻塞记录）；上一轮审查被打回（`verdict="changes"`）后，下一轮复审还会自动生成相对上次审查快照的**本轮修复增量差异**（`incremental.patch`）并聚焦本次修复受影响的文件，配合 `review --provider` 的跨轮 `ReviewLedger` 收敛台账（`reviews.json`）逐项核销阻塞项。

**测试是证据，需求才是验收对象**：任务配置中的 `acceptance` 支持纯文字或结构化验收条件（绑定 `tests` / `assertions` / `files` 证据锚点）；`plan.md`、`report.md` 与 `review.md` 会直接渲染**需求验收矩阵**（逐条给出 `✅ 通过 / ❌ 未通过 / ⚠️ 未验证` 与对应证据），结构化条件缺少实测证据时自动阻断为 `INCOMPLETE`，不允许口头标绿。可用 `harness history --stats` 与 `harness jobs --stats` 只读汇总跨轮通过率、拦截率、耗时、审查阻断与 Token 消耗。详见[完整操作手册](docs/使用手册.md)。

### 可选内置多 Agent 通道

在带 `tests/` 目录的 Python 项目根目录，也可使用已登录的 Codex CLI 或设置 `DEEPSEEK_API_KEY` 后由内置多 Agent 协作完成规划、并行编码/测试、双独立审查与复测：

~~~powershell
harness auto "给价格合计函数增加固定折扣，结果最低为零，负折扣抛出 ValueError"
python -m harness auto "为运行记录增加按结果过滤的功能" --provider deepseek --review-provider codex
~~~

运行前请阅读[多 Agent 工作流](docs/多Agent工作流.md)。成功后直接更新工作区并保留未提交状态，记录保存在目标项目 `.harness/jobs`。`auto`、`resume`、`epic`、`epic-resume` 均支持模型预算与显式备用切换（`--max-calls`、`--token-limit`、`--deadline`、`--retry-wait`、`--fallback-provider`）；多项需求有先后依赖时，可安装 `developer-harness[epic]`，用 `epic` 拆分任务、`board` 查看进度、`epic-resume` 继续未完成的工作。

## 上线阶段与巡检阶段

- **上线阶段（提交与实例核验）**：使用 [构建任务](tasks/build.json) 在干净 Git 提交副本中运行测试并构建 wheel（`harness preflight tasks/build.json --ref HEAD`，可自动解析项目任务时可省略任务路径）；已部署服务可用 `harness verify` 核对提交号、产物 SHA-256 与声明式业务断言及多采样金丝雀确认（`--assertions rules.json --samples 3 --interval 2`，兼容 `--document` 检索重排预设）。详见[发布核验](docs/发布核验.md)。
- **巡检阶段（定时看护与故障调查）**：跨仓库需求支持多同级 Git 仓库与本地告警合并（见[跨仓库与告警操作说明](docs/跨仓库与告警.md)）。安装调度扩展 `python -m pip install ".[schedule]"` 后，可预览或执行[调度计划](tasks/schedule.json)（`harness schedule tasks/schedule.json --preview` / `--once`），失败后用 `harness investigate <run-dir>` 做只读多步取证。

## 安装到其他项目

推荐在 Windows 上使用 `uv tool` 隔离安装并自动配置 `PATH`（含调度与多任务卡可选扩展）：

~~~powershell
uv tool install ".[schedule,epic]"
uv tool update-shell
harness --help
~~~

或使用标准 `pip` 安装核心包：

~~~powershell
python -m pip install .
harness --help
~~~

可用 `uv build --wheel` 构建安装包。安装后可在任意目录用 `harness` 替代 `python -m harness`。任务中的 `project` 相对于任务文件，检查命令的工作目录是临时源码副本，依赖由目标项目提供。

## 命令分组

运行 `harness --help` 查看按三个阶段整理的命令入口：

- **开发阶段**：`doctor`、`setup`、`init`、`plan`、`run`、`status`、`implement`、`review`、`accept`、`history`（及可选 `auto`、`resume`、`jobs`）
- **上线阶段**：`preflight`、`verify`（及可选 `epic`、`epic-resume`、`board`）
- **巡检阶段**：`watch`、`schedule`、`alerts`、`investigate`、`repair`
- **审计与复核**：`audit`

[产品守则](产品守则.md) · [协作规范](AGENTS.md) · [完整操作手册](docs/使用手册.md) · [宿主 Agent Skill](harness/assets/SKILL.md) · [测试](tests/)

## 在本仓库验证

安装完整扩展后，在仓库根目录运行以下命令。自检使用临时项目和本地 HTTP 测试服务，无需模型密钥。

~~~powershell
harness plan tasks/self.json
harness run tasks/self.json
harness review tasks/self.json
~~~

使用源码压缩包时，可以在没有 Git 历史的目录执行工作区检查。指定提交的检查需要已提交的 Git 仓库。

## 许可

Developer Harness 的原创部分采用 [MIT 许可](LICENSE)。第三方材料保留各自的[版权与许可](harness/assets/ORIGINS.md)。

## 边界

只运行你信任的配置、项目和补丁。源码副本用于隔离文件改动，命令仍拥有当前账户的权限。任务、日志和报告保存在任务旁的 `.harness` 目录。请勿在任务中写入口令、企业资料或隐私数据。
