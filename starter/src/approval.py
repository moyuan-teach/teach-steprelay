from __future__ import annotations

import copy
from dataclasses import dataclass
from enum import Enum
import time
from typing import Any, Callable, Dict, List, Mapping, Optional


class ApprovalError(RuntimeError):
    """Base exception for high-risk HITL approval lifecycle violations."""


class ApprovalNotFoundError(ApprovalError):
    """Raised when an approval ticket ID does not exist in the gate."""


class ApprovalDriftError(ApprovalError):
    """Raised when the call payload or actor drifts from the signed SHA-256 fingerprint."""


class ApprovalExpiredError(ApprovalError):
    """Raised when an approval ticket is acted upon or resumed past its TTL deadline."""


class ApprovalReplayError(ApprovalError):
    """Raised when a ticket is re-decided, already consumed, rejected, or not yet approved."""


class ApprovalStatus(str, Enum):
    """Explicit lifecycle states for a single-use human-in-the-loop approval ticket."""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


@dataclass(frozen=True)
class ApprovalTicket:
    """Immutable snapshot of a suspended high-risk tool call awaiting human sign-off."""

    ticket_id: str
    task_id: str
    actor_id: str
    tool_name: str
    args: Dict[str, Any]
    fingerprint: str
    created_at: float
    expires_at: float
    status: ApprovalStatus = ApprovalStatus.PENDING
    risk_reason: str = ""
    checkpoint_step: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "task_id": self.task_id,
            "actor_id": self.actor_id,
            "tool_name": self.tool_name,
            "args": copy.deepcopy(self.args),
            "fingerprint": self.fingerprint,
            "created_at": round(self.created_at, 3),
            "expires_at": round(self.expires_at, 3),
            "status": self.status.value,
            "risk_reason": self.risk_reason,
            "checkpoint_step": self.checkpoint_step,
        }


@dataclass(frozen=True)
class ApprovalDecision:
    """Immutable audit record capturing a reviewer's approval or rejection."""

    ticket_id: str
    approver_id: str
    approved: bool
    decided_at: float
    expected_fingerprint: str
    comment: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "approver_id": self.approver_id,
            "approved": self.approved,
            "decided_at": round(self.decided_at, 3),
            "expected_fingerprint": self.expected_fingerprint,
            "comment": self.comment,
        }


def compute_call_fingerprint(tool_name: str, args: Mapping[str, Any], actor_id: str) -> str:
    # TODO(chapter-7): 校验 tool_name/actor_id/args，规范化 JSON（sort_keys=True, allow_nan=False）并计算 SHA-256。
    raise NotImplementedError("Implement compute_call_fingerprint in Chapter 7")


class ApprovalGate:
    """State manager for HITL suspension, anti-drift sign-off, single-use resume, and timeout fallback."""

    def __init__(
        self,
        default_ttl_sec: float = 300.0,
        clock: Optional[Callable[[], float]] = None,
        timeout_fallback: Optional[Callable[[ApprovalTicket], Dict[str, Any]]] = None,
        allow_self_approval: bool = False,
    ) -> None:
        if default_ttl_sec <= 0:
            raise ValueError("default_ttl_sec must be > 0")
        self.default_ttl_sec = float(default_ttl_sec)
        self._clock = clock or time.time
        self._timeout_fallback = timeout_fallback
        self.allow_self_approval = allow_self_approval
        self._tickets: Dict[str, ApprovalTicket] = {}
        self._decisions: Dict[str, ApprovalDecision] = {}
        self._seq: int = 0

    def get_ticket(self, ticket_id: str) -> ApprovalTicket:
        if ticket_id not in self._tickets:
            raise ApprovalNotFoundError(f"approval ticket not found: {ticket_id}")
        return self._tickets[ticket_id]

    def get_decision(self, ticket_id: str) -> Optional[ApprovalDecision]:
        return self._decisions.get(ticket_id)

    def request_approval(
        self,
        task_id: str,
        actor_id: str,
        tool_name: str,
        args: Mapping[str, Any],
        ttl_sec: Optional[float] = None,
        risk_reason: str = "",
        checkpoint_step: int = 0,
    ) -> ApprovalTicket:
        # TODO(chapter-7): 深拷贝 args，计算防漂移 SHA-256 指纹，生成带 TTL 截止时间的 PENDING 工单。
        raise NotImplementedError("Implement ApprovalGate.request_approval in Chapter 7")

    def approve_or_reject(
        self,
        ticket_id: str,
        approver_id: str,
        approved: bool,
        expected_fingerprint: str,
        comment: str = "",
    ) -> ApprovalDecision:
        # TODO(chapter-7): 拦截自批/重复审批/过期工单/指纹漂移，并记录 APPROVED 或 REJECTED 决策。
        raise NotImplementedError("Implement ApprovalGate.approve_or_reject in Chapter 7")

    def resume_approved_call(
        self,
        ticket_id: str,
        actor_id: str,
        tool_name: str,
        args: Mapping[str, Any],
        executor_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        # TODO(chapter-7): 校验已批准且未过期未消费、防漂移指纹一致后，先置 CONSUMED 再执行外部写工具。
        raise NotImplementedError("Implement ApprovalGate.resume_approved_call in Chapter 7")

    def sweep_expired_tickets(self) -> List[Dict[str, Any]]:
        # TODO(chapter-7): 扫描超时 PENDING/APPROVED 工单转为 EXPIRED 并执行超时安全兜底回调。
        raise NotImplementedError("Implement ApprovalGate.sweep_expired_tickets in Chapter 7")
