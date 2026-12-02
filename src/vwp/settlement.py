"""Layer 3 - Settlement Gateway.

Bridges receipts and money. Two jobs:

* **split** a workflow's value across the providers that actually produced
  verified work (one node may be handled by different vendors)
* **anchor** the batch so the payout has an independently checkable root

Pay-per-receipt, not pay-per-task. A provider that produced 40 verified receipts
out of 50 attempts is paid for 40.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from .anchor import AnchorSink, NoopAnchorSink
from .canonical import merkle_root
from .models import Receipt, ReceiptStatus, SettlementStatus, utcnow
from .store import Store


class SettlementGateway:
    def __init__(
        self,
        store: Store,
        adapter: Any,
        *,
        anchor_sink: AnchorSink | None = None,
        clock: Any = utcnow,
    ) -> None:
        self.store = store
        self.adapter = adapter
        self.anchor_sink = anchor_sink or NoopAnchorSink()
        self.clock = clock

    def run(
        self,
        *,
        workflow_id: str | None = None,
        batch_id: str | None = None,
        dry_run: bool = False,
        limit: int = 1000,
    ) -> dict[str, Any]:
        candidates = self.store.list_receipts(workflow_id=workflow_id, status=ReceiptStatus.VERIFIED.value, limit=limit)
        settleable = [r for r in candidates if r.is_settleable()]

        batch_id = batch_id or f"stl_{self.clock():%Y%m%d%H%M%S}_{uuid.uuid4().hex[:6]}"
        now = self.clock()
        leaves = [r.hash for r in settleable]
        root = merkle_root(leaves)

        legs: list[dict[str, Any]] = []
        totals: dict[str, Decimal] = {}
        for receipt in settleable:
            for payee, amount in receipt.settlement.amounts.items():
                if amount <= 0:
                    continue
                legs.append(
                    {
                        "receipt_id": receipt.id,
                        "node_id": receipt.node_id,
                        "payee": payee,
                        "amount": amount,
                        "currency": receipt.settlement.spec.currency,
                    }
                )
                currency = receipt.settlement.spec.currency
                totals[currency] = totals.get(currency, Decimal(0)) + amount

        summary: dict[str, Any] = {
            "batch_id": batch_id,
            "dry_run": dry_run,
            "workflow_id": workflow_id,
            "receipt_count": len(settleable),
            "leg_count": len(legs),
            "totals": {k: str(v) for k, v in totals.items()},
            "merkle_root": root,
            "anchor": None,
            "legs": [dict(leg, amount=str(leg["amount"])) for leg in legs],
        }
        if not settleable:
            return summary
        if dry_run:
            return summary

        payload = {
            "batch_id": batch_id,
            "workflow_id": workflow_id,
            "leaf_count": len(leaves),
            "leaves": leaves,
            "created_at": now.isoformat(),
        }
        external_ref = self.anchor_sink.submit(root, payload)
        anchor = self.store.add_anchor(
            workflow_id=workflow_id or "", merkle_root=root, leaves=leaves, external_ref=external_ref
        )
        summary["anchor"] = anchor

        for receipt in settleable:
            self._pay(receipt, batch_id=batch_id, anchor_id=anchor["id"], now=now)

        return summary

    def _pay(self, receipt: Receipt, *, batch_id: str, anchor_id: str, now: datetime) -> None:
        for payee, amount in receipt.settlement.amounts.items():
            if amount <= 0:
                continue
            self.store.record_payout(
                batch_id=batch_id,
                receipt_id=receipt.id,
                workflow_id=receipt.workflow_id,
                payee=payee,
                amount=amount,
                currency=receipt.settlement.spec.currency,
            )
        settlement = receipt.settlement.model_copy(
            update={
                "status": SettlementStatus.PAID,
                "batch_id": batch_id,
                "paid_at": now,
                "anchor_ref": anchor_id,
            }
        )
        self.store.update_settlement(receipt.id, settlement)
        self.store.set_status(receipt.id, ReceiptStatus.SETTLED, reason=f"settled in {batch_id}")

    # -- reporting --------------------------------------------------------- #
    def statement(self, *, batch_id: str | None = None) -> dict[str, Any]:
        rows = self.store.payouts(batch_id=batch_id)
        by_payee: dict[str, Decimal] = {}
        by_currency: dict[str, Decimal] = {}
        for row in rows:
            amount = Decimal(row["amount"])
            by_payee[row["payee"]] = by_payee.get(row["payee"], Decimal(0)) + amount
            by_currency[row["currency"]] = by_currency.get(row["currency"], Decimal(0)) + amount
        return {
            "batch_id": batch_id,
            "legs": rows,
            "by_payee": {k: str(v) for k, v in by_payee.items()},
            "by_currency": {k: str(v) for k, v in by_currency.items()},
        }
