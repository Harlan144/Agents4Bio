"""Incremental builder and updater for serving SQLite databases (`a4b_map.sqlite` and `a4b_map_fts.sqlite`)."""

from __future__ import annotations

import collections
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterator

from a4b._release import sha256_file
from a4b._sqlite import sqlite3
from a4b.claim_identity import (
    build_two_paper_edge_record,
    claim_end,
    claim_link_key,
    claim_node,
    evaluate_group_independence,
)
from a4b.concepts import load_concept_cards
from a4b.map_postprocess import (
    _GENE_KINDS,
    _STRICT_ID_KIND_SET,
    _build_curated_synonym_lookup,
    _build_layer_projection,
    _canonical_node_for_layer,
    _node_label_priority,
    _parse_perturbation_key,
    _resolve_curated_synonym_term,
    _split_node_id,
    build_id_aliases,
    load_map_aliases,
)
from a4b.map_sqlite import (
    DATA_LICENSE_NOTE,
    MAP_SQLITE_FILENAME,
    MAP_SQLITE_SCHEMA_VERSION,
    MAP_SQLITE_SHA256_FILENAME,
    OPEN_CORE_LAYER,
    _DEMO_PAPER_IDS,
    _DOI_RE,
    _MONDO_ID_RE,
    _PMCID_RE,
    _SAFE_ENTRY_REL_RE,
    _PrivateStringChecker,
    _assert_no_private_strings,
    _clean_opt_text,
    _create_schema,
    _ctx_list,
    _insert_batches,
    _load_leak_matcher,
    _namespace_for_registry_id,
    _open_core_sources,
    _paper_extras_from_doc,
    _project_claim_feed_meta,
    _require_open_core_source,
    _resolve_build_commit,
    _runtime_forbidden_tokens,
    _safe_contributor_handle,
    _utc_timestamp_iso,
)
from a4b.normaliser import entry_version, read_entry
from a4b.registry import Registry, find_repo_root
from a4b.schema_v02 import fixed_list, qualified_id, safe_yaml_load
from a4b.server import read_health_payload
from a4b.server.fts import (
    API_VERSION,
    FTS_DB_FILENAME,
    _NodeLabelLookup,
    _PaperYearLookup,
    _build_link_payload,
    _bundle_ids_fetch_chunks,
    assert_no_quote_fields,
    build_fts_index,
    validate_fts_db,
    validate_map_sqlite_no_quotes,
)
from a4b.site import (
    CLAIM_VERIFICATION_CODE,
    CLAIM_VERIFICATION_LABELS,
    FAMILIES,
    PREDICATES,
    _Sources,
    _as_recorded,
    _clean_title,
    _entry_claims_map_rows,
    _entry_contributor_key,
    _entry_rel_path,
    _paper_url,
    _source_table,
    drug_name,
    plain,
)
from a4b.verification import (
    DEFAULT_VERIFICATION_STATUS,
    resolve_papers_verification_statuses,
    verification_label,
)

REQUIRED_SERVE_TABLES: frozenset[str] = frozenset(
    {
        "meta",
        "papers",
        "nodes",
        "links",
        "claims",
        "claim_diseases",
        "method_performance_claims",
        "open_targets_derived",
        "two_paper_edges",
    }
)

_SQL_IN_BATCH = 500
_PAIR_COUNT_VALUES_BATCH = 300
_FAMILY_LABELS: dict[str, str] = {**PREDICATES, **FAMILIES}
_AUX_V2_META_KEY = "aux_v2"
_AUX_V3_META_KEY = "aux_v3"
_FTS_KEYED_VERSION = 1
_FICLONE = 0x40049409
_LINK_VALUE_COLS: tuple[str, ...] = (
    "source_id",
    "target_id",
    "directed",
    "predicate_family",
    "predicate_family_label",
    "status",
    "direction_consensus",
    "directions_agree",
    "directions_json",
    "independence_rule",
    "claim_count",
    "paper_count",
    "supporting_papers",
    "context_json",
)


def _chunks(items: Sequence[Any], size: int = _SQL_IN_BATCH) -> Iterator[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def _ensure_not_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing to use symlink for {label}: {path}")


def _checkpoint_sqlite_delete_journal(db_path: Path) -> None:
    """Checkpoint any WAL state and switch `db_path` to DELETE journal mode with no sidecars."""
    _ensure_not_symlink(db_path, str(db_path))
    if not db_path.is_file():
        raise FileNotFoundError(f"SQLite file not found: {db_path}")
    wal_path = db_path.with_name(db_path.name + "-wal")
    shm_path = db_path.with_name(db_path.name + "-shm")
    conn = sqlite3.connect(db_path)
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode != "delete" or wal_path.exists() or shm_path.exists():
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("PRAGMA journal_mode = DELETE")
            conn.commit()
    finally:
        conn.close()
    for sidecar in (wal_path, shm_path):
        if sidecar.exists():
            raise RuntimeError(f"SQLite sidecar remains after checkpoint: {sidecar}")


def _hardlink_atomic(src_path: Path, dst_path: Path) -> None:
    """Atomically hardlink `src_path` onto `dst_path`, falling back to backup copy on EXDEV."""
    _ensure_not_symlink(src_path, str(src_path))
    _ensure_not_symlink(dst_path, str(dst_path))
    if not src_path.is_file():
        raise FileNotFoundError(f"SQLite source file not found: {src_path}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.parent / f".{dst_path.name}.{os.getpid()}.{time.monotonic_ns()}.link"
    try:
        os.link(src_path, tmp_path)
        os.replace(tmp_path, dst_path)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            _sqlite_backup_file(src_path, dst_path, set_delete_journal=True)
            return
        raise
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _try_ficlone_or_backup(src_path: Path, dst_path: Path) -> None:
    """Create an isolated copy via FICLONE on same-device DELETE-journal DBs, else `.backup()`."""
    _ensure_not_symlink(src_path, str(src_path))
    _ensure_not_symlink(dst_path, str(dst_path))
    if not src_path.is_file():
        raise FileNotFoundError(f"SQLite source file not found: {src_path}")
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    wal_path = src_path.with_name(src_path.name + "-wal")
    shm_path = src_path.with_name(src_path.name + "-shm")
    same_dev = src_path.stat().st_dev == dst_path.parent.stat().st_dev
    if same_dev and not wal_path.exists() and not shm_path.exists():
        conn = sqlite3.connect(f"{src_path.resolve(strict=True).as_uri()}?mode=ro", uri=True)
        try:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        finally:
            conn.close()
        if mode == "delete":
            fd, tmp_str = tempfile.mkstemp(dir=dst_path.parent, prefix=f".{dst_path.name}.")
            os.close(fd)
            tmp_path = Path(tmp_str)
            try:
                with open(src_path, "rb") as src_fh, open(tmp_path, "wb") as dst_fh:
                    fcntl.ioctl(dst_fh.fileno(), _FICLONE, src_fh.fileno())
                os.chmod(tmp_path, 0o644)
                os.replace(tmp_path, dst_path)
                return
            except (OSError, AttributeError):
                pass
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()
    _sqlite_backup_file(src_path, dst_path, set_delete_journal=True)


def _sqlite_backup_file(src_path: Path, dst_path: Path, *, set_delete_journal: bool = True) -> None:
    """Copy a SQLite database via `.backup()` to a temp file and atomically replace `dst_path`."""
    _ensure_not_symlink(src_path, str(src_path))
    _ensure_not_symlink(dst_path, str(dst_path))
    if not src_path.is_file():
        raise FileNotFoundError(f"SQLite source file not found: {src_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(dir=dst_path.parent, prefix=f".{dst_path.name}.")
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        src_uri = f"{src_path.resolve(strict=True).as_uri()}?mode=ro"
        src_conn = sqlite3.connect(src_uri, uri=True)
        try:
            dst_conn = sqlite3.connect(tmp_path)
            try:
                src_conn.backup(dst_conn)
                if set_delete_journal:
                    dst_conn.execute("PRAGMA journal_mode = DELETE")
                dst_conn.commit()
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dst_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _create_incremental_meta_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS _incremental_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """
    )


def _set_incremental_meta(conn: sqlite3.Connection, values: Mapping[str, str]) -> None:
    _create_incremental_meta_table(conn)
    conn.executemany(
        "INSERT INTO _incremental_meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [(str(k), str(v)) for k, v in values.items()],
    )


def _ensure_incremental_aux_structures(conn: sqlite3.Connection) -> None:
    """Ensure partial/composite indexes and O(batch) auxiliary tables exist and are backfilled once."""
    _create_incremental_meta_table(conn)
    existing_markers = {
        str(r[0])
        for r in conn.execute(
            "SELECT key FROM _incremental_meta WHERE key IN (?, ?)",
            (_AUX_V2_META_KEY, _AUX_V3_META_KEY),
        ).fetchall()
    }
    if _AUX_V3_META_KEY in existing_markers:
        return

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_claims_nonempty_evidence_summary "
        "ON claims(claim_id) WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != ''"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_nodes_kind_disease "
        "ON nodes(registry_id, label, claim_count, paper_count) "
        "WHERE kind = 'disease' AND registry_id IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_links_src_fam_tgt "
        "ON links(source_id, predicate_family, target_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_two_paper_edges_src_fam_tgt "
        "ON two_paper_edges(source_id, predicate_family, target_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_claims_link_key_cid "
        "ON claims(link_key, claim_id)"
    )
    if _table_exists(conn, "link_bundles"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_link_bundles_layer_src_tgt_fam "
            "ON link_bundles(layer, source_cluster_id, target_cluster_id, predicate_family)"
        )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS _node_paper_counts (
            node_id TEXT NOT NULL,
            paper_id TEXT NOT NULL,
            total_refs INTEGER NOT NULL,
            non_oq_claims INTEGER NOT NULL,
            PRIMARY KEY (node_id, paper_id)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_npc_paper ON _node_paper_counts(paper_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS _contributor_stats (
            contributor_handle TEXT PRIMARY KEY,
            paper_count INTEGER NOT NULL,
            claim_count INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contrib_stats_rank "
        "ON _contributor_stats(paper_count DESC, claim_count DESC, contributor_handle ASC)"
    )
    if _AUX_V2_META_KEY not in existing_markers:
        conn.execute("DELETE FROM _node_paper_counts")
        conn.execute(
            """
            INSERT INTO _node_paper_counts(node_id, paper_id, total_refs, non_oq_claims)
            SELECT
                node_id,
                paper_id,
                COUNT(*) AS total_refs,
                SUM(CASE WHEN claim_type != 'open_question' THEN 1 ELSE 0 END) AS non_oq_claims
            FROM (
                SELECT subject_id AS node_id, paper_id, claim_id, claim_type FROM claims
                UNION
                SELECT object_id AS node_id, paper_id, claim_id, claim_type FROM claims
            )
            GROUP BY node_id, paper_id
            """
        )
        conn.execute("DELETE FROM _contributor_stats")
        conn.execute(
            """
            INSERT INTO _contributor_stats(contributor_handle, paper_count, claim_count)
            SELECT
                contributor_handle,
                COUNT(*) AS paper_count,
                COALESCE(SUM(claim_count), 0) AS claim_count
            FROM papers
            WHERE contributor_handle IS NOT NULL AND TRIM(contributor_handle) != ''
            GROUP BY contributor_handle
            """
        )
        _set_incremental_meta(conn, {_AUX_V2_META_KEY: "1", _AUX_V3_META_KEY: "1"})
    else:
        _set_incremental_meta(conn, {_AUX_V3_META_KEY: "1"})


def _validate_map_tables(conn: sqlite3.Connection, label: str) -> None:
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if r[0]
    }
    missing = REQUIRED_SERVE_TABLES - tables
    if missing:
        raise ValueError(f"{label} missing required v0.3 tables: {', '.join(sorted(missing))}")
    validate_map_sqlite_no_quotes(conn)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (name,),
    ).fetchone()
    return row is not None


def _ensure_fts_key_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS _fts_doc_keys (
            item_type TEXT NOT NULL,
            item_key TEXT NOT NULL,
            doc_id INTEGER NOT NULL UNIQUE,
            PRIMARY KEY (item_type, item_key)
        )
        """
    )


def _ensure_fts_hash_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS _fts_doc_hashes (
            doc_id INTEGER PRIMARY KEY,
            fts_hash TEXT NOT NULL
        )
        """
    )


def _compute_fts_doc_hash(rank_score: int, payload_json: str, title_text: str, meta_text: str) -> str:
    h = hashlib.sha256()
    h.update(str(rank_score).encode("utf-8"))
    h.update(b"\x00")
    h.update(payload_json.encode("utf-8"))
    h.update(b"\x00")
    h.update(title_text.encode("utf-8"))
    h.update(b"\x00")
    h.update(meta_text.encode("utf-8"))
    return h.hexdigest()


def _ensure_fts_incremental_meta_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS _fts_incremental_meta (
            keyed_version INTEGER PRIMARY KEY,
            doc_count INTEGER NOT NULL
        )
        """
    )


def _set_fts_incremental_meta(conn: sqlite3.Connection, doc_count: int) -> None:
    _ensure_fts_incremental_meta_table(conn)
    conn.execute("DELETE FROM _fts_incremental_meta")
    conn.execute(
        "INSERT INTO _fts_incremental_meta(keyed_version, doc_count) VALUES (?, ?)",
        (_FTS_KEYED_VERSION, int(doc_count)),
    )


def _build_fts_with_keys(
    map_db_path: Path,
    fts_db_path: Path,
    *,
    concepts_dir: Path | None = None,
) -> dict[str, Any]:
    """Build `a4b_map_fts.sqlite` via `build_fts_index` and attach `_fts_doc_keys` atomically."""
    _ensure_not_symlink(map_db_path, "map_db_path")
    _ensure_not_symlink(fts_db_path, "fts_db_path")
    fts_db_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(dir=fts_db_path.parent, prefix=f".{fts_db_path.name}.")
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        tmp_path.unlink()
        res = build_fts_index(
            map_db_path,
            tmp_path,
            concepts_dir=concepts_dir,
            include_doc_keys=True,
        )
        fts_conn = sqlite3.connect(tmp_path)
        try:
            if not _table_exists(fts_conn, "_fts_doc_keys"):
                raise ValueError("build_fts_index(include_doc_keys=True) did not create _fts_doc_keys")
            if not _table_exists(fts_conn, "_fts_incremental_meta"):
                raise ValueError("build_fts_index(include_doc_keys=True) did not create _fts_incremental_meta")
            fts_meta_row = fts_conn.execute(
                "SELECT node_count, link_count FROM fts_meta LIMIT 1"
            ).fetchone()
            inc_meta_row = fts_conn.execute(
                "SELECT doc_count FROM _fts_incremental_meta WHERE keyed_version = 1 LIMIT 1"
            ).fetchone()
            if fts_meta_row is None or inc_meta_row is None:
                raise ValueError("fts_meta or _fts_incremental_meta missing after build_fts_index")
            expected_docs = int(fts_meta_row[0]) + int(fts_meta_row[1])
            map_conn = sqlite3.connect(f"{map_db_path.resolve(strict=True).as_uri()}?mode=ro", uri=True)
            try:
                if _table_exists(map_conn, "link_bundles") and _table_exists(map_conn, "node_clusters"):
                    expected_docs += int(
                        map_conn.execute(
                            "SELECT COUNT(*) FROM link_bundles WHERE layer = 'L2'"
                        ).fetchone()[0]
                    )
            finally:
                map_conn.close()
            if int(inc_meta_row[0]) != expected_docs:
                raise ValueError(
                    f"FTS incremental meta mismatch: doc_count={inc_meta_row[0]} vs expected={expected_docs}"
                )
        finally:
            fts_conn.close()

        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, fts_db_path)
        res["fts_path"] = str(fts_db_path)
        return res
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _node_fts_row(
    nd: sqlite3.Row,
    concept_meta_by_id: Mapping[str, Mapping[str, Any]],
) -> tuple[str, str, int | None, str, str, int, str, str, str]:
    payload = {
        "node_id": str(nd["node_id"]),
        "registry_id": str(nd["registry_id"]) if nd["registry_id"] is not None else None,
        "label": str(nd["label"]),
        "kind": str(nd["kind"]),
        "kind_label": str(nd["kind_label"]),
        "namespace": str(nd["namespace"]) if nd["namespace"] is not None else None,
        "taxon": str(nd["taxon"]) if nd["taxon"] is not None else None,
        "has_registry_id": bool(nd["has_registry_id"]),
        "n_claims": int(nd["claim_count"]),
        "n_papers": int(nd["paper_count"]),
    }
    assert_no_quote_fields(payload)
    rank_score = int(nd["paper_count"]) * 1000 + int(nd["claim_count"])
    title_text = " ".join(x for x in (str(nd["label"]), str(nd["registry_id"] or ""), str(nd["node_id"])) if x)
    cc_meta = concept_meta_by_id.get(str(nd["registry_id"] or "")) if str(nd["kind"]) == "concept" else None
    meta_parts = [
        str(nd["kind"]),
        str(nd["kind_label"]),
        str(nd["namespace"] or ""),
        str(nd["taxon"] or ""),
    ]
    if cc_meta is not None:
        meta_parts.append(str(cc_meta.get("short_definition") or ""))
        meta_parts.extend(str(s) for s in (cc_meta.get("synonyms") or ()))
    meta_text = " ".join(x for x in meta_parts if x)
    return (
        "node",
        str(nd["kind"]),
        None,
        str(nd["kind"]),
        "",
        rank_score,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        title_text,
        meta_text,
    )


def _populate_open_targets_from_views(
    conn: sqlite3.Connection,
    views_dir: Path,
    *,
    repo_root: Path,
    leak_checker: _PrivateStringChecker,
) -> int:
    """Populate `open_targets_derived` directly from `views_dir/edges_open_core.sqlite` with licence guards."""
    _ensure_not_symlink(views_dir, "views_dir")
    if not views_dir.is_dir():
        raise FileNotFoundError(f"views_dir not found: {views_dir}")
    edge_db = views_dir / f"edges_{OPEN_CORE_LAYER}.sqlite"
    _ensure_not_symlink(edge_db, str(edge_db))
    if not edge_db.is_file():
        raise FileNotFoundError(f"required open-core edge view missing: {edge_db}")

    licence_table = _open_core_sources(repo_root)
    sources = _Sources(_source_table())

    vconn = sqlite3.connect(f"{edge_db.resolve(strict=True).as_uri()}?mode=ro", uri=True)
    vconn.row_factory = sqlite3.Row
    try:
        edge_rows = vconn.execute("SELECT * FROM edges").fetchall()
    finally:
        vconn.close()

    for r in edge_rows:
        src_id = str(r["original_source"])
        layer = r["licence_layer"]
        _require_open_core_source(src_id, layer, licence_table, f"edges_{OPEN_CORE_LAYER}.sqlite")

    diseases: dict[str, str] = {}
    gene_rows_by_disease: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
    dd_rows_by_disease: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
    dt_rows: list[sqlite3.Row] = []

    for r in edge_rows:
        stype = str(r["subject_type"])
        otype = str(r["object_type"])
        if otype == "disease" and stype in ("gene", "drug"):
            did = str(r["object_id"])
            diseases.setdefault(did, str(r["object_name"] or did))
            if stype == "gene":
                gene_rows_by_disease[did].append(r)
            else:
                dd_rows_by_disease[did].append(r)
        elif stype == "drug" and otype == "gene":
            dt_rows.append(r)

    candidates: list[tuple[Any, ...]] = []
    for did in sorted(diseases):
        dname = diseases[did]
        genes_grouped: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
        for r in gene_rows_by_disease.get(did, ()):
            genes_grouped[str(r["subject_id"])].append(r)

        gene_order: list[tuple[tuple[bool, float, str], str]] = []
        for gid, grows in genes_grouped.items():
            non_agg_scores = [
                float(r["score"])
                for r in grows
                if r["original_source"] != "open_targets" and r["score"] is not None
            ]
            best_score = max(non_agg_scores) if non_agg_scores else None
            gene_order.append(((best_score is None, -(best_score or 0.0), gid), gid))
        gene_order.sort()
        rank_by_gene = {gid: idx for idx, (_, gid) in enumerate(gene_order, start=1)}

        for gid, grows in genes_grouped.items():
            gsym = str(grows[0]["subject_name"] or "no symbol given")
            rank = rank_by_gene[gid]
            for r in grows:
                src_id = str(r["original_source"])
                _require_open_core_source(src_id, r["licence_layer"], licence_table, f"{did} gene {gid}")
                candidates.append(
                    (
                        did,
                        dname,
                        "gene",
                        gid,
                        gsym,
                        None,
                        r["relationship_type"] or "associated_with_disease",
                        src_id,
                        sources.name(src_id),
                        sources.terms(src_id),
                        OPEN_CORE_LAYER,
                        float(r["score"]) if r["score"] is not None else None,
                        r["release"],
                        rank,
                    )
                )

        linked_drugs: set[str] = set()
        gene_ids = set(genes_grouped)
        for r in dd_rows_by_disease.get(did, ()):
            drug_id = str(r["subject_id"])
            linked_drugs.add(drug_id)
            src_id = str(r["original_source"])
            _require_open_core_source(src_id, r["licence_layer"], licence_table, f"{did} drug {drug_id}")
            candidates.append(
                (
                    did,
                    dname,
                    "drug",
                    drug_id,
                    drug_name(r["subject_name"]),
                    None,
                    "drug_disease",
                    src_id,
                    sources.name(src_id),
                    sources.terms(src_id),
                    OPEN_CORE_LAYER,
                    None,
                    None,
                    None,
                )
            )

        for r in dt_rows:
            drug_id = str(r["subject_id"])
            target_gid = str(r["object_id"])
            if drug_id not in linked_drugs and target_gid not in gene_ids:
                continue
            src_id = str(r["original_source"])
            _require_open_core_source(src_id, r["licence_layer"], licence_table, f"{did} drug {drug_id} targets")
            candidates.append(
                (
                    did,
                    dname,
                    "drug_target",
                    drug_id,
                    drug_name(r["subject_name"]),
                    target_gid,
                    str(r["relationship_source"] or "target"),
                    src_id,
                    sources.name(src_id),
                    sources.terms(src_id),
                    OPEN_CORE_LAYER,
                    None,
                    None,
                    None,
                )
            )

    candidates.sort(key=lambda row: (row[0], row[2], row[3], row[5] or "", row[6] or "", row[7]))

    def _iter_rows() -> Iterator[tuple[Any, ...]]:
        for idx, cand in enumerate(candidates, start=1):
            row = (idx, *cand)
            leak_checker.check_row(row, f"open_targets_derived[{idx}]")
            yield row

    return _insert_batches(
        conn,
        "INSERT INTO open_targets_derived VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        _iter_rows(),
    )


def _discover_paper_dirs(papers_root: Path) -> list[Path]:
    _ensure_not_symlink(papers_root, "papers_root")
    if not papers_root.is_dir():
        raise FileNotFoundError(f"papers_root not found: {papers_root}")
    dirs: list[Path] = []
    for p_yaml in sorted(papers_root.rglob("paper.yaml")):
        _ensure_not_symlink(p_yaml, str(p_yaml))
        dirs.append(p_yaml.parent)
    return dirs


def _common_papers_root(paper_dirs: Sequence[Path]) -> Path | None:
    if not paper_dirs:
        return None
    resolved = [Path(d).resolve() for d in paper_dirs]
    if all(len(p.name) > 7 and p.parent.name == p.name[:7] for p in resolved):
        grandparents = {p.parent.parent for p in resolved}
        if len(grandparents) == 1:
            return next(iter(grandparents))
    if len(resolved) == 1:
        parent = resolved[0].parent
        if len(resolved[0].name) >= 7 and parent.name == resolved[0].name[:7]:
            return parent.parent
        return parent
    try:
        common = Path(os.path.commonpath([str(p) for p in resolved]))
    except ValueError:
        return None
    return common


def _entry_dataset_ids_local(entry: Mapping[str, Any]) -> list[str]:
    from a4b.claim_identity import dataset_ids_seen

    return dataset_ids_seen([dict(entry)])[entry["paper_id"]]


def _ctx_out_from_sig(sig_obj: Mapping[str, Any], strains: set[str]) -> dict[str, Any]:
    ctx_out = dict(sig_obj)
    clean_strains = sorted(s.strip() for s in strains if isinstance(s, str) and s.strip())
    if clean_strains:
        ctx_out["strain_or_population"] = clean_strains[0] if len(clean_strains) == 1 else clean_strains
    elif "strain_or_population" in ctx_out:
        ctx_out.pop("strain_or_population", None)
    return ctx_out


def _extract_strains_from_context_json(raw_json: str | None) -> set[str]:
    if not raw_json:
        return set()
    obj = json.loads(raw_json)
    if not isinstance(obj, dict):
        return set()
    val = obj.get("strain_or_population")
    if isinstance(val, str) and val.strip():
        return {val.strip()}
    if isinstance(val, list):
        return {str(x).strip() for x in val if isinstance(x, str) and x.strip()}
    return set()


def _parse_context_fields(ctx: Mapping[str, Any]) -> tuple[str | None, str | None, str | None, str | None, list[str]]:
    taxon = ctx.get("taxon") if isinstance(ctx.get("taxon"), str) else None
    disease_vals = _ctx_list(dict(ctx), "disease")
    diseases_ctx = ", ".join(disease_vals) or None
    tissues_ctx = ", ".join(_ctx_list(dict(ctx), "anatomy")) or None
    cells_ctx = ", ".join(_ctx_list(dict(ctx), "cell_type")) or None
    ctx_mondos = [d_ctx for d_ctx in disease_vals if _MONDO_ID_RE.fullmatch(d_ctx)]
    return taxon, diseases_ctx, tissues_ctx, cells_ctx, ctx_mondos


def _node_row_to_cm_node(row: Mapping[str, Any]) -> dict[str, Any]:
    nid = str(row["node_id"])
    _, _, raw_key = _split_node_id(nid)
    return {
        "id": nid,
        "kind": str(row["kind"]),
        "kind_label": str(row["kind_label"]),
        "key": raw_key,
        "label": str(row["label"]),
        "has_registry_id": bool(row["has_registry_id"]),
        "n_claims": int(row["claim_count"]),
        "n_papers": int(row["paper_count"]),
    }


def _needs_curated_taxa(node_dict: Mapping[str, Any]) -> bool:
    if node_dict.get("has_registry_id"):
        return False
    _, raw_kind, raw_key = _split_node_id(str(node_dict["id"]))
    if raw_kind in _STRICT_ID_KIND_SET:
        return True
    if raw_kind == "perturbation":
        parsed = _parse_perturbation_key(raw_key)
        return bool(parsed and parsed[1] in _STRICT_ID_KIND_SET)
    return False


def _collect_node_taxa_sql(
    conn: sqlite3.Connection,
    nodes_by_id: Mapping[str, Mapping[str, Any]],
) -> dict[str, set[str]]:
    need_ids = sorted(nid for nid, nd in nodes_by_id.items() if _needs_curated_taxa(nd))
    if not need_ids:
        return {}
    taxa: dict[str, set[str]] = collections.defaultdict(set)
    for chunk in _chunks(need_ids):
        ph = ",".join("?" for _ in chunk)
        for src_id, tgt_id, raw_ctx in conn.execute(
            f"SELECT source_id, target_id, context_json FROM links "
            f"WHERE source_id IN ({ph}) OR target_id IN ({ph})",
            [*chunk, *chunk],
        ).fetchall():
            if not raw_ctx:
                continue
            ctx = json.loads(raw_ctx)
            if isinstance(ctx, dict) and ctx.get("taxon") and not ctx.get("host_taxon"):
                tx = str(ctx["taxon"])
                src_s = str(src_id)
                tgt_s = str(tgt_id)
                if src_s in nodes_by_id:
                    taxa[src_s].add(tx)
                if tgt_s in nodes_by_id:
                    taxa[tgt_s].add(tx)
    return taxa


def _collect_raw_gene_ids(
    nodes_by_id: Mapping[str, Mapping[str, Any]],
    curated_lookup: dict[tuple[str, str], list[dict[str, Any]]],
    node_taxa: Mapping[str, set[str]],
) -> set[str]:
    raw_gene_ids: set[str] = set()
    for nid, node in nodes_by_id.items():
        _, raw_kind, raw_key = _split_node_id(nid)
        if node.get("has_registry_id"):
            if raw_kind in _GENE_KINDS:
                raw_gene_ids.add(raw_key)
            elif raw_kind == "perturbation":
                parsed = _parse_perturbation_key(raw_key)
                if parsed and parsed[1] in _GENE_KINDS:
                    raw_gene_ids.add(parsed[2])
        elif curated_lookup:
            lbl = str(node.get("label") or raw_key)
            if raw_kind in _GENE_KINDS:
                term = _resolve_curated_synonym_term(raw_kind, lbl, node_taxa.get(nid, set()), curated_lookup)
                if term is not None:
                    raw_gene_ids.add(str(term["id"]))
            elif raw_kind == "perturbation":
                parsed = _parse_perturbation_key(raw_key)
                if parsed and parsed[1] in _GENE_KINDS:
                    term = _resolve_curated_synonym_term(
                        parsed[1], parsed[2], node_taxa.get(nid, set()), curated_lookup
                    )
                    if term is not None:
                        raw_gene_ids.add(str(term["id"]))
    return raw_gene_ids


def _extract_context_ref_ids(ctx_obj: Mapping[str, Any]) -> set[str]:
    out: set[str] = set()
    for key in ("disease", "anatomy", "cell_type"):
        for val in _ctx_list(dict(ctx_obj), key):
            out.add(val)
    for key in ("cell_line", "taxon", "host_taxon"):
        val = ctx_obj.get(key)
        if isinstance(val, str) and val:
            out.add(val)
    delivery = ctx_obj.get("delivery")
    if isinstance(delivery, list) and len(delivery) >= 2 and isinstance(delivery[1], list):
        for site in delivery[1]:
            if isinstance(site, str) and site:
                out.add(site)
    return out


class IncrementalServeDB:
    """Incrementally maintains serving `a4b_map.sqlite` (v0.3) and `a4b_map_fts.sqlite`."""

    def __init__(
        self,
        map_db_path: Path | str,
        fts_db_path: Path | str,
        *,
        repo_root: Path | None = None,
    ) -> None:
        self.map_db_path = Path(map_db_path)
        self.fts_db_path = Path(fts_db_path)
        self.repo_root = find_repo_root(Path(repo_root) if repo_root else None)
        self._leak_matcher = _load_leak_matcher(self.repo_root)
        self._forbidden_tokens = _runtime_forbidden_tokens()
        self._leak_checker = _PrivateStringChecker(self._forbidden_tokens, self._leak_matcher)
        self._suppress_fts = False

    @contextmanager
    def _without_fts_updates(self) -> Iterator[None]:
        prev = self._suppress_fts
        self._suppress_fts = True
        try:
            yield
        finally:
            self._suppress_fts = prev

    def _concepts_dir(self) -> Path | None:
        cdir = self.repo_root / "concepts"
        return cdir if cdir.is_dir() else None

    def _load_concept_meta(self) -> dict[str, dict[str, Any]]:
        cdir = self._concepts_dir()
        if cdir is None:
            return {}
        return {cc["concept_id"]: cc for cc in load_concept_cards(cdir)}

    def _check_demo_paper(self, paper_id: str, paper_doc: Mapping[str, Any], pdir: Path) -> None:
        if paper_id in _DEMO_PAPER_IDS or paper_id.startswith("PMC_DEMO"):
            raise ValueError(f"demo paper {paper_id!r} must never enter {MAP_SQLITE_FILENAME}")
        contrib = (paper_doc.get("provenance") or {}).get("contributor")
        if contrib == "demo_seed":
            raise ValueError(f"demo entry {pdir} must never enter {MAP_SQLITE_FILENAME}")

    def seed_from_existing(
        self,
        src_map_db: Path | str,
        *,
        seed_commit: str,
        src_fts_db: Path | str | None = None,
    ) -> dict[str, Any]:
        """Seed serving DBs from an existing valid `a4b_map.sqlite` (and optional `a4b_map_fts.sqlite`)."""
        src_map = Path(src_map_db)
        commit = _resolve_build_commit(self.repo_root, seed_commit)
        _ensure_not_symlink(src_map, "src_map_db")
        _ensure_not_symlink(self.map_db_path, "map_db_path")
        _ensure_not_symlink(self.fts_db_path, "fts_db_path")
        if not src_map.is_file():
            raise FileNotFoundError(f"src_map_db not found: {src_map}")

        src_conn = sqlite3.connect(f"{src_map.resolve(strict=True).as_uri()}?mode=ro", uri=True)
        try:
            _validate_map_tables(src_conn, str(src_map))
            meta_rows = src_conn.execute("SELECT COUNT(*) FROM meta").fetchall()
            if int(meta_rows[0][0]) != 1:
                raise ValueError(f"expected 1 row in meta table of {src_map}, got {meta_rows[0][0]}")
        finally:
            src_conn.close()

        _sqlite_backup_file(src_map, self.map_db_path, set_delete_journal=True)

        conn = sqlite3.connect(self.map_db_path)
        conn.row_factory = sqlite3.Row
        try:
            _ensure_incremental_aux_structures(conn)
            _set_incremental_meta(
                conn,
                {
                    "seed_commit": commit,
                    "schema_version": MAP_SQLITE_SCHEMA_VERSION,
                },
            )
            conn.commit()
            meta_row = conn.execute("SELECT * FROM meta").fetchone()
        finally:
            conn.close()

        if src_fts_db is not None:
            src_fts = Path(src_fts_db)
            _sqlite_backup_file(src_fts, self.fts_db_path, set_delete_journal=True)
            fts_info = validate_fts_db(self.fts_db_path)
        else:
            fts_info = _build_fts_with_keys(
                self.map_db_path,
                self.fts_db_path,
                concepts_dir=self._concepts_dir(),
            )

        return {
            "map_db_path": str(self.map_db_path),
            "fts_db_path": str(self.fts_db_path),
            "seed_commit": commit,
            "schema_version": MAP_SQLITE_SCHEMA_VERSION,
            "paper_count": int(meta_row["paper_count"]),
            "claim_count": int(meta_row["claim_count"]),
            "node_count": int(meta_row["node_count"]),
            "link_count": int(meta_row["link_count"]),
            "edge_count": int(meta_row["edge_count"]),
            "single_claim_link_count": int(meta_row["single_claim_link_count"]),
            "method_performance_claim_count": int(meta_row["method_performance_claim_count"]),
            "open_targets_row_count": int(meta_row["open_targets_row_count"]),
            "fts": fts_info,
        }

    def bootstrap_streaming(
        self,
        papers_root: Path | str,
        *,
        registry: Registry,
        build_commit: str,
        built_at: str,
        views_dir: Path | str | None = None,
        verifications_dir: Path | str | None = None,
        batch_size: int = 200,
    ) -> dict[str, Any]:
        """Create an empty v0.3 DB, optionally load Open Targets rows, and stream paper batches."""
        if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
            raise ValueError(f"batch_size must be a positive integer, got {batch_size!r}")
        p_root = Path(papers_root)
        paper_dirs = _discover_paper_dirs(p_root)
        commit = _resolve_build_commit(self.repo_root, build_commit)
        stamp = _utc_timestamp_iso(built_at, self.repo_root)
        _ensure_not_symlink(self.map_db_path, "map_db_path")
        _ensure_not_symlink(self.fts_db_path, "fts_db_path")

        self.map_db_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_str = tempfile.mkstemp(dir=self.map_db_path.parent, prefix=f".{self.map_db_path.name}.")
        os.close(fd)
        tmp_path = Path(tmp_str)
        try:
            conn = sqlite3.connect(tmp_path)
            try:
                conn.execute("PRAGMA journal_mode = DELETE")
                conn.execute("PRAGMA synchronous = NORMAL")
                _create_schema(conn)
                _create_incremental_meta_table(conn)
                _ensure_incremental_aux_structures(conn)
                ot_count = 0
                if views_dir is not None:
                    ot_count = _populate_open_targets_from_views(
                        conn,
                        Path(views_dir),
                        repo_root=self.repo_root,
                        leak_checker=self._leak_checker,
                    )
                meta_row = (
                    MAP_SQLITE_SCHEMA_VERSION,
                    stamp,
                    commit,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    0,
                    ot_count,
                    DATA_LICENSE_NOTE,
                )
                _assert_no_private_strings(meta_row, "meta", self._forbidden_tokens, leak_matcher=self._leak_matcher)
                conn.execute("INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", meta_row)
                _set_incremental_meta(
                    conn,
                    {
                        "seed_commit": commit,
                        "schema_version": MAP_SQLITE_SCHEMA_VERSION,
                    },
                )
                conn.commit()
            finally:
                conn.close()
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, self.map_db_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink()

        seen_paper_ids: set[str] = set()
        batches_applied = 0
        with self._without_fts_updates():
            for batch in _chunks(paper_dirs, batch_size):
                batch_pids: list[str] = []
                for pdir in batch:
                    p_doc = safe_yaml_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
                    if not isinstance(p_doc, dict) or not isinstance(p_doc.get("paper_id"), str):
                        raise ValueError(f"{pdir / 'paper.yaml'}: missing string paper_id")
                    pid = p_doc["paper_id"]
                    if pid in seen_paper_ids:
                        raise ValueError(f"{p_root}: paper_id {pid} is carried by more than one entry folder")
                    seen_paper_ids.add(pid)
                    batch_pids.append(pid)
                self.apply_paper_delta(
                    upsert_paper_dirs=batch,
                    delete_paper_ids=(),
                    registry=registry,
                    build_commit=commit,
                    built_at=stamp,
                    verifications_dir=verifications_dir,
                    _papers_root=p_root,
                )
                batches_applied += 1

        fts_info = _build_fts_with_keys(
            self.map_db_path,
            self.fts_db_path,
            concepts_dir=self._concepts_dir(),
        )
        health = read_health_payload(self.map_db_path)
        return {
            "map_db_path": str(self.map_db_path),
            "fts_db_path": str(self.fts_db_path),
            "build_commit": commit,
            "built_at": stamp,
            "batches_applied": batches_applied,
            "paper_count": health["counts"]["papers"],
            "claim_count": health["counts"]["claims"],
            "node_count": health["counts"]["nodes"],
            "link_count": health["counts"]["links"],
            "edge_count": health["counts"]["edges"],
            "single_claim_link_count": health["counts"]["single_claim_links"],
            "method_performance_claim_count": health["counts"]["method_performance_claims"],
            "open_targets_row_count": health["counts"]["open_targets_rows"],
            "fts": fts_info,
        }

    def apply_paper_delta(
        self,
        *,
        upsert_paper_dirs: Sequence[Path],
        delete_paper_ids: Sequence[str],
        registry: Registry,
        build_commit: str,
        built_at: str,
        verifications_dir: Path | None = None,
        paper_added_at: Mapping[str, str] | None = None,
        _papers_root: Path | None = None,
    ) -> dict[str, Any]:
        """Apply paper upserts and deletes incrementally to `a4b_map.sqlite` and `a4b_map_fts.sqlite`."""
        _ensure_not_symlink(self.map_db_path, "map_db_path")
        if not self.map_db_path.is_file():
            raise FileNotFoundError(f"map_db_path not found: {self.map_db_path}")

        commit = _resolve_build_commit(self.repo_root, build_commit)
        stamp = _utc_timestamp_iso(built_at, self.repo_root)
        added_at_map = dict(paper_added_at or {})
        association = set(fixed_list("association_predicates", self.repo_root))

        upsert_dirs = [Path(p) for p in upsert_paper_dirs]
        for pdir in upsert_dirs:
            _ensure_not_symlink(pdir, str(pdir))
            if not pdir.is_dir():
                raise FileNotFoundError(f"paper directory not found: {pdir}")
            pyaml = pdir / "paper.yaml"
            _ensure_not_symlink(pyaml, str(pyaml))
            if not pyaml.is_file():
                raise FileNotFoundError(f"paper.yaml missing in {pdir}")

        parsed_entries: list[dict[str, Any]] = []
        upsert_pids: set[str] = set()
        for pdir in upsert_dirs:
            paper_doc = safe_yaml_load((pdir / "paper.yaml").read_text(encoding="utf-8"))
            entry_version(pdir, paper_doc=paper_doc)
            entry = read_entry(pdir, registry, self.repo_root, paper_doc=paper_doc)
            pid = str(entry["paper_id"])
            self._check_demo_paper(pid, entry["paper"], pdir)
            if pid in upsert_pids:
                raise ValueError(f"duplicate paper_id {pid!r} in upsert_paper_dirs")
            upsert_pids.add(pid)
            parsed_entries.append(entry)

        delete_pids: set[str] = set()
        for raw_pid in delete_paper_ids:
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                raise ValueError(f"invalid paper_id in delete_paper_ids: {raw_pid!r}")
            delete_pids.add(raw_pid.strip())

        affected_pids = sorted(upsert_pids | delete_pids)
        papers_root_guess = (
            Path(_papers_root).resolve() if _papers_root is not None else _common_papers_root(upsert_dirs)
        )

        # Resolve verification statuses for upserted entries.
        claim_statuses: dict[str, str] = {}
        if parsed_entries:
            v_root = papers_root_guess if papers_root_guess is not None else upsert_dirs[0].parent
            claim_statuses = resolve_papers_verification_statuses(
                v_root,
                parsed_entries,
                verifications_dir=verifications_dir,
                repo_root=self.repo_root,
                only_dirs={Path(e["dir"]).resolve() for e in parsed_entries if e.get("dir")},
                access_statuses={
                    str(e["paper_id"]): str(e["paper"].get("access_status") or "")
                    for e in parsed_entries
                },
            )

        # Build canonical claim rows and node descriptors for upserted entries before touching SQLite.
        new_paper_rows: list[tuple[Any, ...]] = []
        new_mp_rows: list[tuple[Any, ...]] = []
        new_claim_items: list[dict[str, Any]] = []
        new_node_descriptors: dict[str, dict[str, Any]] = {}
        new_node_labels_seen: dict[str, set[str]] = collections.defaultdict(set)
        new_link_keys: set[str] = set()
        new_groups: set[tuple[str, str, str]] = set()
        new_strains_by_link: dict[str, set[str]] = collections.defaultdict(set)
        new_link_paper_ds: dict[tuple[str, str], list[list[str] | None]] = collections.defaultdict(list)
        new_claim_dataset_meta: dict[str, tuple[list[str] | None, list[str], list[str]]] = {}

        for entry in parsed_entries:
            pid = str(entry["paper_id"])
            p_doc = entry["paper"]
            pdir = Path(entry["dir"])
            seen_ds = _entry_dataset_ids_local(entry)
            rows = _entry_claims_map_rows(entry, seen_ds, claim_statuses)

            # Build claim locator & study design metadata.
            design_by_exp: dict[str, str] = {}
            for exp in entry.get("experiments") or ():
                if isinstance(exp, dict) and isinstance(exp.get("experiment_id"), str):
                    d_val = _clean_opt_text(exp.get("design"))
                    if d_val:
                        design_by_exp[exp["experiment_id"]] = d_val
            feed_meta_by_cid: dict[str, tuple[str | None, str | None, str | None]] = {}
            for item in entry.get("claims") or ():
                if isinstance(item, dict) and isinstance(item.get("claim_id"), str):
                    claim_obj = item.get("stored") or item.get("normal") or {}
                    if isinstance(claim_obj, dict):
                        feed_meta_by_cid[item["claim_id"]] = _project_claim_feed_meta(claim_obj, design_by_exp)

            claims_in_paper = 0
            for r in rows:
                if r.get("claim_type") != "open_question":
                    claims_in_paper += 1
                family, _, signature, comparison, conditions = json.loads(r["claim_key"])
                subj_p = json.loads(r["subject_json"])
                obj_p = json.loads(r["object_json"])
                subj_thing = claim_node(registry, subj_p, pid, resolve_concept_labels=True)
                obj_thing = claim_node(registry, obj_p, pid, resolve_concept_labels=True)
                for thing in (subj_thing, obj_thing):
                    nid = str(thing["id"])
                    new_node_labels_seen[nid].add(str(thing["label"]))
                    prev = new_node_descriptors.get(nid)
                    if prev is None:
                        new_node_descriptors[nid] = dict(thing)
                    elif str(thing["label"]) != str(prev["label"]):
                        prev["label"] = min(
                            str(prev["label"]),
                            str(thing["label"]),
                            key=lambda s: (s.casefold(), s),
                        )

                sa = {"node_id": subj_thing["id"], "end_key": claim_end(subj_p, subj_thing["id"], reg=registry)}
                oa = {"node_id": obj_thing["id"], "end_key": claim_end(obj_p, obj_thing["id"], reg=registry)}
                link_key, nids = claim_link_key(
                    family,
                    sa,
                    oa,
                    signature,
                    comparison,
                    conditions,
                    association_preds=association,
                )
                src_id, tgt_id = str(nids[0]), str(nids[1])
                new_link_keys.add(link_key)
                new_groups.add((src_id, tgt_id, family))

                strain = r.get("strain_or_population")
                if isinstance(strain, str) and strain.strip():
                    new_strains_by_link[link_key].add(strain.strip())

                ds_list = json.loads(r["dataset_ids"]) if r.get("dataset_ids") is not None else None
                named_ds = json.loads(r["named_dataset_ids"]) if r.get("named_dataset_ids") else []
                entry_ds = json.loads(r["entry_dataset_ids"]) if r.get("entry_dataset_ids") else []
                new_link_paper_ds[(link_key, pid)].append(ds_list)
                new_claim_dataset_meta[str(r["claim_id"])] = (ds_list, named_ds, entry_ds)

                vstat = str(r.get("verification_status") or CLAIM_VERIFICATION_CODE)
                vlabel = plain(CLAIM_VERIFICATION_LABELS, vstat, "verification status")
                as_rec = _as_recorded(r)
                loc_sec, loc_fig, study_design = feed_meta_by_cid.get(str(r["claim_id"]), (None, None, None))
                new_claim_items.append(
                    {
                        "claim_id": str(r["claim_id"]),
                        "paper_id": pid,
                        "claim_type": str(r.get("claim_type") or "finding"),
                        "subject_id": src_id,
                        "predicate": str(r["predicate"]),
                        "predicate_label": plain(PREDICATES, r["predicate"], "predicate"),
                        "predicate_family": family,
                        "direction": str(as_rec["direction"]),
                        "direction_label": str(as_rec["direction_label"]),
                        "object_id": tgt_id,
                        "significance": as_rec["significance"],
                        "significance_label": str(as_rec["significance_label"]),
                        "link_key": link_key,
                        "signature_obj": json.loads(signature),
                        "verification_status": vstat,
                        "verification_status_label": vlabel,
                        "locator_section": loc_sec,
                        "locator_figure_or_table": loc_fig,
                        "study_design": study_design,
                    }
                )

            # Paper row.
            stored_ver = entry.get("stored_schema_version")
            ext = _paper_extras_from_doc(
                p_doc,
                stored_schema_version=str(stored_ver) if stored_ver is not None else None,
            )
            raw_contrib = _entry_contributor_key({"dir": pdir, "paper_id": pid, "paper": p_doc})
            handle = _safe_contributor_handle(raw_contrib, f"papers[{pid}].contributor")
            entry_rel = _entry_rel_path(pdir, papers_root_guess)
            if entry_rel is not None and not _SAFE_ENTRY_REL_RE.fullmatch(entry_rel):
                raise ValueError(f"unsafe entry_rel {entry_rel!r} for {pid}")
            raw_title = p_doc.get("title")
            title = _clean_title(raw_title) if isinstance(raw_title, str) and raw_title.strip() else "untitled paper"
            raw_journal = p_doc.get("journal")
            journal = _clean_title(raw_journal) if isinstance(raw_journal, str) and raw_journal.strip() else None
            year = p_doc.get("year") if isinstance(p_doc.get("year"), int) and not isinstance(p_doc.get("year"), bool) else None
            url = _paper_url(p_doc)
            pmcid = ext.get("pmcid") or (pid if _PMCID_RE.fullmatch(pid) else None)
            doi = ext.get("doi")
            if doi is None and isinstance(url, str) and url.startswith("https://doi.org/"):
                cand_doi = url[len("https://doi.org/") :]
                if _DOI_RE.fullmatch(cand_doi):
                    doi = cand_doi
            if pid in added_at_map:
                added_at = str(added_at_map[pid])
            elif year is not None and 1 <= year <= 9999:
                added_at = f"{year:04d}-01-01T00:00:00Z"
            else:
                added_at = stamp
            p_row = (
                pid,
                title,
                journal,
                year,
                doi,
                ext.get("pmid"),
                pmcid,
                url,
                ext.get("schema_version"),
                ext.get("access_status"),
                ext.get("license"),
                1 if p_doc.get("retracted") is True else 0,
                handle,
                entry_rel,
                claims_in_paper,
                added_at,
            )
            self._leak_checker.check_row(p_row, f"papers[{pid}]")
            new_paper_rows.append(p_row)

            # Method-performance claims.
            for item in entry.get("method_performance_claims") or ():
                st = item["stored"]
                method = st["method"]
                comp = st.get("comparator") or {}
                task = st["task"]
                target = task.get("target_entity") or {}
                mcid = str(item["claim_id"])
                vstat = claim_statuses.get(
                    qualified_id(pid, mcid), claim_statuses.get(mcid, DEFAULT_VERIFICATION_STATUS)
                )
                m_row = (
                    mcid,
                    pid,
                    str(method["label"]),
                    method.get("version"),
                    comp.get("label"),
                    comp.get("version"),
                    str(st["comparison_outcome"]),
                    str(task["label"]),
                    target.get("id"),
                    target.get("label"),
                    task.get("assay_ref"),
                    str(st["significance"]),
                    str(st["evaluation_split"]),
                    str(st["context_id"]),
                    st.get("dataset_count"),
                    vstat,
                    verification_label(vstat),
                )
                self._leak_checker.check_row(m_row, f"method_performance_claims[{mcid}]")
                new_mp_rows.append(m_row)

        # Compute per-(link_key, paper_id) aggregated dataset_ids_json matching claims_map.
        per_link_paper_ds_json: dict[tuple[str, str], str | None] = {}
        for key_pair, ds_lists in new_link_paper_ds.items():
            if any(ds is None for ds in ds_lists):
                per_link_paper_ds_json[key_pair] = None
            else:
                merged = sorted({d for ds in ds_lists if ds is not None for d in ds})
                per_link_paper_ds_json[key_pair] = json.dumps(merged, ensure_ascii=False)

        # Mutate a4b_map.sqlite inside a single transaction.
        conn = sqlite3.connect(self.map_db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA cache_size = -131072")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA temp_store = MEMORY")
        changed_node_label_ids: set[str] = set()
        touched_link_keys: set[str] = set(new_link_keys)
        touched_node_ids: set[str] = set(new_node_descriptors)
        touched_groups: set[tuple[str, str, str]] = set(new_groups)
        try:
            _validate_map_tables(conn, str(self.map_db_path))
            _create_incremental_meta_table(conn)
            _ensure_incremental_aux_structures(conn)

            prev_meta = conn.execute(
                "SELECT paper_count, claim_count, node_count, link_count, edge_count, "
                "method_performance_claim_count, open_targets_row_count FROM meta LIMIT 1"
            ).fetchone()

            # 1. Collect old link_keys, node_ids, contributor deltas, node-paper counts, and groups for affected papers.
            old_link_keys: set[str] = set()
            old_claim_ids: list[str] = []
            contrib_deltas: dict[str, list[int]] = {}
            old_papers_deleted = 0
            old_mp_deleted = 0
            old_npc: dict[tuple[str, str], tuple[int, int]] = {}
            for chunk in _chunks(affected_pids):
                ph = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT claim_id, link_key, subject_id, object_id, predicate_family "
                    f"FROM claims WHERE paper_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    old_claim_ids.append(str(row["claim_id"]))
                    old_link_keys.add(str(row["link_key"]))
                    touched_node_ids.add(str(row["subject_id"]))
                    touched_node_ids.add(str(row["object_id"]))
                    touched_groups.add((str(row["subject_id"]), str(row["object_id"]), str(row["predicate_family"])))
                for row in conn.execute(
                    f"SELECT contributor_handle, claim_count FROM papers WHERE paper_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    old_papers_deleted += 1
                    handle = row["contributor_handle"]
                    if isinstance(handle, str) and handle.strip() != "":
                        delta = contrib_deltas.setdefault(handle, [0, 0])
                        delta[0] -= 1
                        delta[1] -= int(row["claim_count"] or 0)
                old_mp_deleted += int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM method_performance_claims WHERE paper_id IN ({ph})",
                        list(chunk),
                    ).fetchone()[0]
                )
                for row in conn.execute(
                    f"SELECT node_id, paper_id, total_refs, non_oq_claims "
                    f"FROM _node_paper_counts WHERE paper_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    old_npc[(str(row["node_id"]), str(row["paper_id"]))] = (
                        int(row["total_refs"]),
                        int(row["non_oq_claims"]),
                    )
            touched_link_keys |= old_link_keys

            # Preserve existing node rows for touched nodes (to keep metadata/tie-break if not re-parsed).
            existing_nodes: dict[str, dict[str, Any]] = {}
            for chunk in _chunks(sorted(touched_node_ids)):
                ph = ",".join("?" for _ in chunk)
                for row in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                    existing_nodes[str(row["node_id"])] = dict(row)

            # 2. Delete old rows for affected papers.
            for chunk in _chunks(old_claim_ids):
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM claim_diseases WHERE claim_id IN ({ph})", list(chunk))
            for chunk in _chunks(affected_pids):
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM _node_paper_counts WHERE paper_id IN ({ph})", list(chunk))
                conn.execute(f"DELETE FROM claims WHERE paper_id IN ({ph})", list(chunk))
                conn.execute(f"DELETE FROM method_performance_claims WHERE paper_id IN ({ph})", list(chunk))
                conn.execute(f"DELETE FROM papers WHERE paper_id IN ({ph})", list(chunk))

            # 3. Insert updated papers and method_performance_claims.
            _insert_batches(
                conn,
                "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                sorted(new_paper_rows, key=lambda r: r[0]),
            )
            _insert_batches(
                conn,
                "INSERT INTO method_performance_claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                sorted(new_mp_rows, key=lambda r: r[0]),
            )

            # Apply O(batch) _contributor_stats deltas.
            for p_row in new_paper_rows:
                handle = p_row[12]
                if isinstance(handle, str) and handle.strip() != "":
                    delta = contrib_deltas.setdefault(handle, [0, 0])
                    delta[0] += 1
                    delta[1] += int(p_row[14] or 0)
            for handle, (dp, dc) in sorted(contrib_deltas.items()):
                if dp == 0 and dc == 0:
                    continue
                cur = conn.execute(
                    "SELECT paper_count, claim_count FROM _contributor_stats WHERE contributor_handle = ?",
                    (handle,),
                ).fetchone()
                new_pc = (int(cur["paper_count"]) if cur is not None else 0) + dp
                new_cc = (int(cur["claim_count"]) if cur is not None else 0) + dc
                if new_pc <= 0:
                    if new_pc < 0 or new_cc != 0:
                        raise RuntimeError(
                            f"_contributor_stats invariant violated for {handle!r}: "
                            f"paper_count={new_pc}, claim_count={new_cc}"
                        )
                    conn.execute("DELETE FROM _contributor_stats WHERE contributor_handle = ?", (handle,))
                else:
                    conn.execute(
                        "INSERT INTO _contributor_stats(contributor_handle, paper_count, claim_count) "
                        "VALUES (?, ?, ?) "
                        "ON CONFLICT(contributor_handle) DO UPDATE SET "
                        "paper_count = excluded.paper_count, claim_count = excluded.claim_count",
                        (handle, new_pc, new_cc),
                    )

            # 4. Expand touched groups and read remaining claims for all recomputed links in one batched query.
            group_link_keys: set[str] = set()
            existing_links_by_key: dict[str, dict[str, Any]] = {}
            for src_id, tgt_id, family in sorted(touched_groups):
                conn.execute(
                    "DELETE FROM two_paper_edges WHERE source_id = ? AND predicate_family = ? AND target_id = ?",
                    (src_id, family, tgt_id),
                )
                for r in conn.execute(
                    "SELECT * FROM links WHERE source_id = ? AND predicate_family = ? AND target_id = ?",
                    (src_id, family, tgt_id),
                ).fetchall():
                    lk_str = str(r["link_key"])
                    group_link_keys.add(lk_str)
                    existing_links_by_key[lk_str] = dict(r)
            recompute_link_keys = sorted(touched_link_keys | group_link_keys)
            missing_link_keys = sorted(touched_link_keys - set(existing_links_by_key))
            for chunk in _chunks(missing_link_keys):
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(f"SELECT * FROM links WHERE link_key IN ({ph})", list(chunk)).fetchall():
                    existing_links_by_key[str(r["link_key"])] = dict(r)

            existing_strains_by_link: dict[str, set[str]] = collections.defaultdict(set)
            remaining_claims_by_link: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
            extra_node_ids_raw: set[str] = set()
            for chunk in _chunks(recompute_link_keys):
                ph = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    "SELECT c.claim_id, c.paper_id, c.claim_type, c.subject_id, c.object_id, "
                    "c.direction, c.link_key, c.taxon, c.disease_context, c.tissue_context, "
                    "c.cell_type_context, c.context_json, c.dataset_ids_json, c.verification_status, "
                    "p.retracted AS paper_retracted, p.year AS paper_year "
                    "FROM claims c JOIN papers p ON p.paper_id = c.paper_id "
                    f"WHERE c.link_key IN ({ph}) "
                    "ORDER BY c.link_key ASC, c.claim_id ASC",
                    list(chunk),
                ).fetchall():
                    lk_str = str(row["link_key"])
                    remaining_claims_by_link[lk_str].append(dict(row))
                    existing_strains_by_link[lk_str].update(
                        _extract_strains_from_context_json(row["context_json"])
                    )
                    extra_node_ids_raw.add(str(row["subject_id"]))
                    extra_node_ids_raw.add(str(row["object_id"]))

            # Precompute node MONDO registry IDs for claim_diseases (from existing + new nodes).
            mondo_by_node_id: dict[str, str] = {}
            for nid, nd in existing_nodes.items():
                reg_id = nd.get("registry_id")
                if isinstance(reg_id, str) and _MONDO_ID_RE.fullmatch(reg_id):
                    mondo_by_node_id[nid] = reg_id
            for nid, nd in new_node_descriptors.items():
                has_reg = bool(nd["has_registry_id"])
                raw_key = str(nd["key"])
                if has_reg and nid.startswith("perturbation:") and " " in raw_key:
                    target_part = raw_key.split(" ", 1)[1]
                    reg_id = target_part.split(":", 1)[1] if ":" in target_part else target_part
                else:
                    reg_id = raw_key if has_reg else None
                if reg_id and _MONDO_ID_RE.fullmatch(reg_id):
                    mondo_by_node_id[nid] = reg_id

            # 5. Insert updated claims (with merged link context_json) and claim_diseases.
            new_paper_meta: dict[str, tuple[int | None, int]] = {
                str(p_row[0]): (p_row[3], int(p_row[11])) for p_row in new_paper_rows
            }
            new_claims_by_link: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
            claim_insert_rows: list[tuple[Any, ...]] = []
            claim_disease_pairs: set[tuple[str, str]] = set()
            for item in sorted(new_claim_items, key=lambda c: c["claim_id"]):
                lk = item["link_key"]
                merged_strains = existing_strains_by_link.get(lk, set()) | new_strains_by_link.get(lk, set())
                ctx_out = _ctx_out_from_sig(item["signature_obj"], merged_strains)
                ctx_json = json.dumps(ctx_out, ensure_ascii=False, sort_keys=True)
                taxon, diseases_ctx, tissues_ctx, cells_ctx, ctx_mondos = _parse_context_fields(ctx_out)
                ds_json = per_link_paper_ds_json[(lk, item["paper_id"])]
                p_year, p_retracted = new_paper_meta[item["paper_id"]]
                new_claims_by_link[lk].append(
                    {
                        "claim_id": item["claim_id"],
                        "paper_id": item["paper_id"],
                        "claim_type": item["claim_type"],
                        "subject_id": item["subject_id"],
                        "object_id": item["object_id"],
                        "direction": item["direction"],
                        "link_key": lk,
                        "taxon": taxon,
                        "disease_context": diseases_ctx,
                        "tissue_context": tissues_ctx,
                        "cell_type_context": cells_ctx,
                        "context_json": ctx_json,
                        "dataset_ids_json": ds_json,
                        "verification_status": item["verification_status"],
                        "paper_retracted": p_retracted,
                        "paper_year": p_year,
                    }
                )
                c_row = (
                    item["claim_id"],
                    item["paper_id"],
                    "biological",
                    item["claim_type"],
                    item["subject_id"],
                    item["predicate"],
                    item["predicate_label"],
                    item["predicate_family"],
                    item["direction"],
                    item["direction_label"],
                    item["object_id"],
                    item["significance"],
                    item["significance_label"],
                    lk,
                    taxon,
                    diseases_ctx,
                    tissues_ctx,
                    cells_ctx,
                    ctx_json,
                    ds_json,
                    None,
                    item["verification_status"],
                    item["verification_status_label"],
                    item["locator_section"],
                    item["locator_figure_or_table"],
                    item["study_design"],
                )
                self._leak_checker.check_row(
                    (
                        c_row[0],
                        c_row[1],
                        c_row[3],
                        c_row[5],
                        c_row[6],
                        c_row[8],
                        c_row[9],
                        c_row[11],
                        c_row[12],
                        c_row[14],
                        c_row[15],
                        c_row[16],
                        c_row[17],
                        c_row[19],
                        c_row[21],
                        c_row[22],
                        c_row[23],
                        c_row[24],
                        c_row[25],
                    ),
                    f"claims[{item['claim_id']}]",
                )
                claim_insert_rows.append(c_row)
                src_mondo = mondo_by_node_id.get(item["subject_id"])
                tgt_mondo = mondo_by_node_id.get(item["object_id"])
                if src_mondo:
                    claim_disease_pairs.add((item["claim_id"], src_mondo))
                if tgt_mondo:
                    claim_disease_pairs.add((item["claim_id"], tgt_mondo))
                for d_ctx in ctx_mondos:
                    claim_disease_pairs.add((item["claim_id"], d_ctx))

            _insert_batches(
                conn,
                "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                claim_insert_rows,
            )
            _insert_batches(conn, "INSERT INTO claim_diseases VALUES (?,?)", sorted(claim_disease_pairs))

            # 6. Recompute ONLY touched nodes via O(batch) _node_paper_counts deltas.
            new_npc: dict[tuple[str, str], list[int]] = {}
            for item in new_claim_items:
                pid = item["paper_id"]
                is_non_oq = 1 if item["claim_type"] != "open_question" else 0
                for nid in {item["subject_id"], item["object_id"]}:
                    pair = (nid, pid)
                    counts = new_npc.get(pair)
                    if counts is None:
                        new_npc[pair] = [1, is_non_oq]
                    else:
                        counts[0] += 1
                        counts[1] += is_non_oq

            _insert_batches(
                conn,
                "INSERT INTO _node_paper_counts(node_id, paper_id, total_refs, non_oq_claims) VALUES (?,?,?,?)",
                [(nid, pid, tot, non_oq) for (nid, pid), (tot, non_oq) in sorted(new_npc.items())],
            )

            node_claim_delta: dict[str, int] = collections.defaultdict(int)
            node_paper_delta: dict[str, int] = collections.defaultdict(int)
            for pair in set(old_npc) | set(new_npc):
                nid = pair[0]
                _, old_non_oq = old_npc.get(pair, (0, 0))
                new_vals = new_npc.get(pair)
                new_non_oq = new_vals[1] if new_vals is not None else 0
                node_claim_delta[nid] += new_non_oq - old_non_oq
                node_paper_delta[nid] += (1 if new_non_oq > 0 else 0) - (1 if old_non_oq > 0 else 0)

            nodes_with_new_refs = {nid for nid, _pid in new_npc}
            remaining_node_rows: dict[str, dict[str, Any]] = {}
            deleted_node_ids: set[str] = set()
            nodes_inserted = 0
            nodes_deleted = 0
            for nid in sorted(touched_node_ids):
                old_nd = existing_nodes.get(nid)
                if nid not in nodes_with_new_refs:
                    has_remaining = (
                        conn.execute(
                            "SELECT 1 FROM _node_paper_counts WHERE node_id = ? LIMIT 1",
                            (nid,),
                        ).fetchone()
                        is not None
                    )
                    if not has_remaining:
                        conn.execute("DELETE FROM nodes WHERE node_id = ?", (nid,))
                        deleted_node_ids.add(nid)
                        if old_nd is not None:
                            nodes_deleted += 1
                        continue

                if old_nd is not None:
                    nc = int(old_nd["claim_count"]) + node_claim_delta.get(nid, 0)
                    np_cnt = int(old_nd["paper_count"]) + node_paper_delta.get(nid, 0)
                else:
                    nc = node_claim_delta.get(nid, 0)
                    np_cnt = node_paper_delta.get(nid, 0)
                    nodes_inserted += 1
                if nc < 0 or np_cnt < 0:
                    raise RuntimeError(
                        f"negative node count delta for {nid!r}: claim_count={nc}, paper_count={np_cnt}"
                    )
                new_nd = new_node_descriptors.get(nid)
                if new_nd is not None:
                    has_reg = bool(new_nd["has_registry_id"])
                    raw_key = str(new_nd["key"])
                    if has_reg and nid.startswith("perturbation:") and " " in raw_key:
                        target_part = raw_key.split(" ", 1)[1]
                        reg_id = target_part.split(":", 1)[1] if ":" in target_part else target_part
                    else:
                        reg_id = raw_key if has_reg else None
                    term = registry.get(reg_id) if reg_id else None
                    label = str(new_nd["label"])
                    if old_nd is not None and str(old_nd["label"]) != label:
                        label = min(str(old_nd["label"]), label, key=lambda s: (s.casefold(), s))
                    if old_nd is not None and (
                        str(old_nd["label"]) != label or old_nd["registry_id"] != reg_id
                    ):
                        changed_node_label_ids.add(nid)
                    row = (
                        nid,
                        reg_id,
                        label,
                        str(new_nd["kind"]),
                        str(new_nd["kind_label"]),
                        _namespace_for_registry_id(reg_id),
                        term.get("taxon") if term else None,
                        1 if has_reg else 0,
                        nc,
                        np_cnt,
                        term.get("source") if term else None,
                        term.get("type") if term else None,
                    )
                elif old_nd is not None:
                    row = (
                        nid,
                        old_nd["registry_id"],
                        str(old_nd["label"]),
                        str(old_nd["kind"]),
                        str(old_nd["kind_label"]),
                        old_nd["namespace"],
                        old_nd["taxon"],
                        int(old_nd["has_registry_id"]),
                        nc,
                        np_cnt,
                        old_nd["registry_source"],
                        old_nd["registry_type"],
                    )
                else:
                    raise RuntimeError(f"missing node descriptor for referenced node {nid!r}")

                self._leak_checker.check_row(row, f"nodes[{nid}]")
                conn.execute(
                    "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(node_id) DO UPDATE SET "
                    "registry_id=excluded.registry_id, label=excluded.label, kind=excluded.kind, "
                    "kind_label=excluded.kind_label, namespace=excluded.namespace, taxon=excluded.taxon, "
                    "has_registry_id=excluded.has_registry_id, claim_count=excluded.claim_count, "
                    "paper_count=excluded.paper_count, registry_source=excluded.registry_source, "
                    "registry_type=excluded.registry_type",
                    row,
                )
                remaining_node_rows[nid] = {
                    "node_id": row[0],
                    "registry_id": row[1],
                    "label": row[2],
                    "kind": row[3],
                    "kind_label": row[4],
                    "namespace": row[5],
                    "taxon": row[6],
                    "has_registry_id": bool(row[7]),
                    "claim_count": row[8],
                    "paper_count": row[9],
                }

            # 7. Recompute touched links and update context_json on remaining claims only when changed.
            extra_node_ids = sorted(extra_node_ids_raw - set(remaining_node_rows))
            for chunk in _chunks(extra_node_ids):
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                    remaining_node_rows[str(r["node_id"])] = dict(r)

            tpe_rows_to_insert: list[tuple[Any, ...]] = []
            deleted_link_keys: set[str] = set()
            links_inserted = 0
            links_deleted = 0
            edges_delta = 0
            for lk in recompute_link_keys:
                rem_rows = remaining_claims_by_link.get(lk, [])
                new_rows_lk = new_claims_by_link.get(lk, [])
                if not rem_rows and not new_rows_lk:
                    old_link = existing_links_by_key.get(lk)
                    if old_link is not None:
                        links_deleted += 1
                        if str(old_link["status"]) == "edge":
                            edges_delta -= 1
                        conn.execute("DELETE FROM links WHERE link_key = ?", (lk,))
                        conn.execute("DELETE FROM two_paper_edges WHERE edge_key = ?", (lk,))
                    deleted_link_keys.add(lk)
                    continue

                if rem_rows and new_rows_lk:
                    c_rows = sorted((*rem_rows, *new_rows_lk), key=lambda cr: str(cr["claim_id"]))
                else:
                    c_rows = rem_rows or new_rows_lk

                family, _, signature, _, _ = json.loads(lk)
                sig_obj = json.loads(signature)
                directed = family not in association
                src_id = str(c_rows[0]["subject_id"])
                tgt_id = str(c_rows[0]["object_id"])

                strains = existing_strains_by_link.get(lk, set()) | new_strains_by_link.get(lk, set())
                ctx_out = _ctx_out_from_sig(sig_obj, strains)
                ctx_json = json.dumps(ctx_out, ensure_ascii=False, sort_keys=True)
                taxon, diseases_ctx, tissues_ctx, cells_ctx, _ = _parse_context_fields(ctx_out)
                target_ctx_tuple = (taxon, diseases_ctx, tissues_ctx, cells_ctx, ctx_json)
                if any(
                    (
                        cr["taxon"],
                        cr["disease_context"],
                        cr["tissue_context"],
                        cr["cell_type_context"],
                        cr["context_json"],
                    )
                    != target_ctx_tuple
                    for cr in rem_rows
                ):
                    conn.execute(
                        "UPDATE claims SET taxon = ?, disease_context = ?, tissue_context = ?, "
                        "cell_type_context = ?, context_json = ? WHERE link_key = ?",
                        (taxon, diseases_ctx, tissues_ctx, cells_ctx, ctx_json, lk),
                    )

                claims_eval: list[dict[str, Any]] = []
                years_map: dict[str, int | None] = {}
                for cr in c_rows:
                    cid = str(cr["claim_id"])
                    pid = str(cr["paper_id"])
                    years_map[pid] = int(cr["paper_year"]) if cr["paper_year"] is not None else None
                    if cid in new_claim_dataset_meta:
                        ds_list, named_ds, entry_ds = new_claim_dataset_meta[cid]
                    else:
                        ds_list = json.loads(cr["dataset_ids_json"]) if cr["dataset_ids_json"] is not None else None
                        named_ds = list(ds_list) if ds_list is not None else []
                        entry_ds = []
                    claims_eval.append(
                        {
                            "claim_id": cid,
                            "paper_id": pid,
                            "claim_type": str(cr["claim_type"]),
                            "direction": str(cr["direction"]),
                            "verification_status": str(cr["verification_status"]),
                            "paper_retracted": bool(cr["paper_retracted"]),
                            "dataset_ids": ds_list,
                            "named_dataset_ids": named_ds,
                            "entry_dataset_ids": entry_ds,
                        }
                    )

                finding_claims = [c for c in claims_eval if c["claim_type"] != "open_question"]
                finding_pids = sorted({c["paper_id"] for c in finding_claims})
                is_conceptual = (
                    remaining_node_rows[src_id]["kind"] == "concept"
                    or remaining_node_rows[tgt_id]["kind"] == "concept"
                )
                promotable_findings = [
                    c for c in finding_claims if not c["paper_retracted"] and c["verification_status"] != "disputed"
                ]
                ind_eval = evaluate_group_independence(promotable_findings)
                best_rule = ind_eval["best_agreeing_rule"]
                if is_conceptual:
                    promotable_results = [
                        c for c in promotable_findings if c["claim_type"] in ("quantitative_result", "qualitative_result")
                    ]
                    tp_ind_eval = evaluate_group_independence(promotable_results)
                    tp_findings = promotable_results
                    edge_rule = tp_ind_eval["best_agreeing_rule"]
                else:
                    tp_ind_eval = ind_eval
                    tp_findings = promotable_findings
                    edge_rule = best_rule

                has_named_dataset = ind_eval["any_named_dataset"] or any(
                    c["named_dataset_ids"] for c in finding_claims
                )
                rule = (
                    best_rule
                    if best_rule is not None
                    else ("different_datasets" if has_named_dataset else "different_paper_ids")
                )
                directions = sorted({c["direction"] for c in (finding_claims or claims_eval)})
                directions_agree = len(directions) == 1
                consensus = directions[0] if directions_agree else "disagree"
                status = "edge" if edge_rule is not None else "claim"
                pred_family_label = plain(_FAMILY_LABELS, family, "predicate family")

                l_row = (
                    lk,
                    src_id,
                    tgt_id,
                    1 if directed else 0,
                    family,
                    pred_family_label,
                    status,
                    consensus,
                    1 if directions_agree else 0,
                    json.dumps(directions, ensure_ascii=False),
                    rule,
                    len(finding_claims),
                    len(finding_pids),
                    json.dumps(finding_pids, ensure_ascii=False),
                    ctx_json,
                )
                self._leak_checker.check_row(l_row, f"links[{lk}]")

                existing_link = existing_links_by_key.get(lk)
                new_is_edge = status == "edge"
                if existing_link is not None:
                    old_values = tuple(existing_link[col] for col in _LINK_VALUE_COLS)
                    if old_values != l_row[1:]:
                        old_is_edge = str(existing_link["status"]) == "edge"
                        if new_is_edge and not old_is_edge:
                            edges_delta += 1
                        elif old_is_edge and not new_is_edge:
                            edges_delta -= 1
                        conn.execute(
                            "UPDATE links SET source_id=?, target_id=?, directed=?, predicate_family=?, "
                            "predicate_family_label=?, status=?, direction_consensus=?, directions_agree=?, "
                            "directions_json=?, independence_rule=?, claim_count=?, paper_count=?, "
                            "supporting_papers=?, context_json=? WHERE link_key=?",
                            (*l_row[1:], lk),
                        )
                else:
                    links_inserted += 1
                    if new_is_edge:
                        edges_delta += 1
                    conn.execute(
                        "INSERT INTO links (link_key, source_id, target_id, directed, predicate_family, "
                        "predicate_family_label, status, direction_consensus, directions_agree, "
                        "directions_json, independence_rule, claim_count, paper_count, "
                        "supporting_papers, context_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        l_row,
                    )

                if len(tp_findings) >= 2 and tp_ind_eval["has_independent_pair"]:
                    tpe = build_two_paper_edge_record(
                        key=lk,
                        source=src_id,
                        target=tgt_id,
                        nodes_by_id=remaining_node_rows,
                        family=family,
                        directed=directed,
                        signature_obj=sig_obj,
                        finding_claims=tp_findings,
                        ind_eval=tp_ind_eval,
                        years=years_map,
                        predicate_family_labels=_FAMILY_LABELS,
                    )
                    recomp = tpe.get("recomputed_support") or {}
                    t_row = (
                        str(tpe["key"]),
                        str(tpe["edge_kind"]),
                        str(tpe["source"]),
                        str(tpe["target"]),
                        str(tpe["source_label"]),
                        str(tpe["target_label"]),
                        int(bool(tpe["directed"])),
                        str(tpe["predicate_family"]),
                        str(tpe["predicate_family_label"]),
                        json.dumps(tpe["context"], sort_keys=True),
                        int(tpe["n_claims"]),
                        int(tpe["n_papers"]),
                        int(tpe["n_independent_papers"]),
                        json.dumps(tpe["paper_ids"]),
                        json.dumps(tpe["papers"], sort_keys=True),
                        json.dumps(tpe["directions"]),
                        int(bool(tpe["directions_agree"])),
                        str(tpe["direction_status"]),
                        json.dumps(tpe["direction_counts"], sort_keys=True),
                        str(tpe["independence_rule"]),
                        json.dumps(tpe.get("shared_authors") or ()),
                        int(bool(recomp.get("supported", False))),
                        str(recomp.get("status", "none")),
                        json.dumps(recomp, sort_keys=True),
                    )
                    self._leak_checker.check_row(t_row, f"two_paper_edges[{tpe['key']}]")
                    tpe_rows_to_insert.append(t_row)

            # Re-insert recomputed two_paper_edges (also remove any stale edge_key from touched links).
            for chunk in _chunks(recompute_link_keys):
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM two_paper_edges WHERE edge_key IN ({ph})", list(chunk))
            _insert_batches(
                conn,
                "INSERT INTO two_paper_edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                sorted(tpe_rows_to_insert, key=lambda r: r[0]),
            )

            # 7b. Incrementally maintain L1 and L2 node_clusters and link_bundles.
            touched_l2_bundle_ids, deleted_l2_bundle_ids = self._update_bundles_incremental(
                conn,
                registry=registry,
                association_preds=association,
                touched_node_ids=touched_node_ids,
                deleted_node_ids=deleted_node_ids,
                changed_node_label_ids=changed_node_label_ids,
                recompute_link_keys=set(recompute_link_keys),
                deleted_link_keys=deleted_link_keys,
            )

            # 8. Update meta row counts via O(batch) deltas (full COUNT(*) only if meta is empty).
            if prev_meta is not None:
                paper_count = int(prev_meta["paper_count"]) + len(new_paper_rows) - old_papers_deleted
                claim_count = int(prev_meta["claim_count"]) + len(claim_insert_rows) - len(old_claim_ids)
                node_count = int(prev_meta["node_count"]) + nodes_inserted - nodes_deleted
                link_count = int(prev_meta["link_count"]) + links_inserted - links_deleted
                edge_count = int(prev_meta["edge_count"]) + edges_delta
                mp_count = int(prev_meta["method_performance_claim_count"]) + len(new_mp_rows) - old_mp_deleted
                ot_count = int(prev_meta["open_targets_row_count"])
            else:
                paper_count = int(conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0])
                claim_count = int(conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0])
                node_count = int(conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
                link_count = int(conn.execute("SELECT COUNT(*) FROM links").fetchone()[0])
                edge_count = int(conn.execute("SELECT COUNT(*) FROM links WHERE status = 'edge'").fetchone()[0])
                mp_count = int(conn.execute("SELECT COUNT(*) FROM method_performance_claims").fetchone()[0])
                ot_count = int(conn.execute("SELECT COUNT(*) FROM open_targets_derived").fetchone()[0])
            single_claim_count = link_count - edge_count
            if min(paper_count, claim_count, node_count, link_count, edge_count, single_claim_count, mp_count) < 0:
                raise RuntimeError(
                    "meta count delta underflow: "
                    f"papers={paper_count}, claims={claim_count}, nodes={node_count}, "
                    f"links={link_count}, edges={edge_count}, mp={mp_count}"
                )

            meta_row = (
                MAP_SQLITE_SCHEMA_VERSION,
                stamp,
                commit,
                paper_count,
                claim_count,
                node_count,
                link_count,
                edge_count,
                single_claim_count,
                mp_count,
                ot_count,
                DATA_LICENSE_NOTE,
            )
            _assert_no_private_strings(meta_row, "meta", self._forbidden_tokens, leak_matcher=self._leak_matcher)
            conn.execute("DELETE FROM meta")
            conn.execute("INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", meta_row)
            _set_incremental_meta(conn, {"last_commit": commit, "last_built_at": stamp})
            conn.commit()
        finally:
            conn.close()

        # 9. Incrementally update FTS5 index (unless suppressed during bootstrap).
        fts_mode = "skipped"
        if not self._suppress_fts:
            fts_mode = self._update_fts_incremental(
                touched_node_ids=touched_node_ids,
                deleted_node_ids=deleted_node_ids,
                changed_node_label_ids=changed_node_label_ids,
                touched_link_keys=set(recompute_link_keys),
                deleted_link_keys=deleted_link_keys,
                touched_l2_bundle_ids=touched_l2_bundle_ids,
                deleted_l2_bundle_ids=deleted_l2_bundle_ids,
                build_commit=commit,
                built_at=stamp,
                node_count=node_count,
                link_count=link_count,
            )

        return {
            "build_commit": commit,
            "built_at": stamp,
            "upserted_papers": sorted(upsert_pids),
            "deleted_papers": sorted(delete_pids),
            "touched_nodes": len(touched_node_ids),
            "deleted_nodes": len(deleted_node_ids),
            "touched_links": len(recompute_link_keys),
            "deleted_links": len(deleted_link_keys),
            "paper_count": paper_count,
            "claim_count": claim_count,
            "node_count": node_count,
            "link_count": link_count,
            "edge_count": edge_count,
            "single_claim_link_count": single_claim_count,
            "method_performance_claim_count": mp_count,
            "open_targets_row_count": ot_count,
            "fts_mode": fts_mode,
        }

    def _update_bundles_incremental(
        self,
        conn: sqlite3.Connection,
        *,
        registry: Registry,
        association_preds: set[str],
        touched_node_ids: set[str],
        deleted_node_ids: set[str],
        changed_node_label_ids: set[str],
        recompute_link_keys: set[str],
        deleted_link_keys: set[str],
    ) -> tuple[set[str], set[str]]:
        """Incrementally maintain L1 and L2 `node_clusters` and `link_bundles` in O(touched_clusters)."""
        if not (
            _table_exists(conn, "node_clusters")
            and _table_exists(conn, "node_cluster_members")
            and _table_exists(conn, "link_bundles")
            and _table_exists(conn, "link_bundle_members")
        ):
            return set(), set()

        aliases = load_map_aliases(self.repo_root)
        curated_lookup = _build_curated_synonym_lookup(registry)
        surviving_touched_nodes = sorted(touched_node_ids - deleted_node_ids)

        touched_cm_nodes: dict[str, dict[str, Any]] = {}
        for chunk in _chunks(surviving_touched_nodes):
            ph = ",".join("?" for _ in chunk)
            for r in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                touched_cm_nodes[str(r["node_id"])] = _node_row_to_cm_node(r)

        touched_node_taxa = _collect_node_taxa_sql(conn, touched_cm_nodes)
        touched_raw_gene_ids = _collect_raw_gene_ids(touched_cm_nodes, curated_lookup, touched_node_taxa)
        touched_id_aliases = build_id_aliases(registry, touched_raw_gene_ids)

        touched_l2_bundle_ids: set[str] = set()
        deleted_l2_bundle_ids: set[str] = set()

        for layer in ("L1", "L2"):
            prefix = f"{layer}:"
            old_node_cids: dict[str, set[str]] = collections.defaultdict(set)
            all_old_cids: set[str] = set()
            for chunk in _chunks(sorted(touched_node_ids)):
                ph = ",".join("?" for _ in chunk)
                for cid, nid in conn.execute(
                    f"SELECT cluster_id, node_id FROM node_cluster_members "
                    f"WHERE cluster_id LIKE ? AND node_id IN ({ph})",
                    [f"{prefix}%", *chunk],
                ).fetchall():
                    cs = str(cid)
                    old_node_cids[str(nid)].add(cs)
                    all_old_cids.add(cs)
                conn.execute(
                    f"DELETE FROM node_cluster_members WHERE cluster_id LIKE ? AND node_id IN ({ph})",
                    [f"{prefix}%", *chunk],
                )

            new_cids: set[str] = set()
            new_cid_by_node: dict[str, str] = {}
            migrated_node_ids: set[str] = set()
            member_inserts: list[tuple[str, str, str]] = []
            for nid in surviving_touched_nodes:
                nd = touched_cm_nodes.get(nid)
                if nd is None:
                    continue
                desc = _canonical_node_for_layer(
                    nd,
                    layer=layer,
                    reg=registry,
                    id_aliases=touched_id_aliases,
                    aliases=aliases,
                    orthologs={},
                    curated_lookup=curated_lookup,
                    node_taxa=touched_node_taxa.get(nid),
                )
                new_cid = f"{prefix}{desc['canon_id']}"
                new_cid_by_node[nid] = new_cid
                new_cids.add(new_cid)
                old_set = old_node_cids.get(nid, set())
                if old_set and old_set != {new_cid}:
                    migrated_node_ids.add(nid)
                role = str(desc["modality"])
                self._leak_checker.check_text(role, f"node_cluster_members[{new_cid}][2]")
                member_inserts.append((new_cid, nid, role))

            _insert_batches(conn, "INSERT INTO node_cluster_members VALUES (?,?,?)", member_inserts)

            affected_cids = sorted(all_old_cids | new_cids)
            old_cl_by_cid: dict[str, tuple[str, str | None]] = {}
            m_rows_by_cid: dict[str, list[str]] = collections.defaultdict(list)
            all_missing_m_nids: set[str] = set()
            for chunk in _chunks(affected_cids):
                ph = ",".join("?" for _ in chunk)
                for row_cid, row_lbl, row_reg in conn.execute(
                    f"SELECT cluster_id, canonical_label, registry_id FROM node_clusters WHERE cluster_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    old_cl_by_cid[str(row_cid)] = (
                        str(row_lbl),
                        str(row_reg) if row_reg is not None else None,
                    )
                for row_cid, row_nid in conn.execute(
                    f"SELECT cluster_id, node_id FROM node_cluster_members "
                    f"WHERE cluster_id IN ({ph}) ORDER BY cluster_id ASC, node_id ASC",
                    list(chunk),
                ).fetchall():
                    nid_s = str(row_nid)
                    m_rows_by_cid[str(row_cid)].append(nid_s)
                    if nid_s not in touched_cm_nodes:
                        all_missing_m_nids.add(nid_s)

            missing_cm_nodes: dict[str, dict[str, Any]] = {}
            for chunk in _chunks(sorted(all_missing_m_nids)):
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                    missing_cm_nodes[str(r["node_id"])] = _node_row_to_cm_node(r)

            all_cluster_cm_nodes: dict[str, dict[str, Any]] = {**touched_cm_nodes, **missing_cm_nodes}
            all_c_taxa: dict[str, set[str]] = dict(touched_node_taxa)
            if missing_cm_nodes:
                all_c_taxa.update(_collect_node_taxa_sql(conn, missing_cm_nodes))
            all_c_id_aliases: dict[str, str] = dict(touched_id_aliases)
            if missing_cm_nodes:
                missing_raw_genes = _collect_raw_gene_ids(missing_cm_nodes, curated_lookup, all_c_taxa)
                all_c_id_aliases.update(build_id_aliases(registry, missing_raw_genes))

            label_changed_l2_cids: set[str] = set()
            for cid in affected_cids:
                old_cl = old_cl_by_cid.get(cid)
                m_nids = m_rows_by_cid.get(cid)
                if not m_nids:
                    conn.execute("DELETE FROM node_clusters WHERE cluster_id = ?", (cid,))
                    continue

                cluster_cm_nodes = {nid: all_cluster_cm_nodes[nid] for nid in m_nids}

                descs: list[tuple[str, str, dict[str, Any]]] = []
                for nid in m_nids:
                    nd = cluster_cm_nodes[nid]
                    d = _canonical_node_for_layer(
                        nd,
                        layer=layer,
                        reg=registry,
                        id_aliases=all_c_id_aliases,
                        aliases=aliases,
                        orthologs={},
                        curated_lookup=curated_lookup,
                        node_taxa=all_c_taxa.get(nid),
                    )
                    descs.append((nid, str(nd["label"]), d))

                d0 = descs[0][2]
                canon_label = str(d0["label"])
                reg_id = str(d0["registry_id"]) if d0["registry_id"] is not None else None
                if not d0["has_registry_id"] and len(descs) > 1:
                    if d0.get("key") and d0.get("kind") != "drug_or_perturbation":
                        canon_label = str(d0["key"])
                elif registry is None and len(descs) > 1:
                    _, best_lbl, _ = min(descs, key=lambda x: _node_label_priority(x[0]))
                    if best_lbl:
                        canon_label = best_lbl

                if len(m_nids) == 1:
                    paper_count = int(cluster_cm_nodes[m_nids[0]]["n_papers"])
                else:
                    ph = ",".join("?" for _ in m_nids)
                    paper_count = int(
                        conn.execute(
                            f"SELECT COUNT(DISTINCT paper_id) FROM _node_paper_counts "
                            f"WHERE non_oq_claims > 0 AND node_id IN ({ph})",
                            m_nids,
                        ).fetchone()[0]
                    )

                nc_row = (cid, layer, canon_label, reg_id, len(m_nids), paper_count)
                self._leak_checker.check_row(nc_row, f"node_clusters[{cid}]")
                conn.execute(
                    "INSERT INTO node_clusters VALUES (?,?,?,?,?,?) "
                    "ON CONFLICT(cluster_id) DO UPDATE SET "
                    "layer=excluded.layer, canonical_label=excluded.canonical_label, "
                    "registry_id=excluded.registry_id, member_count=excluded.member_count, "
                    "paper_count=excluded.paper_count",
                    nc_row,
                )
                if layer == "L2" and old_cl is not None:
                    old_lbl = str(old_cl[0])
                    old_reg = str(old_cl[1]) if old_cl[1] is not None else None
                    if (old_lbl, old_reg) != (canon_label, reg_id):
                        label_changed_l2_cids.add(cid)

            # Collect seed link keys for bundle recomputation.
            seed_link_keys = set(recompute_link_keys)
            extra_expand_nodes = sorted(changed_node_label_ids | migrated_node_ids)
            for chunk in _chunks(extra_expand_nodes):
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT link_key FROM links WHERE source_id IN ({ph}) OR target_id IN ({ph})",
                    [*chunk, *chunk],
                ).fetchall():
                    seed_link_keys.add(str(r[0]))

            # Find existing bundles referencing seed link keys.
            old_bundle_ids: set[str] = set()
            for chunk in _chunks(sorted(seed_link_keys)):
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT DISTINCT bm.bundle_id FROM link_bundle_members bm "
                    f"CROSS JOIN link_bundles b ON b.bundle_id = bm.bundle_id "
                    f"WHERE bm.link_key IN ({ph}) AND b.layer = ?",
                    [*chunk, layer],
                ).fetchall():
                    old_bundle_ids.add(str(r[0]))

            # Find existing bundles matching surviving seed links' (layer, src_cid, tgt_cid, family) pairs
            # so new links joining existing bundles and L1 form_discordant siblings are included.
            surviving_seed_lks = sorted(seed_link_keys - deleted_link_keys)
            pair_queries: set[tuple[str, str, str]] = set()
            seed_link_endpoints: dict[str, tuple[str, str, str]] = {}
            missing_endpoint_nids: set[str] = set()
            for chunk in _chunks(surviving_seed_lks):
                ph = ",".join("?" for _ in chunk)
                for lk_key, src_id, tgt_id, fam in conn.execute(
                    f"SELECT link_key, source_id, target_id, predicate_family "
                    f"FROM links WHERE link_key IN ({ph})",
                    list(chunk),
                ).fetchall():
                    s_s, t_s, f_s = str(src_id), str(tgt_id), str(fam)
                    seed_link_endpoints[str(lk_key)] = (s_s, t_s, f_s)
                    if s_s not in new_cid_by_node:
                        missing_endpoint_nids.add(s_s)
                    if t_s not in new_cid_by_node:
                        missing_endpoint_nids.add(t_s)

            for chunk in _chunks(sorted(missing_endpoint_nids)):
                ph = ",".join("?" for _ in chunk)
                for cid, nid in conn.execute(
                    f"SELECT cluster_id, node_id FROM node_cluster_members "
                    f"WHERE cluster_id LIKE ? AND node_id IN ({ph})",
                    [f"{prefix}%", *chunk],
                ).fetchall():
                    new_cid_by_node[str(nid)] = str(cid)

            for s_s, t_s, f_s in seed_link_endpoints.values():
                sc = new_cid_by_node.get(s_s)
                tc = new_cid_by_node.get(t_s)
                if sc and tc:
                    pair_queries.add((sc, tc, f_s))
                    if f_s in association_preds and sc != tc:
                        pair_queries.add((tc, sc, f_s))

            for sc, tc, f_s in sorted(pair_queries):
                for r in conn.execute(
                    "SELECT bundle_id FROM link_bundles "
                    "WHERE layer = ? AND source_cluster_id = ? AND target_cluster_id = ? AND predicate_family = ?",
                    (layer, sc, tc, f_s),
                ).fetchall():
                    old_bundle_ids.add(str(r[0]))

            # Expand member link keys of all affected existing bundles.
            all_member_link_keys = set(seed_link_keys)
            for chunk in _chunks(sorted(old_bundle_ids)):
                ph = ",".join("?" for _ in chunk)
                for r in conn.execute(
                    f"SELECT link_key FROM link_bundle_members WHERE bundle_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    all_member_link_keys.add(str(r[0]))

            # Delete old bundles & memberships before recomputing.
            for chunk in _chunks(sorted(old_bundle_ids)):
                ph = ",".join("?" for _ in chunk)
                conn.execute(f"DELETE FROM link_bundle_members WHERE bundle_id IN ({ph})", list(chunk))
                conn.execute(f"DELETE FROM link_bundles WHERE bundle_id IN ({ph})", list(chunk))

            live_link_keys = sorted(all_member_link_keys - deleted_link_keys)
            new_bundle_ids: set[str] = set()
            if live_link_keys:
                link_rows_map: dict[str, dict[str, Any]] = {}
                mini_node_ids: set[str] = set()
                ctx_ref_ids: set[str] = set()
                for chunk in _chunks(live_link_keys):
                    ph = ",".join("?" for _ in chunk)
                    for lr in conn.execute(f"SELECT * FROM links WHERE link_key IN ({ph})", list(chunk)).fetchall():
                        ld = dict(lr)
                        link_rows_map[str(ld["link_key"])] = ld
                        mini_node_ids.add(str(ld["source_id"]))
                        mini_node_ids.add(str(ld["target_id"]))
                        if ld.get("context_json"):
                            ctx_obj = json.loads(ld["context_json"])
                            if isinstance(ctx_obj, dict):
                                ctx_ref_ids.update(_extract_context_ref_ids(ctx_obj))

                if link_rows_map:
                    mini_nodes_by_id: dict[str, dict[str, Any]] = {}
                    for chunk in _chunks(sorted(mini_node_ids)):
                        ph = ",".join("?" for _ in chunk)
                        for nr in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                            mini_nodes_by_id[str(nr["node_id"])] = _node_row_to_cm_node(nr)

                    claims_by_link_paper: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
                    ds_by_link_paper: dict[tuple[str, str], set[str] | None] = {}
                    pids_needed: set[str] = set()
                    for chunk in _chunks(sorted(link_rows_map)):
                        ph = ",".join("?" for _ in chunk)
                        for cr in conn.execute(
                            "SELECT claim_id, paper_id, link_key, claim_type, direction, "
                            "significance, significance_label, dataset_ids_json "
                            f"FROM claims WHERE link_key IN ({ph}) "
                            "ORDER BY link_key ASC, paper_id ASC, claim_id ASC",
                            list(chunk),
                        ).fetchall():
                            lk_s = str(cr["link_key"])
                            pid_s = str(cr["paper_id"])
                            pids_needed.add(pid_s)
                            kp = (lk_s, pid_s)
                            claims_by_link_paper[kp].append(
                                {
                                    "claim_id": str(cr["claim_id"]),
                                    "claim_type": str(cr["claim_type"]),
                                    "direction": str(cr["direction"]),
                                    "significance": cr["significance"],
                                    "significance_label": str(cr["significance_label"] or ""),
                                }
                            )
                            raw_ds = cr["dataset_ids_json"]
                            if raw_ds is None:
                                ds_by_link_paper[kp] = None
                            elif kp not in ds_by_link_paper:
                                ds_by_link_paper[kp] = {str(d) for d in json.loads(raw_ds)}
                            elif ds_by_link_paper[kp] is not None:
                                ds_by_link_paper[kp].update(str(d) for d in json.loads(raw_ds))

                    paper_years: dict[str, int | None] = {}
                    for chunk in _chunks(sorted(pids_needed)):
                        ph = ",".join("?" for _ in chunk)
                        for pr in conn.execute(
                            f"SELECT paper_id, year FROM papers WHERE paper_id IN ({ph})",
                            list(chunk),
                        ).fetchall():
                            paper_years[str(pr["paper_id"])] = pr["year"]

                    papers_by_link: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
                    for (lk_s, pid_s), cl_list in sorted(claims_by_link_paper.items()):
                        ds_val = ds_by_link_paper.get((lk_s, pid_s))
                        papers_by_link[lk_s].append(
                            {
                                "paper_id": pid_s,
                                "year": paper_years.get(pid_s),
                                "dataset_ids": sorted(ds_val) if ds_val is not None else None,
                                "claims": cl_list,
                            }
                        )

                    mini_links: list[dict[str, Any]] = []
                    for lk_s in sorted(link_rows_map):
                        ld = link_rows_map[lk_s]
                        ctx_obj = json.loads(ld["context_json"]) if ld.get("context_json") else {}
                        mini_links.append(
                            {
                                "key": lk_s,
                                "source": str(ld["source_id"]),
                                "target": str(ld["target_id"]),
                                "directed": bool(ld["directed"]),
                                "predicate_family": str(ld["predicate_family"]),
                                "predicate_family_label": str(ld["predicate_family_label"]),
                                "status": str(ld["status"]),
                                "independence_rule": str(ld["independence_rule"]),
                                "directions": json.loads(ld["directions_json"]),
                                "context": ctx_obj if isinstance(ctx_obj, dict) else {},
                                "papers": papers_by_link.get(lk_s, []),
                            }
                        )

                    mini_taxa = _collect_node_taxa_sql(conn, mini_nodes_by_id)
                    mini_raw_genes = _collect_raw_gene_ids(mini_nodes_by_id, curated_lookup, mini_taxa)
                    mini_id_aliases = build_id_aliases(registry, mini_raw_genes)

                    labels_by_id: dict[str, str] = {}
                    for nid, nd in mini_nodes_by_id.items():
                        lbl = str(nd["label"] or "")
                        labels_by_id[nid] = lbl
                        if nd["has_registry_id"]:
                            _, rk, rkey = _split_node_id(nid)
                            if rk == "perturbation":
                                parsed = _parse_perturbation_key(rkey)
                                if parsed:
                                    labels_by_id[parsed[2]] = lbl
                            else:
                                labels_by_id[rkey] = lbl
                    missing_ctx = sorted(cid for cid in ctx_ref_ids if cid not in labels_by_id)
                    for chunk in _chunks(missing_ctx):
                        ph = ",".join("?" for _ in chunk)
                        for r in conn.execute(
                            f"SELECT node_id, registry_id, label FROM nodes "
                            f"WHERE node_id IN ({ph}) OR registry_id IN ({ph})",
                            [*chunk, *chunk],
                        ).fetchall():
                            lbl = str(r["label"] or "")
                            labels_by_id[str(r["node_id"])] = lbl
                            if r["registry_id"]:
                                labels_by_id[str(r["registry_id"])] = lbl

                    proj = _build_layer_projection(
                        {"nodes": list(mini_nodes_by_id.values()), "links": mini_links},
                        layer=layer,
                        reg=registry,
                        id_aliases=mini_id_aliases,
                        aliases=aliases,
                        orthologs={},
                        association_preds=association_preds,
                        labels_by_id=labels_by_id,
                        curated_lookup=curated_lookup,
                        node_taxa=mini_taxa,
                        sql_only=True,
                    )
                    lb_rows = proj["link_bundles"]
                    for row in lb_rows:
                        self._leak_checker.check_row((row[4], row[9], row[11]), f"link_bundles[{row[0]}]")
                        new_bundle_ids.add(str(row[0]))
                    _insert_batches(
                        conn,
                        "INSERT INTO link_bundles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                        lb_rows,
                    )
                    _insert_batches(
                        conn,
                        "INSERT INTO link_bundle_members VALUES (?,?)",
                        proj["link_bundle_members"],
                    )

            if layer == "L2":
                label_refresh_l2: set[str] = set()
                for chunk in _chunks(sorted(label_changed_l2_cids)):
                    ph = ",".join("?" for _ in chunk)
                    for r in conn.execute(
                        f"SELECT bundle_id FROM link_bundles "
                        f"WHERE layer = 'L2' AND source_cluster_id IN ({ph}) "
                        f"UNION "
                        f"SELECT bundle_id FROM link_bundles "
                        f"WHERE layer = 'L2' AND target_cluster_id IN ({ph})",
                        [*chunk, *chunk],
                    ).fetchall():
                        label_refresh_l2.add(str(r[0]))
                touched_l2_bundle_ids |= old_bundle_ids | new_bundle_ids | label_refresh_l2
                deleted_l2_bundle_ids |= old_bundle_ids - new_bundle_ids

        return touched_l2_bundle_ids, deleted_l2_bundle_ids

    def _update_fts_incremental(
        self,
        *,
        touched_node_ids: set[str],
        deleted_node_ids: set[str],
        changed_node_label_ids: set[str],
        touched_link_keys: set[str],
        deleted_link_keys: set[str],
        touched_l2_bundle_ids: set[str],
        deleted_l2_bundle_ids: set[str],
        build_commit: str,
        built_at: str,
        node_count: int,
        link_count: int,
    ) -> str:
        """Incrementally update `a4b_map_fts.sqlite`; rebuild only if absent, invalid, or unkeyed."""
        _ensure_not_symlink(self.fts_db_path, "fts_db_path")
        if not self.fts_db_path.is_file():
            _build_fts_with_keys(
                self.map_db_path,
                self.fts_db_path,
                concepts_dir=self._concepts_dir(),
            )
            return "rebuilt"

        fts_conn: sqlite3.Connection | None = None
        needs_rebuild = False
        prev_doc_count: int | None = None
        try:
            fts_conn = sqlite3.connect(self.fts_db_path)
            fts_conn.execute("PRAGMA cache_size = -131072")
            fts_conn.execute("PRAGMA synchronous = NORMAL")
            fts_conn.execute("PRAGMA temp_store = MEMORY")
            meta_rows = fts_conn.execute(
                "SELECT schema_version, build_commit, built_at, node_count, link_count FROM fts_meta"
            ).fetchall()
            if len(meta_rows) != 1:
                needs_rebuild = True
            else:
                fts_conn.execute("SELECT doc_id FROM search_docs LIMIT 1").fetchall()
                fts_conn.execute("SELECT rowid FROM search_fts LIMIT 1").fetchall()
                if not _table_exists(fts_conn, "_fts_doc_keys"):
                    needs_rebuild = True
                else:
                    base_docs = int(meta_rows[0][3]) + int(meta_rows[0][4])
                    if _table_exists(fts_conn, "_fts_incremental_meta"):
                        im_row = fts_conn.execute(
                            "SELECT keyed_version, doc_count FROM _fts_incremental_meta LIMIT 1"
                        ).fetchone()
                        if (
                            im_row is None
                            or int(im_row[0]) != _FTS_KEYED_VERSION
                            or int(im_row[1]) < base_docs
                        ):
                            needs_rebuild = True
                        else:
                            prev_doc_count = int(im_row[1])
                    else:
                        n_keys = int(fts_conn.execute("SELECT COUNT(*) FROM _fts_doc_keys").fetchone()[0])
                        n_docs = int(fts_conn.execute("SELECT COUNT(*) FROM search_docs").fetchone()[0])
                        if n_keys != n_docs or n_docs < base_docs:
                            needs_rebuild = True
                        else:
                            prev_doc_count = n_docs
        except (sqlite3.Error, ValueError):
            needs_rebuild = True

        if needs_rebuild:
            if fts_conn is not None:
                fts_conn.close()
            _build_fts_with_keys(
                self.map_db_path,
                self.fts_db_path,
                concepts_dir=self._concepts_dir(),
            )
            return "rebuilt"

        assert fts_conn is not None
        try:
            concept_meta_by_id = self._load_concept_meta()
            map_conn = sqlite3.connect(f"{self.map_db_path.resolve(strict=True).as_uri()}?mode=ro", uri=True)
            map_conn.row_factory = sqlite3.Row
            map_conn.execute("PRAGMA cache_size = -131072")
            map_conn.execute("PRAGMA temp_store = MEMORY")
            try:
                refresh_links = set(touched_link_keys)
                if changed_node_label_ids:
                    for chunk in _chunks(sorted(changed_node_label_ids)):
                        ph = ",".join("?" for _ in chunk)
                        for r in map_conn.execute(
                            f"SELECT link_key FROM links WHERE source_id IN ({ph}) OR target_id IN ({ph})",
                            [*chunk, *chunk],
                        ).fetchall():
                            refresh_links.add(str(r[0]))

                # Load node rows for touched nodes.
                live_nodes: dict[str, sqlite3.Row] = {}
                for chunk in _chunks(sorted(touched_node_ids - deleted_node_ids)):
                    ph = ",".join("?" for _ in chunk)
                    for r in map_conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                        live_nodes[str(r["node_id"])] = r

                # Load link rows to refresh.
                live_links: dict[str, sqlite3.Row] = {}
                for chunk in _chunks(sorted(refresh_links - deleted_link_keys)):
                    ph = ",".join("?" for _ in chunk)
                    for r in map_conn.execute(f"SELECT * FROM links WHERE link_key IN ({ph})", list(chunk)).fetchall():
                        live_links[str(r["link_key"])] = r

                # Also ensure endpoint nodes and context-label lookup for live_links are available.
                needed_node_ids: set[str] = set()
                ctx_ids: set[str] = set()
                for lk_row in live_links.values():
                    needed_node_ids.add(str(lk_row["source_id"]))
                    needed_node_ids.add(str(lk_row["target_id"]))
                    if lk_row["context_json"]:
                        ctx_obj = json.loads(lk_row["context_json"])
                        if isinstance(ctx_obj, dict):
                            for key in ("disease", "anatomy", "cell_type"):
                                for val in _ctx_list(ctx_obj, key):
                                    ctx_ids.add(val)

                endpoint_nodes: dict[str, sqlite3.Row] = dict(live_nodes)
                missing_endpoints = sorted(needed_node_ids - set(endpoint_nodes))
                for chunk in _chunks(missing_endpoints):
                    ph = ",".join("?" for _ in chunk)
                    for r in map_conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", list(chunk)).fetchall():
                        endpoint_nodes[str(r["node_id"])] = r

                labels_by_id: dict[str, str] = {}
                for nid, nd in endpoint_nodes.items():
                    lbl = str(nd["label"] or "")
                    labels_by_id[nid] = lbl
                    if nd["registry_id"]:
                        labels_by_id[str(nd["registry_id"])] = lbl
                missing_ctx_ids = sorted(cid for cid in ctx_ids if cid not in labels_by_id)
                for chunk in _chunks(missing_ctx_ids):
                    ph = ",".join("?" for _ in chunk)
                    for r in map_conn.execute(
                        f"SELECT node_id, registry_id, label FROM nodes "
                        f"WHERE node_id IN ({ph}) OR registry_id IN ({ph})",
                        [*chunk, *chunk],
                    ).fetchall():
                        lbl = str(r["label"] or "")
                        labels_by_id[str(r["node_id"])] = lbl
                        if r["registry_id"]:
                            labels_by_id[str(r["registry_id"])] = lbl

                # Claims & paper years for live links.
                claims_by_link: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
                paper_ids_needed: set[str] = set()
                for chunk in _chunks(sorted(live_links)):
                    ph = ",".join("?" for _ in chunk)
                    for cl in map_conn.execute(
                        "SELECT claim_id, paper_id, link_key, predicate_label, direction, direction_label, "
                        "significance_label, dataset_ids_json "
                        f"FROM claims WHERE link_key IN ({ph}) ORDER BY link_key ASC, claim_id ASC",
                        list(chunk),
                    ).fetchall():
                        claims_by_link[str(cl["link_key"])].append(cl)
                        paper_ids_needed.add(str(cl["paper_id"]))
                for lk_row in live_links.values():
                    for pid in json.loads(lk_row["supporting_papers"]):
                        paper_ids_needed.add(str(pid))

                paper_years: dict[str, int | None] = {}
                for chunk in _chunks(sorted(paper_ids_needed)):
                    ph = ",".join("?" for _ in chunk)
                    for pr in map_conn.execute(
                        f"SELECT paper_id, year FROM papers WHERE paper_id IN ({ph})", list(chunk)
                    ).fetchall():
                        paper_years[str(pr["paper_id"])] = pr["year"]

                # Variant counts per (source_id, predicate_family, target_id) via chunked covering-index SQL.
                pair_keys = sorted(
                    {
                        (str(lk_row["source_id"]), str(lk_row["predicate_family"]), str(lk_row["target_id"]))
                        for lk_row in live_links.values()
                    }
                )
                pair_counts: dict[tuple[str, str, str], int] = {}
                for chunk in _chunks(pair_keys, _PAIR_COUNT_VALUES_BATCH):
                    values_sql = ",".join("(?,?,?)" for _ in chunk)
                    params: list[str] = []
                    for src_id, fam, tgt_id in chunk:
                        params.extend((src_id, fam, tgt_id))
                    for src_id, fam, tgt_id, cnt in map_conn.execute(
                        f"WITH q(s, f, t) AS (VALUES {values_sql}) "
                        "SELECT q.s, q.f, q.t, "
                        "(SELECT COUNT(*) FROM links l "
                        "WHERE l.source_id = q.s AND l.predicate_family = q.f AND l.target_id = q.t) "
                        "FROM q",
                        params,
                    ).fetchall():
                        pair_counts[(str(src_id), str(fam), str(tgt_id))] = int(cnt)

                # Load touched L2 bundle docs for incremental FTS maintenance.
                has_bundle_tables = (
                    _table_exists(map_conn, "node_clusters")
                    and _table_exists(map_conn, "node_cluster_members")
                    and _table_exists(map_conn, "link_bundles")
                    and _table_exists(map_conn, "link_bundle_members")
                )
                live_bundle_rows: list[sqlite3.Row] = []
                if has_bundle_tables:
                    refresh_bundle_ids = sorted(touched_l2_bundle_ids - deleted_l2_bundle_ids)
                    for chunk in _chunks(refresh_bundle_ids):
                        ph = ",".join("?" for _ in chunk)
                        live_bundle_rows.extend(
                            map_conn.execute(
                                f"SELECT * FROM link_bundles WHERE layer = 'L2' AND bundle_id IN ({ph}) "
                                "ORDER BY bundle_id ASC",
                                list(chunk),
                            ).fetchall()
                        )
                built_bundle_docs = (
                    _bundle_ids_fetch_chunks(
                        map_conn,
                        live_bundle_rows,
                        _PaperYearLookup(map_conn),
                        _NodeLabelLookup(map_conn),
                    )
                    if live_bundle_rows
                    else []
                )
            finally:
                map_conn.close()

            _ensure_fts_key_table(fts_conn)
            _ensure_fts_hash_table(fts_conn)

            # Reuse doc_id for updated items and remove deleted items.
            existing_node_doc_ids: dict[str, int] = {}
            for chunk in _chunks(sorted(touched_node_ids)):
                ph = ",".join("?" for _ in chunk)
                for item_key, doc_id in fts_conn.execute(
                    f"SELECT item_key, doc_id FROM _fts_doc_keys WHERE item_type = 'node' AND item_key IN ({ph})",
                    list(chunk),
                ).fetchall():
                    existing_node_doc_ids[str(item_key)] = int(doc_id)

            existing_link_doc_ids: dict[str, int] = {}
            for chunk in _chunks(sorted(refresh_links | deleted_link_keys)):
                ph = ",".join("?" for _ in chunk)
                for item_key, doc_id in fts_conn.execute(
                    f"SELECT item_key, doc_id FROM _fts_doc_keys WHERE item_type = 'link' AND item_key IN ({ph})",
                    list(chunk),
                ).fetchall():
                    existing_link_doc_ids[str(item_key)] = int(doc_id)

            existing_bundle_doc_ids: dict[str, int] = {}
            for chunk in _chunks(sorted(touched_l2_bundle_ids | deleted_l2_bundle_ids)):
                ph = ",".join("?" for _ in chunk)
                for item_key, doc_id in fts_conn.execute(
                    f"SELECT item_key, doc_id FROM _fts_doc_keys WHERE item_type = 'bundle' AND item_key IN ({ph})",
                    list(chunk),
                ).fetchall():
                    existing_bundle_doc_ids[str(item_key)] = int(doc_id)

            live_bundle_ids_set = {doc[0] for doc in built_bundle_docs}
            candidate_existing_ids = sorted(
                {existing_node_doc_ids[nid] for nid in live_nodes if nid in existing_node_doc_ids}
                | {existing_link_doc_ids[lk] for lk in live_links if lk in existing_link_doc_ids}
                | {existing_bundle_doc_ids[bid] for bid in live_bundle_ids_set if bid in existing_bundle_doc_ids}
            )
            existing_hashes: dict[int, str] = {}
            for chunk in _chunks(candidate_existing_ids):
                ph = ",".join("?" for _ in chunk)
                for doc_id, fts_hash in fts_conn.execute(
                    f"SELECT doc_id, fts_hash FROM _fts_doc_hashes WHERE doc_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    existing_hashes[int(doc_id)] = str(fts_hash)

            missing_hash_ids = [doc_id for doc_id in candidate_existing_ids if doc_id not in existing_hashes]
            legacy_doc_hashes: dict[int, str] = {}
            for chunk in _chunks(missing_hash_ids):
                ph = ",".join("?" for _ in chunk)
                for doc_id, rank_score, payload_json, title_text, meta_text in fts_conn.execute(
                    "SELECT d.doc_id, d.rank_score, d.payload_json, f.title_text, f.meta_text "
                    "FROM search_docs d JOIN search_fts f ON f.rowid = d.doc_id "
                    f"WHERE d.doc_id IN ({ph})",
                    list(chunk),
                ).fetchall():
                    if title_text is not None and meta_text is not None:
                        legacy_doc_hashes[int(doc_id)] = _compute_fts_doc_hash(
                            int(rank_score), str(payload_json), str(title_text), str(meta_text)
                        )

            # Compute next_doc_id before deletes so newly inserted docs never collide with reused doc_ids.
            next_doc_id = int(fts_conn.execute("SELECT COALESCE(MAX(doc_id), 0) FROM search_docs").fetchone()[0]) + 1
            doc_ids_to_delete: list[int] = (
                [doc_id for nid, doc_id in existing_node_doc_ids.items() if nid not in live_nodes]
                + [doc_id for lk, doc_id in existing_link_doc_ids.items() if lk not in live_links]
                + [doc_id for bid, doc_id in existing_bundle_doc_ids.items() if bid not in live_bundle_ids_set]
            )

            new_doc_rows: list[tuple[int, str, str, int | None, str, str, int, str]] = []
            new_fts_rows: list[tuple[int, str, str]] = []
            new_key_rows: list[tuple[str, str, int]] = []
            new_hash_rows: list[tuple[int, str]] = []
            hash_only_rows: list[tuple[int, str]] = []

            for nid in sorted(live_nodes):
                item_type, subtype, directed, node_kind, status, rank_score, payload_json, title_text, meta_text = (
                    _node_fts_row(live_nodes[nid], concept_meta_by_id)
                )
                doc_hash = _compute_fts_doc_hash(rank_score, payload_json, title_text, meta_text)
                existing_doc_id = existing_node_doc_ids.get(nid)
                if existing_doc_id is not None:
                    if existing_hashes.get(existing_doc_id) == doc_hash:
                        continue
                    if legacy_doc_hashes.get(existing_doc_id) == doc_hash:
                        hash_only_rows.append((existing_doc_id, doc_hash))
                        continue
                    doc_ids_to_delete.append(existing_doc_id)
                    doc_id = existing_doc_id
                else:
                    doc_id = next_doc_id
                    next_doc_id += 1
                new_doc_rows.append((doc_id, item_type, subtype, directed, node_kind, status, rank_score, payload_json))
                new_fts_rows.append((doc_id, title_text, meta_text))
                new_key_rows.append(("node", nid, doc_id))
                new_hash_rows.append((doc_id, doc_hash))

            for lk in sorted(live_links):
                lk_row = live_links[lk]
                src_nd = endpoint_nodes[str(lk_row["source_id"])]
                tgt_nd = endpoint_nodes[str(lk_row["target_id"])]
                pk = (str(lk_row["source_id"]), str(lk_row["predicate_family"]), str(lk_row["target_id"]))
                rec, title_text, meta_text = _build_link_payload(
                    lk_row,
                    src_nd,
                    tgt_nd,
                    claims_by_link.get(lk, []),
                    paper_years,
                    labels_by_id,
                    has_variants=pair_counts[pk] > 1,
                )
                assert_no_quote_fields(rec)
                is_edge = lk_row["status"] == "edge"
                rank_score = (
                    (1_000_000 if is_edge else 0)
                    + int(lk_row["paper_count"]) * 1000
                    + int(lk_row["claim_count"])
                )
                payload_json = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
                doc_hash = _compute_fts_doc_hash(rank_score, payload_json, title_text, meta_text)
                existing_doc_id = existing_link_doc_ids.get(lk)
                if existing_doc_id is not None:
                    if existing_hashes.get(existing_doc_id) == doc_hash:
                        continue
                    if legacy_doc_hashes.get(existing_doc_id) == doc_hash:
                        hash_only_rows.append((existing_doc_id, doc_hash))
                        continue
                    doc_ids_to_delete.append(existing_doc_id)
                    doc_id = existing_doc_id
                else:
                    doc_id = next_doc_id
                    next_doc_id += 1
                new_doc_rows.append(
                    (
                        doc_id,
                        "link",
                        str(lk_row["status"]),
                        1 if lk_row["directed"] else 0,
                        "",
                        str(lk_row["status"]),
                        rank_score,
                        payload_json,
                    )
                )
                new_fts_rows.append((doc_id, title_text, meta_text))
                new_key_rows.append(("link", lk, doc_id))
                new_hash_rows.append((doc_id, doc_hash))

            for bid, rank_score, subtype, directed_int, payload_json, title_text, meta_text in built_bundle_docs:
                doc_hash = _compute_fts_doc_hash(rank_score, payload_json, title_text, meta_text)
                existing_doc_id = existing_bundle_doc_ids.get(bid)
                if existing_doc_id is not None:
                    if existing_hashes.get(existing_doc_id) == doc_hash:
                        continue
                    if legacy_doc_hashes.get(existing_doc_id) == doc_hash:
                        hash_only_rows.append((existing_doc_id, doc_hash))
                        continue
                    doc_ids_to_delete.append(existing_doc_id)
                    doc_id = existing_doc_id
                else:
                    doc_id = next_doc_id
                    next_doc_id += 1
                new_doc_rows.append(
                    (
                        doc_id,
                        "bundle",
                        subtype,
                        directed_int,
                        "",
                        subtype,
                        rank_score,
                        payload_json,
                    )
                )
                new_fts_rows.append((doc_id, title_text, meta_text))
                new_key_rows.append(("bundle", bid, doc_id))
                new_hash_rows.append((doc_id, doc_hash))

            if doc_ids_to_delete or new_fts_rows:
                am_row = fts_conn.execute(
                    "SELECT v FROM search_fts_config WHERE k = 'automerge' LIMIT 1"
                ).fetchone()
                if am_row is None or int(am_row[0]) != 8:
                    fts_conn.execute("INSERT INTO search_fts(search_fts, rank) VALUES('automerge', 8)")

            for chunk in _chunks(doc_ids_to_delete):
                ph = ",".join("?" for _ in chunk)
                fts_conn.execute(f"DELETE FROM search_fts WHERE rowid IN ({ph})", list(chunk))
                fts_conn.execute(f"DELETE FROM search_docs WHERE doc_id IN ({ph})", list(chunk))
                fts_conn.execute(f"DELETE FROM _fts_doc_keys WHERE doc_id IN ({ph})", list(chunk))
                fts_conn.execute(f"DELETE FROM _fts_doc_hashes WHERE doc_id IN ({ph})", list(chunk))

            _insert_batches(fts_conn, "INSERT INTO search_docs VALUES (?,?,?,?,?,?,?,?)", new_doc_rows)
            _insert_batches(fts_conn, "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (?,?,?)", new_fts_rows)
            _insert_batches(fts_conn, "INSERT INTO _fts_doc_keys(item_type, item_key, doc_id) VALUES (?,?,?)", new_key_rows)
            _insert_batches(fts_conn, "INSERT INTO _fts_doc_hashes(doc_id, fts_hash) VALUES (?,?)", new_hash_rows)
            _insert_batches(
                fts_conn,
                "INSERT INTO _fts_doc_hashes(doc_id, fts_hash) VALUES (?,?) "
                "ON CONFLICT(doc_id) DO UPDATE SET fts_hash = excluded.fts_hash",
                hash_only_rows,
            )

            fts_conn.execute("DELETE FROM fts_meta")
            fts_conn.execute(
                "INSERT INTO fts_meta VALUES (?,?,?,?,?)",
                (API_VERSION, build_commit, built_at, node_count, link_count),
            )
            assert prev_doc_count is not None
            new_doc_count = prev_doc_count + len(new_doc_rows) - len(doc_ids_to_delete)
            _set_fts_incremental_meta(fts_conn, new_doc_count)
            fts_conn.commit()
        finally:
            fts_conn.close()

        return "incremental"

    def snapshot_for_release(
        self,
        dst_map_dir: Path | str,
        *,
        link_in_place: bool = False,
        compute_sha256: bool = True,
    ) -> dict[str, Any]:
        """Write WAL-clean release snapshots (`a4b_map.sqlite`, optional `.sha256`, `a4b_map_fts.sqlite`)."""
        dst_dir = Path(dst_map_dir)
        _ensure_not_symlink(dst_dir, "dst_map_dir")
        dst_dir.mkdir(parents=True, exist_ok=True)

        dst_map_db = dst_dir / MAP_SQLITE_FILENAME
        dst_sha_path = dst_dir / MAP_SQLITE_SHA256_FILENAME
        dst_fts_db = dst_dir / FTS_DB_FILENAME

        if link_in_place:
            _checkpoint_sqlite_delete_journal(self.map_db_path)
            _checkpoint_sqlite_delete_journal(self.fts_db_path)
            _hardlink_atomic(self.map_db_path, dst_map_db)
            _hardlink_atomic(self.fts_db_path, dst_fts_db)
        else:
            _try_ficlone_or_backup(self.map_db_path, dst_map_db)
            _try_ficlone_or_backup(self.fts_db_path, dst_fts_db)

        size_bytes = dst_map_db.stat().st_size
        sha256_hex: str | None = None
        sha256_path_str: str | None = None
        if compute_sha256:
            sha256_hex = sha256_file(dst_map_db)
            fd, tmp_sha_str = tempfile.mkstemp(dir=dst_dir, prefix=f".{MAP_SQLITE_SHA256_FILENAME}.")
            os.close(fd)
            tmp_sha = Path(tmp_sha_str)
            try:
                tmp_sha.write_text(f"{sha256_hex}  {MAP_SQLITE_FILENAME}\n", encoding="utf-8")
                os.chmod(tmp_sha, 0o644)
                os.replace(tmp_sha, dst_sha_path)
            finally:
                if tmp_sha.exists():
                    tmp_sha.unlink()
            sha256_path_str = str(dst_sha_path)
        else:
            _ensure_not_symlink(dst_sha_path, str(dst_sha_path))
            if dst_sha_path.exists():
                dst_sha_path.unlink()

        health = read_health_payload(dst_map_db)
        fts_info = validate_fts_db(dst_fts_db, expected_commit=health["build_commit"])

        return {
            "dst_map_dir": str(dst_dir),
            "map_db_path": str(dst_map_db),
            "sha256_path": sha256_path_str,
            "fts_db_path": str(dst_fts_db),
            "sha256": sha256_hex,
            "size_bytes": size_bytes,
            "health": health,
            "fts": fts_info,
        }
