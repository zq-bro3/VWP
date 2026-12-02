"""HTTP surface for VWP.

Deliberately thin: every endpoint is a direct call into the three layers. Anything
smart belongs in the engine, not here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from .. import VWP
from ..models import (
    ActionTrace,
    DecisionPoint,
    EvidenceRef,
    InputSnapshot,
    ToolCall,
    WorkflowDef,
)


class ToolCallIn(BaseModel):
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    status: str = "ok"
    started_at: datetime | None = None
    ended_at: datetime | None = None


class DecisionIn(BaseModel):
    label: str
    choice: str
    rationale_hash: str | None = None


class EvidenceIn(BaseModel):
    kind: str
    ref: str
    value_hash: str | None = None
    note: str = ""


class ActionIn(BaseModel):
    """A single AI action on a workflow node."""

    node_id: str
    subject: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
    context: dict[str, Any] = Field(default_factory=dict)
    refs: list[EvidenceIn] = Field(default_factory=list)
    actor_id: str = ""
    model_id: str = ""
    agent_version: str = ""
    tool_calls: list[ToolCallIn] = Field(default_factory=list)
    decisions: list[DecisionIn] = Field(default_factory=list)
    output_summary: str = ""
    started_at: datetime | None = None
    ended_at: datetime | None = None
    captured_at: datetime | None = None


class ResolveIn(BaseModel):
    approved: bool
    resolved_by: str
    note: str = ""


class SettleIn(BaseModel):
    workflow_id: str | None = None
    batch_id: str | None = None
    dry_run: bool = False


def _dump(obj: Any) -> Any:
    if hasattr(obj, "model_dump"):
        return obj.model_dump(mode="json")
    if isinstance(obj, list):
        return [_dump(x) for x in obj]
    return obj


def create_app(runtime: VWP | None = None, db_path: str = ":memory:") -> FastAPI:
    app = FastAPI(
        title="VWP - Verifiable Workflow Protocol",
        version="0.1.0",
        description="Execution receipts for grit workflows: verify a node action, then settle against the receipt.",
    )
    app.state.vwp = runtime or VWP(db_path)

    def vwp() -> VWP:
        return app.state.vwp

    # -- workflows --------------------------------------------------------- #
    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": app.version}

    @app.post("/workflows", status_code=201)
    def register_workflow(workflow: WorkflowDef) -> dict[str, Any]:
        try:
            registered = vwp().register(workflow)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _dump(registered)

    @app.get("/workflows")
    def list_workflows() -> list[dict[str, Any]]:
        return _dump(vwp().adapter.list())

    @app.get("/workflows/{workflow_id}")
    def get_workflow(workflow_id: str) -> dict[str, Any]:
        try:
            return _dump(vwp().adapter.get(workflow_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/workflows/{workflow_id}/graph")
    def workflow_graph(workflow_id: str) -> dict[str, Any]:
        try:
            workflow = vwp().adapter.get(workflow_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "id": workflow.id,
            "order": workflow.topological_order(),
            "nodes": [
                {
                    "id": n.id,
                    "name": n.name,
                    "role": n.actor_role,
                    "checks": [c.id for c in n.policy.checks],
                    "fee": str(n.payout.base_amount),
                    "next": workflow.outgoing(n.id),
                }
                for n in workflow.nodes
            ],
        }

    # -- receipts ---------------------------------------------------------- #
    @app.post("/workflows/{workflow_id}/receipts", status_code=201)
    def ingest(workflow_id: str, body: ActionIn) -> dict[str, Any]:
        trace = ActionTrace(
            actor_id=body.actor_id,
            model_id=body.model_id,
            agent_version=body.agent_version,
            tool_calls=[ToolCall(**c.model_dump()) for c in body.tool_calls],
            decisions=[DecisionPoint(**d.model_dump()) for d in body.decisions],
            output_summary=body.output_summary,
            started_at=body.started_at,
            ended_at=body.ended_at,
        )
        snapshot = InputSnapshot(
            subject=body.subject,
            data=body.data,
            refs=[EvidenceRef(**r.model_dump()) for r in body.refs],
            **({"captured_at": body.captured_at} if body.captured_at else {}),
        )
        try:
            receipt = vwp().ingest(
                workflow_id=workflow_id,
                node_id=body.node_id,
                snapshot=snapshot,
                trace=trace,
                data=body.context or None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _dump(receipt)

    @app.get("/receipts")
    def list_receipts(
        workflow_id: str | None = None,
        node_id: str | None = None,
        status: str | None = None,
        subject: str | None = None,
        limit: int = Query(default=50, le=500),
    ) -> list[dict[str, Any]]:
        receipts = vwp().store.list_receipts(
            workflow_id=workflow_id, node_id=node_id, status=status, subject=subject, limit=limit
        )
        return [
            {
                "id": r.id,
                "seq": r.seq,
                "workflow_id": r.workflow_id,
                "node_id": r.node_id,
                "status": r.status.value,
                "decision": r.verification.decision.value if r.verification else None,
                "score": str(r.verification.score) if r.verification else None,
                "hash": r.hash,
                "created_at": r.created_at.isoformat(),
            }
            for r in receipts
        ]

    @app.get("/receipts/{receipt_id}")
    def get_receipt(receipt_id: str) -> dict[str, Any]:
        receipt = vwp().store.get_receipt(receipt_id)
        if receipt is None:
            raise HTTPException(status_code=404, detail=f"receipt {receipt_id} not found")
        return _dump(receipt)

    @app.get("/receipts/{receipt_id}/events")
    def receipt_events(receipt_id: str) -> list[dict[str, Any]]:
        return vwp().store.events(receipt_id)

    # -- human confirmations ----------------------------------------------- #
    @app.get("/confirmations")
    def pending(role: str | None = None) -> list[dict[str, Any]]:
        return _dump(vwp().engine.pending_confirmations(role))

    @app.post("/receipts/{receipt_id}/confirmations/{confirmation_id}")
    def resolve(receipt_id: str, confirmation_id: str, body: ResolveIn) -> dict[str, Any]:
        try:
            receipt = vwp().resolve(
                receipt_id, confirmation_id, approved=body.approved, resolved_by=body.resolved_by, note=body.note
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:  # EngineError and friends
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _dump(receipt)

    # -- settlement -------------------------------------------------------- #
    @app.post("/settlement/run")
    def settle(body: SettleIn) -> dict[str, Any]:
        return vwp().settle(workflow_id=body.workflow_id, batch_id=body.batch_id, dry_run=body.dry_run)

    @app.get("/settlement/payouts")
    def payouts(batch_id: str | None = None) -> list[dict[str, Any]]:
        return vwp().gateway.statement(batch_id=batch_id)["legs"]

    @app.get("/settlement/statement")
    def statement(batch_id: str | None = None) -> dict[str, Any]:
        return vwp().gateway.statement(batch_id=batch_id)

    # -- audit ------------------------------------------------------------- #
    @app.get("/audit/chain/{workflow_id}")
    def chain(workflow_id: str) -> dict[str, Any]:
        return vwp().verify_chain(workflow_id)

    @app.get("/audit/anchors")
    def anchors(workflow_id: str | None = None) -> list[dict[str, Any]]:
        return vwp().store.anchors(workflow_id)

    return app
