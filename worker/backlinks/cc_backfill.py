"""Offline Common Crawl backfill helpers (lazy duckdb import so seo_worker stays lean)."""
from __future__ import annotations

import gzip
import json
import re
import shutil
from pathlib import Path
from typing import Any

from worker.backlinks.parser import compute_edge_key, extract_apex_domain, normalize_backlink_url

_SNAPSHOT_ID_RE = re.compile(r"^CC-MAIN-\d{4}-\d{2}$")


def validate_snapshot_id(snapshot_id: str) -> str:
    sid = str(snapshot_id or "").strip()
    if not _SNAPSHOT_ID_RE.match(sid):
        raise ValueError(f"Invalid snapshot_id {sid!r}; expected CC-MAIN-YYYY-WW")
    return sid


def decode_reversed_host(rev_host: str) -> str:
    """Converts Common Crawl reversed host (``com.example.www``) to apex domain (``example.com``)."""
    raw = str(rev_host or "").strip().lower().strip(".")
    if not raw:
        return ""
    parts = [p for p in raw.split(".") if p]
    parts.reverse()
    return extract_apex_domain(".".join(parts))


def extract_cc_webgraph(
    *,
    snapshot_id: str,
    vertices_path: str,
    edges_path: str,
    site_id: str,
    domain: str,
    competitors: list[str] | None = None,
    data_dir: str = "data/backlinks",
    max_referring_hosts: int = 5000,
    max_subgraph_edges: int = 100_000,
    keep_snapshots: int = 2,
) -> dict[str, Any]:
    """Extracts an induced vertical subgraph from CC Host-Level Web Graph via DuckDB.

    Writes both ``host_edges_<site_id>.parquet`` and stdlib-readable
    ``host_edges_<site_id>.jsonl.gz`` (collapsing subdomains through ``extract_apex_domain``).
    Cleans up ``<data_dir>/tmp`` in ``finally:``.
    """
    import duckdb  # type: ignore[import-not-found]  # lazy offline dependency

    base = Path(data_dir).resolve()
    sid_clean = validate_snapshot_id(snapshot_id)
    snap_dir = (base / sid_clean).resolve()
    if not snap_dir.is_relative_to(base):
        raise ValueError("snapshot_id escapes data_dir")
    tmp_dir = base / "tmp"
    snap_dir.mkdir(parents=True, exist_ok=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    target_hosts = sorted({
        extract_apex_domain(d)
        for d in [domain, *(competitors or [])]
        if extract_apex_domain(d)
    })
    if not target_hosts:
        raise ValueError("No valid target domain provided")

    parquet_out = snap_dir / f"host_edges_{site_id}.parquet"
    jsonl_out = snap_dir / f"host_edges_{site_id}.jsonl.gz"

    con = duckdb.connect(database=":memory:")
    try:
        con.execute("SET memory_limit='512MB'")
        con.execute("SET threads=2")
        con.execute("SET temp_directory=?", [str(tmp_dir)])
        con.execute("CREATE TEMP TABLE target_hosts (host VARCHAR)")
        con.executemany("INSERT INTO target_hosts VALUES (?)", [(h,) for h in target_hosts])

        con.execute(
            """
            CREATE TEMP TABLE decoded AS
            SELECT id,
                   regexp_replace(lower(array_to_string(list_reverse(string_split(trim(rev_host), '.')), '.')), '^www\\.', '') AS apex_host
              FROM read_csv_auto(?, delim='\t', header=false, columns={'id': 'BIGINT', 'rev_host': 'VARCHAR'})
            """,
            [str(vertices_path)],
        )
        con.execute(
            """
            CREATE TEMP TABLE edges AS
            SELECT src, dst
              FROM read_csv_auto(?, delim='\t', header=false, columns={'src': 'BIGINT', 'dst': 'BIGINT'})
            """,
            [str(edges_path)],
        )
        con.execute(
            """
            CREATE TEMP TABLE ref_hosts AS
            SELECT DISTINCT vs.apex_host AS host
              FROM edges e
              JOIN decoded vs ON vs.id = e.src
              JOIN decoded vd ON vd.id = e.dst
             WHERE vd.apex_host IN (SELECT host FROM target_hosts)
               AND vs.apex_host <> vd.apex_host
             LIMIT ?
            """,
            [int(max_referring_hosts)],
        )
        con.execute(
            """
            CREATE TEMP TABLE node_set AS
            SELECT host FROM target_hosts
            UNION
            SELECT host FROM ref_hosts
            """
        )
        con.execute(
            """
            CREATE TEMP TABLE subgraph AS
            SELECT DISTINCT
                   vs.apex_host AS src_apex,
                   vd.apex_host AS dst_apex,
                   ? AS snapshot_id,
                   (vd.apex_host IN (SELECT host FROM target_hosts)) AS is_direct
              FROM edges e
              JOIN decoded vs ON vs.id = e.src
              JOIN decoded vd ON vd.id = e.dst
             WHERE vs.apex_host IN (SELECT host FROM node_set)
               AND vd.apex_host IN (SELECT host FROM node_set)
               AND vs.apex_host <> vd.apex_host
             ORDER BY is_direct DESC, src_apex, dst_apex
             LIMIT ?
            """,
            [snapshot_id, int(max_subgraph_edges)],
        )
        con.execute(
            f"COPY (SELECT src_apex, dst_apex, snapshot_id FROM subgraph) "
            f"TO '{str(parquet_out).replace(chr(39), chr(39)*2)}' (FORMAT PARQUET, COMPRESSION ZSTD)"
        )
        rows = con.execute("SELECT src_apex, dst_apex, snapshot_id FROM subgraph").fetchall()
    finally:
        con.close()
        shutil.rmtree(tmp_dir, ignore_errors=True)

    # Collapse subdomains to registrable apex domains and deduplicate for stdlib jsonl.gz
    seen_pairs: set[tuple[str, str]] = set()
    ref_host_set: set[str] = set()
    target_apex_set = set(target_hosts)
    with gzip.open(jsonl_out, "wt", encoding="utf-8") as fh:
        for raw_src, raw_dst, snap in rows:
            src = extract_apex_domain(str(raw_src or ""))
            dst = extract_apex_domain(str(raw_dst or ""))
            if not src or not dst or src == dst:
                continue
            pair = (src, dst)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            if dst in target_apex_set:
                ref_host_set.add(src)
            fh.write(json.dumps({"src_apex": src, "dst_apex": dst, "snapshot_id": str(snap)}) + "\n")

    rotate_snapshots(base, keep_snapshots=keep_snapshots)
    return {
        "snapshot_id": snapshot_id,
        "parquet_path": str(parquet_out),
        "jsonl_gz_path": str(jsonl_out),
        "edges_written": len(seen_pairs),
        "referring_hosts": sorted(ref_host_set),
    }


def rotate_snapshots(data_dir: Path, *, keep_snapshots: int = 2) -> list[str]:
    """Keeps only the newest ``keep_snapshots`` snapshot directories under ``data_dir``."""
    keep = max(1, int(keep_snapshots))
    snap_dirs = sorted(
        [p for p in data_dir.iterdir() if p.is_dir() and p.name != "tmp" and p.name.startswith("CC-MAIN-")],
        key=lambda p: p.name,
        reverse=True,
    )
    removed: list[str] = []
    for old in snap_dirs[keep:]:
        shutil.rmtree(old, ignore_errors=True)
        removed.append(old.name)
    return removed


def parse_wat_record(
    wat_json: dict[str, Any],
    *,
    target_apex: str,
    target_site_id: str,
    snapshot_id: str,
) -> list[dict[str, Any]]:
    """Extracts URL-level backlink edges from one parsed Common Crawl WAT JSON record."""
    env = wat_json.get("Envelope") if isinstance(wat_json.get("Envelope"), dict) else {}
    hdr = env.get("WARC-Header-Metadata") if isinstance(env.get("WARC-Header-Metadata"), dict) else {}
    src_raw = str(hdr.get("WARC-Target-URI") or "").strip()
    norm_src = normalize_backlink_url(src_raw)
    if not norm_src:
        return []
    src_apex = extract_apex_domain(norm_src)
    wanted = extract_apex_domain(target_apex)
    if not src_apex or not wanted or src_apex == wanted:
        return []

    payload_meta = env.get("Payload-Metadata") if isinstance(env.get("Payload-Metadata"), dict) else {}
    http_meta = payload_meta.get("HTTP-Response-Metadata") if isinstance(payload_meta.get("HTTP-Response-Metadata"), dict) else {}
    html_meta = http_meta.get("HTML-Metadata") if isinstance(http_meta.get("HTML-Metadata"), dict) else {}
    links = html_meta.get("Links") if isinstance(html_meta.get("Links"), list) else []

    out: list[dict[str, Any]] = []
    seen_edges: set[str] = set()
    for link in links:
        if not isinstance(link, dict):
            continue
        raw_url = str(link.get("url") or "").strip()
        if not raw_url:
            continue
        norm_tgt = normalize_backlink_url(raw_url)
        if not norm_tgt or extract_apex_domain(norm_tgt) != wanted:
            continue
        ekey = compute_edge_key(target_site_id, norm_src, norm_tgt)
        if ekey in seen_edges:
            continue
        seen_edges.add(ekey)
        rel_tokens = {t.strip().lower() for t in str(link.get("rel") or "").split()}
        nf = "nofollow" in rel_tokens
        sp = "sponsored" in rel_tokens
        ug = "ugc" in rel_tokens
        ltype = "sponsored" if sp else ("ugc" if ug else ("nofollow" if nf else "dofollow"))
        out.append({
            "edge_key": ekey,
            "source_url": norm_src,
            "source_apex_domain": src_apex,
            "target_url": norm_tgt,
            "anchor_text": " ".join(str(link.get("text") or "").split())[:300],
            "rel_nofollow": nf,
            "rel_sponsored": sp,
            "rel_ugc": ug,
            "link_type": ltype,
            "discovery_source": "common_crawl_backlinks",
            "discovery_snapshot": str(snapshot_id)[:64],
            "status": "unverified",
        })
    return out


__all__ = [
    "decode_reversed_host",
    "extract_cc_webgraph",
    "parse_wat_record",
    "rotate_snapshots",
]
