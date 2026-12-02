"""Verification primitives.

A verifier is a plain callable ``(CheckContext) -> CheckOutcome``. Three flavours
exist and they differ in *who* answers:

* ``rule``       - deterministic policy code (did it touch a red line?)
* ``crosscheck`` - an independent data source (can the claim be corroborated?)
* ``human``      - a signed confirmation (does a human accept this?)

``rule`` and ``crosscheck`` run inline at ingest time. ``human`` is never inline:
the engine parks the receipt in ``pending_human`` and resumes when someone signs.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..models import (
    ActionTrace,
    CheckSpec,
    EvidenceRef,
    InputSnapshot,
    NodeDef,
    WorkflowDef,
    utcnow,
)


@dataclass
class CheckContext:
    workflow: WorkflowDef
    node: NodeDef
    snapshot: InputSnapshot
    trace: ActionTrace
    spec: CheckSpec
    store: Any = None
    sources: dict[str, Any] = field(default_factory=dict)
    now: datetime = field(default_factory=utcnow)
    data: dict[str, Any] = field(default_factory=dict)

    @property
    def params(self) -> dict[str, Any]:
        return self.spec.params

    def param(self, key: str, default: Any = None) -> Any:
        return self.params.get(key, default)

    def subject(self) -> str | None:
        return self.snapshot.subject

    def channel_kind(self) -> str:
        return str(self.data.get("channel") or self.param("channel") or "")


@dataclass
class CheckOutcome:
    passed: bool
    detail: str = ""
    evidence: list[EvidenceRef] = field(default_factory=list)

    @classmethod
    def ok(cls, detail: str = "ok", evidence: list[EvidenceRef] | None = None) -> CheckOutcome:
        return cls(True, detail, evidence or [])

    @classmethod
    def fail(cls, detail: str, evidence: list[EvidenceRef] | None = None) -> CheckOutcome:
        return cls(False, detail, evidence or [])


Verifier = Callable[[CheckContext], CheckOutcome]

RULES: dict[str, Verifier] = {}
CROSSCHECKS: dict[str, Verifier] = {}


def rule(check_id: str) -> Callable[[Verifier], Verifier]:
    def decorator(fn: Verifier) -> Verifier:
        if check_id in RULES:
            raise ValueError(f"rule {check_id!r} already registered")
        RULES[check_id] = fn
        return fn

    return decorator


def crosscheck(check_id: str) -> Callable[[Verifier], Verifier]:
    def decorator(fn: Verifier) -> Verifier:
        if check_id in CROSSCHECKS:
            raise ValueError(f"crosscheck {check_id!r} already registered")
        CROSSCHECKS[check_id] = fn
        return fn

    return decorator


def get_rule(check_id: str) -> Verifier:
    try:
        return RULES[check_id]
    except KeyError:
        raise KeyError(f"unknown rule {check_id!r}; registered: {sorted(RULES)}") from None


def get_crosscheck(check_id: str) -> Verifier:
    try:
        return CROSSCHECKS[check_id]
    except KeyError:
        raise KeyError(f"unknown crosscheck {check_id!r}; registered: {sorted(CROSSCHECKS)}") from None


def register_from(module: Any) -> None:
    """Import a module for its import-time side effects (registration)."""
    if isinstance(module, str):
        __import__(module)
