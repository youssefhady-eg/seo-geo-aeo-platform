#!/usr/bin/env python3
"""Offline Common Crawl backfill CLI (run via: uv run --with duckdb python scripts/backlink_cc_backfill.py ...)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.backlinks.cc_backfill import extract_cc_webgraph


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract focused vertical backlink subgraph from Common Crawl webgraph.")
    parser.add_argument("--snapshot", required=True, help="Snapshot ID (e.g. CC-MAIN-2026-10)")
    parser.add_argument("--vertices", required=True, help="Path to host-vertices.txt.gz")
    parser.add_argument("--edges", required=True, help="Path to host-edges.txt.gz")
    parser.add_argument("--site-id", required=True, help="Target site UUID")
    parser.add_argument("--domain", required=True, help="Target site domain")
    parser.add_argument("--competitors", default="", help="Comma-separated competitor domains")
    parser.add_argument("--data-dir", default="data/backlinks", help="Output directory (gitignored)")
    parser.add_argument("--max-referring-hosts", type=int, default=5000)
    parser.add_argument("--max-subgraph-edges", type=int, default=100_000)
    parser.add_argument("--keep-snapshots", type=int, default=2)
    parser.add_argument("--with-wat", action="store_true", help="Reserved flag for optional WAT URL-level enrichment")
    parser.add_argument("--load-pg", action="store_true", help="Seed discovered referring hosts into crawl_frontier")
    parser.add_argument("--recompute-authority", action="store_true", help="Recompute Boost&Rank Authority from .jsonl.gz")
    args = parser.parse_args()

    competitors = [c.strip() for c in args.competitors.split(",") if c.strip()]
    summary = extract_cc_webgraph(
        snapshot_id=args.snapshot,
        vertices_path=args.vertices,
        edges_path=args.edges,
        site_id=args.site_id,
        domain=args.domain,
        competitors=competitors,
        data_dir=args.data_dir,
        max_referring_hosts=args.max_referring_hosts,
        max_subgraph_edges=args.max_subgraph_edges,
        keep_snapshots=args.keep_snapshots,
    )

    if args.load_pg or args.recompute_authority:
        from worker import store
        from worker.backlinks import authority, frontier

        site = store.load_site(args.site_id)
        if site is None:
            print(json.dumps({"error": "Unknown or inactive site_id"}))
            return 1
        if args.load_pg:
            seed_urls = [f"https://{h}/" for h in summary["referring_hosts"]]
            summary["frontier_seed"] = frontier.seed_frontier(
                str(site["tenant_id"]), args.site_id, {"common_crawl": seed_urls}
            )
        if args.recompute_authority:
            summary["authority"] = authority.recompute_site_authority(
                site, edges_path=summary["jsonl_gz_path"]
            )

    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
