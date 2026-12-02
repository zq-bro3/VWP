"""Canonical serialization and hashing.

Everything that ends up inside an Execution Receipt hash must go through
``canonical_bytes`` so that two structurally equal payloads always produce the
same digest, regardless of key order, whitespace or Decimal formatting.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any


def _fallback(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        # Normalize so 1.0 and 1.00 hash identically.
        return format(value.normalize(), "f")
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    if isinstance(value, bytes):
        return value.hex()
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    raise TypeError(f"value of type {type(value)!r} is not canonicalizable")


def canonical_bytes(obj: Any) -> bytes:
    """Deterministic JSON encoding: sorted keys, no whitespace, UTF-8."""
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_fallback,
    ).encode("utf-8")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def digest(obj: Any) -> str:
    """sha256 over the canonical form of ``obj``."""
    return sha256_hex(canonical_bytes(obj))


def merkle_root(leaves: list[str]) -> str:
    """Merkle root over a list of hex digests.

    An odd node at any level is promoted to the next level unchanged (the same
    convention Bitcoin uses), so the root is stable for a given leaf order.
    """
    if not leaves:
        return sha256_hex(b"")
    level = [bytes.fromhex(leaf) for leaf in leaves]
    while len(level) > 1:
        nxt: list[bytes] = []
        for i in range(0, len(level) - 1, 2):
            nxt.append(hashlib.sha256(level[i] + level[i + 1]).digest())
        if len(level) % 2 == 1:
            nxt.append(level[-1])
        level = nxt
    return level[0].hex()


def verify_merkle_root(leaves: list[str], root: str) -> bool:
    return merkle_root(leaves) == root
