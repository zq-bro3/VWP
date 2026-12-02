"""CLI: ``vwp serve`` / ``vwp demo`` / ``vwp verify`` / ``vwp receipts``."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from . import VWP
from .anchor import FileAnchorSink


def _serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .api import create_app

    runtime = VWP(args.db, anchor_sink=FileAnchorSink(args.anchor_file))
    app = create_app(runtime)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def _demo(args: argparse.Namespace) -> int:
    from .examples.auto_loan_collection import main as run_demo

    return run_demo()


def _verify(args: argparse.Namespace) -> int:
    runtime = VWP(args.db)
    workflows = [args.workflow] if args.workflow else [w["id"] for w in runtime.adapter.list()]
    if not workflows:
        print("no workflows registered", file=sys.stderr)
        return 1
    failed = 0
    for workflow_id in workflows:
        report = runtime.verify_chain(workflow_id)
        mark = "OK  " if report["ok"] else "FAIL"
        print(f"[{mark}] {workflow_id}: {report['receipt_count']} receipts, head={str(report['head_hash'])[:16]}…")
        for problem in report["problems"]:
            print(f"        - seq {problem['seq']} {problem['issue']}")
            failed += 1
    return 1 if failed else 0


def _receipts(args: argparse.Namespace) -> int:
    runtime = VWP(args.db)
    rows = runtime.store.list_receipts(workflow_id=args.workflow, status=args.status, limit=args.limit)
    if not rows:
        print("no receipts")
        return 0
    print(f"{'seq':>4}  {'node':<28} {'status':<14} {'decision':<14} {'score':<7} hash")
    for receipt in rows:
        decision = receipt.verification.decision.value if receipt.verification else "-"
        score = str(receipt.verification.score) if receipt.verification else "-"
        print(
            f"{receipt.seq:>4}  {receipt.node_id[:28]:<28} {receipt.status.value:<14} {decision:<14}"
            f" {score:<7} {receipt.hash[:12]}…"
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="vwp", description="Verifiable Workflow Protocol")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", help="run the HTTP API")
    serve.add_argument("--db", default="data/vwp.db")
    serve.add_argument("--anchor-file", default="data/anchors.jsonl")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--log-level", default="info")
    serve.set_defaults(func=_serve)

    demo = sub.add_parser("demo", help="run the end-to-end auto-loan collection demo")
    demo.set_defaults(func=_demo)

    verify = sub.add_parser("verify", help="verify the receipt hash chain")
    verify.add_argument("--db", default="data/vwp.db")
    verify.add_argument("--workflow", default=None)
    verify.set_defaults(func=_verify)

    receipts = sub.add_parser("receipts", help="list receipts")
    receipts.add_argument("--db", default="data/vwp.db")
    receipts.add_argument("--workflow", default=None)
    receipts.add_argument("--status", default=None)
    receipts.add_argument("--limit", type=int, default=50)
    receipts.set_defaults(func=_receipts)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args: Any = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
