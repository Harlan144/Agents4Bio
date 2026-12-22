#!/usr/bin/env python3
"""Benchmark incremental batch updates and synthetic scaling toward 1M papers.

Measures five per-batch stages against a persistent WAL-mode SQLite store and
companion FTS5 index (without modifying `src/a4b/`):
  1. parse_validate_yaml      - safe YAML parse and minimal open-core validation
  2. sqlite_upsert            - upsert papers, contexts, nodes, claims, reviews
  3. entity_indexed_recompute - recompute touched links, edges, and bundles via indexes
  4. fts5_incremental_update  - update only touched node/link FTS5 documents
  5. artifact_manifest_swap   - serialize delta + manifest JSON and atomically replace

Supports measuring a real N-paper incremental batch against a corpus checkout
(e.g. `public_snapshot`) and running isolated child-process synthetic benchmarks
at multiple corpus scales (e.g. 5000,25000,100000) to capture true per-scale
peak RSS, database sizes, and linear / log-linear projections to 1,000,000 papers.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import random
import resource
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.schema_v02 import safe_yaml_load  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_BATCH_SIZE = 14
DEFAULT_REPEATS = 5
DEFAULT_CLAIMS_PER_PAPER = 64
DEFAULT_SEED = 20261221
TARGET_SCALE = 1_000_000
BATCH_LATENCY_BUDGET_MS = 300_000.0

STEP_NAMES = (
    "parse_validate_yaml",
    "sqlite_upsert",
    "entity_indexed_recompute",
    "fts5_incremental_update",
    "artifact_manifest_swap",
)

_REQUIRED_PAPER_FILES = ("paper.yaml", "claims.yaml", "experiments.yaml")
_DIR_AGREE_SET = frozenset({"increase", "decrease", "null", "absent", "present"})
_PREDICATE_FAMILIES = {
    "increases": "regulation",
    "decreases": "regulation",
    "activates": "regulation",
    "inhibits": "regulation",
    "regulates": "regulation",
    "correlates_with": "association",
    "associated_with": "association",
    "positively_correlates_with": "association",
    "negatively_correlates_with": "association",
    "occurs_in": "context",
    "expressed_in": "expression",
    "upregulated_in": "expression",
    "downregulated_in": "expression",
    "binds": "interaction",
    "interacts_with": "interaction",
    "causes": "causal",
    "prevents": "causal",
}
_UNDIRECTED_PREDICATES = frozenset(
    {"correlates_with", "associated_with", "interacts_with", "binds", "occurs_in"}
)


def _rss_bytes_from_rusage(ru_maxrss: int) -> int:
    return int(ru_maxrss if sys.platform == "darwin" else ru_maxrss * 1024)


def _self_peak_rss_bytes() -> int:
    return _rss_bytes_from_rusage(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink for {label}: {path}")


def _parse_scales(raw: str | None) -> list[int]:
    if raw is None or not raw.strip():
        return []
    out: list[int] = []
    for part in raw.split(","):
        tok = part.strip()
        if not tok:
            raise ValueError(f"empty entry in --synthetic-scales: {raw!r}")
        try:
            val = int(tok)
        except ValueError as exc:
            raise ValueError(f"non-integer scale in --synthetic-scales: {tok!r}") from exc
        if val <= 0:
            raise ValueError(f"scale must be > 0 in --synthetic-scales, got {val}")
        out.append(val)
    if len(set(out)) != len(out):
        raise ValueError(f"duplicate scales in --synthetic-scales: {out}")
    return sorted(out)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        raise ValueError("cannot compute percentile of empty list")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    weight = rank - lo
    return ordered[lo] * (1.0 - weight) + ordered[hi] * weight


def _summarize_samples(samples_ms: list[float]) -> dict[str, Any]:
    if not samples_ms:
        raise ValueError("samples_ms must be non-empty")
    return {
        "median_ms": round(float(statistics.median(samples_ms)), 3),
        "p95_ms": round(_percentile(samples_ms, 95.0), 3),
        "min_ms": round(min(samples_ms), 3),
        "max_ms": round(max(samples_ms), 3),
        "samples_ms": [round(float(x), 3) for x in samples_ms],
    }


def _ols_fit(xs: list[float], ys: list[float], x_target: float) -> dict[str, float]:
    n = len(xs)
    if n < 2 or len(ys) != n:
        raise ValueError("need at least 2 paired points for OLS fit")
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0.0:
        raise ValueError("degenerate x values for OLS fit")
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0.0 else 1.0
    return {
        "intercept": round(intercept, 4),
        "slope": round(slope, 6),
        "r_squared": round(r2, 6),
        "at_1m": round(intercept + slope * x_target, 3),
    }


def compute_projections(
    scale_results: list[dict[str, Any]],
    *,
    target_scale: int = TARGET_SCALE,
) -> dict[str, Any]:
    """Compute linear and log-linear OLS projections to `target_scale` papers."""
    if len(scale_results) < 2:
        raise ValueError("need at least 2 synthetic scales to project to 1M papers")
    ordered = sorted(scale_results, key=lambda r: int(r["corpus_papers"]))
    xs_lin = [float(r["corpus_papers"]) for r in ordered]
    xs_log = [math.log10(float(r["corpus_papers"])) for r in ordered]
    x_target_lin = float(target_scale)
    x_target_log = math.log10(x_target_lin)

    metrics: dict[str, list[float]] = {
        "db_size_bytes": [float(r["db_size_bytes"]) for r in ordered],
        "fts_db_size_bytes": [float(r["fts_db_size_bytes"]) for r in ordered],
        "total_store_bytes": [float(r["total_store_bytes"]) for r in ordered],
        "peak_rss_bytes": [float(r["peak_rss_bytes"]) for r in ordered],
        "total_batch_median_ms": [float(r["total_batch_ms"]["median_ms"]) for r in ordered],
        "total_batch_p95_ms": [float(r["total_batch_ms"]["p95_ms"]) for r in ordered],
    }
    for step in STEP_NAMES:
        metrics[f"{step}_median_ms"] = [float(r["steps"][step]["median_ms"]) for r in ordered]
        metrics[f"{step}_p95_ms"] = [float(r["steps"][step]["p95_ms"]) for r in ordered]

    out: dict[str, Any] = {
        "target_papers": target_scale,
        "source_scales": [int(r["corpus_papers"]) for r in ordered],
        "linear": {},
        "log_linear": {},
    }
    for name, ys in metrics.items():
        out["linear"][name] = _ols_fit(xs_lin, ys, x_target_lin)
        out["log_linear"][name] = _ols_fit(xs_log, ys, x_target_log)
    return out


def _sqlite_size_bytes(db_path: Path) -> int:
    total = db_path.stat().st_size if db_path.exists() else 0
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            total += sidecar.stat().st_size
    return total


def _create_map_db(db_path: Path, *, bulk_mode: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    if bulk_mode:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -131072")
    else:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            schema_version TEXT NOT NULL,
            built_at TEXT NOT NULL,
            paper_count INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            node_count INTEGER NOT NULL,
            link_count INTEGER NOT NULL,
            edge_count INTEGER NOT NULL,
            bundle_count INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS papers (
            paper_id TEXT PRIMARY KEY,
            pmcid TEXT,
            title TEXT NOT NULL,
            journal TEXT,
            year INTEGER,
            doi TEXT,
            pmid TEXT,
            schema_version TEXT,
            access_status TEXT,
            license TEXT,
            claim_count INTEGER NOT NULL,
            added_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS contexts (
            context_id INTEGER PRIMARY KEY,
            context_hash BLOB NOT NULL UNIQUE,
            context_json TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS nodes (
            node_int_id INTEGER PRIMARY KEY,
            node_key TEXT NOT NULL UNIQUE,
            registry_id TEXT,
            label TEXT NOT NULL,
            kind TEXT NOT NULL,
            claim_count INTEGER NOT NULL DEFAULT 0,
            paper_count INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS entity_paper_index (
            node_int_id INTEGER NOT NULL,
            paper_id TEXT NOT NULL,
            PRIMARY KEY (node_int_id, paper_id)
        ) WITHOUT ROWID;

        CREATE TABLE IF NOT EXISTS links (
            link_id INTEGER PRIMARY KEY,
            source_int_id INTEGER NOT NULL,
            target_int_id INTEGER NOT NULL,
            predicate_family TEXT NOT NULL,
            directed INTEGER NOT NULL,
            context_id INTEGER NOT NULL,
            status TEXT NOT NULL,
            direction_consensus TEXT NOT NULL,
            directions_agree INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            supporting_papers_json TEXT NOT NULL,
            UNIQUE (source_int_id, target_int_id, predicate_family, directed, context_id)
        );

        CREATE TABLE IF NOT EXISTS claims (
            claim_id TEXT PRIMARY KEY,
            paper_id TEXT NOT NULL,
            link_id INTEGER NOT NULL,
            subject_int_id INTEGER NOT NULL,
            object_int_id INTEGER NOT NULL,
            predicate TEXT NOT NULL,
            predicate_family TEXT NOT NULL,
            direction TEXT NOT NULL,
            significance TEXT,
            context_id INTEGER NOT NULL,
            claim_kind TEXT NOT NULL,
            verification_status TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS link_bundles (
            bundle_id INTEGER PRIMARY KEY,
            layer TEXT NOT NULL,
            source_cluster_key TEXT NOT NULL,
            target_cluster_key TEXT NOT NULL,
            predicate_family TEXT NOT NULL,
            directed INTEGER NOT NULL,
            strict_link_count INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            context_agreement TEXT NOT NULL,
            UNIQUE (layer, source_cluster_key, target_cluster_key, predicate_family, directed)
        );

        CREATE TABLE IF NOT EXISTS link_bundle_members (
            bundle_id INTEGER NOT NULL,
            link_id INTEGER NOT NULL,
            PRIMARY KEY (bundle_id, link_id)
        ) WITHOUT ROWID;

        CREATE TABLE IF NOT EXISTS two_paper_edges (
            edge_id INTEGER PRIMARY KEY,
            source_int_id INTEGER NOT NULL,
            target_int_id INTEGER NOT NULL,
            predicate_family TEXT NOT NULL,
            directed INTEGER NOT NULL,
            paper_count INTEGER NOT NULL,
            claim_count INTEGER NOT NULL,
            direction_status TEXT NOT NULL,
            UNIQUE (source_int_id, target_int_id, predicate_family, directed)
        );

        CREATE TABLE IF NOT EXISTS review_state (
            paper_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            disagreement_flag INTEGER NOT NULL,
            updated_at TEXT NOT NULL
        );
        """
    )
    return conn


def _create_map_indexes(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_claims_paper ON claims(paper_id);
        CREATE INDEX IF NOT EXISTS idx_claims_link ON claims(link_id);
        CREATE INDEX IF NOT EXISTS idx_claims_subject ON claims(subject_int_id);
        CREATE INDEX IF NOT EXISTS idx_claims_object ON claims(object_int_id);
        CREATE INDEX IF NOT EXISTS idx_links_src ON links(source_int_id);
        CREATE INDEX IF NOT EXISTS idx_links_tgt ON links(target_int_id);
        CREATE INDEX IF NOT EXISTS idx_links_pair ON links(source_int_id, target_int_id, predicate_family, directed);
        CREATE INDEX IF NOT EXISTS idx_nodes_kind ON nodes(kind);
        CREATE INDEX IF NOT EXISTS idx_nodes_reg ON nodes(registry_id);
        CREATE INDEX IF NOT EXISTS idx_bundles_src ON link_bundles(layer, source_cluster_key);
        CREATE INDEX IF NOT EXISTS idx_bundles_tgt ON link_bundles(layer, target_cluster_key);
        CREATE INDEX IF NOT EXISTS idx_lbm_link ON link_bundle_members(link_id, bundle_id);
        CREATE INDEX IF NOT EXISTS idx_epi_paper ON entity_paper_index(paper_id);
        """
    )


def _create_fts_db(fts_path: Path, *, bulk_mode: bool = False) -> sqlite3.Connection:
    conn = sqlite3.connect(str(fts_path))
    if bulk_mode:
        conn.execute("PRAGMA journal_mode = OFF")
        conn.execute("PRAGMA synchronous = OFF")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute("PRAGMA cache_size = -65536")
    else:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS fts_meta (
            schema_version TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            node_count INTEGER NOT NULL,
            link_count INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS search_docs (
            doc_id INTEGER PRIMARY KEY,
            item_type TEXT NOT NULL,
            ref_key TEXT NOT NULL UNIQUE,
            rank_score INTEGER NOT NULL,
            payload_json TEXT NOT NULL
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
            title_text,
            meta_text,
            tokenize='unicode61'
        );
        """
    )
    return conn


def _switch_to_wal(conn: sqlite3.Connection) -> None:
    conn.commit()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")


def _extract_entity(raw: Any) -> tuple[str, str | None, str, str]:
    """Return `(node_key, registry_id, label, kind)` from a claim endpoint mapping."""
    if not isinstance(raw, dict):
        return ("other:unknown", None, "unknown", "other")
    inner = raw.get("entity") if isinstance(raw.get("entity"), dict) else raw
    kind = str(inner.get("kind") or "other").strip() or "other"
    reg_id = inner.get("id")
    reg_str = str(reg_id).strip() if isinstance(reg_id, str) and reg_id.strip() else None
    raw_lbl = inner.get("label") or inner.get("name") or reg_str or "unknown"
    label = " ".join(str(raw_lbl).split())[:200] or "unknown"
    if reg_str:
        node_key = f"{kind}:{reg_str}"
    else:
        node_key = f"{kind}:label:{label.casefold()}"
    return (node_key, reg_str, label, kind)


def _cluster_key(node_key: str, kind: str, registry_id: str | None) -> str:
    if registry_id:
        return f"L2:{kind}:{registry_id}"
    return f"L2:{node_key}"


def _parse_paper_dir(paper_dir: Path) -> dict[str, Any]:
    _reject_symlink(paper_dir, "paper directory")
    docs: dict[str, Any] = {}
    for fname in _REQUIRED_PAPER_FILES:
        fpath = paper_dir / fname
        _reject_symlink(fpath, f"paper file {fname}")
        if not fpath.is_file():
            raise FileNotFoundError(f"missing required paper file: {fpath}")
        parsed = safe_yaml_load(fpath.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError(f"expected YAML mapping in {fpath}")
        docs[fname] = parsed

    pdoc = docs["paper.yaml"]
    cdoc = docs["claims.yaml"]
    edoc = docs["experiments.yaml"]
    paper_id = str(pdoc.get("paper_id") or "").strip()
    if not paper_id:
        raise ValueError(f"missing paper_id in {paper_dir / 'paper.yaml'}")
    if str(cdoc.get("paper_id") or "").strip() != paper_id:
        raise ValueError(f"paper_id mismatch between paper.yaml and claims.yaml in {paper_dir}")

    ctx_map: dict[str, str] = {}
    raw_contexts = edoc.get("contexts")
    if isinstance(raw_contexts, list):
        for ctx in raw_contexts:
            if isinstance(ctx, dict) and ctx.get("context_id"):
                cid = str(ctx["context_id"])
                slim = {
                    k: ctx.get(k)
                    for k in ("organism", "tissue", "cell_type", "disease", "assay")
                    if ctx.get(k) is not None
                }
                ctx_map[cid] = json.dumps(slim, sort_keys=True, separators=(",", ":"))
    elif isinstance(raw_contexts, dict):
        for cid, ctx in raw_contexts.items():
            if isinstance(ctx, dict):
                slim = {
                    k: ctx.get(k)
                    for k in ("organism", "tissue", "cell_type", "disease", "assay")
                    if ctx.get(k) is not None
                }
                ctx_map[str(cid)] = json.dumps(slim, sort_keys=True, separators=(",", ":"))

    parsed_claims: list[dict[str, Any]] = []
    raw_claims = cdoc.get("claims") or []
    if not isinstance(raw_claims, list):
        raise ValueError(f"claims must be a list in {paper_dir / 'claims.yaml'}")
    for idx, cl in enumerate(raw_claims):
        if not isinstance(cl, dict):
            continue
        claim_kind = str(cl.get("claim_kind") or "biological")
        raw_cid = str(cl.get("claim_id") or f"{paper_id}.c{idx:03d}")
        claim_id = raw_cid if raw_cid.startswith(paper_id) else f"{paper_id}.{raw_cid}"
        if claim_kind != "biological":
            continue
        predicate = str(cl.get("predicate") or "associated_with").strip()
        pred_fam = _PREDICATE_FAMILIES.get(predicate, predicate)
        directed = 0 if predicate in _UNDIRECTED_PREDICATES else 1
        direction = str(cl.get("direction") or "present").strip()
        significance = str(cl.get("significance")) if cl.get("significance") is not None else None
        ctx_id = str(cl.get("context_id") or "default")
        ctx_json = ctx_map.get(ctx_id, "{}")
        subj = _extract_entity(cl.get("subject"))
        obj = _extract_entity(cl.get("object"))
        parsed_claims.append(
            {
                "claim_id": claim_id,
                "paper_id": paper_id,
                "subject": subj,
                "object": obj,
                "predicate": predicate,
                "predicate_family": pred_fam,
                "directed": directed,
                "direction": direction,
                "significance": significance,
                "context_json": ctx_json,
                "claim_kind": claim_kind,
                "verification_status": "unchecked",
            }
        )

    year_raw = pdoc.get("year")
    year = int(year_raw) if isinstance(year_raw, int) and not isinstance(year_raw, bool) else None
    return {
        "paper_id": paper_id,
        "pmcid": str(pdoc.get("pmcid")) if pdoc.get("pmcid") else None,
        "title": " ".join(str(pdoc.get("title") or paper_id).split())[:300],
        "journal": str(pdoc.get("journal"))[:160] if pdoc.get("journal") else None,
        "year": year,
        "doi": str(pdoc.get("doi")) if pdoc.get("doi") else None,
        "pmid": str(pdoc.get("pmid")) if pdoc.get("pmid") is not None else None,
        "schema_version": str(pdoc.get("schema_version") or "0.4"),
        "access_status": str(pdoc.get("access_status") or "unknown"),
        "license": str(pdoc.get("license")) if pdoc.get("license") else None,
        "claims": parsed_claims,
        "added_at": _utc_now_iso(),
    }


def _discover_real_paper_dirs(corpus_root: Path) -> list[Path]:
    papers_dir = corpus_root / "papers"
    _reject_symlink(papers_dir, "papers directory")
    if not papers_dir.is_dir():
        raise FileNotFoundError(f"missing papers/ directory under {corpus_root}")
    found: list[Path] = []
    for shard in sorted(papers_dir.iterdir()):
        if shard.name.startswith(".") or shard.is_symlink() or not shard.is_dir():
            continue
        for pdir in sorted(shard.iterdir()):
            if pdir.name.startswith(".") or pdir.is_symlink() or not pdir.is_dir():
                continue
            if (pdir / "paper.yaml").is_file() and (pdir / "claims.yaml").is_file() and (pdir / "experiments.yaml").is_file():
                found.append(pdir)
    if not found:
        raise ValueError(f"no valid paper directories found under {papers_dir}")
    return found


def _get_or_create_context(conn: sqlite3.Connection, ctx_json: str, cache: dict[str, int]) -> int:
    cached = cache.get(ctx_json)
    if cached is not None:
        return cached
    digest = hashlib.blake2b(ctx_json.encode("utf-8"), digest_size=16).digest()
    row = conn.execute("SELECT context_id FROM contexts WHERE context_hash = ?", (digest,)).fetchone()
    if row is not None:
        cid = int(row[0])
    else:
        cur = conn.execute(
            "INSERT INTO contexts(context_hash, context_json) VALUES (?, ?)",
            (digest, ctx_json),
        )
        cid = int(cur.lastrowid)
    cache[ctx_json] = cid
    return cid


def _get_or_create_node(
    conn: sqlite3.Connection,
    entity: tuple[str, str | None, str, str],
    cache: dict[str, int],
) -> int:
    node_key, reg_id, label, kind = entity
    cached = cache.get(node_key)
    if cached is not None:
        return cached
    row = conn.execute("SELECT node_int_id FROM nodes WHERE node_key = ?", (node_key,)).fetchone()
    if row is not None:
        nid = int(row[0])
    else:
        cur = conn.execute(
            "INSERT INTO nodes(node_key, registry_id, label, kind, claim_count, paper_count) VALUES (?, ?, ?, ?, 0, 0)",
            (node_key, reg_id, label, kind),
        )
        nid = int(cur.lastrowid)
    cache[node_key] = nid
    return nid


def _apply_batch_upsert(
    conn: sqlite3.Connection,
    papers: list[dict[str, Any]],
) -> dict[str, Any]:
    """Upsert parsed papers, contexts, nodes, claims, and review rows in one transaction."""
    ctx_cache: dict[str, int] = {}
    node_cache: dict[str, int] = {}
    touched_nodes: set[int] = set()
    touched_links: set[int] = set()
    touched_pairs: set[tuple[int, int, str, int]] = set()
    paper_ids: list[str] = []
    inserted_claims = 0
    rows_read = 0

    conn.execute("BEGIN IMMEDIATE")
    try:
        for p in papers:
            pid = p["paper_id"]
            paper_ids.append(pid)
            old_rows = conn.execute(
                "SELECT link_id, subject_int_id, object_int_id, predicate_family FROM claims WHERE paper_id = ?",
                (pid,),
            ).fetchall()
            rows_read += len(old_rows)
            for l_id, s_id, o_id, pfam in old_rows:
                touched_links.add(int(l_id))
                touched_nodes.add(int(s_id))
                touched_nodes.add(int(o_id))
                link_meta = conn.execute(
                    "SELECT directed FROM links WHERE link_id = ?",
                    (int(l_id),),
                ).fetchone()
                if link_meta is not None:
                    rows_read += 1
                    touched_pairs.add((int(s_id), int(o_id), str(pfam), int(link_meta[0])))
            if old_rows:
                conn.execute("DELETE FROM claims WHERE paper_id = ?", (pid,))
                conn.execute("DELETE FROM entity_paper_index WHERE paper_id = ?", (pid,))

            conn.execute(
                """
                INSERT INTO papers(
                    paper_id, pmcid, title, journal, year, doi, pmid,
                    schema_version, access_status, license, claim_count, added_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(paper_id) DO UPDATE SET
                    pmcid=excluded.pmcid, title=excluded.title, journal=excluded.journal,
                    year=excluded.year, doi=excluded.doi, pmid=excluded.pmid,
                    schema_version=excluded.schema_version, access_status=excluded.access_status,
                    license=excluded.license, claim_count=excluded.claim_count,
                    added_at=excluded.added_at
                """,
                (
                    pid,
                    p["pmcid"],
                    p["title"],
                    p["journal"],
                    p["year"],
                    p["doi"],
                    p["pmid"],
                    p["schema_version"],
                    p["access_status"],
                    p["license"],
                    len(p["claims"]),
                    p["added_at"],
                ),
            )
            conn.execute(
                """
                INSERT INTO review_state(paper_id, status, disagreement_flag, updated_at)
                VALUES (?, 'unchecked', 0, ?)
                ON CONFLICT(paper_id) DO UPDATE SET updated_at=excluded.updated_at
                """,
                (pid, p["added_at"]),
            )

            paper_nodes: set[int] = set()
            claim_params: list[tuple[Any, ...]] = []
            for cl in p["claims"]:
                ctx_id = _get_or_create_context(conn, cl["context_json"], ctx_cache)
                subj_id = _get_or_create_node(conn, cl["subject"], node_cache)
                obj_id = _get_or_create_node(conn, cl["object"], node_cache)
                pfam = cl["predicate_family"]
                directed = int(cl["directed"])
                row = conn.execute(
                    """
                    SELECT link_id FROM links
                    WHERE source_int_id=? AND target_int_id=? AND predicate_family=?
                      AND directed=? AND context_id=?
                    """,
                    (subj_id, obj_id, pfam, directed, ctx_id),
                ).fetchone()
                if row is not None:
                    link_id = int(row[0])
                    rows_read += 1
                else:
                    cur = conn.execute(
                        """
                        INSERT INTO links(
                            source_int_id, target_int_id, predicate_family, directed, context_id,
                            status, direction_consensus, directions_agree, claim_count,
                            paper_count, supporting_papers_json
                        ) VALUES (?, ?, ?, ?, ?, 'single', 'present', 1, 0, 0, '[]')
                        """,
                        (subj_id, obj_id, pfam, directed, ctx_id),
                    )
                    link_id = int(cur.lastrowid)

                touched_nodes.add(subj_id)
                touched_nodes.add(obj_id)
                paper_nodes.add(subj_id)
                paper_nodes.add(obj_id)
                touched_links.add(link_id)
                touched_pairs.add((subj_id, obj_id, pfam, directed))
                claim_params.append(
                    (
                        cl["claim_id"],
                        pid,
                        link_id,
                        subj_id,
                        obj_id,
                        cl["predicate"],
                        pfam,
                        cl["direction"],
                        cl["significance"],
                        ctx_id,
                        cl["claim_kind"],
                        cl["verification_status"],
                    )
                )

            if claim_params:
                conn.executemany(
                    """
                    INSERT INTO claims(
                        claim_id, paper_id, link_id, subject_int_id, object_int_id,
                        predicate, predicate_family, direction, significance,
                        context_id, claim_kind, verification_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    claim_params,
                )
                inserted_claims += len(claim_params)
            if paper_nodes:
                conn.executemany(
                    "INSERT OR IGNORE INTO entity_paper_index(node_int_id, paper_id) VALUES (?, ?)",
                    [(nid, pid) for nid in paper_nodes],
                )

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "paper_ids": paper_ids,
        "inserted_claims": inserted_claims,
        "touched_nodes": sorted(touched_nodes),
        "touched_links": sorted(touched_links),
        "touched_pairs": sorted(touched_pairs),
        "rows_read": rows_read,
    }


def _recompute_direction_stats(directions: list[str]) -> tuple[str, int]:
    uniq = sorted({d for d in directions if d})
    if not uniq:
        return ("unknown", 1)
    if len(uniq) == 1:
        return (uniq[0], 1)
    return ("mixed", 0)


def _entity_indexed_recompute(
    conn: sqlite3.Connection,
    touched_nodes: list[int],
    touched_links: list[int],
    touched_pairs: list[tuple[int, int, str, int]],
) -> dict[str, Any]:
    """Recompute links, two_paper_edges, link_bundles, and node counts strictly for touched keys."""
    rows_read = 0
    touched_bundles: set[tuple[str, str, str, str, int]] = set()
    links_by_bkey: dict[tuple[str, str, str, str, int], list[int]] = {}
    updated_links: list[dict[str, Any]] = []
    updated_nodes: list[dict[str, Any]] = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        node_info: dict[int, tuple[str, str | None, str, str]] = {}
        for nid in touched_nodes:
            nrow = conn.execute(
                "SELECT node_key, registry_id, label, kind FROM nodes WHERE node_int_id = ?",
                (nid,),
            ).fetchone()
            if nrow is None:
                continue
            rows_read += 1
            node_info[nid] = (str(nrow[0]), nrow[1], str(nrow[2]), str(nrow[3]))
            pcnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM entity_paper_index WHERE node_int_id = ?",
                    (nid,),
                ).fetchone()[0]
            )
            ccnt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM claims WHERE subject_int_id = ? OR object_int_id = ?",
                    (nid, nid),
                ).fetchone()[0]
            )
            rows_read += 2
            conn.execute(
                "UPDATE nodes SET claim_count = ?, paper_count = ? WHERE node_int_id = ?",
                (ccnt, pcnt, nid),
            )
            updated_nodes.append(
                {
                    "node_int_id": nid,
                    "node_key": str(nrow[0]),
                    "registry_id": nrow[1],
                    "label": str(nrow[2]),
                    "kind": str(nrow[3]),
                    "claim_count": ccnt,
                    "paper_count": pcnt,
                }
            )

        deleted_link_ids: list[int] = []
        for lid in touched_links:
            lrow = conn.execute(
                "SELECT source_int_id, target_int_id, predicate_family, directed FROM links WHERE link_id = ?",
                (lid,),
            ).fetchone()
            if lrow is None:
                continue
            sid, tid, pfam, directed = int(lrow[0]), int(lrow[1]), str(lrow[2]), int(lrow[3])
            rows_read += 1

            crows = conn.execute(
                "SELECT paper_id, direction FROM claims WHERE link_id = ?",
                (lid,),
            ).fetchall()
            rows_read += len(crows)
            if not crows:
                brows = conn.execute(
                    """
                    SELECT b.layer, b.source_cluster_key, b.target_cluster_key, b.predicate_family, b.directed
                    FROM link_bundle_members m
                    JOIN link_bundles b ON b.bundle_id = m.bundle_id
                    WHERE m.link_id = ?
                    """,
                    (lid,),
                ).fetchall()
                rows_read += len(brows)
                for br in brows:
                    touched_bundles.add((str(br[0]), str(br[1]), str(br[2]), str(br[3]), int(br[4])))
                conn.execute("DELETE FROM link_bundle_members WHERE link_id = ?", (lid,))
                conn.execute("DELETE FROM links WHERE link_id = ?", (lid,))
                deleted_link_ids.append(lid)
                continue

            pids = sorted({str(r[0]) for r in crows})
            dirs = [str(r[1]) for r in crows]
            consensus, agree = _recompute_direction_stats(dirs)
            status = "edge" if len(pids) >= 2 else "single"
            conn.execute(
                """
                UPDATE links SET
                    status=?, direction_consensus=?, directions_agree=?,
                    claim_count=?, paper_count=?, supporting_papers_json=?
                WHERE link_id=?
                """,
                (status, consensus, agree, len(crows), len(pids), json.dumps(pids), lid),
            )
            if sid not in node_info:
                r = conn.execute(
                    "SELECT node_key, registry_id, label, kind FROM nodes WHERE node_int_id = ?",
                    (sid,),
                ).fetchone()
                if r:
                    node_info[sid] = (str(r[0]), r[1], str(r[2]), str(r[3]))
            if tid not in node_info:
                r = conn.execute(
                    "SELECT node_key, registry_id, label, kind FROM nodes WHERE node_int_id = ?",
                    (tid,),
                ).fetchone()
                if r:
                    node_info[tid] = (str(r[0]), r[1], str(r[2]), str(r[3]))

            s_meta = node_info[sid]
            t_meta = node_info[tid]
            bkey = (
                "L2",
                _cluster_key(s_meta[0], s_meta[3], s_meta[1]),
                _cluster_key(t_meta[0], t_meta[3], t_meta[1]),
                pfam,
                directed,
            )
            touched_bundles.add(bkey)
            links_by_bkey.setdefault(bkey, []).append(lid)
            updated_links.append(
                {
                    "link_id": lid,
                    "source_label": s_meta[2],
                    "target_label": t_meta[2],
                    "predicate_family": pfam,
                    "directed": directed,
                    "status": status,
                    "direction_consensus": consensus,
                    "directions_agree": agree,
                    "claim_count": len(crows),
                    "paper_count": len(pids),
                }
            )

        for sid, tid, pfam, directed in touched_pairs:
            lrows = conn.execute(
                """
                SELECT paper_count, claim_count, direction_consensus, directions_agree
                FROM links
                WHERE source_int_id=? AND target_int_id=? AND predicate_family=? AND directed=?
                """,
                (sid, tid, pfam, directed),
            ).fetchall()
            rows_read += len(lrows)
            if not lrows:
                conn.execute(
                    """
                    DELETE FROM two_paper_edges
                    WHERE source_int_id=? AND target_int_id=? AND predicate_family=? AND directed=?
                    """,
                    (sid, tid, pfam, directed),
                )
                continue
            total_claims = sum(int(r[1]) for r in lrows)
            max_papers = max(int(r[0]) for r in lrows)
            dirs = [str(r[2]) for r in lrows]
            agree = all(int(r[3]) == 1 for r in lrows) and len(set(dirs)) == 1
            dir_status = dirs[0] if agree else "mixed"
            if max_papers >= 2:
                conn.execute(
                    """
                    INSERT INTO two_paper_edges(
                        source_int_id, target_int_id, predicate_family, directed,
                        paper_count, claim_count, direction_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_int_id, target_int_id, predicate_family, directed) DO UPDATE SET
                        paper_count=excluded.paper_count,
                        claim_count=excluded.claim_count,
                        direction_status=excluded.direction_status
                    """,
                    (sid, tid, pfam, directed, max_papers, total_claims, dir_status),
                )
            else:
                conn.execute(
                    """
                    DELETE FROM two_paper_edges
                    WHERE source_int_id=? AND target_int_id=? AND predicate_family=? AND directed=?
                    """,
                    (sid, tid, pfam, directed),
                )

        bundle_updates = 0
        for layer, sck, tck, pfam, directed in sorted(touched_bundles):
            brow = conn.execute(
                """
                SELECT bundle_id FROM link_bundles
                WHERE layer=? AND source_cluster_key=? AND target_cluster_key=?
                  AND predicate_family=? AND directed=?
                """,
                (layer, sck, tck, pfam, directed),
            ).fetchone()
            existing_bid = int(brow[0]) if brow is not None else None
            member_ids: set[int] = set()
            if existing_bid is not None:
                mrows = conn.execute(
                    "SELECT link_id FROM link_bundle_members WHERE bundle_id = ?",
                    (existing_bid,),
                ).fetchall()
                rows_read += len(mrows)
                member_ids.update(int(r[0]) for r in mrows)
            member_ids.update(links_by_bkey.get((layer, sck, tck, pfam, directed), ()))
            if not member_ids:
                if existing_bid is not None:
                    conn.execute("DELETE FROM link_bundles WHERE bundle_id = ?", (existing_bid,))
                continue
            valid_links: list[tuple[int, int, int, str]] = []
            for lid in sorted(member_ids):
                lr = conn.execute(
                    "SELECT paper_count, claim_count, direction_consensus FROM links WHERE link_id = ?",
                    (lid,),
                ).fetchone()
                if lr is not None:
                    rows_read += 1
                    valid_links.append((lid, int(lr[0]), int(lr[1]), str(lr[2])))
            if not valid_links:
                if existing_bid is not None:
                    conn.execute("DELETE FROM link_bundle_members WHERE bundle_id = ?", (existing_bid,))
                    conn.execute("DELETE FROM link_bundles WHERE bundle_id = ?", (existing_bid,))
                continue
            p_sum = max(r[1] for r in valid_links)
            c_sum = sum(r[2] for r in valid_links)
            consensus, _ = _recompute_direction_stats([r[3] for r in valid_links])
            if existing_bid is None:
                cur = conn.execute(
                    """
                    INSERT INTO link_bundles(
                        layer, source_cluster_key, target_cluster_key, predicate_family, directed,
                        strict_link_count, paper_count, claim_count, context_agreement
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (layer, sck, tck, pfam, directed, len(valid_links), p_sum, c_sum, consensus),
                )
                bid = int(cur.lastrowid)
            else:
                bid = existing_bid
                conn.execute(
                    """
                    UPDATE link_bundles SET
                        strict_link_count=?, paper_count=?, claim_count=?, context_agreement=?
                    WHERE bundle_id=?
                    """,
                    (len(valid_links), p_sum, c_sum, consensus, bid),
                )
            conn.executemany(
                "INSERT OR IGNORE INTO link_bundle_members(bundle_id, link_id) VALUES (?, ?)",
                [(bid, r[0]) for r in valid_links],
            )
            bundle_updates += 1

        conn.execute(
            """
            UPDATE meta SET
                built_at=?,
                paper_count=(SELECT COUNT(*) FROM papers),
                claim_count=(SELECT COUNT(*) FROM claims),
                node_count=(SELECT COUNT(*) FROM nodes),
                link_count=(SELECT COUNT(*) FROM links),
                edge_count=(SELECT COUNT(*) FROM two_paper_edges),
                bundle_count=(SELECT COUNT(*) FROM link_bundles)
            """,
            (_utc_now_iso(),),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return {
        "updated_nodes": updated_nodes,
        "updated_links": updated_links,
        "deleted_link_ids": deleted_link_ids,
        "touched_bundles": bundle_updates,
        "rows_read": rows_read,
    }


def _fts5_incremental_update(
    fts_conn: sqlite3.Connection,
    updated_nodes: list[dict[str, Any]],
    updated_links: list[dict[str, Any]],
    deleted_link_ids: list[int],
) -> int:
    """Delete and reinsert only touched documents in `search_docs` and `search_fts`."""
    docs_updated = 0
    fts_conn.execute("BEGIN IMMEDIATE")
    try:
        for lid in deleted_link_ids:
            ref = f"link:{lid}"
            old = fts_conn.execute("SELECT doc_id FROM search_docs WHERE ref_key = ?", (ref,)).fetchone()
            if old is not None:
                did = int(old[0])
                fts_conn.execute("DELETE FROM search_fts WHERE rowid = ?", (did,))
                fts_conn.execute("DELETE FROM search_docs WHERE doc_id = ?", (did,))

        for nd in updated_nodes:
            ref = f"node:{nd['node_int_id']}"
            old = fts_conn.execute("SELECT doc_id FROM search_docs WHERE ref_key = ?", (ref,)).fetchone()
            if old is not None:
                did = int(old[0])
                fts_conn.execute("DELETE FROM search_fts WHERE rowid = ?", (did,))
                fts_conn.execute("DELETE FROM search_docs WHERE doc_id = ?", (did,))
            rank_score = nd["paper_count"] * 1000 + nd["claim_count"]
            payload = json.dumps(
                {
                    "id": nd["node_int_id"],
                    "label": nd["label"],
                    "kind": nd["kind"],
                    "reg": nd["registry_id"],
                    "np": nd["paper_count"],
                    "nc": nd["claim_count"],
                },
                separators=(",", ":"),
            )
            title_txt = f"{nd['label']} {nd['registry_id'] or ''} {nd['node_key']}".strip()
            meta_txt = f"{nd['kind']} node"
            cur = fts_conn.execute(
                "INSERT INTO search_docs(item_type, ref_key, rank_score, payload_json) VALUES ('node', ?, ?, ?)",
                (ref, rank_score, payload),
            )
            did = int(cur.lastrowid)
            fts_conn.execute(
                "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (?, ?, ?)",
                (did, title_txt, meta_txt),
            )
            docs_updated += 1

        for lk in updated_links:
            ref = f"link:{lk['link_id']}"
            old = fts_conn.execute("SELECT doc_id FROM search_docs WHERE ref_key = ?", (ref,)).fetchone()
            if old is not None:
                did = int(old[0])
                fts_conn.execute("DELETE FROM search_fts WHERE rowid = ?", (did,))
                fts_conn.execute("DELETE FROM search_docs WHERE doc_id = ?", (did,))
            rank_score = lk["paper_count"] * 1000 + lk["claim_count"]
            payload = json.dumps(
                {
                    "id": lk["link_id"],
                    "s": lk["source_label"],
                    "t": lk["target_label"],
                    "p": lk["predicate_family"],
                    "st": lk["status"],
                    "d": lk["direction_consensus"],
                    "np": lk["paper_count"],
                    "nc": lk["claim_count"],
                },
                separators=(",", ":"),
            )
            title_txt = f"{lk['source_label']} {lk['predicate_family']} {lk['target_label']}"
            meta_txt = f"{lk['status']} {lk['direction_consensus']}"
            cur = fts_conn.execute(
                "INSERT INTO search_docs(item_type, ref_key, rank_score, payload_json) VALUES ('link', ?, ?, ?)",
                (ref, rank_score, payload),
            )
            did = int(cur.lastrowid)
            fts_conn.execute(
                "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (?, ?, ?)",
                (did, title_txt, meta_txt),
            )
            docs_updated += 1

        fts_conn.execute(
            "UPDATE fts_meta SET updated_at=?",
            (_utc_now_iso(),),
        )
        fts_conn.commit()
    except Exception:
        fts_conn.rollback()
        raise
    return docs_updated


def _artifact_manifest_swap(
    artifact_dir: Path,
    map_conn: sqlite3.Connection,
    batch_paper_ids: list[str],
    updated_links: list[dict[str, Any]],
) -> int:
    """Write delta JSON and atomically replace `manifest.json` with SHA-256 verification."""
    artifact_dir.mkdir(parents=True, exist_ok=True)
    meta_row = map_conn.execute(
        "SELECT paper_count, claim_count, node_count, link_count, edge_count, bundle_count FROM meta LIMIT 1"
    ).fetchone()
    if meta_row is None:
        raise RuntimeError("meta table is empty")

    delta_payload = json.dumps(
        {
            "batch_papers": batch_paper_ids,
            "updated_links": updated_links,
            "generated_at_utc": _utc_now_iso(),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    delta_sha = hashlib.sha256(delta_payload).hexdigest()
    delta_name = f"delta_{delta_sha[:12]}.json"
    delta_tmp = artifact_dir / f".{delta_name}.tmp"
    delta_dst = artifact_dir / delta_name
    delta_tmp.write_bytes(delta_payload)
    os.replace(delta_tmp, delta_dst)

    manifest_bytes = json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "updated_at_utc": _utc_now_iso(),
            "counts": {
                "papers": int(meta_row[0]),
                "claims": int(meta_row[1]),
                "nodes": int(meta_row[2]),
                "links": int(meta_row[3]),
                "edges": int(meta_row[4]),
                "bundles": int(meta_row[5]),
            },
            "latest_delta": {
                "file": delta_name,
                "bytes": len(delta_payload),
                "sha256": delta_sha,
            },
        },
        indent=2,
        sort_keys=True,
    ).encode("utf-8")
    manifest_tmp = artifact_dir / ".manifest.json.tmp"
    manifest_dst = artifact_dir / "manifest.json"
    manifest_tmp.write_bytes(manifest_bytes)
    with manifest_tmp.open("rb") as fh:
        os.fsync(fh.fileno())
    os.replace(manifest_tmp, manifest_dst)
    return len(delta_payload) + len(manifest_bytes)


def _delete_batch_papers(
    map_conn: sqlite3.Connection,
    fts_conn: sqlite3.Connection,
    paper_ids: list[str],
) -> None:
    """Remove batch papers and cleanly roll back touched aggregates between repeats."""
    if not paper_ids:
        return
    placeholders = ",".join("?" for _ in paper_ids)
    touched_nodes: set[int] = set()
    touched_links: set[int] = set()
    touched_pairs: set[tuple[int, int, str, int]] = set()
    map_conn.execute("BEGIN IMMEDIATE")
    try:
        rows = map_conn.execute(
            f"SELECT link_id, subject_int_id, object_int_id, predicate_family FROM claims WHERE paper_id IN ({placeholders})",
            paper_ids,
        ).fetchall()
        for l_id, s_id, o_id, pfam in rows:
            touched_links.add(int(l_id))
            touched_nodes.add(int(s_id))
            touched_nodes.add(int(o_id))
            lm = map_conn.execute("SELECT directed FROM links WHERE link_id = ?", (int(l_id),)).fetchone()
            if lm is not None:
                touched_pairs.add((int(s_id), int(o_id), str(pfam), int(lm[0])))
        map_conn.execute(f"DELETE FROM claims WHERE paper_id IN ({placeholders})", paper_ids)
        map_conn.execute(f"DELETE FROM entity_paper_index WHERE paper_id IN ({placeholders})", paper_ids)
        map_conn.execute(f"DELETE FROM review_state WHERE paper_id IN ({placeholders})", paper_ids)
        map_conn.execute(f"DELETE FROM papers WHERE paper_id IN ({placeholders})", paper_ids)
        map_conn.commit()
    except Exception:
        map_conn.rollback()
        raise
    recomp = _entity_indexed_recompute(
        map_conn,
        sorted(touched_nodes),
        sorted(touched_links),
        sorted(touched_pairs),
    )
    _fts5_incremental_update(
        fts_conn,
        recomp["updated_nodes"],
        recomp["updated_links"],
        recomp["deleted_link_ids"],
    )


def _measure_batch_repeats(
    *,
    map_conn: sqlite3.Connection,
    fts_conn: sqlite3.Connection,
    artifact_dir: Path,
    batch_paper_dirs: list[Path] | None,
    batch_parsed_papers: list[dict[str, Any]] | None,
    repeats: int,
) -> dict[str, Any]:
    step_samples: dict[str, list[float]] = {name: [] for name in STEP_NAMES}
    total_samples: list[float] = []
    last_touched: dict[str, int] = {}

    synthetic_yaml_blobs: list[str] = []
    if batch_paper_dirs is None:
        assert batch_parsed_papers is not None
        for p in batch_parsed_papers:
            synthetic_yaml_blobs.append(
                yaml.safe_dump(
                    {
                        "paper_id": p["paper_id"],
                        "title": p["title"],
                        "claims": [
                            {
                                "claim_id": cl["claim_id"],
                                "predicate": cl["predicate"],
                                "direction": cl["direction"],
                                "significance": cl["significance"],
                                "context_json": cl["context_json"],
                            }
                            for cl in p["claims"]
                        ],
                    },
                    sort_keys=False,
                )
            )

    for rep in range(repeats):
        if batch_paper_dirs is not None:
            t0 = time.perf_counter()
            parsed = [_parse_paper_dir(pdir) for pdir in batch_paper_dirs]
            t_parse = (time.perf_counter() - t0) * 1000.0
        else:
            assert batch_parsed_papers is not None
            t0 = time.perf_counter()
            parsed = []
            for idx, blob in enumerate(synthetic_yaml_blobs):
                doc = safe_yaml_load(blob)
                if not isinstance(doc, dict) or not doc.get("paper_id") or not isinstance(doc.get("claims"), list):
                    raise ValueError("invalid synthetic paper YAML document")
                parsed.append(batch_parsed_papers[idx])
            t_parse = (time.perf_counter() - t0) * 1000.0

        t1 = time.perf_counter()
        up = _apply_batch_upsert(map_conn, parsed)
        t_upsert = (time.perf_counter() - t1) * 1000.0

        t2 = time.perf_counter()
        recomp = _entity_indexed_recompute(
            map_conn,
            up["touched_nodes"],
            up["touched_links"],
            up["touched_pairs"],
        )
        t_recomp = (time.perf_counter() - t2) * 1000.0

        t3 = time.perf_counter()
        fts_updated = _fts5_incremental_update(
            fts_conn,
            recomp["updated_nodes"],
            recomp["updated_links"],
            recomp["deleted_link_ids"],
        )
        t_fts = (time.perf_counter() - t3) * 1000.0

        t4 = time.perf_counter()
        artifact_bytes = _artifact_manifest_swap(
            artifact_dir,
            map_conn,
            up["paper_ids"],
            recomp["updated_links"],
        )
        t_art = (time.perf_counter() - t4) * 1000.0

        step_samples["parse_validate_yaml"].append(t_parse)
        step_samples["sqlite_upsert"].append(t_upsert)
        step_samples["entity_indexed_recompute"].append(t_recomp)
        step_samples["fts5_incremental_update"].append(t_fts)
        step_samples["artifact_manifest_swap"].append(t_art)
        total_samples.append(t_parse + t_upsert + t_recomp + t_fts + t_art)
        last_touched = {
            "entities": len(up["touched_nodes"]),
            "links": len(up["touched_links"]),
            "bundles": int(recomp["touched_bundles"]),
            "fts_docs": int(fts_updated),
            "rows_read": int(up["rows_read"]) + int(recomp["rows_read"]),
            "artifact_bytes": int(artifact_bytes),
            "claims_in_batch": int(up["inserted_claims"]),
        }

        if rep < repeats - 1:
            _delete_batch_papers(map_conn, fts_conn, up["paper_ids"])

    return {
        "steps": {name: _summarize_samples(step_samples[name]) for name in STEP_NAMES},
        "total_batch_ms": _summarize_samples(total_samples),
        "touched": last_touched,
    }


def _build_synthetic_entity_pools(corpus_papers: int) -> tuple[list[tuple[str, str | None, str, str]], list[tuple[str, str | None, str, str]], list[tuple[str, str | None, str, str]]]:
    n_hub_genes = 200
    n_tail_genes = max(1_000, min(20_000, corpus_papers))
    genes = [
        (f"gene:ENSG{i:011d}", f"ENSG{i:011d}", f"GENE{i}", "gene")
        for i in range(1, n_hub_genes + n_tail_genes + 1)
    ]
    n_diseases = max(50, min(2_000, corpus_papers // 50 + 20))
    diseases = [
        (f"disease:MONDO:{i:07d}", f"MONDO:{i:07d}", f"Disease {i}", "disease")
        for i in range(1, n_diseases + 1)
    ]
    tissues = [
        (f"tissue:UBERON:{i:07d}", f"UBERON:{i:07d}", f"Tissue {i}", "tissue")
        for i in range(1, 41)
    ]
    return genes, diseases, tissues


def _make_synthetic_paper(
    idx: int,
    rng: random.Random,
    claims_per_paper: int,
    genes: list[tuple[str, str | None, str, str]],
    diseases: list[tuple[str, str | None, str, str]],
    tissues: list[tuple[str, str | None, str, str]],
    *,
    prefix: str = "SYN",
) -> dict[str, Any]:
    pid = f"{prefix}{idx:07d}"
    n_hub = min(200, len(genes))
    preds = ("increases", "decreases", "correlates_with", "upregulated_in", "associated_with")
    dirs = ("increase", "decrease", "null", "present")
    claims: list[dict[str, Any]] = []
    for cidx in range(claims_per_paper):
        if rng.random() < 0.45:
            subj = genes[rng.randrange(n_hub)]
        else:
            subj = genes[rng.randrange(len(genes))]
        if rng.random() < 0.35:
            obj = diseases[rng.randrange(len(diseases))]
        elif rng.random() < 0.50:
            obj = genes[rng.randrange(n_hub if rng.random() < 0.5 else len(genes))]
        else:
            obj = tissues[rng.randrange(len(tissues))]
        pred = preds[cidx % len(preds)]
        pfam = _PREDICATE_FAMILIES[pred]
        directed = 0 if pred in _UNDIRECTED_PREDICATES else 1
        ctx_bucket = rng.randrange(25)
        ctx_json = json.dumps({"tissue": f"UBERON:{ctx_bucket:07d}"}, separators=(",", ":"))
        claims.append(
            {
                "claim_id": f"{pid}.c{cidx:03d}",
                "paper_id": pid,
                "subject": subj,
                "object": obj,
                "predicate": pred,
                "predicate_family": pfam,
                "directed": directed,
                "direction": dirs[(idx + cidx) % len(dirs)],
                "significance": "significant" if cidx % 3 == 0 else "not_reported",
                "context_json": ctx_json,
                "claim_kind": "biological",
                "verification_status": "unchecked",
            }
        )
    return {
        "paper_id": pid,
        "pmcid": f"PMC9{idx:07d}",
        "title": f"Synthetic benchmark paper {idx}",
        "journal": "Benchmark Reports",
        "year": 2020 + (idx % 7),
        "doi": f"10.0000/bench.{idx}",
        "pmid": str(10000000 + idx),
        "schema_version": "0.4",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "claims": claims,
        "added_at": _utc_now_iso(),
    }


def run_synthetic_scale(
    *,
    corpus_papers: int,
    batch_size: int,
    repeats: int,
    claims_per_paper: int,
    seed: int,
    work_dir: Path,
) -> dict[str, Any]:
    """Seed a synthetic corpus of `corpus_papers` and benchmark a `batch_size` incremental update."""
    rng = random.Random(seed + corpus_papers)
    genes, diseases, tissues = _build_synthetic_entity_pools(corpus_papers)
    work_dir.mkdir(parents=True, exist_ok=True)
    map_path = work_dir / f"syn_{corpus_papers}_map.sqlite"
    fts_path = work_dir / f"syn_{corpus_papers}_fts.sqlite"
    art_dir = work_dir / f"syn_{corpus_papers}_artifacts"

    t_seed0 = time.perf_counter()
    conn = _create_map_db(map_path, bulk_mode=True)
    fts_conn = _create_fts_db(fts_path, bulk_mode=True)

    node_id_by_key: dict[str, int] = {}
    node_rows: list[tuple[Any, ...]] = []
    next_nid = 1
    for pool in (genes, diseases, tissues):
        for nk, reg_id, lbl, kind in pool:
            node_id_by_key[nk] = next_nid
            node_rows.append((next_nid, nk, reg_id, lbl, kind, 0, 0))
            next_nid += 1
    conn.executemany(
        "INSERT INTO nodes(node_int_id, node_key, registry_id, label, kind, claim_count, paper_count) VALUES (?,?,?,?,?,?,?)",
        node_rows,
    )

    ctx_id_by_json: dict[str, int] = {}
    ctx_rows: list[tuple[Any, ...]] = []
    for bucket in range(25):
        cj = json.dumps({"tissue": f"UBERON:{bucket:07d}"}, separators=(",", ":"))
        digest = hashlib.blake2b(cj.encode("utf-8"), digest_size=16).digest()
        cid = bucket + 1
        ctx_id_by_json[cj] = cid
        ctx_rows.append((cid, digest, cj))
    conn.executemany("INSERT INTO contexts(context_id, context_hash, context_json) VALUES (?,?,?)", ctx_rows)

    link_id_by_key: dict[tuple[int, int, str, int, int], int] = {}
    link_stats: dict[int, list[Any]] = {}
    next_lid = 1
    node_claim_cnt: dict[int, int] = {i: 0 for i in range(1, next_nid)}
    node_paper_cnt: dict[int, int] = {i: 0 for i in range(1, next_nid)}
    epi_buf: list[tuple[int, str]] = []
    paper_buf: list[tuple[Any, ...]] = []
    rev_buf: list[tuple[Any, ...]] = []
    claim_buf: list[tuple[Any, ...]] = []
    now_iso = _utc_now_iso()
    preds = ("increases", "decreases", "correlates_with", "upregulated_in", "associated_with")
    dirs = ("increase", "decrease", "null", "present")
    n_hub = min(200, len(genes))
    n_genes = len(genes)
    n_diseases = len(diseases)
    n_tissues = len(tissues)
    total_claims = 0

    for idx in range(1, corpus_papers + 1):
        pid = f"SYN{idx:07d}"
        paper_buf.append(
            (
                pid,
                f"PMC9{idx:07d}",
                f"Synthetic benchmark paper {idx}",
                "Benchmark Reports",
                2020 + (idx % 7),
                f"10.0000/bench.{idx}",
                str(10000000 + idx),
                "0.4",
                "open_access_reuse",
                "CC-BY-4.0",
                claims_per_paper,
                now_iso,
            )
        )
        rev_buf.append((pid, "unchecked", 0, now_iso))
        seen_nodes: set[int] = set()
        for cidx in range(claims_per_paper):
            s_ent = genes[rng.randrange(n_hub if rng.random() < 0.45 else n_genes)]
            r_obj = rng.random()
            if r_obj < 0.35:
                o_ent = diseases[rng.randrange(n_diseases)]
            elif r_obj < 0.50:
                o_ent = genes[rng.randrange(n_hub if rng.random() < 0.5 else n_genes)]
            else:
                o_ent = tissues[rng.randrange(n_tissues)]
            sid = node_id_by_key[s_ent[0]]
            oid = node_id_by_key[o_ent[0]]
            pred = preds[cidx % len(preds)]
            pfam = _PREDICATE_FAMILIES[pred]
            directed = 0 if pred in _UNDIRECTED_PREDICATES else 1
            d_val = dirs[(idx + cidx) % len(dirs)]
            ctx_id = (cidx + idx) % 25 + 1
            lkey = (sid, oid, pfam, directed, ctx_id)
            lid = link_id_by_key.get(lkey)
            if lid is None:
                lid = next_lid
                next_lid += 1
                link_id_by_key[lkey] = lid
                link_stats[lid] = [sid, oid, pfam, directed, ctx_id, 0, 0, d_val, 1, idx]
            st = link_stats[lid]
            st[5] += 1
            if st[9] != idx:
                st[6] += 1
                st[9] = idx
            elif st[6] == 0:
                st[6] = 1
            if st[7] != d_val:
                st[7] = "mixed"
                st[8] = 0

            node_claim_cnt[sid] += 1
            node_claim_cnt[oid] += 1
            seen_nodes.add(sid)
            seen_nodes.add(oid)
            claim_buf.append(
                (
                    f"{pid}.c{cidx:03d}",
                    pid,
                    lid,
                    sid,
                    oid,
                    pred,
                    pfam,
                    d_val,
                    "significant" if cidx % 3 == 0 else "not_reported",
                    ctx_id,
                    "biological",
                    "unchecked",
                )
            )
            total_claims += 1
        for nid in seen_nodes:
            node_paper_cnt[nid] += 1
            epi_buf.append((nid, pid))

        if len(claim_buf) >= 100_000:
            conn.executemany(
                "INSERT INTO papers(paper_id,pmcid,title,journal,year,doi,pmid,schema_version,access_status,license,claim_count,added_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                paper_buf,
            )
            conn.executemany("INSERT INTO review_state(paper_id,status,disagreement_flag,updated_at) VALUES (?,?,?,?)", rev_buf)
            conn.executemany(
                "INSERT INTO claims(claim_id,paper_id,link_id,subject_int_id,object_int_id,predicate,predicate_family,direction,significance,context_id,claim_kind,verification_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                claim_buf,
            )
            conn.executemany("INSERT OR IGNORE INTO entity_paper_index(node_int_id,paper_id) VALUES (?,?)", epi_buf)
            paper_buf.clear()
            rev_buf.clear()
            claim_buf.clear()
            epi_buf.clear()

    if paper_buf:
        conn.executemany(
            "INSERT INTO papers(paper_id,pmcid,title,journal,year,doi,pmid,schema_version,access_status,license,claim_count,added_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            paper_buf,
        )
        conn.executemany("INSERT INTO review_state(paper_id,status,disagreement_flag,updated_at) VALUES (?,?,?,?)", rev_buf)
        conn.executemany(
            "INSERT INTO claims(claim_id,paper_id,link_id,subject_int_id,object_int_id,predicate,predicate_family,direction,significance,context_id,claim_kind,verification_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            claim_buf,
        )
        conn.executemany("INSERT OR IGNORE INTO entity_paper_index(node_int_id,paper_id) VALUES (?,?)", epi_buf)

    conn.executemany(
        "UPDATE nodes SET claim_count=?, paper_count=? WHERE node_int_id=?",
        [(node_claim_cnt[nid], node_paper_cnt[nid], nid) for nid in range(1, next_nid)],
    )

    node_meta_by_id = {r[0]: r for r in node_rows}
    link_rows_out: list[tuple[Any, ...]] = []
    bundle_agg: dict[tuple[str, str, str, str, int], list[Any]] = {}
    bundle_members: list[tuple[int, int]] = []
    bundle_id_by_key: dict[tuple[str, str, str, str, int], int] = {}
    edge_agg: dict[tuple[int, int, str, int], list[Any]] = {}
    next_bid = 1
    fts_docs_buf: list[tuple[Any, ...]] = []
    fts_text_buf: list[tuple[Any, ...]] = []
    next_doc_id = 1

    for r in node_rows:
        nid, nk, reg_id, lbl, kind, _, _ = r
        pc = node_paper_cnt[nid]
        cc = node_claim_cnt[nid]
        payload = json.dumps({"id": nid, "label": lbl, "kind": kind, "reg": reg_id, "np": pc, "nc": cc}, separators=(",", ":"))
        fts_docs_buf.append((next_doc_id, "node", f"node:{nid}", pc * 1000 + cc, payload))
        fts_text_buf.append((next_doc_id, f"{lbl} {reg_id or ''} {nk}".strip(), f"{kind} node"))
        next_doc_id += 1

    for lid, st in link_stats.items():
        sid, oid, pfam, directed, ctx_id, cc, pc, d_cons, agree, _ = st
        status = "edge" if pc >= 2 else "single"
        link_rows_out.append((lid, sid, oid, pfam, directed, ctx_id, status, d_cons, agree, cc, pc, "[]"))
        ekey = (sid, oid, pfam, directed)
        ea = edge_agg.get(ekey)
        if ea is None:
            edge_agg[ekey] = [pc, cc, d_cons, agree]
        else:
            ea[0] = max(ea[0], pc)
            ea[1] += cc
            if ea[2] != d_cons or not agree:
                ea[2] = "mixed"
                ea[3] = 0
        sm = node_meta_by_id[sid]
        om = node_meta_by_id[oid]
        bkey = ("L2", _cluster_key(sm[1], sm[4], sm[2]), _cluster_key(om[1], om[4], om[2]), pfam, directed)
        bid = bundle_id_by_key.get(bkey)
        if bid is None:
            bid = next_bid
            next_bid += 1
            bundle_id_by_key[bkey] = bid
            bundle_agg[bkey] = [bid, 1, pc, cc, d_cons]
        else:
            ba = bundle_agg[bkey]
            ba[1] += 1
            ba[2] = max(ba[2], pc)
            ba[3] += cc
            if ba[4] != d_cons:
                ba[4] = "mixed"
        bundle_members.append((bid, lid))
        payload = json.dumps(
            {"id": lid, "s": sm[3], "t": om[3], "p": pfam, "st": status, "d": d_cons, "np": pc, "nc": cc},
            separators=(",", ":"),
        )
        fts_docs_buf.append((next_doc_id, "link", f"link:{lid}", pc * 1000 + cc, payload))
        fts_text_buf.append((next_doc_id, f"{sm[3]} {pfam} {om[3]}", f"{status} {d_cons}"))
        next_doc_id += 1
        if len(link_rows_out) >= 100_000:
            conn.executemany(
                "INSERT INTO links(link_id,source_int_id,target_int_id,predicate_family,directed,context_id,status,direction_consensus,directions_agree,claim_count,paper_count,supporting_papers_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                link_rows_out,
            )
            link_rows_out.clear()
        if len(fts_docs_buf) >= 100_000:
            fts_conn.executemany("INSERT INTO search_docs(doc_id,item_type,ref_key,rank_score,payload_json) VALUES (?,?,?,?,?)", fts_docs_buf)
            fts_conn.executemany("INSERT INTO search_fts(rowid,title_text,meta_text) VALUES (?,?,?)", fts_text_buf)
            fts_docs_buf.clear()
            fts_text_buf.clear()

    if link_rows_out:
        conn.executemany(
            "INSERT INTO links(link_id,source_int_id,target_int_id,predicate_family,directed,context_id,status,direction_consensus,directions_agree,claim_count,paper_count,supporting_papers_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            link_rows_out,
        )
    if fts_docs_buf:
        fts_conn.executemany("INSERT INTO search_docs(doc_id,item_type,ref_key,rank_score,payload_json) VALUES (?,?,?,?,?)", fts_docs_buf)
        fts_conn.executemany("INSERT INTO search_fts(rowid,title_text,meta_text) VALUES (?,?,?)", fts_text_buf)

    edge_rows = [
        (i, sid, oid, pfam, directed, pc, cc, ds)
        for i, ((sid, oid, pfam, directed), (pc, cc, ds, _)) in enumerate(edge_agg.items(), start=1)
        if pc >= 2
    ]
    conn.executemany(
        "INSERT INTO two_paper_edges(edge_id,source_int_id,target_int_id,predicate_family,directed,paper_count,claim_count,direction_status) VALUES (?,?,?,?,?,?,?,?)",
        edge_rows,
    )
    bundle_rows = [
        (ba[0], layer, sck, tck, pfam, directed, ba[1], ba[2], ba[3], ba[4])
        for (layer, sck, tck, pfam, directed), ba in bundle_agg.items()
    ]
    conn.executemany(
        "INSERT INTO link_bundles(bundle_id,layer,source_cluster_key,target_cluster_key,predicate_family,directed,strict_link_count,paper_count,claim_count,context_agreement) VALUES (?,?,?,?,?,?,?,?,?,?)",
        bundle_rows,
    )
    conn.executemany("INSERT OR IGNORE INTO link_bundle_members(bundle_id,link_id) VALUES (?,?)", bundle_members)
    _create_map_indexes(conn)
    conn.execute(
        "INSERT INTO meta(schema_version,built_at,paper_count,claim_count,node_count,link_count,edge_count,bundle_count) VALUES (?,?,?,?,?,?,?,?)",
        (str(SCHEMA_VERSION), now_iso, corpus_papers, total_claims, len(node_rows), len(link_stats), len(edge_rows), len(bundle_rows)),
    )
    fts_conn.execute(
        "INSERT INTO fts_meta(schema_version,updated_at,node_count,link_count) VALUES (?,?,?,?)",
        (str(SCHEMA_VERSION), now_iso, len(node_rows), len(link_stats)),
    )
    _switch_to_wal(conn)
    _switch_to_wal(fts_conn)
    seed_wall_s = time.perf_counter() - t_seed0

    batch_rng = random.Random(seed + corpus_papers + 99991)
    batch_papers = [
        _make_synthetic_paper(i, batch_rng, claims_per_paper, genes, diseases, tissues, prefix="BATCH")
        for i in range(1, batch_size + 1)
    ]
    measured = _measure_batch_repeats(
        map_conn=conn,
        fts_conn=fts_conn,
        artifact_dir=art_dir,
        batch_paper_dirs=None,
        batch_parsed_papers=batch_papers,
        repeats=repeats,
    )
    meta_row = conn.execute(
        "SELECT paper_count, claim_count, node_count, link_count, edge_count, bundle_count FROM meta LIMIT 1"
    ).fetchone()
    fts_count = int(fts_conn.execute("SELECT COUNT(*) FROM search_docs").fetchone()[0])
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    fts_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    fts_conn.close()

    db_bytes = _sqlite_size_bytes(map_path)
    fts_bytes = _sqlite_size_bytes(fts_path)
    return {
        "corpus_papers": corpus_papers,
        "total_claims": int(meta_row[1]),
        "total_nodes": int(meta_row[2]),
        "total_links": int(meta_row[3]),
        "total_edges": int(meta_row[4]),
        "total_bundles": int(meta_row[5]),
        "total_fts_docs": fts_count,
        "seed_wall_s": round(seed_wall_s, 3),
        "db_size_bytes": db_bytes,
        "fts_db_size_bytes": fts_bytes,
        "total_store_bytes": db_bytes + fts_bytes,
        "peak_rss_bytes": _self_peak_rss_bytes(),
        **measured,
    }


def _run_synthetic_scale_isolated(
    *,
    corpus_papers: int,
    batch_size: int,
    repeats: int,
    claims_per_paper: int,
    seed: int,
    tmp_root: Path,
) -> dict[str, Any]:
    out_file = tmp_root / f"worker_{corpus_papers}.json"
    cmd = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--worker-scale",
        str(corpus_papers),
        "--worker-output",
        str(out_file),
        "--batch-size",
        str(batch_size),
        "--repeats",
        str(repeats),
        "--claims-per-paper",
        str(claims_per_paper),
        "--seed",
        str(seed),
    ]
    with tempfile.TemporaryFile() as out_f, tempfile.TemporaryFile() as err_f:
        proc = subprocess.Popen(cmd, stdout=out_f, stderr=err_f)
        _, status, rusage = os.wait4(proc.pid, 0)
        out_f.seek(0)
        err_f.seek(0)
        stdout = out_f.read().decode("utf-8", errors="replace")
        stderr = err_f.read().decode("utf-8", errors="replace")
    rc = os.waitstatus_to_exitcode(status)
    if rc != 0:
        raise RuntimeError(
            f"synthetic worker failed for scale={corpus_papers} (exit {rc})\n"
            f"stdout: {stdout[-1500:]}\nstderr: {stderr[-1500:]}"
        )
    data = json.loads(out_file.read_text(encoding="utf-8"))
    data["peak_rss_bytes"] = max(int(data["peak_rss_bytes"]), _rss_bytes_from_rusage(rusage.ru_maxrss))
    return data


def run_real_corpus_benchmark(
    *,
    corpus_root: Path,
    batch_size: int,
    repeats: int,
    max_base_papers: int | None,
    work_dir: Path,
) -> dict[str, Any]:
    """Seed a persistent store from `corpus_root/papers/` and benchmark a real N-paper batch."""
    _reject_symlink(corpus_root, "corpus root")
    if not corpus_root.is_dir():
        raise FileNotFoundError(f"corpus root does not exist: {corpus_root}")

    all_dirs = _discover_real_paper_dirs(corpus_root)
    if len(all_dirs) <= batch_size:
        raise ValueError(
            f"corpus has {len(all_dirs)} valid papers, need > batch_size ({batch_size}) to split base and batch"
        )
    batch_dirs = all_dirs[-batch_size:]
    base_dirs = all_dirs[:-batch_size]
    if max_base_papers is not None:
        base_dirs = base_dirs[:max_base_papers]

    work_dir.mkdir(parents=True, exist_ok=True)
    map_path = work_dir / "real_map.sqlite"
    fts_path = work_dir / "real_fts.sqlite"
    art_dir = work_dir / "real_artifacts"

    t_seed0 = time.perf_counter()
    conn = _create_map_db(map_path, bulk_mode=True)
    fts_conn = _create_fts_db(fts_path, bulk_mode=True)
    conn.execute(
        "INSERT INTO meta(schema_version,built_at,paper_count,claim_count,node_count,link_count,edge_count,bundle_count) VALUES (?,?,0,0,0,0,0,0)",
        (str(SCHEMA_VERSION), _utc_now_iso()),
    )
    fts_conn.execute(
        "INSERT INTO fts_meta(schema_version,updated_at,node_count,link_count) VALUES (?,?,0,0)",
        (str(SCHEMA_VERSION), _utc_now_iso()),
    )
    _create_map_indexes(conn)
    conn.commit()
    fts_conn.commit()

    chunk_size = 200
    for start in range(0, len(base_dirs), chunk_size):
        chunk = [_parse_paper_dir(pdir) for pdir in base_dirs[start : start + chunk_size]]
        up = _apply_batch_upsert(conn, chunk)
        recomp = _entity_indexed_recompute(conn, up["touched_nodes"], up["touched_links"], up["touched_pairs"])
        _fts5_incremental_update(fts_conn, recomp["updated_nodes"], recomp["updated_links"], recomp["deleted_link_ids"])

    _switch_to_wal(conn)
    _switch_to_wal(fts_conn)
    seed_wall_s = time.perf_counter() - t_seed0

    measured = _measure_batch_repeats(
        map_conn=conn,
        fts_conn=fts_conn,
        artifact_dir=art_dir,
        batch_paper_dirs=batch_dirs,
        batch_parsed_papers=None,
        repeats=repeats,
    )
    meta_row = conn.execute(
        "SELECT paper_count, claim_count, node_count, link_count, edge_count, bundle_count FROM meta LIMIT 1"
    ).fetchone()
    fts_count = int(fts_conn.execute("SELECT COUNT(*) FROM search_docs").fetchone()[0])
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    fts_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    fts_conn.close()

    db_bytes = _sqlite_size_bytes(map_path)
    fts_bytes = _sqlite_size_bytes(fts_path)
    return {
        "corpus_papers_total": len(base_dirs) + len(batch_dirs),
        "base_papers": len(base_dirs),
        "batch_paper_ids": [d.name for d in batch_dirs],
        "total_claims": int(meta_row[1]),
        "total_nodes": int(meta_row[2]),
        "total_links": int(meta_row[3]),
        "total_edges": int(meta_row[4]),
        "total_bundles": int(meta_row[5]),
        "total_fts_docs": fts_count,
        "seed_wall_s": round(seed_wall_s, 3),
        "db_size_bytes": db_bytes,
        "fts_db_size_bytes": fts_bytes,
        "total_store_bytes": db_bytes + fts_bytes,
        "peak_rss_bytes": _self_peak_rss_bytes(),
        **measured,
    }


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--corpus-root", type=Path, default=None, help="Path to corpus checkout containing papers/")
    p.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE, help="Incremental batch size (default: 14)")
    p.add_argument("--repeats", type=int, default=DEFAULT_REPEATS, help="Measured repeats per scale (default: 5)")
    p.add_argument("--max-base-papers", type=int, default=None, help="Optional cap on real base papers loaded")
    p.add_argument(
        "--synthetic-scales",
        type=str,
        default="",
        help="Comma-separated synthetic corpus sizes, e.g. 5000,25000,100000",
    )
    p.add_argument(
        "--claims-per-paper",
        type=int,
        default=DEFAULT_CLAIMS_PER_PAPER,
        help="Synthetic claims per paper (default: 64)",
    )
    p.add_argument("--seed", type=int, default=DEFAULT_SEED, help="RNG seed for synthetic benchmarks")
    p.add_argument("--output", type=Path, default=None, help="Output JSON path (default: stdout)")
    p.add_argument("--worker-scale", type=int, default=None, help=argparse.SUPPRESS)
    p.add_argument("--worker-output", type=Path, default=None, help=argparse.SUPPRESS)
    return p


def _validate_args(args: argparse.Namespace) -> list[int]:
    if args.batch_size <= 0:
        raise ValueError(f"--batch-size must be > 0, got {args.batch_size}")
    if args.repeats <= 0:
        raise ValueError(f"--repeats must be > 0, got {args.repeats}")
    if args.claims_per_paper <= 0:
        raise ValueError(f"--claims-per-paper must be > 0, got {args.claims_per_paper}")
    if args.max_base_papers is not None and args.max_base_papers <= 0:
        raise ValueError(f"--max-base-papers must be > 0, got {args.max_base_papers}")
    if args.corpus_root is not None:
        _reject_symlink(args.corpus_root, "--corpus-root")
        if not args.corpus_root.is_dir():
            raise FileNotFoundError(f"--corpus-root does not exist or is not a directory: {args.corpus_root}")
    if args.output is not None:
        _reject_symlink(args.output, "--output")
        if args.output.parent != Path("") and not args.output.parent.exists():
            args.output.parent.mkdir(parents=True, exist_ok=True)
    scales = _parse_scales(args.synthetic_scales)
    if args.worker_scale is not None:
        if args.worker_scale <= 0 or args.worker_output is None:
            raise ValueError("--worker-scale must be > 0 and paired with --worker-output")
        _reject_symlink(args.worker_output, "--worker-output")
    elif args.corpus_root is None and not scales:
        raise ValueError("must provide --corpus-root and/or --synthetic-scales")
    return scales


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    scales = _validate_args(args)

    if args.worker_scale is not None:
        with tempfile.TemporaryDirectory(prefix="a4b_bench1m_w_") as td:
            res = run_synthetic_scale(
                corpus_papers=args.worker_scale,
                batch_size=args.batch_size,
                repeats=args.repeats,
                claims_per_paper=args.claims_per_paper,
                seed=args.seed,
                work_dir=Path(td),
            )
        args.worker_output.write_text(json.dumps(res, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return 0

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at_utc": _utc_now_iso(),
        "batch_size": args.batch_size,
        "repeats": args.repeats,
        "claims_per_paper": args.claims_per_paper,
        "budget_ms": BATCH_LATENCY_BUDGET_MS,
        "real_corpus": None,
        "synthetic_scales": [],
        "projections": None,
    }

    with tempfile.TemporaryDirectory(prefix="a4b_bench1m_") as td:
        tmp_root = Path(td)
        if args.corpus_root is not None:
            result["real_corpus"] = run_real_corpus_benchmark(
                corpus_root=args.corpus_root,
                batch_size=args.batch_size,
                repeats=args.repeats,
                max_base_papers=args.max_base_papers,
                work_dir=tmp_root / "real",
            )
        for scale in scales:
            scale_res = _run_synthetic_scale_isolated(
                corpus_papers=scale,
                batch_size=args.batch_size,
                repeats=args.repeats,
                claims_per_paper=args.claims_per_paper,
                seed=args.seed,
                tmp_root=tmp_root,
            )
            result["synthetic_scales"].append(scale_res)

    if len(result["synthetic_scales"]) >= 2:
        result["projections"] = compute_projections(result["synthetic_scales"])

    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        tmp_out = args.output.with_suffix(f"{args.output.suffix}.tmp")
        _reject_symlink(tmp_out, "temporary output file")
        tmp_out.write_text(payload, encoding="utf-8")
        os.replace(tmp_out, args.output)
    else:
        sys.stdout.write(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
