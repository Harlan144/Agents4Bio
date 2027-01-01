"""FTS5 search index builder and read-only query helpers for Lab Server Phase 1."""

from __future__ import annotations

from collections.abc import Mapping
from functools import lru_cache
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from typing import Any, Callable, TypeVar

from a4b._common import INDEPENDENCE
from a4b._formatting import (
    GENE_MODALITY_ORDER as _GENE_MODALITY_ORDER,
    MODALITY_DISPLAY as _MODALITY_DISPLAY,
    claim_direction_text as _claim_direction_text,
    format_context_summary as _format_context_summary,
    format_link_variant_note_from_key as _link_variant_note,
    node_modality_raw as _node_modality_raw,
    node_modality_suffix as _node_modality_suffix,
)
from a4b._sqlite import sqlite3
from a4b.server.node_ids import has_unsafe_text_chars as _has_unsafe_text_chars, is_full_node_id, is_valid_node_id

FTS_DB_FILENAME = "a4b_map_fts.sqlite"
API_VERSION = "1"
PAGE_SIZE = 50
MAX_QUERY_LEN = 200
MAX_SEARCH_PAGE = 20
MAX_LINKS_PAGE = 100
ALLOWED_LINK_VIEWS: frozenset[str] = frozenset({"strict", "gene", "bundle"})
ALLOWED_SEARCH_VIEWS: frozenset[str] = frozenset({"strict", "bundle"})
QUERY_TIMEOUT_SECONDS = 1.500
PROGRESS_HANDLER_STEPS = 1000

MAP_SEARCH_PAPERS_PER_LINK = 2
MAP_SEARCH_CLAIMS_PER_PAPER = 2
MAP_SEARCH_DATASETS_PER_PAPER = 3
BUNDLE_SAMPLE_MEMBERS = 10
BUNDLE_MAX_DIFF_ROWS = 12
MAX_BUNDLE_ID_LEN = 256
_BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9:._-]+$")
_FTS_STREAM_BATCH = 2000
_FTS_LOOKUP_CACHE_SIZE = 65536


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

ALLOWED_SEARCH_KINDS: frozenset[str] = frozenset(
    {
        "all",
        "link",
        "bundle",
        "bundle_multi",
        "edge",
        "claim",
        "undirected",
        "node",
        "gene",
        "disease",
        "cell_type",
        "tissue",
        "measured_outcome",
        "gene_set",
        "drug_or_perturbation",
        "concept",
        "other",
    }
)

_NODE_KIND_SET: frozenset[str] = frozenset(
    {
        "gene",
        "disease",
        "cell_type",
        "tissue",
        "measured_outcome",
        "gene_set",
        "drug_or_perturbation",
        "concept",
        "other",
    }
)

_INDEPENDENCE_RULE_LABELS: dict[str, str] = INDEPENDENCE

_T = TypeVar("_T")


class InvalidQueryError(ValueError):
    """Raised when client query parameters fail strict validation (HTTP 400)."""


class QueryTimeoutError(RuntimeError):
    """Raised when SQLite progress handler interrupts a slow query (HTTP 503)."""


def open_ro_immutable(db_path: Path) -> sqlite3.Connection:
    """Open a SQLite database strictly in immutable read-only URI mode."""
    resolved = db_path.resolve(strict=True)
    uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def run_with_progress_timeout(
    conn: sqlite3.Connection,
    fn: Callable[[], _T],
    *,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    steps: int = PROGRESS_HANDLER_STEPS,
) -> _T:
    """Run `fn()` while enforcing a wall-clock query cap via `conn.set_progress_handler`."""
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    step_count = max(1, int(steps))

    def _progress_cb() -> int:
        return 1 if time.monotonic() >= deadline else 0

    conn.set_progress_handler(_progress_cb, step_count)
    try:
        return fn()
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            ms = int(round(max(0.0, float(timeout_seconds)) * 1000))
            raise QueryTimeoutError(f"query exceeded {ms} ms time limit") from exc
        raise
    finally:
        conn.set_progress_handler(None, 0)


_PAGE_RE = re.compile(r"^[0-9]{1,4}$")


def validate_map_sqlite_no_quotes(
    conn: sqlite3.Connection,
    *,
    check_evidence_summary: bool = True,
) -> None:
    """Verify `a4b_map.sqlite` has no `quote` column anywhere and optionally that `claims.evidence_summary` is empty/null."""
    tables = [
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        if r[0]
    ]
    if "claims" not in tables:
        raise ValueError("missing claims table in a4b_map.sqlite")
    for tbl in tables:
        escaped_tbl = tbl.replace('"', '""')
        cols = conn.execute(f'PRAGMA table_info("{escaped_tbl}")').fetchall()
        col_names = {str(col[1]).lower() for col in cols}
        if "quote" in col_names:
            raise ValueError(f"table {tbl!r} must not contain a quote column")
        if check_evidence_summary and tbl == "claims" and "evidence_summary" in col_names:
            non_empty = conn.execute(
                "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
            ).fetchone()
            if non_empty is not None:
                raise ValueError("claims.evidence_summary must be empty or null")


def has_full_map_tables(db_path: Path) -> bool:
    """Return True if `a4b_map.sqlite` contains the full map tables (`nodes`, `links`, `claims`, `papers`)."""
    conn = open_ro_immutable(db_path)
    try:
        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0]
        }
        return {"meta", "papers", "nodes", "links", "claims"}.issubset(tables)
    finally:
        conn.close()


def assert_no_quote_fields(obj: Any) -> None:
    """Fail loudly if any JSON object in an API response contains a `quote` or `evidence_summary` key."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).lower()
            if kl == "quote" or kl == "evidence_summary":
                raise ValueError(f"forbidden field {k!r} in API response")
            assert_no_quote_fields(v)
    elif isinstance(obj, list):
        for item in obj:
            assert_no_quote_fields(item)


def validate_query_text(raw_q: str | None) -> str:
    """Validate `q` parameter (<= 200 chars, no control chars/NUL/surrogates)."""
    if raw_q is None:
        return ""
    if not isinstance(raw_q, str):
        raise InvalidQueryError("invalid query")
    if len(raw_q) > MAX_QUERY_LEN:
        raise InvalidQueryError(f"query exceeds {MAX_QUERY_LEN} character limit")
    if _has_unsafe_text_chars(raw_q):
        raise InvalidQueryError("query contains invalid control characters")
    return raw_q.strip()


def validate_search_kind(raw_kind: str | None) -> str:
    """Validate `kind` parameter against strict allowlist."""
    if raw_kind is None or raw_kind == "":
        return "all"
    if not isinstance(raw_kind, str) or raw_kind not in ALLOWED_SEARCH_KINDS:
        raise InvalidQueryError("invalid kind filter")
    return raw_kind


def validate_page(raw_page: str | int | None, *, max_page: int) -> int:
    """Validate `page` as an integer in `[1, max_page]`."""
    if raw_page is None or raw_page == "":
        return 1
    if isinstance(raw_page, bool):
        raise InvalidQueryError("invalid page")
    if isinstance(raw_page, int):
        page = raw_page
    else:
        s = str(raw_page).strip()
        if not _PAGE_RE.fullmatch(s):
            raise InvalidQueryError("invalid page")
        page = int(s)
    if page < 1 or page > max_page:
        raise InvalidQueryError(f"page must be between 1 and {max_page}")
    return page


def validate_node_id(raw_node: str | None) -> str:
    """Validate `node` query parameter against strict registry ID and map node ID patterns."""
    if raw_node is None or not isinstance(raw_node, str):
        raise InvalidQueryError("missing node parameter")
    node = raw_node.strip()
    if not is_valid_node_id(node):
        raise InvalidQueryError("invalid node id")
    return node


def validate_link_view(raw_view: str | None) -> str:
    """Validate optional `/api/links` `view` parameter (`strict`, `gene`, or `bundle`)."""
    if raw_view is None or raw_view == "":
        return "strict"
    if not isinstance(raw_view, str) or raw_view not in ALLOWED_LINK_VIEWS:
        raise InvalidQueryError("invalid view filter")
    return raw_view


def validate_search_view(raw_view: str | None) -> str:
    """Validate optional `/api/search` `view` parameter (`strict` or `bundle`)."""
    if raw_view is None or raw_view == "":
        return "strict"
    if not isinstance(raw_view, str) or raw_view not in ALLOWED_SEARCH_VIEWS:
        raise InvalidQueryError("invalid view filter")
    return raw_view


def validate_bundle_id(raw_bundle_id: str | None) -> str:
    """Validate `bundle_id` path parameter (non-empty, safe chars, max 256 chars)."""
    if raw_bundle_id is None or not isinstance(raw_bundle_id, str):
        raise InvalidQueryError("missing bundle_id")
    if _has_unsafe_text_chars(raw_bundle_id):
        raise InvalidQueryError("invalid bundle_id")
    bid = raw_bundle_id.strip()
    if not bid or len(bid) > MAX_BUNDLE_ID_LEN or not _BUNDLE_ID_RE.fullmatch(bid):
        raise InvalidQueryError("invalid bundle_id")
    if ".." in bid:
        raise InvalidQueryError("invalid bundle_id")
    return bid


def validate_orthologs_flag(raw_val: str | bool | None) -> bool:
    """Validate optional `/api/links` `orthologs` boolean flag."""
    if raw_val is None or raw_val == "":
        return False
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, str):
        norm = raw_val.strip().lower()
        if norm in ("1", "true", "yes"):
            return True
        if norm in ("0", "false", "no"):
            return False
    raise InvalidQueryError("invalid orthologs filter")


def quote_fts5_query(clean_q: str) -> str:
    """Quote every whitespace-separated term as an FTS5 double-quoted literal phrase."""
    tokens = [tok for tok in clean_q.split() if tok]
    if not tokens:
        return ""
    return " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)


def _bundle_modality_suffix(mods: set[str] | list[str]) -> str:
    present = {m for m in mods if m in ("gene", "rna", "protein")}
    if not (present & {"rna", "protein"}):
        return ""
    ordered = [m for m in _GENE_MODALITY_ORDER if m in present]
    return " / ".join(_MODALITY_DISPLAY[m] for m in ordered)


def _link_direction_summary_text(d0: str, *, directed: bool, agree: bool) -> str:
    if not agree or not d0:
        return ""
    if not directed:
        if d0 == "increase":
            return "+ positive correlation"
        if d0 == "decrease":
            return "- negative correlation"
        if d0 == "null":
            return "0 no association"
    else:
        if d0 == "increase":
            return "+ increase"
        if d0 == "decrease":
            return "- decrease"
        if d0 == "null":
            return "0 no change"
    if d0 == "absent":
        return "\u2205 absent"
    return d0.replace("_", " ")


class _NodeLabelLookup:
    """Bounded LRU-cached label lookup backed by indexed SQLite queries on `nodes`."""

    def __init__(self, conn: sqlite3.Connection, *, maxsize: int = _FTS_LOOKUP_CACHE_SIZE) -> None:
        @lru_cache(maxsize=maxsize)
        def _resolve(key: str) -> tuple[bool, str]:
            row = conn.execute("SELECT label FROM nodes WHERE node_id = ? LIMIT 1", (key,)).fetchone()
            if row is not None:
                return True, str(row[0] or "")
            row = conn.execute(
                "SELECT label FROM nodes WHERE registry_id = ? ORDER BY node_id DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is not None:
                return True, str(row[0] or "")
            return False, ""

        self._resolve = _resolve

    def __bool__(self) -> bool:
        return True

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        found, _ = self._resolve(key)
        return found

    def __getitem__(self, key: str) -> str:
        if not isinstance(key, str):
            raise KeyError(key)
        found, val = self._resolve(key)
        if not found:
            raise KeyError(key)
        return val

    def get(self, key: str, default: str | None = None) -> str | None:
        if not isinstance(key, str):
            return default
        found, val = self._resolve(key)
        return val if found else default


class _PaperYearLookup:
    """Bounded LRU-cached paper year lookup backed by indexed SQLite queries on `papers`."""

    def __init__(self, conn: sqlite3.Connection, *, maxsize: int = _FTS_LOOKUP_CACHE_SIZE) -> None:
        @lru_cache(maxsize=maxsize)
        def _resolve(paper_id: str) -> tuple[bool, int | None]:
            row = conn.execute("SELECT year FROM papers WHERE paper_id = ? LIMIT 1", (paper_id,)).fetchone()
            if row is None:
                return False, None
            return True, row[0]

        self._resolve = _resolve

    def __bool__(self) -> bool:
        return True

    def __contains__(self, key: object) -> bool:
        if not isinstance(key, str):
            return False
        found, _ = self._resolve(key)
        return found

    def __getitem__(self, key: str) -> int | None:
        if not isinstance(key, str):
            raise KeyError(key)
        found, val = self._resolve(key)
        if not found:
            raise KeyError(key)
        return val

    def get(self, key: str, default: int | None = None) -> int | None:
        if not isinstance(key, str):
            return default
        found, val = self._resolve(key)
        return val if found else default


def _build_link_payload(
    link_row: sqlite3.Row | Mapping[str, Any],
    src_row: sqlite3.Row | Mapping[str, Any],
    tgt_row: sqlite3.Row | Mapping[str, Any],
    claims_rows: list[sqlite3.Row],
    paper_years: Mapping[str, int | None] | _PaperYearLookup,
    labels_by_id: Mapping[str, str] | _NodeLabelLookup,
    *,
    has_variants: bool = False,
) -> tuple[dict[str, Any], str, str]:
    """Build compact link JSON payload (zero quotes) and FTS text `(title_text, meta_text)`."""
    directed = bool(link_row["directed"])
    agree = bool(link_row["directions_agree"])
    dirs = json.loads(link_row["directions_json"])
    d0 = str(dirs[0]) if agree and dirs else ""
    ctx = json.loads(link_row["context_json"]) if link_row["context_json"] else {}
    ctx_txt = _format_context_summary(ctx if isinstance(ctx, dict) else {}, labels_by_id)
    rule_key = str(link_row["independence_rule"] or "")
    rule_txt = _INDEPENDENCE_RULE_LABELS.get(rule_key, rule_key)

    supporting_pids = [str(x) for x in json.loads(link_row["supporting_papers"])]
    claims_by_pid: dict[str, list[sqlite3.Row]] = {}
    for cl in claims_rows:
        claims_by_pid.setdefault(str(cl["paper_id"]), []).append(cl)

    dir_summary_txt = _link_direction_summary_text(d0, directed=directed, agree=agree)
    paper_items: list[dict[str, Any]] = []
    fts_meta_bits: list[str] = [
        ctx_txt,
        rule_key,
        rule_txt,
        "edge" if link_row["status"] == "edge" else "single-paper claim",
        "association (no direction)" if not directed else "",
        d0,
        dir_summary_txt,
    ]
    for pid in supporting_pids:
        fts_meta_bits.append(pid)
        p_claims = claims_by_pid.get(pid, [])
        ds_ids: list[str] = []
        seen_ds: set[str] = set()
        for cl in p_claims:
            if cl["dataset_ids_json"]:
                for ds in json.loads(cl["dataset_ids_json"]):
                    ds_s = str(ds)
                    if ds_s not in seen_ds:
                        seen_ds.add(ds_s)
                        ds_ids.append(ds_s)
            cl_dir_txt = _claim_direction_text(cl["direction"], cl["direction_label"], directed=directed)
            fts_meta_bits.extend(
                [
                    str(cl["claim_id"] or ""),
                    str(cl["predicate_label"] or ""),
                    cl_dir_txt,
                    str(cl["significance_label"] or ""),
                ]
            )
        fts_meta_bits.extend(ds_ids)

        if len(paper_items) < MAP_SEARCH_PAPERS_PER_LINK:
            cl_items = [
                [
                    str(cl["claim_id"] or ""),
                    str(cl["predicate_label"] or ""),
                    _claim_direction_text(cl["direction"], cl["direction_label"], directed=directed),
                    str(cl["significance_label"] or ""),
                ]
                for cl in p_claims[:MAP_SEARCH_CLAIMS_PER_PAPER]
            ]
            paper_items.append(
                {
                    "id": pid,
                    "y": paper_years.get(pid),
                    "ds": ds_ids[:MAP_SEARCH_DATASETS_PER_PAPER],
                    "more_ds": max(0, len(ds_ids) - MAP_SEARCH_DATASETS_PER_PAPER),
                    "c": cl_items,
                    "more_c": max(0, len(p_claims) - MAP_SEARCH_CLAIMS_PER_PAPER),
                }
            )

    src_reg = str(src_row["registry_id"] or "") if src_row["has_registry_id"] else ""
    tgt_reg = str(tgt_row["registry_id"] or "") if tgt_row["has_registry_id"] else ""
    src_label = str(src_row["label"] or "")
    tgt_label = str(tgt_row["label"] or "")
    src_mod = _node_modality_suffix(str(link_row["source_id"]))
    tgt_mod = _node_modality_suffix(str(link_row["target_id"]))
    pred_label = str(link_row["predicate_family_label"] or link_row["predicate_family"] or "")
    var_txt = _link_variant_note(str(link_row["link_key"]), ctx_txt, labels_by_id) if has_variants else ""
    if var_txt:
        fts_meta_bits.append(var_txt)

    rec: dict[str, Any] = {
        "source_id": str(link_row["source_id"]),
        "s": src_label,
        "sk": src_reg,
        **({"sm": src_mod} if src_mod else {}),
        "t": tgt_label,
        "tk": tgt_reg,
        **({"tm": tgt_mod} if tgt_mod else {}),
        "p": pred_label,
        "dir": directed,
        "st": "edge" if link_row["status"] == "edge" else "claim",
        "u": 0 if directed else 1,
        "da": agree,
        "d": d0,
        "np": int(link_row["paper_count"]),
        "nc": int(link_row["claim_count"]),
        "ctx": ctx_txt,
        "var": var_txt,
        "rule": rule_txt,
        "papers": paper_items,
        "more_p": max(0, len(supporting_pids) - MAP_SEARCH_PAPERS_PER_LINK),
    }
    if len(supporting_pids) > MAP_SEARCH_PAPERS_PER_LINK:
        rec["pids"] = supporting_pids

    title_text = " ".join(x for x in (src_label, src_mod, src_reg, pred_label, tgt_label, tgt_mod, tgt_reg) if x)
    meta_text = " ".join(x for x in fts_meta_bits if x)
    return rec, title_text, meta_text


def build_bundle_fts_doc(
    bundle_row: sqlite3.Row | Mapping[str, Any],
    src_cluster: sqlite3.Row | Mapping[str, Any] | None,
    tgt_cluster: sqlite3.Row | Mapping[str, Any] | None,
    member_link_rows: list[sqlite3.Row],
    nodes_by_id: Mapping[str, sqlite3.Row | Mapping[str, Any]],
    claims_by_link: Mapping[str, list[sqlite3.Row]],
    paper_years: Mapping[str, int | None] | _PaperYearLookup,
    labels_by_id: Mapping[str, str] | _NodeLabelLookup,
    node_to_clusters: Mapping[str, set[str]],
) -> tuple[int, str, int, str, str, str]:
    """Build FTS5 document `(rank_score, subtype, directed_int, payload_json, title_text, meta_text)` for an L2 bundle."""
    bid = str(bundle_row["bundle_id"])
    src_cid = str(bundle_row["source_cluster_id"])
    tgt_cid = str(bundle_row["target_cluster_id"])
    src_nid = _strip_layer_prefix(src_cid, "L2")
    tgt_nid = _strip_layer_prefix(tgt_cid, "L2")
    src_lbl = str(src_cluster["canonical_label"]) if src_cluster is not None else src_nid
    tgt_lbl = str(tgt_cluster["canonical_label"]) if tgt_cluster is not None else tgt_nid
    src_reg = str(src_cluster["registry_id"] or "") if (src_cluster is not None and src_cluster["registry_id"]) else ""
    tgt_reg = str(tgt_cluster["registry_id"] or "") if (tgt_cluster is not None and tgt_cluster["registry_id"]) else ""
    diff_doc = json.loads(bundle_row["context_diff_json"]) if bundle_row["context_diff_json"] else {}

    strict_link_count = int(bundle_row["strict_link_count"])
    paper_count = int(bundle_row["paper_count"])
    claim_count = int(bundle_row["claim_count"])
    directed = bool(bundle_row["directed"])
    pf = str(bundle_row["predicate_family"] or "")
    has_strict_edge = bool(diff_doc.get("has_strict_edge", False))
    strict_edge_papers = int(diff_doc.get("strict_edge_papers") or 0)
    dirs = [str(x) for x in (diff_doc.get("directions") or [])]
    agree = bool(diff_doc.get("directions_agree", len(dirs) <= 1))
    d0 = str(dirs[0]) if agree and dirs else ""
    subtype = "edge" if has_strict_edge else ("bundle_multi" if paper_count >= 2 else "claim")
    rank_score = (
        (1_000_000 if has_strict_edge else 0)
        + (500_000 if paper_count >= 2 else 0)
        + paper_count * 1000
        + claim_count
    )
    is_unbundled_edge = has_strict_edge and strict_link_count == 1
    rows_all = diff_doc.get("rows") or []

    sample_members: list[dict[str, Any]] = []
    meta_bits: list[str] = [
        bid,
        subtype,
        "bundle",
        "cross-context bundle",
        str(bundle_row["context_agreement"] or ""),
        "association (no direction)" if not directed else "",
        d0,
        _link_direction_summary_text(d0, directed=directed, agree=agree),
    ]
    meta_bits.extend(str(x) for x in (diff_doc.get("species") or ()))
    meta_bits.extend(str(x) for x in (diff_doc.get("differing_fields") or ()))
    shared_ctx = diff_doc.get("shared") or {}
    if isinstance(shared_ctx, dict):
        for val in shared_ctx.values():
            if isinstance(val, list):
                meta_bits.extend(str(x) for x in val if x)
            elif val:
                meta_bits.append(str(val))

    src_bundle_mods: set[str] = set()
    tgt_bundle_mods: set[str] = set()
    for ml in member_link_rows[:BUNDLE_SAMPLE_MEMBERS]:
        ml_key = str(ml["link_key"])
        ml_src_id = str(ml["source_id"])
        ml_tgt_id = str(ml["target_id"])
        ml_claims = claims_by_link.get(ml_key, [])
        ml_rec, _, ml_meta = _build_link_payload(
            ml,
            nodes_by_id[ml_src_id],
            nodes_by_id[ml_tgt_id],
            ml_claims,
            paper_years,
            labels_by_id,
            has_variants=strict_link_count > 1,
        )
        ml_rec["link_key"] = ml_key
        sample_members.append(ml_rec)
        if ml_meta:
            meta_bits.append(ml_meta)
        for end_id in (ml_src_id, ml_tgt_id):
            end_mod = _node_modality_raw(end_id)
            if not end_mod:
                continue
            end_clusters_set = node_to_clusters.get(end_id, ())
            if src_cid in end_clusters_set:
                src_bundle_mods.add(end_mod)
            if tgt_cid in end_clusters_set:
                tgt_bundle_mods.add(end_mod)

    src_mod = _bundle_modality_suffix(src_bundle_mods)
    tgt_mod = _bundle_modality_suffix(tgt_bundle_mods)
    pfl = sample_members[0]["p"] if sample_members else pf.replace("_", " ")
    bundle_status = str(diff_doc.get("bundle_status") or "related_across_contexts")

    rec: dict[str, Any] = {
        "id": bid,
        "src": src_lbl,
        "tgt": tgt_lbl,
        "src_mod": src_mod,
        "tgt_mod": tgt_mod,
        "pf": pf,
        "pfl": pfl,
        "dir": directed,
        "st": "edge" if is_unbundled_edge else "claim",
        "n_papers": paper_count,
        "n_claims": claim_count,
        "da": agree,
        "dirs": dirs,
        "bundle": {
            "bundle_id": bid,
            "layer": "L2",
            "status": bundle_status,
            "strict_link_count": strict_link_count,
            "has_strict_edge": has_strict_edge,
            "strict_edge_papers": strict_edge_papers,
            "context_agreement": str(bundle_row["context_agreement"]),
            "cross_modality_consistent": bool(diff_doc.get("cross_modality_consistent", False)),
            "modality_discordant": bool(bundle_row["modality_discordant"]),
            "form_discordant": bool(diff_doc.get("form_discordant", False)),
            "modality_breakdown": diff_doc.get("modality_breakdown") or {},
            "gene_modalities": diff_doc.get("gene_modalities") or [],
            "species": diff_doc.get("species") or [],
            "context_diff": {
                "shared": shared_ctx,
                "differing_fields": diff_doc.get("differing_fields") or [],
                "rows": rows_all[:BUNDLE_MAX_DIFF_ROWS],
                "rows_total": len(rows_all),
            },
            "sample_members": sample_members,
        },
    }
    assert_no_quote_fields(rec)

    title_text = " ".join(
        x for x in (src_lbl, src_mod, src_reg, src_nid, pfl, pf, tgt_lbl, tgt_mod, tgt_reg, tgt_nid) if x
    )
    meta_text = " ".join(x for x in meta_bits if x)
    payload_json = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
    return rank_score, subtype, 1 if directed else 0, payload_json, title_text, meta_text


def _bundle_ids_fetch_chunks(
    src_conn: sqlite3.Connection,
    bundle_rows: list[sqlite3.Row],
    paper_years: Mapping[str, int | None] | _PaperYearLookup,
    labels_by_id: Mapping[str, str] | _NodeLabelLookup,
) -> list[tuple[str, int, str, int, str, str, str]]:
    """Fetch endpoint clusters and sampled member links for a batch of L2 `link_bundles` rows."""
    if not bundle_rows:
        return []
    end_cids = sorted(
        {str(b["source_cluster_id"]) for b in bundle_rows}
        | {str(b["target_cluster_id"]) for b in bundle_rows}
    )
    end_clusters: dict[str, sqlite3.Row] = {}
    node_to_clusters: dict[str, set[str]] = {}
    for i in range(0, len(end_cids), 500):
        chunk = end_cids[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        for cr in src_conn.execute(f"SELECT * FROM node_clusters WHERE cluster_id IN ({ph})", chunk).fetchall():
            end_clusters[str(cr["cluster_id"])] = cr
        for mr in src_conn.execute(
            f"SELECT cluster_id, node_id FROM node_cluster_members WHERE cluster_id IN ({ph})",
            chunk,
        ).fetchall():
            node_to_clusters.setdefault(str(mr["node_id"]), set()).add(str(mr["cluster_id"]))

    bundle_ids = [str(b["bundle_id"]) for b in bundle_rows]
    member_links_by_bundle: dict[str, list[sqlite3.Row]] = {}
    all_link_keys: set[str] = set()
    strict_end_ids: set[str] = set()
    for i in range(0, len(bundle_ids), 500):
        chunk = bundle_ids[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        bm_rows = src_conn.execute(
            f"SELECT sub.* FROM ("
            f"  SELECT bm.bundle_id, l.*, "
            f"         ROW_NUMBER() OVER ("
            f"           PARTITION BY bm.bundle_id "
            f"           ORDER BY CASE WHEN l.status = 'edge' THEN 0 ELSE 1 END, "
            f"                    l.paper_count DESC, l.claim_count DESC, l.link_key ASC"
            f"         ) AS rn "
            f"  FROM link_bundle_members bm "
            f"  JOIN links l ON l.link_key = bm.link_key "
            f"  WHERE bm.bundle_id IN ({ph})"
            f") sub WHERE sub.rn <= ? ORDER BY sub.bundle_id ASC, sub.rn ASC",
            [*chunk, BUNDLE_SAMPLE_MEMBERS],
        ).fetchall()
        for mr in bm_rows:
            bid = str(mr["bundle_id"])
            member_links_by_bundle.setdefault(bid, []).append(mr)
            all_link_keys.add(str(mr["link_key"]))
            strict_end_ids.add(str(mr["source_id"]))
            strict_end_ids.add(str(mr["target_id"]))

    nodes_by_id: dict[str, sqlite3.Row] = {}
    se_list = sorted(strict_end_ids)
    for i in range(0, len(se_list), 500):
        chunk = se_list[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        for nr in src_conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", chunk).fetchall():
            nodes_by_id[str(nr["node_id"])] = nr

    claims_by_link: dict[str, list[sqlite3.Row]] = {}
    lk_list = sorted(all_link_keys)
    for i in range(0, len(lk_list), 500):
        chunk = lk_list[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        for cl in src_conn.execute(
            "SELECT claim_id, paper_id, link_key, predicate_label, direction, direction_label, "
            f"significance_label, dataset_ids_json FROM claims WHERE link_key IN ({ph}) ORDER BY claim_id",
            chunk,
        ).fetchall():
            claims_by_link.setdefault(str(cl["link_key"]), []).append(cl)

    out: list[tuple[str, int, str, int, str, str, str]] = []
    for br in bundle_rows:
        bid = str(br["bundle_id"])
        rank_score, subtype, directed_int, payload_json, title_text, meta_text = build_bundle_fts_doc(
            br,
            end_clusters.get(str(br["source_cluster_id"])),
            end_clusters.get(str(br["target_cluster_id"])),
            member_links_by_bundle.get(bid, []),
            nodes_by_id,
            claims_by_link,
            paper_years,
            labels_by_id,
            node_to_clusters,
        )
        out.append((bid, rank_score, subtype, directed_int, payload_json, title_text, meta_text))
    return out


def build_fts_index(
    map_db_path: str | Path,
    out_fts_path: str | Path,
    *,
    concepts_dir: str | Path | None = None,
    include_doc_keys: bool = False,
) -> dict[str, Any]:
    """Build a separate read-only FTS5 SQLite index from `a4b_map.sqlite` via streaming merge-join."""
    src_db = Path(map_db_path)
    dst_fts = Path(out_fts_path)
    if src_db.is_symlink() or not src_db.is_file():
        raise FileNotFoundError(f"a4b_map.sqlite missing or is a symlink: {src_db}")
    if dst_fts.is_symlink():
        raise ValueError(f"refusing to overwrite symlink FTS index: {dst_fts}")
    if sqlite3.sqlite_version_info < (3, 43, 0):
        raise RuntimeError(
            f"SQLite >= 3.43.0 is required for FTS5 contentless_delete=1 (found {sqlite3.sqlite_version})"
        )

    concept_meta_by_id: dict[str, dict[str, Any]] = {}
    from a4b.concepts import load_concept_cards
    from a4b.registry import find_repo_root

    resolved_cdir: Path | None = Path(concepts_dir) if concepts_dir is not None else None
    if resolved_cdir is None:
        try:
            resolved_cdir = find_repo_root() / "concepts"
        except FileNotFoundError:
            resolved_cdir = None
    if resolved_cdir is not None and resolved_cdir.is_dir():
        for cc in load_concept_cards(resolved_cdir):
            concept_meta_by_id[cc["concept_id"]] = cc

    dst_fts.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_str = tempfile.mkstemp(dir=dst_fts.parent, prefix=f".{dst_fts.name}.")
    os.close(fd)
    tmp_path = Path(tmp_str)
    build_commit = ""
    built_at = ""
    node_count = 0
    link_count = 0
    try:
        src_conn = open_ro_immutable(src_db)
        try:
            validate_map_sqlite_no_quotes(src_conn)
            meta_rows = src_conn.execute("SELECT * FROM meta").fetchall()
            if len(meta_rows) != 1:
                raise ValueError(f"expected 1 row in meta table, got {len(meta_rows)}")
            meta_row = meta_rows[0]
            build_commit = str(meta_row["build_commit"])
            built_at = str(meta_row["built_at"])

            out_conn = sqlite3.connect(tmp_path)
            try:
                out_conn.executescript(
                    """
                    PRAGMA journal_mode = DELETE;
                    PRAGMA synchronous = NORMAL;
                    PRAGMA cache_size = -131072;
                    PRAGMA temp_store = MEMORY;

                    CREATE TABLE fts_meta (
                        schema_version TEXT NOT NULL,
                        build_commit TEXT NOT NULL,
                        built_at TEXT NOT NULL,
                        node_count INTEGER NOT NULL,
                        link_count INTEGER NOT NULL
                    );

                    CREATE TABLE search_docs (
                        doc_id INTEGER PRIMARY KEY,
                        item_type TEXT NOT NULL,
                        subtype TEXT NOT NULL,
                        directed INTEGER,
                        node_kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        rank_score INTEGER NOT NULL,
                        payload_json TEXT NOT NULL
                    );

                    CREATE VIRTUAL TABLE search_fts USING fts5(
                        title_text,
                        meta_text,
                        content='',
                        contentless_delete=1,
                        tokenize='unicode61'
                    );
                    """
                )
                if include_doc_keys:
                    out_conn.executescript(
                        """
                        CREATE TABLE IF NOT EXISTS _fts_doc_keys (
                            item_type TEXT NOT NULL,
                            item_key TEXT NOT NULL,
                            doc_id INTEGER NOT NULL UNIQUE,
                            PRIMARY KEY (item_type, item_key)
                        );
                        CREATE TABLE IF NOT EXISTS _fts_doc_hashes (
                            doc_id INTEGER PRIMARY KEY,
                            fts_hash TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS _fts_incremental_meta (
                            keyed_version INTEGER PRIMARY KEY,
                            doc_count INTEGER NOT NULL
                        );
                        """
                    )

                docs_batch: list[tuple[int, str, str, int | None, str, str, int, str]] = []
                fts_batch: list[tuple[int, str, str]] = []
                keys_batch: list[tuple[str, str, int]] = []
                hashes_batch: list[tuple[int, str]] = []

                def _flush_batches() -> None:
                    if not docs_batch:
                        return
                    out_conn.executemany(
                        "INSERT INTO search_docs VALUES (?,?,?,?,?,?,?,?)",
                        docs_batch,
                    )
                    out_conn.executemany(
                        "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (?,?,?)",
                        fts_batch,
                    )
                    if include_doc_keys and keys_batch:
                        out_conn.executemany(
                            "INSERT INTO _fts_doc_keys(item_type, item_key, doc_id) VALUES (?,?,?)",
                            keys_batch,
                        )
                    if include_doc_keys and hashes_batch:
                        out_conn.executemany(
                            "INSERT INTO _fts_doc_hashes(doc_id, fts_hash) VALUES (?,?)",
                            hashes_batch,
                        )
                    docs_batch.clear()
                    fts_batch.clear()
                    keys_batch.clear()
                    hashes_batch.clear()

                doc_id = 1

                # Nodes first in doc_id order; rank_score orders search results cleanly.
                node_cur = src_conn.execute("SELECT * FROM nodes ORDER BY node_id")
                try:
                    while True:
                        nd_chunk = node_cur.fetchmany(_FTS_STREAM_BATCH)
                        if not nd_chunk:
                            break
                        for nd in nd_chunk:
                            node_id_str = str(nd["node_id"])
                            payload = {
                                "node_id": node_id_str,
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
                            title_text = " ".join(
                                x for x in (str(nd["label"]), str(nd["registry_id"] or ""), node_id_str) if x
                            )
                            cc_meta = (
                                concept_meta_by_id.get(str(nd["registry_id"] or ""))
                                if str(nd["kind"]) == "concept"
                                else None
                            )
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
                            payload_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                            docs_batch.append(
                                (
                                    doc_id,
                                    "node",
                                    str(nd["kind"]),
                                    None,
                                    str(nd["kind"]),
                                    "",
                                    rank_score,
                                    payload_json,
                                )
                            )
                            fts_batch.append((doc_id, title_text, meta_text))
                            if include_doc_keys:
                                keys_batch.append(("node", node_id_str, doc_id))
                                hashes_batch.append(
                                    (doc_id, _compute_fts_doc_hash(rank_score, payload_json, title_text, meta_text))
                                )
                            doc_id += 1
                            node_count += 1
                            if len(docs_batch) >= _FTS_STREAM_BATCH:
                                _flush_batches()
                finally:
                    node_cur.close()
                _flush_batches()

                multi_variant_pairs: set[tuple[str, str, str]] = {
                    (str(r[0]), str(r[1]), str(r[2]))
                    for r in src_conn.execute(
                        "SELECT source_id, predicate_family, target_id FROM links "
                        "GROUP BY source_id, predicate_family, target_id HAVING COUNT(*) > 1"
                    )
                }

                labels_by_id = _NodeLabelLookup(src_conn)
                paper_years = _PaperYearLookup(src_conn)

                link_cur = src_conn.execute(
                    "SELECT "
                    "l.link_id, l.link_key, l.source_id, l.target_id, l.directed, "
                    "l.predicate_family, l.predicate_family_label, l.status, "
                    "l.directions_agree, l.directions_json, l.independence_rule, "
                    "l.claim_count, l.paper_count, l.supporting_papers, l.context_json, "
                    "sn.node_id AS src_node_id, sn.registry_id AS src_registry_id, "
                    "sn.has_registry_id AS src_has_registry_id, sn.label AS src_label, "
                    "tn.node_id AS tgt_node_id, tn.registry_id AS tgt_registry_id, "
                    "tn.has_registry_id AS tgt_has_registry_id, tn.label AS tgt_label "
                    "FROM links l "
                    "LEFT JOIN nodes sn ON sn.node_id = l.source_id "
                    "LEFT JOIN nodes tn ON tn.node_id = l.target_id "
                    "ORDER BY l.link_key ASC, l.link_id ASC"
                )
                claim_cur = src_conn.execute(
                    "SELECT claim_id, paper_id, link_key, predicate_label, direction, "
                    "direction_label, significance_label, dataset_ids_json "
                    "FROM claims ORDER BY link_key ASC, claim_id ASC"
                )
                try:
                    claim_buf: list[sqlite3.Row] = []
                    claim_idx = 0
                    claim_exhausted = False

                    def _next_claim() -> sqlite3.Row | None:
                        nonlocal claim_buf, claim_idx, claim_exhausted
                        if claim_idx < len(claim_buf):
                            row = claim_buf[claim_idx]
                            claim_idx += 1
                            return row
                        if claim_exhausted:
                            return None
                        claim_buf = claim_cur.fetchmany(_FTS_STREAM_BATCH)
                        claim_idx = 0
                        if not claim_buf:
                            claim_exhausted = True
                            return None
                        row = claim_buf[claim_idx]
                        claim_idx += 1
                        return row

                    pending_claim = _next_claim()

                    while True:
                        lk_chunk = link_cur.fetchmany(_FTS_STREAM_BATCH)
                        if not lk_chunk:
                            break
                        for lk in lk_chunk:
                            link_key = str(lk["link_key"])
                            if lk["src_node_id"] is None:
                                raise KeyError(
                                    f"link {link_key!r} references missing source node {lk['source_id']!r}"
                                )
                            if lk["tgt_node_id"] is None:
                                raise KeyError(
                                    f"link {link_key!r} references missing target node {lk['target_id']!r}"
                                )
                            while pending_claim is not None and str(pending_claim["link_key"]) < link_key:
                                pending_claim = _next_claim()
                            link_claims: list[sqlite3.Row] = []
                            while pending_claim is not None and str(pending_claim["link_key"]) == link_key:
                                link_claims.append(pending_claim)
                                pending_claim = _next_claim()

                            src_nd = {
                                "registry_id": lk["src_registry_id"],
                                "has_registry_id": lk["src_has_registry_id"],
                                "label": lk["src_label"],
                            }
                            tgt_nd = {
                                "registry_id": lk["tgt_registry_id"],
                                "has_registry_id": lk["tgt_has_registry_id"],
                                "label": lk["tgt_label"],
                            }
                            pk = (str(lk["source_id"]), str(lk["predicate_family"]), str(lk["target_id"]))
                            rec, title_text, meta_text = _build_link_payload(
                                lk,
                                src_nd,
                                tgt_nd,
                                link_claims,
                                paper_years,
                                labels_by_id,
                                has_variants=pk in multi_variant_pairs,
                            )
                            assert_no_quote_fields(rec)
                            is_edge = lk["status"] == "edge"
                            rank_score = (
                                (1_000_000 if is_edge else 0)
                                + int(lk["paper_count"]) * 1000
                                + int(lk["claim_count"])
                            )
                            payload_json = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
                            docs_batch.append(
                                (
                                    doc_id,
                                    "link",
                                    str(lk["status"]),
                                    1 if lk["directed"] else 0,
                                    "",
                                    str(lk["status"]),
                                    rank_score,
                                    payload_json,
                                )
                            )
                            fts_batch.append((doc_id, title_text, meta_text))
                            if include_doc_keys:
                                keys_batch.append(("link", link_key, doc_id))
                                hashes_batch.append(
                                    (doc_id, _compute_fts_doc_hash(rank_score, payload_json, title_text, meta_text))
                                )
                            doc_id += 1
                            link_count += 1
                            if len(docs_batch) >= _FTS_STREAM_BATCH:
                                _flush_batches()
                finally:
                    claim_cur.close()
                    link_cur.close()
                _flush_batches()

                # Stream L2 cross-context bundles into FTS when bundle tables exist.
                bundle_count = 0
                src_tables = {
                    str(r[0])
                    for r in src_conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                    if r[0]
                }
                if {"node_clusters", "node_cluster_members", "link_bundles", "link_bundle_members"}.issubset(
                    src_tables
                ):
                    bundle_cur = src_conn.execute(
                        "SELECT * FROM link_bundles WHERE layer = 'L2' ORDER BY bundle_id ASC"
                    )
                    try:
                        while True:
                            b_chunk = bundle_cur.fetchmany(_FTS_STREAM_BATCH)
                            if not b_chunk:
                                break
                            built_docs = _bundle_ids_fetch_chunks(src_conn, b_chunk, paper_years, labels_by_id)
                            for bid, rank_score, subtype, directed_int, payload_json, title_text, meta_text in built_docs:
                                docs_batch.append(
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
                                fts_batch.append((doc_id, title_text, meta_text))
                                if include_doc_keys:
                                    keys_batch.append(("bundle", bid, doc_id))
                                    hashes_batch.append(
                                        (doc_id, _compute_fts_doc_hash(rank_score, payload_json, title_text, meta_text))
                                    )
                                doc_id += 1
                                bundle_count += 1
                                if len(docs_batch) >= _FTS_STREAM_BATCH:
                                    _flush_batches()
                    finally:
                        bundle_cur.close()
                    _flush_batches()

                out_conn.executescript(
                    """
                    CREATE INDEX idx_sdocs_type_rank ON search_docs(item_type, rank_score DESC, doc_id ASC);
                    CREATE INDEX idx_sdocs_status_rank ON search_docs(item_type, status, rank_score DESC, doc_id ASC);
                    CREATE INDEX idx_sdocs_dir_rank ON search_docs(item_type, directed, rank_score DESC, doc_id ASC);
                    CREATE INDEX idx_sdocs_nkind_rank ON search_docs(item_type, node_kind, rank_score DESC, doc_id ASC);
                    """
                )

                total_docs = node_count + link_count + bundle_count
                out_conn.execute(
                    "INSERT INTO fts_meta VALUES (?,?,?,?,?)",
                    (API_VERSION, build_commit, built_at, node_count, link_count),
                )
                if include_doc_keys:
                    out_conn.execute(
                        "INSERT INTO _fts_incremental_meta(keyed_version, doc_count) VALUES (?, ?)",
                        (1, total_docs),
                    )
                out_conn.commit()
            finally:
                out_conn.close()
        finally:
            src_conn.close()

        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, dst_fts)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()

    return {
        "fts_path": str(dst_fts),
        "build_commit": build_commit,
        "built_at": built_at,
        "node_count": node_count,
        "link_count": link_count,
    }


def validate_fts_db(
    fts_path: Path,
    expected_commit: str | None = None,
    *,
    timeout_seconds: float | None = None,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """Open `a4b_map_fts.sqlite` read-only and verify metadata and FTS5 table integrity."""
    conn = open_ro_immutable(fts_path)
    try:
        def _run() -> dict[str, Any]:
            rows = conn.execute("SELECT schema_version, build_commit, built_at, node_count, link_count FROM fts_meta").fetchall()
            if len(rows) != 1:
                raise ValueError(f"expected 1 row in fts_meta, got {len(rows)}")
            r = rows[0]
            if expected_commit is not None and str(r["build_commit"]) != expected_commit:
                raise ValueError("fts_meta.build_commit mismatch against a4b_map.sqlite")
            conn.execute("SELECT doc_id FROM search_docs LIMIT 1").fetchall()
            conn.execute("SELECT rowid FROM search_fts LIMIT 1").fetchall()
            return {
                "schema_version": str(r["schema_version"]),
                "build_commit": str(r["build_commit"]),
                "built_at": str(r["built_at"]),
                "node_count": int(r["node_count"]),
                "link_count": int(r["link_count"]),
            }

        if timeout_seconds is not None:
            return run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
        return _run()
    finally:
        conn.close()


def _kind_where_clause(kind: str) -> tuple[str, list[Any]]:
    if kind == "all":
        return "d.item_type IN ('node', 'link')", []
    if kind == "link":
        return "d.item_type = ?", ["link"]
    if kind in ("bundle", "bundle_multi"):
        return "1=0", []
    if kind == "edge":
        return "d.item_type = ? AND d.status = ?", ["link", "edge"]
    if kind == "claim":
        return "d.item_type = ? AND d.status = ?", ["link", "claim"]
    if kind == "undirected":
        return "d.item_type = ? AND d.directed = ?", ["link", 0]
    if kind == "node":
        return "d.item_type = ?", ["node"]
    if kind in _NODE_KIND_SET:
        return "d.item_type = ? AND d.node_kind = ?", ["node", kind]
    raise InvalidQueryError("invalid kind filter")


def _bundle_kind_where_clause(kind: str) -> tuple[str, list[Any]]:
    if kind in ("all", "link", "bundle"):
        return "d.item_type = ?", ["bundle"]
    if kind in ("edge", "bundle_multi"):
        return "d.item_type = ? AND d.subtype IN ('edge', 'bundle_multi')", ["bundle"]
    if kind == "claim":
        return "d.item_type = ? AND d.subtype = ?", ["bundle", "claim"]
    if kind == "undirected":
        return "d.item_type = ? AND d.directed = ?", ["bundle", 0]
    if kind == "node" or kind in _NODE_KIND_SET:
        return "1=0", []
    raise InvalidQueryError("invalid kind filter")


def query_fts_search(
    fts_db_path: Path,
    *,
    q: str,
    kind: str,
    page: int,
    view: str = "strict",
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """Execute read-only FTS5 search with bounded page size and progress-handler timeout."""
    clean_q = validate_query_text(q)
    clean_kind = validate_search_kind(kind)
    clean_view = validate_search_view(view)
    clean_page = validate_page(page, max_page=MAX_SEARCH_PAGE)
    offset = (clean_page - 1) * PAGE_SIZE
    where_sql, kind_params = (
        _bundle_kind_where_clause(clean_kind) if clean_view == "bundle" else _kind_where_clause(clean_kind)
    )
    fts_expr = quote_fts5_query(clean_q)
    max_counted = MAX_SEARCH_PAGE * PAGE_SIZE + 1

    conn = open_ro_immutable(fts_db_path)
    try:
        def _run() -> tuple[list[sqlite3.Row], int]:
            if fts_expr:
                sql = (
                    "SELECT d.item_type, d.payload_json "
                    "FROM search_fts f "
                    "CROSS JOIN search_docs d ON d.doc_id = f.rowid "
                    f"WHERE search_fts MATCH ? AND {where_sql} "
                    "ORDER BY bm25(search_fts, 4.0, 1.0), d.rank_score DESC, d.doc_id ASC "
                    "LIMIT ? OFFSET ?"
                )
                rows = conn.execute(sql, [fts_expr, *kind_params, PAGE_SIZE, offset]).fetchall()
                cnt_sql = (
                    "SELECT COUNT(*) FROM ("
                    "SELECT 1 FROM search_fts f "
                    "CROSS JOIN search_docs d ON d.doc_id = f.rowid "
                    f"WHERE search_fts MATCH ? AND {where_sql} "
                    "LIMIT ?"
                    ")"
                )
                total = int(conn.execute(cnt_sql, [fts_expr, *kind_params, max_counted]).fetchone()[0])
                return rows, total

            if clean_view == "bundle":
                sql = (
                    "SELECT d.item_type, d.payload_json "
                    "FROM search_docs d "
                    f"WHERE {where_sql} "
                    "ORDER BY d.rank_score DESC, d.doc_id ASC "
                    "LIMIT ? OFFSET ?"
                )
            else:
                sql = (
                    "SELECT d.item_type, d.payload_json "
                    "FROM search_docs d "
                    f"WHERE {where_sql} "
                    "ORDER BY CASE WHEN d.item_type = 'link' THEN 0 ELSE 1 END, d.rank_score DESC, d.doc_id ASC "
                    "LIMIT ? OFFSET ?"
                )
            rows = conn.execute(sql, [*kind_params, PAGE_SIZE, offset]).fetchall()
            cnt_sql = f"SELECT COUNT(*) FROM (SELECT 1 FROM search_docs d WHERE {where_sql} LIMIT ?)"
            total = int(conn.execute(cnt_sql, [*kind_params, max_counted]).fetchone()[0])
            return rows, total

        rows, total_raw = run_with_progress_timeout(
            conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps
        )
    finally:
        conn.close()

    total_capped = total_raw >= max_counted
    reported_total = (MAX_SEARCH_PAGE * PAGE_SIZE) if total_capped else total_raw

    results: list[dict[str, Any]] = []
    links: list[dict[str, Any]] = []
    nodes: list[dict[str, Any]] = []
    for row in rows:
        item = json.loads(row["payload_json"])
        item_type = str(row["item_type"])
        results.append({"item_type": item_type, **item})
        if item_type in ("link", "bundle"):
            links.append(item)
        else:
            nodes.append(item)

    payload: dict[str, Any] = {
        "api_version": API_VERSION,
        "query": clean_q,
        "kind": clean_kind,
        "page": clean_page,
        "page_size": PAGE_SIZE,
        "total": reported_total,
        "total_capped": total_capped,
        "has_more": (offset + len(results)) < total_raw and clean_page < MAX_SEARCH_PAGE,
        "results": results,
        "links": links,
        "nodes": nodes,
    }
    if clean_view == "bundle":
        payload["view"] = "bundle"
    assert_no_quote_fields(payload)
    return payload


def _strip_layer_prefix(cluster_id: str, layer: str) -> str:
    prefix = f"{layer}:"
    return cluster_id[len(prefix) :] if cluster_id.startswith(prefix) else cluster_id


def _query_concept_groups_for_nodes(conn: sqlite3.Connection, strict_node_ids: list[str]) -> list[dict[str, Any]]:
    if not strict_node_ids:
        return []
    ph = ",".join("?" for _ in strict_node_ids)
    cg_ids = [
        str(r[0])
        for r in conn.execute(
            f"SELECT DISTINCT m.cluster_id FROM node_cluster_members m "
            f"CROSS JOIN node_clusters c ON c.cluster_id = m.cluster_id "
            f"WHERE c.layer = 'concept_group' AND m.node_id IN ({ph}) ORDER BY m.cluster_id",
            strict_node_ids,
        ).fetchall()
    ]
    if not cg_ids:
        return []
    cg_ph = ",".join("?" for _ in cg_ids)
    clusters = {
        str(r["cluster_id"]): r
        for r in conn.execute(
            f"SELECT * FROM node_clusters WHERE cluster_id IN ({cg_ph})",
            cg_ids,
        ).fetchall()
    }
    mem_rows = conn.execute(
        f"SELECT m.cluster_id, m.node_id, m.member_role, n.label, n.kind, n.paper_count, n.claim_count "
        f"FROM node_cluster_members m LEFT JOIN nodes n ON n.node_id = m.node_id "
        f"WHERE m.cluster_id IN ({cg_ph}) ORDER BY m.cluster_id, m.member_role, m.node_id",
        cg_ids,
    ).fetchall()
    by_cg: dict[str, list[dict[str, Any]]] = {}
    for mr in mem_rows:
        by_cg.setdefault(str(mr["cluster_id"]), []).append(
            {
                "node_id": str(mr["node_id"]),
                "member_role": str(mr["member_role"]),
                "label": str(mr["label"] or mr["node_id"]),
                "kind": str(mr["kind"] or mr["member_role"]),
                "n_papers": int(mr["paper_count"] or 0),
                "n_claims": int(mr["claim_count"] or 0),
            }
        )
    out: list[dict[str, Any]] = []
    for cgid in cg_ids:
        cl = clusters.get(cgid)
        if cl is None:
            continue
        out.append(
            {
                "group_id": cgid,
                "canonical_label": str(cl["canonical_label"]),
                "members": by_cg.get(cgid, []),
            }
        )
    return out


def query_node_links(
    map_db_path: Path,
    *,
    node: str,
    page: int,
    view: str = "strict",
    orthologs: str | bool | None = False,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """Query links touching `node` from `a4b_map.sqlite` in immutable read-only mode (`strict`, `gene`, or `bundle`)."""
    clean_node = validate_node_id(node)
    clean_view = validate_link_view(view)
    include_orthologs = validate_orthologs_flag(orthologs)
    clean_page = validate_page(page, max_page=MAX_LINKS_PAGE)
    offset = (clean_page - 1) * PAGE_SIZE

    conn = open_ro_immutable(map_db_path)
    try:
        if clean_view in ("gene", "bundle"):
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if r[0]
            }
            if {"node_clusters", "node_cluster_members", "link_bundles", "link_bundle_members"}.issubset(tables):
                sql_layer = "L1" if clean_view == "gene" else ("L2_ortholog" if include_orthologs else "L2")
                return _query_bundled_node_links(
                    conn,
                    clean_node=clean_node,
                    clean_view=clean_view,
                    include_orthologs=include_orthologs,
                    sql_layer=sql_layer,
                    clean_page=clean_page,
                    offset=offset,
                    timeout_seconds=timeout_seconds,
                    progress_steps=progress_steps,
                )

        def _run() -> tuple[
            list[sqlite3.Row],
            list[sqlite3.Row],
            int,
            dict[str, sqlite3.Row],
            dict[str, list[sqlite3.Row]],
            dict[str, int | None],
            set[tuple[str, str, str]],
        ]:
            if is_full_node_id(clean_node):
                matched_nodes = conn.execute(
                    "SELECT * FROM nodes WHERE node_id = ? ORDER BY node_id",
                    (clean_node,),
                ).fetchall()
            else:
                matched_nodes = conn.execute(
                    "SELECT * FROM nodes WHERE node_id = ? OR registry_id = ? ORDER BY node_id",
                    (clean_node, clean_node),
                ).fetchall()
            if not matched_nodes:
                return [], [], 0, {}, {}, {}, set()

            node_ids = [str(r["node_id"]) for r in matched_nodes]
            placeholders = ",".join("?" for _ in node_ids)
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM links WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders})",
                    [*node_ids, *node_ids],
                ).fetchone()[0]
            )
            link_rows = conn.execute(
                f"SELECT * FROM links "
                f"WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders}) "
                f"ORDER BY CASE WHEN status = 'edge' THEN 0 ELSE 1 END, paper_count DESC, claim_count DESC, link_id ASC "
                f"LIMIT ? OFFSET ?",
                [*node_ids, *node_ids, PAGE_SIZE, offset],
            ).fetchall()
            if not link_rows:
                return matched_nodes, [], total, {}, {}, {}, set()

            variant_pairs: set[tuple[str, str, str]] = set()
            for vr in conn.execute(
                f"SELECT source_id, predicate_family, target_id "
                f"FROM links WHERE source_id IN ({placeholders}) OR target_id IN ({placeholders}) "
                f"GROUP BY source_id, predicate_family, target_id HAVING COUNT(*) > 1",
                [*node_ids, *node_ids],
            ).fetchall():
                variant_pairs.add((str(vr["source_id"]), str(vr["predicate_family"]), str(vr["target_id"])))

            end_ids = sorted({str(lk["source_id"]) for lk in link_rows} | {str(lk["target_id"]) for lk in link_rows})
            end_ph = ",".join("?" for _ in end_ids)
            end_nodes = conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({end_ph})", end_ids).fetchall()
            nodes_by_id = {str(r["node_id"]): r for r in end_nodes}

            link_keys = [str(lk["link_key"]) for lk in link_rows]
            lk_ph = ",".join("?" for _ in link_keys)
            c_rows = conn.execute(
                f"SELECT claim_id, paper_id, link_key, predicate_label, direction, direction_label, significance_label, dataset_ids_json "
                f"FROM claims WHERE link_key IN ({lk_ph}) ORDER BY claim_id",
                link_keys,
            ).fetchall()
            claims_by_link: dict[str, list[sqlite3.Row]] = {}
            pids: set[str] = set()
            for cl in c_rows:
                claims_by_link.setdefault(str(cl["link_key"]), []).append(cl)
                pids.add(str(cl["paper_id"]))
            for lk in link_rows:
                for pid in json.loads(lk["supporting_papers"]):
                    pids.add(str(pid))

            paper_years: dict[str, int | None] = {}
            if pids:
                pid_list = sorted(pids)
                p_ph = ",".join("?" for _ in pid_list)
                for pr in conn.execute(f"SELECT paper_id, year FROM papers WHERE paper_id IN ({p_ph})", pid_list).fetchall():
                    paper_years[str(pr["paper_id"])] = pr["year"]

            return matched_nodes, link_rows, total, nodes_by_id, claims_by_link, paper_years, variant_pairs

        matched_nodes, link_rows, total, nodes_by_id, claims_by_link, paper_years, variant_pairs = run_with_progress_timeout(
            conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps
        )
    finally:
        conn.close()

    labels_by_id: dict[str, str] = {}
    for nd in nodes_by_id.values():
        lbl = str(nd["label"] or "")
        labels_by_id[str(nd["node_id"])] = lbl
        if nd["registry_id"]:
            labels_by_id[str(nd["registry_id"])] = lbl

    links_out: list[dict[str, Any]] = []
    for lk in link_rows:
        pk = (str(lk["source_id"]), str(lk["predicate_family"]), str(lk["target_id"]))
        rec, _, _ = _build_link_payload(
            lk,
            nodes_by_id[str(lk["source_id"])],
            nodes_by_id[str(lk["target_id"])],
            claims_by_link.get(str(lk["link_key"]), []),
            paper_years,
            labels_by_id,
            has_variants=pk in variant_pairs,
        )
        links_out.append(rec)

    nodes_out = [
        {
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
        for nd in matched_nodes
    ]

    payload = {
        "api_version": API_VERSION,
        "node": clean_node,
        "page": clean_page,
        "page_size": PAGE_SIZE,
        "total": total,
        "has_more": (offset + len(links_out)) < total and clean_page < MAX_LINKS_PAGE,
        "nodes": nodes_out,
        "links": links_out,
    }
    assert_no_quote_fields(payload)
    return payload


def _query_bundled_node_links(
    conn: sqlite3.Connection,
    *,
    clean_node: str,
    clean_view: str,
    include_orthologs: bool,
    sql_layer: str,
    clean_page: int,
    offset: int,
    timeout_seconds: float,
    progress_steps: int,
) -> dict[str, Any]:
    """Query `L1` (`gene`), `L2` (`bundle`), or `L2_ortholog` bundles and member strict links."""
    def _serialize_node_rows(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        return [
            {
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
            for nd in rows
        ]

    def _run() -> dict[str, Any]:
        if is_full_node_id(clean_node):
            matched_nodes = conn.execute(
                "SELECT * FROM nodes WHERE node_id = ? ORDER BY node_id",
                (clean_node,),
            ).fetchall()
        else:
            matched_nodes = conn.execute(
                "SELECT * FROM nodes WHERE node_id = ? OR registry_id = ? ORDER BY node_id",
                (clean_node, clean_node),
            ).fetchall()

        strict_node_ids = [str(r["node_id"]) for r in matched_nodes]
        cluster_ids_set: set[str] = set()
        if strict_node_ids:
            n_ph = ",".join("?" for _ in strict_node_ids)
            for row in conn.execute(
                f"SELECT DISTINCT m.cluster_id FROM node_cluster_members m "
                f"CROSS JOIN node_clusters c ON c.cluster_id = m.cluster_id "
                f"WHERE c.layer = ? AND m.node_id IN ({n_ph})",
                [sql_layer, *strict_node_ids],
            ).fetchall():
                cluster_ids_set.add(str(row[0]))

        for row in conn.execute(
            "SELECT cluster_id FROM node_clusters WHERE cluster_id = ? AND layer = ? "
            "UNION "
            "SELECT cluster_id FROM node_clusters WHERE layer = ? AND registry_id = ?",
            (f"{sql_layer}:{clean_node}", sql_layer, sql_layer, clean_node),
        ).fetchall():
            cluster_ids_set.add(str(row[0]))

        if not cluster_ids_set:
            return {
                "nodes_out": _serialize_node_rows(matched_nodes),
                "links_out": [],
                "total": 0,
                "concept_groups": _query_concept_groups_for_nodes(conn, strict_node_ids),
            }

        cluster_ids = sorted(cluster_ids_set)
        c_ph = ",".join("?" for _ in cluster_ids)
        cluster_rows = conn.execute(
            f"SELECT * FROM node_clusters WHERE cluster_id IN ({c_ph}) ORDER BY cluster_id",
            cluster_ids,
        ).fetchall()

        if not matched_nodes:
            # Populate strict member nodes when queried by unified gene:ENSG... ID
            mem_strict_ids = [
                str(r[0])
                for r in conn.execute(
                    f"SELECT DISTINCT node_id FROM node_cluster_members WHERE cluster_id IN ({c_ph}) ORDER BY node_id",
                    cluster_ids,
                ).fetchall()
            ]
            if mem_strict_ids:
                ms_ph = ",".join("?" for _ in mem_strict_ids)
                matched_nodes = conn.execute(
                    f"SELECT * FROM nodes WHERE node_id IN ({ms_ph}) ORDER BY node_id",
                    mem_strict_ids,
                ).fetchall()
                strict_node_ids = [str(r["node_id"]) for r in matched_nodes]

        bundle_id_union = (
            f"SELECT bundle_id FROM link_bundles WHERE layer = ? AND source_cluster_id IN ({c_ph}) "
            f"UNION "
            f"SELECT bundle_id FROM link_bundles WHERE layer = ? AND target_cluster_id IN ({c_ph})"
        )
        union_params = [sql_layer, *cluster_ids, sql_layer, *cluster_ids]
        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM ({bundle_id_union})",
                union_params,
            ).fetchone()[0]
        )
        bundle_rows = conn.execute(
            f"SELECT * FROM link_bundles WHERE bundle_id IN ({bundle_id_union}) "
            f"ORDER BY CASE WHEN json_extract(context_diff_json, '$.has_strict_edge') = 1 THEN 0 ELSE 1 END, "
            f"paper_count DESC, claim_count DESC, bundle_id ASC LIMIT ? OFFSET ?",
            [*union_params, PAGE_SIZE, offset],
        ).fetchall()

        if not bundle_rows:
            return {
                "nodes_out": _serialize_node_rows(matched_nodes),
                "links_out": [],
                "total": total,
                "concept_groups": _query_concept_groups_for_nodes(conn, strict_node_ids),
            }

        end_cids = sorted(
            {str(b["source_cluster_id"]) for b in bundle_rows}
            | {str(b["target_cluster_id"]) for b in bundle_rows}
        )
        ec_ph = ",".join("?" for _ in end_cids)
        end_clusters = {
            str(r["cluster_id"]): r
            for r in conn.execute(f"SELECT * FROM node_clusters WHERE cluster_id IN ({ec_ph})", end_cids).fetchall()
        }
        node_to_clusters: dict[str, set[str]] = {}
        for cm_r in conn.execute(
            f"SELECT cluster_id, node_id FROM node_cluster_members WHERE cluster_id IN ({ec_ph})",
            end_cids,
        ).fetchall():
            node_to_clusters.setdefault(str(cm_r["node_id"]), set()).add(str(cm_r["cluster_id"]))

        max_members_per_bundle = 10
        max_diff_rows = 12
        bundle_ids = [str(b["bundle_id"]) for b in bundle_rows]
        b_ph = ",".join("?" for _ in bundle_ids)
        bm_rows = conn.execute(
            f"SELECT sub.* FROM ("
            f"  SELECT bm.bundle_id, l.*, "
            f"         ROW_NUMBER() OVER ("
            f"           PARTITION BY bm.bundle_id "
            f"           ORDER BY CASE WHEN l.status = 'edge' THEN 0 ELSE 1 END, "
            f"                    l.paper_count DESC, l.claim_count DESC, l.link_key ASC"
            f"         ) AS rn "
            f"  FROM link_bundle_members bm "
            f"  JOIN links l ON l.link_key = bm.link_key "
            f"  WHERE bm.bundle_id IN ({b_ph})"
            f") sub WHERE sub.rn <= ? ORDER BY sub.bundle_id ASC, sub.rn ASC",
            [*bundle_ids, max_members_per_bundle],
        ).fetchall()
        member_links_by_bundle: dict[str, list[sqlite3.Row]] = {}
        all_link_keys: set[str] = set()
        strict_end_ids: set[str] = set()
        pids: set[str] = set()
        for mr in bm_rows:
            bid = str(mr["bundle_id"])
            member_links_by_bundle.setdefault(bid, []).append(mr)
            all_link_keys.add(str(mr["link_key"]))
            strict_end_ids.add(str(mr["source_id"]))
            strict_end_ids.add(str(mr["target_id"]))
            for pid in json.loads(mr["supporting_papers"]):
                pids.add(str(pid))

        nodes_by_id: dict[str, sqlite3.Row] = {}
        if strict_end_ids:
            se_list = sorted(strict_end_ids)
            se_ph = ",".join("?" for _ in se_list)
            for nr in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({se_ph})", se_list).fetchall():
                nodes_by_id[str(nr["node_id"])] = nr

        claims_by_link: dict[str, list[sqlite3.Row]] = {}
        if all_link_keys:
            lk_list = sorted(all_link_keys)
            lk_ph = ",".join("?" for _ in lk_list)
            for cl in conn.execute(
                f"SELECT claim_id, paper_id, link_key, predicate_label, direction, direction_label, significance_label, dataset_ids_json "
                f"FROM claims WHERE link_key IN ({lk_ph}) ORDER BY claim_id",
                lk_list,
            ).fetchall():
                claims_by_link.setdefault(str(cl["link_key"]), []).append(cl)
                pids.add(str(cl["paper_id"]))

        paper_years: dict[str, int | None] = {}
        if pids:
            pid_list = sorted(pids)
            p_ph = ",".join("?" for _ in pid_list)
            for pr in conn.execute(f"SELECT paper_id, year FROM papers WHERE paper_id IN ({p_ph})", pid_list).fetchall():
                paper_years[str(pr["paper_id"])] = pr["year"]

        labels_by_id: dict[str, str] = {}
        for nd in nodes_by_id.values():
            lbl = str(nd["label"] or "")
            labels_by_id[str(nd["node_id"])] = lbl
            if nd["registry_id"]:
                labels_by_id[str(nd["registry_id"])] = lbl

        links_out: list[dict[str, Any]] = []
        for br in bundle_rows:
            bid = str(br["bundle_id"])
            diff_doc = json.loads(br["context_diff_json"]) if br["context_diff_json"] else {}
            src_cl = end_clusters.get(str(br["source_cluster_id"]))
            tgt_cl = end_clusters.get(str(br["target_cluster_id"]))
            src_nid = _strip_layer_prefix(str(br["source_cluster_id"]), sql_layer)
            tgt_nid = _strip_layer_prefix(str(br["target_cluster_id"]), sql_layer)
            src_lbl = str(src_cl["canonical_label"]) if src_cl is not None else src_nid
            tgt_lbl = str(tgt_cl["canonical_label"]) if tgt_cl is not None else tgt_nid
            src_reg = str(src_cl["registry_id"] or "") if (src_cl is not None and src_cl["registry_id"]) else ""
            tgt_reg = str(tgt_cl["registry_id"] or "") if (tgt_cl is not None and tgt_cl["registry_id"]) else ""

            m_rows = member_links_by_bundle.get(bid, [])
            strict_link_count = int(br["strict_link_count"])
            member_payloads: list[dict[str, Any]] = []
            all_pids: list[str] = []
            seen_pids: set[str] = set()
            for ml in m_rows:
                ml_rec, _, _ = _build_link_payload(
                    ml,
                    nodes_by_id[str(ml["source_id"])],
                    nodes_by_id[str(ml["target_id"])],
                    claims_by_link.get(str(ml["link_key"]), []),
                    paper_years,
                    labels_by_id,
                    has_variants=strict_link_count > 1,
                )
                ml_rec["link_key"] = str(ml["link_key"])
                member_payloads.append(ml_rec)
                for pid in json.loads(ml["supporting_papers"]):
                    ps = str(pid)
                    if ps not in seen_pids:
                        seen_pids.add(ps)
                        all_pids.append(ps)

            dirs = list(diff_doc.get("directions") or [])
            agree = bool(diff_doc.get("directions_agree", len(dirs) <= 1))
            d0 = str(dirs[0]) if agree and dirs else ""
            has_strict_edge = bool(diff_doc.get("has_strict_edge", False))
            strict_edge_papers = int(diff_doc.get("strict_edge_papers") or 0)
            is_unbundled_edge = has_strict_edge and strict_link_count == 1
            rep_ctx = member_payloads[0]["ctx"] if member_payloads else "context: general"
            rep_rule = member_payloads[0]["rule"] if member_payloads else _INDEPENDENCE_RULE_LABELS["different_paper_ids"]
            rep_pred = member_payloads[0]["p"] if member_payloads else str(br["predicate_family"]).replace("_", " ")
            rep_papers = member_payloads[0]["papers"] if member_payloads else []
            rows_all = diff_doc.get("rows") or []

            src_cid = str(br["source_cluster_id"])
            tgt_cid = str(br["target_cluster_id"])
            src_bundle_mods: set[str] = set()
            tgt_bundle_mods: set[str] = set()
            for ml in m_rows:
                for end_id in (str(ml["source_id"]), str(ml["target_id"])):
                    end_mod = _node_modality_raw(end_id)
                    if not end_mod:
                        continue
                    end_clusters_set = node_to_clusters.get(end_id, ())
                    if src_cid in end_clusters_set:
                        src_bundle_mods.add(end_mod)
                    if tgt_cid in end_clusters_set:
                        tgt_bundle_mods.add(end_mod)
            src_mod = _bundle_modality_suffix(src_bundle_mods)
            tgt_mod = _bundle_modality_suffix(tgt_bundle_mods)

            rec: dict[str, Any] = {
                "source_id": src_nid,
                "s": src_lbl,
                "sk": src_reg,
                **({"sm": src_mod} if src_mod else {}),
                "t": tgt_lbl,
                "tk": tgt_reg,
                **({"tm": tgt_mod} if tgt_mod else {}),
                "p": rep_pred,
                "dir": bool(br["directed"]),
                "st": "edge" if is_unbundled_edge else "claim",
                "u": 0 if br["directed"] else 1,
                "da": agree,
                "d": d0,
                "np": int(br["paper_count"]),
                "nc": int(br["claim_count"]),
                "ctx": rep_ctx,
                "var": "",
                "rule": rep_rule,
                "papers": rep_papers,
                "more_p": max(0, int(br["paper_count"]) - len(rep_papers)),
                "bundle": {
                    "bundle_id": bid,
                    "layer": sql_layer,
                    "status": str(diff_doc.get("bundle_status") or ("gene_unified_same_ctx" if sql_layer == "L1" else "related_across_contexts")),
                    "has_strict_edge": has_strict_edge,
                    "strict_edge_papers": strict_edge_papers,
                    "strict_link_count": strict_link_count,
                    "member_links_total": strict_link_count,
                    "member_links_truncated": strict_link_count > len(member_payloads),
                    "context_agreement": str(br["context_agreement"]),
                    "cross_modality_consistent": bool(diff_doc.get("cross_modality_consistent", False)),
                    "modality_discordant": bool(br["modality_discordant"]),
                    "form_discordant": bool(diff_doc.get("form_discordant", False)),
                    "modality_breakdown": diff_doc.get("modality_breakdown") or {},
                    "gene_modalities": diff_doc.get("gene_modalities") or [],
                    "species": diff_doc.get("species") or [],
                    "context_diff": {
                        "shared": diff_doc.get("shared") or {},
                        "differing_fields": diff_doc.get("differing_fields") or [],
                        "rows": rows_all[:max_diff_rows],
                        "rows_total": len(rows_all),
                    },
                    "member_links": member_payloads,
                },
            }
            if len(all_pids) > MAP_SEARCH_PAPERS_PER_LINK:
                rec["pids"] = all_pids[:25]
            links_out.append(rec)

        nodes_out = _serialize_node_rows(matched_nodes)
        all_cg_node_ids = sorted(set(strict_node_ids) | set(nodes_by_id.keys()))
        return {
            "nodes_out": nodes_out,
            "links_out": links_out,
            "total": total,
            "concept_groups": _query_concept_groups_for_nodes(conn, all_cg_node_ids),
        }

    try:
        res = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
    finally:
        conn.close()

    nodes_out = res["nodes_out"]
    links_out = res["links_out"]

    payload = {
        "api_version": API_VERSION,
        "node": clean_node,
        "view": clean_view,
        "orthologs": include_orthologs,
        "page": clean_page,
        "page_size": PAGE_SIZE,
        "total": res["total"],
        "has_more": (offset + len(links_out)) < res["total"] and clean_page < MAX_LINKS_PAGE,
        "nodes": nodes_out,
        "links": links_out,
        "concept_groups": res["concept_groups"],
    }
    assert_no_quote_fields(payload)
    return payload


def query_bundle_members(
    db_path: Path,
    *,
    bundle_id: str,
    page: int | str = 1,
    timeout_seconds: float | None = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """Return paginated full strict L0 member links for any bundle ID (no 10-member cap)."""
    clean_bid = validate_bundle_id(bundle_id)
    clean_page = validate_page(page, max_page=MAX_LINKS_PAGE)
    offset = (clean_page - 1) * PAGE_SIZE

    from a4b.map_postprocess import (
        _extract_end_form,
        _format_comparison_compact,
        _format_conditions_compact,
        _format_form_compact,
        _parse_link_key_parts,
    )

    conn = open_ro_immutable(db_path)
    try:
        def _run() -> dict[str, Any]:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if r[0]
            }
            if not {"link_bundles", "link_bundle_members", "node_clusters"}.issubset(tables):
                raise KeyError(f"bundle not found: {clean_bid}")

            br = conn.execute(
                "SELECT * FROM link_bundles WHERE bundle_id = ? LIMIT 1",
                (clean_bid,),
            ).fetchone()
            if br is None:
                raise KeyError(f"bundle not found: {clean_bid}")

            layer = str(br["layer"])
            src_cid = str(br["source_cluster_id"])
            tgt_cid = str(br["target_cluster_id"])
            end_cids = sorted({src_cid, tgt_cid})
            ec_ph = ",".join("?" for _ in end_cids)
            end_clusters = {
                str(r["cluster_id"]): r
                for r in conn.execute(f"SELECT * FROM node_clusters WHERE cluster_id IN ({ec_ph})", end_cids).fetchall()
            }
            node_to_clusters: dict[str, set[str]] = {}
            if "node_cluster_members" in tables:
                for cm_r in conn.execute(
                    f"SELECT cluster_id, node_id FROM node_cluster_members WHERE cluster_id IN ({ec_ph})",
                    end_cids,
                ).fetchall():
                    node_to_clusters.setdefault(str(cm_r["node_id"]), set()).add(str(cm_r["cluster_id"]))

            total = int(
                conn.execute(
                    "SELECT COUNT(*) FROM link_bundle_members bm "
                    "JOIN links l ON l.link_key = bm.link_key "
                    "WHERE bm.bundle_id = ?",
                    (clean_bid,),
                ).fetchone()[0]
            )
            member_rows = conn.execute(
                "SELECT l.* FROM link_bundle_members bm "
                "JOIN links l ON l.link_key = bm.link_key "
                "WHERE bm.bundle_id = ? "
                "ORDER BY CASE WHEN l.status = 'edge' THEN 0 ELSE 1 END, "
                "l.paper_count DESC, l.claim_count DESC, l.link_key ASC "
                "LIMIT ? OFFSET ?",
                (clean_bid, PAGE_SIZE, offset),
            ).fetchall()

            nodes_by_id: dict[str, sqlite3.Row] = {}
            claims_by_link: dict[str, list[sqlite3.Row]] = {}
            pids: set[str] = set()
            if member_rows:
                end_ids = sorted(
                    {str(ml["source_id"]) for ml in member_rows}
                    | {str(ml["target_id"]) for ml in member_rows}
                )
                for i in range(0, len(end_ids), 500):
                    chunk = end_ids[i : i + 500]
                    ph = ",".join("?" for _ in chunk)
                    for nr in conn.execute(f"SELECT * FROM nodes WHERE node_id IN ({ph})", chunk).fetchall():
                        nodes_by_id[str(nr["node_id"])] = nr

                link_keys = [str(ml["link_key"]) for ml in member_rows]
                for i in range(0, len(link_keys), 500):
                    chunk = link_keys[i : i + 500]
                    ph = ",".join("?" for _ in chunk)
                    for cl in conn.execute(
                        "SELECT claim_id, paper_id, claim_type, predicate, predicate_label, "
                        "direction, direction_label, significance, significance_label, "
                        "link_key, dataset_ids_json, verification_status, verification_status_label "
                        f"FROM claims WHERE link_key IN ({ph}) ORDER BY claim_id ASC",
                        chunk,
                    ).fetchall():
                        claims_by_link.setdefault(str(cl["link_key"]), []).append(cl)
                        pids.add(str(cl["paper_id"]))

                for ml in member_rows:
                    for pid in json.loads(ml["supporting_papers"]):
                        pids.add(str(pid))

            paper_years: dict[str, int | None] = {}
            pid_list = sorted(pids)
            for i in range(0, len(pid_list), 500):
                chunk = pid_list[i : i + 500]
                ph = ",".join("?" for _ in chunk)
                for pr in conn.execute(f"SELECT paper_id, year FROM papers WHERE paper_id IN ({ph})", chunk).fetchall():
                    paper_years[str(pr["paper_id"])] = pr["year"]

            labels_by_id = _NodeLabelLookup(conn)
            src_bundle_mods: set[str] = set()
            tgt_bundle_mods: set[str] = set()
            members_out: list[dict[str, Any]] = []
            for ml in member_rows:
                lk_key = str(ml["link_key"])
                src_id = str(ml["source_id"])
                tgt_id = str(ml["target_id"])
                ml_claims = claims_by_link.get(lk_key, [])
                directed = bool(ml["directed"])
                rec, _, _ = _build_link_payload(
                    ml,
                    nodes_by_id[src_id],
                    nodes_by_id[tgt_id],
                    ml_claims,
                    paper_years,
                    labels_by_id,
                    has_variants=total > 1,
                )
                _, end_objs, _, comp, conds = _parse_link_key_parts(lk_key)
                src_form = _format_form_compact(_extract_end_form(end_objs[0]))
                tgt_form = _format_form_compact(_extract_end_form(end_objs[1]))
                ctx_obj = json.loads(ml["context_json"]) if ml["context_json"] else {}
                dirs_list = json.loads(ml["directions_json"])
                supporting_pids = [str(x) for x in json.loads(ml["supporting_papers"])]
                rule_key = str(ml["independence_rule"] or "")
                src_mod_raw = _node_modality_raw(src_id)
                tgt_mod_raw = _node_modality_raw(tgt_id)

                for end_id, end_mod in ((src_id, src_mod_raw), (tgt_id, tgt_mod_raw)):
                    if not end_mod:
                        continue
                    ecs = node_to_clusters.get(end_id, ())
                    if src_cid in ecs:
                        src_bundle_mods.add(end_mod)
                    if tgt_cid in ecs:
                        tgt_bundle_mods.add(end_mod)

                claims_by_pid: dict[str, list[sqlite3.Row]] = {}
                for cl in ml_claims:
                    claims_by_pid.setdefault(str(cl["paper_id"]), []).append(cl)
                papers_detail: list[dict[str, Any]] = []
                all_datasets_set: set[str] = set()
                for pid in supporting_pids:
                    p_claims_rows = claims_by_pid.get(pid, [])
                    p_ds: list[str] = []
                    seen_p_ds: set[str] = set()
                    cl_detail: list[dict[str, Any]] = []
                    for cl in p_claims_rows:
                        ds_vals = json.loads(cl["dataset_ids_json"]) if cl["dataset_ids_json"] else []
                        for ds in ds_vals:
                            ds_s = str(ds)
                            all_datasets_set.add(ds_s)
                            if ds_s not in seen_p_ds:
                                seen_p_ds.add(ds_s)
                                p_ds.append(ds_s)
                        cl_detail.append(
                            {
                                "claim_id": str(cl["claim_id"]),
                                "claim_type": str(cl["claim_type"]),
                                "predicate": str(cl["predicate"]),
                                "predicate_label": str(cl["predicate_label"] or ""),
                                "direction": str(cl["direction"]),
                                "direction_label": _claim_direction_text(
                                    cl["direction"], cl["direction_label"], directed=directed
                                ),
                                "significance": str(cl["significance"] or ""),
                                "significance_label": str(cl["significance_label"] or ""),
                                "verification_status": str(cl["verification_status"] or ""),
                                "verification_status_label": str(cl["verification_status_label"] or ""),
                                "dataset_ids": [str(x) for x in ds_vals],
                            }
                        )
                    papers_detail.append(
                        {
                            "paper_id": pid,
                            "year": paper_years.get(pid),
                            "dataset_ids": p_ds,
                            "claims": cl_detail,
                        }
                    )

                rec["link_key"] = lk_key
                rec["target_id"] = tgt_id
                rec["src_modality"] = src_mod_raw or ""
                rec["tgt_modality"] = tgt_mod_raw or ""
                rec["predicate_family"] = str(ml["predicate_family"])
                rec["predicate_family_label"] = str(ml["predicate_family_label"] or "")
                rec["form"] = {"source": src_form, "target": tgt_form}
                rec["comparison"] = comp
                rec["comparison_summary"] = _format_comparison_compact(comp)
                rec["conditions"] = conds
                rec["conditions_summary"] = _format_conditions_compact(conds)
                rec["context"] = ctx_obj if isinstance(ctx_obj, dict) else {}
                rec["context_summary"] = rec["ctx"]
                rec["independence_rule"] = rule_key
                rec["directions"] = dirs_list
                rec["direction_consensus"] = str(ml["direction_consensus"])
                rec["directions_agree"] = bool(ml["directions_agree"])
                rec["supporting_papers"] = supporting_pids
                rec["datasets"] = sorted(all_datasets_set)
                rec["papers_detail"] = papers_detail
                members_out.append(rec)

            diff_doc = json.loads(br["context_diff_json"]) if br["context_diff_json"] else {}
            src_cl = end_clusters.get(src_cid)
            tgt_cl = end_clusters.get(tgt_cid)
            src_nid = _strip_layer_prefix(src_cid, layer)
            tgt_nid = _strip_layer_prefix(tgt_cid, layer)
            bundle_summary = {
                "bundle_id": clean_bid,
                "layer": layer,
                "source_cluster_id": src_cid,
                "target_cluster_id": tgt_cid,
                "src": str(src_cl["canonical_label"]) if src_cl is not None else src_nid,
                "tgt": str(tgt_cl["canonical_label"]) if tgt_cl is not None else tgt_nid,
                "src_mod": _bundle_modality_suffix(src_bundle_mods),
                "tgt_mod": _bundle_modality_suffix(tgt_bundle_mods),
                "predicate_family": str(br["predicate_family"]),
                "directed": bool(br["directed"]),
                "n_papers": int(br["paper_count"]),
                "n_claims": int(br["claim_count"]),
                "strict_link_count": int(br["strict_link_count"]),
                "context_agreement": str(br["context_agreement"]),
                "modality_discordant": bool(br["modality_discordant"]),
                "status": str(diff_doc.get("bundle_status") or ("gene_unified_same_ctx" if layer == "L1" else "related_across_contexts")),
                "has_strict_edge": bool(diff_doc.get("has_strict_edge", False)),
                "strict_edge_papers": int(diff_doc.get("strict_edge_papers") or 0),
                "cross_modality_consistent": bool(diff_doc.get("cross_modality_consistent", False)),
                "form_discordant": bool(diff_doc.get("form_discordant", False)),
                "directions": list(diff_doc.get("directions") or []),
                "directions_agree": bool(diff_doc.get("directions_agree", True)),
                "species": list(diff_doc.get("species") or []),
                "context_diff": {
                    "shared": diff_doc.get("shared") or {},
                    "differing_fields": diff_doc.get("differing_fields") or [],
                    "rows": list(diff_doc.get("rows") or []),
                    "rows_total": len(diff_doc.get("rows") or []),
                },
            }
            return {
                "api_version": API_VERSION,
                "bundle_id": clean_bid,
                "layer": layer,
                "total": total,
                "page": clean_page,
                "page_size": PAGE_SIZE,
                "has_more": (offset + len(members_out)) < total and clean_page < MAX_LINKS_PAGE,
                "bundle": bundle_summary,
                "members": members_out,
            }

        if timeout_seconds is not None:
            payload = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
        else:
            payload = _run()
    finally:
        conn.close()

    assert_no_quote_fields(payload)
    return payload


def query_unresolved_candidates(
    map_db_path: Path,
    *,
    page: int | str = 1,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> dict[str, Any]:
    """Query ranked `unresolved_term_candidates` from `a4b_map.sqlite` (quote-free)."""
    clean_page = validate_page(page, max_page=MAX_LINKS_PAGE)
    offset = (clean_page - 1) * PAGE_SIZE
    conn = open_ro_immutable(map_db_path)
    try:
        def _run() -> tuple[list[sqlite3.Row], int]:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if r[0]
            }
            if "unresolved_term_candidates" not in tables:
                return [], 0
            total = int(conn.execute("SELECT COUNT(*) FROM unresolved_term_candidates").fetchone()[0])
            rows = conn.execute(
                "SELECT kind, canonical_label, sample_label, paper_count, occurrence_count, suggested_action "
                "FROM unresolved_term_candidates "
                "ORDER BY paper_count DESC, occurrence_count DESC, kind ASC, canonical_label ASC "
                "LIMIT ? OFFSET ?",
                (PAGE_SIZE, offset),
            ).fetchall()
            return rows, total

        rows, total = run_with_progress_timeout(conn, _run, timeout_seconds=timeout_seconds, steps=progress_steps)
    finally:
        conn.close()

    candidates = [
        {
            "kind": str(r["kind"]),
            "canonical_label": str(r["canonical_label"]),
            "sample_label": str(r["sample_label"]),
            "paper_count": int(r["paper_count"]),
            "occurrence_count": int(r["occurrence_count"]),
            "suggested_action": str(r["suggested_action"]),
        }
        for r in rows
    ]
    payload = {
        "api_version": API_VERSION,
        "page": clean_page,
        "page_size": PAGE_SIZE,
        "total": total,
        "has_more": (offset + len(candidates)) < total and clean_page < MAX_LINKS_PAGE,
        "candidates": candidates,
    }
    assert_no_quote_fields(payload)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build read-only FTS5 index from a4b_map.sqlite.")
    parser.add_argument("--map-db", required=True, help="Path to source a4b_map.sqlite")
    parser.add_argument("--out", required=True, help="Destination path for a4b_map_fts.sqlite")
    args = parser.parse_args(argv)
    try:
        res = build_fts_index(args.map_db, args.out)
    except Exception as exc:
        print(f"a4b.server.fts error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
