from __future__ import annotations

from fastapi.testclient import TestClient

from tests.conftest import make_workflow
from vwp import VWP
from vwp.api import create_app


def _client() -> TestClient:
    runtime = VWP(":memory:")
    return TestClient(create_app(runtime))


def _workflow_payload() -> dict:
    return make_workflow().model_dump(mode="json")


def _action(**overrides) -> dict:
    payload = {
        "node_id": "check",
        "subject": "S-1",
        "data": {},
        "actor_id": "agent-1",
        "tool_calls": [{"tool": "lookup", "args": {"k": "v"}}],
        "decisions": [{"label": "go", "choice": "yes"}],
        "output_summary": "done",
        "started_at": "2026-12-02T02:00:00Z",
    }
    payload.update(overrides)
    return payload


def test_health_and_workflow_crud() -> None:
    client = _client()
    assert client.get("/health").json()["ok"] is True

    created = client.post("/workflows", json=_workflow_payload())
    assert created.status_code == 201
    assert created.json()["id"] == "test_wf"

    listed = client.get("/workflows").json()
    assert [w["id"] for w in listed] == ["test_wf"]

    graph = client.get("/workflows/test_wf/graph").json()
    assert graph["order"] == ["check", "sign", "router"]

    assert client.get("/workflows/missing").status_code == 404


def test_bad_workflow_is_rejected() -> None:
    client = _client()
    payload = _workflow_payload()
    payload["nodes"][0]["policy"]["checks"][0]["id"] = "no_such_rule"
    assert client.post("/workflows", json=payload).status_code == 422


def test_ingest_receipt_and_read_it_back() -> None:
    client = _client()
    client.post("/workflows", json=_workflow_payload())

    receipt = client.post("/workflows/test_wf/receipts", json=_action()).json()
    assert receipt["status"] == "verified"
    assert receipt["hash"]

    detail = client.get(f"/receipts/{receipt['id']}").json()
    assert detail["settlement"]["amounts"] == {"provider-a": "0.50", "provider-b": "0.50"}

    events = client.get(f"/receipts/{receipt['id']}/events").json()
    assert events[0]["type"] == "receipt.created"

    assert client.get("/receipts/S-none").status_code == 404


def test_human_confirmation_flow_via_api() -> None:
    client = _client()
    client.post("/workflows", json=_workflow_payload())

    receipt = client.post(
        "/workflows/test_wf/receipts",
        json=_action(node_id="sign", data={"amount": 100}, tool_calls=[{"tool": "write", "args": {}}]),
    ).json()
    assert receipt["status"] == "pending_human"

    pending = client.get("/confirmations", params={"role": "manager"}).json()
    assert len(pending) == 1

    resolved = client.post(
        f"/receipts/{receipt['id']}/confirmations/{pending[0]['id']}",
        json={"approved": True, "resolved_by": "boss", "note": "ok"},
    ).json()
    assert resolved["status"] == "verified"

    assert client.post(f"/receipts/{receipt['id']}/confirmations/{pending[0]['id']}", json={"approved": True, "resolved_by": "boss"}).status_code == 409


def test_settlement_and_audit_endpoints() -> None:
    client = _client()
    client.post("/workflows", json=_workflow_payload())
    client.post("/workflows/test_wf/receipts", json=_action())

    preview = client.post("/settlement/run", json={"workflow_id": "test_wf", "dry_run": True}).json()
    assert preview["receipt_count"] == 1

    batch = client.post("/settlement/run", json={"workflow_id": "test_wf"}).json()
    assert batch["totals"] == {"CNY": "1.00"}

    statement = client.get("/settlement/statement").json()
    assert statement["by_payee"] == {"provider-a": "0.50", "provider-b": "0.50"}

    anchors = client.get("/audit/anchors").json()
    assert len(anchors) == 1

    chain = client.get("/audit/chain/test_wf").json()
    assert chain["ok"] is True
