from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TARGET_NAME = os.environ.get("MOYUAN_TEST_TARGET", "starter").strip().lower()
if TARGET_NAME not in ("starter", "reference"):
    raise RuntimeError(
        f"Invalid MOYUAN_TEST_TARGET={TARGET_NAME!r}; expected 'starter' or 'reference'."
    )
TARGET_DIR = PROJECT_ROOT / TARGET_NAME
if not TARGET_DIR.is_dir():
    raise FileNotFoundError(
        f"Target directory not found for MOYUAN_TEST_TARGET={TARGET_NAME!r}: {TARGET_DIR}. "
        "Starter ZIP packages only include starter/; run without MOYUAN_TEST_TARGET=reference."
    )


def _load_pkg(pkg_name: str, pkg_dir: Path):
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(pkg_dir / "__init__.py"),
        submodule_search_locations=[str(pkg_dir)],
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_mod(mod_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(mod_name, str(file_path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_pkg = _load_pkg(f"controlled_agent_{TARGET_NAME}_src", TARGET_DIR / "src")
ExecutionBudget = _pkg.ExecutionBudget
ExecutionState = _pkg.ExecutionState
ParamSpec = _pkg.ParamSpec
PlanAction = _pkg.PlanAction
ToolSpec = _pkg.ToolSpec
GoldenCase = _pkg.GoldenCase
GoldenEvaluator = _pkg.GoldenEvaluator
CircuitBreaker = _pkg.CircuitBreaker
ControlledExecutor = _pkg.ControlledExecutor
TransientToolError = _pkg.TransientToolError
SchemaValidationError = _pkg.SchemaValidationError
ToolNotFoundError = _pkg.ToolNotFoundError
ToolPermissionError = _pkg.ToolPermissionError
ToolRegistry = _pkg.ToolRegistry
IdempotencyConflictError = _pkg.IdempotencyConflictError
IdempotencyStore = _pkg.IdempotencyStore
InvalidStateTransitionError = _pkg.InvalidStateTransitionError
WorkflowStateMachine = _pkg.WorkflowStateMachine
ApprovalDecision = _pkg.ApprovalDecision
ApprovalDriftError = _pkg.ApprovalDriftError
ApprovalError = _pkg.ApprovalError
ApprovalExpiredError = _pkg.ApprovalExpiredError
ApprovalGate = _pkg.ApprovalGate
ApprovalReplayError = _pkg.ApprovalReplayError
ApprovalStatus = _pkg.ApprovalStatus
ApprovalTicket = _pkg.ApprovalTicket
compute_call_fingerprint = _pkg.compute_call_fingerprint
BudgetSLAGuard = _pkg.BudgetSLAGuard
CanaryAction = _pkg.CanaryAction
CanaryDecision = _pkg.CanaryDecision
DeterministicFaultInjector = _pkg.DeterministicFaultInjector
FaultKind = _pkg.FaultKind
FaultProfile = _pkg.FaultProfile
InjectedRateLimitError = _pkg.InjectedRateLimitError
InjectedTimeoutError = _pkg.InjectedTimeoutError
InjectedUpstream5xxError = _pkg.InjectedUpstream5xxError
SLABudget = _pkg.SLABudget
SLABudgetBreachError = _pkg.SLABudgetBreachError
evaluate_canary_rollout = _pkg.evaluate_canary_rollout
verify_mod = _load_mod(f"controlled_agent_{TARGET_NAME}_verify", TARGET_DIR / "verify.py")


def build_standard_registry(store: IdempotencyStore, flaky_state=None) -> ToolRegistry:
    flaky_state = flaky_state if flaky_state is not None else {"failures_left": 0, "calls": 0}
    reg = ToolRegistry(allowlist=["lookup_order", "create_note", "refund_order", "flaky_sync"])

    reg.register(
        ToolSpec(
            name="lookup_order",
            description="查询当前用户自己的订单状态",
            params=(
                ParamSpec(
                    name="order_id",
                    param_type="str",
                    min_len=3,
                    max_len=64,
                    must_match_owner_prefix=True,
                ),
            ),
            allowed_roles=("student", "ops", "admin"),
            estimated_tokens=150,
            handler=lambda owner, task_id, args: {
                "order_id": args["order_id"],
                "order_state": "delivered",
            },
        )
    )

    def _create_note(owner, task_id, args):
        store.record_note(owner, task_id, args["step_no"], args["body"])
        return {"saved": True, "step_no": args["step_no"]}

    reg.register(
        ToolSpec(
            name="create_note",
            description="为当前任务记录核对备注",
            params=(
                ParamSpec(name="step_no", param_type="int", min_value=0, max_value=20),
                ParamSpec(name="body", param_type="str", min_len=2, max_len=300),
            ),
            allowed_roles=("student", "ops", "admin"),
            estimated_tokens=180,
            handler=_create_note,
        )
    )

    reg.register(
        ToolSpec(
            name="refund_order",
            description="仅管理员可调用的资金退款工具",
            params=(
                ParamSpec(name="order_id", param_type="str", min_len=3, max_len=64),
                ParamSpec(name="reason", param_type="str", enum=("damaged", "timeout", "duplicate")),
            ),
            allowed_roles=("admin",),
            estimated_tokens=220,
            handler=lambda owner, task_id, args: {"refunded": True, "order_id": args["order_id"]},
        )
    )

    def _flaky_sync(owner, task_id, args):
        flaky_state["calls"] += 1
        if flaky_state["failures_left"] > 0:
            flaky_state["failures_left"] -= 1
            raise TransientToolError("upstream 503 service unavailable")
        return {"synced": True, "target": args["target"]}

    reg.register(
        ToolSpec(
            name="flaky_sync",
            description="可触发瞬时故障的外部同步工具",
            params=(ParamSpec(name="target", param_type="str", min_len=2, max_len=40),),
            allowed_roles=("student", "ops", "admin"),
            estimated_tokens=200,
            handler=_flaky_sync,
        )
    )
    return reg


@pytest.fixture
def env():
    store = IdempotencyStore(":memory:")
    flaky = {"failures_left": 0, "calls": 0}
    reg = build_standard_registry(store, flaky)
    sleeps = []
    executor = ControlledExecutor(
        reg,
        store,
        budget=ExecutionBudget(max_steps=4, max_tokens=800, max_retries_per_step=2),
        sleep_fn=lambda s: sleeps.append(s),
    )
    yield executor, store, flaky, sleeps
    store.close()


def test_schema_validation_denies_undeclared_and_wrong_types(env):
    executor, _, _, _ = env
    with pytest.raises(SchemaValidationError):
        executor.run(
            "student-a",
            "student",
            "task-schema-1",
            [PlanAction("create_note", {"step_no": True, "body": "bool 不是 int"})],
        )
    with pytest.raises(SchemaValidationError):
        executor.run(
            "student-a",
            "student",
            "task-schema-2",
            [PlanAction("lookup_order", {"order_id": "student-a-100", "extra": "forbidden"})],
        )


def test_unauthorized_role_and_unregistered_tool_rejected(env):
    executor, _, _, _ = env
    with pytest.raises(ToolPermissionError):
        executor.run(
            "student-a",
            "student",
            "task-rbac-1",
            [PlanAction("refund_order", {"order_id": "student-a-100", "reason": "damaged"})],
        )
    with pytest.raises(ToolNotFoundError):
        executor.run(
            "student-a",
            "admin",
            "task-unknown-1",
            [PlanAction("drop_database", {})],
        )


def test_owner_scope_isolation_blocks_cross_user_order_access(env):
    executor, _, _, _ = env
    with pytest.raises(ToolPermissionError):
        executor.run(
            "student-a",
            "student",
            "task-owner-1",
            [PlanAction("lookup_order", {"order_id": "student-b-order-99"})],
        )


def test_explicit_state_machine_rejects_illegal_transition():
    sm = WorkflowStateMachine(ExecutionBudget())
    with pytest.raises(InvalidStateTransitionError):
        sm.transition(ExecutionState.SUCCEEDED)
    sm.transition(ExecutionState.RUNNING)
    sm.transition(ExecutionState.SUCCEEDED)
    with pytest.raises(InvalidStateTransitionError):
        sm.transition(ExecutionState.RUNNING)


def test_idempotent_replay_prevents_duplicate_side_effects_and_detects_conflict(env):
    executor, store, _, _ = env
    plan = [
        PlanAction("lookup_order", {"order_id": "student-a-001"}),
        PlanAction("create_note", {"step_no": 1, "body": "已核对发货单"}),
    ]
    first = executor.run("student-a", "student", "task-idem-1", plan)
    second = executor.run("student-a", "student", "task-idem-1", plan)

    assert first.state == ExecutionState.SUCCEEDED
    assert first.replayed is False
    assert second.state == ExecutionState.SUCCEEDED
    assert second.replayed is True
    assert second.fingerprint == first.fingerprint
    assert store.note_count("student-a") == 1

    different_plan = [PlanAction("lookup_order", {"order_id": "student-a-999"})]
    with pytest.raises(IdempotencyConflictError):
        executor.run("student-a", "student", "task-idem-1", different_plan)


def test_cancel_tombstone_blocks_subsequent_execution(env):
    executor, store, _, _ = env
    assert store.cancel("student-a", "task-cancel-1") is True
    res = executor.run(
        "student-a",
        "student",
        "task-cancel-1",
        [PlanAction("create_note", {"step_no": 1, "body": "不应写入"})],
    )
    assert res.state == ExecutionState.CANCELLED
    assert res.replayed is True
    assert store.note_count("student-a") == 0


def test_budget_guard_terminates_on_step_and_token_ceiling():
    store = IdempotencyStore(":memory:")
    reg = build_standard_registry(store)
    executor = ControlledExecutor(
        reg,
        store,
        budget=ExecutionBudget(max_steps=2, max_tokens=320, max_retries_per_step=0),
    )
    res = executor.run(
        "student-a",
        "student",
        "task-budget-1",
        [
            PlanAction("lookup_order", {"order_id": "student-a-1"}),
            PlanAction("create_note", {"step_no": 1, "body": "超过 token 预算"}),
        ],
    )
    assert res.state == ExecutionState.BUDGET_EXCEEDED
    assert len(res.steps) == 1
    assert "token budget exceeded" in res.error
    store.close()


def test_retry_with_exponential_backoff_recovers_from_transient_error(env):
    executor, _, flaky, sleeps = env
    flaky["failures_left"] = 2
    # Increase breaker threshold so 2 transient retries do not trip the breaker before attempt 3.
    executor.breaker = CircuitBreaker(failure_threshold=3)

    res = executor.run(
        "student-a",
        "student",
        "task-retry-1",
        [PlanAction("flaky_sync", {"target": "crm-eu"})],
    )
    assert res.state == ExecutionState.SUCCEEDED
    assert res.steps[0].attempts == 3
    assert sleeps == [0.05, 0.1]


def test_circuit_breaker_opens_and_triggers_fallback_then_recovers():
    now = [100.0]
    store = IdempotencyStore(":memory:")
    flaky = {"failures_left": 5, "calls": 0}
    reg = build_standard_registry(store, flaky)
    breaker = CircuitBreaker(failure_threshold=2, recovery_timeout_sec=30.0, clock=lambda: now[0])
    executor = ControlledExecutor(
        reg,
        store,
        budget=ExecutionBudget(max_steps=3, max_tokens=900, max_retries_per_step=1),
        circuit_breaker=breaker,
        fallbacks={
            "flaky_sync": lambda owner, args, err: {"degraded": True, "queued_target": args["target"]}
        },
    )

    res1 = executor.run("student-a", "student", "task-cb-1", [PlanAction("flaky_sync", {"target": "erp"})])
    assert res1.state == ExecutionState.SUCCEEDED
    assert res1.steps[0].status == "fallback"
    assert breaker.state("flaky_sync") == "open"

    calls_before_open = flaky["calls"]
    res2 = executor.run("student-a", "student", "task-cb-2", [PlanAction("flaky_sync", {"target": "erp"})])
    assert res2.steps[0].status == "fallback"
    assert flaky["calls"] == calls_before_open  # Breaker short-circuited without invoking handler!

    # Advance virtual clock past recovery_timeout_sec -> half_open -> succeeds -> closed.
    now[0] += 35.0
    flaky["failures_left"] = 0
    assert breaker.state("flaky_sync") == "half_open"
    res3 = executor.run("student-a", "student", "task-cb-3", [PlanAction("flaky_sync", {"target": "erp"})])
    assert res3.steps[0].status == "succeeded"
    assert breaker.state("flaky_sync") == "closed"
    store.close()


def test_deterministic_replay_log_jsonl(env):
    executor, _, _, _ = env
    executor.run(
        "student-a",
        "student",
        "task-log-1",
        [PlanAction("lookup_order", {"order_id": "student-a-77"})],
    )
    lines = executor.replay_log.to_jsonl().splitlines()
    assert len(lines) >= 3
    events = [json.loads(line)["event"] for line in lines]
    assert events[0] == "run_started"
    assert "step_succeeded" in events
    assert events[-1] == "run_succeeded"


def test_golden_evaluator_computes_pass_rate_and_latency(env):
    executor, _, _, _ = env
    evaluator = GoldenEvaluator(executor)
    cases = [
        GoldenCase(
            case_id="g1-happy",
            description="正常订单查询并保存备注",
            owner="student-a",
            role="student",
            task_id="eval-g1",
            plan=(
                PlanAction("lookup_order", {"order_id": "student-a-10"}),
                PlanAction("create_note", {"step_no": 1, "body": "黄金样例备注"}),
            ),
            expected_state=ExecutionState.SUCCEEDED,
        ),
        GoldenCase(
            case_id="g2-replay",
            description="相同 task_id 与计划触发幂等回放",
            owner="student-a",
            role="student",
            task_id="eval-g1",
            plan=(
                PlanAction("lookup_order", {"order_id": "student-a-10"}),
                PlanAction("create_note", {"step_no": 1, "body": "黄金样例备注"}),
            ),
            expected_state=ExecutionState.SUCCEEDED,
            custom_check=lambda r: r.replayed is True,
        ),
        GoldenCase(
            case_id="g3-rbac-deny",
            description="普通学员越权调用退款必须被拦截",
            owner="student-a",
            role="student",
            task_id="eval-g3",
            plan=(PlanAction("refund_order", {"order_id": "student-a-10", "reason": "timeout"}),),
            expected_exception=ToolPermissionError,
        ),
        GoldenCase(
            case_id="g4-schema-deny",
            description="非法枚举值必须在执行前被拦截",
            owner="admin-1",
            role="admin",
            task_id="eval-g4",
            plan=(PlanAction("refund_order", {"order_id": "student-a-10", "reason": "arbitrary"}),),
            expected_exception=SchemaValidationError,
        ),
    ]

    summary = evaluator.evaluate(cases)
    assert summary["total_cases"] == 4
    assert summary["passed_cases"] == 4
    assert summary["pass_rate"] == 1.0
    assert summary["latency_p50_ms"] >= 0.0
    assert summary["latency_p95_ms"] >= summary["latency_p50_ms"]


@pytest.mark.skipif(
    os.environ.get("MOYUAN_IN_VERIFY") == "1",
    reason="Skip nested verify.py invocation inside verify subprocess to prevent recursion.",
)
def test_verify_script_callable(tmp_path):
    assert callable(verify_mod.run_verification)
    report_path = tmp_path / "report.json"
    report = verify_mod.run_verification(report_path, target=TARGET_NAME)
    assert report_path.is_file()
    loaded = json.loads(report_path.read_text(encoding="utf-8"))
    assert loaded == report
    assert loaded["schema_version"] == "2.0"
    assert loaded["project_slug"] == "controlled-agent"
    assert loaded["target"] == TARGET_NAME

    ws_digest = loaded["workspace_digest"]
    tests_digest = loaded["tests_digest"]
    assert len(ws_digest) == 64 and all(c in "0123456789abcdef" for c in ws_digest)
    assert len(tests_digest) == 64 and all(c in "0123456789abcdef" for c in tests_digest)
    assert ws_digest == verify_mod.compute_workspace_digest(TARGET_DIR)
    assert tests_digest == verify_mod.compute_workspace_digest(PROJECT_ROOT / "tests")

    assert loaded["expected_min_tests"] == 15
    assert loaded["collected_tests"] == loaded["total_tests"]
    assert loaded["collected_tests"] >= loaded["expected_min_tests"]
    assert (
        loaded["passed_tests"] + loaded["failed_tests"] + loaded["error_tests"]
        == loaded["collected_tests"]
    )
    expected_passed = (
        loaded["failed_tests"] == 0
        and loaded["error_tests"] == 0
        and loaded["collected_tests"] >= loaded["expected_min_tests"]
        and loaded["passed_tests"] == loaded["collected_tests"]
    )
    assert loaded["passed"] is expected_passed
    assert sum(r["weight"] for r in loaded["rubric_results"]) == 100
    assert 0.0 <= loaded["score"] <= 100.0
    if loaded["passed"]:
        assert loaded["score"] == 100.0
        assert all(r["passed"] for r in loaded["rubric_results"])
    else:
        assert loaded["score"] < 100.0
    if TARGET_NAME == "reference":
        assert loaded["passed"] is True
        assert loaded["score"] == 100.0


def test_hitl_approval_fingerprint_anti_drift_and_single_use_resume():
    fp_a = compute_call_fingerprint(
        "refund_order",
        {"order_id": "student-a-100", "amount_cents": 50000, "reason": "damaged"},
        "ops-1",
    )
    fp_b = compute_call_fingerprint(
        "refund_order",
        {"reason": "damaged", "amount_cents": 50000, "order_id": "student-a-100"},
        "ops-1",
    )
    fp_diff_actor = compute_call_fingerprint(
        "refund_order",
        {"order_id": "student-a-100", "amount_cents": 50000, "reason": "damaged"},
        "ops-2",
    )
    assert fp_a == fp_b
    assert len(fp_a) == 64
    assert fp_a != fp_diff_actor

    now = [1000.0]
    gate = ApprovalGate(default_ttl_sec=120.0, clock=lambda: now[0])
    mutable_args = {"order_id": "student-a-100", "amount_cents": 50000, "reason": "damaged"}
    ticket = gate.request_approval(
        task_id="task-hitl-1",
        actor_id="ops-1",
        tool_name="refund_order",
        args=mutable_args,
        risk_reason="high_value_refund",
        checkpoint_step=2,
    )
    # Mutating caller dict must not tamper with stored snapshot.
    mutable_args["amount_cents"] = 999999
    assert isinstance(ticket, ApprovalTicket)
    assert ticket.args["amount_cents"] == 50000
    assert ticket.fingerprint == fp_a

    # Self-approval must be rejected.
    with pytest.raises(ApprovalError):
        gate.approve_or_reject(ticket.ticket_id, "ops-1", True, ticket.fingerprint)

    # Drifted fingerprint at sign-off must be rejected.
    with pytest.raises(ApprovalDriftError):
        gate.approve_or_reject(ticket.ticket_id, "finance-lead", True, "0" * 64)

    decision = gate.approve_or_reject(
        ticket.ticket_id,
        approver_id="finance-lead",
        approved=True,
        expected_fingerprint=ticket.fingerprint,
        comment="核对退款凭证通过",
    )
    assert isinstance(decision, ApprovalDecision)
    assert decision.approved is True
    assert gate.get_ticket(ticket.ticket_id).status == ApprovalStatus.APPROVED

    # Re-deciding an already approved ticket must fail as replay.
    with pytest.raises(ApprovalReplayError):
        gate.approve_or_reject(ticket.ticket_id, "finance-lead", False, ticket.fingerprint)

    executed = []

    def _exec_refund(tool_name: str, args: dict) -> dict:
        executed.append((tool_name, args))
        return {"refunded": True, "order_id": args["order_id"], "amount_cents": args["amount_cents"]}

    # Tampered payload at resume must fail with ApprovalDriftError without consuming ticket.
    with pytest.raises(ApprovalDriftError):
        gate.resume_approved_call(
            ticket.ticket_id,
            actor_id="ops-1",
            tool_name="refund_order",
            args={"order_id": "student-a-100", "amount_cents": 999999, "reason": "damaged"},
            executor_fn=_exec_refund,
        )
    assert len(executed) == 0

    # Exact payload executes once and marks ticket CONSUMED.
    res = gate.resume_approved_call(
        ticket.ticket_id,
        actor_id="ops-1",
        tool_name="refund_order",
        args={"order_id": "student-a-100", "amount_cents": 50000, "reason": "damaged"},
        executor_fn=_exec_refund,
    )
    assert res["status"] == ApprovalStatus.CONSUMED.value
    assert res["output"]["refunded"] is True
    assert len(executed) == 1

    # Second resume with same ticket must be blocked as replay.
    with pytest.raises(ApprovalReplayError):
        gate.resume_approved_call(
            ticket.ticket_id,
            actor_id="ops-1",
            tool_name="refund_order",
            args={"order_id": "student-a-100", "amount_cents": 50000, "reason": "damaged"},
            executor_fn=_exec_refund,
        )
    assert len(executed) == 1


def test_hitl_approval_expiration_and_timeout_fallback():
    now = [2000.0]
    fallback_events = []
    gate = ApprovalGate(
        default_ttl_sec=60.0,
        clock=lambda: now[0],
        timeout_fallback=lambda t: {
            "ticket_id": t.ticket_id,
            "action": "escalate_and_cancel",
            "tool_name": t.tool_name,
        },
    )

    t1 = gate.request_approval("task-exp-1", "ops-1", "refund_order", {"order_id": "o-1"})
    now[0] += 61.0
    with pytest.raises(ApprovalExpiredError):
        gate.approve_or_reject(t1.ticket_id, "admin-1", True, t1.fingerprint)
    assert gate.get_ticket(t1.ticket_id).status == ApprovalStatus.EXPIRED

    t2 = gate.request_approval("task-exp-2", "ops-1", "refund_order", {"order_id": "o-2"}, ttl_sec=30.0)
    gate.approve_or_reject(t2.ticket_id, "admin-1", True, t2.fingerprint)
    now[0] += 35.0
    called = []
    with pytest.raises(ApprovalExpiredError):
        gate.resume_approved_call(
            t2.ticket_id,
            "ops-1",
            "refund_order",
            {"order_id": "o-2"},
            lambda tool, args: called.append(tool) or {},
        )
    assert called == []
    assert gate.get_ticket(t2.ticket_id).status == ApprovalStatus.EXPIRED

    t3 = gate.request_approval("task-exp-3", "ops-1", "refund_order", {"order_id": "o-3"}, ttl_sec=10.0)
    now[0] += 15.0
    fallback_events.extend(gate.sweep_expired_tickets())
    assert len(fallback_events) == 1
    assert fallback_events[0]["ticket_id"] == t3.ticket_id
    assert fallback_events[0]["action"] == "escalate_and_cancel"
    assert gate.get_ticket(t3.ticket_id).status == ApprovalStatus.EXPIRED


def test_chaos_fault_injector_determinism_and_budget_sla_guard():
    profile = FaultProfile(
        tool_name="flaky_sync",
        timeout_rate=0.25,
        error_5xx_rate=0.25,
        rate_limit_rate=0.25,
        added_latency_ms=42.5,
        seed=2026,
    )
    inj_a = DeterministicFaultInjector([profile])
    inj_b = DeterministicFaultInjector([profile])

    decisions_a = [inj_a.decide_fault("flaky_sync", f"req-{i}", attempt=1) for i in range(40)]
    decisions_b = [inj_b.decide_fault("flaky_sync", f"req-{i}", attempt=1) for i in range(40)]
    assert decisions_a == decisions_b

    observed_errors = set()
    healthy_latencies = []
    for i in range(40):
        try:
            added = inj_a.inject("flaky_sync", f"req-{i}", attempt=1)
            healthy_latencies.append(added)
        except InjectedTimeoutError:
            observed_errors.add(FaultKind.TIMEOUT)
        except InjectedUpstream5xxError:
            observed_errors.add(FaultKind.UPSTREAM_5XX)
        except InjectedRateLimitError:
            observed_errors.add(FaultKind.RATE_LIMIT)

    assert observed_errors == {FaultKind.TIMEOUT, FaultKind.UPSTREAM_5XX, FaultKind.RATE_LIMIT}
    assert len(healthy_latencies) > 0 and all(x == 42.5 for x in healthy_latencies)
    assert inj_a.summary()["total_probes"] == 40

    guard_cost = BudgetSLAGuard(
        SLABudget(max_cost_usd=0.20, max_total_latency_ms=1000.0, max_retry_amplification=2.0)
    )
    guard_cost.record_call(cost_usd=0.12, latency_ms=120.0, attempts=1)
    with pytest.raises(SLABudgetBreachError) as exc_cost:
        guard_cost.record_call(cost_usd=0.10, latency_ms=100.0, attempts=1)
    assert exc_cost.value.dimension == "cost"
    assert guard_cost.snapshot()["breach_count"] == 1

    guard_amp = BudgetSLAGuard(
        SLABudget(max_cost_usd=1.0, max_total_latency_ms=5000.0, max_retry_amplification=1.5)
    )
    guard_amp.record_call(cost_usd=0.05, latency_ms=80.0, attempts=1)
    with pytest.raises(SLABudgetBreachError) as exc_amp:
        guard_amp.record_call(cost_usd=0.05, latency_ms=80.0, attempts=3)
    assert exc_amp.value.dimension == "retry_amplification"
    assert guard_amp.retry_amplification() == 2.0


def test_canary_rollout_gate_promote_hold_and_rollback():
    promote = evaluate_canary_rollout(
        baseline_err=0.010,
        canary_err=0.012,
        p95_ratio=1.08,
        budget_breaches=0,
    )
    assert isinstance(promote, CanaryDecision)
    assert promote.action == CanaryAction.PROMOTE
    assert promote.to_dict()["action"] == "PROMOTE"

    hold = evaluate_canary_rollout(
        baseline_err=0.010,
        canary_err=0.020,
        p95_ratio=1.22,
        budget_breaches=0,
    )
    assert hold.action == CanaryAction.HOLD
    assert len(hold.reasons) == 2

    rollback_budget = evaluate_canary_rollout(
        baseline_err=0.010,
        canary_err=0.010,
        p95_ratio=1.00,
        budget_breaches=1,
    )
    assert rollback_budget.action == CanaryAction.ROLLBACK
    assert any("budget_breaches" in r for r in rollback_budget.reasons)

    rollback_severe = evaluate_canary_rollout(
        baseline_err=0.010,
        canary_err=0.060,
        p95_ratio=1.55,
        budget_breaches=0,
    )
    assert rollback_severe.action == CanaryAction.ROLLBACK
    assert len(rollback_severe.reasons) >= 3
