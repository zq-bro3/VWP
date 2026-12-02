"""Layer 2 - Receipt Engine.

The engine is the only place that mints receipts. Its job:

1. run the node boundary check (did the AI colour outside the lines?)
2. run every verification step the node policy declares
3. decide ``verified`` / ``rejected`` / ``pending_human``
4. persist the receipt into the hash chain, append-only

Verification rounds are separate from the receipt body: a receipt's content
fingerprint never changes, while every re-verification is appended as a new round.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any

from .adapter import WorkflowAdapter
from .models import (
    ActionTrace,
    CheckKind,
    CheckResult,
    CheckSpec,
    CheckStatus,
    Confirmation,
    Decision,
    InputSnapshot,
    Receipt,
    ReceiptStatus,
    SettlementCondition,
    SettlementStatus,
    VerificationAnchor,
    Violation,
    utcnow,
)
from .store import Store
from .verifiers import CheckContext, CheckOutcome, get_crosscheck, get_rule


class EngineError(RuntimeError):
    pass


class ReceiptEngine:
    def __init__(
        self,
        store: Store,
        adapter: WorkflowAdapter,
        *,
        clock: Callable[[], datetime] = utcnow,
        sources: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self.adapter = adapter
        self.clock = clock
        self.sources = sources or {}

    # ------------------------------------------------------------------ #
    # ingest
    # ------------------------------------------------------------------ #
    def ingest(
        self,
        *,
        workflow_id: str,
        node_id: str,
        snapshot: InputSnapshot,
        trace: ActionTrace,
        data: dict[str, Any] | None = None,
    ) -> Receipt:
        workflow = self.adapter.get(workflow_id)
        node = workflow.node(node_id)
        now = self.clock()

        snapshot = snapshot.model_copy(update={"workflow_id": workflow_id, "node_id": node_id})
        if snapshot.captured_at is None:
            snapshot.captured_at = now
        merged = {**snapshot.data, **(data or {})}
        snapshot = snapshot.model_copy(update={"data": merged})

        ctx_base = CheckContext(
            workflow=workflow,
            node=node,
            snapshot=snapshot,
            trace=trace,
            spec=CheckSpec(id="", kind=CheckKind.RULE),
            store=self.store,
            sources=self.sources,
            now=now,
            data=merged,
        )

        results: list[CheckResult] = []
        boundary = self.adapter.evaluate_boundary(node, trace, merged)
        results.extend(self._violation_results(boundary.violations, now))

        inline, human = self.adapter.verify_plan(node)
        for spec in inline:
            results.append(self._run_check(ctx_base, spec, now))

        pending_specs: list[CheckSpec] = list(human)
        default_role = str(human[0].params.get("role", "reviewer")) if human else "reviewer"
        for index, reason in enumerate(boundary.forced_human, start=1):
            pending_specs.append(
                CheckSpec(
                    id=f"human.boundary.{index}",
                    kind=CheckKind.HUMAN,
                    blocking=True,
                    weight=Decimal(1),
                    description=reason,
                    params={"role": default_role, "reason": reason, "sla_hours": 4},
                )
            )

        for spec in pending_specs:
            results.append(
                CheckResult(
                    check_id=spec.id,
                    kind=CheckKind.HUMAN,
                    status=CheckStatus.PENDING,
                    weight=spec.weight,
                    blocking=spec.blocking,
                    detail=str(spec.params.get("reason") or "awaiting human confirmation"),
                    verifier=str(spec.params.get("role", "reviewer")),
                    checked_at=now,
                )
            )

        decision, score = self._decide(results, node.policy.min_score)
        potential = self.adapter.resolve_amounts(node, merged)
        amounts = potential if decision == Decision.VERIFIED else {}
        settlement = SettlementCondition(
            spec=node.payout,
            status=self._settlement_status(decision, potential),
            amounts=amounts,
        )
        status = self._receipt_status(decision)

        receipt = self.store.append_receipt(
            workflow_id=workflow_id,
            node_id=node_id,
            snapshot=snapshot,
            trace=trace,
            settlement=settlement,
            status=status,
            now=now,
        )

        # Human checks can only be materialised once we have a receipt id.
        confirmations: list[Confirmation] = []
        for spec, result in zip(pending_specs, results[-len(pending_specs):] if pending_specs else []):
            confirmation = self.store.create_confirmation(
                Confirmation(
                    receipt_id=receipt.id,
                    check_id=spec.id,
                    kind=CheckKind.HUMAN,
                    status="pending",
                    reason=str(spec.params.get("reason") or spec.description),
                    assigned_role=str(spec.params.get("role", "reviewer")),
                    sla_hours=int(spec.params.get("sla_hours", 24)),
                    created_at=now,
                )
            )
            result.confirmation_id = confirmation.id
            confirmations.append(confirmation)

        anchor = VerificationAnchor(
            decision=decision,
            score=score,
            results=results,
            blocking_failures=[r.check_id for r in results if r.blocking and r.status == CheckStatus.FAILED],
            pending_confirmations=[c.id for c in confirmations],
            verified_at=now,
        )
        self.store.add_verification(receipt.id, anchor)
        return self._reload(receipt.id)

    # ------------------------------------------------------------------ #
    # human resolution
    # ------------------------------------------------------------------ #
    def resolve(
        self,
        receipt_id: str,
        confirmation_id: str,
        *,
        approved: bool,
        resolved_by: str,
        note: str = "",
    ) -> Receipt:
        receipt = self.store.get_receipt(receipt_id)
        if receipt is None:
            raise KeyError(f"receipt {receipt_id!r} not found")
        confirmation = self.store.get_confirmation(confirmation_id)
        if confirmation is None or confirmation.receipt_id != receipt_id:
            raise KeyError(f"confirmation {confirmation_id!r} not found on receipt {receipt_id!r}")
        if confirmation.status != "pending":
            raise EngineError(f"confirmation {confirmation_id!r} already {confirmation.status}")

        previous = receipt.verification
        if previous is None:
            raise EngineError("receipt has no verification round to amend")

        self.store.resolve_confirmation(
            confirmation_id,
            status="approved" if approved else "rejected",
            resolved_by=resolved_by,
            note=note,
        )

        now = self.clock()
        node = self.adapter.node(receipt.workflow_id, receipt.node_id)
        spec = next((c for c in node.policy.checks if c.id == confirmation.check_id), None)
        waived = set(spec.params.get("waives", []) if approved and spec else [])

        results: list[CheckResult] = []
        for result in previous.results:
            if result.check_id == confirmation.check_id:
                results.append(
                    result.model_copy(
                        update={
                            "status": CheckStatus.PASSED if approved else CheckStatus.FAILED,
                            "detail": note or ("approved" if approved else "rejected"),
                            "verifier": resolved_by,
                            "checked_at": now,
                        }
                    )
                )
            elif result.check_id in waived and result.status == CheckStatus.FAILED:
                # A signing human can waive a specific adjudicable failure
                # (e.g. approve an above-authority payment plan). Boundary
                # breaches are never waivable.
                results.append(
                    result.model_copy(
                        update={
                            "status": CheckStatus.SKIPPED,
                            "detail": f"waived by {resolved_by} via {confirmation.check_id}: {note}".strip(),
                            "checked_at": now,
                        }
                    )
                )
            else:
                results.append(result)
        decision, score = self._decide(results, node.policy.min_score)

        settlement = receipt.settlement.model_copy()
        potential = self.adapter.resolve_amounts(node, receipt.snapshot.data)
        settlement.amounts = potential if decision == Decision.VERIFIED else {}
        settlement.status = self._settlement_status(decision, potential)
        self.store.update_settlement(receipt.id, settlement)

        anchor = VerificationAnchor(
            decision=decision,
            score=score,
            results=results,
            blocking_failures=[r.check_id for r in results if r.blocking and r.status == CheckStatus.FAILED],
            pending_confirmations=[
                c.id for c in self.store.list_confirmations(receipt.id) if c.status == "pending"
            ],
            verified_at=now,
        )
        self.store.add_verification(receipt.id, anchor)

        new_status = self._receipt_status(decision)
        self.store.set_status(receipt.id, new_status, reason=f"confirmation {confirmation_id} {'approved' if approved else 'rejected'}")
        return self._reload(receipt.id)

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _run_check(self, base: CheckContext, spec: CheckSpec, now: datetime) -> CheckResult:
        ctx = CheckContext(
            workflow=base.workflow,
            node=base.node,
            snapshot=base.snapshot,
            trace=base.trace,
            spec=spec,
            store=self.store,
            sources=self.sources,
            now=now,
            data=base.data,
        )
        try:
            fn = get_rule(spec.id) if spec.kind == CheckKind.RULE else get_crosscheck(spec.id)
        except KeyError as exc:
            outcome = CheckOutcome.fail(str(exc))
        else:
            try:
                outcome = fn(ctx)
            except Exception as exc:  # noqa: BLE001 - a broken verifier must never silently pass
                outcome = CheckOutcome.fail(f"verifier raised {type(exc).__name__}: {exc}")

        return CheckResult(
            check_id=spec.id,
            kind=spec.kind,
            status=CheckStatus.PASSED if outcome.passed else CheckStatus.FAILED,
            weight=spec.weight,
            blocking=spec.blocking,
            detail=outcome.detail,
            evidence=outcome.evidence,
            verifier="system",
            checked_at=now,
        )

    def _violation_results(self, violations: list[Violation], now: datetime) -> list[CheckResult]:
        return [
            CheckResult(
                check_id=f"boundary.{v.code}",
                kind=CheckKind.RULE,
                status=CheckStatus.FAILED,
                weight=Decimal(1),
                blocking=v.blocking,
                detail=v.detail,
                verifier="boundary",
                checked_at=now,
            )
            for v in violations
        ]

    @staticmethod
    def _decide(results: list[CheckResult], min_score: Decimal) -> tuple[Decision, Decimal]:
        """Decision order matters.

        1. A boundary breach is a hard stop - no human can sign it away.
        2. An outstanding human confirmation parks the receipt.
        3. A blocking failure rejects.
        4. Otherwise the weighted score gate decides.
        """
        if not results:
            return Decision.VERIFIED, Decimal(1)
        scored = [r for r in results if r.status != CheckStatus.SKIPPED]
        total = sum((r.weight for r in scored), Decimal(0))
        passed = sum((r.weight for r in scored if r.status == CheckStatus.PASSED), Decimal(0))
        score = (passed / total) if total else Decimal(1)
        score = score.quantize(Decimal("0.0001"))

        boundary_breach = any(
            r.check_id.startswith("boundary.") and r.status == CheckStatus.FAILED for r in results
        )
        if boundary_breach:
            return Decision.REJECTED, score
        if any(r.status == CheckStatus.PENDING for r in results):
            return Decision.PENDING_HUMAN, score
        if any(r.blocking and r.status == CheckStatus.FAILED for r in results):
            return Decision.REJECTED, score
        if score < Decimal(min_score):
            return Decision.REJECTED, score
        return Decision.VERIFIED, score

    @staticmethod
    def _receipt_status(decision: Decision) -> ReceiptStatus:
        return {
            Decision.VERIFIED: ReceiptStatus.VERIFIED,
            Decision.REJECTED: ReceiptStatus.REJECTED,
            Decision.PENDING_HUMAN: ReceiptStatus.PENDING_HUMAN,
            Decision.INCONCLUSIVE: ReceiptStatus.PENDING_HUMAN,
        }[decision]

    @staticmethod
    def _settlement_status(decision: Decision, potential: dict[str, Decimal]) -> SettlementStatus:
        """A payable node keeps its money visible even when it is not released."""
        if not potential or not any(v > 0 for v in potential.values()):
            return SettlementStatus.NOT_APPLICABLE
        if decision == Decision.VERIFIED:
            return SettlementStatus.ELIGIBLE
        return SettlementStatus.WITHHELD

    def _reload(self, receipt_id: str) -> Receipt:
        receipt = self.store.get_receipt(receipt_id)
        if receipt is None:
            raise EngineError(f"receipt {receipt_id} disappeared after write")
        return receipt

    # convenience for API layer --------------------------------------------- #
    def pending_confirmations(self, role: str | None = None) -> list[Confirmation]:
        return self.store.pending_confirmations(role)
