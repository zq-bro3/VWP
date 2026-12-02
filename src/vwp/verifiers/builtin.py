"""Built-in verification checks.

These are deliberately generic but shaped by real regulatory friction
(FDCPA / TCPA / Reg F style): quiet hours, contact frequency caps, required
disclosures, amount ceilings, and cross-checks against an independent ledger or
do-not-contact registry.

Register your own:

    from vwp.verifiers import rule, CheckOutcome

    @rule("my_state_license_valid")
    def _(ctx):
        return CheckOutcome.ok()
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from typing import Any

from ..models import EvidenceRef
from .base import CheckContext, CheckOutcome, crosscheck, rule


# --------------------------------------------------------------------------- #
# rules - deterministic policy code
# --------------------------------------------------------------------------- #
@rule("tool_within_boundary")
def tool_within_boundary(ctx: CheckContext) -> CheckOutcome:
    allowed = set(ctx.node.boundary.allowed_tools)
    if not allowed:
        return CheckOutcome.ok("no tool whitelist configured")
    used = set(ctx.trace.tools_used)
    extra = sorted(used - allowed)
    if extra:
        return CheckOutcome.fail(f"tools outside boundary: {extra}")
    return CheckOutcome.ok(f"{len(used)} tool calls, all within boundary")


@rule("action_not_forbidden")
def action_not_forbidden(ctx: CheckContext) -> CheckOutcome:
    forbidden = set(ctx.node.boundary.forbidden_actions)
    if not forbidden:
        return CheckOutcome.ok("no forbidden actions configured")
    hit = [d.label for d in ctx.trace.decisions if d.label in forbidden or d.choice in forbidden]
    if hit:
        return CheckOutcome.fail(f"forbidden actions taken: {hit}")
    return CheckOutcome.ok()


@rule("amount_within_limit")
def amount_within_limit(ctx: CheckContext) -> CheckOutcome:
    limit = ctx.node.boundary.max_auto_amount
    raw = ctx.data.get(ctx.param("amount_field", "amount"))
    if raw is None:
        return CheckOutcome.ok("no amount in context")
    amount = Decimal(str(raw))
    if limit is None:
        return CheckOutcome.ok(f"amount={amount}, no ceiling configured")
    if amount > Decimal(limit):
        return CheckOutcome.fail(f"amount {amount} exceeds auto ceiling {limit}")
    return CheckOutcome.ok(f"amount {amount} <= {limit}")


@rule("quiet_hours_respected")
def quiet_hours_respected(ctx: CheckContext) -> CheckOutcome:
    """No outbound contact inside the restricted window (local time)."""
    start = str(ctx.param("start", "21:00"))
    end = str(ctx.param("end", "08:00"))
    offset = int(ctx.param("utc_offset", 8))
    moment = ctx.trace.started_at or ctx.snapshot.captured_at
    local = moment + timedelta(hours=offset)
    hhmm = local.strftime("%H:%M")

    def minutes(value: str) -> int:
        h, m = value.split(":")
        return int(h) * 60 + int(m)

    now_m, start_m, end_m = minutes(hhmm), minutes(start), minutes(end)
    inside = (start_m <= now_m or now_m < end_m) if start_m > end_m else (start_m <= now_m < end_m)
    if inside:
        return CheckOutcome.fail(f"contact at {hhmm} local time falls inside quiet hours {start}-{end}")
    return CheckOutcome.ok(f"contact at {hhmm} local time outside {start}-{end}")


@rule("contact_frequency_under_limit")
def contact_frequency_under_limit(ctx: CheckContext) -> CheckOutcome:
    """Count prior receipts for the same subject inside the rolling window."""
    limit = int(ctx.param("limit", 2))
    window_hours = int(ctx.param("window_hours", 24))
    if ctx.store is None or ctx.snapshot.subject is None:
        return CheckOutcome.ok("no store or subject, frequency check skipped")
    since = ctx.now - timedelta(hours=window_hours)
    prior = ctx.store.count_receipts(
        workflow_id=ctx.workflow.id,
        node_id=str(ctx.param("count_node") or ctx.node.id),
        subject=ctx.snapshot.subject,
        since=since,
    )
    if prior >= limit:
        return CheckOutcome.fail(f"{prior} prior contacts in {window_hours}h, limit {limit}")
    return CheckOutcome.ok(f"{prior} prior contacts in {window_hours}h, limit {limit}")


@rule("disclosure_present")
def disclosure_present(ctx: CheckContext) -> CheckOutcome:
    """Every required phrase must appear in the outbound content or tool args."""
    required: list[str] = list(ctx.param("required", []))
    if not required:
        return CheckOutcome.ok("no disclosure configured")
    haystack = " ".join(
        [ctx.trace.output_summary]
        + [f"{k}={v}" for call in ctx.trace.tool_calls for k, v in call.args.items()]
    ).lower()
    missing = [phrase for phrase in required if phrase.lower() not in haystack]
    if missing:
        return CheckOutcome.fail(f"missing required disclosure: {missing}")
    return CheckOutcome.ok(f"{len(required)} disclosures present")


@rule("trace_completeness")
def trace_completeness(ctx: CheckContext) -> CheckOutcome:
    if not ctx.trace.tool_calls:
        return CheckOutcome.fail("empty action trace: no tool calls recorded")
    failed = [c.tool for c in ctx.trace.tool_calls if c.status != "ok"]
    if failed:
        return CheckOutcome.fail(f"tool calls reported non-ok status: {failed}")
    unlabeled = [d for d in ctx.trace.decisions if not d.label]
    if unlabeled:
        return CheckOutcome.fail("decision points missing labels")
    return CheckOutcome.ok(f"{len(ctx.trace.tool_calls)} calls, {len(ctx.trace.decisions)} decisions")


# --------------------------------------------------------------------------- #
# crosschecks - independent corroboration
# --------------------------------------------------------------------------- #
@crosscheck("ledger_record_matches")
def ledger_record_matches(ctx: CheckContext) -> CheckOutcome:
    """Does an independent ledger say the same thing the AI claims?

    Sources are injected by the caller: ``sources["ledger"]`` maps a reference
    key to a record dict.
    """
    provider = ctx.param("provider", "ledger")
    ledger: dict[str, Any] = ctx.sources.get(provider) or {}
    key_field = str(ctx.param("key_field", "payment_ref"))
    key = ctx.data.get(key_field) or ctx.param("key")
    expect_field = str(ctx.param("expect_field", "status"))
    expect_value = ctx.param("expect_value", "posted")
    if key is None:
        return CheckOutcome.fail(f"no {key_field} in context to cross-check")
    record = ledger.get(str(key))
    if record is None:
        return CheckOutcome.fail(f"{provider} has no record for {key_field}={key}")
    actual = record.get(expect_field)
    evidence = [
        EvidenceRef(kind=provider, ref=f"{key_field}:{key}", note=f"{expect_field}={actual}"),
    ]
    if str(actual).lower() != str(expect_value).lower():
        return CheckOutcome.fail(f"{provider} says {expect_field}={actual}, expected {expect_value}", evidence)
    return CheckOutcome.ok(f"{provider} confirms {expect_field}={actual}", evidence)


@crosscheck("registry_clean")
def registry_clean(ctx: CheckContext) -> CheckOutcome:
    """Subject must not appear in a suppression registry (DNC, blocklist, ...)."""
    provider = ctx.param("provider", "dnc")
    registry = ctx.sources.get(provider) or set()
    subject = ctx.snapshot.subject
    if subject is None:
        return CheckOutcome.fail("no subject to check against registry")
    hits = subject in registry or str(subject) in {str(x) for x in registry}
    evidence = [EvidenceRef(kind=provider, ref=str(subject), note="hit" if hits else "clean")]
    if hits:
        return CheckOutcome.fail(f"subject {subject} is on the {provider} registry", evidence)
    return CheckOutcome.ok(f"subject {subject} not on {provider}", evidence)


@crosscheck("document_hash_matches")
def document_hash_matches(ctx: CheckContext) -> CheckOutcome:
    """A referenced artifact must hash to the expected value."""
    from ..canonical import sha256_hex

    ref = ctx.data.get(str(ctx.param("ref_field", "document_ref"))) or ctx.param("ref")
    expected = ctx.param("expected_hash")
    if ref is None:
        return CheckOutcome.fail("no document_ref in context")
    docs: dict[str, str] = ctx.sources.get(str(ctx.param("provider", "documents"))) or {}
    actual = docs.get(str(ref))
    if actual is None:
        return CheckOutcome.fail(f"artifact {ref} not found in document store")
    if expected and sha256_hex(actual) != expected and actual != expected:
        return CheckOutcome.fail(f"artifact {ref} hash mismatch")
    for evidence_ref in ctx.snapshot.refs:
        if evidence_ref.ref == ref and evidence_ref.value_hash:
            return CheckOutcome.ok(f"artifact {ref} hash verified", [evidence_ref])
    return CheckOutcome.ok(f"artifact {ref} present")
