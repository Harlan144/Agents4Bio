"""Static paper-viewer page helpers and FNV-1a sharded JSON builder."""

from __future__ import annotations

import hashlib
from html import escape as _html_escape
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

import yaml

SAFE_PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
SAFE_ENTRY_REL_RE = re.compile(r"^papers/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
DOI_RE = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._;()/:-]+$")
DEMO_PAPER_IDS = frozenset({"PMC0000001"})

MAX_SHARD_BYTES = 8 * 1024 * 1024
MANIFEST_PATH = "papers/shards/manifest.json"
SHARD_KEY_RE = re.compile(r"^papers/shards/(?:[0-9a-f]{2}|manifest)\.json$")
SHARD_HEX_RE = re.compile(r"^papers/shards/([0-9a-f]{2})\.json$")
MANIFEST_KEYS = frozenset({"v", "hash", "paper_count", "shard_count"})
SHARD_TOP_KEYS = frozenset({"v", "papers"})
REVIEW_SUMMARY_KEYS = frozenset({"count", "claims_reviews_differ", "reviewers"})
PAPER_RECORD_KEYS = frozenset(
    {
        "paper_id",
        "title",
        "authors",
        "year",
        "journal",
        "doi",
        "access_status",
        "license",
        "retracted",
        "entry_rel",
        "github_url",
        "epmc_url",
        "contributor",
        "agent",
        "model",
        "depth",
        "reviews",
        "claims",
    }
)
CLAIM_RECORD_KEYS = frozenset(
    {
        "id",
        "sentence",
        "direction",
        "significance",
        "claim_type",
        "author_certainty",
        "verification_status",
        "qualifiers",
        "context",
        "locator",
        "stats",
    }
)
VERIFICATION_STATUSES = frozenset({"unverified", "machine_verified", "reader_verified", "disputed"})

_PREDICATE_LABELS: dict[str, str] = {
    "increases": "increases",
    "decreases": "decreases",
    "required_for": "is required for",
    "sufficient_for": "is sufficient for",
    "no_effect_on": "has no effect on",
    "positively_associated_with": "is positively associated with",
    "negatively_associated_with": "is negatively associated with",
    "differs_between": "differs between",
    "not_associated_with": "is not associated with",
    "binds": "binds",
    "modifies": "modifies",
    "localizes_to": "localizes to",
    "marker_of": "is a marker of",
    "expressed_in": "is expressed in",
    "component_of": "is a component of",
    "predicts": "predicts",
    "mediates": "mediates",
    "moderates": "moderates",
    "under_selection_in": "is under selection in",
    "conserved_across": "is conserved across",
    "gained_in": "is gained in",
    "lost_in": "is lost in",
    "associated_with": "is associated with",
    "enriched_in": "is enriched in",
    "precedes": "precedes",
    "occurs_in": "occurs in",
}

_ABSENT_PREDICATE_LABELS: dict[str, str] = {
    "expressed_in": "is not expressed in",
    "binds": "does not bind",
    "component_of": "is not a component of",
    "localizes_to": "is not found in",
}

_MODEL_SYSTEM_LABELS: dict[str, str] = {
    "human_in_vivo": "human, in vivo",
    "human_primary_ex_vivo": "human primary cells, ex vivo",
    "human_organoid_or_stem": "human organoid or stem cells",
    "human_cell_line": "human cell line",
    "animal_in_vivo": "animal, in vivo",
    "animal_primary_ex_vivo": "animal primary cells, ex vivo",
    "animal_cell_line": "animal cell line",
    "cell_free": "cell-free system",
    "in_silico": "computational model",
}

_TAXON_LABELS: dict[str, str] = {
    "NCBITaxon:9606": "human",
    "NCBITaxon:10090": "mouse",
    "NCBITaxon:10116": "rat",
    "NCBITaxon:7227": "fruit fly",
    "NCBITaxon:6239": "C. elegans",
    "NCBITaxon:7955": "zebrafish",
    "NCBITaxon:3702": "Arabidopsis thaliana",
}

_QUALIFIER_LABELS: dict[str, str] = {
    "assay_level": "measured as",
    "cell_population": "in",
    "percent_marker_positive": "percent of cells positive for the marker",
    "increased": "number increased",
    "threshold": "threshold",
    "cultures_per_genotype": "cultures per genotype",
    "clusters": "clusters",
}

_PRIORITY_STAT_KEYS = (
    ("p_value", "p"),
    ("adjusted_p_value", "adj. p"),
    ("p_value_adjusted", "adj. p"),
    ("fdr", "FDR"),
    ("fold_change", "FC"),
    ("log2_fold_change", "log2FC"),
    ("r", "r"),
    ("r_squared", "R2"),
    ("ic50_uM", "IC50 (uM)"),
    ("n_tested", "n tested"),
    ("cohort_n", "n"),
    ("test", "test"),
)


def _ensure_src_importable() -> None:
    src_dir = Path(__file__).resolve().parents[1] / "src"
    src_str = str(src_dir)
    if src_dir.is_dir() and src_str not in sys.path:
        sys.path.insert(0, src_str)


def _safe_yaml_load(text: str) -> Any:
    _ensure_src_importable()
    from a4b.schema_v02 import safe_yaml_load

    return safe_yaml_load(text)


def paper_shard_key(paper_id: str) -> str:
    """Return the 2-hex-digit 32-bit FNV-1a low-byte shard key (`00`..`ff`) for `paper_id`."""
    h = 0x811C9DC5
    for b in paper_id.encode("utf-8"):
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return f"{h & 0xFF:02x}"


def _clean_text(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    cleaned = re.sub(r"\s+", " ", val).strip()
    return cleaned or None


def _format_authors(raw: Any) -> str | None:
    if isinstance(raw, str):
        return _clean_text(raw)
    if not isinstance(raw, list):
        return None
    names: list[str] = []
    for item in raw:
        if isinstance(item, str):
            name = _clean_text(item)
            if name:
                names.append(name)
        elif isinstance(item, dict):
            name = _clean_text(item.get("name") or item.get("full_name") or item.get("author"))
            if not name:
                given = _clean_text(item.get("given") or item.get("first"))
                family = _clean_text(item.get("family") or item.get("last"))
                if given and family:
                    name = f"{given} {family}"
                elif family or given:
                    name = family or given
            if name:
                names.append(name)
    if not names:
        return None
    if len(names) > 3:
        return ", ".join(names[:3]) + " et al."
    return ", ".join(names)


def _validate_https_prefix(url: Any, prefix: str) -> str | None:
    if not isinstance(url, str):
        return None
    u = url.strip()
    if not u.startswith(prefix):
        return None
    if any(ch.isspace() or ord(ch) < 32 for ch in u):
        return None
    return u


def _safe_entry_rel(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    candidate = val.strip()
    if not SAFE_ENTRY_REL_RE.fullmatch(candidate):
        return None
    if any(part in ("", ".", "..") for part in candidate.split("/")):
        return None
    return candidate


def _safe_entry_dir(papers_root: Path, resolved_root: Path, entry_rel: str) -> Path | None:
    """Resolve a validated `papers/<shard>/<paper_id>` directory inside `resolved_root` without symlinks."""
    sub = entry_rel[len("papers/") :]
    parts = sub.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"unsafe entry_rel {entry_rel!r}")
    cur = papers_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f"listed entry path must not contain symlinks: {cur}")
        if not cur.exists():
            return None
    if not cur.is_dir():
        raise ValueError(f"listed entry path is not a directory: {cur}")
    resolved_cur = cur.resolve()
    if not resolved_cur.is_relative_to(resolved_root) or resolved_cur == resolved_root:
        raise ValueError(f"listed entry directory escapes papers_root: {cur}")
    return cur


def _read_entry_yaml(
    path: Path,
    *,
    paper_id: str,
    required: bool,
    errors: list[dict[str, str]],
    yaml_cache: dict[Path, Any] | None = None,
) -> dict[str, Any] | None:
    if path.is_symlink():
        raise ValueError(f"listed paper {paper_id!r} has symlinked {path.name}: {path}")
    if not path.is_file():
        if required:
            errors.append({"paper_id": paper_id, "file": path.name, "reason": "missing_file"})
        return None
    if yaml_cache is not None and path in yaml_cache:
        doc = yaml_cache[path]
    else:
        try:
            doc = _safe_yaml_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
            errors.append({"paper_id": paper_id, "file": path.name, "reason": "unreadable_yaml"})
            return None
        if yaml_cache is not None:
            yaml_cache[path] = doc
    if not isinstance(doc, dict):
        errors.append({"paper_id": paper_id, "file": path.name, "reason": "invalid_structure"})
        return None
    return doc


def _format_entity_label(end: Any) -> str:
    if isinstance(end, dict):
        if "entity" in end:
            inner = _format_entity_label(end.get("entity"))
            action = _clean_text(end.get("action")) or "perturbation"
            if action == "other":
                detail = _clean_text(end.get("detail"))
                if detail and inner:
                    return f"{inner} ({detail})"
                return detail or inner
            return f"{action.replace('_', ' ')} of {inner}"
        if end.get("type") == "perturbation":
            kind = (_clean_text(end.get("kind")) or "perturbation").replace("_", " ")
            target = _clean_text(end.get("label") or end.get("target")) or "target"
            if target.startswith("UNRESOLVED:"):
                target = target[len("UNRESOLVED:") :].strip() or target
            return f"{kind} of {target}"
        raw_lbl = end.get("label") or end.get("name") or end.get("id") or end.get("description") or end.get("kind")
        lbl = _clean_text(raw_lbl) or "entity"
        if lbl.startswith("UNRESOLVED:"):
            lbl = lbl[len("UNRESOLVED:") :].strip() or lbl
        return lbl
    return _clean_text(end) or "entity"


def _is_perturbation(end: Any) -> bool:
    return isinstance(end, dict) and ("entity" in end or end.get("type") == "perturbation")


def _format_claim_sentence(claim: dict[str, Any]) -> str:
    subj = claim.get("subject")
    subj_label = _format_entity_label(subj)
    raw_pred = _clean_text(claim.get("predicate")) or "relates_to"
    obj_label = _format_entity_label(claim.get("object"))
    direction = _clean_text(claim.get("direction"))
    if direction == "absent":
        pred_label = _ABSENT_PREDICATE_LABELS.get(raw_pred)
        if _is_perturbation(subj):
            if raw_pred == "expressed_in":
                return re.sub(r"\s+", " ", f"With {subj_label}, the paper records {obj_label} as absent").strip()
            if pred_label is not None:
                return re.sub(
                    r"\s+", " ", f'With {subj_label}, the paper records the relation "{pred_label}" for {obj_label}'
                ).strip()
            fallback = _PREDICATE_LABELS.get(raw_pred, raw_pred.replace("_", " "))
            return re.sub(r"\s+", " ", f"With {subj_label}, the paper records {fallback} {obj_label} (absent)").strip()
        if pred_label is None:
            pred_label = _PREDICATE_LABELS.get(raw_pred, raw_pred.replace("_", " "))
            return re.sub(r"\s+", " ", f"{subj_label} {pred_label} {obj_label} (absent)").strip()
        return re.sub(r"\s+", " ", f"{subj_label} {pred_label} {obj_label}").strip()
    pred_label = _PREDICATE_LABELS.get(raw_pred, raw_pred.replace("_", " "))
    if _clean_text(claim.get("claim_type")) == "open_question":
        return re.sub(r"\s+", " ", f"The authors ask whether {subj_label} {pred_label} {obj_label}?").strip()
    return re.sub(r"\s+", " ", f"{subj_label} {pred_label} {obj_label}").strip()


def _extract_context_labels(val: Any) -> list[str]:
    out: list[str] = []
    if isinstance(val, str):
        cleaned = _clean_text(val)
        if cleaned and cleaned != "not_reported":
            if cleaned.startswith("UNRESOLVED:"):
                cleaned = cleaned[len("UNRESOLVED:") :].strip()
            if cleaned:
                out.append(cleaned)
    elif isinstance(val, dict):
        lbl = _clean_text(val.get("label") or val.get("name") or val.get("id"))
        if lbl and lbl != "not_reported":
            if lbl.startswith("UNRESOLVED:"):
                lbl = lbl[len("UNRESOLVED:") :].strip()
            if lbl:
                out.append(lbl)
    elif isinstance(val, list):
        for item in val:
            out.extend(_extract_context_labels(item))
    return out


def _default_format_context(ctx: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, label in (
        ("disease", "disease"),
        ("anatomy", "anatomy"),
        ("cell_type", "cell type"),
        ("cell_line", "cell line"),
        ("model", "model"),
        ("taxon", "taxon"),
    ):
        val = ctx.get(key)
        if isinstance(val, list) and val:
            parts.append(f"{label}: {', '.join(str(x) for x in val)}")
        elif isinstance(val, str) and val:
            parts.append(f"{label}: {val}")
    return " \u00b7 ".join(parts) if parts else "context: general"


def _format_claim_context(raw_ctx: Any, format_context_fn: Any) -> str:
    if not isinstance(raw_ctx, dict):
        return "context: general"
    norm: dict[str, Any] = {}
    disease_vals = _extract_context_labels(raw_ctx.get("disease") or raw_ctx.get("disease_state"))
    if disease_vals:
        norm["disease"] = disease_vals
    anatomy_vals = _extract_context_labels(raw_ctx.get("anatomy"))
    if anatomy_vals:
        norm["anatomy"] = anatomy_vals
    cell_type_vals = _extract_context_labels(raw_ctx.get("cell_type"))
    if cell_type_vals:
        norm["cell_type"] = cell_type_vals
    cell_line_vals = _extract_context_labels(raw_ctx.get("cell_line"))
    if cell_line_vals:
        norm["cell_line"] = cell_line_vals

    raw_model = _clean_text(raw_ctx.get("model") or raw_ctx.get("model_system"))
    if raw_model and raw_model != "not_reported":
        norm["model"] = _MODEL_SYSTEM_LABELS.get(raw_model, raw_model.replace("_", " "))

    raw_taxon = _clean_text(raw_ctx.get("taxon"))
    if raw_taxon and raw_taxon != "not_reported":
        norm["taxon"] = _TAXON_LABELS.get(raw_taxon, raw_taxon)

    formatter = format_context_fn if callable(format_context_fn) else _default_format_context
    formatted = str(formatter(norm) or "").strip()
    return formatted or "context: general"


def _format_locator(raw_loc: Any) -> str | None:
    if isinstance(raw_loc, str):
        return _clean_text(raw_loc)
    if not isinstance(raw_loc, dict):
        return None
    parts = [
        p
        for p in (
            _clean_text(raw_loc.get("section")),
            _clean_text(raw_loc.get("figure_or_table")),
        )
        if p
    ]
    return " \u00b7 ".join(parts) if parts else None


def _format_qualifiers(raw_qualifiers: Any) -> str | None:
    if not isinstance(raw_qualifiers, dict) or not raw_qualifiers:
        return None
    parts: list[str] = []
    for key, val in raw_qualifiers.items():
        if not isinstance(key, str):
            continue
        if isinstance(val, bool):
            val_txt: str | None = "yes" if val else "no"
        elif isinstance(val, int):
            val_txt = str(val)
        elif isinstance(val, float):
            if not math.isfinite(val):
                continue
            val_txt = str(val)
        elif isinstance(val, str):
            val_txt = _clean_text(val)
        else:
            val_txt = None
        if val_txt:
            label = _QUALIFIER_LABELS.get(key, key.replace("_", " "))
            parts.append(f"{label}: {val_txt}")
    return " \u00b7 ".join(parts) if parts else None


def _format_stats(raw_stats: Any) -> str | None:
    if not isinstance(raw_stats, dict) or not raw_stats:
        return None
    items: list[str] = []
    seen: set[str] = set()
    for key, label in _PRIORITY_STAT_KEYS:
        if key in raw_stats and raw_stats[key] not in (None, ""):
            val = raw_stats[key]
            if isinstance(val, float) and not math.isfinite(val):
                continue
            if isinstance(val, (str, int, float, bool)):
                items.append(f"{label} = {val}")
                seen.add(key)
        if len(items) >= 4:
            break
    if len(items) < 4:
        for key in sorted(raw_stats):
            if key in seen:
                continue
            val = raw_stats[key]
            if val in (None, ""):
                continue
            if isinstance(val, float) and not math.isfinite(val):
                continue
            if isinstance(val, (str, int, float, bool)):
                items.append(f"{key.replace('_', ' ')} = {val}")
            if len(items) >= 4:
                break
    return " \u00b7 ".join(items) if items else None


def _export_claim_statuses(export: dict[str, Any] | None) -> dict[str, str]:
    statuses: dict[str, str] = {}
    if not isinstance(export, dict):
        return statuses
    for d in export.get("diseases") or []:
        if not isinstance(d, dict):
            continue
        for cl in d.get("claims") or []:
            if isinstance(cl, dict) and isinstance(cl.get("claim_id"), str) and isinstance(cl.get("status"), str):
                statuses[cl["claim_id"]] = cl["status"]
    cm = export.get("claims_map")
    if isinstance(cm, dict):
        for lk in cm.get("links") or []:
            if not isinstance(lk, dict):
                continue
            for p in lk.get("papers") or []:
                if not isinstance(p, dict):
                    continue
                for cl in p.get("claims") or []:
                    if (
                        isinstance(cl, dict)
                        and isinstance(cl.get("claim_id"), str)
                        and isinstance(cl.get("verification_status"), str)
                    ):
                        statuses[cl["claim_id"]] = cl["verification_status"]
    return statuses


def _reviews_map(export: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = export.get("paper_reviews")
    if raw is None:
        raw = export.get("reviews")
    if isinstance(raw, dict):
        if "papers" in raw and isinstance(raw["papers"], list):
            return {
                str(p["paper_id"]): p
                for p in raw["papers"]
                if isinstance(p, dict) and p.get("paper_id")
            }
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    return {}


def _summarize_reviews(rev_rec: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(rev_rec, dict):
        return None
    raw_reviews = rev_rec.get("reviews")
    if not isinstance(raw_reviews, list) or not raw_reviews:
        return None
    reviewers = [
        str(r["reviewer"]).strip()
        for r in raw_reviews
        if isinstance(r, dict) and isinstance(r.get("reviewer"), str) and r["reviewer"].strip()
    ]
    return {
        "count": len(raw_reviews),
        "claims_reviews_differ": int(rev_rec.get("claims_reviews_differ") or 0),
        "reviewers": reviewers,
    }


def _reject_nonfinite(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r} in paper shard")


def _assert_no_quote_key(obj: Any, where: str) -> None:
    if isinstance(obj, dict):
        if "quote" in obj:
            raise ValueError(f"forbidden 'quote' key found at {where}")
        for k, v in obj.items():
            _assert_no_quote_key(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_quote_key(item, f"{where}[{idx}]")


def _check_non_negative_int(val: Any, where: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{where} must be a non-negative integer, got {val!r}")
    return val


def validate_paper_shards(
    shards_files: dict[str, str],
    *,
    export: dict[str, Any] | None = None,
    max_shard_bytes: int = MAX_SHARD_BYTES,
) -> dict[str, str]:
    """Strictly validate all generated shard and manifest outputs before writing to disk."""
    if not isinstance(shards_files, dict):
        raise ValueError("paper shards output must be a dict")
    if MANIFEST_PATH not in shards_files:
        raise ValueError(f"missing required manifest {MANIFEST_PATH!r}")

    for key, raw in shards_files.items():
        if not isinstance(key, str) or not SHARD_KEY_RE.fullmatch(key):
            raise ValueError(f"invalid paper shard output key {key!r}")
        if not isinstance(raw, str):
            raise ValueError(f"{key} value must be a JSON string")
        raw_bytes = len(raw.encode("utf-8"))
        if raw_bytes > max_shard_bytes:
            raise ValueError(f"{key} exceeds byte cap ({raw_bytes} > {max_shard_bytes})")

    try:
        manifest = json.loads(shards_files[MANIFEST_PATH], parse_constant=_reject_nonfinite)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{MANIFEST_PATH} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict) or set(manifest.keys()) != MANIFEST_KEYS:
        raise ValueError(f"{MANIFEST_PATH} has unexpected keys")
    _assert_no_quote_key(manifest, MANIFEST_PATH)
    if type(manifest["v"]) is not int or manifest["v"] != 1:
        raise ValueError(f"{MANIFEST_PATH} version must be 1")
    if manifest["hash"] != "fnv1a_256":
        raise ValueError(f"{MANIFEST_PATH} hash must be 'fnv1a_256'")
    declared_papers = _check_non_negative_int(manifest["paper_count"], f"{MANIFEST_PATH}.paper_count")
    declared_shards = _check_non_negative_int(manifest["shard_count"], f"{MANIFEST_PATH}.shard_count")

    allowed_ids: set[str] | None = None
    excluded_ids: set[str] = set()
    if export is not None:
        excluded_ids = {
            str(item["paper_id"]).strip()
            for item in (export.get("excluded_entries") or [])
            if isinstance(item, dict) and item.get("paper_id")
        }
        excluded_ids |= {
            c for eid in excluded_ids if (c := _clean_text(eid)) is not None
        }
        allowed_ids = {
            cid
            for p in (export.get("papers") or [])
            if isinstance(p, dict) and (cid := _clean_text(p.get("paper_id"))) is not None
        }

    actual_papers = 0
    actual_shards = 0
    for key in sorted(shards_files):
        if key == MANIFEST_PATH:
            continue
        m = SHARD_HEX_RE.fullmatch(key)
        if m is None:
            raise ValueError(f"invalid shard filename {key!r}")
        expected_hex = m.group(1)
        try:
            doc = json.loads(shards_files[key], parse_constant=_reject_nonfinite)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{key} is not valid JSON: {exc}") from exc
        if not isinstance(doc, dict) or set(doc.keys()) != SHARD_TOP_KEYS:
            raise ValueError(f"{key} has unexpected top-level keys")
        _assert_no_quote_key(doc, key)
        if type(doc["v"]) is not int or doc["v"] != 1:
            raise ValueError(f"{key} version must be 1")
        papers = doc["papers"]
        if not isinstance(papers, dict) or not papers:
            raise ValueError(f"{key} papers must be a non-empty mapping")

        actual_shards += 1
        for pid, rec in papers.items():
            if not isinstance(pid, str) or not pid:
                raise ValueError(f"{key} contains empty or non-string paper key {pid!r}")
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{key} contains forbidden demo paper {pid!r}")
            if pid in excluded_ids:
                raise ValueError(f"{key} contains excluded paper {pid!r}")
            if allowed_ids is not None and pid not in allowed_ids:
                raise ValueError(f"{key} contains paper {pid!r} not in export allow-list")
            if paper_shard_key(pid) != expected_hex:
                raise ValueError(f"{key} holds {pid!r} which hashes to {paper_shard_key(pid)!r}")
            if not isinstance(rec, dict) or set(rec.keys()) != PAPER_RECORD_KEYS:
                raise ValueError(f"{key} record {pid!r} has invalid keys")
            if rec["paper_id"] != pid:
                raise ValueError(f"{key} record {pid!r} paper_id mismatch {rec['paper_id']!r}")
            if _safe_entry_rel(rec["entry_rel"]) is None:
                raise ValueError(f"{key} record {pid!r} has unsafe entry_rel {rec['entry_rel']!r}")
            if not isinstance(rec["title"], str):
                raise ValueError(f"{key} record {pid!r} title must be a string")
            if not isinstance(rec["retracted"], bool):
                raise ValueError(f"{key} record {pid!r} retracted must be a bool")

            rev = rec["reviews"]
            if rev is not None:
                if not isinstance(rev, dict) or set(rev.keys()) != REVIEW_SUMMARY_KEYS:
                    raise ValueError(f"{key} record {pid!r} reviews has invalid keys")
                _check_non_negative_int(rev["count"], f"{key}.{pid}.reviews.count")
                _check_non_negative_int(
                    rev["claims_reviews_differ"],
                    f"{key}.{pid}.reviews.claims_reviews_differ",
                )
                if not isinstance(rev["reviewers"], list) or not all(isinstance(r, str) for r in rev["reviewers"]):
                    raise ValueError(f"{key} record {pid!r} reviews.reviewers must be a list of strings")

            claims = rec["claims"]
            if not isinstance(claims, list):
                raise ValueError(f"{key} record {pid!r} claims must be a list")
            for idx, cl in enumerate(claims):
                if not isinstance(cl, dict) or set(cl.keys()) != CLAIM_RECORD_KEYS:
                    raise ValueError(f"{key} record {pid!r} claims[{idx}] has invalid keys")
                if not isinstance(cl["id"], str) or not isinstance(cl["sentence"], str):
                    raise ValueError(f"{key} record {pid!r} claims[{idx}] id/sentence must be strings")
                if cl["verification_status"] not in VERIFICATION_STATUSES:
                    raise ValueError(
                        f"{key} record {pid!r} claims[{idx}] invalid verification_status {cl['verification_status']!r}"
                    )
            actual_papers += 1

    if declared_papers != actual_papers:
        raise ValueError(f"{MANIFEST_PATH} paper_count ({declared_papers}) disagrees with shards ({actual_papers})")
    if declared_shards != actual_shards:
        raise ValueError(f"{MANIFEST_PATH} shard_count ({declared_shards}) disagrees with shards ({actual_shards})")
    return shards_files


def shard_paper_ids(shards_files: dict[str, str]) -> set[str]:
    """Return the set of `paper_id` keys present across validated shard files."""
    ids: set[str] = set()
    for key, raw in shards_files.items():
        if key == MANIFEST_PATH or not SHARD_HEX_RE.fullmatch(key):
            continue
        doc = json.loads(raw)
        papers = doc.get("papers") if isinstance(doc, dict) else None
        if isinstance(papers, dict):
            ids.update(str(pid) for pid in papers)
    return ids


def _empty_shards_output() -> dict[str, str]:
    manifest = {"v": 1, "hash": "fnv1a_256", "paper_count": 0, "shard_count": 0}
    out = {
        MANIFEST_PATH: json.dumps(
            manifest, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    }
    return validate_paper_shards(out)


def _paper_shard_cache_env_digest(repo_root: Path) -> str:
    h = hashlib.sha256()
    h.update(b"a4b-paper-shard-cache-v1\0")
    for rel in (
        "web/paper_pages.py",
        "web/site_data.py",
        "src/a4b/_formatting.py",
    ):
        p = repo_root / rel
        if p.is_file() and not p.is_symlink():
            raw = p.read_bytes()
            h.update(rel.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
    return h.hexdigest()


def _paper_shard_cache_key(
    env_digest: str,
    paper_id: str,
    entry_rel: str,
    entry_dir: Path,
    clean_repo: str,
    exp_paper: dict[str, Any],
    meta_rec: dict[str, Any],
    reviews_for_paper: Any,
    claim_statuses_for_paper: dict[str, str],
) -> str | None:
    if entry_dir.is_symlink():
        return None
    h = hashlib.sha256()
    h.update(env_digest.encode("ascii"))
    h.update(b"\0" + paper_id.encode("utf-8") + b"\0" + entry_rel.encode("utf-8") + b"\0" + clean_repo.encode("utf-8") + b"\0")
    for fname in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        fpath = entry_dir / fname
        if fpath.is_symlink():
            return None
        if fpath.is_file():
            raw = fpath.read_bytes()
            h.update(b"1\0" + fname.encode("ascii") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
        elif fpath.exists():
            return None
        else:
            h.update(b"0\0" + fname.encode("ascii") + b"\0")
    h.update(
        json.dumps(
            {
                "ep": exp_paper,
                "meta": meta_rec,
                "rev": reviews_for_paper,
                "st": claim_statuses_for_paper,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    )
    return h.hexdigest()


def build_paper_shards(
    export: dict[str, Any],
    papers_root: Path | None,
    *,
    github_repo: str,
    papers_meta: dict[str, Any],
    format_context_fn: Any = None,
    format_provenance_fn: Any = None,
    unreadable_out: list[dict[str, str]] | None = None,
    yaml_cache: dict[Path, Any] | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, str]:
    """Build FNV-1a sharded JSON files (`papers/shards/<hh>.json` and `manifest.json`) for exported papers."""
    if papers_root is None:
        return _empty_shards_output()

    root_path = Path(papers_root)
    if root_path.is_symlink():
        raise ValueError(f"papers_root must not be a symlink: {root_path}")
    if not root_path.is_dir():
        return _empty_shards_output()

    resolved_root = root_path.resolve()
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    excluded_ids: set[str] = set()
    for item in (export.get("excluded_entries") or []):
        if isinstance(item, dict) and item.get("paper_id"):
            raw_eid = str(item["paper_id"]).strip()
            if raw_eid:
                excluded_ids.add(raw_eid)
            clean_eid = _clean_text(raw_eid)
            if clean_eid:
                excluded_ids.add(clean_eid)

    meta_by_paper = (papers_meta or {}).get("by_paper", {}) if isinstance(papers_meta, dict) else {}
    reviews_by_paper = _reviews_map(export or {})
    claim_statuses = _export_claim_statuses(export)
    _ensure_src_importable()
    from a4b.schema_v02 import qualified_id
    from a4b.verification import resolve_papers_verification_statuses

    listed_papers = [p for p in (export.get("papers") or []) if isinstance(p, dict)]
    listed_papers.sort(key=lambda p: str(p.get("paper_id") or ""))

    shards: dict[str, dict[str, dict[str, Any]]] = {}
    paper_count = 0
    build_cache: Any = None
    shard_env_digest: str | None = None
    used_shard_keys: set[str] = set()
    shards_to_store: list[tuple[str, Any]] = []
    if cache_dir is not None:
        from a4b._build_cache import BuildCache
        from a4b.registry import find_repo_root

        build_cache = BuildCache(cache_dir)
        shard_env_digest = _paper_shard_cache_env_digest(find_repo_root(Path(__file__).resolve().parent))
        build_cache.ensure_namespace_digest("paper_shards", shard_env_digest)

    status_by_paper: dict[str, dict[str, str]] = {}
    if build_cache is not None:
        for qcid, vstat in claim_statuses.items():
            pid_part = qcid.split(".", 1)[0]
            status_by_paper.setdefault(pid_part, {})[qcid] = vstat

    try:
        shard_plan: list[tuple[dict[str, Any], str, str, Path, str | None]] = []
        lookup_shard_keys: list[str] = []
        for exp_paper in listed_papers:
            raw_pid = str(exp_paper.get("paper_id") or "").strip()
            paper_id = _clean_text(raw_pid)
            if (
                not paper_id
                or paper_id in DEMO_PAPER_IDS
                or paper_id.startswith("PMC_DEMO")
                or raw_pid in excluded_ids
                or paper_id in excluded_ids
            ):
                continue
            entry_rel = _safe_entry_rel(exp_paper.get("entry_rel"))
            if entry_rel is None:
                raise ValueError(f"listed paper {paper_id!r} has missing or unsafe entry_rel: {exp_paper.get('entry_rel')!r}")
            entry_dir = _safe_entry_dir(root_path, resolved_root, entry_rel)
            if entry_dir is None:
                continue
            s_ck: str | None = None
            if build_cache is not None and shard_env_digest is not None:
                s_ck = _paper_shard_cache_key(
                    shard_env_digest,
                    paper_id,
                    entry_rel,
                    entry_dir,
                    clean_repo,
                    exp_paper,
                    meta_by_paper.get(paper_id) or {},
                    reviews_by_paper.get(paper_id),
                    status_by_paper.get(paper_id) or {},
                )
                if s_ck is not None:
                    lookup_shard_keys.append(s_ck)
            shard_plan.append((exp_paper, paper_id, entry_rel, entry_dir, s_ck))

        cached_shards: dict[str, Any] = (
            build_cache.get_many_json("paper_shards", lookup_shard_keys)
            if (build_cache is not None and lookup_shard_keys)
            else {}
        )

        for exp_paper, paper_id, entry_rel, entry_dir, s_ck in shard_plan:
            cached_rec = cached_shards.get(s_ck) if s_ck is not None else None
            if isinstance(cached_rec, dict) and isinstance(cached_rec.get("record"), dict):
                shard_key = paper_shard_key(paper_id)
                shards.setdefault(shard_key, {})[paper_id] = cached_rec["record"]
                paper_count += 1
                assert s_ck is not None
                used_shard_keys.add(s_ck)
                continue

            entry_errors: list[dict[str, str]] = []
            p_doc = _read_entry_yaml(
                entry_dir / "paper.yaml", paper_id=paper_id, required=True, errors=entry_errors, yaml_cache=yaml_cache
            )
            e_doc = _read_entry_yaml(
                entry_dir / "experiments.yaml", paper_id=paper_id, required=False, errors=entry_errors, yaml_cache=yaml_cache
            )
            c_doc = _read_entry_yaml(
                entry_dir / "claims.yaml", paper_id=paper_id, required=False, errors=entry_errors, yaml_cache=yaml_cache
            )

            contexts_by_id: dict[str, dict[str, Any]] = {}
            if e_doc is not None:
                raw_contexts = e_doc.get("contexts")
                if raw_contexts is not None and not isinstance(raw_contexts, list):
                    entry_errors.append({"paper_id": paper_id, "file": "experiments.yaml", "reason": "invalid_structure"})
                else:
                    for ctx in raw_contexts or []:
                        if isinstance(ctx, dict) and ctx.get("context_id"):
                            contexts_by_id[str(ctx["context_id"])] = ctx

            raw_claims_list: list[Any] = []
            if c_doc is not None:
                raw_claims = c_doc.get("claims")
                if raw_claims is not None and not isinstance(raw_claims, list):
                    entry_errors.append({"paper_id": paper_id, "file": "claims.yaml", "reason": "invalid_structure"})
                elif isinstance(raw_claims, list):
                    raw_claims_list = raw_claims

            if entry_errors or p_doc is None:
                if unreadable_out is not None:
                    unreadable_out.extend(entry_errors)
                continue

            prov = p_doc.get("provenance") if isinstance(p_doc.get("provenance"), dict) else {}
            contributor = _clean_text(prov.get("contributor"))
            if contributor == "demo_seed":
                continue
            if not contributor:
                contributor = _clean_text(exp_paper.get("contributor"))
            meta_rec = meta_by_paper.get(paper_id) or {}
            if meta_rec.get("has_provenance"):
                agent = meta_rec.get("agent_tool") if prov.get("agent") is not None else None
                fam = meta_rec.get("model_family")
                lbl = meta_rec.get("model_label")
                if lbl in ("unlisted version", "version not given") and fam:
                    model = f"{fam} ({lbl})"
                elif lbl:
                    model = lbl
                else:
                    model = fam
            elif format_provenance_fn is not None and prov:
                agent, model = format_provenance_fn(prov)
            else:
                agent = _clean_text(prov.get("agent"))
                model = _clean_text(prov.get("model"))

            access_status = _clean_text(p_doc.get("access_status"))

            missing = any(
                isinstance(rc, dict)
                and (rcid := _clean_text(rc.get("claim_id")))
                and qualified_id(paper_id, rcid) not in claim_statuses
                for rc in raw_claims_list
            )
            if missing:
                for k, v in resolve_papers_verification_statuses(
                    root_path, only_dirs={entry_dir.resolve()}
                ).items():
                    claim_statuses.setdefault(k, v)

            claims_out: list[dict[str, Any]] = []
            for raw_claim in raw_claims_list:
                if not isinstance(raw_claim, dict):
                    continue
                cid = _clean_text(raw_claim.get("claim_id")) or ""
                ctx_id = _clean_text(raw_claim.get("context_id"))
                raw_ctx = contexts_by_id.get(ctx_id) if ctx_id else None
                raw_loc = raw_claim.get("locator")
                claim_rec: dict[str, Any] = {
                    "id": cid,
                    "sentence": _format_claim_sentence(raw_claim),
                    "direction": _clean_text(raw_claim.get("direction")) or "not_stated",
                    "significance": _clean_text(raw_claim.get("significance")) or "not_reported",
                    "claim_type": _clean_text(raw_claim.get("claim_type")) or "",
                    "author_certainty": _clean_text(raw_claim.get("author_certainty")) or "",
                    "verification_status": claim_statuses.get(
                        qualified_id(paper_id, cid),
                        "unverified",
                    ),
                    "qualifiers": _format_qualifiers(raw_claim.get("qualifiers")),
                    "context": _format_claim_context(raw_ctx, format_context_fn),
                    "locator": _format_locator(raw_loc),
                    "stats": _format_stats(raw_claim.get("reported_stats")),
                }
                claims_out.append(claim_rec)

            pmcid = _clean_text(p_doc.get("pmcid")) or (paper_id if SAFE_PMCID_RE.fullmatch(paper_id) else None)
            epmc_url = (
                _validate_https_prefix(f"https://europepmc.org/article/PMC/{pmcid}", "https://europepmc.org/")
                if pmcid and SAFE_PMCID_RE.fullmatch(pmcid)
                else None
            )
            github_url = (
                _validate_https_prefix(
                    f"https://github.com/{clean_repo}/tree/main/{entry_rel}",
                    "https://github.com/",
                )
                if clean_repo
                else None
            )
            raw_doi = _clean_text(p_doc.get("doi"))
            doi = raw_doi if raw_doi and DOI_RE.fullmatch(raw_doi) else None
            raw_year = p_doc.get("year")
            year = raw_year if isinstance(raw_year, int) and not isinstance(raw_year, bool) else None
            raw_license = p_doc.get("license")
            if raw_license is None:
                raw_license = p_doc.get("licence")
            license_txt = _clean_text(raw_license)
            retracted = bool(p_doc.get("retracted") is True or exp_paper.get("retracted") is True)
            depth = str(meta_rec.get("depth") or "Text")

            record: dict[str, Any] = {
                "paper_id": paper_id,
                "title": _clean_text(p_doc.get("title")) or _clean_text(exp_paper.get("title")) or paper_id,
                "authors": _format_authors(p_doc.get("authors")),
                "year": year,
                "journal": _clean_text(p_doc.get("journal")) or _clean_text(exp_paper.get("journal")),
                "doi": doi,
                "access_status": access_status,
                "license": license_txt,
                "retracted": retracted,
                "entry_rel": entry_rel,
                "github_url": github_url,
                "epmc_url": epmc_url,
                "contributor": contributor,
                "agent": agent,
                "model": model,
                "depth": depth,
                "reviews": _summarize_reviews(reviews_by_paper.get(paper_id)),
                "claims": claims_out,
            }

            shard_key = paper_shard_key(paper_id)
            shards.setdefault(shard_key, {})[paper_id] = record
            paper_count += 1
            if s_ck is not None and build_cache is not None and not missing:
                shards_to_store.append((s_ck, {"record": record}))
                used_shard_keys.add(s_ck)

        if build_cache is not None:
            if shards_to_store:
                build_cache.put_many_json("paper_shards", shards_to_store)
            if used_shard_keys:
                build_cache.prune("paper_shards", used_shard_keys)
    finally:
        if build_cache is not None:
            build_cache.close()

    out: dict[str, str] = {}
    for shard_key in sorted(shards):
        papers_map = {pid: shards[shard_key][pid] for pid in sorted(shards[shard_key])}
        out[f"papers/shards/{shard_key}.json"] = json.dumps(
            {"v": 1, "papers": papers_map},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )

    manifest = {
        "v": 1,
        "hash": "fnv1a_256",
        "paper_count": paper_count,
        "shard_count": len(shards),
    }
    out[MANIFEST_PATH] = json.dumps(
        manifest,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return validate_paper_shards(out, export=export)


def render_paper_viewer_hero(site_url: str) -> str:
    """Render the static hero banner for `paper/index.html`."""
    _ = site_url
    return """
    <section class="hero-opening" style="padding-bottom:var(--s-3);">
      <p class="eyebrow"><a href="../papers/index.html">&larr; All papers</a></p>
      <h1>Paper details</h1>
      <p class="hero-sub">Inspect extracted claims, experimental context, provenance, and review status for one paper.</p>
    </section>
    """


def render_paper_viewer_body(site_url: str) -> str:
    """Render the DOM mount container and noscript fallback for `paper/index.html`."""
    clean_site = (site_url or "").strip().rstrip("/")
    if not clean_site.startswith("https://"):
        clean_site = "https://agents4bio.com"
    return (
        '\n    <section class="page-section" style="border-top:none;padding-top:var(--s-2);">\n'
        f'      <div class="paper-viewer" data-paper-viewer data-shards-base="../papers/shards/" data-map-href="../map/index.html" data-papers-href="../papers/index.html" data-site-url="{_html_escape(clean_site, quote=True)}">\n'
        '        <div class="progress-surface" data-paper-viewer-loading>Loading paper record&hellip;</div>\n'
        "        <noscript>\n"
        '          <div class="progress-surface">\n'
        '            JavaScript is required to view individual paper details. <a href="../papers/index.html">Browse all entered papers &rarr;</a>\n'
        "          </div>\n"
        "        </noscript>\n"
        "      </div>\n"
        "    </section>\n"
    )
