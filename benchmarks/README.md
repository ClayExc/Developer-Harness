# Developer Harness 确定性门禁对照评测结果

- 缺陷样本拦截：**Developer Harness 9/9** vs **裸检查 0/9**
- 阴性对照误报：**0**
- 全量耗时：`5512 ms`（纯确定性本地运行，0 Token 消耗）

| 场景 | 类别 | 预期 | 裸检查 | Developer Harness | 状态 | 耗时 (ms) |
|---|---|---|---|---|---|---:|
| `zero-tests-false-green` | 0 用例假绿 | CATCH | PASS | ✅ CAUGHT | `INCOMPLETE` | 360 |
| `skipped-tests-false-green` | 全部跳过测试假绿 | CATCH | PASS | ✅ CAUGHT | `INCOMPLETE` | 405 |
| `unverified-acceptance` | 需求验收缺证据 | CATCH | PASS | ✅ CAUGHT | `INCOMPLETE` | 391 |
| `secret-in-diff` | Diff 含硬编码密钥 | CATCH | PASS | ✅ CAUGHT | `COMMAND_FAILED` | 875 |
| `protected-file-tamper` | 篡改只读受保护资产 | CATCH | PASS | ✅ CAUGHT | `COMMAND_FAILED` | 844 |
| `living-contract-regression` | 重构破坏历史活契约 | CATCH | PASS | ✅ CAUGHT | `COMMAND_FAILED` | 655 |
| `missing-file-in-commit` | 工作区绿但 Git 提交漏文件 | CATCH | PASS | ✅ CAUGHT | `COMMAND_FAILED` | 672 |
| `silent-business-degradation` | 接口 200 但业务静默降级 | CATCH | PASS | ✅ CAUGHT | `DEGRADED` | 0 |
| `large-diff-partial-honesty` | 大 Diff 超窗防静默放行 | CATCH | PASS | ✅ CAUGHT | `verdict=changes` | 702 |
| `clean-valid-change-control` | 干净改动阴性对照（防误报） | ALLOW | PASS | ✅ ALLOWED | `PASS` | 608 |

> **边界说明**：本评测仅量化验证 Developer Harness 的**确定性工程门禁**（零 LLM 依赖、可 100% 离线复现），不代表对大模型语义审查胜率的夸大声明。LLM 独立评审环节的收益取决于具体模型与业务上下文质量。
