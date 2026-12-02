"""Persistence layer: append-only receipt chain on SQLite.

Design rules enforced here:

* Receipts are appended, never updated in place except for lifecycle columns
  (``status``) and the mutable part of settlement (``paid_at``, ``batch_id``).
* The **hash payload** deliberately excludes mutable fields. That is what lets
  a receipt stay byte-identical in content while its lifecycle advances.
* Hash chain is per workflow: ``prev_hash`` points at the previous receipt of the
  same workflow, so ``verify_chain`` can detect a deleted, reordered or edited
  receipt.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from .canonical import digest
from .models import (
    ActionTrace,
    Confirmation,
    InputSnapshot,
    Receipt,
    ReceiptStatus,
    SettlementCondition,
    VerificationAnchor,
    new_id,
    utcnow,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS workflows (
    id          TEXT PRIMARY KEY,
    version     TEXT NOT NULL,
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS receipts (
    id          TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    node_id     TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    subject     TEXT,
    prev_hash   TEXT,
    hash        TEXT NOT NULL,
    status      TEXT NOT NULL,
    body        TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (workflow_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_receipts_wf   ON receipts (workflow_id, seq);
CREATE INDEX IF NOT EXISTS idx_receipts_sub  ON receipts (workflow_id, node_id, subject, created_at);
CREATE INDEX IF NOT EXISTS idx_receipts_stat ON receipts (status);

CREATE TABLE IF NOT EXISTS receipt_verifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT NOT NULL,
    round      INTEGER NOT NULL,
    decision   TEXT NOT NULL,
    score      TEXT NOT NULL,
    anchor     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verif_receipt ON receipt_verifications (receipt_id, round);

CREATE TABLE IF NOT EXISTS receipt_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id TEXT,
    type       TEXT NOT NULL,
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS confirmations (
    id            TEXT PRIMARY KEY,
    receipt_id    TEXT NOT NULL,
    check_id      TEXT NOT NULL,
    kind          TEXT NOT NULL,
    status        TEXT NOT NULL,
    reason        TEXT,
    assigned_role TEXT,
    sla_hours     INTEGER,
    created_at    TEXT NOT NULL,
    resolved_at   TEXT,
    resolved_by   TEXT,
    note          TEXT
);
CREATE INDEX IF NOT EXISTS idx_cfm_receipt ON confirmations (receipt_id);
CREATE INDEX IF NOT EXISTS idx_cfm_status  ON confirmations (status);

CREATE TABLE IF NOT EXISTS payouts (
    id          TEXT PRIMARY KEY,
    batch_id    TEXT NOT NULL,
    receipt_id  TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    payee       TEXT NOT NULL,
    amount      TEXT NOT NULL,
    currency    TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    UNIQUE (receipt_id, payee)
);
CREATE INDEX IF NOT EXISTS idx_payouts_batch ON payouts (batch_id);

CREATE TABLE IF NOT EXISTS anchors (
    id          TEXT PRIMARY KEY,
    workflow_id TEXT,
    merkle_root TEXT NOT NULL,
    leaf_count  INTEGER NOT NULL,
    leaves      TEXT NOT NULL,
    external_ref TEXT,
    created_at  TEXT NOT NULL
);
"""


def _json(obj: Any) -> str:
    if hasattr(obj, "model_dump"):
        obj = obj.model_dump(mode="json")
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str)


class Store:
    """Thin, synchronous SQLite wrapper. Swap for Postgres in production."""

    def __init__(self, path: str | Path = ":memory:") -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._depth = 0
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    # -- infrastructure ---------------------------------------------------- #
    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._depth += 1
            try:
                yield self._conn
                self._depth -= 1
                if self._depth == 0:
                    self._conn.commit()
            except Exception:
                self._depth -= 1
                if self._depth == 0:
                    self._conn.rollback()
                raise

    def close(self) -> None:
        self._conn.close()

    def _rows(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    def _one(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        rows = self._rows(sql, params)
        return rows[0] if rows else None

    # -- workflows --------------------------------------------------------- #
    def save_workflow(self, workflow: Any) -> None:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO workflows (id, version, body, created_at) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET version=excluded.version, body=excluded.body",
                (workflow.id, workflow.version, _json(workflow), utcnow().isoformat()),
            )

    def get_workflow(self, workflow_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT body, version, created_at FROM workflows WHERE id=?", (workflow_id,))
        if not row:
            return None
        from .models import WorkflowDef

        data = WorkflowDef.model_validate(json.loads(row["body"])).model_dump(mode="json")
        data["registered_at"] = row["created_at"]
        return data

    def list_workflows(self) -> list[dict[str, Any]]:
        rows = self._rows("SELECT id, version, created_at FROM workflows ORDER BY created_at")
        return [{"id": r["id"], "version": r["version"], "registered_at": r["created_at"]} for r in rows]

    # -- receipts ---------------------------------------------------------- #
    def append_receipt(
        self,
        *,
        workflow_id: str,
        node_id: str,
        snapshot: InputSnapshot,
        trace: ActionTrace,
        settlement: SettlementCondition,
        status: ReceiptStatus,
        now: datetime | None = None,
        prev_hash: str | None = None,
    ) -> Receipt:
        created_at = (now or utcnow()).isoformat()
        body = {
            "snapshot": snapshot.model_dump(mode="json"),
            "trace": trace.model_dump(mode="json"),
            "settlement": settlement.model_dump(mode="json"),
        }
        with self.transaction() as conn:
            if prev_hash is None:
                tail = conn.execute(
                    "SELECT hash, seq FROM receipts WHERE workflow_id=? ORDER BY seq DESC LIMIT 1",
                    (workflow_id,),
                ).fetchone()
                prev_hash = tail["hash"] if tail else None
                seq = (tail["seq"] + 1) if tail else 1
            else:
                seq = conn.execute(
                    "SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM receipts WHERE workflow_id=?",
                    (workflow_id,),
                ).fetchone()["s"]

            receipt_id = new_id("rcp")
            receipt_hash = digest(
                _hash_payload(
                    receipt_id=receipt_id,
                    workflow_id=workflow_id,
                    node_id=node_id,
                    seq=seq,
                    subject=snapshot.subject,
                    snapshot=body["snapshot"],
                    trace=body["trace"],
                    settlement=body["settlement"],
                    prev_hash=prev_hash,
                    created_at=created_at,
                )
            )
            conn.execute(
                "INSERT INTO receipts (id, workflow_id, node_id, seq, subject, prev_hash, hash, status, body, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    receipt_id,
                    workflow_id,
                    node_id,
                    seq,
                    snapshot.subject,
                    prev_hash,
                    receipt_hash,
                    status.value,
                    json.dumps(body, ensure_ascii=False, sort_keys=True),
                    created_at,
                ),
            )
            conn.execute(
                "INSERT INTO receipt_events (receipt_id, type, payload, created_at) VALUES (?,?,?,?)",
                (receipt_id, "receipt.created", _json({"status": status.value, "node_id": node_id}), created_at),
            )

        receipt = Receipt(
            id=receipt_id,
            workflow_id=workflow_id,
            node_id=node_id,
            seq=seq,
            subject=snapshot.subject,
            status=status,
            snapshot=snapshot,
            trace=trace,
            settlement=settlement,
            prev_hash=prev_hash,
            hash=receipt_hash,
            created_at=datetime.fromisoformat(created_at),
        )
        return receipt

    def get_receipt(self, receipt_id: str) -> Receipt | None:
        row = self._one("SELECT * FROM receipts WHERE id=?", (receipt_id,))
        if not row:
            return None
        return self._compose(row)

    def list_receipts(
        self,
        *,
        workflow_id: str | None = None,
        node_id: str | None = None,
        status: str | None = None,
        subject: str | None = None,
        limit: int = 100,
    ) -> list[Receipt]:
        clauses, params = [], []
        for column, value in (
            ("workflow_id", workflow_id),
            ("node_id", node_id),
            ("status", status),
            ("subject", subject),
        ):
            if value is not None:
                clauses.append(f"{column}=?")
                params.append(value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self._rows(f"SELECT * FROM receipts {where} ORDER BY created_at DESC, seq DESC LIMIT ?", (*params, limit))
        return [self._compose(r) for r in rows]

    def count_receipts(
        self,
        *,
        workflow_id: str,
        node_id: str | None = None,
        subject: str | None = None,
        since: datetime | None = None,
    ) -> int:
        clauses = ["workflow_id=?"]
        params: list[Any] = [workflow_id]
        if node_id is not None:
            clauses.append("node_id=?")
            params.append(node_id)
        if subject is not None:
            clauses.append("subject=?")
            params.append(subject)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since.isoformat())
        row = self._one(f"SELECT COUNT(*) AS c FROM receipts WHERE {' AND '.join(clauses)}", params)
        return int(row["c"]) if row else 0

    def set_status(self, receipt_id: str, status: ReceiptStatus, reason: str = "") -> None:
        now = utcnow().isoformat()
        with self.transaction() as conn:
            conn.execute("UPDATE receipts SET status=? WHERE id=?", (status.value, receipt_id))
            conn.execute(
                "INSERT INTO receipt_events (receipt_id, type, payload, created_at) VALUES (?,?,?,?)",
                (receipt_id, "receipt.status", _json({"status": status.value, "reason": reason}), now),
            )

    def update_settlement(self, receipt_id: str, settlement: SettlementCondition) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT body FROM receipts WHERE id=?", (receipt_id,)).fetchone()
            if not row:
                raise KeyError(receipt_id)
            body = json.loads(row["body"])
            body["settlement"] = settlement.model_dump(mode="json")
            conn.execute(
                "UPDATE receipts SET body=? WHERE id=?",
                (json.dumps(body, ensure_ascii=False, sort_keys=True), receipt_id),
            )

    def add_verification(self, receipt_id: str, anchor: VerificationAnchor) -> int:
        with self.transaction() as conn:
            last = conn.execute(
                "SELECT COALESCE(MAX(round), 0) AS r FROM receipt_verifications WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
            round_no = int(last["r"]) + 1
            anchor.round = round_no
            conn.execute(
                "INSERT INTO receipt_verifications (receipt_id, round, decision, score, anchor, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (
                    receipt_id,
                    round_no,
                    anchor.decision.value,
                    str(anchor.score),
                    _json(anchor),
                    anchor.verified_at.isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO receipt_events (receipt_id, type, payload, created_at) VALUES (?,?,?,?)",
                (
                    receipt_id,
                    "receipt.verified",
                    _json({"round": round_no, "decision": anchor.decision.value, "score": str(anchor.score)}),
                    anchor.verified_at.isoformat(),
                ),
            )
        return round_no

    def latest_verification(self, receipt_id: str) -> VerificationAnchor | None:
        row = self._one(
            "SELECT anchor FROM receipt_verifications WHERE receipt_id=? ORDER BY round DESC LIMIT 1",
            (receipt_id,),
        )
        return VerificationAnchor.model_validate(json.loads(row["anchor"])) if row else None

    def events(self, receipt_id: str) -> list[dict[str, Any]]:
        rows = self._rows("SELECT type, payload, created_at FROM receipt_events WHERE receipt_id=? ORDER BY id", (receipt_id,))
        return [{"type": r["type"], "payload": json.loads(r["payload"]), "at": r["created_at"]} for r in rows]

    # -- confirmations ----------------------------------------------------- #
    def create_confirmation(self, confirmation: Confirmation) -> Confirmation:
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO confirmations (id, receipt_id, check_id, kind, status, reason, assigned_role,"
                " sla_hours, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    confirmation.id,
                    confirmation.receipt_id,
                    confirmation.check_id,
                    confirmation.kind.value,
                    confirmation.status,
                    confirmation.reason,
                    confirmation.assigned_role,
                    confirmation.sla_hours,
                    confirmation.created_at.isoformat(),
                ),
            )
            conn.execute(
                "INSERT INTO receipt_events (receipt_id, type, payload, created_at) VALUES (?,?,?,?)",
                (
                    confirmation.receipt_id,
                    "confirmation.requested",
                    _json({"confirmation_id": confirmation.id, "check_id": confirmation.check_id}),
                    confirmation.created_at.isoformat(),
                ),
            )
        return confirmation

    def get_confirmation(self, confirmation_id: str) -> Confirmation | None:
        row = self._one("SELECT * FROM confirmations WHERE id=?", (confirmation_id,))
        return self._confirmation(row) if row else None

    def list_confirmations(self, receipt_id: str) -> list[Confirmation]:
        rows = self._rows("SELECT * FROM confirmations WHERE receipt_id=? ORDER BY created_at", (receipt_id,))
        return [self._confirmation(r) for r in rows]

    def pending_confirmations(self, role: str | None = None) -> list[Confirmation]:
        if role:
            rows = self._rows(
                "SELECT * FROM confirmations WHERE status='pending' AND assigned_role=? ORDER BY created_at", (role,)
            )
        else:
            rows = self._rows("SELECT * FROM confirmations WHERE status='pending' ORDER BY created_at")
        return [self._confirmation(r) for r in rows]

    def resolve_confirmation(self, confirmation_id: str, *, status: str, resolved_by: str, note: str = "") -> Confirmation:
        now = utcnow().isoformat()
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM confirmations WHERE id=?", (confirmation_id,)).fetchone()
            if not row:
                raise KeyError(confirmation_id)
            if row["status"] != "pending":
                raise ValueError(f"confirmation {confirmation_id} already {row['status']}")
            conn.execute(
                "UPDATE confirmations SET status=?, resolved_at=?, resolved_by=?, note=? WHERE id=?",
                (status, now, resolved_by, note, confirmation_id),
            )
            conn.execute(
                "INSERT INTO receipt_events (receipt_id, type, payload, created_at) VALUES (?,?,?,?)",
                (
                    row["receipt_id"],
                    "confirmation.resolved",
                    _json({"confirmation_id": confirmation_id, "status": status, "by": resolved_by}),
                    now,
                ),
            )
        return self.get_confirmation(confirmation_id)  # type: ignore[return-value]

    # -- payouts / anchors ------------------------------------------------- #
    def record_payout(
        self, *, batch_id: str, receipt_id: str, workflow_id: str, payee: str, amount: Any, currency: str
    ) -> bool:
        """Insert one payout leg. Returns False when it already existed (idempotent)."""
        with self.transaction() as conn:
            try:
                conn.execute(
                    "INSERT INTO payouts (id, batch_id, receipt_id, workflow_id, payee, amount, currency, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (new_id("pay"), batch_id, receipt_id, workflow_id, payee, str(amount), currency, utcnow().isoformat()),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def payouts(self, *, batch_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        if batch_id:
            rows = self._rows("SELECT * FROM payouts WHERE batch_id=? ORDER BY created_at", (batch_id,))
        else:
            rows = self._rows("SELECT * FROM payouts ORDER BY created_at DESC LIMIT ?", (limit,))
        return [
            {
                "id": r["id"],
                "batch_id": r["batch_id"],
                "receipt_id": r["receipt_id"],
                "workflow_id": r["workflow_id"],
                "payee": r["payee"],
                "amount": r["amount"],
                "currency": r["currency"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def add_anchor(
        self, *, workflow_id: str, merkle_root: str, leaves: list[str], external_ref: str | None
    ) -> dict[str, Any]:
        anchor_id = new_id("anc")
        now = utcnow().isoformat()
        with self.transaction() as conn:
            conn.execute(
                "INSERT INTO anchors (id, workflow_id, merkle_root, leaf_count, leaves, external_ref, created_at)"
                " VALUES (?,?,?,?,?,?,?)",
                (anchor_id, workflow_id, merkle_root, len(leaves), json.dumps(leaves), external_ref, now),
            )
        return {
            "id": anchor_id,
            "workflow_id": workflow_id,
            "merkle_root": merkle_root,
            "leaf_count": len(leaves),
            "external_ref": external_ref,
            "created_at": now,
        }

    def anchors(self, workflow_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if workflow_id:
            rows = self._rows("SELECT * FROM anchors WHERE workflow_id=? ORDER BY created_at DESC LIMIT ?", (workflow_id, limit))
        else:
            rows = self._rows("SELECT * FROM anchors ORDER BY created_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # -- chain integrity --------------------------------------------------- #
    def verify_chain(self, workflow_id: str) -> dict[str, Any]:
        rows = self._rows("SELECT * FROM receipts WHERE workflow_id=? ORDER BY seq", (workflow_id,))
        problems: list[dict[str, Any]] = []
        prev: str | None = None
        expected_seq = 1
        for row in rows:
            body = json.loads(row["body"])
            if row["seq"] != expected_seq:
                problems.append({"seq": row["seq"], "id": row["id"], "issue": "sequence_gap"})
            if row["prev_hash"] != prev:
                problems.append({"seq": row["seq"], "id": row["id"], "issue": "prev_hash_mismatch"})
            recomputed = digest(
                _hash_payload(
                    receipt_id=row["id"],
                    workflow_id=row["workflow_id"],
                    node_id=row["node_id"],
                    seq=row["seq"],
                    subject=row["subject"],
                    snapshot=body["snapshot"],
                    trace=body["trace"],
                    settlement=body["settlement"],
                    prev_hash=row["prev_hash"],
                    created_at=row["created_at"],
                )
            )
            if recomputed != row["hash"]:
                problems.append({"seq": row["seq"], "id": row["id"], "issue": "content_tampered"})
            prev = row["hash"]
            expected_seq += 1
        return {
            "workflow_id": workflow_id,
            "receipt_count": len(rows),
            "head_hash": prev,
            "ok": not problems,
            "problems": problems,
        }

    # -- internals --------------------------------------------------------- #
    def _compose(self, row: sqlite3.Row) -> Receipt:
        body = json.loads(row["body"])
        receipt = Receipt(
            id=row["id"],
            workflow_id=row["workflow_id"],
            node_id=row["node_id"],
            seq=row["seq"],
            subject=row["subject"],
            status=ReceiptStatus(row["status"]),
            snapshot=InputSnapshot.model_validate(body["snapshot"]),
            trace=ActionTrace.model_validate(body["trace"]),
            settlement=SettlementCondition.model_validate(body["settlement"]),
            prev_hash=row["prev_hash"],
            hash=row["hash"],
            created_at=datetime.fromisoformat(row["created_at"]),
        )
        receipt.verification = self.latest_verification(receipt.id)
        receipt.confirmations = self.list_confirmations(receipt.id)
        return receipt

    @staticmethod
    def _confirmation(row: sqlite3.Row) -> Confirmation:
        return Confirmation(
            id=row["id"],
            receipt_id=row["receipt_id"],
            check_id=row["check_id"],
            kind=row["kind"],
            status=row["status"],
            reason=row["reason"] or "",
            assigned_role=row["assigned_role"] or "reviewer",
            sla_hours=row["sla_hours"] or 24,
            created_at=datetime.fromisoformat(row["created_at"]),
            resolved_at=datetime.fromisoformat(row["resolved_at"]) if row["resolved_at"] else None,
            resolved_by=row["resolved_by"],
            note=row["note"] or "",
        )


def _hash_payload(
    *,
    receipt_id: str,
    workflow_id: str,
    node_id: str,
    seq: int,
    subject: str | None,
    snapshot: dict[str, Any],
    trace: dict[str, Any],
    settlement: dict[str, Any],
    prev_hash: str | None,
    created_at: str,
) -> dict[str, Any]:
    """Immutable slice of a receipt.

    Mutable lifecycle fields are excluded on purpose:

    * ``settlement.status`` / ``batch_id`` / ``paid_at`` / ``anchor_ref`` move as
      the receipt gets paid
    * ``settlement.amounts`` is derived from the payout spec (which *is* hashed)
      plus the action context, so it can be recomputed and must not be frozen here
    """
    spec = settlement.get("spec", {}) or {}
    return {
        "v": 1,
        "id": receipt_id,
        "workflow_id": workflow_id,
        "node_id": node_id,
        "seq": seq,
        "subject": subject,
        "snapshot": snapshot,
        "trace": trace,
        "payout": {"base_amount": spec.get("base_amount"), "currency": spec.get("currency"), "splits": spec.get("splits")},
        "prev_hash": prev_hash,
        "created_at": created_at,
    }
