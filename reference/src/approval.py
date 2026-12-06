from __future__ import annotations

import copy
from dataclasses import dataclass, replace
from enum import Enum
import hashlib
import hmac
import json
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
    """Compute a canonical SHA-256 fingerprint binding tool_name, args, and actor_id."""
    if not isinstance(tool_name, str) or not tool_name.strip():
        raise ValueError("tool_name must be a non-empty string")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor_id must be a non-empty string")
    if not isinstance(args, Mapping):
        raise ValueError("args must be a mapping")

    payload = {
        "actor_id": actor_id.strip(),
        "tool_name": tool_name.strip(),
        "args": dict(args),
    }
    normalized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    if len(normalized) > 32000:
        raise ValueError("serialized call payload exceeds 32000 characters")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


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
        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("task_id must be a non-empty string")
        effective_ttl = self.default_ttl_sec if ttl_sec is None else float(ttl_sec)
        if effective_ttl <= 0:
            raise ValueError("ttl_sec must be > 0")

        frozen_args = copy.deepcopy(dict(args))
        fingerprint = compute_call_fingerprint(tool_name, frozen_args, actor_id)
        now = float(self._clock())
        self._seq += 1
        ticket_id = f"apr-{self._seq:06d}-{fingerprint[:10]}"
        ticket = ApprovalTicket(
            ticket_id=ticket_id,
            task_id=task_id.strip(),
            actor_id=actor_id.strip(),
            tool_name=tool_name.strip(),
            args=frozen_args,
            fingerprint=fingerprint,
            created_at=now,
            expires_at=now + effective_ttl,
            status=ApprovalStatus.PENDING,
            risk_reason=risk_reason,
            checkpoint_step=checkpoint_step,
        )
        self._tickets[ticket_id] = ticket
        return ticket

    def approve_or_reject(
        self,
        ticket_id: str,
        approver_id: str,
        approved: bool,
        expected_fingerprint: str,
        comment: str = "",
    ) -> ApprovalDecision:
        if not isinstance(approver_id, str) or not approver_id.strip():
            raise ValueError("approver_id must be a non-empty string")
        if type(approved) is not bool:
            raise ValueError("approved must be a bool")

        ticket = self.get_ticket(ticket_id)
        if not self.allow_self_approval and approver_id.strip() == ticket.actor_id:
            raise ApprovalError("self-approval is forbidden: approver_id must differ from actor_id")

        if ticket.status == ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(f"approval ticket already expired: {ticket_id}")
        if ticket.status != ApprovalStatus.PENDING:
            raise ApprovalReplayError(
                f"approval ticket cannot be decided in state '{ticket.status.value}': {ticket_id}"
            )

        now = float(self._clock())
        if now > ticket.expires_at:
            self._tickets[ticket_id] = replace(ticket, status=ApprovalStatus.EXPIRED)
            raise ApprovalExpiredError(
                f"approval ticket expired at {ticket.expires_at:.3f} (now={now:.3f}): {ticket_id}"
            )

        live_fingerprint = compute_call_fingerprint(ticket.tool_name, ticket.args, ticket.actor_id)
        if not hmac.compare_digest(ticket.fingerprint, live_fingerprint) or not hmac.compare_digest(
            ticket.fingerprint, expected_fingerprint
        ):
            raise ApprovalDriftError(
                f"fingerprint mismatch during decision for ticket {ticket_id}"
            )

        next_status = ApprovalStatus.APPROVED if approved else ApprovalStatus.REJECTED
        self._tickets[ticket_id] = replace(ticket, status=next_status)
        decision = ApprovalDecision(
            ticket_id=ticket_id,
            approver_id=approver_id.strip(),
            approved=approved,
            decided_at=now,
            expected_fingerprint=expected_fingerprint,
            comment=comment,
        )
        self._decisions[ticket_id] = decision
        return decision

    def resume_approved_call(
        self,
        ticket_id: str,
        actor_id: str,
        tool_name: str,
        args: Mapping[str, Any],
        executor_fn: Callable[[str, Dict[str, Any]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        ticket = self.get_ticket(ticket_id)
        if ticket.status == ApprovalStatus.CONSUMED:
            raise ApprovalReplayError(f"approval ticket already consumed: {ticket_id}")
        if ticket.status == ApprovalStatus.EXPIRED:
            raise ApprovalExpiredError(f"approval ticket has expired: {ticket_id}")
        if ticket.status != ApprovalStatus.APPROVED:
            raise ApprovalReplayError(
                f"approval ticket is not approved (status={ticket.status.value}): {ticket_id}"
            )

        now = float(self._clock())
        if now > ticket.expires_at:
            self._tickets[ticket_id] = replace(ticket, status=ApprovalStatus.EXPIRED)
            raise ApprovalExpiredError(
                f"approved ticket expired before resume (now={now:.3f} > {ticket.expires_at:.3f}): {ticket_id}"
            )

        resumed_fp = compute_call_fingerprint(tool_name, args, actor_id)
        if not hmac.compare_digest(ticket.fingerprint, resumed_fp):
            raise ApprovalDriftError(
                f"call payload drifted from approved fingerprint for ticket {ticket_id}"
            )

        # Mark single-use ticket as CONSUMED prior to invoking external side-effects to prevent replay.
        self._tickets[ticket_id] = replace(ticket, status=ApprovalStatus.CONSUMED)
        output = executor_fn(ticket.tool_name, copy.deepcopy(ticket.args))
        return {
            "ticket_id": ticket_id,
            "task_id": ticket.task_id,
            "status": ApprovalStatus.CONSUMED.value,
            "fingerprint": ticket.fingerprint,
            "output": output,
        }

    def sweep_expired_tickets(self) -> List[Dict[str, Any]]:
        """Expire overdue pending/approved tickets and invoke deterministic timeout fallbacks."""
        now = float(self._clock())
        fallbacks: List[Dict[str, Any]] = []
        for tid, ticket in list(self._tickets.items()):
            if ticket.status in (ApprovalStatus.PENDING, ApprovalStatus.APPROVED) and now > ticket.expires_at:
                expired = replace(ticket, status=ApprovalStatus.EXPIRED)
                self._tickets[tid] = expired
                if self._timeout_fallback is not None:
                    fb = self._timeout_fallback(expired)
                else:
                    fb = {
                        "ticket_id": expired.ticket_id,
                        "task_id": expired.task_id,
                        "tool_name": expired.tool_name,
                        "action": "auto_cancelled_on_timeout",
                        "expired_at": round(expired.expires_at, 3),
                    }
                fallbacks.append(fb)
        return fallbacks
