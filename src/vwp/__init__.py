"""VWP - Verifiable Workflow Protocol.

Minimal usage::

    from vwp import VWP
    from vwp.models import WorkflowDef

    vwp = VWP("vwp.db")
    vwp.register(WorkflowDef(...))
    receipt = vwp.ingest(workflow_id="w1", node_id="identify", snapshot=..., trace=...)
    if receipt.status == "pending_human":
        vwp.resolve(receipt.id, receipt.confirmations[0].id, approved=True, resolved_by="alice")
    vwp.settle(workflow_id="w1")
"""

from __future__ import annotations

from typing import Any

from .adapter import AdapterError, BoundaryReport, WorkflowAdapter
from .anchor import AnchorSink, FileAnchorSink, MemoryAnchorSink, NoopAnchorSink
from .canonical import canonical_bytes, digest, merkle_root, sha256_hex
from .engine import EngineError, ReceiptEngine
from .models import (
    ActionBoundary,
    ActionTrace,
    CheckKind,
    CheckSpec,
    CheckStatus,
    Confirmation,
    Decision,
    DecisionPoint,
    Edge,
    EvidenceRef,
    InputSnapshot,
    NodeDef,
    PayoutRule,
    Receipt,
    ReceiptStatus,
    SettlementCondition,
    SettlementStatus,
    ToolCall,
    VerificationAnchor,
    VerificationPolicy,
    WorkflowDef,
)
from .settlement import SettlementGateway
from .store import Store

__version__ = "0.1.0"

__all__ = [
    "VWP",
    "ActionBoundary",
    "ActionTrace",
    "AdapterError",
    "AnchorSink",
    "BoundaryReport",
    "CheckKind",
    "CheckSpec",
    "CheckStatus",
    "Confirmation",
    "Decision",
    "DecisionPoint",
    "Edge",
    "EngineError",
    "EvidenceRef",
    "FileAnchorSink",
    "InputSnapshot",
    "MemoryAnchorSink",
    "NodeDef",
    "NoopAnchorSink",
    "PayoutRule",
    "Receipt",
    "ReceiptEngine",
    "ReceiptStatus",
    "SettlementCondition",
    "SettlementGateway",
    "SettlementStatus",
    "Store",
    "ToolCall",
    "VerificationAnchor",
    "VerificationPolicy",
    "WorkflowAdapter",
    "WorkflowDef",
    "canonical_bytes",
    "digest",
    "merkle_root",
    "sha256_hex",
]


class VWP:
    """Wires the three layers together. Convenience façade, no extra logic."""

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        anchor_sink: AnchorSink | None = None,
        sources: dict[str, Any] | None = None,
    ) -> None:
        self.store = Store(db_path)
        self.adapter = WorkflowAdapter(self.store)
        self.engine = ReceiptEngine(self.store, self.adapter, sources=sources)
        self.gateway = SettlementGateway(self.store, self.adapter, anchor_sink=anchor_sink)

    def register(self, workflow: WorkflowDef) -> WorkflowDef:
        return self.adapter.register(workflow)

    def ingest(self, **kwargs: Any) -> Receipt:
        return self.engine.ingest(**kwargs)

    def resolve(self, receipt_id: str, confirmation_id: str, *, approved: bool, resolved_by: str, note: str = "") -> Receipt:
        return self.engine.resolve(receipt_id, confirmation_id, approved=approved, resolved_by=resolved_by, note=note)

    def settle(self, **kwargs: Any) -> dict[str, Any]:
        return self.gateway.run(**kwargs)

    def verify_chain(self, workflow_id: str) -> dict[str, Any]:
        return self.store.verify_chain(workflow_id)

    def close(self) -> None:
        self.store.close()
