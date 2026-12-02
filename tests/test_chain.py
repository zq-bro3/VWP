from __future__ import annotations

from tests.conftest import trace
from vwp import VWP
from vwp.models import InputSnapshot


def _seed(vwp: VWP, count: int = 3) -> None:
    for i in range(count):
        vwp.ingest(
            workflow_id="test_wf",
            node_id="check",
            snapshot=InputSnapshot(subject=f"S-{i}", data={}),
            trace=trace(),
        )


def test_verify_chain_passes_for_clean_writes(vwp: VWP) -> None:
    _seed(vwp)
    report = vwp.verify_chain("test_wf")
    assert report["ok"] is True
    assert report["receipt_count"] == 3
    assert report["head_hash"]


def test_editing_receipt_content_is_detected(vwp: VWP) -> None:
    _seed(vwp)
    with vwp.store.transaction() as conn:
        row = conn.execute("SELECT body FROM receipts WHERE seq=2").fetchone()
        body = row["body"].replace("done", "Done")
        conn.execute("UPDATE receipts SET body=? WHERE seq=2", (body,))

    report = vwp.verify_chain("test_wf")
    assert report["ok"] is False
    assert any(p["issue"] == "content_tampered" and p["seq"] == 2 for p in report["problems"])


def test_deleting_a_receipt_breaks_the_chain(vwp: VWP) -> None:
    _seed(vwp)
    with vwp.store.transaction() as conn:
        conn.execute("DELETE FROM receipts WHERE seq=2")

    report = vwp.verify_chain("test_wf")
    assert report["ok"] is False
    issues = {p["issue"] for p in report["problems"]}
    assert "sequence_gap" in issues
    assert "prev_hash_mismatch" in issues
