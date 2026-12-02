"""Data model of the protocol.

The centre of gravity is :class:`Receipt`, which binds four things together:

1. ``snapshot``  - what the AI saw when it acted (input snapshot)
2. ``trace``     - what the AI actually did (auditable action fingerprint)
3. ``verification`` - how far that action was confirmed (rule / human / cross-check)
4. ``settlement``   - what gets paid once the receipt is verified

Maturity note: ``Receipt.hash`` covers the *content* columns (snapshot, trace,
payout spec, chain position). Status transitions and verification rounds are
appended to separate tables, so a receipt's content fingerprint never changes
while its lifecycle stays fully auditable.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "ActionBoundary",
    "ActionTrace",
    "CheckKind",
    "CheckResult",
    "CheckSpec",
    "CheckStatus",
    "Confirmation",
    "Decision",
    "DecisionPoint",
    "Edge",
    "EvidenceRef",
    "InputSnapshot",
    "NodeDef",
    "PayoutRule",
    "Receipt",
    "ReceiptStatus",
    "SettlementCondition",
    "SettlementStatus",
    "ToolCall",
    "VerificationAnchor",
    "VerificationPolicy",
    "Violation",
    "WorkflowDef",
    "new_id",
    "utcnow",
]


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Model(BaseModel):
    model_config = ConfigDict(
        extra="ignore",
        populate_by_name=True,
        protected_namespaces=(),
        ser_json_timedelta="iso8601",
    )


# --------------------------------------------------------------------------- #
# enums
# --------------------------------------------------------------------------- #
class CheckKind(str, Enum):
    RULE = "rule"
    HUMAN = "human"
    CROSSCHECK = "crosscheck"


class CheckStatus(str, Enum):
    PASSED = "passed"
    FAILED = "failed"
    PENDING = "pending"
    SKIPPED = "skipped"


class Decision(str, Enum):
    VERIFIED = "verified"
    REJECTED = "rejected"
    PENDING_HUMAN = "pending_human"
    INCONCLUSIVE = "inconclusive"


class ReceiptStatus(str, Enum):
    VERIFIED = "verified"
    REJECTED = "rejected"
    PENDING_HUMAN = "pending_human"
    SETTLED = "settled"
    VOIDED = "voided"


class SettlementStatus(str, Enum):
    NOT_APPLICABLE = "not_applicable"
    WITHHELD = "withheld"
    ELIGIBLE = "eligible"
    PAID = "paid"


# --------------------------------------------------------------------------- #
# layer 1 - workflow adapter
# --------------------------------------------------------------------------- #
class ActionBoundary(Model):
    """The AI's legal room to move inside one node.

    Parsed defensively: an empty ``allowed_tools`` list means "no tool
    whitelist configured", not "no tools allowed".
    """

    allowed_tools: list[str] = Field(default_factory=list)
    forbidden_actions: list[str] = Field(default_factory=list)
    max_auto_amount: Decimal | None = None
    max_auto_calls: int | None = None
    require_human_when: list[str] = Field(
        default_factory=list,
        description="Decision labels that force a human confirmation regardless of policy.",
    )


class CheckSpec(Model):
    """One verification step attached to a node."""

    id: str
    kind: CheckKind
    blocking: bool = True
    weight: Decimal = Decimal(1)
    description: str = ""
    params: dict[str, Any] = Field(default_factory=dict)


class VerificationPolicy(Model):
    checks: list[CheckSpec] = Field(default_factory=list)
    min_score: Decimal = Decimal(1)
    """Weighted pass ratio required to reach ``verified`` when nothing blocks."""

    @model_validator(mode="after")
    def _unique_checks(self) -> VerificationPolicy:
        seen: set[str] = set()
        for check in self.checks:
            if check.id in seen:
                raise ValueError(f"duplicate check id {check.id!r}")
            seen.add(check.id)
        return self


class PayoutRule(Model):
    """Who gets paid, and how a single node fee is split between providers."""

    base_amount: Decimal = Decimal(0)
    currency: str = "CNY"
    splits: dict[str, Decimal] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _splits_sum_to_one(self) -> PayoutRule:
        if not self.splits:
            return self
        total = sum(self.splits.values(), Decimal(0))
        if abs(total - Decimal(1)) > Decimal("0.0001"):
            raise ValueError(f"payout splits must sum to 1, got {total}")
        if any(v < 0 for v in self.splits.values()):
            raise ValueError("payout splits must be non-negative")
        return self


class NodeDef(Model):
    id: str
    name: str
    description: str = ""
    actor_role: str = "ai_provider"
    boundary: ActionBoundary = Field(default_factory=ActionBoundary)
    policy: VerificationPolicy = Field(default_factory=VerificationPolicy)
    payout: PayoutRule = Field(default_factory=PayoutRule)
    timeout_hours: int = 24
    tags: list[str] = Field(default_factory=list)


class Edge(Model):
    from_node: str
    to_node: str
    label: str = ""


class WorkflowDef(Model):
    id: str
    version: str = "0.1.0"
    name: str = ""
    description: str = ""
    nodes: list[NodeDef] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    # -- helpers ----------------------------------------------------------- #
    def node(self, node_id: str) -> NodeDef:
        for n in self.nodes:
            if n.id == node_id:
                return n
        raise KeyError(f"node {node_id!r} not defined in workflow {self.id!r}")

    def node_ids(self) -> list[str]:
        return [n.id for n in self.nodes]

    def outgoing(self, node_id: str) -> list[str]:
        return [e.to_node for e in self.edges if e.from_node == node_id]

    def topological_order(self) -> list[str]:
        indegree = {n.id: 0 for n in self.nodes}
        for e in self.edges:
            if e.to_node in indegree:
                indegree[e.to_node] += 1
        queue = [nid for nid, deg in indegree.items() if deg == 0]
        order: list[str] = []
        while queue:
            current = queue.pop(0)
            order.append(current)
            for nxt in self.outgoing(current):
                indegree[nxt] -= 1
                if indegree[nxt] == 0:
                    queue.append(nxt)
        return order


# --------------------------------------------------------------------------- #
# receipt primitives
# --------------------------------------------------------------------------- #
class EvidenceRef(Model):
    """A pointer to an external fact the AI relied on, plus its content hash."""

    kind: str
    ref: str
    value_hash: str | None = None
    note: str = ""


class InputSnapshot(Model):
    workflow_id: str = ""
    node_id: str = ""
    subject: str | None = None
    captured_at: datetime = Field(default_factory=utcnow)
    data: dict[str, Any] = Field(default_factory=dict)
    refs: list[EvidenceRef] = Field(default_factory=list)
    prev_receipt_hash: str | None = None


class ToolCall(Model):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    status: str = "ok"
    started_at: datetime | None = None
    ended_at: datetime | None = None
    latency_ms: int | None = None


class DecisionPoint(Model):
    label: str
    choice: str
    rationale_hash: str | None = None
    at: datetime | None = None


class ActionTrace(Model):
    """Auditable action fingerprint - deliberately not a chain of thought."""

    actor_id: str = ""
    model_id: str = ""
    agent_version: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    decisions: list[DecisionPoint] = Field(default_factory=list)
    output_summary: str = ""
    output_hash: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None

    @property
    def tools_used(self) -> list[str]:
        return [c.tool for c in self.tool_calls]


class CheckResult(Model):
    check_id: str
    kind: CheckKind
    status: CheckStatus
    weight: Decimal = Decimal(1)
    blocking: bool = True
    detail: str = ""
    evidence: list[EvidenceRef] = Field(default_factory=list)
    verifier: str = "system"
    checked_at: datetime = Field(default_factory=utcnow)
    confirmation_id: str | None = None


class VerificationAnchor(Model):
    """Result of one verification round."""

    round: int = 1
    decision: Decision = Decision.INCONCLUSIVE
    score: Decimal = Decimal(0)
    results: list[CheckResult] = Field(default_factory=list)
    blocking_failures: list[str] = Field(default_factory=list)
    pending_confirmations: list[str] = Field(default_factory=list)
    verified_at: datetime = Field(default_factory=utcnow)


class Confirmation(Model):
    id: str = Field(default_factory=lambda: new_id("cfm"))
    receipt_id: str = ""
    check_id: str = ""
    kind: CheckKind = CheckKind.HUMAN
    status: str = "pending"  # pending | approved | rejected | expired
    reason: str = ""
    assigned_role: str = "reviewer"
    sla_hours: int = 24
    created_at: datetime = Field(default_factory=utcnow)
    resolved_at: datetime | None = None
    resolved_by: str | None = None
    note: str = ""

    def is_expired(self, now: datetime | None = None) -> bool:
        if self.status != "pending":
            return False
        now = now or utcnow()
        return now > self.created_at + timedelta(hours=self.sla_hours)


class SettlementCondition(Model):
    spec: PayoutRule = Field(default_factory=PayoutRule)
    status: SettlementStatus = SettlementStatus.NOT_APPLICABLE
    amounts: dict[str, Decimal] = Field(default_factory=dict)
    batch_id: str | None = None
    paid_at: datetime | None = None
    anchor_ref: str | None = None


class Receipt(Model):
    id: str = ""
    workflow_id: str = ""
    node_id: str = ""
    seq: int = 0
    subject: str | None = None
    status: ReceiptStatus = ReceiptStatus.PENDING_HUMAN
    snapshot: InputSnapshot = Field(default_factory=InputSnapshot)
    trace: ActionTrace = Field(default_factory=ActionTrace)
    settlement: SettlementCondition = Field(default_factory=SettlementCondition)
    verification: VerificationAnchor | None = None
    confirmations: list[Confirmation] = Field(default_factory=list)
    prev_hash: str | None = None
    hash: str = ""
    created_at: datetime = Field(default_factory=utcnow)

    def is_settleable(self) -> bool:
        return (
            self.status == ReceiptStatus.VERIFIED
            and self.settlement.status == SettlementStatus.ELIGIBLE
            and any(v > 0 for v in self.settlement.amounts.values())
        )


class Violation(Model):
    """A boundary breach found before verification even starts."""

    code: str
    detail: str
    blocking: bool = True
