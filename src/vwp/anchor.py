"""Anchor sinks - where a merkle root leaves the system.

Everything else in VWP is off-chain on purpose: verification is chatty, needs
human latency, and would be strangled by gas costs. Only the *root* of a settled
batch goes out, so a downstream auditor can re-derive every receipt hash and
prove nothing was rewritten.

Wire a real chain here (e.g. an ERC-8183 style evaluator contract or an L2
calldata anchor). The interface is one method.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class AnchorSink(Protocol):
    name: str

    def submit(self, merkle_root: str, payload: dict[str, Any]) -> str:
        """Anchor the root; return an external reference string."""
        ...


class NoopAnchorSink:
    """Records nothing outside the database. Fine for local dev."""

    name = "noop"

    def submit(self, merkle_root: str, payload: dict[str, Any]) -> str:
        return "noop"


class MemoryAnchorSink:
    name = "memory"

    def __init__(self) -> None:
        self.entries: list[dict[str, Any]] = []

    def submit(self, merkle_root: str, payload: dict[str, Any]) -> str:
        self.entries.append({"merkle_root": merkle_root, **payload})
        return f"memory:{len(self.entries)}"


class FileAnchorSink:
    """Append-only JSONL ledger. Simulates a public anchor for demos."""

    name = "file"

    def __init__(self, path: str | Path = "data/anchors.jsonl") -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def submit(self, merkle_root: str, payload: dict[str, Any]) -> str:
        existing = 0
        if self.path.exists():
            existing = sum(1 for _ in self.path.open("r", encoding="utf-8"))
        record = {"seq": existing + 1, "merkle_root": merkle_root, **payload}
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        return f"file:{self.path.as_posix()}#{existing + 1}"

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        with self.path.open("r", encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]
