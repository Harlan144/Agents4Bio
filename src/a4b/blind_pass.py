"""Blind second-pass claim comparison and contributor omission aggregation (KAN-243)."""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

import yaml

from a4b.claim_identity import blind_pass_finding_key
from a4b.data_tables import MAX_CLAIMS_YAML_BYTES, _read_regular_file_bounded, _safe_load_no_aliases

DEFAULT_MIN_PAPERS = 5

_EFFECT_PREDICATES = frozenset({"increases", "decreases", "no_effect_on"})
_ASSOCIATION_PREDICATES = frozenset({
    "positively_associated_with",
    "negatively_associated_with",
    "not_associated_with",
    "associated_with",
})
_PREDICATE_IMPLIED_DIRECTION = {
    "increases": "increase",
    "positively_associated_with": "increase",
    "decreases": "decrease",
    "negatively_associated_with": "decrease",
    "no_effect_on": "null",
    "not_associated_with": "null",
}
_DIRECTION_ALIASES = {
    "increase": "increase",
    "increases": "increase",
    "up": "increase",
    "positive": "increase",
    "+": "increase",
    "decrease": "decrease",
    "decreases": "decrease",
    "down": "decrease",
    "negative": "decrease",
    "-": "decrease",
    "null": "null",
    "none": "null",
    "no_effect": "null",
    "no_change": "null",
    "0": "null",
    "bidirectional": "bidirectional",
    "mixed": "bidirectional",
    "present": "present",
    "yes": "present",
    "absent": "absent",
    "not_detected": "absent",
    "not_expressed": "absent",
    "not_stated": "not_stated",
    "unspecified": "not_stated",
}


class BlindPassError(ValueError):
    """Invalid input for blind second-pass claim comparison or aggregation."""


def _norm_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip()).casefold()


def _norm_entity(entity: Any, role: str) -> Any:
    if not isinstance(entity, dict):
        raise BlindPassError(f"claim {role} must be a mapping")
    raw_id = entity.get("id")
    if isinstance(raw_id, str) and raw_id.strip():
        return ("id", raw_id.strip().casefold())
    label = _norm_text(entity.get("label"))
    if not label:
        raise BlindPassError(f"claim {role} has neither id nor non-empty label")
    measures = entity.get("measures")
    if isinstance(measures, dict):
        return ("label", label, _norm_entity(measures, f"{role}.measures"))
    return ("label", label)


def _norm_participant(participant: Any, role: str) -> Any:
    if not isinstance(participant, dict):
        raise BlindPassError(f"claim {role} must be a mapping")
    if "action" in participant:
        action = _norm_text(participant.get("action"))
        if not action:
            raise BlindPassError(f"perturbation {role} has an empty action")
        return ("perturbation", action, _norm_entity(participant.get("entity"), f"{role}.entity"))
    return ("entity", _norm_entity(participant, role))


def _norm_direction(raw_direction: Any, predicate: str) -> str:
    if raw_direction is None:
        return _PREDICATE_IMPLIED_DIRECTION.get(predicate, "")
    if not isinstance(raw_direction, str):
        raise BlindPassError(f"claim direction must be a string, got {type(raw_direction).__name__}")
    key = _norm_text(raw_direction)
    if not key:
        return _PREDICATE_IMPLIED_DIRECTION.get(predicate, "")
    return _DIRECTION_ALIASES.get(key, key)


def _norm_locator(claim: dict[str, Any]) -> dict[str, str]:
    loc = claim.get("locator")
    if not isinstance(loc, dict):
        return {"sentence_sha256": "", "short_anchor": "", "section": ""}
    sha = loc.get("sentence_sha256")
    return {
        "sentence_sha256": sha.strip().casefold() if isinstance(sha, str) and sha.strip() else "",
        "short_anchor": _norm_text(loc.get("short_anchor")),
        "section": _norm_text(loc.get("section")),
    }


def _locator_proximity(loc_a: dict[str, str], loc_b: dict[str, str]) -> dict[str, bool | None]:
    sha_match: bool | None = None
    if loc_a["sentence_sha256"] and loc_b["sentence_sha256"]:
        sha_match = loc_a["sentence_sha256"] == loc_b["sentence_sha256"]

    anchor_match: bool | None = None
    if loc_a["short_anchor"] and loc_b["short_anchor"]:
        a, b = loc_a["short_anchor"], loc_b["short_anchor"]
        anchor_match = a == b or a in b or b in a

    section_match: bool | None = None
    if loc_a["section"] and loc_b["section"]:
        section_match = loc_a["section"] == loc_b["section"]

    return {
        "sentence_sha256_match": sha_match,
        "short_anchor_match": anchor_match,
        "section_match": section_match,
    }


def _normalise_claim(
    claim: Any,
    idx: int,
    side: str,
    *,
    repo_root: Path | None = None,
    reg: Any = None,
) -> dict[str, Any]:
    if not isinstance(claim, dict):
        raise BlindPassError(f"{side} claims[{idx}] must be a mapping")

    raw_cid = claim.get("claim_id")
    if raw_cid is not None and not isinstance(raw_cid, str):
        raise BlindPassError(f"{side} claims[{idx}].claim_id must be a string")
    claim_id = raw_cid.strip() if isinstance(raw_cid, str) and raw_cid.strip() else None

    if claim.get("claim_kind") == "method_performance":
        method_norm = _norm_entity(claim.get("method"), f"{side} claims[{idx}].method")
        task = claim.get("task")
        if not isinstance(task, dict) or not _norm_text(task.get("label")):
            raise BlindPassError(f"{side} claims[{idx}].task must be a mapping with label")
        obj_parts: list[Any] = [_norm_text(task.get("label"))]
        if isinstance(claim.get("comparator"), dict):
            obj_parts.append(_norm_entity(claim["comparator"], f"{side} claims[{idx}].comparator"))
        ends: list[Any] = [method_norm, tuple(obj_parts)]
        direction = _norm_text(claim.get("comparison_outcome"))
        if not direction:
            raise BlindPassError(f"{side} claims[{idx}].comparison_outcome is required")
        finding_key = json.dumps([ends[0], "method_performance", ends[1]], separators=(",", ":"))
    else:
        raw_pred = claim.get("predicate")
        if not isinstance(raw_pred, str) or not raw_pred.strip():
            raise BlindPassError(f"{side} claims[{idx}] is missing a non-empty predicate")
        predicate = _norm_text(raw_pred)
        _norm_participant(claim.get("subject"), f"{side} claims[{idx}].subject")
        _norm_participant(claim.get("object"), f"{side} claims[{idx}].object")
        direction = _norm_direction(claim.get("direction"), predicate)
        finding_key = blind_pass_finding_key(claim, repo_root=repo_root, reg=reg)

    return {
        "idx": idx,
        "claim_id": claim_id,
        "finding_key": finding_key,
        "direction": direction,
        "locator": _norm_locator(claim),
        "raw": claim,
    }


def _extract_claims(
    doc: Any,
    label: str,
    *,
    repo_root: Path | None = None,
    reg: Any = None,
) -> list[dict[str, Any]]:
    if not isinstance(doc, dict):
        raise BlindPassError(f"{label} document must be a mapping, got {type(doc).__name__}")
    if "claims" not in doc or not isinstance(doc["claims"], list):
        raise BlindPassError(f"{label} document must contain a 'claims' list")
    return [_normalise_claim(c, i, label, repo_root=repo_root, reg=reg) for i, c in enumerate(doc["claims"])]


def load_claims_yaml(path: Path) -> dict[str, Any]:
    """Load a claims.yaml file safely, failing loudly on unreadable, oversized, or non-mapping inputs."""
    p = Path(path)
    try:
        raw = _read_regular_file_bounded(p, MAX_CLAIMS_YAML_BYTES, p.name)
        doc = _safe_load_no_aliases(raw.decode("utf-8"))
    except (ValueError, OSError, UnicodeDecodeError, yaml.YAMLError, RecursionError) as exc:
        raise BlindPassError(f"{p}: {exc}") from exc
    if not isinstance(doc, dict):
        raise BlindPassError(f"{p}: expected YAML mapping, got {type(doc).__name__}")
    if "claims" not in doc or not isinstance(doc["claims"], list):
        raise BlindPassError(f"{p}: missing 'claims' list")
    return doc


def compare_claim_sets(
    primary_doc: Any,
    blind_doc: Any,
    *,
    repo_root: Path | None = None,
    reg: Any = None,
) -> dict[str, Any]:
    """Deterministically compare primary and blind claims documents.

    Pairs biological claims 1-to-1 by the canonical `job='blind_pass'` finding key
    (`a4b.claim_identity.blind_pass_finding_key`) and direction, using optional locator
    fields (`sentence_sha256`, `short_anchor`, `section`) to break ties.
    """
    primary_norm = _extract_claims(primary_doc, "primary", repo_root=repo_root, reg=reg)
    blind_norm = _extract_claims(blind_doc, "blind", repo_root=repo_root, reg=reg)

    primary_by_key: dict[str, list[dict[str, Any]]] = {}
    blind_by_key: dict[str, list[dict[str, Any]]] = {}
    for item in primary_norm:
        primary_by_key.setdefault(item["finding_key"], []).append(item)
    for item in blind_norm:
        blind_by_key.setdefault(item["finding_key"], []).append(item)

    matched: list[dict[str, Any]] = []
    direction_conflicts: list[dict[str, Any]] = []
    primary_used: set[int] = set()
    blind_used: set[int] = set()

    for fkey in sorted(set(primary_by_key) & set(blind_by_key)):
        p_items = primary_by_key[fkey]
        b_items = blind_by_key[fkey]
        candidates: list[tuple[Any, dict[str, Any], dict[str, Any], dict[str, bool | None]]] = []
        for p in p_items:
            for b in b_items:
                same_dir = p["direction"] == b["direction"]
                prox = _locator_proximity(p["locator"], b["locator"])
                rank = (
                    0 if same_dir else 1,
                    0 if prox["sentence_sha256_match"] is True else 1,
                    0 if prox["short_anchor_match"] is True else 1,
                    0 if prox["section_match"] is True else 1,
                    p["claim_id"] or "",
                    p["idx"],
                    b["claim_id"] or "",
                    b["idx"],
                )
                candidates.append((rank, p, b, prox))
        candidates.sort(key=lambda row: row[0])

        for _, p, b, prox in candidates:
            if p["idx"] in primary_used or b["idx"] in blind_used:
                continue
            primary_used.add(p["idx"])
            blind_used.add(b["idx"])
            if p["direction"] == b["direction"]:
                matched.append({
                    "primary_claim_id": p["claim_id"],
                    "blind_claim_id": b["claim_id"],
                    "finding_key": fkey,
                    "direction": p["direction"],
                    "locator_proximity": prox,
                    "primary": p["raw"],
                    "blind": b["raw"],
                    "_order": (p["idx"], b["idx"]),
                })
            else:
                direction_conflicts.append({
                    "primary_claim_id": p["claim_id"],
                    "blind_claim_id": b["claim_id"],
                    "finding_key": fkey,
                    "primary_direction": p["direction"],
                    "blind_direction": b["direction"],
                    "locator_proximity": prox,
                    "primary": p["raw"],
                    "blind": b["raw"],
                    "_order": (p["idx"], b["idx"]),
                })

    matched.sort(key=lambda r: r.pop("_order"))
    direction_conflicts.sort(key=lambda r: r.pop("_order"))

    primary_only = [
        {
            "claim_id": p["claim_id"],
            "finding_key": p["finding_key"],
            "direction": p["direction"],
            "claim": p["raw"],
        }
        for p in primary_norm
        if p["idx"] not in primary_used
    ]
    blind_only = [
        {
            "claim_id": b["claim_id"],
            "finding_key": b["finding_key"],
            "direction": b["direction"],
            "claim": b["raw"],
        }
        for b in blind_norm
        if b["idx"] not in blind_used
    ]

    total_unique = len(matched) + len(direction_conflicts) + len(primary_only) + len(blind_only)
    recall = (len(matched) / len(blind_norm)) if blind_norm else 0.0
    omission_rate = (len(blind_only) / total_unique) if total_unique else 0.0

    paper_id = primary_doc.get("paper_id") or blind_doc.get("paper_id")
    summary = {
        "paper_id": paper_id,
        "primary_count": len(primary_norm),
        "blind_count": len(blind_norm),
        "matched": len(matched),
        "direction_conflicts": len(direction_conflicts),
        "primary_only": len(primary_only),
        "blind_only": len(blind_only),
        "total_unique_findings": total_unique,
        "recall": recall,
        "omission_rate": omission_rate,
    }
    return {
        "matched": matched,
        "direction_conflicts": direction_conflicts,
        "primary_only": primary_only,
        "blind_only": blind_only,
        "summary": summary,
    }


def compare_claims_files(primary_claims_path: Path, blind_claims_path: Path) -> dict[str, Any]:
    """Load primary and blind claims.yaml files and compare them."""
    return compare_claim_sets(load_claims_yaml(primary_claims_path), load_claims_yaml(blind_claims_path))


def _count_field(src: dict[str, Any], key: str, default: int | None = None) -> int:
    if key not in src:
        if default is not None:
            return default
        raise BlindPassError(f"comparison entry missing required field {key!r}")
    val = src[key]
    if isinstance(val, list):
        return len(val)
    if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
        return val
    raise BlindPassError(f"comparison field {key!r} must be a non-negative int or list")


def _valid_int_id(val: Any, label: str) -> int:
    if not isinstance(val, int) or isinstance(val, bool) or val <= 0:
        raise BlindPassError(f"{label} must be a positive integer")
    return val


def aggregate_contributor_omissions(
    paper_comparisons: list[dict[str, Any]],
    *,
    min_papers: int = DEFAULT_MIN_PAPERS,
) -> dict[str, dict[str, Any]]:
    """Roll up per-contributor blind-pass omission counts across papers.

    Keys contributors by numeric GitHub user ID (`id:<int>`) while keeping the latest non-empty login
    as display label. Surfaces `omission_rate` (`blind_only / total_unique_findings`) only when
    `papers >= min_papers`; below threshold, `omission_rate` is `None`. Raises BlindPassError on
    invalid inputs, missing contributor/blind reader IDs, or self-comparisons.
    """
    if isinstance(min_papers, bool) or not isinstance(min_papers, int) or min_papers < 1:
        raise BlindPassError(f"min_papers must be an integer >= 1, got {min_papers!r}")

    rolled: dict[str, dict[str, Any]] = {}
    for idx, item in enumerate(paper_comparisons):
        if not isinstance(item, dict):
            raise BlindPassError(f"paper_comparisons[{idx}] must be a mapping")

        contributor = item.get("contributor")
        blind_login = (
            item.get("blind_contributor")
            if item.get("blind_contributor") is not None
            else item.get("reviewer")
        )
        contributor_id = item.get("contributor_id")
        blind_id = (
            item.get("blind_contributor_id")
            if item.get("blind_contributor_id") is not None
            else item.get("reviewer_id")
        )

        if contributor_id is None:
            raise BlindPassError(f"paper_comparisons[{idx}] missing required 'contributor_id'")
        if blind_id is None:
            raise BlindPassError(f"paper_comparisons[{idx}] missing required 'blind_contributor_id'")
        _valid_int_id(contributor_id, f"paper_comparisons[{idx}].contributor_id")
        _valid_int_id(blind_id, f"paper_comparisons[{idx}].blind_contributor_id")
        if contributor_id == blind_id:
            raise BlindPassError(
                f"paper_comparisons[{idx}]: blind reader id {blind_id} must differ from contributor_id {contributor_id}"
            )

        login: str | None = None
        if contributor is not None:
            if not isinstance(contributor, str) or not contributor.strip():
                raise BlindPassError(f"paper_comparisons[{idx}].contributor must be a non-empty string")
            login = contributor.strip()
        if blind_login is not None:
            if not isinstance(blind_login, str) or not blind_login.strip():
                raise BlindPassError(f"paper_comparisons[{idx}].blind_contributor must be a non-empty string")
            if login is not None and login.casefold() == blind_login.strip().casefold():
                raise BlindPassError(
                    f"paper_comparisons[{idx}]: blind reader {blind_login.strip()!r} must differ from contributor {login!r}"
                )

        key = f"id:{contributor_id}"

        source = item.get("comparison", item)
        if not isinstance(source, dict):
            raise BlindPassError(f"paper_comparisons[{idx}].comparison must be a mapping")
        summary = source.get("summary", source)
        if not isinstance(summary, dict):
            raise BlindPassError(f"paper_comparisons[{idx}].summary must be a mapping")

        n_matched = _count_field(summary, "matched")
        n_conflicts = _count_field(summary, "direction_conflicts", 0)
        n_primary_only = _count_field(summary, "primary_only", 0)
        n_blind_only = _count_field(summary, "blind_only")
        if "total_unique_findings" in summary:
            n_total = _count_field(summary, "total_unique_findings")
        else:
            n_total = n_matched + n_conflicts + n_primary_only + n_blind_only

        row = rolled.setdefault(
            key,
            {
                "contributor": login,
                "contributor_id": contributor_id,
                "papers": 0,
                "matched": 0,
                "direction_conflicts": 0,
                "primary_only": 0,
                "blind_only": 0,
                "total_unique_findings": 0,
                "omission_rate": None,
            },
        )
        if login is not None:
            row["contributor"] = login
        row["papers"] += 1
        row["matched"] += n_matched
        row["direction_conflicts"] += n_conflicts
        row["primary_only"] += n_primary_only
        row["blind_only"] += n_blind_only
        row["total_unique_findings"] += n_total

    for row in rolled.values():
        if row["papers"] >= min_papers:
            total = row["total_unique_findings"]
            row["omission_rate"] = (row["blind_only"] / total) if total else 0.0
        else:
            row["omission_rate"] = None

    return dict(sorted(rolled.items(), key=lambda kv: kv[0]))


def render_comparison(result: dict[str, Any]) -> str:
    """Render a compact plain-text summary of a blind second-pass comparison."""
    s = result["summary"]
    lines = [
        f"Primary claims:        {s['primary_count']}",
        f"Blind claims:          {s['blind_count']}",
        f"Matched:               {s['matched']}",
        f"Direction conflicts:   {s['direction_conflicts']}",
        f"Primary only:          {s['primary_only']}",
        f"Blind only (omitted):  {s['blind_only']}",
        f"Total unique findings: {s['total_unique_findings']}",
        f"Recall:                {s['recall']:.4f}",
        f"Omission rate:         {s['omission_rate']:.4f}",
    ]
    return "\n".join(lines)
