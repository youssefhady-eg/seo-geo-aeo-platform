#!/usr/bin/env python3
"""Operator CLI for Phase B #6 unified reporting, snapshots, and deterministic alerts.

Calls internal worker modules directly when PG env vars are set, never prints secrets,
and never sends Telegram messages.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


def _cmd_report(args: argparse.Namespace) -> int:
    from worker.reporting import aggregator, formatters

    report = aggregator.build_site_report(args.site_id, tenant_id=args.tenant_id, days=args.days)
    if not report:
        print("Error: unknown or inactive site", file=sys.stderr)
        return 1
    if args.format == "telegram_preview":
        chunks = formatters.format_unified_report_html(report, lang=args.lang)
        print(json.dumps({"site_id": args.site_id, "chunks": chunks, "chunk_count": len(chunks)}, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    from worker.reporting import aggregator

    res = aggregator.create_site_snapshot(
        args.site_id, tenant_id=args.tenant_id, snapshot_kind=args.kind, days=args.days
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_evaluate(args: argparse.Namespace) -> int:
    from worker.alerts import evaluator

    res = evaluator.evaluate_site_alerts(
        args.site_id,
        tenant_id=args.tenant_id,
        dry_run=(not args.apply),
        take_snapshot=bool(args.take_snapshot),
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_seed_defaults(args: argparse.Namespace) -> int:
    from worker.alerts import rules
    from worker.reporting import repo

    site = repo.load_site_meta(args.site_id, tenant_id=args.tenant_id)
    if not site:
        print("Error: unknown or inactive site", file=sys.stderr)
        return 1
    res = rules.seed_default_rules(site["site_id"], site["tenant_id"])
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Phase B #6 Reporting & Alerts CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rep = sub.add_parser("report", help="Build unified read-only site report")
    p_rep.add_argument("--site-id", required=True)
    p_rep.add_argument("--tenant-id", default=None)
    p_rep.add_argument("--days", type=int, default=28)
    p_rep.add_argument("--format", choices=("json", "telegram_preview"), default="json")
    p_rep.add_argument("--lang", choices=("en", "ar"), default="en")
    p_rep.set_defaults(func=_cmd_report)

    p_snap = sub.add_parser("snapshot", help="Persist idempotent report snapshot & verified trends")
    p_snap.add_argument("--site-id", required=True)
    p_snap.add_argument("--tenant-id", default=None)
    p_snap.add_argument("--kind", choices=("daily", "weekly", "manual"), default="daily")
    p_snap.add_argument("--days", type=int, default=28)
    p_snap.set_defaults(func=_cmd_snapshot)

    p_eval = sub.add_parser("evaluate", help="Evaluate deterministic alert rules (dry-run by default)")
    p_eval.add_argument("--site-id", required=True)
    p_eval.add_argument("--tenant-id", default=None)
    p_eval.add_argument("--apply", action="store_true", help="Persist alert events & queued deliveries (no Telegram send)")
    p_eval.add_argument("--take-snapshot", action="store_true")
    p_eval.set_defaults(func=_cmd_evaluate)

    p_seed = sub.add_parser("seed-defaults", help="Seed 8 opt-in site alert rule templates (notify_telegram=false)")
    p_seed.add_argument("--site-id", required=True)
    p_seed.add_argument("--tenant-id", default=None)
    p_seed.set_defaults(func=_cmd_seed_defaults)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
