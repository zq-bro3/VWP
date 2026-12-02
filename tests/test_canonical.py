from __future__ import annotations

from decimal import Decimal

from vwp.canonical import canonical_bytes, digest, merkle_root, verify_merkle_root


def test_key_order_does_not_matter() -> None:
    a = {"b": 1, "a": {"z": [1, 2], "y": Decimal("1.50")}}
    b = {"a": {"y": Decimal("1.5"), "z": [1, 2]}, "b": 1}
    assert canonical_bytes(a) == canonical_bytes(b)
    assert digest(a) == digest(b)


def test_unicode_is_not_escaped() -> None:
    payload = {"name": "催收"}
    assert "催收".encode() in canonical_bytes(payload)


def test_digest_changes_when_content_changes() -> None:
    assert digest({"amount": "100"}) != digest({"amount": "100.01"})


def test_merkle_root_is_deterministic_and_order_sensitive() -> None:
    leaves = [digest({"i": i}) for i in range(5)]
    assert merkle_root(leaves) == merkle_root(list(leaves))
    assert merkle_root(leaves) != merkle_root(list(reversed(leaves)))
    assert verify_merkle_root(leaves, merkle_root(leaves))
    assert not verify_merkle_root(leaves, "00" * 32)


def test_merkle_handles_odd_and_empty() -> None:
    assert merkle_root([]) == merkle_root([])
    single = [digest({"i": 1})]
    assert merkle_root(single) == single[0]
