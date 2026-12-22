"""Pure-Python Boost&Rank Authority scoring (damped PageRank + seeded TrustRank)."""
from __future__ import annotations

import gzip
import json
import math
from pathlib import Path
from typing import Any

from worker import provenance
from worker.backlinks import AUTHORITY_LABEL, RELIABILITY_LABEL, backlink_config
from worker.backlinks.parser import extract_apex_domain

# Public institutional/standards/reference domains — zero hardcoded client domains.
PUBLIC_TRUST_SEEDS: frozenset[str] = frozenset({
    "wikipedia.org",
    "w3.org",
    "ietf.org",
    "github.com",
    "schema.org",
    "mozilla.org",
    "apache.org",
    "who.int",
    "worldbank.org",
    "un.org",
    "iso.org",
    "ieee.org",
    "acm.org",
    "mit.edu",
    "stanford.edu",
    "harvard.edu",
    "ox.ac.uk",
    "gov.uk",
    "europa.eu",
})

EDGE_WEIGHTS: dict[str, float] = {
    "dofollow": 1.0,
    "redirect": 0.5,
    "nofollow": 0.0,
    "sponsored": 0.0,
    "ugc": 0.0,
}

MAX_DOMAIN_METRICS_ROWS = 500


def _log_scale(raw_score: float, node_count: int) -> float:
    ratio = max(0.0, float(raw_score) * max(1, int(node_count)))
    return round(min(100.0, max(0.0, 100.0 * math.log1p(ratio) / math.log1p(1000.0))), 2)


def validate_edges_path(edges_path: str, site_id: str, data_dir: str | None = None) -> Path:
    """Strictly confines ``edges_path`` to ``<data_dir>/**/host_edges_<site_id>.jsonl.gz``."""
    raw = str(edges_path or "")
    if not raw or "\x00" in raw or ".." in Path(raw).parts:
        raise ValueError("Invalid edges_path")
    p = Path(raw)
    if p.is_symlink():
        raise ValueError("Symlink edges_path rejected")
    if p.name != f"host_edges_{site_id}.jsonl.gz":
        raise ValueError("edges_path basename does not match site_id")
    base = Path(data_dir or backlink_config()["data_dir"]).resolve()
    resolved = p.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError("edges_path escapes BACKLINK_DATA_DIR")
    if not resolved.is_file():
        raise ValueError("edges_path does not exist or is not a regular file")
    return resolved


MAX_COMPRESSED_EDGES_BYTES = 25 * 1024 * 1024
MAX_DECOMPRESSED_EDGES_BYTES = 100 * 1024 * 1024


def load_jsonl_gz_edges(path: Path, *, max_edges: int | None = None) -> tuple[list[tuple[str, str, float]], str | None]:
    """Reads stdlib-compatible ``host_edges_<site_id>.jsonl.gz`` with strict size/line caps."""
    if path.stat().st_size > MAX_COMPRESSED_EDGES_BYTES:
        raise ValueError("Compressed edges file exceeds size limit")
    line_cap = int(max_edges if max_edges is not None else backlink_config()["cc_max_subgraph_edges"])
    edges: list[tuple[str, str, float]] = []
    snapshot_id: str | None = None
    total_bytes = 0
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            total_bytes += len(line.encode("utf-8"))
            if total_bytes > MAX_DECOMPRESSED_EDGES_BYTES:
                raise ValueError("Decompressed edges file exceeds size limit")
            line = line.strip()
            if not line:
                continue
            if len(edges) >= line_cap:
                raise ValueError("Edges file exceeds cc_max_subgraph_edges limit")
            obj = json.loads(line)
            if not isinstance(obj, dict):
                continue
            src = extract_apex_domain(str(obj.get("src_apex") or ""))
            dst = extract_apex_domain(str(obj.get("dst_apex") or ""))
            if src and dst and src != dst:
                edges.append((src, dst, 1.0))
                if not snapshot_id and obj.get("snapshot_id"):
                    snapshot_id = str(obj["snapshot_id"])[:64]
    return edges, snapshot_id


def compute_domain_authority(
    edges: list[tuple[str, str, float]],
    *,
    target_domain: str,
    trust_seeds: set[str] | frozenset[str] | None = None,
    damping: float = 0.85,
    max_iter: int = 50,
    tol: float = 1e-6,
) -> dict[str, Any]:
    """Computes damped PageRank + seeded TrustRank with sitewide 1.0 cap and fixed-anchor log scaling."""
    target_apex = extract_apex_domain(target_domain)
    # Sitewide deduplication: cap equity weight at 1.0 per (src_apex, dst_apex) pair.
    pair_weights: dict[tuple[str, str], float] = {}
    for raw_src, raw_dst, raw_w in edges:
        w = float(raw_w or 0.0)
        if w <= 0.0:
            continue
        src = extract_apex_domain(raw_src)
        dst = extract_apex_domain(raw_dst)
        if not src or not dst or src == dst:
            continue
        key = (src, dst)
        pair_weights[key] = min(1.0, max(pair_weights.get(key, 0.0), w))

    nodes: set[str] = set()
    outgoing: dict[str, list[tuple[str, float]]] = {}
    out_sum: dict[str, float] = {}
    inbound_count: dict[str, int] = {}
    for (src, dst), w in pair_weights.items():
        nodes.add(src)
        nodes.add(dst)
        outgoing.setdefault(src, []).append((dst, w))
        out_sum[src] = out_sum.get(src, 0.0) + w
        inbound_count[dst] = inbound_count.get(dst, 0) + 1
    if target_apex:
        nodes.add(target_apex)

    node_list = sorted(nodes)
    n = len(node_list)
    m = len(pair_weights)
    ref_domains_target = int(inbound_count.get(target_apex, 0)) if target_apex else 0
    seeds = sorted(nodes & set(trust_seeds if trust_seeds is not None else PUBLIC_TRUST_SEEDS))
    use_tr = len(seeds) >= 3
    blend = "pr_tr" if use_tr else "trust_fallback"

    if n < 25 or m < 50:
        return {
            "target_domain": target_apex,
            "boostrank_authority": None,
            "authority_status": "insufficient_graph",
            "graph_nodes": n,
            "graph_edges": m,
            "referring_domains": ref_domains_target,
            "trust_seeds_found": len(seeds),
            "trust_fallback": not use_tr,
            "blend": blend,
            "iterations": 0,
            "converged": True,
            "domains": {},
            "label": AUTHORITY_LABEL,
            "reliability": RELIABILITY_LABEL,
        }

    # Damped PageRank (uniform restart & dangling mass redistribution)
    pr: dict[str, float] = {v: 1.0 / n for v in node_list}
    pr_iters = 0
    pr_conv = False
    for it in range(1, max_iter + 1):
        pr_iters = it
        dangling = sum(pr[v] for v in node_list if out_sum.get(v, 0.0) <= 0.0)
        base = (1.0 - damping) / n + damping * (dangling / n)
        nxt: dict[str, float] = {v: base for v in node_list}
        for u in node_list:
            denom = out_sum.get(u, 0.0)
            if denom <= 0.0:
                continue
            share = damping * pr[u] / denom
            for dst, w in outgoing.get(u, ()):
                nxt[dst] += share * w
        delta = sum(abs(nxt[v] - pr[v]) for v in node_list)
        pr = nxt
        if delta < tol:
            pr_conv = True
            break

    tr: dict[str, float] | None = None
    tr_iters = 0
    tr_conv = True
    if use_tr:
        seed_set = set(seeds)
        s_len = len(seeds)
        tr = {v: (1.0 / s_len if v in seed_set else 0.0) for v in node_list}
        tr_conv = False
        for it in range(1, max_iter + 1):
            tr_iters = it
            dangling = sum(tr[v] for v in node_list if out_sum.get(v, 0.0) <= 0.0)
            seed_add = ((1.0 - damping) + damping * dangling) / s_len
            nxt_t: dict[str, float] = {v: (seed_add if v in seed_set else 0.0) for v in node_list}
            for u in node_list:
                denom = out_sum.get(u, 0.0)
                if denom <= 0.0:
                    continue
                share = damping * tr[u] / denom
                for dst, w in outgoing.get(u, ()):
                    nxt_t[dst] += share * w
            delta = sum(abs(nxt_t[v] - tr[v]) for v in node_list)
            tr = nxt_t
            if delta < tol:
                tr_conv = True
                break

    status = "low_coverage" if (n < 200 or ref_domains_target < 5) else "computed"
    graph_status = "low_coverage" if n < 200 else "computed"
    domains_out: dict[str, dict[str, Any]] = {}
    for v in node_list:
        raw_pr = pr[v]
        raw_tr = tr[v] if tr is not None else None
        raw = (0.65 * raw_pr + 0.35 * raw_tr) if raw_tr is not None else raw_pr
        domains_out[v] = {
            "raw_pagerank": raw_pr,
            "raw_trustrank": raw_tr,
            "boostrank_authority": _log_scale(raw, n),
            "authority_status": status if v == target_apex else graph_status,
            "referring_domains": int(inbound_count.get(v, 0)),
        }

    target_score = domains_out[target_apex]["boostrank_authority"] if target_apex in domains_out else None
    return {
        "target_domain": target_apex,
        "boostrank_authority": target_score,
        "authority_status": status,
        "graph_nodes": n,
        "graph_edges": m,
        "referring_domains": ref_domains_target,
        "trust_seeds_found": len(seeds),
        "trust_fallback": not use_tr,
        "blend": blend,
        "iterations": max(pr_iters, tr_iters),
        "converged": bool(pr_conv and tr_conv),
        "domains": domains_out,
        "label": AUTHORITY_LABEL,
        "reliability": RELIABILITY_LABEL,
    }


def recompute_site_authority(
    site: dict[str, Any],
    *,
    edges_path: str | None = None,
    conn: Any = None,
) -> dict[str, Any]:
    """Combines active ``backlink_edges`` and optional ``.jsonl.gz`` CC edges, then upserts ``domain_metrics``."""
    sid = str(site["site_id"])
    tid = str(site["tenant_id"])
    target_apex = extract_apex_domain(str(site.get("canonical_host") or site.get("domain") or ""))
    cc_snapshot_id: str | None = None
    graph_edges: list[tuple[str, str, float]] = []

    if edges_path:
        validated = validate_edges_path(edges_path, sid)
        cc_edges, cc_snapshot_id = load_jsonl_gz_edges(validated)
        graph_edges.extend(cc_edges)

    with provenance._cursor(conn) as cur:
        cur.execute(
            """
            SELECT source_apex_domain, link_type, status
              FROM backlink_edges
             WHERE target_site_id = %s::uuid AND tenant_id = %s::uuid
            """,
            (sid, tid),
        )
        rows = cur.fetchall()
        active_backlinks = 0
        lost_backlinks = 0
        broken_target_links = 0
        ref_domains: set[str] = set()
        dofollow_ref_domains: set[str] = set()
        for r in rows:
            st = str(r["status"])
            src_apex = extract_apex_domain(str(r["source_apex_domain"] or ""))
            lt = str(r["link_type"] or "dofollow")
            if st == "active":
                active_backlinks += 1
                if src_apex:
                    ref_domains.add(src_apex)
                    if lt == "dofollow":
                        dofollow_ref_domains.add(src_apex)
                    graph_edges.append((src_apex, target_apex, EDGE_WEIGHTS.get(lt, 0.0)))
            elif st == "lost":
                lost_backlinks += 1
            elif st == "broken_target":
                broken_target_links += 1

        computed = compute_domain_authority(graph_edges, target_domain=target_apex)
        meta_json = {
            "iterations": computed["iterations"],
            "converged": computed["converged"],
            "trust_seeds_found": computed["trust_seeds_found"],
            "trust_fallback": computed["trust_fallback"],
            "blend": computed["blend"],
        }

        cur.execute(
            """
            INSERT INTO domain_metrics (
                tenant_id, site_id, domain, is_target_site, boostrank_authority, authority_status,
                raw_pagerank, raw_trustrank, referring_domains, dofollow_referring_domains,
                active_backlinks, lost_backlinks, broken_target_links,
                graph_nodes, graph_edges, cc_snapshot_id, computed_at, meta
            ) VALUES (
                %s::uuid, %s::uuid, %s, TRUE, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s,
                %s, %s, %s, NOW(), %s::jsonb
            )
            ON CONFLICT (site_id, domain) DO UPDATE SET
                is_target_site = TRUE,
                boostrank_authority = EXCLUDED.boostrank_authority,
                authority_status = EXCLUDED.authority_status,
                raw_pagerank = EXCLUDED.raw_pagerank,
                raw_trustrank = EXCLUDED.raw_trustrank,
                referring_domains = EXCLUDED.referring_domains,
                dofollow_referring_domains = EXCLUDED.dofollow_referring_domains,
                active_backlinks = EXCLUDED.active_backlinks,
                lost_backlinks = EXCLUDED.lost_backlinks,
                broken_target_links = EXCLUDED.broken_target_links,
                graph_nodes = EXCLUDED.graph_nodes,
                graph_edges = EXCLUDED.graph_edges,
                cc_snapshot_id = EXCLUDED.cc_snapshot_id,
                computed_at = NOW(),
                meta = EXCLUDED.meta
            """,
            (
                tid, sid, target_apex,
                computed["boostrank_authority"], computed["authority_status"],
                (computed["domains"].get(target_apex) or {}).get("raw_pagerank"),
                (computed["domains"].get(target_apex) or {}).get("raw_trustrank"),
                max(len(ref_domains), int(computed["referring_domains"])),
                len(dofollow_ref_domains),
                active_backlinks, lost_backlinks, broken_target_links,
                computed["graph_nodes"], computed["graph_edges"], cc_snapshot_id,
                json.dumps(meta_json),
            ),
        )

        # Persist top observed non-target referring/vertical domains (cap 500)
        other_items = [
            (dom, info)
            for dom, info in computed["domains"].items()
            if dom != target_apex
        ]
        other_items.sort(key=lambda kv: (kv[1]["boostrank_authority"], kv[1]["referring_domains"]), reverse=True)
        for dom, info in other_items[:MAX_DOMAIN_METRICS_ROWS]:
            cur.execute(
                """
                INSERT INTO domain_metrics (
                    tenant_id, site_id, domain, is_target_site, boostrank_authority, authority_status,
                    raw_pagerank, raw_trustrank, referring_domains, graph_nodes, graph_edges,
                    cc_snapshot_id, computed_at, meta
                ) VALUES (
                    %s::uuid, %s::uuid, %s, FALSE, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, NOW(), %s::jsonb
                )
                ON CONFLICT (site_id, domain) DO UPDATE SET
                    boostrank_authority = EXCLUDED.boostrank_authority,
                    authority_status = EXCLUDED.authority_status,
                    raw_pagerank = EXCLUDED.raw_pagerank,
                    raw_trustrank = EXCLUDED.raw_trustrank,
                    referring_domains = EXCLUDED.referring_domains,
                    graph_nodes = EXCLUDED.graph_nodes,
                    graph_edges = EXCLUDED.graph_edges,
                    cc_snapshot_id = EXCLUDED.cc_snapshot_id,
                    computed_at = NOW(),
                    meta = EXCLUDED.meta
                """,
                (
                    tid, sid, dom[:255], info["boostrank_authority"], info["authority_status"],
                    info["raw_pagerank"], info["raw_trustrank"], info["referring_domains"],
                    computed["graph_nodes"], computed["graph_edges"], cc_snapshot_id,
                    _json.dumps(meta_json),
                ),
            )

    if computed["authority_status"] == "insufficient_graph":
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key="first_party_backlinks",
            gap_code="backlinks_insufficient_graph", severity="info",
            message=f"Backlink graph too small for authority score (|V|={computed['graph_nodes']}, |E|={computed['graph_edges']}).",
            conn=conn,
        )
        provenance.resolve_data_gap(site_id=sid, source_key="first_party_backlinks", gap_code="backlinks_low_coverage", conn=conn)
    elif computed["authority_status"] == "low_coverage":
        provenance.upsert_data_gap(
            tenant_id=tid, site_id=sid, source_key="first_party_backlinks",
            gap_code="backlinks_low_coverage", severity="info",
            message=f"Backlink authority computed on low-coverage vertical graph (|V|={computed['graph_nodes']}).",
            conn=conn,
        )
        provenance.resolve_data_gap(site_id=sid, source_key="first_party_backlinks", gap_code="backlinks_insufficient_graph", conn=conn)
    else:
        provenance.resolve_data_gap(site_id=sid, source_key="first_party_backlinks", gap_code="backlinks_insufficient_graph", conn=conn)
        provenance.resolve_data_gap(site_id=sid, source_key="first_party_backlinks", gap_code="backlinks_low_coverage", conn=conn)

    return {
        "site_id": sid,
        "authority_status": computed["authority_status"],
        "boostrank_authority": computed["boostrank_authority"],
        "graph_nodes": computed["graph_nodes"],
        "graph_edges": computed["graph_edges"],
        "trust_seeds_found": computed["trust_seeds_found"],
        "trust_fallback": computed["trust_fallback"],
        "blend": computed["blend"],
    }


__all__ = [
    "EDGE_WEIGHTS",
    "PUBLIC_TRUST_SEEDS",
    "compute_domain_authority",
    "load_jsonl_gz_edges",
    "recompute_site_authority",
    "validate_edges_path",
]
