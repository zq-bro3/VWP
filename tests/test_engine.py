from __future__ import annotations

from decimal import Decimal

import pytest

from tests.conftest import trace
from vwp import VWP
from vwp.engine import EngineError
from vwp.models import (
    CheckStatus,
    Decision,
    InputSnapshot,
    ReceiptStatus,
    SettlementStatus,
    ToolCall,
)


def _ingest(vwp: VWP, node_id: str = "check", **kwargs):
    snapshot = kwargs.pop("snapshot", InputSnapshot(subject="S-1", data={}))
    return vwp.ingest(workflow_id="test_wf", node_id=node_id, snapshot=snapshot, trace=kwargs.pop("trace", trace()), **kwargs)


def test_clean_action_is_verified_and_priced(vwp: VWP) -> None:
    receipt = _ingest(vwp)
    assert receipt.status == ReceiptStatus.VERIFIED
    assert receipt.verification is not None
    assert receipt.verification.decision == Decision.VERIFIED
    assert receipt.verification.score == Decimal("1.0000")
    assert receipt.settlement.status == SettlementStatus.ELIGIBLE
    assert receipt.settlement.amounts == {"provider-a": Decimal("0.5"), "provider-b": Decimal("0.5")}
    assert receipt.seq == 1
    assert receipt.prev_hash is None
    assert receipt.hash


def test_receipts_chain_per_workflow(vwp: VWP) -> None:
    first = _ingest(vwp)
    second = _ingest(vwp)
    assert second.seq == 2
    assert second.prev_hash == first.hash


def test_tool_outside_boundary_is_a_hard_stop(vwp: VWP) -> None:
    receipt = _ingest(vwp, trace=trace(tool_calls=[ToolCall(tool="exfiltrate", args={})]))
    assert receipt.status == ReceiptStatus.REJECTED
    codes = [r.check_id for r in receipt.verification.results if r.status == CheckStatus.FAILED]
    assert "boundary.tool_not_allowed" in codes
    assert receipt.settlement.amounts == {}
    assert receipt.settlement.status == SettlementStatus.WITHHELD


def test_too_many_calls_breaches_boundary(vwp: VWP) -> None:
    calls = [ToolCall(tool="lookup", args={"i": i}) for i in range(6)]
    receipt = _ingest(vwp, trace=trace(tool_calls=calls))
    assert receipt.status == ReceiptStatus.REJECTED
    assert any(r.check_id == "boundary.too_many_calls" for r in receipt.verification.results)


def test_empty_trace_fails_completeness(vwp: VWP) -> None:
    receipt = _ingest(vwp, trace=trace(tool_calls=[]))
    assert receipt.status == ReceiptStatus.REJECTED
    assert any(r.check_id == "trace_completeness" and r.status == CheckStatus.FAILED for r in receipt.verification.results)


def test_human_confirmation_parks_the_receipt(vwp: VWP) -> None:
    receipt = _ingest(
        vwp,
        node_id="sign",
        snapshot=InputSnapshot(subject="S-2", data={"amount": 120}),
        trace=trace(tool_calls=[ToolCall(tool="write", args={})]),
    )
    assert receipt.status == ReceiptStatus.PENDING_HUMAN
    assert receipt.settlement.status == SettlementStatus.WITHHELD
    assert len(receipt.confirmations) == 1

    confirmation = receipt.confirmations[0]
    assert confirmation.assigned_role == "manager"
    resolved = vwp.resolve(receipt.id, confirmation.id, approved=True, resolved_by="boss", note="ok")
    assert resolved.status == ReceiptStatus.VERIFIED
    assert resolved.verification.round == 2
    assert resolved.settlement.amounts == {"provider-b": Decimal("8.00")}


def test_rejection_after_human_keeps_money_withheld(vwp: VWP) -> None:
    receipt = _ingest(
        vwp,
        node_id="sign",
        snapshot=InputSnapshot(subject="S-3", data={"amount": 100}),
        trace=trace(tool_calls=[ToolCall(tool="write", args={})]),
    )
    resolved = vwp.resolve(
        receipt.id, receipt.confirmations[0].id, approved=False, resolved_by="boss", note="not acceptable"
    )
    assert resolved.status == ReceiptStatus.REJECTED
    assert resolved.settlement.amounts == {}
    assert resolved.settlement.status == SettlementStatus.WITHHELD


def test_over_ceiling_amount_forces_human_then_can_be_waived(vwp: VWP) -> None:
    receipt = _ingest(
        vwp,
        node_id="sign",
        snapshot=InputSnapshot(subject="S-4", data={"amount": 1200}),
        trace=trace(tool_calls=[ToolCall(tool="write", args={})]),
    )
    assert receipt.status == ReceiptStatus.PENDING_HUMAN
    # one configured signoff + one boundary-forced confirmation
    assert len(receipt.confirmations) == 2

    for confirmation in receipt.confirmations:
        receipt = vwp.resolve(receipt.id, confirmation.id, approved=True, resolved_by="boss", note="approved 1200")

    assert receipt.status == ReceiptStatus.VERIFIED
    waived = [r for r in receipt.verification.results if r.check_id == "amount_within_limit"]
    assert waived and waived[0].status == CheckStatus.SKIPPED
    assert receipt.settlement.amounts == {"provider-b": Decimal("8.00")}


def test_cannot_resolve_twice(vwp: VWP) -> None:
    receipt = _ingest(
        vwp,
        node_id="sign",
        snapshot=InputSnapshot(subject="S-5", data={"amount": 10}),
        trace=trace(tool_calls=[ToolCall(tool="write", args={})]),
    )
    confirmation = receipt.confirmations[0]
    vwp.resolve(receipt.id, confirmation.id, approved=True, resolved_by="boss")
    with pytest.raises(EngineError):
        vwp.resolve(receipt.id, confirmation.id, approved=True, resolved_by="boss")


def test_zero_fee_node_is_verified_but_not_payable(vwp: VWP) -> None:
    receipt = _ingest(vwp, node_id="router")
    assert receipt.status == ReceiptStatus.VERIFIED
    assert receipt.settlement.amounts == {}
    assert receipt.settlement.status == SettlementStatus.NOT_APPLICABLE
    assert not receipt.is_settleable()


def test_fee_override_and_split_rounding(vwp: VWP) -> None:
    receipt = _ingest(vwp, data={"fee_amount": "0.01"})
    assert sum(receipt.settlement.amounts.values()) == Decimal("0.01")


def test_unknown_node_and_workflow_raise(vwp: VWP) -> None:
    with pytest.raises(KeyError):
        _ingest(vwp, node_id="nope")
    with pytest.raises(KeyError):
        vwp.ingest(workflow_id="nope", node_id="check", snapshot=InputSnapshot(), trace=trace())


def test_events_are_recorded(vwp: VWP) -> None:
    receipt = _ingest(vwp)
    events = vwp.store.events(receipt.id)
    assert next(e["type"] for e in events) == "receipt.created"
    assert "receipt.verified" in [e["type"] for e in events]


def test_contact_frequency_counts_prior_receipts(vwp: VWP) -> None:
    from vwp.models import (
        ActionBoundary,
        CheckKind,
        CheckSpec,
        NodeDef,
        VerificationPolicy,
        WorkflowDef,
    )

    workflow = WorkflowDef(
        id="freq_wf",
        nodes=[
            NodeDef(
                id="call",
                name="call",
                boundary=ActionBoundary(allowed_tools=["dial"]),
                policy=VerificationPolicy(
                    checks=[
                        CheckSpec(
                            id="contact_frequency_under_limit",
                            kind=CheckKind.RULE,
                            params={"limit": 1, "window_hours": 24},
                        )
                    ]
                ),
            )
        ],
    )
    vwp.register(workflow)
    snapshot = InputSnapshot(subject="S-9", data={})
    call = trace(tool_calls=[ToolCall(tool="dial", args={})])
    first = vwp.ingest(workflow_id="freq_wf", node_id="call", snapshot=snapshot, trace=call)
    second = vwp.ingest(workflow_id="freq_wf", node_id="call", snapshot=snapshot, trace=call)
    assert first.status == ReceiptStatus.VERIFIED
    assert second.status == ReceiptStatus.REJECTED
