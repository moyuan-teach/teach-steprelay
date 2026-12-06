from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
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

    def _deterministic_roll(self, profile: FaultProfile, request_key: str, attempt: int) -> float:
        material = f"{profile.seed}:{profile.tool_name}:{request_key}:{attempt}".encode("utf-8")
        digest = hashlib.sha256(material).digest()
        return int.from_bytes(digest[:8], "big") / float(1 << 64)

    def decide_fault(self, tool_name: str, request_key: str, attempt: int = 1) -> Tuple[FaultKind, float]:
        if type(attempt) is not int or attempt < 1:
            raise ValueError("attempt must be an integer >= 1")
        profile = self._profiles.get(tool_name)
        if profile is None:
            return FaultKind.NONE, 0.0

        roll = self._deterministic_roll(profile, request_key, attempt)
        t_cut = profile.timeout_rate
        e_cut = t_cut + profile.error_5xx_rate
        r_cut = e_cut + profile.rate_limit_rate

        if roll < t_cut:
            return FaultKind.TIMEOUT, profile.added_latency_ms
        if roll < e_cut:
            return FaultKind.UPSTREAM_5XX, profile.added_latency_ms
        if roll < r_cut:
            return FaultKind.RATE_LIMIT, profile.added_latency_ms
        return FaultKind.NONE, profile.added_latency_ms

    def inject(self, tool_name: str, request_key: str, attempt: int = 1) -> float:
        """Evaluate and inject a deterministic fault, returning added_latency_ms if healthy."""
        kind, added_latency_ms = self.decide_fault(tool_name, request_key, attempt=attempt)
        self.history.append(
            {
                "tool_name": tool_name,
                "request_key": request_key,
                "attempt": attempt,
                "fault_kind": kind.value,
                "added_latency_ms": round(added_latency_ms, 3),
            }
        )
        if kind == FaultKind.TIMEOUT:
            raise InjectedTimeoutError(
                f"chaos timeout on {tool_name} (key={request_key}, attempt={attempt})",
                fault_kind=kind.value,
                tool_name=tool_name,
            )
        if kind == FaultKind.UPSTREAM_5XX:
            raise InjectedUpstream5xxError(
                f"chaos 503 upstream error on {tool_name} (key={request_key}, attempt={attempt})",
                fault_kind=kind.value,
                tool_name=tool_name,
            )
        if kind == FaultKind.RATE_LIMIT:
            raise InjectedRateLimitError(
                f"chaos 429 rate limit on {tool_name} (key={request_key}, attempt={attempt})",
                fault_kind=kind.value,
                tool_name=tool_name,
            )
        return added_latency_ms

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
        if not math.isfinite(cost_usd) or cost_usd < 0.0:
            raise ValueError("cost_usd must be a finite float >= 0.0")
        if not math.isfinite(latency_ms) or latency_ms < 0.0:
            raise ValueError("latency_ms must be a finite float >= 0.0")
        if type(attempts) is not int or attempts < 1:
            raise ValueError("attempts must be an integer >= 1")

        self.cost_usd += cost_usd
        self.total_latency_ms += latency_ms
        self.primary_calls += 1
        self.total_attempts += attempts

        if latency_ms > self.budget.max_single_step_latency_ms:
            self._record_and_raise(
                "single_step_latency",
                f"single step latency {latency_ms:.2f}ms > cap {self.budget.max_single_step_latency_ms:.2f}ms",
            )
        if self.cost_usd > self.budget.max_cost_usd:
            self._record_and_raise(
                "cost",
                f"cumulative cost ${self.cost_usd:.4f} > cap ${self.budget.max_cost_usd:.4f}",
            )
        if self.total_latency_ms > self.budget.max_total_latency_ms:
            self._record_and_raise(
                "latency",
                f"cumulative latency {self.total_latency_ms:.2f}ms > cap {self.budget.max_total_latency_ms:.2f}ms",
            )
        amp = self.retry_amplification()
        if amp > self.budget.max_retry_amplification:
            self._record_and_raise(
                "retry_amplification",
                f"retry amplification {amp:.2f}x > cap {self.budget.max_retry_amplification:.2f}x",
            )

    def _record_and_raise(self, dimension: str, message: str) -> None:
        self.breaches.append(
            {
                "dimension": dimension,
                "message": message,
                "cost_usd": round(self.cost_usd, 6),
                "total_latency_ms": round(self.total_latency_ms, 3),
                "retry_amplification": round(self.retry_amplification(), 4),
            }
        )
        raise SLABudgetBreachError(message, dimension=dimension)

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
    """Evaluate canary telemetry against SLA guardrails and emit PROMOTE, HOLD, or ROLLBACK."""
    for name, val in (("baseline_err", baseline_err), ("canary_err", canary_err)):
        if not math.isfinite(val) or not 0.0 <= val <= 1.0:
            raise ValueError(f"{name} must be a finite float in [0.0, 1.0]")
    if not math.isfinite(p95_ratio) or p95_ratio <= 0.0:
        raise ValueError("p95_ratio must be a finite float > 0.0")
    if type(budget_breaches) is not int or budget_breaches < 0:
        raise ValueError("budget_breaches must be an integer >= 0")

    err_delta = canary_err - baseline_err
    rollback_reasons: List[str] = []
    hold_reasons: List[str] = []

    if budget_breaches > 0:
        rollback_reasons.append(f"budget_breaches={budget_breaches} > 0")
    if canary_err >= max_canary_err_rollback:
        rollback_reasons.append(
            f"canary_err={canary_err:.4f} >= hard ceiling {max_canary_err_rollback:.4f}"
        )
    if err_delta >= max_err_delta_rollback:
        rollback_reasons.append(
            f"err_delta={err_delta:.4f} >= rollback threshold {max_err_delta_rollback:.4f}"
        )
    if p95_ratio >= max_p95_ratio_rollback:
        rollback_reasons.append(
            f"p95_ratio={p95_ratio:.3f} >= rollback threshold {max_p95_ratio_rollback:.3f}"
        )

    if rollback_reasons:
        return CanaryDecision(
            action=CanaryAction.ROLLBACK,
            reasons=tuple(rollback_reasons),
            baseline_err=baseline_err,
            canary_err=canary_err,
            p95_ratio=p95_ratio,
            budget_breaches=budget_breaches,
        )

    if err_delta > max_err_delta_promote:
        hold_reasons.append(
            f"err_delta={err_delta:.4f} in caution band ({max_err_delta_promote:.4f}, {max_err_delta_rollback:.4f})"
        )
    if p95_ratio > max_p95_ratio_promote:
        hold_reasons.append(
            f"p95_ratio={p95_ratio:.3f} in caution band ({max_p95_ratio_promote:.3f}, {max_p95_ratio_rollback:.3f})"
        )

    if hold_reasons:
        return CanaryDecision(
            action=CanaryAction.HOLD,
            reasons=tuple(hold_reasons),
            baseline_err=baseline_err,
            canary_err=canary_err,
            p95_ratio=p95_ratio,
            budget_breaches=budget_breaches,
        )

    return CanaryDecision(
        action=CanaryAction.PROMOTE,
        reasons=("all canary error, P95 latency, and SLA budget guardrails passed",),
        baseline_err=baseline_err,
        canary_err=canary_err,
        p95_ratio=p95_ratio,
        budget_breaches=budget_breaches,
    )
