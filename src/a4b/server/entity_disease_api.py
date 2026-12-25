"""Read-only SQLite query helpers for dynamic `/api/v1/diseases`, `/api/v1/diseases/{disease_id}`, and `/api/v1/nodes/{node_id}` routes."""

from __future__ import annotations

import collections
import json
from pathlib import Path
import re
import threading
from typing import Any

from a4b._sqlite import sqlite3
from a4b.server.fts import (
    PROGRESS_HANDLER_STEPS,
    QUERY_TIMEOUT_SECONDS,
    InvalidQueryError,
    assert_no_quote_fields,
    open_ro_immutable,
    run_with_progress_timeout,
)
from a4b.server.node_ids import (
    has_unsafe_text_chars,
    is_full_node_id,
    is_paper_scoped_node_id,
    is_valid_node_lookup_id,
)
from a4b.server.paper_api import (
    DEFAULT_LIMIT,
    _CLAIM_SELECT_COLS,
    _NODE_SELECT_COLS,
    _PAPER_SELECT_COLS,
    _claim_row_to_dict,
    _node_row_to_dict,
    _paper_row_to_dict,
    _table_exists,
    validate_limit,
    validate_offset,
    validate_substring_query,
)

REQUIRED_MAP_TABLES: frozenset[str] = frozenset({"meta", "papers", "nodes", "links", "claims"})

DISEASE_CURIE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^MONDO:[0-9]{7}$"),
    re.compile(r"^DOID:[0-9]+$"),
    re.compile(r"^EFO:[0-9]+$"),
    re.compile(r"^HP:[0-9]{7}$"),
    re.compile(r"^NCIT:C[0-9]+$"),
    re.compile(r"^MeSH:D[0-9]+$"),
    re.compile(r"^OMIM:[0-9]+$"),
    re.compile(r"^Orphanet:[0-9]+$"),
    re.compile(r"^ORDO:[0-9]+$"),
    re.compile(r"^UMLS:C[0-9]+$"),
    re.compile(r"^SNOMEDCT:[0-9]+$"),
)

ALLOWED_DISEASE_SORTS: dict[str, str] = {
    "claims": "ORDER BY claim_count DESC, paper_count DESC, open_targets_row_count DESC, disease_id ASC",
    "papers": "ORDER BY paper_count DESC, claim_count DESC, open_targets_row_count DESC, disease_id ASC",
    "name": "ORDER BY LOWER(name) ASC, disease_id ASC",
    "id": "ORDER BY disease_id ASC",
}

_LINK_SELECT_COLS = (
    "link_id, link_key, source_id, target_id, directed, "
    "predicate_family, predicate_family_label, status, "
    "direction_consensus, directions_agree, directions_json, "
    "independence_rule, claim_count, paper_count, "
    "supporting_papers, context_json"
)

_OT_SELECT_COLS = (
    "row_id, disease_id, disease_name, entity_type, entity_id, entity_label, "
    "target_gene_id, relationship_type, source, source_name, licence, "
    "licence_layer, score, release, rank"
)


_DISEASE_CACHE_MAX_ENTRIES = 4
DEFAULT_COLD_LOAD_TIMEOUT_SECONDS = 30.0
_DISEASE_SUMMARY_LOCK = threading.Lock()
_DISEASE_BUILD_LOCK = threading.Lock()
_DISEASE_SUMMARY_CACHE: collections.OrderedDict[
    tuple[str, int, int, int, str, str],
    tuple[tuple[str, str, int, int, int, bool], ...],
] = collections.OrderedDict()


class DatabaseUnavailableError(RuntimeError):
    """Raised when the map SQLite database or a required table is unavailable (HTTP 503)."""


def clear_disease_list_cache() -> None:
    """Clear the in-process cached disease listing summary."""
    with _DISEASE_SUMMARY_LOCK:
        _DISEASE_SUMMARY_CACHE.clear()


def _stat_db(db_path: Path) -> tuple[str, int, int, int]:
    try:
        resolved = db_path.resolve(strict=True)
        st = resolved.stat()
    except (FileNotFoundError, OSError) as exc:
        raise DatabaseUnavailableError("map database unavailable") from exc
    return (str(resolved), int(st.st_ino), int(st.st_size), int(st.st_mtime_ns))


def validate_disease_curie(raw_id: str | None) -> str:
    """Strictly validate a disease CURIE route parameter (e.g. `MONDO:0005148`, `DOID:9352`)."""
    if not isinstance(raw_id, str) or not raw_id:
        raise InvalidQueryError("invalid disease id")
    if len(raw_id) > 100 or not raw_id.isascii() or has_unsafe_text_chars(raw_id):
        raise InvalidQueryError("invalid disease id")
    if raw_id != raw_id.strip():
        raise InvalidQueryError("invalid disease id")
    if ".." in raw_id or "/" in raw_id or "\\" in raw_id or ";" in raw_id or "'" in raw_id or '"' in raw_id:
        raise InvalidQueryError("invalid disease id")
    if not any(p.fullmatch(raw_id) for p in DISEASE_CURIE_PATTERNS):
        raise InvalidQueryError("invalid disease id; expected a canonical disease CURIE")
    return raw_id


def validate_node_id_param(raw_node: str | None) -> str:
    """Validate a node/concept route parameter (canonical ID/CURIE or paper-scoped free-text node ID) without trimming."""
    if not isinstance(raw_node, str) or not raw_node:
        raise InvalidQueryError("invalid node id")
    if raw_node != raw_node.strip():
        raise InvalidQueryError("invalid node id")
    if not is_valid_node_lookup_id(raw_node):
        raise InvalidQueryError("invalid node id")
    return raw_node


def validate_disease_sort(raw_sort: str | None) -> str:
    """Validate `sort` for `/api/v1/diseases` against strict allowlist."""
    if raw_sort is None or raw_sort == "":
        return "claims"
    if not isinstance(raw_sort, str) or raw_sort not in ALLOWED_DISEASE_SORTS:
        raise InvalidQueryError("invalid sort; expected claims, papers, name, or id")
    return raw_sort


def _open_verified_ro(db_path: Path) -> sqlite3.Connection:
    try:
        return open_ro_immutable(db_path)
    except (FileNotFoundError, OSError, sqlite3.Error) as exc:
        raise DatabaseUnavailableError("map database unavailable") from exc


def _check_required_tables_and_meta(conn: sqlite3.Connection) -> tuple[str, str]:
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if r[0]
    }
    missing = REQUIRED_MAP_TABLES - tables
    if missing:
        raise DatabaseUnavailableError(f"map database missing required tables: {', '.join(sorted(missing))}")
    row = conn.execute("SELECT build_commit, built_at FROM meta LIMIT 1").fetchone()
    if row is None or not row["build_commit"]:
        raise DatabaseUnavailableError("map database missing build metadata")
    return str(row["build_commit"]), str(row["built_at"] or "")


def _link_row_to_dict(row: Any) -> dict[str, Any]:
    raw_sp = row["supporting_papers"]
    raw_dir = row["directions_json"]
    raw_ctx = row["context_json"]
    return {
        "link_id": int(row["link_id"]),
        "link_key": str(row["link_key"]),
        "source_id": str(row["source_id"]),
        "target_id": str(row["target_id"]),
        "directed": bool(row["directed"]),
        "predicate_family": str(row["predicate_family"]),
        "predicate_family_label": str(row["predicate_family_label"]),
        "status": str(row["status"]),
        "direction_consensus": str(row["direction_consensus"]),
        "directions_agree": bool(row["directions_agree"]),
        "directions": json.loads(raw_dir) if raw_dir else [],
        "independence_rule": str(row["independence_rule"]),
        "claim_count": int(row["claim_count"]),
        "paper_count": int(row["paper_count"]),
        "supporting_papers": json.loads(raw_sp) if raw_sp else [],
        "context": json.loads(raw_ctx) if raw_ctx else {},
    }


def _ot_row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "row_id": int(row["row_id"]),
        "disease_id": str(row["disease_id"]),
        "disease_name": str(row["disease_name"]),
        "entity_type": str(row["entity_type"]),
        "entity_id": str(row["entity_id"]),
        "entity_label": str(row["entity_label"]),
        "target_gene_id": row["target_gene_id"],
        "relationship_type": row["relationship_type"],
        "source": str(row["source"]),
        "source_name": str(row["source_name"]),
        "licence": str(row["licence"]),
        "licence_layer": str(row["licence_layer"]),
        "score": float(row["score"]) if row["score"] is not None else None,
        "release": row["release"],
        "rank": int(row["rank"]) if row["rank"] is not None else None,
    }


def _run_guarded_query(
    db_path: Path,
    fn: Any,
    *,
    timeout_seconds: float,
    progress_steps: int,
) -> tuple[str, Any]:
    conn = _open_verified_ro(db_path)
    try:
        def _wrapped() -> tuple[str, Any]:
            build_commit, _built_at = _check_required_tables_and_meta(conn)
            return build_commit, fn(conn)

        return run_with_progress_timeout(conn, _wrapped, timeout_seconds=timeout_seconds, steps=progress_steps)
    except sqlite3.DatabaseError as exc:
        raise DatabaseUnavailableError("map database query failed") from exc
    finally:
        conn.close()


def _load_disease_summary_rows(conn: sqlite3.Connection) -> tuple[tuple[str, str, int, int, int, bool], ...]:
    has_cd = _table_exists(conn, "claim_diseases")
    has_ot = _table_exists(conn, "open_targets_derived")

    ctes = [
        "node_labels AS ("
        "  SELECT registry_id AS disease_id, MIN(label) AS label "
        "  FROM nodes "
        "  WHERE kind = 'disease' AND registry_id IS NOT NULL AND TRIM(registry_id) != '' "
        "  GROUP BY registry_id"
        ")"
    ]
    id_sources = ["SELECT disease_id FROM node_labels"]

    if has_cd:
        # claim_diseases has PRIMARY KEY (claim_id, disease_id), so COUNT(*) counts distinct claims.
        ctes.append(
            "cd_counts AS ("
            "  SELECT cd.disease_id, "
            "         COUNT(*) AS claim_count, "
            "         COUNT(DISTINCT c.paper_id) AS paper_count "
            "  FROM claim_diseases cd "
            "  LEFT JOIN claims c ON c.claim_id = cd.claim_id "
            "  GROUP BY cd.disease_id"
            ")"
        )
        id_sources.append("SELECT disease_id FROM cd_counts")
        claim_expr = "COALESCE(cc.claim_count, 0)"
        paper_expr = "COALESCE(cc.paper_count, 0)"
        cd_join = "LEFT JOIN cd_counts cc ON cc.disease_id = a.disease_id"
    else:
        claim_expr = "0"
        paper_expr = "0"
        cd_join = ""

    if has_ot:
        ctes.append(
            "ot_counts AS ("
            "  SELECT disease_id, MIN(disease_name) AS disease_name, COUNT(*) AS ot_count "
            "  FROM open_targets_derived "
            "  WHERE licence_layer = 'open_core' "
            "  GROUP BY disease_id"
            ")"
        )
        id_sources.append("SELECT disease_id FROM ot_counts")
        name_expr = "COALESCE(n.label, o.disease_name, a.disease_id)"
        ot_expr = "COALESCE(o.ot_count, 0)"
        ot_join = "LEFT JOIN ot_counts o ON o.disease_id = a.disease_id"
    else:
        name_expr = "COALESCE(n.label, a.disease_id)"
        ot_expr = "0"
        ot_join = ""

    ctes.append(f"all_ids AS ({' UNION '.join(id_sources)})")
    sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT a.disease_id, {name_expr} AS name, "
        f"       {claim_expr} AS claim_count, {paper_expr} AS paper_count, "
        f"       {ot_expr} AS open_targets_row_count, "
        "       CASE WHEN n.disease_id IS NOT NULL THEN 1 ELSE 0 END AS has_node "
        "FROM all_ids a "
        "LEFT JOIN node_labels n ON n.disease_id = a.disease_id "
        f"{cd_join} {ot_join}"
    )
    rows = conn.execute(sql).fetchall()
    return tuple(
        (
            str(r["disease_id"]),
            str(r["name"]),
            int(r["claim_count"]),
            int(r["paper_count"]),
            int(r["open_targets_row_count"]),
            bool(r["has_node"]),
        )
        for r in rows
    )


def _sort_disease_rows(
    rows: list[tuple[str, str, int, int, int, bool]],
    sort_key: str,
) -> list[tuple[str, str, int, int, int, bool]]:
    if sort_key == "claims":
        return sorted(rows, key=lambda r: (-r[2], -r[3], -r[4], r[0]))
    if sort_key == "papers":
        return sorted(rows, key=lambda r: (-r[3], -r[2], -r[4], r[0]))
    if sort_key == "name":
        return sorted(rows, key=lambda r: (r[1].lower(), r[0]))
    return sorted(rows, key=lambda r: r[0])


def list_diseases(
    db_path: Path,
    *,
    q: str | None = None,
    sort: str | None = "claims",
    limit: str | int | None = DEFAULT_LIMIT,
    offset: str | int | None = 0,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> tuple[str, dict[str, Any]]:
    """Return `(build_commit, payload)` listing diseases present in `a4b_map.sqlite` with counts."""
    clean_q = validate_substring_query(q)
    clean_sort = validate_disease_sort(sort)
    clean_limit = validate_limit(limit)
    clean_offset = validate_offset(offset)

    stat_key = _stat_db(db_path)
    conn = _open_verified_ro(db_path)
    try:
        def _check_or_hit() -> tuple[str, str, tuple[tuple[str, str, int, int, int, bool], ...] | None]:
            build_commit, built_at = _check_required_tables_and_meta(conn)
            cache_key = (*stat_key, build_commit, built_at)
            with _DISEASE_SUMMARY_LOCK:
                cached = _DISEASE_SUMMARY_CACHE.get(cache_key)
                if cached is not None:
                    _DISEASE_SUMMARY_CACHE.move_to_end(cache_key)
            return build_commit, built_at, cached

        build_commit, built_at, summary = run_with_progress_timeout(
            conn, _check_or_hit, timeout_seconds=timeout_seconds, steps=progress_steps
        )
        if summary is None:
            cache_key = (*stat_key, build_commit, built_at)
            cold_timeout = (
                max(float(timeout_seconds), DEFAULT_COLD_LOAD_TIMEOUT_SECONDS)
                if float(timeout_seconds) >= QUERY_TIMEOUT_SECONDS
                else float(timeout_seconds)
            )
            with _DISEASE_BUILD_LOCK:
                with _DISEASE_SUMMARY_LOCK:
                    summary = _DISEASE_SUMMARY_CACHE.get(cache_key)
                    if summary is not None:
                        _DISEASE_SUMMARY_CACHE.move_to_end(cache_key)
                if summary is None:
                    summary = run_with_progress_timeout(
                        conn,
                        lambda: _load_disease_summary_rows(conn),
                        timeout_seconds=cold_timeout,
                        steps=progress_steps,
                    )
                    with _DISEASE_SUMMARY_LOCK:
                        _DISEASE_SUMMARY_CACHE[cache_key] = summary
                        _DISEASE_SUMMARY_CACHE.move_to_end(cache_key)
                        while len(_DISEASE_SUMMARY_CACHE) > _DISEASE_CACHE_MAX_ENTRIES:
                            _DISEASE_SUMMARY_CACHE.popitem(last=False)
    except sqlite3.DatabaseError as exc:
        raise DatabaseUnavailableError("map database query failed") from exc
    finally:
        conn.close()

    if clean_q is not None:
        needle = clean_q.casefold()
        filtered = [r for r in summary if needle in r[0].casefold() or needle in r[1].casefold()]
    else:
        filtered = list(summary)
    ordered = _sort_disease_rows(filtered, clean_sort)
    page = ordered[clean_offset : clean_offset + clean_limit]
    payload = {
        "total": len(ordered),
        "limit": clean_limit,
        "offset": clean_offset,
        "sort": clean_sort,
        "diseases": [
            {
                "disease_id": r[0],
                "name": r[1],
                "claim_count": r[2],
                "paper_count": r[3],
                "open_targets_row_count": r[4],
                "has_node": r[5],
            }
            for r in page
        ],
    }
    assert_no_quote_fields(payload)
    return build_commit, payload


def get_disease(
    db_path: Path,
    disease_id: str,
    *,
    limit: str | int | None = DEFAULT_LIMIT,
    offset: str | int | None = 0,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> tuple[str, dict[str, Any] | None]:
    """Return `(build_commit, payload)` for a disease CURIE with paginated claims, links, papers, and Open Targets rows."""
    clean_id = validate_disease_curie(disease_id)
    clean_limit = validate_limit(limit)
    clean_offset = validate_offset(offset)

    def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
        has_cd = _table_exists(conn, "claim_diseases")
        has_ot = _table_exists(conn, "open_targets_derived")

        node_rows = conn.execute(
            f"SELECT {_NODE_SELECT_COLS} FROM nodes WHERE registry_id = ? AND kind = 'disease' ORDER BY node_id ASC",
            (clean_id,),
        ).fetchall()
        nodes = [_node_row_to_dict(r) for r in node_rows]
        node_ids = [n["node_id"] for n in nodes]

        claim_id_parts: list[str] = []
        claim_id_params: list[Any] = []
        if has_cd:
            claim_id_parts.append("SELECT claim_id FROM claim_diseases WHERE disease_id = ?")
            claim_id_params.append(clean_id)
        if node_ids:
            ph = ",".join("?" for _ in node_ids)
            claim_id_parts.append(f"SELECT claim_id FROM claims WHERE subject_id IN ({ph}) OR object_id IN ({ph})")
            claim_id_params.extend([*node_ids, *node_ids])

        ot_total = 0
        ot_name: str | None = None
        ot_rows: list[dict[str, Any]] = []
        if has_ot:
            ot_meta = conn.execute(
                "SELECT COUNT(*), MIN(disease_name) FROM open_targets_derived "
                "WHERE disease_id = ? AND licence_layer = 'open_core'",
                (clean_id,),
            ).fetchone()
            ot_total = int(ot_meta[0]) if ot_meta is not None else 0
            if ot_meta is not None and ot_meta[1]:
                ot_name = str(ot_meta[1])
            if ot_total > 0:
                raw_ot = conn.execute(
                    f"SELECT {_OT_SELECT_COLS} FROM open_targets_derived "
                    "WHERE disease_id = ? AND licence_layer = 'open_core' "
                    "ORDER BY (rank IS NULL) ASC, rank ASC, row_id ASC LIMIT ? OFFSET ?",
                    (clean_id, clean_limit, clean_offset),
                ).fetchall()
                ot_rows = [_ot_row_to_dict(r) for r in raw_ot]

        claim_total = 0
        claims: list[dict[str, Any]] = []
        link_total = 0
        links: list[dict[str, Any]] = []
        paper_total = 0
        papers: list[dict[str, Any]] = []

        if claim_id_parts:
            cte_claims = f"WITH matched_claims AS ({' UNION '.join(claim_id_parts)})"
            c_total_row = conn.execute(
                f"{cte_claims} SELECT COUNT(*) FROM claims c JOIN matched_claims mc ON mc.claim_id = c.claim_id",
                claim_id_params,
            ).fetchone()
            claim_total = int(c_total_row[0]) if c_total_row is not None else 0
            if claim_total > 0:
                c_select = ", ".join(f"c.{col.strip()}" for col in _CLAIM_SELECT_COLS.split(","))
                c_rows = conn.execute(
                    f"{cte_claims} SELECT {c_select} FROM claims c "
                    "JOIN matched_claims mc ON mc.claim_id = c.claim_id "
                    "ORDER BY c.claim_id ASC LIMIT ? OFFSET ?",
                    [*claim_id_params, clean_limit, clean_offset],
                ).fetchall()
                claims = [_claim_row_to_dict(r) for r in c_rows]

                p_total_row = conn.execute(
                    f"{cte_claims} "
                    "SELECT COUNT(DISTINCT p.paper_id) FROM papers p "
                    "JOIN claims c ON c.paper_id = p.paper_id "
                    "JOIN matched_claims mc ON mc.claim_id = c.claim_id",
                    claim_id_params,
                ).fetchone()
                paper_total = int(p_total_row[0]) if p_total_row is not None else 0
                if paper_total > 0:
                    p_select = ", ".join(f"p.{col.strip()}" for col in _PAPER_SELECT_COLS.split(","))
                    p_rows = conn.execute(
                        f"{cte_claims} "
                        f"SELECT DISTINCT {p_select} FROM papers p "
                        "JOIN claims c ON c.paper_id = p.paper_id "
                        "JOIN matched_claims mc ON mc.claim_id = c.claim_id "
                        "ORDER BY (p.added_at IS NULL) ASC, p.added_at DESC, p.paper_id ASC "
                        "LIMIT ? OFFSET ?",
                        [*claim_id_params, clean_limit, clean_offset],
                    ).fetchall()
                    papers = [_paper_row_to_dict(r) for r in p_rows]

        link_key_parts: list[str] = []
        link_key_params: list[Any] = []
        if claim_id_parts:
            link_key_parts.append(
                f"SELECT DISTINCT c.link_key FROM claims c "
                f"JOIN ({' UNION '.join(claim_id_parts)}) mc ON mc.claim_id = c.claim_id"
            )
            link_key_params.extend(claim_id_params)
        if node_ids:
            ph = ",".join("?" for _ in node_ids)
            link_key_parts.append(f"SELECT link_key FROM links WHERE source_id IN ({ph}) OR target_id IN ({ph})")
            link_key_params.extend([*node_ids, *node_ids])

        if link_key_parts:
            cte_links = f"WITH matched_links AS ({' UNION '.join(link_key_parts)})"
            lk_total_row = conn.execute(
                f"{cte_links} SELECT COUNT(*) FROM links l JOIN matched_links ml ON ml.link_key = l.link_key",
                link_key_params,
            ).fetchone()
            link_total = int(lk_total_row[0]) if lk_total_row is not None else 0
            if link_total > 0:
                l_select = ", ".join(f"l.{col.strip()}" for col in _LINK_SELECT_COLS.split(","))
                lk_rows = conn.execute(
                    f"{cte_links} SELECT {l_select} FROM links l "
                    "JOIN matched_links ml ON ml.link_key = l.link_key "
                    "ORDER BY CASE WHEN l.status = 'edge' THEN 0 ELSE 1 END, "
                    "l.paper_count DESC, l.claim_count DESC, l.link_id ASC LIMIT ? OFFSET ?",
                    [*link_key_params, clean_limit, clean_offset],
                ).fetchall()
                links = [_link_row_to_dict(r) for r in lk_rows]

        if not nodes and claim_total == 0 and link_total == 0 and ot_total == 0:
            return None

        disease_name = nodes[0]["label"] if nodes else (ot_name or clean_id)
        return {
            "disease_id": clean_id,
            "name": disease_name,
            "nodes": nodes,
            "counts": {
                "claims": claim_total,
                "links": link_total,
                "papers": paper_total,
                "open_targets_rows": ot_total,
            },
            "limit": clean_limit,
            "offset": clean_offset,
            "claims": claims,
            "links": links,
            "papers": papers,
            "open_targets_rows": ot_rows,
        }

    build_commit, payload = _run_guarded_query(
        db_path,
        _query,
        timeout_seconds=timeout_seconds,
        progress_steps=progress_steps,
    )
    if payload is not None:
        assert_no_quote_fields(payload)
    return build_commit, payload


def get_node(
    db_path: Path,
    node_id: str,
    *,
    limit: str | int | None = DEFAULT_LIMIT,
    offset: str | int | None = 0,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> tuple[str, dict[str, Any] | None]:
    """Return `(build_commit, payload)` for a node/concept ID or CURIE with paginated incident links and claims."""
    clean_node = validate_node_id_param(node_id)
    clean_limit = validate_limit(limit)
    clean_offset = validate_offset(offset)

    def _query(conn: sqlite3.Connection) -> dict[str, Any] | None:
        if is_full_node_id(clean_node) or is_paper_scoped_node_id(clean_node):
            matched_rows = conn.execute(
                f"SELECT {_NODE_SELECT_COLS} FROM nodes WHERE node_id = ? ORDER BY node_id ASC",
                (clean_node,),
            ).fetchall()
        else:
            matched_rows = conn.execute(
                f"SELECT {_NODE_SELECT_COLS} FROM nodes WHERE node_id = ? OR registry_id = ? ORDER BY node_id ASC",
                (clean_node, clean_node),
            ).fetchall()
        if not matched_rows:
            return None

        nodes = [_node_row_to_dict(r) for r in matched_rows]
        node_ids = [n["node_id"] for n in nodes]
        ph = ",".join("?" for _ in node_ids)

        link_total_row = conn.execute(
            f"SELECT COUNT(*) FROM links WHERE source_id IN ({ph}) OR target_id IN ({ph})",
            [*node_ids, *node_ids],
        ).fetchone()
        link_total = int(link_total_row[0]) if link_total_row is not None else 0
        link_rows = (
            conn.execute(
                f"SELECT {_LINK_SELECT_COLS} FROM links "
                f"WHERE source_id IN ({ph}) OR target_id IN ({ph}) "
                "ORDER BY CASE WHEN status = 'edge' THEN 0 ELSE 1 END, "
                "paper_count DESC, claim_count DESC, link_id ASC LIMIT ? OFFSET ?",
                [*node_ids, *node_ids, clean_limit, clean_offset],
            ).fetchall()
            if link_total > 0
            else []
        )

        claim_total_row = conn.execute(
            f"SELECT COUNT(*) FROM claims WHERE subject_id IN ({ph}) OR object_id IN ({ph})",
            [*node_ids, *node_ids],
        ).fetchone()
        claim_total = int(claim_total_row[0]) if claim_total_row is not None else 0
        claim_rows = (
            conn.execute(
                f"SELECT {_CLAIM_SELECT_COLS} FROM claims "
                f"WHERE subject_id IN ({ph}) OR object_id IN ({ph}) "
                "ORDER BY claim_id ASC LIMIT ? OFFSET ?",
                [*node_ids, *node_ids, clean_limit, clean_offset],
            ).fetchall()
            if claim_total > 0
            else []
        )

        return {
            "node_id": clean_node,
            "node": nodes[0],
            "nodes": nodes,
            "counts": {
                "links": link_total,
                "claims": claim_total,
            },
            "limit": clean_limit,
            "offset": clean_offset,
            "links": [_link_row_to_dict(r) for r in link_rows],
            "claims": [_claim_row_to_dict(r) for r in claim_rows],
        }

    build_commit, payload = _run_guarded_query(
        db_path,
        _query,
        timeout_seconds=timeout_seconds,
        progress_steps=progress_steps,
    )
    if payload is not None:
        assert_no_quote_fields(payload)
    return build_commit, payload
