# Controlled Agent · 可控工具编排与幂等工作流引擎

本目录包含 Stage 2 旗舰实战项目 **Controlled Agent** 的参考实现（零外部运行时依赖，仅使用 Python 3.9+ 标准库、SQLite 与 `pytest`）。

## 目录结构

- `src/contracts.py`：强类型契约（`ToolSpec`、`ParamSpec`、`ExecutionState`、`ExecutionBudget`、`StepRecord`、`RunResult`）
- `src/registry.py`：工具注册中心、严格 Schema 校验、RBAC 角色白名单与 Owner 资源范围隔离
- `src/state_machine.py`：显式有限状态机（`VALID_TRANSITIONS`）、步数/Token 预算守卫与 SQLite 事务幂等台账
- `src/executor.py`：带指数退避重试、每工具熔断器（`CircuitBreaker`）、降级策略与 JSONL 回放日志的执行引擎
- `src/evaluator.py`：黄金评测集运行器（`GoldenEvaluator`），输出通过率与 P50/P95 延迟指标
- `src/approval.py`：HITL 审批门禁、调用指纹防漂移与单次恢复执行
- `src/chaos_sla.py`：确定性故障注入器、SLA 预算守卫与灰度发布门禁
- `verify.py`：运行单元测试并输出平台标准 Schema 2.0 验收报告

## 快速运行（在项目根目录执行）

```bash
MOYUAN_TEST_TARGET=reference python -m pytest tests/test_controlled_agent.py -v
python reference/verify.py --target reference
```
