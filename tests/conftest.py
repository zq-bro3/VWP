from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from vwp import VWP
from vwp.models import (
    ActionBoundary,
    ActionTrace,
    CheckKind,
    CheckSpec,
    DecisionPoint,
    Edge,
    NodeDef,
    PayoutRule,
    ToolCall,
    VerificationPolicy,
    WorkflowDef,
)

NOW = datetime(2026, 12, 2, 2, 0, tzinfo=UTC)  # 10:00 UTC+8


def make_workflow() -> WorkflowDef:
    return WorkflowDef(
        id="test_wf",
        version="1.0.0",
        name="test workflow",
        nodes=[
            NodeDef(
                id="check",
                name="basic check",
                actor_role="agent-a",
                boundary=ActionBoundary(allowed_tools=["lookup", "write"], max_auto_calls=5),
                policy=VerificationPolicy(
                    checks=[
                        CheckSpec(id="trace_completeness", kind=CheckKind.RULE),
                        CheckSpec(id="tool_within_boundary", kind=CheckKind.RULE),
                    ]
                ),
                payout=PayoutRule(
                    base_amount=Decimal("1.00"),
                    splits={"provider-a": Decimal("0.5"), "provider-b": Decimal("0.5")},
                ),
            ),
            NodeDef(
                id="sign",
                name="needs a signature",
                actor_role="agent-b",
                boundary=ActionBoundary(allowed_tools=["write"], max_auto_amount=Decimal(500)),
                policy=VerificationPolicy(
                    checks=[
                        CheckSpec(id="amount_within_limit", kind=CheckKind.RULE),
                        CheckSpec(
                            id="manager_signoff",
                            kind=CheckKind.HUMAN,
                            params={
                                "role": "manager",
                                "reason": "above authority",
                                "waives": ["amount_within_limit"],
                            },
                        ),
                    ]
                ),
                payout=PayoutRule(base_amount=Decimal("8.00"), splits={"provider-b": Decimal(1)}),
            ),
            NodeDef(
                id="router",
                name="free routing node",
                actor_role="router",
                policy=VerificationPolicy(checks=[CheckSpec(id="trace_completeness", kind=CheckKind.RULE)]),
                payout=PayoutRule(base_amount=Decimal(0)),
            ),
        ],
        edges=[
            Edge(from_node="check", to_node="sign"),
            Edge(from_node="sign", to_node="router"),
        ],
    )


def trace(**overrides: Any) -> ActionTrace:
    base = {
        "actor_id": "agent-1",
        "model_id": "test-model",
        "tool_calls": [ToolCall(tool="lookup", args={"k": "v"})],
        "decisions": [DecisionPoint(label="go", choice="yes")],
        "output_summary": "done",
        "started_at": NOW,
        "ended_at": NOW,
    }
    base.update(overrides)
    return ActionTrace(**base)


@pytest.fixture()
def vwp(tmp_path: Any) -> VWP:
    runtime = VWP(str(tmp_path / "vwp.db"), sources={"ledger": {}, "dnc": set()})
    runtime.register(make_workflow())
    return runtime


@pytest.fixture()
def now() -> datetime:
    return NOW
