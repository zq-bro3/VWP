"""Layer 1 - Workflow Adapter.

Turns an existing grit workflow into an *executable node graph*: each node
declares what the AI is allowed to do, how its action must be verified, and what
a verified action is worth.

The adapter does not run the business process. It only answers three questions at
runtime:

1. Is this action inside the node's boundary? (``evaluate_boundary``)
2. Which verification steps does it need? (``verify_plan``)
3. How is the node fee split across providers? (``resolve_amounts``)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .models import (
    ActionTrace,
    CheckKind,
    CheckSpec,
    NodeDef,
    PayoutRule,
    Violation,
    WorkflowDef,
)
from .verifiers import CROSSCHECKS, RULES


class AdapterError(ValueError):
    """Raised when a workflow definition cannot be admitted."""


@dataclass
class BoundaryReport:
    violations: list[Violation] = field(default_factory=list)
    forced_human: list[str] = field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return any(v.blocking for v in self.violations)


class WorkflowAdapter:
    def __init__(self, store: Any) -> None:
        self.store = store
        self._cache: dict[str, WorkflowDef] = {}

    # -- registration ------------------------------------------------------ #
    def register(self, workflow: WorkflowDef, *, persist: bool = True) -> WorkflowDef:
        self._validate(workflow)
        self._cache[workflow.id] = workflow
        if persist:
            self.store.save_workflow(workflow)
        return workflow

    def _validate(self, workflow: WorkflowDef) -> None:
        if not workflow.nodes:
            raise AdapterError(f"workflow {workflow.id!r} has no nodes")
        ids = workflow.node_ids()
        if len(ids) != len(set(ids)):
            raise AdapterError(f"workflow {workflow.id!r} has duplicate node ids")

        for edge in workflow.edges:
            for endpoint in (edge.from_node, edge.to_node):
                if endpoint not in ids:
                    raise AdapterError(f"edge references unknown node {endpoint!r}")

        if len(workflow.topological_order()) != len(ids):
            raise AdapterError(f"workflow {workflow.id!r} contains a cycle")

        for node in workflow.nodes:
            for spec in node.policy.checks:
                if spec.kind == CheckKind.RULE and spec.id not in RULES:
                    raise AdapterError(f"node {node.id!r}: unknown rule {spec.id!r}")
                if spec.kind == CheckKind.CROSSCHECK and spec.id not in CROSSCHECKS:
                    raise AdapterError(f"node {node.id!r}: unknown crosscheck {spec.id!r}")
                if spec.kind == CheckKind.HUMAN and not spec.params.get("role"):
                    raise AdapterError(f"node {node.id!r}: human check {spec.id!r} requires params.role")
            if node.payout.base_amount < 0:
                raise AdapterError(f"node {node.id!r}: negative payout")

    # -- lookup ------------------------------------------------------------ #
    def get(self, workflow_id: str) -> WorkflowDef:
        cached = self._cache.get(workflow_id)
        if cached:
            return cached
        body = self.store.get_workflow(workflow_id)
        if not body:
            raise KeyError(f"workflow {workflow_id!r} is not registered")
        workflow = WorkflowDef.model_validate(body)
        self._cache[workflow_id] = workflow
        return workflow

    def node(self, workflow_id: str, node_id: str) -> NodeDef:
        return self.get(workflow_id).node(node_id)

    def list(self) -> list[dict[str, Any]]:
        return self.store.list_workflows()

    # -- boundary ---------------------------------------------------------- #
    def evaluate_boundary(
        self, node: NodeDef, trace: ActionTrace, data: dict[str, Any] | None = None
    ) -> BoundaryReport:
        data = data or {}
        report = BoundaryReport()
        boundary = node.boundary

        if boundary.allowed_tools:
            allowed = set(boundary.allowed_tools)
            extra = sorted(set(trace.tools_used) - allowed)
            if extra:
                report.violations.append(
                    Violation(code="tool_not_allowed", detail=f"tools outside boundary: {extra}")
                )

        forbidden = set(boundary.forbidden_actions)
        if forbidden:
            hit = [d.label for d in trace.decisions if d.label in forbidden or d.choice in forbidden]
            if hit:
                report.violations.append(
                    Violation(code="forbidden_action", detail=f"forbidden actions taken: {hit}")
                )

        if boundary.max_auto_calls is not None and len(trace.tool_calls) > boundary.max_auto_calls:
            report.violations.append(
                Violation(
                    code="too_many_calls",
                    detail=f"{len(trace.tool_calls)} calls exceed auto ceiling {boundary.max_auto_calls}",
                )
            )

        amount = data.get("amount")
        if (
            amount is not None
            and boundary.max_auto_amount is not None
            and Decimal(str(amount)) > Decimal(boundary.max_auto_amount)
        ):
            report.forced_human.append(f"amount {amount} above auto ceiling {boundary.max_auto_amount}")

        if boundary.require_human_when:
            triggers = set(boundary.require_human_when)
            hit = [
                d.label
                for d in trace.decisions
                if d.label in triggers
                or d.choice in triggers
                or any(t in (d.label + " " + d.choice) for t in triggers)
            ]
            if hit:
                report.forced_human.append(f"decision labels require human review: {sorted(set(hit))}")

        return report

    # -- verification plan ------------------------------------------------- #
    def verify_plan(self, node: NodeDef) -> tuple[list[CheckSpec], list[CheckSpec]]:
        """Split the node policy into (inline checks, human checks)."""
        inline = [s for s in node.policy.checks if s.kind != CheckKind.HUMAN]
        human = [s for s in node.policy.checks if s.kind == CheckKind.HUMAN]
        return inline, human

    # -- money ------------------------------------------------------------- #
    def resolve_amounts(self, node: NodeDef, data: dict[str, Any] | None = None) -> dict[str, Decimal]:
        """Resolve a node fee into per-payee legs.

        ``data["fee_amount"]`` overrides the configured base amount - that is the
        hook for receipt-level pricing (pay per verified action, not per task).
        """
        data = data or {}
        payout: PayoutRule = node.payout
        base = payout.base_amount
        if data.get("fee_amount") is not None:
            base = Decimal(str(data["fee_amount"]))
        if base <= 0:
            return {}
        splits = payout.splits or {node.actor_role: Decimal(1)}
        quant = Decimal("0.01")
        amounts = {payee: (base * share).quantize(quant, rounding=ROUND_HALF_UP) for payee, share in splits.items()}
        # Absorb rounding drift into the largest leg so the total is exact.
        drift = base.quantize(quant, rounding=ROUND_HALF_UP) - sum(amounts.values())
        if drift != 0:
            biggest = max(amounts, key=lambda k: amounts[k])
            amounts[biggest] = (amounts[biggest] + drift).quantize(quant)
        return amounts
