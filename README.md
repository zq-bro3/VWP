# VWP · Verifiable Workflow Protocol

**可验证工作流协议。** 目的不是让 AI「做完」一个任务，而是让 AI 的每一次实质性介入都留下可被独立验证的执行痕迹，并让这个痕迹成为结算凭据。

适合那些真实业务里定义不清、例外频发、必须有人兜底的工作流（催收、理赔、建筑许可、医疗账单对账）。干净的可一键定义任务不需要它，那是通用 Agent 的地盘。

---

## 核心原语：Execution Receipt（执行回执）

系统里最重要的对象不是 Agent，不是 Task，也不是 Payment，而是回执。一条回执绑定四样东西：

| 绑定 | 字段 | 回答的问题 |
|---|---|---|
| 输入快照 | `snapshot` | AI 动手时看到了什么（数据、规则版本、上游引用） |
| 动作轨迹 | `trace` | AI 实际做了什么（工具调用序列 + 关键决策点，不是推理链） |
| 验证锚点 | `verification` | 这个动作被确认到什么程度（规则／人工／交叉验证） |
| 结算条件 | `settlement` | 满足什么条件才给谁付多少钱，怎么分 |

回执一旦写入就是哈希链上的一节：`hash = sha256(回执内容 + prev_hash)`。内容字段进去以后算不出别的值；状态流转（待签字 → 已验证 → 已结算）单独记账，所以回执的**内容指纹终身不变**，生命周期仍然全程可审计。

```python
Receipt(
    id="rcp_...", seq=5, prev_hash="…", hash="…",
    snapshot=InputSnapshot(...),     # 看到了什么
    trace=ActionTrace(...),          # 做了什么
    verification=VerificationAnchor(...),  # 怎么被确认
    settlement=SettlementCondition(...),   # 付给谁多少
)
```

## 三层架构

```
            ┌──────────────────────────── 客户已有业务系统 ────────────────────────────┐
            │  催收工作台 / 理赔系统 / 许可审批 …                                        │
            └───────────────────────────────┬──────────────────────────────────────────┘
                                            │ 节点定义 + 动作上报
   Layer 1  Workflow Adapter  ──────────────┴──────────────  节点图谱、AI 行动边界、强制人工阈值
                                            │
   Layer 2  Receipt Engine    ─────────────┬──────────────  三类验证策略 → 生成不可篡改回执
                                            │
   Layer 3  Settlement Gateway ────────────┴──────────────  按回执分润拆账 + merkle 锚定
```

**Layer 1 · 工作流适配层**（`adapter.py`）
不重建客户的业务系统，只为一条已有工作流建「可执行节点图谱」。每个节点声明三件事：AI 可以调用哪些工具（`allowed_tools`）、哪些动作绝对禁止（`forbidden_actions`）、多大金额或多高风险必须转人工（`max_auto_amount` / `require_human_when`）。节点之间是 DAG，注册时校验不能成环。

**Layer 2 · 回执引擎**（`engine.py` + `verifiers/`）
动作进来后跑三路验证：

- `rule` — 确定性规则（静默时段、外呼频次、话术披露、金额上限），代码即策略
- `crosscheck` — 独立数据源佐证（账本说这笔还款是 `posted` 还是 `pending`、客户是否在 DNC 名单）
- `human` — 人工签字，异步，回执先停在 `pending_human`

判定顺序固定：**边界越界一票否决（人工签不回来）→ 有人工待签则挂起 → 阻断项失败则驳回 → 加权分达标则通过**。

**Layer 3 · 结算网关**（`settlement.py` + `anchor.py`）
只结算 `verified` 且金额大于 0 的回执，按节点预定义比例拆到多个执行方，同一回执重复结算幂等。批次内所有回执哈希取 merkle root，交给 `AnchorSink` 出系统（本地 JSONL / 内存 / 你接的链）。链上只放根，验证逻辑全在链下——不让 grit 工作流被 gas 和 TPS 绑架。

## 快速开始

```bash
python -m venv .venv
.venv/Scripts/activate          # Windows；macOS/Linux 用 source .venv/bin/activate
pip install -e ".[dev]"

vwp demo                        # 跑完整的汽贷催收工作流（9 条回执 + 结算 + 篡改演示）
pytest -q                       # 32 个测试
vwp serve --db data/vwp.db      # http://127.0.0.1:8000/docs
```

`vwp demo` 的输出就是一个完整的商业闭环：

```
 #  node                       status         decision       score   说明
 1  triage_delinquency         verified       verified       1.0000
 2  verify_contact_eligibility verified       verified       1.0000
 3  verify_contact_eligibility rejected       rejected       0.5000  subject CUST-88123 is on the dnc registry
 4  place_call                 rejected       rejected       0.7500  contact at 22:30 local time falls inside quiet hours
 5  place_call                 verified       verified       1.0000
 6  negotiate_payment_plan     pending_human  pending_human  0.2500  amount 1200 exceeds auto ceiling 500
 7  post_payment_record        rejected       rejected       0.5000  ledger says status=pending, expected posted
 8  post_payment_record        verified       verified       1.0000
 9  escalate_to_human          verified       verified       1.0000

=== 结算 ===  5 条回执 / 8 条分账腿 / 合计 14.00 CNY
按收款方：collection-ai 3.35  voice-agent 2.45  negotiation-ai 6.00  compliance-desk 2.00  data-vendor 0.20
哈希链校验: 通过（9 条回执）
篡改第 3 条回执后校验: 失败 → ['content_tampered', 'prev_hash_mismatch']
```

## 定义一条工作流

```python
from decimal import Decimal
from vwp import VWP
from vwp.models import (
    ActionBoundary, ActionTrace, CheckKind, CheckSpec, InputSnapshot,
    NodeDef, PayoutRule, ToolCall, VerificationPolicy, WorkflowDef,
)

vwp = VWP("data/vwp.db", sources={"dnc": {"CUST-88123"}, "ledger": {"LN-1": {"status": "posted"}}})

vwp.register(WorkflowDef(
    id="collection",
    nodes=[NodeDef(
        id="place_call",
        name="AI 电话催收",
        boundary=ActionBoundary(
            allowed_tools=["dialer.place_call"],
            max_auto_calls=1,
            require_human_when=["threaten_legal_action"],
        ),
        policy=VerificationPolicy(checks=[
            CheckSpec(id="quiet_hours_respected", kind=CheckKind.RULE,
                      params={"start": "21:00", "end": "08:00", "utc_offset": 8}),
            CheckSpec(id="contact_frequency_under_limit", kind=CheckKind.RULE,
                      params={"limit": 2, "window_hours": 24}),
            CheckSpec(id="registry_clean", kind=CheckKind.CROSSCHECK, params={"provider": "dnc"}),
            CheckSpec(id="supervisor_signoff", kind=CheckKind.HUMAN,
                      params={"role": "compliance_officer", "reason": "高风险外呼", "sla_hours": 4}),
        ]),
        payout=PayoutRule(base_amount=Decimal("3.50"),
                          splits={"voice-agent": Decimal("0.7"), "collection-ai": Decimal("0.3")}),
    )],
))

receipt = vwp.ingest(
    workflow_id="collection", node_id="place_call",
    snapshot=InputSnapshot(subject="CUST-10234", data={}),
    trace=ActionTrace(
        actor_id="voice-07", model_id="deepseek-v4",
        tool_calls=[ToolCall(tool="dialer.place_call", args={"subject": "CUST-10234"})],
        output_summary="This is an attempt to collect a debt.",
    ),
)

if receipt.status == "pending_human":
    vwp.resolve(receipt.id, receipt.confirmations[0].id, approved=True, resolved_by="am.zhang")

print(vwp.settle(workflow_id="collection")["totals"])   # {'CNY': '3.50'}
```

## 扩展验证策略

规则和交叉验证都是普通函数，注册即生效，不需要动引擎：

```python
from vwp.verifiers import CheckOutcome, rule, crosscheck

@rule("state_license_valid")
def _(ctx):
    lic = ctx.data.get("agent_license")
    return CheckOutcome.ok(f"license {lic} valid") if lic in ctx.sources.get("licenses", set()) \
        else CheckOutcome.fail(f"license {lic} not active in {ctx.data.get('state')}")

@crosscheck("bank_cleared")
def _(ctx):
    tx = ctx.sources["bank"].get(ctx.data["tx_ref"])
    return CheckOutcome.ok("cleared") if tx and tx["status"] == "cleared" \
        else CheckOutcome.fail(f"bank says {tx and tx['status']}")
```

人工签字可以**豁免**指定阻断项（比如经理批准超授权还款方案），豁免会以 `skipped` 记在回执里，不可悄悄消失：

```python
CheckSpec(id="manager_signoff", kind=CheckKind.HUMAN,
          params={"role": "manager", "reason": "超授权", "waives": ["amount_within_limit"]})
```

## HTTP API

| 方法 | 路径 | 作用 |
|---|---|---|
| POST | `/workflows` | 注册工作流（校验 DAG + 检查项是否存在） |
| GET | `/workflows/{id}/graph` | 节点图谱与拓扑序 |
| POST | `/workflows/{id}/receipts` | 上报一次 AI 动作，返回回执 |
| GET | `/receipts` `/receipts/{id}` `/receipts/{id}/events` | 查询回执与事件流水 |
| GET | `/confirmations?role=` | 待人工签字队列 |
| POST | `/receipts/{id}/confirmations/{cid}` | 签字（`approved` / 拒绝） |
| POST | `/settlement/run` | 结算（支持 `dry_run` 预览） |
| GET | `/settlement/statement` | 分账对账单 |
| GET | `/audit/chain/{workflow_id}` | 哈希链完整性校验 |
| GET | `/audit/anchors` | 已锚定的 merkle root |

```bash
curl -X POST localhost:8000/workflows/collection/receipts -H 'content-type: application/json' -d '{
  "node_id": "place_call", "subject": "CUST-10234",
  "tool_calls": [{"tool": "dialer.place_call", "args": {"subject": "CUST-10234"}}],
  "output_summary": "This is an attempt to collect a debt.",
  "data": {"contact_window": "10:15"}
}'
```

## 目录结构

```
src/vwp/
  models.py        # 全部数据模型（回执四绑定、节点定义、策略）
  canonical.py     # 规范化 JSON + sha256 + merkle
  store.py         # SQLite：append-only 回执链、事件、签字、分账、锚点
  adapter.py       # Layer 1 节点图谱与边界判定
  engine.py        # Layer 2 回执引擎（验证编排与判定）
  verifiers/       # 可插拔规则（builtin.py 里 7 条规则 + 3 条交叉验证）
  settlement.py    # Layer 3 结算网关
  anchor.py        # 锚定出口（Noop / Memory / File，可换链）
  api/app.py       # FastAPI
  cli.py           # vwp serve / demo / verify / receipts
  examples/auto_loan_collection.py   # 汽贷催收端到端示例
tests/             # 32 个测试：规范化、引擎判定、哈希链、结算幂等、API
```

## 设计取舍

**为什么链下验证、链上只锚定。** 验证要打电话给人、查外部账本、等签字，延迟以小时计；把这些塞进链上合约等于自杀。链上只承担一件事：证明这批回执的哈希根没被改过。审计方拿到根 + 回执原文就能自己重算。

**为什么按回执付费而不是按任务付费。** 一条工作流里可能有四个 AI 供应商（初审、沟通、记录、路由）。任务级的笼统打分无法拆账，回执级可以：谁产出可验证动作，谁拿钱。demo 里 5 条回执拆成 8 条分账腿。

**不可篡改的边界在哪。** 回执内容（快照、轨迹、计价规则、链上位置）进哈希；`settlement.status`、`paid_at`、`amounts` 这类派生字段不进——否则一次结算就会把整条链校验打穿。这是取舍，写在 `store._hash_payload` 里，改之前先想清楚。

**边界越界不可豁免。** 工具越权、禁止动作、外呼次数超限属于硬拦截，人工签不回来；超授权金额属于「可裁量」，经理签字可豁免。这条分界线决定了风险会不会被内部消化掉。

## 当前状态

已实现：三层骨架、回执哈希链、7 条内置规则 + 3 条交叉验证、人工签字与豁免、分账结算与幂等、merkle 锚定、HTTP API、端到端示例、测试。

还没做（故意留着）：

- [ ] 真实链锚定适配器（ERC-8183 风格评估合约 / L2 calldata）
- [ ] 回执签名（Ed25519，供应商私钥签，网关验）
- [ ] Postgres / 多租户与工作流版本迁移
- [ ] 验证策略图谱：从历史回执里统计哪些节点最常需要人工介入，把「地图」变成资产
- [ ] 前端签字台与审计视图

## License

MIT
