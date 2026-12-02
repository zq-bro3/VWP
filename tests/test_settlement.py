from __future__ import annotations

from tests.conftest import trace
from vwp import VWP
from vwp.anchor import MemoryAnchorSink
from vwp.canonical import verify_merkle_root
from vwp.models import InputSnapshot, ReceiptStatus, ToolCall


def _verified(vwp: VWP, subject: str = "S-1"):
    return vwp.ingest(
        workflow_id="test_wf", node_id="check", snapshot=InputSnapshot(subject=subject, data={}), trace=trace()
    )


def test_settlement_splits_value_across_payees() -> None:
    sink = MemoryAnchorSink()
    vwp = VWP(":memory:", anchor_sink=sink)
    from tests.conftest import make_workflow

    vwp.register(make_workflow())
    _verified(vwp, "S-1")
    _verified(vwp, "S-2")

    batch = vwp.settle(workflow_id="test_wf")
    assert batch["receipt_count"] == 2
    assert batch["totals"] == {"CNY": "2.00"}
    assert batch["leg_count"] == 4

    statement = vwp.gateway.statement()
    assert statement["by_payee"] == {"provider-a": "1.00", "provider-b": "1.00"}
    assert len(sink.entries) == 1
    assert verify_merkle_root(sink.entries[0]["leaves"], sink.entries[0]["merkle_root"])


def test_settlement_is_idempotent_and_marks_receipts() -> None:
    vwp = VWP(":memory:")
    from tests.conftest import make_workflow

    vwp.register(make_workflow())
    receipt = _verified(vwp)

    first = vwp.settle(workflow_id="test_wf")
    assert first["receipt_count"] == 1

    second = vwp.settle(workflow_id="test_wf")
    assert second["receipt_count"] == 0

    reloaded = vwp.store.get_receipt(receipt.id)
    assert reloaded.status == ReceiptStatus.SETTLED
    assert reloaded.settlement.batch_id == first["batch_id"]
    assert vwp.store.payouts(batch_id=first["batch_id"])[0]["receipt_id"] == receipt.id


def test_dry_run_writes_nothing() -> None:
    sink = MemoryAnchorSink()
    vwp = VWP(":memory:", anchor_sink=sink)
    from tests.conftest import make_workflow

    vwp.register(make_workflow())
    receipt = _verified(vwp)

    preview = vwp.settle(workflow_id="test_wf", dry_run=True)
    assert preview["receipt_count"] == 1
    assert preview["anchor"] is None
    assert vwp.store.payouts() == []
    assert sink.entries == []
    assert vwp.store.get_receipt(receipt.id).status == ReceiptStatus.VERIFIED


def test_rejected_and_pending_receipts_are_not_paid() -> None:
    vwp = VWP(":memory:")
    from tests.conftest import make_workflow

    vwp.register(make_workflow())
    vwp.ingest(
        workflow_id="test_wf",
        node_id="check",
        snapshot=InputSnapshot(subject="S-bad", data={}),
        trace=trace(tool_calls=[]),
    )
    vwp.ingest(
        workflow_id="test_wf",
        node_id="sign",
        snapshot=InputSnapshot(subject="S-pend", data={"amount": 5}),
        trace=trace(tool_calls=[ToolCall(tool="write", args={})]),
    )

    batch = vwp.settle(workflow_id="test_wf")
    assert batch["receipt_count"] == 0
    assert batch["totals"] == {}


def test_amounts_follow_node_fee_and_currency() -> None:
    vwp = VWP(":memory:")
    from tests.conftest import make_workflow

    vwp.register(make_workflow())
    vwp.ingest(
        workflow_id="test_wf",
        node_id="check",
        snapshot=InputSnapshot(subject="S-1", data={"fee_amount": "10.00"}),
        trace=trace(),
    )
    batch = vwp.settle(workflow_id="test_wf")
    assert batch["totals"] == {"CNY": "10.00"}
    assert {leg["amount"] for leg in batch["legs"]} == {"5.00"}
