# 一句话开发

## 启动

在有 tests 目录的 Python 项目根执行。默认使用登录后的 Codex CLI，独立进程以只读模式和临时会话运行。命令使用 --ignore-user-config，沿用本机登录，模型可通过 --model 指定。各角色只接收自己的上下文，不共享对话记录。

~~~powershell
harness auto "给结算金额增加固定折扣，最低为零，负折扣抛 ValueError"
~~~

从其他目录可用 --project 指定项目。带 pytest.ini 或 tests 下包含独立测试函数时优先尝试 pytest，否则使用 unittest。默认扫描根目录 Python 文件、包目录、src 和 tests。推荐对复杂项目指定已有的 --task 路径，沿用其源码范围、依赖和测试命令。原任务文件保留，需求取自本次命令行。

~~~powershell
python -m harness auto "为历史查询增加按状态过滤" --task tasks/self.json
~~~

--router 可指定受信任的本地路由脚本。多 Agent 模式会同时加载该脚本旁的 worker_coordinator.py。外部脚本拥有当前用户的执行权限，默认使用内置调度器。

## 宿主 Coding Agent 集成（`SKILL.md`）

若你日常主要在 Claude Code、Cursor、Codex 等外部 Coding Agent 中编写代码，建议将内置技能文档 [SKILL.md](../harness/assets/SKILL.md) 导出到目标项目：

~~~powershell
harness init --skill
~~~

导出的 `.harness/SKILL.md` 收录了 L0→L3 渐进调用路径与诚实门禁规范，宿主 Agent 可直接按需调用 `doctor`、`run`、`review --provider`、`accept`、`preflight`、`verify` 与 `investigate` 作为独立裁判，无需记忆全部 CLI 参数，也不必把全部编码环节交给内置 `auto`。

## 模型与数据

选择 DeepSeek 前，先在当前终端设置 DEEPSEEK_API_KEY。PowerShell 7 可通过掩码输入，避免明文进入命令历史。

~~~powershell
$env:DEEPSEEK_API_KEY = Read-Host "DeepSeek API key" -MaskInput
harness auto "给历史查询增加按状态过滤" --provider deepseek --review-provider codex
~~~

可分别指定 --model 和 --review-model。DeepSeek 调用官方 chat/completions 接口，默认 deepseek-flash。未设置审查提供商时使用同一服务的独立会话。模型请求按服务商规则计费，每次修复会有额外调用。

- 规划角色接收需求、文件名和测试命令。实现、测试和审查会接收选定源码，审查和修复还会接收改动差异或测试日志片段。请先确认项目允许发送给所选提供商。不要将密钥写入需求、代码、命令或任务文件。
- 检查命令和模型生成的代码在当前用户权限下执行。临时副本隔离文件改动，无法隔离网络或系统访问。只在可信项目和合适的本地环境运行。检查子进程会移除 DEEPSEEK_API_KEY，其他环境变量仍可能被继承。
- 只自动修改允许范围内的代码文件并新增测试。不会自动提交或发布。请使用能发现新增测试的命令。仅列出固定测试文件的命令可能漏掉新增用例。

## 模型预算与显式降级

`auto`、`resume`、`epic`、`epic-resume` 共享同一套按任务计量的预算与显式备用开关：

~~~powershell
harness auto "为历史查询增加按状态过滤" --max-calls 12 --token-limit 80000 --deadline 300 --retry-wait 15 --fallback-provider deepseek
~~~

- `--max-calls`：累计模型请求次数上限，跨并行调用、修复轮次以及 `resume` / `epic-resume` 累计。恢复时若未重新指定，默认沿用上次限制。
- `--token-limit`：已知 Token 总量达到阈值后停止派发，同样跨轮次与恢复累计。若提供商未返回用量信息，无法按阈值继续时会直接停止。
- `--deadline`：本次运行的模型调用时间预算（秒），单次请求的超时会自动裁剪到剩余时间预算内，耗尽后停止派发。
- `--retry-wait`：本次共享的限流等待预算（秒），默认不等待。仅在服务商返回 HTTP 429、502、503、504、529 时生效，优先按响应头 `Retry-After-Ms` / `Retry-After` 等待一次，且不超过剩余时间预算。
- `--fallback-provider`：仅在服务限流或过载且无可用等待预算（或等待重试后仍限流）时允许切换到指定的备用提供商（`codex` 或 `deepseek`）。默认不静默切换；账户额度不足、鉴权失败或返回格式错误不会触发切换。

每次调用的计量结果原子写入任务目录的 `usage.json`，记录 `limits`、本次 `totals`、跨恢复累计 `cumulative`、`wait_seconds` 与逐次 `attempts`（含角色、轮次、提供商、模型、状态、耗时及拆分后的 `uncached_input`、`cached_input`、`output_tokens`），不保存提示词正文。

## 如何判断完成

1. 在项目外准备源码副本，运行原有测试，保存需求基准。
2. 规划 Agent 选择文件并拆分验收条件；规划阶段会结合 `harness/context.py` 基于纯标准库 Python AST 静态分析装配的依赖、受影响调用方与关联测试提示（无需向量库或外部索引）。编码与测试 Agent 并行，只能提交各自职责范围的建议。
3. 先单独加入新测试记录改动前的结果，再合入实现运行检查。通过后要求实际测试数增加。
4. 候选测试通过后，先执行变更安全与诚实门禁（`guard`）扫描并计算风险驱动路由分级（`LIGHT` / `STANDARD` / `STRICT`）：若修改命中 `readonly_files` 受保护文件（`PROTECTED`）或检测到敏感凭据路径、硬编码密钥（`SECRET`，以 `sf-<12位哈希>` 脱敏编号记录），将直接阻止派发审查和写回工作区，并把脱敏摘要反馈给修复轮次；若检测到 `RH-1`（删减/跳过测试）、`RH-4`（未实现占位）、`RH-12`（非测试代码探测测试或 CI 环境变量）、`RH-13`（抑制类型/Linter）、`RH-14`（绕过 CI 或 Git Hook）、`RH-16`（空异常处理）或 `SECURITY`（高风险调用）等事实风险信号，会同当前风险分级与升级理由一并附加进审查证据交由独立审查判断。
5. 两个独立审查会话分别检查验证缺口和边界条件（`auto` 始终保留双视角审查以确保 `audit` 与跨轮收敛证据完整），审查证据中同时附带由 `harness/context.py` 静态装配的关联上下文（直接依赖、受影响调用方、关联测试与历史失败/未关闭阻塞）。任一阻塞都不能写回。测试不通过、门禁阻断或审查退回时，修复角色依据证据调整实现并重测。默认最多修复两轮，--retries 可设 0 至 5。
6. 写回前比较工作区和原始快照。写回后再次测试，核对文件集、内容和执行数，保存审查与验收记录。最终复测异常时保留已写入改动，状态为停止。
7. 打开目标项目 .harness/jobs 下对应任务的 summary.md。team.json 记录整体状态，每轮有单独的角色记录、差异与测试报告。ACCEPTED 表示本次本地验收通过，STOPPED 表示未取得完整验收证据。

## 跨模块开发和复审

需求涉及多个源文件时，规划 Agent 可以列出模块、依赖、读取文件和允许写入的文件。当前每次最多 12 个模块，最多 4 个编码请求并行。依赖环、未知依赖、未声明先后关系的读写冲突或范围外路径都会阻止派发。上游完成后，下游读取已合并的源码。测试 Agent 单独生成回归用例。

modules.json 保留每个工作项的输入和产物指纹、起止时间、依赖、最长依赖链和实际变更。失败后，下游保持阻塞，其他独立分支可以完成。resume 对成功模块再次比对模型、输入上下文和输出内容，仅复用仍匹配的建议。

reviews.json 按审查角色跟踪每轮问题。即使下一轮模型报告零阻塞，旧问题仍需原审查角色给出问题编号、当前文件中的代码片段和修复依据。缺少证据时不能写回。模型可以请求补测，测试角色只能在本轮新建的测试文件末尾追加，或再建新文件。

## 把复杂需求拆成可独立验收的任务

一项需求需要分步交付时，可以用 `epic` 拆成 1 至 12 张任务卡。先用 `--plan-only` 检查每张卡的验收条件和依赖，再决定是否继续执行。此功能需要可选扩展 `epic`。

~~~powershell
python -m pip install ".[epic]"
harness epic "为 CLI 增加过滤与导出能力" --plan-only
harness board .harness/epics/任务目录名 status
harness board .harness/epics/任务目录名 next
harness board .harness/epics/任务目录名 trace
harness board .harness/epics/任务目录名 lint
harness epic-resume .harness/epics/任务目录名
~~~

- `harness epic` 支持 `--project` 或 `--task`（互斥）、`--provider`、`--review-provider`、`--router`、`--retries` 以及前述预算与备用参数。产物写入目标项目 `.harness/epics/<目录名>/`，包含任务树（`epic-work/`）、`epic.json`、`trace.json`、`lint.json`、`usage.json` 和 `summary.md`。
- `--plan-only` 只完成任务卡拆分、需求覆盖追踪（`trace.json`）与规格检查（`lint.json`），状态停在 `PLANNED`，便于人工审阅后再继续。
- 执行时按依赖顺序逐张推进，每张卡独立走完编码、测试、双独立审查、复测和 `audit` 核验后才标记 `done`；任一卡中断会标记 `blocked` 并停止，全部任务卡验收后还会运行一次原任务整体回归，通过后整体标记 `ACCEPTED`。
- `harness epic-resume <root>` 从 `PLANNED` 或中断状态继续执行剩余任务卡，校验原始任务与规划指纹未变、延续 `usage.json` 累计预算，不重复执行已验收任务卡。
- `harness board <root> [status|next|trace|lint]` 以只读 JSON 查看任务树状态（默认 `status`）、可执行与阻塞队列（`next`）、需求覆盖追踪（`trace`）及规格检查（`lint`）。

## 中断恢复与巡检修复

~~~powershell
harness jobs
harness audit .harness/jobs/运行目录名
harness resume .harness/jobs/运行目录名
harness watch tasks/self.json --auto-repair --count 1
~~~

audit 对已验收任务检查两份独立审查意见、差异、候选测试和最终源码指纹。缺少记录、证据被替换或工作区已经变化时返回非零。历史验收本身不会被覆盖。早于此功能的任务没有绑定记录，不能通过 audit。

resume 使用已停止任务的配置创建新运行。选定源码未变时允许重用规划、初始实现和测试建议。基线、改动前回归、审查与复测都会重新执行。已完成的任务不会自动再次写回。要继续使用本机外部协调器，在 resume 时再次传入 --router。

在补测或修复通过后因模型服务中断而停止的任务，恢复时会核对候选的原始测试证据、重建修复和补测，并比对文件指纹。未关闭的问题会带入新一轮，旧审查不能直接替代本轮审查。跨仓库任务的目录、检查与通知设置详见[跨仓库与告警](跨仓库与告警.md)。

巡检在任务目录记录 monitor.json，展示最近十次检查及最近成功时间，原始记录继续保留。失败时保存 incident.json、diagnosis.json 和 diagnosis.md。按失败测试、异常和环境证据区分问题。仅在显式选择 --auto-repair 后，对首次出现且能在相同源码上复现的测试失败派发修复。该选项会将失败日志片段提供给模型。环境错误、证据不足、版本不符或仅有业务降级均不会直接触发代码改动。reproduction.json 保存复现结果，修复任务通过后还会用原任务复测，结果在 repair.json 中关联。

## 定时调度与调查

~~~powershell
python -m pip install ".[schedule]"
harness schedule tasks/schedule.json --preview
harness schedule tasks/schedule.json --once
harness schedule tasks/schedule.json
~~~

最后一条命令持续运行，Ctrl+C 停止。配置中每项的 task 路径相对于配置文件，cron 使用五段表达式，timezone 使用 IANA 时区名。样例只启用工作日上海时间 9 点的本项目自检。配置和任务内容每 5 秒重新读取。禁用会停止后续派发，正在运行的检查仍然完成。调度器不会注册系统服务，重启后从配置恢复，不补跑关机期间的检查。调度状态事件位于配置文件旁的 .harness/配置文件名/events。调度自动修复需同时设置 auto_repair 为 true 和启动参数 --allow-repair。

~~~powershell
harness investigate tasks/.harness/self.json/失败运行目录名
harness investigate tasks/.harness/self.json/失败运行目录名 --provider codex --max-steps 4
~~~

- **无模型本地模式**：只核对本地证据，汇总失败测试、异常、`changed_files`、`observation`、本地 `alerts.sqlite3` 活跃摘要、精简后的 JUnit 堆栈，以及 `harness/context.py` 基于确定性 Python AST 静态分析生成的 `related_context`（核心文件、直接依赖、受影响调用方与关联测试，无需向量库或外部索引），生成 `diagnosis.json` 和 `diagnosis.md`。
- **多步只读取证模式（`--provider codex|deepseek`，`--max-steps N` 默认 4）**：模型既可直接返回假设，也可在限定步数内按需调用 6 个白名单只读本地工具（不执行任何 Shell 命令、不修改任何文件、单次输出上限 4000 字符）：
  - `read_log_tail(lines=80)`：读取 `command.log` 末尾 1–500 行
  - `search_log(pattern, max_matches=20)`：在 `command.log` 检索匹配行（1–100 条，防复杂嵌套量词并带 1 秒超时）
  - `read_junit_failures()`：提取 `tests.xml` 及 `suites/*/tests.xml` 失败堆栈
  - `read_alert_history(limit=10)`：以 SQLite 只读模式查询相邻 `alerts.sqlite3` 活跃异常与最近事件（1–50 条）
  - `read_observation()`：按白名单字段读取 `observation.json`
  - `read_file_excerpt(path, start=1, end=80)`：仅限读取本次快照 `files` 列表中的源码片段（单次最多 200 行，拒绝绝对路径、`..` 越权、符号链接与挂载点）
- **防循环与引用核验**：同一会话内以相同参数重复调用同一工具会被拦截并返回错误提示；模型给出的每条假设 `sources` 必须引用非空本地事实键或已成功的工具回执（如 `tool:1`），步数耗尽仍未收敛出合法假设时会明确报错，绝不编造依据。所有取证步骤写入 `diagnosis.json` 的 `tool_trace`，并在 `diagnosis.md` 渲染“调查取证记录”小节。重新调查会更新诊断文件，不改原始测试结果。
