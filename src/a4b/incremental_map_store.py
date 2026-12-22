"""Incremental entity-indexed SQLite map store for O(batch) cross-paper updates.

Maintains canonical L1-style gene-unified claim bundles, per-node counts/degree,
and cross-paper agreement flags (`form_discordant`, `modality_discordant`,
`cross_modality_consistent`) in a persistent WAL-mode SQLite database. Each
`apply_batch()` call touches only deleted/upserted papers and recomputes only
the affected bundle keys, `noform_key` sibling groups, and nodes inside a
single atomic transaction.
"""

from __future__ import annotations

import collections
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import time
from typing import Any, Mapping, Sequence

from a4b._sqlite import sqlite3
from a4b.map_postprocess import (
    _GENE_KINDS,
    _bundle_hash_id,
    _classify_modality_and_form,
    _compute_context_agreement,
    _extract_end_form,
    _modality_of_strict_node,
    _parse_link_key_parts,
    _split_node_id,
    _strip_end_form,
)
from a4b.schema_v02 import fixed_list

SCHEMA_VERSION = "1.0"
LAYER = "L1"
BUNDLE_STATUS = "gene_unified_same_ctx"

_FORBIDDEN_CLAIM_TEXT_FIELDS = ("quote", "evidence_summary")
_LABEL_PRIORITY_ORDER = {"gene": 0, "protein": 1, "rna": 2}
_CHUNK_SIZE = 500


@dataclass(frozen=True)
class BatchApplyResult:
    """Structured summary returned by `IncrementalMapStore.apply_batch`."""

    papers_upserted: int
    papers_deleted: int
    papers_skipped_unchanged: int
    claims_deleted: int
    claims_inserted: int
    dirty_bundle_keys: int
    dirty_noform_keys: int
    dirty_nodes: int
    bundles_recomputed: int
    bundles_removed: int
    total_papers: int
    total_claims: int
    total_nodes: int
    total_edges: int
    delta_edges: int
    elapsed_ms: float
    delete_ms: float
    insert_ms: float
    recompute_ms: float
    node_update_ms: float


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _refuse_symlink_path(db_path: Path) -> None:
    if db_path.is_symlink():
        raise ValueError(f"refusing to open symlink database path: {db_path}")
    if db_path.exists() and not db_path.is_file():
        raise ValueError(f"database path must be a regular file: {db_path}")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.is_symlink():
            raise ValueError(f"refusing to open database with symlink sidecar: {sidecar}")


def _chunks(items: Sequence[str], size: int = _CHUNK_SIZE) -> Sequence[Sequence[str]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _canonical_l1_node(
    strict_node_id: str,
    *,
    label: str | None,
    has_registry_id: bool,
    id_aliases: Mapping[str, str],
) -> tuple[str, str, str, int, int]:
    """Return `(canon_node_id, kind, resolved_label, label_priority, has_reg_int)` for L1."""
    paper_prefix, raw_kind, raw_key = _split_node_id(strict_node_id)
    if has_registry_id and paper_prefix is None and raw_kind in _GENE_KINDS:
        canon_gene_id = id_aliases.get(raw_key, raw_key)
        canon_id = f"gene:{canon_gene_id}"
        kind = "gene"
    else:
        canon_id = strict_node_id
        kind = "drug_or_perturbation" if raw_kind == "perturbation" else raw_kind
    resolved_label = (label or "").strip() or raw_key or strict_node_id
    priority = _LABEL_PRIORITY_ORDER.get(raw_kind, 3)
    return canon_id, kind, resolved_label, priority, (1 if has_registry_id else 0)


def _compute_bundle_keys(
    *,
    family: str,
    src_strict: str,
    tgt_strict: str,
    src_canon: str,
    tgt_canon: str,
    end_objs: list[dict[str, Any]],
    sig: dict[str, Any],
    comp: Any,
    conds: list[Any],
    association_preds: frozenset[str],
) -> tuple[str, str, str, str, str, str, str, str, str, bool]:
    """Compute exact `map_postprocess` L1 bundle key, hash ID, and JSON-sorted `noform_key`.

    Returns:
        `(bundle_id, raw_key, noform_key, eff_src, eff_tgt, eff_mod_src, eff_mod_tgt,
          eff_form_src, eff_form_tgt, directed)`
    """
    mod_src = _modality_of_strict_node(src_strict)
    mod_tgt = _modality_of_strict_node(tgt_strict)
    form_src_obj = _extract_end_form(end_objs[0])
    form_tgt_obj = _extract_end_form(end_objs[1])
    form_src = json.dumps(form_src_obj, sort_keys=True) if form_src_obj is not None else ""
    form_tgt = json.dumps(form_tgt_obj, sort_keys=True) if form_tgt_obj is not None else ""

    end_pair_0 = {**end_objs[0], "node": src_canon}
    end_pair_1 = {**end_objs[1], "node": tgt_canon}

    is_assoc = family in association_preds
    if is_assoc:
        pair = sorted(
            [
                (src_canon, json.dumps(end_pair_0, sort_keys=True), mod_src, form_src, end_pair_0),
                (tgt_canon, json.dumps(end_pair_1, sort_keys=True), mod_tgt, form_tgt, end_pair_1),
            ],
            key=lambda x: (x[0], x[1]),
        )
        eff_src, eff_end_0, eff_mod_src, eff_form_src, eff_dict_0 = pair[0]
        eff_tgt, eff_end_1, eff_mod_tgt, eff_form_tgt, eff_dict_1 = pair[1]
    else:
        eff_src, eff_end_0, eff_mod_src, eff_form_src, eff_dict_0 = (
            src_canon,
            json.dumps(end_pair_0, sort_keys=True),
            mod_src,
            form_src,
            end_pair_0,
        )
        eff_tgt, eff_end_1, eff_mod_tgt, eff_form_tgt, eff_dict_1 = (
            tgt_canon,
            json.dumps(end_pair_1, sort_keys=True),
            mod_tgt,
            form_tgt,
            end_pair_1,
        )

    raw_key = json.dumps([family, [eff_end_0, eff_end_1], sig, comp, conds], sort_keys=True)
    noform_0 = (
        json.dumps(_strip_end_form(eff_dict_0), sort_keys=True)
        if ("form" in eff_dict_0 or (isinstance(eff_dict_0.get("entity"), dict) and "form" in eff_dict_0["entity"]))
        else eff_end_0
    )
    noform_1 = (
        json.dumps(_strip_end_form(eff_dict_1), sort_keys=True)
        if ("form" in eff_dict_1 or (isinstance(eff_dict_1.get("entity"), dict) and "form" in eff_dict_1["entity"]))
        else eff_end_1
    )
    nf_ends = sorted([noform_0, noform_1]) if is_assoc else [noform_0, noform_1]
    noform_key = json.dumps([family, nf_ends, sig, comp, conds], sort_keys=True)
    bundle_id = _bundle_hash_id(LAYER, raw_key)
    return (
        bundle_id,
        raw_key,
        noform_key,
        eff_src,
        eff_tgt,
        eff_mod_src,
        eff_mod_tgt,
        eff_form_src,
        eff_form_tgt,
        not is_assoc,
    )


def _check_no_forbidden_text_fields(claim: Mapping[str, Any], claim_id: str) -> None:
    for field in _FORBIDDEN_CLAIM_TEXT_FIELDS:
        if field not in claim:
            continue
        val = claim[field]
        if val is None:
            continue
        if isinstance(val, str) and not val.strip():
            continue
        raise ValueError(f"claim {claim_id!r} contains forbidden non-empty field {field!r}")


def _require_non_empty_str(mapping: Mapping[str, Any], key: str, where: str) -> str:
    val = mapping.get(key)
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"{where}: required non-empty string field {key!r} missing or invalid")
    return val.strip()


def _infer_has_registry_id(strict_node_id: str, explicit: Any) -> bool:
    if explicit is not None:
        if not isinstance(explicit, bool):
            raise ValueError(f"has_registry_id must be a bool for node {strict_node_id!r}")
        return explicit
    paper_prefix, _, _ = _split_node_id(strict_node_id)
    return paper_prefix is None


def _build_link_parts_from_claim(claim: Mapping[str, Any], family: str) -> tuple[str, list[dict[str, Any]], dict[str, Any], Any, list[Any]]:
    raw_link_key = claim.get("link_key")
    if raw_link_key is not None:
        if not isinstance(raw_link_key, str) or not raw_link_key.strip():
            raise ValueError(f"claim {claim.get('claim_id')!r}: link_key must be a non-empty JSON string")
        parsed_family, end_objs, sig, comp, conds = _parse_link_key_parts(raw_link_key)
        if not parsed_family:
            raise ValueError(f"claim {claim.get('claim_id')!r}: malformed link_key JSON")
        return parsed_family, end_objs, sig, comp, conds

    end0: dict[str, Any] = {}
    end1: dict[str, Any] = {}
    if claim.get("source_end") is not None:
        if not isinstance(claim["source_end"], dict):
            raise ValueError("source_end must be a dict")
        end0 = dict(claim["source_end"])
    if claim.get("target_end") is not None:
        if not isinstance(claim["target_end"], dict):
            raise ValueError("target_end must be a dict")
        end1 = dict(claim["target_end"])
    if claim.get("source_form") is not None:
        end0["form"] = claim["source_form"]
    if claim.get("target_form") is not None:
        end1["form"] = claim["target_form"]

    raw_sig = claim.get("context") if claim.get("context") is not None else {}
    if not isinstance(raw_sig, dict):
        raise ValueError("context must be a dict")
    raw_comp = claim.get("comparison")
    raw_conds = claim.get("conditions") if claim.get("conditions") is not None else []
    if not isinstance(raw_conds, list):
        raise ValueError("conditions must be a list")
    return family, [end0, end1], raw_sig, raw_comp, raw_conds


def _canonical_paper_sha(paper_id: str, year: int | None, claims: Sequence[Mapping[str, Any]]) -> str:
    payload = json.dumps(
        {"paper_id": paper_id, "year": year, "claims": sorted(claims, key=lambda c: str(c.get("claim_id", "")))},
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE meta (
        schema_version TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        association_predicates_json TEXT NOT NULL,
        paper_count INTEGER NOT NULL,
        claim_count INTEGER NOT NULL,
        node_count INTEGER NOT NULL,
        bundle_count INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE papers (
        paper_id TEXT PRIMARY KEY,
        content_sha TEXT NOT NULL,
        year INTEGER,
        claim_count INTEGER NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE claims (
        claim_id TEXT PRIMARY KEY,
        paper_id TEXT NOT NULL,
        claim_type TEXT NOT NULL,
        bundle_id TEXT NOT NULL,
        noform_key TEXT NOT NULL,
        source_node_id TEXT NOT NULL,
        target_node_id TEXT NOT NULL,
        source_strict_id TEXT NOT NULL,
        target_strict_id TEXT NOT NULL,
        source_modality TEXT NOT NULL,
        target_modality TEXT NOT NULL,
        source_form_json TEXT NOT NULL,
        target_form_json TEXT NOT NULL,
        predicate_family TEXT NOT NULL,
        directed INTEGER NOT NULL,
        direction TEXT NOT NULL,
        significance TEXT,
        FOREIGN KEY (paper_id) REFERENCES papers(paper_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE entity_claim_index (
        node_id TEXT NOT NULL,
        claim_id TEXT NOT NULL,
        paper_id TEXT NOT NULL,
        role TEXT NOT NULL,
        strict_node_id TEXT NOT NULL,
        label TEXT NOT NULL,
        label_priority INTEGER NOT NULL,
        kind TEXT NOT NULL,
        has_registry_id INTEGER NOT NULL,
        is_open_question INTEGER NOT NULL,
        PRIMARY KEY (node_id, claim_id, role),
        FOREIGN KEY (claim_id) REFERENCES claims(claim_id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE node_paper_counts (
        node_id TEXT NOT NULL,
        paper_id TEXT NOT NULL,
        finding_claim_count INTEGER NOT NULL,
        open_question_count INTEGER NOT NULL,
        PRIMARY KEY (node_id, paper_id)
    )
    """,
    """
    CREATE TABLE nodes (
        node_id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        label TEXT NOT NULL,
        has_registry_id INTEGER NOT NULL,
        paper_count INTEGER NOT NULL,
        claim_count INTEGER NOT NULL,
        open_question_count INTEGER NOT NULL,
        degree INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE bundle_keys (
        bundle_id TEXT PRIMARY KEY,
        raw_key TEXT NOT NULL UNIQUE,
        noform_key TEXT NOT NULL,
        source_node_id TEXT NOT NULL,
        target_node_id TEXT NOT NULL,
        predicate_family TEXT NOT NULL,
        directed INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE cross_paper_edges (
        bundle_id TEXT PRIMARY KEY,
        noform_key TEXT NOT NULL,
        source_node_id TEXT NOT NULL,
        target_node_id TEXT NOT NULL,
        predicate_family TEXT NOT NULL,
        directed INTEGER NOT NULL,
        paper_count INTEGER NOT NULL,
        claim_count INTEGER NOT NULL,
        open_question_count INTEGER NOT NULL,
        open_question_papers INTEGER NOT NULL,
        directions_json TEXT NOT NULL,
        direction_summary_json TEXT NOT NULL,
        directions_agree INTEGER NOT NULL,
        cross_modality_consistent INTEGER NOT NULL,
        modality_discordant INTEGER NOT NULL,
        within_form_discordant INTEGER NOT NULL,
        form_discordant INTEGER NOT NULL,
        context_agreement TEXT NOT NULL,
        modality_breakdown_json TEXT NOT NULL,
        gene_modalities_json TEXT NOT NULL,
        bundle_status TEXT NOT NULL,
        FOREIGN KEY (bundle_id) REFERENCES bundle_keys(bundle_id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX idx_claims_paper_id ON claims(paper_id)",
    "CREATE INDEX idx_claims_bundle_id ON claims(bundle_id)",
    "CREATE INDEX idx_eci_claim_id ON entity_claim_index(claim_id)",
    "CREATE INDEX idx_eci_paper_id ON entity_claim_index(paper_id)",
    "CREATE INDEX idx_eci_node_label ON entity_claim_index(node_id, label_priority, label)",
    "CREATE INDEX idx_edges_noform_key ON cross_paper_edges(noform_key)",
    "CREATE INDEX idx_edges_source ON cross_paper_edges(source_node_id)",
    "CREATE INDEX idx_edges_target ON cross_paper_edges(target_node_id)",
)


def _create_schema(conn: sqlite3.Connection, association_preds: frozenset[str], now_iso: str) -> None:
    for stmt in _SCHEMA_STATEMENTS:
        conn.execute(stmt)
    conn.execute(
        """
        INSERT INTO meta (
            schema_version, created_at, updated_at, association_predicates_json,
            paper_count, claim_count, node_count, bundle_count
        ) VALUES (?, ?, ?, ?, 0, 0, 0, 0)
        """,
        (SCHEMA_VERSION, now_iso, now_iso, json.dumps(sorted(association_preds))),
    )


class IncrementalMapStore:
    """Persistent entity-indexed SQLite store supporting O(batch) incremental updates."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        repo_root: Path | None = None,
        association_predicates: Sequence[str] | None = None,
        id_aliases: Mapping[str, str] | None = None,
        cache_size_kib: int = 65536,
    ) -> None:
        self.db_path = Path(db_path)
        _refuse_symlink_path(self.db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.id_aliases: dict[str, str] = dict(id_aliases or {})

        if association_predicates is not None:
            self.association_predicates = frozenset(str(p) for p in association_predicates)
        else:
            self.association_predicates = frozenset(fixed_list("association_predicates", repo_root))

        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA temp_store = MEMORY")
            self._conn.execute(f"PRAGMA cache_size = -{int(cache_size_kib)}")
            self._init_or_validate_schema()
        except Exception:
            self._conn.close()
            raise

    def _init_or_validate_schema(self) -> None:
        tables = {
            row[0]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        if not tables:
            now_iso = _utc_now_iso()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                _create_schema(self._conn, self.association_predicates, now_iso)
                self._conn.execute("COMMIT")
            except Exception:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise
            return

        if "meta" not in tables:
            raise ValueError(f"{self.db_path}: missing required 'meta' table")
        meta_rows = self._conn.execute("SELECT * FROM meta").fetchall()
        if len(meta_rows) != 1:
            raise ValueError(f"{self.db_path}: expected exactly 1 meta row, found {len(meta_rows)}")
        found_version = str(meta_rows[0]["schema_version"])
        if found_version != SCHEMA_VERSION:
            raise ValueError(
                f"{self.db_path}: schema version mismatch (expected {SCHEMA_VERSION!r}, found {found_version!r})"
            )
        claim_cols = {
            row[1]
            for row in self._conn.execute("PRAGMA table_info(claims)").fetchall()
        }
        for forbidden in _FORBIDDEN_CLAIM_TEXT_FIELDS:
            if forbidden in claim_cols:
                raise ValueError(f"{self.db_path}: forbidden column {forbidden!r} present in claims table")

        stored_assoc = frozenset(json.loads(meta_rows[0]["association_predicates_json"]))
        if stored_assoc != self.association_predicates:
            raise ValueError(
                f"{self.db_path}: association_predicates mismatch between store and caller"
            )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None  # type: ignore[assignment]

    def __enter__(self) -> "IncrementalMapStore":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _prepare_paper(self, paper: Mapping[str, Any]) -> tuple[str, str, int | None, list[dict[str, Any]]]:
        if not isinstance(paper, Mapping):
            raise ValueError("each paper must be a mapping")
        paper_id = _require_non_empty_str(paper, "paper_id", "paper")
        year_raw = paper.get("year")
        if year_raw is not None and (not isinstance(year_raw, int) or isinstance(year_raw, bool)):
            raise ValueError(f"paper {paper_id!r}: year must be an integer or None")
        claims_raw = paper.get("claims")
        if not isinstance(claims_raw, list):
            raise ValueError(f"paper {paper_id!r}: claims must be a list")

        raw_sha = paper.get("content_sha")
        if raw_sha is not None:
            if not isinstance(raw_sha, str) or not raw_sha.strip():
                raise ValueError(f"paper {paper_id!r}: content_sha must be a non-empty string")
            content_sha = raw_sha.strip()
        else:
            content_sha = _canonical_paper_sha(paper_id, year_raw, claims_raw)

        prepared_claims: list[dict[str, Any]] = []
        seen_cids: set[str] = set()
        for idx, cl in enumerate(claims_raw):
            if not isinstance(cl, Mapping):
                raise ValueError(f"paper {paper_id!r}: claims[{idx}] must be a mapping")
            where = f"paper {paper_id!r} claims[{idx}]"
            claim_id = _require_non_empty_str(cl, "claim_id", where)
            if claim_id in seen_cids:
                raise ValueError(f"{where}: duplicate claim_id {claim_id!r} within paper")
            seen_cids.add(claim_id)
            _check_no_forbidden_text_fields(cl, claim_id)

            src_strict = _require_non_empty_str(cl, "source", where)
            tgt_strict = _require_non_empty_str(cl, "target", where)
            family_in = _require_non_empty_str(cl, "predicate_family", where)
            direction = _require_non_empty_str(cl, "direction", where)
            claim_type = str(cl.get("claim_type") or "finding").strip() or "finding"
            sig_raw = cl.get("significance")
            significance = str(sig_raw).strip() if sig_raw is not None and str(sig_raw).strip() else None

            src_has_reg = _infer_has_registry_id(src_strict, cl.get("source_has_registry_id"))
            tgt_has_reg = _infer_has_registry_id(tgt_strict, cl.get("target_has_registry_id"))

            src_canon, src_kind, src_label, src_prio, src_reg_int = _canonical_l1_node(
                src_strict,
                label=cl.get("source_label") if isinstance(cl.get("source_label"), str) else None,
                has_registry_id=src_has_reg,
                id_aliases=self.id_aliases,
            )
            tgt_canon, tgt_kind, tgt_label, tgt_prio, tgt_reg_int = _canonical_l1_node(
                tgt_strict,
                label=cl.get("target_label") if isinstance(cl.get("target_label"), str) else None,
                has_registry_id=tgt_has_reg,
                id_aliases=self.id_aliases,
            )

            family, end_objs, sig_obj, comp, conds = _build_link_parts_from_claim(cl, family_in)
            (
                bundle_id,
                raw_key,
                noform_key,
                eff_src,
                eff_tgt,
                eff_mod_src,
                eff_mod_tgt,
                eff_form_src,
                eff_form_tgt,
                directed,
            ) = _compute_bundle_keys(
                family=family,
                src_strict=src_strict,
                tgt_strict=tgt_strict,
                src_canon=src_canon,
                tgt_canon=tgt_canon,
                end_objs=end_objs,
                sig=sig_obj,
                comp=comp,
                conds=conds,
                association_preds=self.association_predicates,
            )

            prepared_claims.append(
                {
                    "claim_id": claim_id,
                    "paper_id": paper_id,
                    "claim_type": claim_type,
                    "is_open_question": 1 if claim_type == "open_question" else 0,
                    "bundle_id": bundle_id,
                    "raw_key": raw_key,
                    "noform_key": noform_key,
                    "source_node_id": eff_src,
                    "target_node_id": eff_tgt,
                    "source_strict_id": src_strict,
                    "target_strict_id": tgt_strict,
                    "source_modality": eff_mod_src,
                    "target_modality": eff_mod_tgt,
                    "source_form_json": eff_form_src,
                    "target_form_json": eff_form_tgt,
                    "predicate_family": family,
                    "directed": 1 if directed else 0,
                    "direction": direction,
                    "significance": significance,
                    "src_node": (src_canon, src_strict, src_label, src_prio, src_kind, src_reg_int),
                    "tgt_node": (tgt_canon, tgt_strict, tgt_label, tgt_prio, tgt_kind, tgt_reg_int),
                }
            )

        return paper_id, content_sha, year_raw, prepared_claims

    def apply_batch(
        self,
        papers_to_upsert: Sequence[Mapping[str, Any]] = (),
        paper_ids_to_delete: Sequence[str] = (),
        *,
        skip_unchanged: bool = True,
        updated_at: str | None = None,
    ) -> BatchApplyResult:
        """Atomically delete/upsert papers and recompute only affected bundles and nodes."""
        t_start = time.perf_counter()

        delete_ids_seen: set[str] = set()
        delete_ids: list[str] = []
        for raw_pid in paper_ids_to_delete:
            if not isinstance(raw_pid, str) or not raw_pid.strip():
                raise ValueError(f"invalid paper_id in paper_ids_to_delete: {raw_pid!r}")
            pid = raw_pid.strip()
            if pid not in delete_ids_seen:
                delete_ids_seen.add(pid)
                delete_ids.append(pid)

        prepared_papers: list[tuple[str, str, int | None, list[dict[str, Any]]]] = []
        upsert_ids_seen: set[str] = set()
        batch_claim_ids: set[str] = set()
        for raw_paper in papers_to_upsert:
            pid, sha, year, claims = self._prepare_paper(raw_paper)
            if pid in upsert_ids_seen:
                raise ValueError(f"duplicate paper_id {pid!r} in papers_to_upsert")
            if pid in delete_ids_seen:
                raise ValueError(f"paper_id {pid!r} appears in both papers_to_upsert and paper_ids_to_delete")
            for cl in claims:
                cid = cl["claim_id"]
                if cid in batch_claim_ids:
                    raise ValueError(f"duplicate claim_id {cid!r} across papers in batch")
                batch_claim_ids.add(cid)
            upsert_ids_seen.add(pid)
            prepared_papers.append((pid, sha, year, claims))

        now_iso = updated_at or _utc_now_iso()
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            meta_row = conn.execute(
                "SELECT paper_count, claim_count, node_count, bundle_count FROM meta"
            ).fetchone()
            prev_papers = int(meta_row["paper_count"])
            prev_claims = int(meta_row["claim_count"])
            prev_nodes = int(meta_row["node_count"])
            prev_edges = int(meta_row["bundle_count"])

            existing_shas: dict[str, str] = {}
            all_check_ids = sorted(upsert_ids_seen | delete_ids_seen)
            for chunk in _chunks(all_check_ids):
                ph = ",".join("?" for _ in chunk)
                for row in conn.execute(
                    f"SELECT paper_id, content_sha FROM papers WHERE paper_id IN ({ph})",
                    chunk,
                ):
                    existing_shas[str(row[0])] = str(row[1])

            actual_upsert: list[tuple[str, str, int | None, list[dict[str, Any]]]] = []
            skipped_unchanged = 0
            for item in prepared_papers:
                pid, sha, _, _ = item
                if skip_unchanged and existing_shas.get(pid) == sha:
                    skipped_unchanged += 1
                    continue
                actual_upsert.append(item)

            actual_delete = [pid for pid in delete_ids if pid in existing_shas]
            replaced_ids = [item[0] for item in actual_upsert if item[0] in existing_shas]
            pids_to_clear = sorted(set(actual_delete) | set(replaced_ids))

            dirty_bundles: set[str] = set()
            dirty_noform_keys: set[str] = set()
            dirty_nodes: set[str] = set()
            node_paper_deltas: dict[tuple[str, str], list[int]] = {}
            node_degree_deltas: dict[str, int] = collections.defaultdict(int)
            bundle_meta_to_insert: dict[str, tuple[str, str, str, str, str, str, int]] = {}
            claims_deleted = 0
            claims_inserted = 0

            # 1. Delete old claims and entity index entries for deleted + replaced papers.
            t_del0 = time.perf_counter()
            if pids_to_clear:
                for chunk in _chunks(pids_to_clear):
                    ph = ",".join("?" for _ in chunk)
                    old_claims = conn.execute(
                        f"SELECT claim_id, paper_id, claim_type, bundle_id, noform_key, "
                        f"source_node_id, target_node_id FROM claims WHERE paper_id IN ({ph})",
                        chunk,
                    ).fetchall()
                    claims_deleted += len(old_claims)
                    for row in old_claims:
                        pid = str(row[1])
                        is_oq = 1 if str(row[2]) == "open_question" else 0
                        dirty_bundles.add(str(row[3]))
                        dirty_noform_keys.add(str(row[4]))
                        src_nid = str(row[5])
                        tgt_nid = str(row[6])
                        for nid in (src_nid, tgt_nid) if src_nid != tgt_nid else (src_nid,):
                            dirty_nodes.add(nid)
                            delta = node_paper_deltas.setdefault((nid, pid), [0, 0])
                            if is_oq:
                                delta[1] -= 1
                            else:
                                delta[0] -= 1

                    conn.execute(
                        f"DELETE FROM entity_claim_index WHERE paper_id IN ({ph})",
                        chunk,
                    )
                    conn.execute(
                        f"DELETE FROM claims WHERE paper_id IN ({ph})",
                        chunk,
                    )
                    conn.execute(
                        f"DELETE FROM papers WHERE paper_id IN ({ph})",
                        chunk,
                    )
            delete_ms = (time.perf_counter() - t_del0) * 1000.0

            # 2. Insert new papers, claims, and entity index entries.
            t_ins0 = time.perf_counter()
            if actual_upsert:
                # Fail loudly if any incoming claim_id collides with a different surviving paper.
                incoming_cids = sorted(
                    cl["claim_id"] for _, _, _, claims in actual_upsert for cl in claims
                )
                for chunk in _chunks(incoming_cids):
                    ph = ",".join("?" for _ in chunk)
                    conflict = conn.execute(
                        f"SELECT claim_id, paper_id FROM claims WHERE claim_id IN ({ph}) LIMIT 1",
                        chunk,
                    ).fetchone()
                    if conflict is not None:
                        raise ValueError(
                            f"claim_id {conflict[0]!r} already belongs to paper {conflict[1]!r}"
                        )

                paper_rows = [
                    (pid, sha, year, len(claims), now_iso)
                    for pid, sha, year, claims in actual_upsert
                ]
                claim_rows: list[tuple[Any, ...]] = []
                eci_rows: list[tuple[Any, ...]] = []

                for pid, _, _, claims in actual_upsert:
                    for cl in claims:
                        b_id = cl["bundle_id"]
                        nf_key = cl["noform_key"]
                        dirty_bundles.add(b_id)
                        dirty_noform_keys.add(nf_key)
                        bundle_meta_to_insert.setdefault(
                            b_id,
                            (
                                b_id,
                                cl["raw_key"],
                                nf_key,
                                cl["source_node_id"],
                                cl["target_node_id"],
                                cl["predicate_family"],
                                cl["directed"],
                            ),
                        )
                        claim_rows.append(
                            (
                                cl["claim_id"],
                                pid,
                                cl["claim_type"],
                                b_id,
                                nf_key,
                                cl["source_node_id"],
                                cl["target_node_id"],
                                cl["source_strict_id"],
                                cl["target_strict_id"],
                                cl["source_modality"],
                                cl["target_modality"],
                                cl["source_form_json"],
                                cl["target_form_json"],
                                cl["predicate_family"],
                                cl["directed"],
                                cl["direction"],
                                cl["significance"],
                            )
                        )
                        src_canon, src_strict, src_label, src_prio, src_kind, src_reg_int = cl["src_node"]
                        tgt_canon, tgt_strict, tgt_label, tgt_prio, tgt_kind, tgt_reg_int = cl["tgt_node"]
                        is_oq = cl["is_open_question"]
                        eci_rows.append(
                            (src_canon, cl["claim_id"], pid, "source", src_strict, src_label, src_prio, src_kind, src_reg_int, is_oq)
                        )
                        eci_rows.append(
                            (tgt_canon, cl["claim_id"], pid, "target", tgt_strict, tgt_label, tgt_prio, tgt_kind, tgt_reg_int, is_oq)
                        )
                        for nid in (src_canon, tgt_canon) if src_canon != tgt_canon else (src_canon,):
                            dirty_nodes.add(nid)
                            delta = node_paper_deltas.setdefault((nid, pid), [0, 0])
                            if is_oq:
                                delta[1] += 1
                            else:
                                delta[0] += 1

                conn.executemany(
                    "INSERT INTO papers (paper_id, content_sha, year, claim_count, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    paper_rows,
                )
                if claim_rows:
                    conn.executemany(
                        """
                        INSERT INTO claims (
                            claim_id, paper_id, claim_type, bundle_id, noform_key,
                            source_node_id, target_node_id, source_strict_id, target_strict_id,
                            source_modality, target_modality, source_form_json, target_form_json,
                            predicate_family, directed, direction, significance
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        claim_rows,
                    )
                    conn.executemany(
                        """
                        INSERT INTO entity_claim_index (
                            node_id, claim_id, paper_id, role, strict_node_id,
                            label, label_priority, kind, has_registry_id, is_open_question
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        eci_rows,
                    )
                claims_inserted = len(claim_rows)
            insert_ms = (time.perf_counter() - t_ins0) * 1000.0

            # 3. Recompute ONLY dirty bundles and dirty `noform_key` sibling groups.
            t_rec0 = time.perf_counter()
            bundles_recomputed = 0
            bundles_removed = 0
            if dirty_bundles:
                sorted_dirty_bundles = sorted(dirty_bundles)
                existing_edges: dict[str, tuple[str, str]] = {}
                for chunk in _chunks(sorted_dirty_bundles):
                    ph = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT bundle_id, source_node_id, target_node_id "
                        f"FROM cross_paper_edges WHERE bundle_id IN ({ph})",
                        chunk,
                    ):
                        existing_edges[str(row[0])] = (str(row[1]), str(row[2]))

                claims_by_bundle: dict[str, list[sqlite3.Row]] = collections.defaultdict(list)
                for chunk in _chunks(sorted_dirty_bundles):
                    ph = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"""
                        SELECT bundle_id, claim_id, paper_id, claim_type, noform_key,
                               source_node_id, target_node_id, source_modality, target_modality,
                               source_form_json, target_form_json, predicate_family, directed, direction
                        FROM claims WHERE bundle_id IN ({ph})
                        """,
                        chunk,
                    ):
                        claims_by_bundle[str(row[0])].append(row)

                bkeys_to_upsert: list[tuple[Any, ...]] = []
                edges_to_upsert: list[tuple[Any, ...]] = []
                bundles_to_delete: list[str] = []

                for b_id in sorted_dirty_bundles:
                    rows = claims_by_bundle.get(b_id)
                    if not rows:
                        if b_id in existing_edges:
                            old_src, old_tgt = existing_edges[b_id]
                            for nid in (old_src, old_tgt) if old_src != old_tgt else (old_src,):
                                node_degree_deltas[nid] -= 1
                                dirty_nodes.add(nid)
                            bundles_to_delete.append(b_id)
                            bundles_removed += 1
                        continue

                    r0 = rows[0]
                    src_nid = str(r0["source_node_id"])
                    tgt_nid = str(r0["target_node_id"])
                    nf_key = str(r0["noform_key"])
                    family = str(r0["predicate_family"])
                    directed = int(r0["directed"])

                    finding_dirs: list[str] = []
                    all_dirs: list[str] = []
                    finding_pids: set[str] = set()
                    open_q_count = 0
                    open_q_pids: set[str] = set()
                    finding_records: list[dict[str, Any]] = []
                    all_records: list[dict[str, Any]] = []
                    dir_counts: collections.Counter[str] = collections.Counter()

                    for row in rows:
                        cid = str(row["claim_id"])
                        pid = str(row["paper_id"])
                        direction = str(row["direction"])
                        is_oq = str(row["claim_type"]) == "open_question"
                        rec = {
                            "claim_id": cid,
                            "direction": direction,
                            "modality_pair": (str(row["source_modality"]), str(row["target_modality"])),
                            "form_pair": (str(row["source_form_json"]), str(row["target_form_json"])),
                        }
                        all_dirs.append(direction)
                        all_records.append(rec)
                        if is_oq:
                            open_q_count += 1
                            open_q_pids.add(pid)
                        else:
                            finding_dirs.append(direction)
                            finding_pids.add(pid)
                            finding_records.append(rec)
                            dir_counts[direction] += 1

                    if not dir_counts:
                        for d in all_dirs:
                            dir_counts[d] += 1

                    directions = sorted(set(finding_dirs or all_dirs))
                    directions_agree = 1 if len(directions) == 1 else 0
                    (
                        cross_mod_consistent,
                        mod_discordant,
                        within_form_discordant,
                        mod_breakdown,
                        gene_mods,
                    ) = _classify_modality_and_form(finding_records or all_records)
                    ctx_agreement = _compute_context_agreement(directions)

                    if b_id not in existing_edges:
                        meta_tuple = bundle_meta_to_insert[b_id]
                        bkeys_to_upsert.append(meta_tuple)
                        for nid in (src_nid, tgt_nid) if src_nid != tgt_nid else (src_nid,):
                            node_degree_deltas[nid] += 1
                            dirty_nodes.add(nid)

                    edges_to_upsert.append(
                        (
                            b_id,
                            nf_key,
                            src_nid,
                            tgt_nid,
                            family,
                            directed,
                            len(finding_pids),
                            len(finding_dirs),
                            open_q_count,
                            len(open_q_pids),
                            json.dumps(directions),
                            json.dumps(dict(sorted(dir_counts.items())), sort_keys=True),
                            directions_agree,
                            1 if cross_mod_consistent else 0,
                            1 if mod_discordant else 0,
                            1 if within_form_discordant else 0,
                            1 if within_form_discordant else 0,
                            ctx_agreement,
                            json.dumps(mod_breakdown, sort_keys=True),
                            json.dumps(gene_mods),
                            BUNDLE_STATUS,
                        )
                    )
                    bundles_recomputed += 1

                if bundles_to_delete:
                    for chunk in _chunks(bundles_to_delete):
                        ph = ",".join("?" for _ in chunk)
                        conn.execute(
                            f"DELETE FROM cross_paper_edges WHERE bundle_id IN ({ph})",
                            chunk,
                        )
                        conn.execute(
                            f"DELETE FROM bundle_keys WHERE bundle_id IN ({ph})",
                            chunk,
                        )

                if bkeys_to_upsert:
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO bundle_keys (
                            bundle_id, raw_key, noform_key, source_node_id, target_node_id,
                            predicate_family, directed
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        bkeys_to_upsert,
                    )

                if edges_to_upsert:
                    conn.executemany(
                        """
                        INSERT INTO cross_paper_edges (
                            bundle_id, noform_key, source_node_id, target_node_id,
                            predicate_family, directed, paper_count, claim_count,
                            open_question_count, open_question_papers,
                            directions_json, direction_summary_json, directions_agree,
                            cross_modality_consistent, modality_discordant,
                            within_form_discordant, form_discordant,
                            context_agreement, modality_breakdown_json,
                            gene_modalities_json, bundle_status
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(bundle_id) DO UPDATE SET
                            paper_count = excluded.paper_count,
                            claim_count = excluded.claim_count,
                            open_question_count = excluded.open_question_count,
                            open_question_papers = excluded.open_question_papers,
                            directions_json = excluded.directions_json,
                            direction_summary_json = excluded.direction_summary_json,
                            directions_agree = excluded.directions_agree,
                            cross_modality_consistent = excluded.cross_modality_consistent,
                            modality_discordant = excluded.modality_discordant,
                            within_form_discordant = excluded.within_form_discordant,
                            form_discordant = excluded.form_discordant,
                            context_agreement = excluded.context_agreement,
                            modality_breakdown_json = excluded.modality_breakdown_json,
                            gene_modalities_json = excluded.gene_modalities_json,
                            bundle_status = excluded.bundle_status
                        """,
                        edges_to_upsert,
                    )

            # Recompute sibling `form_discordant` across each dirty `noform_key`.
            if dirty_noform_keys:
                sorted_nf_keys = sorted(dirty_noform_keys)
                sibs_by_nf: dict[str, list[tuple[str, str, int, int]]] = collections.defaultdict(list)
                for chunk in _chunks(sorted_nf_keys):
                    ph = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT noform_key, bundle_id, directions_json, within_form_discordant, form_discordant "
                        f"FROM cross_paper_edges WHERE noform_key IN ({ph})",
                        chunk,
                    ):
                        sibs_by_nf[str(row[0])].append((str(row[1]), str(row[2]), int(row[3]), int(row[4])))

                flag_updates: list[tuple[int, str]] = []
                for nf_key, sibs in sibs_by_nf.items():
                    if len(sibs) >= 2:
                        sib_dirs: set[str] = set()
                        for _, d_json, _, _ in sibs:
                            sib_dirs.update(json.loads(d_json))
                        sibling_disc = 1 if len(sib_dirs) > 1 else 0
                    else:
                        sibling_disc = 0
                    for b_id, _, within_disc, current_flag in sibs:
                        new_flag = 1 if (within_disc or sibling_disc) else 0
                        if new_flag != current_flag:
                            flag_updates.append((new_flag, b_id))

                if flag_updates:
                    conn.executemany(
                        "UPDATE cross_paper_edges SET form_discordant = ? WHERE bundle_id = ?",
                        flag_updates,
                    )
            recompute_ms = (time.perf_counter() - t_rec0) * 1000.0

            # 4. Update ONLY dirty nodes in O(dirty_nodes * log N).
            t_node0 = time.perf_counter()
            node_count_delta = 0
            if dirty_nodes:
                node_paper_count_deltas: dict[str, int] = collections.defaultdict(int)
                node_claim_count_deltas: dict[str, int] = collections.defaultdict(int)
                node_oq_count_deltas: dict[str, int] = collections.defaultdict(int)

                np_keys = sorted(node_paper_deltas)
                existing_npc: dict[tuple[str, str], tuple[int, int]] = {}
                for i in range(0, len(np_keys), 250):
                    batch_keys = np_keys[i : i + 250]
                    or_clause = " OR ".join("(node_id = ? AND paper_id = ?)" for _ in batch_keys)
                    params = [x for pair in batch_keys for x in pair]
                    for row in conn.execute(
                        f"SELECT node_id, paper_id, finding_claim_count, open_question_count "
                        f"FROM node_paper_counts WHERE {or_clause}",
                        params,
                    ):
                        existing_npc[(str(row[0]), str(row[1]))] = (int(row[2]), int(row[3]))

                npc_upserts: list[tuple[str, str, int, int]] = []
                npc_deletes: list[tuple[str, str]] = []
                for key in np_keys:
                    nid, pid = key
                    df, doq = node_paper_deltas[key]
                    old_f, old_oq = existing_npc.get(key, (0, 0))
                    new_f = old_f + df
                    new_oq = old_oq + doq
                    if new_f < 0 or new_oq < 0:
                        raise RuntimeError(
                            f"negative node_paper_counts for ({nid!r}, {pid!r}): finding={new_f}, open_q={new_oq}"
                        )
                    node_claim_count_deltas[nid] += df
                    node_oq_count_deltas[nid] += doq
                    had_finding = old_f > 0
                    has_finding = new_f > 0
                    if not had_finding and has_finding:
                        node_paper_count_deltas[nid] += 1
                    elif had_finding and not has_finding:
                        node_paper_count_deltas[nid] -= 1
                    if new_f == 0 and new_oq == 0:
                        if key in existing_npc:
                            npc_deletes.append(key)
                    else:
                        npc_upserts.append((nid, pid, new_f, new_oq))

                if npc_deletes:
                    conn.executemany(
                        "DELETE FROM node_paper_counts WHERE node_id = ? AND paper_id = ?",
                        npc_deletes,
                    )
                if npc_upserts:
                    conn.executemany(
                        """
                        INSERT INTO node_paper_counts (node_id, paper_id, finding_claim_count, open_question_count)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(node_id, paper_id) DO UPDATE SET
                            finding_claim_count = excluded.finding_claim_count,
                            open_question_count = excluded.open_question_count
                        """,
                        npc_upserts,
                    )

                sorted_dirty_nodes = sorted(dirty_nodes)
                existing_nodes: dict[str, tuple[str, str, int, int, int, int, int]] = {}
                for chunk in _chunks(sorted_dirty_nodes):
                    ph = ",".join("?" for _ in chunk)
                    for row in conn.execute(
                        f"SELECT node_id, kind, label, has_registry_id, paper_count, "
                        f"claim_count, open_question_count, degree FROM nodes WHERE node_id IN ({ph})",
                        chunk,
                    ):
                        existing_nodes[str(row[0])] = (
                            str(row[1]),
                            str(row[2]),
                            int(row[3]),
                            int(row[4]),
                            int(row[5]),
                            int(row[6]),
                            int(row[7]),
                        )

                nodes_to_delete: list[str] = []
                nodes_to_upsert: list[tuple[str, str, str, int, int, int, int, int]] = []
                for nid in sorted_dirty_nodes:
                    old = existing_nodes.get(nid)
                    old_pc = old[3] if old else 0
                    old_cc = old[4] if old else 0
                    old_oq = old[5] if old else 0
                    old_deg = old[6] if old else 0

                    new_pc = old_pc + node_paper_count_deltas.get(nid, 0)
                    new_cc = old_cc + node_claim_count_deltas.get(nid, 0)
                    new_oq = old_oq + node_oq_count_deltas.get(nid, 0)
                    new_deg = old_deg + node_degree_deltas.get(nid, 0)

                    if new_pc < 0 or new_cc < 0 or new_oq < 0 or new_deg < 0:
                        raise RuntimeError(
                            f"negative node stats for {nid!r}: papers={new_pc}, claims={new_cc}, "
                            f"open_q={new_oq}, degree={new_deg}"
                        )

                    if new_cc == 0 and new_oq == 0 and new_deg == 0:
                        if old is not None:
                            nodes_to_delete.append(nid)
                            node_count_delta -= 1
                        continue

                    # O(log N) B-tree seek via idx_eci_node_label for order-independent canonical label.
                    lbl_row = conn.execute(
                        "SELECT label, kind, has_registry_id FROM entity_claim_index "
                        "WHERE node_id = ? ORDER BY label_priority ASC, label ASC LIMIT 1",
                        (nid,),
                    ).fetchone()
                    if lbl_row is None:
                        raise RuntimeError(f"surviving node {nid!r} has no rows in entity_claim_index")

                    if old is None:
                        node_count_delta += 1
                    nodes_to_upsert.append(
                        (
                            nid,
                            str(lbl_row[1]),
                            str(lbl_row[0]),
                            int(lbl_row[2]),
                            new_pc,
                            new_cc,
                            new_oq,
                            new_deg,
                        )
                    )

                if nodes_to_delete:
                    for chunk in _chunks(nodes_to_delete):
                        ph = ",".join("?" for _ in chunk)
                        conn.execute(f"DELETE FROM nodes WHERE node_id IN ({ph})", chunk)
                if nodes_to_upsert:
                    conn.executemany(
                        """
                        INSERT INTO nodes (
                            node_id, kind, label, has_registry_id,
                            paper_count, claim_count, open_question_count, degree
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(node_id) DO UPDATE SET
                            kind = excluded.kind,
                            label = excluded.label,
                            has_registry_id = excluded.has_registry_id,
                            paper_count = excluded.paper_count,
                            claim_count = excluded.claim_count,
                            open_question_count = excluded.open_question_count,
                            degree = excluded.degree
                        """,
                        nodes_to_upsert,
                    )
            node_update_ms = (time.perf_counter() - t_node0) * 1000.0

            delta_papers = len(actual_upsert) - len(replaced_ids) - len(actual_delete)
            delta_claims = claims_inserted - claims_deleted
            total_papers = prev_papers + delta_papers
            total_claims = prev_claims + delta_claims
            total_nodes = prev_nodes + node_count_delta
            created_bundles = len(bkeys_to_upsert) if dirty_bundles else 0
            delta_edges = created_bundles - bundles_removed
            total_edges = prev_edges + delta_edges

            conn.execute(
                """
                UPDATE meta SET
                    updated_at = ?,
                    paper_count = ?,
                    claim_count = ?,
                    node_count = ?,
                    bundle_count = ?
                WHERE schema_version = ?
                """,
                (now_iso, total_papers, total_claims, total_nodes, total_edges, SCHEMA_VERSION),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        return BatchApplyResult(
            papers_upserted=len(actual_upsert),
            papers_deleted=len(actual_delete),
            papers_skipped_unchanged=skipped_unchanged,
            claims_deleted=claims_deleted,
            claims_inserted=claims_inserted,
            dirty_bundle_keys=len(dirty_bundles),
            dirty_noform_keys=len(dirty_noform_keys),
            dirty_nodes=len(dirty_nodes),
            bundles_recomputed=bundles_recomputed,
            bundles_removed=bundles_removed,
            total_papers=total_papers,
            total_claims=total_claims,
            total_nodes=total_nodes,
            total_edges=total_edges,
            delta_edges=delta_edges,
            elapsed_ms=elapsed_ms,
            delete_ms=delete_ms,
            insert_ms=insert_ms,
            recompute_ms=recompute_ms,
            node_update_ms=node_update_ms,
        )

    def meta(self) -> dict[str, Any]:
        row = self._conn.execute("SELECT * FROM meta").fetchone()
        return dict(row)

    def stats(self) -> dict[str, int]:
        meta = self._conn.execute(
            "SELECT paper_count, claim_count, node_count, bundle_count FROM meta"
        ).fetchone()
        extra = self._conn.execute(
            """
            SELECT
                SUM(CASE WHEN paper_count >= 2 THEN 1 ELSE 0 END) AS multi_paper_edges,
                SUM(CASE WHEN form_discordant = 1 THEN 1 ELSE 0 END) AS form_discordant_bundles,
                SUM(CASE WHEN modality_discordant = 1 THEN 1 ELSE 0 END) AS modality_discordant_bundles
            FROM cross_paper_edges
            """
        ).fetchone()
        return {
            "paper_count": int(meta["paper_count"]),
            "claim_count": int(meta["claim_count"]),
            "node_count": int(meta["node_count"]),
            "bundle_count": int(meta["bundle_count"]),
            "multi_paper_edges": int(extra["multi_paper_edges"] or 0),
            "form_discordant_bundles": int(extra["form_discordant_bundles"] or 0),
            "modality_discordant_bundles": int(extra["modality_discordant_bundles"] or 0),
        }

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        return dict(row) if row is not None else None

    def get_bundle(self, bundle_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT e.*, b.raw_key FROM cross_paper_edges e "
            "JOIN bundle_keys b ON b.bundle_id = e.bundle_id WHERE e.bundle_id = ?",
            (bundle_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_edges_for_node(self, node_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            """
            SELECT * FROM cross_paper_edges WHERE source_node_id = ?
            UNION
            SELECT * FROM cross_paper_edges WHERE target_node_id = ?
            ORDER BY bundle_id
            """,
            (node_id, node_id),
        ).fetchall()
        return [dict(r) for r in rows]

    def snapshot(self) -> dict[str, Any]:
        """Return a deterministic, timestamp-free snapshot of all store tables for exact equality checks."""
        papers = [
            dict(r)
            for r in self._conn.execute(
                "SELECT paper_id, content_sha, year, claim_count FROM papers ORDER BY paper_id"
            ).fetchall()
        ]
        claims = [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM claims ORDER BY claim_id"
            ).fetchall()
        ]
        eci = [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM entity_claim_index ORDER BY node_id, claim_id, role"
            ).fetchall()
        ]
        npc = [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM node_paper_counts ORDER BY node_id, paper_id"
            ).fetchall()
        ]
        nodes = [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM nodes ORDER BY node_id"
            ).fetchall()
        ]
        bkeys = [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM bundle_keys ORDER BY bundle_id"
            ).fetchall()
        ]
        edges = [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM cross_paper_edges ORDER BY bundle_id"
            ).fetchall()
        ]
        return {
            "meta": {
                "schema_version": SCHEMA_VERSION,
                **{
                    k: v
                    for k, v in dict(
                        self._conn.execute(
                            "SELECT paper_count, claim_count, node_count, bundle_count FROM meta"
                        ).fetchone()
                    ).items()
                },
            },
            "papers": papers,
            "claims": claims,
            "entity_claim_index": eci,
            "node_paper_counts": npc,
            "nodes": nodes,
            "bundle_keys": bkeys,
            "cross_paper_edges": edges,
        }


__all__ = [
    "BUNDLE_STATUS",
    "BatchApplyResult",
    "IncrementalMapStore",
    "LAYER",
    "SCHEMA_VERSION",
]
