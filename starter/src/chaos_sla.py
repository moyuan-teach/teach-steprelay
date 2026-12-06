from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple


class ChaosFaultError(RuntimeError):
    """Base exception raised when DeterministicFaultInjector injects a synthetic fault."""

    def __init__(self, message: str, *, fault_kind: str, tool_name: str) -> None:
        super().__init__(message)
        self.fault_kind = fault_kind
        self.tool_name = tool_name


class InjectedTimeoutError(ChaosFaultError):
    """Synthetic upstream timeout injected during chaos drills."""


class InjectedUpstream5xxError(ChaosFaultError):
    """Synthetic HTTP 5xx upstream failure injected during chaos drills."""


class InjectedRateLimitError(ChaosFaultError):
    """Synthetic HTTP 429 rate-limit rejection injected during chaos drills."""


class SLABudgetBreachError(RuntimeError):
    """Raised when runtime cost, latency, or retry amplification breaches SLABudget."""

    def __init__(self, message: str, *, dimension: str) -> None:
        super().__init__(message)
        self.dimension = dimension


class FaultKind(str, Enum):
    """Fault taxonomy supported by DeterministicFaultInjector."""

    NONE = "none"
    TIMEOUT = "timeout"
    UPSTREAM_5XX = "upstream_5xx"
    RATE_LIMIT = "rate_limit"


class CanaryAction(str, Enum):
    """Explicit rollout gate verdict returned by evaluate_canary_rollout."""

    PROMOTE = "PROMOTE"
    HOLD = "HOLD"
    ROLLBACK = "ROLLBACK"


@dataclass(frozen=True)
class FaultProfile:
    """Declarative chaos fault distribution for a single tool."""

    tool_name: str
    timeout_rate: float = 0.0
    error_5xx_rate: float = 0.0
    rate_limit_rate: float = 0.0
    added_latency_ms: float = 0.0
    seed: int = 42

    def validate(self) -> None:
        if not isinstance(self.tool_name, str) or not self.tool_name.strip():
            raise ValueError("tool_name must be a non-empty string")
        rates = (self.timeout_rate, self.error_5xx_rate, self.rate_limit_rate)
        for rate in rates:
            if not math.isfinite(rate) or not 0.0 <= rate <= 1.0:
                raise ValueError("fault rates must be finite floats in [0.0, 1.0]")
        if sum(rates) > 1.0 + 1e-12:
            raise ValueError("sum of timeout_rate, error_5xx_rate, and rate_limit_rate must be <= 1.0")
        if not math.isfinite(self.added_latency_ms) or self.added_latency_ms < 0.0:
            raise ValueError("added_latency_ms must be a finite float >= 0.0")
        if type(self.seed) is not int:
            raise ValueError("seed must be an int")


@dataclass(frozen=True)
class SLABudget:
    """Hard production SLA ceilings for cost, latency, and retry amplification."""

    max_cost_usd: float = 0.50
    max_total_latency_ms: float = 5000.0
    max_retry_amplification: float = 2.0
    max_single_step_latency_ms: float = 2000.0

    def validate(self) -> None:
        for name, val in (
            ("max_cost_usd", self.max_cost_usd),
            ("max_total_latency_ms", self.max_total_latency_ms),
            ("max_single_step_latency_ms", self.max_single_step_latency_ms),
        ):
            if not math.isfinite(val) or val <= 0.0:
                raise ValueError(f"{name} must be a finite float > 0.0")
        if not math.isfinite(self.max_retry_amplification) or self.max_retry_amplification < 1.0:
            raise ValueError("max_retry_amplification must be a finite float >= 1.0")


@dataclass(frozen=True)
class CanaryDecision:
    """Structured progressive delivery verdict with full audit context."""

    action: CanaryAction
    reasons: Tuple[str, ...]
    baseline_err: float
    canary_err: float
    p95_ratio: float
    budget_breaches: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action.value,
            "reasons": list(self.reasons),
            "baseline_err": round(self.baseline_err, 6),
            "canary_err": round(self.canary_err, 6),
            "p95_ratio": round(self.p95_ratio, 4),
            "budget_breaches": self.budget_breaches,
        }


class DeterministicFaultInjector:
    """Hash-seeded chaos injector producing identical timeout/5xx/rate-limit faults across runs."""

    def __init__(self, profiles: Optional[Sequence[FaultProfile]] = None) -> None:
        self._profiles: Dict[str, FaultProfile] = {}
        self.history: List[Dict[str, Any]] = []
        for profile in profiles or ():
            self.register(profile)

    def register(self, profile: FaultProfile) -> None:
        profile.validate()
        self._profiles[profile.tool_name] = profile

    def decide_fault(self, tool_name: str, request_key: str, attempt: int = 1) -> Tuple[FaultKind, float]:
        # TODO(chapter-8): 用 SHA-256(seed:tool:request_key:attempt) 计算确定性 [0,1) 分位并映射 TIMEOUT/5XX/RATE_LIMIT。
        raise NotImplementedError("Implement DeterministicFaultInjector.decide_fault in Chapter 8")

    def inject(self, tool_name: str, request_key: str, attempt: int = 1) -> float:
        # TODO(chapter-8): 记录混沌探针历史，命中故障时抛出对应 Injected*Error，未命中时返回 added_latency_ms。
        raise NotImplementedError("Implement DeterministicFaultInjector.inject in Chapter 8")

    def summary(self) -> Dict[str, Any]:
        counts: Dict[str, int] = {k.value: 0 for k in FaultKind}
        for item in self.history:
            counts[item["fault_kind"]] = counts.get(item["fault_kind"], 0) + 1
        return {
            "total_probes": len(self.history),
            "counts_by_kind": counts,
        }


class BudgetSLAGuard:
    """Runtime guardrail enforcing cost, latency, and retry amplification caps."""

    def __init__(self, budget: SLABudget) -> None:
        budget.validate()
        self.budget = budget
        self.cost_usd: float = 0.0
        self.total_latency_ms: float = 0.0
        self.primary_calls: int = 0
        self.total_attempts: int = 0
        self.breaches: List[Dict[str, Any]] = []

    def retry_amplification(self) -> float:
        if self.primary_calls == 0:
            return 0.0
        return self.total_attempts / self.primary_calls

    def record_call(self, cost_usd: float, latency_ms: float, attempts: int = 1) -> None:
        # TODO(chapter-8): 累计成本、延迟与重试放大倍数，超限时写入 breaches 并抛出 SLABudgetBreachError。
        raise NotImplementedError("Implement BudgetSLAGuard.record_call in Chapter 8")

    def snapshot(self) -> Dict[str, Any]:
        return {
            "cost_usd": round(self.cost_usd, 6),
            "total_latency_ms": round(self.total_latency_ms, 3),
            "primary_calls": self.primary_calls,
            "total_attempts": self.total_attempts,
            "retry_amplification": round(self.retry_amplification(), 4),
            "breach_count": len(self.breaches),
        }


def evaluate_canary_rollout(
    baseline_err: float,
    canary_err: float,
    p95_ratio: float,
    budget_breaches: int,
    *,
    max_err_delta_promote: float = 0.005,
    max_err_delta_rollback: float = 0.02,
    max_p95_ratio_promote: float = 1.15,
    max_p95_ratio_rollback: float = 1.40,
    max_canary_err_rollback: float = 0.05,
) -> CanaryDecision:
    # TODO(chapter-8): 按 ROLLBACK > HOLD > PROMOTE 优先级评估错误率增量、P95 延迟倍率与 SLA 预算违约。
    raise NotImplementedError("Implement evaluate_canary_rollout in Chapter 8")
