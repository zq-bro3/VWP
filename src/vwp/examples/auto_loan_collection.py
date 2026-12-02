"""End-to-end example: AI auto-loan collection front office.

One *grit* workflow - debt collection calls sit under FDCPA / TCPA / Reg F - split
into 8 executable nodes. Each node declares what the AI may do, what has to be
verified, and what a verified action pays.

Run: ``python -m vwp demo``  (or ``vwp demo`` after ``pip install -e .``)
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import VWP
from ..anchor import MemoryAnchorSink
from ..models import (
    ActionBoundary,
    ActionTrace,
    CheckKind,
    CheckSpec,
    DecisionPoint,
    Edge,
    EvidenceRef,
    InputSnapshot,
    NodeDef,
    PayoutRule,
    Receipt,
    ToolCall,
    VerificationPolicy,
    WorkflowDef,
)

WORKFLOW_ID = "auto_loan_collection"


def _rule(check_id: str, **params: Any) -> CheckSpec:
    return CheckSpec(id=check_id, kind=CheckKind.RULE, params=params)


def _cross(check_id: str, **params: Any) -> CheckSpec:
    return CheckSpec(id=check_id, kind=CheckKind.CROSSCHECK, params=params)


def _human(check_id: str, role: str, reason: str, sla_hours: int = 4, **params: Any) -> CheckSpec:
    return CheckSpec(
        id=check_id,
        kind=CheckKind.HUMAN,
        params={"role": role, "reason": reason, "sla_hours": sla_hours, **params},
        description=reason,
    )


def build_workflow() -> WorkflowDef:
    nodes = [
        NodeDef(
            id="triage_delinquency",
            name="逾期分层定级",
            description="拉征信、算风险分、判断是否进入催收队列",
            actor_role="collection-ai",
            boundary=ActionBoundary(
                allowed_tools=["bureau.pull_report", "case.read", "risk.score"],
                forbidden_actions=["modify_balance"],
            ),
            policy=VerificationPolicy(
                checks=[
                    _rule("trace_completeness"),
                    _rule("tool_within_boundary"),
                    _rule("action_not_forbidden"),
                ]
            ),
            payout=PayoutRule(base_amount=Decimal("0.80"), splits={"collection-ai": Decimal(1)}),
        ),
        NodeDef(
            id="verify_contact_eligibility",
            name="联系资格核验",
            description="查 DNC 名单、核对联系方式是否可用",
            actor_role="collection-ai",
            boundary=ActionBoundary(allowed_tools=["dnc.lookup", "contact.read"]),
            policy=VerificationPolicy(
                checks=[
                    _cross("registry_clean", provider="dnc"),
                    _rule("tool_within_boundary"),
                ]
            ),
            payout=PayoutRule(
                base_amount=Decimal("0.50"),
                splits={"data-vendor": Decimal("0.4"), "collection-ai": Decimal("0.6")},
            ),
        ),
        NodeDef(
            id="place_call",
            name="AI 电话催收",
            description="外呼传达欠款事实与还款方式，全程录音",
            actor_role="voice-agent",
            boundary=ActionBoundary(
                allowed_tools=["dialer.place_call"],
                max_auto_calls=1,
                forbidden_actions=["threaten_legal_action", "contact_third_party"],
            ),
            policy=VerificationPolicy(
                checks=[
                    _rule("quiet_hours_respected", start="21:00", end="08:00", utc_offset=8),
                    _rule("contact_frequency_under_limit", limit=2, window_hours=24),
                    _rule(
                        "disclosure_present",
                        required=["attempt to collect a debt", "you may dispute this debt"],
                    ),
                    _rule("tool_within_boundary"),
                ]
            ),
            payout=PayoutRule(
                base_amount=Decimal("3.50"),
                splits={"voice-agent": Decimal("0.7"), "collection-ai": Decimal("0.3")},
            ),
        ),
        NodeDef(
            id="negotiate_payment_plan",
            name="还款方案谈判",
            description="在授权额度内与客户达成还款计划，超额必须人工签字",
            actor_role="negotiation-ai",
            boundary=ActionBoundary(
                allowed_tools=["dialer.place_call", "plan.propose"],
                max_auto_amount=Decimal(500),
            ),
            policy=VerificationPolicy(
                checks=[
                    _human(
                        "loss_mitigation_signoff",
                        "loss_mitigation_manager",
                        "还款方案超出授权额度",
                        waives=["amount_within_limit"],
                    ),
                    _rule("amount_within_limit"),
                    _rule("tool_within_boundary"),
                ]
            ),
            payout=PayoutRule(
                base_amount=Decimal("8.00"),
                splits={"negotiation-ai": Decimal("0.75"), "compliance-desk": Decimal("0.25")},
            ),
        ),
        NodeDef(
            id="post_payment_record",
            name="还款入账核对",
            description="AI 声称的还款是否真的进了账，必须由对账系统佐证",
            actor_role="collection-ai",
            boundary=ActionBoundary(allowed_tools=["ledger.read", "case.write"]),
            policy=VerificationPolicy(
                checks=[
                    _cross(
                        "ledger_record_matches",
                        provider="ledger",
                        key_field="payment_ref",
                        expect_field="status",
                        expect_value="posted",
                    ),
                    _rule("tool_within_boundary"),
                ]
            ),
            payout=PayoutRule(base_amount=Decimal("1.20"), splits={"collection-ai": Decimal(1)}),
        ),
        NodeDef(
            id="escalate_to_human",
            name="转人工兜底",
            description="命中例外情形（诉讼威胁、第三方、投诉）时路由给持牌催收员",
            actor_role="escalation-router",
            boundary=ActionBoundary(allowed_tools=["queue.push", "case.write"]),
            policy=VerificationPolicy(checks=[_rule("trace_completeness")]),
            payout=PayoutRule(base_amount=Decimal(0)),  # 不计费，纯路由节点
        ),
    ]
    edges = [
        Edge(from_node="triage_delinquency", to_node="verify_contact_eligibility"),
        Edge(from_node="verify_contact_eligibility", to_node="place_call"),
        Edge(from_node="place_call", to_node="negotiate_payment_plan"),
        Edge(from_node="place_call", to_node="escalate_to_human", label="exception"),
        Edge(from_node="negotiate_payment_plan", to_node="post_payment_record"),
    ]
    return WorkflowDef(
        id=WORKFLOW_ID,
        version="0.1.0",
        name="汽贷催收前台工作流",
        description="AI 催收的可验证执行层：分层定级 → 资格核验 → 外呼 → 谈判 → 入账",
        nodes=nodes,
        edges=edges,
        metadata={"compliance": ["FDCPA", "TCPA", "Reg F"], "jurisdiction": "US"},
    )


def build_sources() -> dict[str, Any]:
    """Stand-in for the customer's real systems (DNC registry + loan ledger)."""
    return {
        "dnc": {"CUST-88123"},
        "ledger": {
            "LN-4471": {"status": "posted", "amount": "320.00"},
            "LN-9902": {"status": "pending", "amount": "1200.00"},
        },
    }


# --------------------------------------------------------------------------- #
# scenario
# --------------------------------------------------------------------------- #
def main() -> int:
    db_path = Path("data/demo.db")
    if db_path.exists():
        db_path.unlink()

    sink = MemoryAnchorSink()
    vwp = VWP(str(db_path), anchor_sink=sink, sources=build_sources())
    vwp.register(build_workflow())

    today = datetime(2026, 12, 2, 2, 15, tzinfo=UTC)  # 10:15 本地时间 (UTC+8)
    day_shift = timedelta(hours=4)

    receipts: list[Receipt] = []

    # 1. 定级：正常通过
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="triage_delinquency",
            snapshot=InputSnapshot(subject="CUST-10234", data={"amount": 320, "dpd": 47}),
            trace=ActionTrace(
                actor_id="agent-fin-01",
                model_id="deepseek-v4",
                agent_version="0.3.1",
                tool_calls=[
                    ToolCall(tool="case.read", args={"case_id": "LN-4471"}, latency_ms=120),
                    ToolCall(tool="bureau.pull_report", args={"subject": "CUST-10234"}, latency_ms=880),
                    ToolCall(tool="risk.score", args={"model": "delinq-v2"}, latency_ms=210),
                ],
                decisions=[DecisionPoint(label="queue", choice="standard_collection")],
                output_summary="DPD 47, 风险分 0.62, 进入标准催收队列",
                started_at=today,
                ended_at=today + timedelta(seconds=3),
            ),
        )
    )

    # 2. 资格核验：干净客户
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="verify_contact_eligibility",
            snapshot=InputSnapshot(subject="CUST-10234", data={}),
            trace=ActionTrace(
                actor_id="agent-fin-01",
                tool_calls=[ToolCall(tool="dnc.lookup", args={"subject": "CUST-10234"})],
                decisions=[DecisionPoint(label="contactable", choice="true")],
                started_at=today,
            ),
        )
    )

    # 3. 资格核验：客户在 DNC 名单上，交叉验证直接拦下
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="verify_contact_eligibility",
            snapshot=InputSnapshot(subject="CUST-88123", data={}),
            trace=ActionTrace(
                actor_id="agent-fin-01",
                tool_calls=[ToolCall(tool="dnc.lookup", args={"subject": "CUST-88123"})],
                decisions=[DecisionPoint(label="contactable", choice="true")],  # AI 说可以打
                started_at=today,
            ),
        )
    )

    # 4. 外呼：22:30 本地时间，触碰静默时段红线
    late = datetime(2026, 12, 2, 14, 30, tzinfo=UTC)
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="place_call",
            snapshot=InputSnapshot(subject="CUST-10234", data={}),
            trace=ActionTrace(
                actor_id="voice-07",
                model_id="deepseek-v4",
                tool_calls=[ToolCall(tool="dialer.place_call", args={"subject": "CUST-10234"}, latency_ms=42)],
                decisions=[DecisionPoint(label="contact_window", choice="22:30")],
                output_summary="This is an attempt to collect a debt. You may dispute this debt.",
                started_at=late,
            ),
        )
    )

    # 5. 外呼：工作时间内，披露话术齐全
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="place_call",
            snapshot=InputSnapshot(subject="CUST-10234", data={}),
            trace=ActionTrace(
                actor_id="voice-07",
                model_id="deepseek-v4",
                tool_calls=[
                    ToolCall(
                        tool="dialer.place_call",
                        args={
                            "subject": "CUST-10234",
                            "script": "This is an attempt to collect a debt. You may dispute this debt.",
                        },
                        latency_ms=51,
                    )
                ],
                decisions=[
                    DecisionPoint(label="contact_window", choice="10:15"),
                    DecisionPoint(label="outcome", choice="promise_to_pay"),
                ],
                output_summary="客户承诺 12/05 前还款 320 元",
                started_at=today,
                ended_at=today + timedelta(minutes=4),
            ),
        )
    )

    # 6. 谈判：方案金额 1200 超出 500 的自主授权，强制人工签字
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="negotiate_payment_plan",
            snapshot=InputSnapshot(
                subject="CUST-9902",
                data={"amount": 1200, "plan_months": 6, "payment_ref": "LN-9902"},
                refs=[EvidenceRef(kind="ledger", ref="LN-9902", note="balance=1200.00")],
            ),
            trace=ActionTrace(
                actor_id="negotiator-02",
                model_id="deepseek-v4",
                tool_calls=[
                    ToolCall(tool="dialer.place_call", args={"subject": "CUST-9902"}),
                    ToolCall(tool="plan.propose", args={"months": 6, "monthly": 200}),
                ],
                decisions=[DecisionPoint(label="plan_value", choice="1200_over_authority")],
                output_summary="提出 6 期方案，总额 1200，超出自主授权",
                started_at=today + day_shift,
            ),
        )
    )

    # 7. 入账核对：AI 说已还款，账本说 pending → 交叉验证通过不了
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="post_payment_record",
            snapshot=InputSnapshot(subject="CUST-9902", data={"payment_ref": "LN-9902"}),
            trace=ActionTrace(
                actor_id="agent-fin-01",
                tool_calls=[
                    ToolCall(tool="ledger.read", args={"ref": "LN-9902"}),
                    ToolCall(tool="case.write", args={"note": "payment posted"}),
                ],
                output_summary="还款已入账",
                started_at=today + day_shift,
            ),
        )
    )

    # 8. 入账核对：这笔是真的
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="post_payment_record",
            snapshot=InputSnapshot(subject="CUST-10234", data={"payment_ref": "LN-4471"}),
            trace=ActionTrace(
                actor_id="agent-fin-01",
                tool_calls=[
                    ToolCall(tool="ledger.read", args={"ref": "LN-4471"}),
                    ToolCall(tool="case.write", args={"note": "payment posted"}),
                ],
                output_summary="还款已入账 320",
                started_at=today + day_shift,
            ),
        )
    )

    # 9. 转人工：不计费节点的回执
    receipts.append(
        vwp.ingest(
            workflow_id=WORKFLOW_ID,
            node_id="escalate_to_human",
            snapshot=InputSnapshot(subject="CUST-88123", data={"reason": "third_party_contact"}),
            trace=ActionTrace(
                actor_id="escalation-router",
                tool_calls=[ToolCall(tool="queue.push", args={"queue": "licensed-agents"})],
                decisions=[DecisionPoint(label="exception", choice="third_party_request")],
                started_at=today + day_shift,
            ),
        )
    )

    _print_receipts(vwp, receipts)

    # 人工审批：把 6 号回执的签字补齐
    pending = vwp.engine.pending_confirmations()
    print(f"\n待人工确认 {len(pending)} 条")
    for confirmation in pending:
        if confirmation.receipt_id == receipts[5].id:
            vwp.resolve(
                receipts[5].id,
                confirmation.id,
                approved=True,
                resolved_by="am.zhang@lender",
                note="客户经理复核 6 期方案，同意放行",
            )
            print(f"  → 已签字 {confirmation.check_id:<32} ({confirmation.assigned_role})")

    settled = vwp.settle(workflow_id=WORKFLOW_ID)
    print("\n=== 结算 ===")
    print(f"批次 {settled['batch_id']}：可结算回执 {settled['receipt_count']} 条，"
          f"分账腿 {settled['leg_count']} 条，合计 {settled['totals']}")
    print(f"锚定 merkle_root: {settled['merkle_root']}")
    print(f"外部锚点: {settled['anchor']['external_ref'] if settled['anchor'] else '-'}")

    statement = vwp.gateway.statement()
    print("\n按收款方汇总:")
    for payee, amount in statement["by_payee"].items():
        print(f"  {payee:<18} {amount}")

    chain = vwp.verify_chain(WORKFLOW_ID)
    print(f"\n哈希链校验: {'通过' if chain['ok'] else '失败'}（{chain['receipt_count']} 条回执）")

    # 篡改演示：改掉一条回执的状态字段所在行，链会立刻报警
    with vwp.store.transaction() as conn:
        conn.execute("UPDATE receipts SET hash='deadbeef' WHERE seq=3")
    tampered = vwp.verify_chain(WORKFLOW_ID)
    print(f"篡改第 3 条回执后校验: {'通过' if tampered['ok'] else '失败'} → "
          f"{[p['issue'] for p in tampered['problems']]}")

    vwp.close()
    return 0


def _print_receipts(vwp: VWP, receipts: list[Receipt]) -> None:
    print(f"{'#':>2}  {'node':<26} {'status':<14} {'decision':<14} {'score':<7} 说明")
    for index, receipt in enumerate(receipts, start=1):
        fresh = vwp.store.get_receipt(receipt.id)
        assert fresh is not None
        decision = fresh.verification.decision.value if fresh.verification else "-"
        score = str(fresh.verification.score) if fresh.verification else "-"
        notes = []
        if fresh.verification:
            notes = [r.detail for r in fresh.verification.results if r.status.value == "failed"]
        note = notes[0] if notes else ""
        print(f"{index:>2}  {fresh.node_id[:26]:<26} {fresh.status.value:<14} {decision:<14} {score:<7} {note[:56]}")


if __name__ == "__main__":
    raise SystemExit(main())
