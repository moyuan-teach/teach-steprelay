# Controlled Agent · 持久化 DAG 工作流、人工审批与失败补偿

## 先启动完整服务

在 SQLite 中持久化任务图、租约与审批决定。多个工作线程并行领取就绪节点，执行重试、撤销和事件回放。通过 HTTP 或 CLI 驱动工单，比较进程恢复和重复提交的结果。

使用 Python 3.12。从官网下载的压缩包解压后进入 `service/`，已克隆独立工程则从仓库根目录开始。以下两条命令各在该目录执行，第一条启动服务，第二条在另一终端运行系统测试。无需先完成分章练习。

```bash
python3 -m controlled_agent serve
python3 -m unittest discover -s integration -v
```

浏览器打开 `http://127.0.0.1:8765`。用示例工单观察并行节点。等任务进入审批后重启服务，保留同一个数据库，由另一名复核员审批。再用 python3 -m controlled_agent demo --rollback 复现实验性补偿。启动参数、存储位置与使用边界见服务目录的 `RUNBOOK.md`。演练使用合成数据，无需生产密钥。

## 再做分章练习

回到包含 `starter/` 和 `tests/` 的根目录。服务测试与下方 Python 练习分别运行。验收报告只统计分章练习，系统实战另外提交一条跨重启工作流的事件序列、审批输入指纹、重试次数和发件箱撤销凭证。

Stage 2 旗舰项目 **Controlled Agent** 本地骨架（零第三方运行时依赖，仅用 Python 3.9–3.13、`sqlite3`、`pytest`）。按 8 章补齐 `# TODO(chapter-N)`，构建防越权、防重复写、带三态熔断、HITL 审批门禁、混沌 SLA 守卫与回放的可控 Agent 运行时。

## 从章节向导开始

在包含 `starter/` 和 `tests/` 的目录中运行。向导会显示处理流程和 8 章对应的源码位置。在交互式终端输入章号即可查看本章检查重点并运行测试，按回车退出。

```bash
python3 starter/guide.py
python3 starter/guide.py 2
python3 starter/guide.py all
```

第 1 章检查预置基线，其余章节遇到首个失败就停止，便于定位。练习中的 `NotImplementedError` 表示还要补齐相应的 TODO。交付前运行 `all` 调用原有的 `verify.py`，按评分维度查看复查章号，并更新项目根目录的 `verification-report.json`。默认始终检查 `starter/`。

## 1. 工作目录与环境预检

> **统一交付根目录约定**：以下所有命令均在**项目交付根目录**执行（同时包含 `starter/` 与 `tests/`）：
> - 下载 `starter.zip` 解压后：直接进入解压根目录即可。
> - 克隆独立公开仓（`teach-controlled-agent`）：进入仓库根目录即可。
> - 在平台 Monorepo 中练习：先执行 `cd content/projects/controlled-agent`。
> - 跨平台提示：Windows PowerShell/CMD 直接运行 `python`；macOS/Linux 如无 `python` 别名可用 `python3` 替代。

```bash
python --version && python -m pytest --version
```

默认离线确定性运行（`starter/src/llm_adapter.py` 走 `deterministic-mock`）；如需联调外部 OpenAI 兼容模型，可选配 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`。

## 2. 目录与模块映射

```text
<项目交付根目录>/
├── README.md                    # 本实验手册
├── tests/
│   └── test_controlled_agent.py # 16 项回归测试（15 项领域契约 + 1 项真实报告核验，默认测 starter/）
└── starter/
    ├── verify.py                # Schema 2.0 验收脚本 -> ./verification-report.json
    └── src/
        ├── contracts.py         # [Ch1 预置] ExecutionState、ToolSpec、Budget、RunResult
        ├── registry.py          # [Ch2 TODO] Allowlist、RBAC、严格 Schema、Owner 隔离
        ├── state_machine.py     # [Ch3 TODO] FSM 迁移矩阵、预算守卫、SQLite 幂等台账
        ├── executor.py          # [Ch4/5 TODO] 预检、指数退避、三态熔断、降级、ReplayLog
        ├── evaluator.py         # [Ch5 TODO] GoldenEvaluator 与 P50/P95
        ├── approval.py          # [Ch7 TODO] HITL 审批门禁、调用指纹防漂移与单次恢复
        ├── chaos_sla.py         # [Ch8 TODO] 确定性故障注入、SLA 预算守卫与灰度发布门禁
        └── llm_adapter.py       # [预置] 双模 LLM 适配器
```

## 3. Chapter 1–8 TODO 实现指南

1. **Ch1（`starter/src/contracts.py`）**：已预置。精读 7 态 `ExecutionState`、`ExecutionBudget.validate()` 与 `to_dict()`。
2. **Ch2（`starter/src/registry.py`）**：补全 `register`/`list_tools`/`get_authorized_spec`/`validate_args`，拦截非白名单（`ToolNotFoundError`）、RBAC 越权（`ToolPermissionError`）、未知键/`bool` 冒充 `int`（`SchemaValidationError`）及 `{owner}-` 前缀防 IDOR。
3. **Ch3（`starter/src/state_machine.py`）**：补全 `canonical_plan_fingerprint`（`sort_keys=True, allow_nan=False` SHA-256）、`WorkflowStateMachine.transition`/`check_and_consume`，及 `IdempotencyStore`（`tasks`/`notes` 建表、`validate_identity`/`lookup`、`BEGIN IMMEDIATE` 原子 `save_result` 冲突检测、`ON CONFLICT DO NOTHING` 取消墓碑 `cancel`、`record_note`/`note_count`）。
4. **Ch4（`starter/src/executor.py`）**：补全三态 `CircuitBreaker`（`state`/`allow`/`record_success`/`record_failure`）与 `ControlledExecutor.run`（幂等/墓碑 -> 全计划预检 -> 预算扣减 -> 仅 `TransientToolError` 退避 -> 熔断短路与 `fallbacks` -> 终态落账）。
5. **Ch5（`starter/src/executor.py` & `starter/src/evaluator.py`）**：补全 `ReplayLog.append`/`to_jsonl`（递增 `seq`、`sort_keys=True`），及最近秩法 `percentile` 与 `GoldenEvaluator.evaluate`（正负向断言与 P50/P95）。
6. **Ch6（`starter/verify.py`）**：熟悉 Schema 2.0 门禁、双 SHA-256 摘要与四维 Rubric 验收。
7. **Ch7（`starter/src/approval.py`）**：补全 `compute_call_fingerprint` 与 `ApprovalGate`（防自批、防漂移、防重放、TTL 过期兜底）。
8. **Ch8（`starter/src/chaos_sla.py`）**：补全 `DeterministicFaultInjector`、`BudgetSLAGuard` 与 `evaluate_canary_rollout`，全量 16 项通过并生成 `score=100.0` 报告。

## 4. 分章测试与 Schema 2.0 验收（交付根目录执行）

> **默认目标契约**：`tests/test_controlled_agent.py` 与 `starter/verify.py` 默认**始终测试 `starter/`**（零静默回退）。仅在包含 `reference/` 的完整仓库中核对参考基线时，才显式指定 `MOYUAN_TEST_TARGET=reference` 或 `--target reference`。

```bash
# 按章筛选运行（默认测试 starter/）
python -m pytest tests/test_controlled_agent.py -k "schema or unauthorized or owner_scope" -v
python -m pytest tests/test_controlled_agent.py -k "state_machine or idempotent or cancel or budget" -v
python -m pytest tests/test_controlled_agent.py -k "retry or circuit or replay_log or golden_evaluator" -v
python -m pytest tests/test_controlled_agent.py -k "hitl" -v
python -m pytest tests/test_controlled_agent.py -k "chaos or canary" -v

# 全量 16 项（15 项领域测试 + 1 项真实 verify.py 报告核验）+ 生成 ./verification-report.json
python -m pytest tests/test_controlled_agent.py -v
python starter/verify.py
```

在包含 `reference/` 的仓库中核对参考基线（写出独立 `verification-report.reference.json`，不覆盖你的报告）：

```bash
# macOS / Linux
MOYUAN_TEST_TARGET=reference python -m pytest tests/test_controlled_agent.py -v
python starter/verify.py --target reference

# Windows PowerShell
$env:MOYUAN_TEST_TARGET="reference"; python -m pytest tests/test_controlled_agent.py -v
python starter/verify.py --target reference
```

`starter/verify.py` 绑定 `workspace_digest` 与 `tests_digest`，退出码 `0` 表示通过（`passed=true, score=100.0, target="starter"`）。

## 5. 四维 Rubric（100 分）

| 维度 ID | 权重 | 核心验收项 | `-k` 关键词 |
| :--- | :---: | :--- | :--- |
| `schema-rbac-guard` | **25** | Allowlist、RBAC、未知键/`bool` 拦截、Owner 隔离 | `schema`, `unauthorized`, `owner_scope` |
| `state-machine-idempotency` | **25** | FSM 终态不可逆、预算/SLA 守卫、HITL 审批与 SQLite 幂等/冲突/墓碑 | `state_machine`, `idempotent`, `cancel`, `budget`, `hitl` |
| `retry-circuit-replay` | **30** | 指数退避、三态熔断短路与降级、递增 `seq` JSONL | `retry`, `circuit`, `replay_log` |
| `golden-evaluation` | **20** | 正负向黄金集、P50/P95、灰度门禁、Schema 2.0 报告 | `golden`, `verify_script`, `canary` |

## 6. 故障排查

- **`bool` 绕过 `int`**：用 `type(v) is int` / `type(v) in (int, float)`，勿用 `isinstance`。
- **SQLite 串扰**：用例用独立 `:memory:`；`save_result` 用 `BEGIN IMMEDIATE`，指纹加 `sort_keys=True, allow_nan=False`。
- **取消后复活**：`cancel()` 用 `ON CONFLICT DO NOTHING` 写墓碑，禁 `DELETE`。
- **重试与熔断冲突**：重试前查 `breaker.allow()`，协调阈值与重试次数。
- **评测假阳性**：`expected_exception` 未抛异常须判 `passed=False`。
