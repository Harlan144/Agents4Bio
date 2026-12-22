"""Export JSON/YAML loading, schema validation, and papers metadata indexing for `web/build.py`."""

from __future__ import annotations

from datetime import datetime, timezone
import functools
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

from jsonschema import Draft202012Validator
import yaml


def _load_site_common() -> Any:
    import hashlib

    target_path = Path(__file__).resolve().with_name("site_common.py")
    resolved_target = target_path.resolve()
    pkg_cached = sys.modules.get("web.site_common")
    if pkg_cached is not None:
        pkg_file = getattr(pkg_cached, "__file__", None)
        if pkg_file and Path(pkg_file).resolve() == resolved_target:
            return pkg_cached
    mod_key = hashlib.sha256(str(resolved_target).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_site_common_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(mod_name, target_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {target_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_sc = _load_site_common()
_ensure_src_on_path = _sc._ensure_src_on_path
_repo_root = _sc._repo_root
_safe_entry_rel = _sc._safe_entry_rel
_safe_https_url = _sc._safe_https_url

AGENT_TOOLS = _sc.AGENT_TOOLS
DEMO_PAPER_IDS = _sc.DEMO_PAPER_IDS
DEPTH_LABELS = _sc.DEPTH_LABELS
DOI_RE = _sc.DOI_RE
GITHUB_REPO_RE = _sc.GITHUB_REPO_RE
LEADERBOARD_EXCLUDED_CONTRIBUTORS = _sc.LEADERBOARD_EXCLUDED_CONTRIBUTORS
MODEL_FAMILIES = _sc.MODEL_FAMILIES
OBSERVED_IN_DISEASE_LABEL = _sc.OBSERVED_IN_DISEASE_LABEL
PLAIN_JSON_FILE_RE = _sc.PLAIN_JSON_FILE_RE
PLAYBOOK_TEXT_ENDPOINTS = _sc.PLAYBOOK_TEXT_ENDPOINTS
_KNOWN_MODEL_BY_KEY = _sc._KNOWN_MODEL_BY_KEY


def _load_json_strict(path: Path) -> Any:
    if not path.is_file():
        raise FileNotFoundError(f"required JSON file not found: {path}")
    raw = path.read_text(encoding="utf-8")
    saw_nonfinite = False

    def _flag_nonfinite(_token: str) -> float:
        nonlocal saw_nonfinite
        saw_nonfinite = True
        return 0.0

    def _check_float_token(token: str) -> float:
        val = float(token)
        if not math.isfinite(val):
            nonlocal saw_nonfinite
            saw_nonfinite = True
        return val

    data = json.loads(raw, parse_constant=_flag_nonfinite, parse_float=_check_float_token)
    if saw_nonfinite:
        _check_finite(json.loads(raw), path.name)
    return data


def _check_finite(obj: Any, where: str) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError(f"{where} is not a finite number; a page cannot show it")
    if isinstance(obj, dict):
        for k, v in obj.items():
            _check_finite(v, f"{where}.{k}")
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            _check_finite(item, f"{where}[{idx}]")


def _load_source_licence_table(repo_root: Path) -> dict[str, dict[str, str]]:
    _ensure_src_on_path(repo_root)
    from a4b.site import _source_table

    return _source_table() | {"project": {"licence_layer": "open_core"}}


@functools.lru_cache(maxsize=8)
def _cached_export_validator_pair(schema_path_str: str) -> tuple[Any, Any]:
    _ensure_src_on_path(Path(schema_path_str).parents[2])
    from a4b.schema_validator import compile_fast_schema_check

    schema = json.loads(Path(schema_path_str).read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    val = Draft202012Validator(schema)
    return val, compile_fast_schema_check(val, finite_numbers=False)


def _export_validator(repo_root: Path) -> Any:
    schema_path = (repo_root / "src" / "a4b" / "site_export.schema.json").resolve()
    return _cached_export_validator_pair(str(schema_path))[0]


def _fast_schema_iter_errors(validator: Any, fast_check: Any, doc: Any) -> list[Any]:
    if fast_check(doc):
        return []
    return sorted(validator.iter_errors(doc), key=lambda err: list(err.absolute_path))


def _validate_claims_map_doc(cm_doc: Any, repo_root: Path, label: str = "claims_map.json") -> dict[str, Any]:
    validator, fast_check = _sub_schema_validator_pair(repo_root, "claimsMap")
    errs = _fast_schema_iter_errors(validator, fast_check, cm_doc)
    if errs:
        first = errs[0]
        loc = ".".join(str(p) for p in first.absolute_path) or "<root>"
        raise ValueError(f"{label} failed claimsMap schema at {loc}: {first.message}")

    node_ids = {n["id"] for n in cm_doc["nodes"]}
    if len(node_ids) != len(cm_doc["nodes"]):
        raise ValueError(f"{label} contains duplicate node IDs")

    for idx, lk in enumerate(cm_doc["links"]):
        if lk["source"] not in node_ids or lk["target"] not in node_ids:
            raise ValueError(f"{label} links[{idx}] references unknown node endpoint")
        for p in lk["papers"]:
            pid = str(p["paper_id"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")

    for lo in cm_doc["left_out"]:
        pid = str(lo["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"{label} left_out contains demo paper {pid!r}")

    cnt = cm_doc["counts"]
    if (
        cnt["nodes"] != len(cm_doc["nodes"])
        or cnt["links"] != len(cm_doc["links"])
        or cnt["edge"] != sum(1 for lk in cm_doc["links"] if lk["status"] == "edge")
        or cnt["claim"] != sum(1 for lk in cm_doc["links"] if lk["status"] == "claim")
        or cnt["left_out"] != len(cm_doc["left_out"])
    ):
        raise ValueError(f"{label} counts disagree with nodes/links/left_out arrays")

    two_paper_edges = cm_doc.get("two_paper_edges")
    if two_paper_edges is not None:
        if "two_paper_edges" in cnt and cnt["two_paper_edges"] != len(two_paper_edges):
            raise ValueError(f"{label} counts['two_paper_edges'] disagrees with two_paper_edges array")
        for idx, tpe in enumerate(two_paper_edges):
            if tpe["source"] not in node_ids or tpe["target"] not in node_ids:
                raise ValueError(f"{label} two_paper_edges[{idx}] references unknown node endpoint")
            for pid in tpe["paper_ids"]:
                if str(pid) in DEMO_PAPER_IDS or str(pid).startswith("PMC_DEMO"):
                    raise ValueError(f"{label} two_paper_edges[{idx}] contains demo paper {pid!r}")

    return cm_doc


@functools.lru_cache(maxsize=32)
def _cached_sub_schema_validator_pair(schema_path_str: str, def_name: str) -> tuple[Any, Any]:
    _ensure_src_on_path(Path(schema_path_str).parents[2])
    from a4b.schema_validator import compile_fast_schema_check

    raw = json.loads(Path(schema_path_str).read_text(encoding="utf-8"))
    sub_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": raw["$defs"],
        "$ref": f"#/$defs/{def_name}",
    }
    Draft202012Validator.check_schema(sub_schema)
    val = Draft202012Validator(sub_schema)
    return val, compile_fast_schema_check(val, finite_numbers=False)


def _sub_schema_validator_pair(repo_root: Path, def_name: str) -> tuple[Any, Any]:
    schema_path = (repo_root / "src" / "a4b" / "site_export.schema.json").resolve()
    return _cached_sub_schema_validator_pair(str(schema_path), def_name)


def _sub_schema_validator(repo_root: Path, def_name: str) -> Any:
    return _sub_schema_validator_pair(repo_root, def_name)[0]


def _points_validator(repo_root: Path) -> Any:
    return _sub_schema_validator(repo_root, "contributorPoints")


_PROFILE_COUNT_FIELDS = (
    "papers",
    "claims",
    "reviews",
    "reruns",
    "points",
    "planted_checks",
    "planted_caught",
    "review_shared_claims",
    "review_agreed_claims",
    "checked",
    "agrees",
    "different_form",
    "overclaim",
    "conflicts",
    "conflicts_reviews_differ",
    "cannot_check",
    "data_checked",
    "data_agreed",
    "data_disagreed",
    "data_not_comparable",
)


def _check_non_negative_int(val: Any, where: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{where} must be a non-negative integer, got {val!r}")
    return val


def _validate_contributors_doc(doc: Any, repo_root: Path, label: str = "contributors.json") -> dict[str, Any]:
    validator, fast_check = _sub_schema_validator_pair(repo_root, "contributorProfiles")
    errs = _fast_schema_iter_errors(validator, fast_check, doc)
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed contributorProfiles schema at {loc}: {first_err.message}")

    _ensure_src_on_path(repo_root)
    from a4b.blind_pass import DEFAULT_MIN_PAPERS as BLIND_PASS_MIN_PAPERS

    seen: set[str] = set()
    for idx, prof in enumerate(doc["contributors"]):
        contrib = prof["contributor"]
        if contrib == "demo_seed":
            raise ValueError(f"{label} contains demo contributor 'demo_seed', which must never reach the site")
        if not contrib.isprintable() or contrib.strip() != contrib:
            raise ValueError(f"{label} contributors[{idx}].contributor must be printable and trimmed")
        cf = contrib.casefold()
        if cf == "no contributor recorded":
            raise ValueError(f"{label} contributors[{idx}].contributor matches reserved label")
        if cf in seen:
            raise ValueError(f"{label} contains duplicate contributor {contrib!r}")
        seen.add(cf)
        for field in _PROFILE_COUNT_FIELDS:
            _check_non_negative_int(prof[field], f"{label} contributors[{idx}].{field}")
        for opt_field in ("data_yamls", "dataset_specs", "sample_sheet_audits"):
            _check_non_negative_int(prof.get(opt_field, 0), f"{label} contributors[{idx}].{opt_field}")
        for opt_field in ("blind_passes_audited", "claims_missed", "claims_total_union"):
            if opt_field in prof:
                _check_non_negative_int(prof[opt_field], f"{label} contributors[{idx}].{opt_field}")
        bp_audited = int(prof.get("blind_passes_audited", 0))
        bp_missed = int(prof.get("claims_missed", 0))
        bp_union = int(prof.get("claims_total_union", 0))
        if bp_missed > bp_union:
            raise ValueError(
                f"{label} contributors[{idx}].claims_missed ({bp_missed}) exceeds claims_total_union ({bp_union})"
            )
        if bp_audited == 0 and (bp_missed != 0 or bp_union != 0 or prof.get("omission_rate") is not None):
            raise ValueError(
                f"{label} contributors[{idx}] has blind_passes_audited == 0 with non-zero blind pass counts or omission_rate"
            )
        if bp_audited > 0:
            if bp_audited >= BLIND_PASS_MIN_PAPERS:
                om_rate = prof.get("omission_rate")
                if isinstance(om_rate, bool) or not isinstance(om_rate, (int, float)) or not math.isfinite(float(om_rate)):
                    raise ValueError(
                        f"{label} contributors[{idx}].omission_rate must be a finite number once blind_passes_audited >= {BLIND_PASS_MIN_PAPERS}"
                    )
                expected_rate = (bp_missed / bp_union) if bp_union > 0 else 0.0
                if abs(float(om_rate) - expected_rate) > 1e-9:
                    raise ValueError(
                        f"{label} contributors[{idx}].omission_rate ({om_rate}) disagrees with claims_missed/claims_total_union ({expected_rate})"
                    )
            elif prof.get("omission_rate") is not None:
                raise ValueError(
                    f"{label} contributors[{idx}].omission_rate must be null when blind_passes_audited ({bp_audited}) < {BLIND_PASS_MIN_PAPERS}"
                )
        counted_papers = sum(
            1
            for entry in prof["entries"]
            if int(entry.get("claims", 0)) > 0 or int(entry.get("open_questions", 0)) == 0
        )
        if prof["papers"] != counted_papers:
            raise ValueError(
                f"{label} contributors[{idx}].papers ({prof['papers']}) disagrees with counted entries ({counted_papers})"
            )
        if (
            prof["papers"] == 0
            and int(prof.get("data_yamls", 0)) == 0
            and int(prof.get("dataset_specs", 0)) == 0
            and prof["reviews"] == 0
            and int(prof.get("sample_sheet_audits", 0)) == 0
            and prof["reruns"] == 0
            and prof["planted_checks"] == 0
            and int(prof.get("open_questions", 0)) == 0
            and bp_audited == 0
        ):
            raise ValueError(f"{label} contributors[{idx}] has no papers, reviews, reruns or planted checks")
        if prof["planted_caught"] > prof["planted_checks"]:
            raise ValueError(
                f"{label} contributors[{idx}].planted_caught ({prof['planted_caught']}) exceeds "
                f"planted_checks ({prof['planted_checks']})"
            )
        if prof["checked"] != prof["agrees"] + prof["different_form"] + prof["conflicts"] + prof["conflicts_reviews_differ"]:
            raise ValueError(
                f"{label} contributors[{idx}].checked ({prof['checked']}) disagrees with agrees + different_form + conflicts "
                "+ conflicts_reviews_differ"
            )
        if prof["review_agreed_claims"] > prof["review_shared_claims"]:
            raise ValueError(
                f"{label} contributors[{idx}].review_agreed_claims ({prof['review_agreed_claims']}) exceeds "
                f"review_shared_claims ({prof['review_shared_claims']})"
            )
        if prof["overclaim"] > prof["different_form"]:
            raise ValueError(
                f"{label} contributors[{idx}].overclaim ({prof['overclaim']}) exceeds different_form ({prof['different_form']})"
            )
        if prof["data_checked"] != prof["data_agreed"] + prof["data_disagreed"] + prof["data_not_comparable"]:
            raise ValueError(
                f"{label} contributors[{idx}].data_checked ({prof['data_checked']}) disagrees with "
                "data_agreed + data_disagreed + data_not_comparable"
            )
        for entry in prof["entries"]:
            pid = str(entry["paper_id"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")
            if entry["entry_rel"] is not None and _safe_entry_rel(entry["entry_rel"]) is None:
                raise ValueError(f"{label} contains unsafe entry_rel {entry['entry_rel']!r}")
    return doc


def _validate_paper_reviews_doc(doc: Any, repo_root: Path, label: str = "reviews.json") -> dict[str, Any]:
    validator, fast_check = _sub_schema_validator_pair(repo_root, "paperReviews")
    errs = _fast_schema_iter_errors(validator, fast_check, doc)
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed paperReviews schema at {loc}: {first_err.message}")
    _ensure_src_on_path(repo_root)
    from a4b.reviews import SUPPORT_VERDICTS

    seen: set[str] = set()
    for idx, paper in enumerate(doc["papers"]):
        pid = str(paper["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"{label} contains demo paper {pid!r}, which must never reach the site")
        if pid in seen:
            raise ValueError(f"{label} contains duplicate paper {pid!r}")
        seen.add(pid)
        paper_files = {r["file"] for r in paper["reviews"]}
        for claim in paper["claims"]:
            claim_files = [r["file"] for r in claim["reviews"]]
            if len(set(claim_files)) != len(claim_files):
                raise ValueError(
                    f"{label} papers[{idx}] claim {claim['claim_id']!r} has more than one verdict from one review file"
                )
            if not set(claim_files) <= paper_files:
                raise ValueError(
                    f"{label} papers[{idx}] claim {claim['claim_id']!r} has a verdict from a file the paper's reviews "
                    "do not list"
                )
            verdicts = {r["verdict"] for r in claim["reviews"]}
            differ = bool(verdicts & set(SUPPORT_VERDICTS)) and "conflicts" in verdicts
            if claim["reviews_differ"] != differ:
                raise ValueError(
                    f"{label} papers[{idx}] claim {claim['claim_id']!r}: reviews_differ is {claim['reviews_differ']} "
                    "but its verdicts say otherwise"
                )
        if paper["claims_reviews_differ"] != sum(c["reviews_differ"] for c in paper["claims"]):
            raise ValueError(
                f"{label} papers[{idx}].claims_reviews_differ ({paper['claims_reviews_differ']}) disagrees with its claims"
            )
    return doc


def _validate_quests_doc(doc: Any, repo_root: Path, label: str = "quests.json") -> dict[str, Any]:
    validator, fast_check = _sub_schema_validator_pair(repo_root, "questsSummary")
    errs = _fast_schema_iter_errors(validator, fast_check, doc)
    if errs:
        first_err = errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed questsSummary schema at {loc}: {first_err.message}")
    quests_list = doc["quests"]
    counts = doc["counts"]
    if int(counts["total"]) != len(quests_list):
        raise ValueError(f"{label} counts.total ({counts['total']}) disagrees with quests length ({len(quests_list)})")
    for status_name in ("active", "completed", "archived"):
        actual = sum(1 for q in quests_list if q["status"] == status_name)
        if int(counts[status_name]) != actual:
            raise ValueError(f"{label} counts.{status_name} ({counts[status_name]}) disagrees with quests ({actual})")
    excl_cf = frozenset(h.casefold() for h in LEADERBOARD_EXCLUDED_CONTRIBUTORS)
    seen_slugs: set[str] = set()
    for idx, q in enumerate(quests_list):
        slug = q["slug"]
        if slug.casefold() in seen_slugs:
            raise ValueError(f"{label} contains duplicate quest slug {slug!r}")
        seen_slugs.add(slug.casefold())
        if len(q["pmcids"]) != len(q["targets"]) or [t["pmcid"] for t in q["targets"]] != q["pmcids"]:
            raise ValueError(f"{label} quests[{idx}] targets do not match pmcids")
        completed = int(q["completed"])
        total = int(q["total"])
        entered_count = int(q["entered_count"])
        pct = float(q["pct"])
        status = q["status"]
        if total > len(q["targets"]):
            raise ValueError(f"{label} quests[{idx}] total ({total}) exceeds target count ({len(q['targets'])})")
        if completed > total:
            raise ValueError(f"{label} quests[{idx}] completed ({completed}) exceeds total ({total})")
        if entered_count > len(q["targets"]):
            raise ValueError(f"{label} quests[{idx}] entered_count ({entered_count}) exceeds targets ({len(q['targets'])})")
        expected_pct = round(100.0 * completed / total, 1) if total > 0 else 0.0
        if abs(pct - expected_pct) > 0.05:
            raise ValueError(f"{label} quests[{idx}] pct ({pct}) disagrees with {completed}/{total} ({expected_pct})")
        if status == "completed" and (completed != total or abs(pct - 100.0) > 0.05):
            raise ValueError(f"{label} quests[{idx}] completed quest must have completed == total and pct == 100")
        if status == "active" and q.get("completed_at") is not None:
            raise ValueError(f"{label} quests[{idx}] active quest must not have completed_at")
        if status == "completed" and "completed_at" in q:
            cat = q["completed_at"]
            if not isinstance(cat, str) or not cat.strip():
                raise ValueError(f"{label} quests[{idx}] completed quest has empty completed_at")
        seen_wall_cf: set[str] = set()
        for w_row in q["completed_by"]:
            w_cf = w_row["contributor"].casefold()
            if w_cf in excl_cf:
                raise ValueError(f"{label} quests[{idx}] completed_by contains excluded maintainer {w_row['contributor']!r}")
            if w_cf in seen_wall_cf:
                raise ValueError(f"{label} quests[{idx}] completed_by contains duplicate {w_row['contributor']!r}")
            seen_wall_cf.add(w_cf)
        for t in q["targets"]:
            pid = str(t["pmcid"])
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{label} quests[{idx}] contains demo paper {pid!r}, which must never reach the site")
            if t["entry_rel"] is not None and _safe_entry_rel(t["entry_rel"]) is None:
                raise ValueError(f"{label} quests[{idx}] contains unsafe entry_rel {t['entry_rel']!r}")
            if _safe_https_url(t["url"]) is None:
                raise ValueError(f"{label} quests[{idx}] contains unsafe target url {t['url']!r}")
    return doc


def _validate_points_doc(pts_doc: Any, repo_root: Path, label: str = "points.json") -> dict[str, Any]:
    validator, fast_check = _sub_schema_validator_pair(repo_root, "contributorPoints")
    points_errs = _fast_schema_iter_errors(validator, fast_check, pts_doc)
    if points_errs:
        first_err = points_errs[0]
        loc = ".".join(str(p) for p in first_err.absolute_path) or "<root>"
        raise ValueError(f"{label} failed contributorPoints schema at {loc}: {first_err.message}")

    _ensure_src_on_path(repo_root)

    weights = pts_doc["weights"]
    w_paper = _check_non_negative_int(weights["paper"], f"{label} weights.paper")
    w_full_cov = _check_non_negative_int(
        weights["paper_full_coverage"], f"{label} weights.paper_full_coverage"
    )
    w_claim = _check_non_negative_int(weights["claim"], f"{label} weights.claim")
    w_data_yaml = _check_non_negative_int(weights["data_yaml"], f"{label} weights.data_yaml")
    w_dataset_spec = _check_non_negative_int(weights["dataset_spec"], f"{label} weights.dataset_spec")
    w_review = _check_non_negative_int(weights["review"], f"{label} weights.review")
    w_sample_audit = _check_non_negative_int(
        weights["sample_sheet_audit"], f"{label} weights.sample_sheet_audit"
    )
    w_rerun = _check_non_negative_int(weights["rerun"], f"{label} weights.rerun")
    claim_divisor = _check_non_negative_int(pts_doc["claim_divisor"], f"{label} claim_divisor")
    if claim_divisor < 1:
        raise ValueError(f"{label} claim_divisor must be >= 1, got {claim_divisor}")
    rows = pts_doc["rows"]
    seen_contributors: set[str | None] = set()

    for idx, r in enumerate(rows):
        contrib = r["contributor"]
        if contrib == "demo_seed":
            raise ValueError(f"{label} contains demo contributor 'demo_seed', which must never reach the site")
        if contrib in seen_contributors:
            raise ValueError(f"{label} contains duplicate contributor {contrib!r}")
        if contrib is not None:
            if not contrib.isprintable():
                raise ValueError(f"{label} rows[{idx}].contributor contains non-printable characters")
            if contrib.casefold() == "no contributor recorded":
                raise ValueError(f"{label} rows[{idx}].contributor matches reserved label 'No contributor recorded'")
            if any(prev is not None and prev != contrib and prev.casefold() == contrib.casefold() for prev in seen_contributors):
                raise ValueError(f"{label} contains case-variant duplicate contributor {contrib!r}")
            if contrib.strip() != contrib:
                raise ValueError(f"{label} rows[{idx}].contributor must be trimmed")
            if r["contributor_label"] != contrib:
                raise ValueError(f"{label} rows[{idx}].contributor_label disagrees with contributor")
        elif r["contributor_label"] != "No contributor recorded":
            raise ValueError(f"{label} rows[{idx}].contributor_label must be 'No contributor recorded' when contributor is null")
        seen_contributors.add(contrib)
        n_papers = _check_non_negative_int(r["papers"], f"{label} rows[{idx}].papers")
        n_full_cov = _check_non_negative_int(
            r["full_coverage_papers"], f"{label} rows[{idx}].full_coverage_papers"
        )
        n_claims = _check_non_negative_int(r["claims"], f"{label} rows[{idx}].claims")
        _check_non_negative_int(r.get("open_questions", 0), f"{label} rows[{idx}].open_questions")
        scored_claims = n_claims
        n_data_yamls = _check_non_negative_int(r.get("data_yamls", 0), f"{label} rows[{idx}].data_yamls")
        n_dataset_specs = _check_non_negative_int(r.get("dataset_specs", 0), f"{label} rows[{idx}].dataset_specs")
        n_reviews = _check_non_negative_int(r["reviews"], f"{label} rows[{idx}].reviews")
        n_sample_audits = _check_non_negative_int(
            r.get("sample_sheet_audits", 0), f"{label} rows[{idx}].sample_sheet_audits"
        )
        n_reruns = _check_non_negative_int(r["reruns"], f"{label} rows[{idx}].reruns")
        n_points = _check_non_negative_int(r["points"], f"{label} rows[{idx}].points")
        if n_full_cov > n_papers:
            raise ValueError(
                f"{label} rows[{idx}] has full_coverage_papers={n_full_cov} exceeding papers={n_papers}"
            )
        if n_papers == 0 and n_claims != 0:
            raise ValueError(f"{label} rows[{idx}] has {n_claims} claims with 0 papers")
        if n_claims == 0 and n_full_cov != 0:
            raise ValueError(
                f"{label} rows[{idx}] has full_coverage_papers={n_full_cov} with 0 claims"
            )
        extra_pts = (
            n_data_yamls * w_data_yaml
            + n_dataset_specs * w_dataset_spec
            + n_reviews * w_review
            + n_sample_audits * w_sample_audit
            + n_reruns * w_rerun
        )
        claim_pts = (scored_claims // claim_divisor) * w_claim
        full_cov_pts = n_full_cov * w_full_cov
        if scored_claims == 0:
            if n_points != extra_pts:
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected {extra_pts} "
                    f"from weights {pts_doc['weights']!r} and claim_divisor {claim_divisor}"
                )
        elif n_papers == 1:
            expected_pts = w_paper + full_cov_pts + claim_pts + extra_pts
            if n_points != expected_pts:
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected {expected_pts} "
                    f"from weights {pts_doc['weights']!r} and claim_divisor {claim_divisor}"
                )
        else:
            k_min = max(1, n_full_cov)
            k_max = min(n_papers, scored_claims)
            paper_pts = n_points - full_cov_pts - claim_pts - extra_pts
            achievable = (
                paper_pts == 0
                if w_paper == 0
                else (paper_pts >= 0 and paper_pts % w_paper == 0 and k_min <= (paper_pts // w_paper) <= k_max)
            )
            if not achievable:
                min_pts = k_min * w_paper + full_cov_pts + claim_pts + extra_pts
                max_pts = k_max * w_paper + full_cov_pts + claim_pts + extra_pts
                raise ValueError(
                    f"{label} rows[{idx}].points is {r['points']}, expected between {min_pts} and {max_pts} "
                    f"(step {w_paper}) from weights {pts_doc['weights']!r} and claim_divisor {claim_divisor}"
                )

    expected_order = sorted(
        rows,
        key=lambda r: (
            -int(r["points"]),
            r["contributor"] is None,
            (r["contributor"] or "").casefold(),
        ),
    )
    if rows != expected_order:
        raise ValueError(f"{label} rows are not sorted by points descending then contributor name")

    cnt = pts_doc["counts"]
    if (
        cnt["contributors"] != len(rows)
        or cnt["papers"] != sum(int(r["papers"]) for r in rows)
        or cnt["full_coverage_papers"] != sum(int(r["full_coverage_papers"]) for r in rows)
        or cnt["claims"] != sum(int(r["claims"]) for r in rows)
        or cnt.get("data_yamls", 0) != sum(int(r.get("data_yamls", 0)) for r in rows)
        or cnt.get("dataset_specs", 0) != sum(int(r.get("dataset_specs", 0)) for r in rows)
        or cnt["reviews"] != sum(int(r["reviews"]) for r in rows)
        or cnt.get("sample_sheet_audits", 0) != sum(int(r.get("sample_sheet_audits", 0)) for r in rows)
        or cnt["reruns"] != sum(int(r["reruns"]) for r in rows)
        or cnt["points"] != sum(int(r["points"]) for r in rows)
    ):
        raise ValueError(f"{label} counts disagree with rows")

    return pts_doc


def _check_layers_and_sources(
    obj: Any,
    allowed_layers: tuple[str, ...],
    source_table: dict[str, dict[str, str]],
    path: str,
) -> None:
    if isinstance(obj, dict):
        for key in ("layer", "licence_layer"):
            if key in obj:
                val = obj[key]
                if val not in allowed_layers:
                    raise ValueError(
                        f"{path}.{key} is {val!r}; only {list(allowed_layers)} may reach a page or count"
                    )
        for key in ("layers", "licence_layers"):
            if key in obj and isinstance(obj[key], list):
                for idx, val in enumerate(obj[key]):
                    if val not in allowed_layers:
                        raise ValueError(
                            f"{path}.{key}[{idx}] is {val!r}; only {list(allowed_layers)} may reach a page or count"
                        )
        if (
            "source" in obj
            and isinstance(obj["source"], str)
            and not ("target" in obj and "source_name" not in obj)
        ):
            src = obj["source"]
            if src not in source_table:
                raise ValueError(f"{path}.source {src!r} is missing from open_targets_sources.tsv")
            src_layer = source_table[src]["licence_layer"]
            if src_layer not in allowed_layers:
                raise ValueError(
                    f"{path}.source {src!r} belongs to layer {src_layer!r}; only {list(allowed_layers)} may be shown"
                )
        for k, v in obj.items():
            _check_layers_and_sources(v, allowed_layers, source_table, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_layers_and_sources(item, allowed_layers, source_table, f"{path}[{idx}]")


def _strip_real_paper_quotes(disease_doc: dict[str, Any]) -> dict[str, Any]:
    """Remove any verbatim quote fields from real exported paper claims so none can ever render."""
    cleaned = dict(disease_doc)
    cleaned["claims"] = [
        {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
        for c in disease_doc.get("claims", [])
    ]
    if "open_questions" in disease_doc:
        cleaned["open_questions"] = [
            {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
            for c in disease_doc.get("open_questions", [])
        ]
    if "gene_only_claims" in disease_doc:
        cleaned["gene_only_claims"] = [
            {k: v for k, v in c.items() if k not in ("quote", "quote_withheld")}
            for c in disease_doc.get("gene_only_claims", [])
        ]
    return cleaned


def _extract_disease_open_questions(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect per-disease open questions from exported disease files."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        for oq in d_doc.get("open_questions", []):
            rows.append(
                {
                    "disease_id": did,
                    "disease_name": dname,
                    "claim_id": oq["claim_id"],
                    "paper_id": oq["paper_id"],
                    "sentence": oq["sentence"],
                    "where": oq.get("where") or "not recorded",
                }
            )
    return rows


def _extract_disease_context_claims(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect graded context.disease_state links from exported disease files."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        claims_by_id = {c["claim_id"]: c for c in d_doc.get("claims", [])}
        for dc in d_doc.get("disease_context_claims", []):
            claim = claims_by_id.get(dc["claim_id"], {})
            rows.append(
                {
                    "disease_id": did,
                    "disease_name": dname,
                    "claim_id": dc["claim_id"],
                    "paper_id": dc["paper_id"],
                    "sentence": claim.get("sentence") or dc["claim_id"],
                    "grade": dc["grade"],
                    "grade_label": dc["grade_label"],
                    "disease_match": dc["disease_match"],
                    "disease_match_label": dc["disease_match_label"],
                    "matched_label": dc.get("matched_label"),
                    "link_type_label": dc["link_type_label"],
                }
            )
    return rows


def _extract_gene_only_claims(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect weaker gene-only links (no disease on record) from exported disease files."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        for go in d_doc.get("gene_only_claims", []):
            rows.append(
                {
                    "disease_id": did,
                    "disease_name": dname,
                    "claim_id": go["claim_id"],
                    "paper_id": go["paper_id"],
                    "human_gene_id": go["human_gene_id"],
                    "human_gene_symbol": go["human_gene_symbol"],
                    "sentence": go["sentence"],
                    "disease_link": go["disease_link"],
                    "disease_link_label": go["disease_link_label"],
                    "grade_label": go["grade_label"],
                    "claim_status_label": go.get("claim_status_label") or "",
                    "paper_retracted": bool(go.get("paper_retracted")),
                    "source_names": [s["source_name"] for s in go.get("sources", [])],
                }
            )
    return rows


def _extract_observed_disease_edges(diseases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Collect disease-page map edges carrying `observed: true` with their plain-language explanation."""
    rows: list[dict[str, Any]] = []
    for d_doc in diseases:
        dname = d_doc["disease"]["name"]
        did = d_doc["disease"]["id"]
        nodes_by_id = {n["id"]: n for n in d_doc.get("map", {}).get("nodes", [])}
        claims_by_id = {c["claim_id"]: c for c in d_doc.get("claims", [])}
        for ed in d_doc.get("map", {}).get("edges", []):
            if ed.get("observed") is True:
                src_node = nodes_by_id.get(ed["source"], {"label": ed["source"]})
                tgt_node = nodes_by_id.get(ed["target"], {"label": ed["target"]})
                cids = list(ed.get("claim_ids") or [])
                claim_sentences = [
                    claims_by_id[cid]["sentence"]
                    for cid in cids
                    if cid in claims_by_id
                ]
                rows.append(
                    {
                        "disease_id": did,
                        "disease_name": dname,
                        "source_label": src_node.get("label", ed["source"]),
                        "target_label": tgt_node.get("label", ed["target"]),
                        "direction": ed.get("direction") or "not_stated",
                        "claim_ids": cids,
                        "sentences": claim_sentences,
                        "plain_label": OBSERVED_IN_DISEASE_LABEL,
                        **(
                            {
                                "disease_match": ed["disease_match"],
                                "disease_match_label": ed.get("disease_match_label"),
                            }
                            if ed.get("disease_match")
                            else {}
                        ),
                    }
                )
    return rows


def _normalize_paper_doi(raw_doi: Any, raw_url: Any = None) -> str | None:
    if isinstance(raw_doi, str):
        clean = re.sub(r"(?i)^(?:https?://(?:dx\.)?doi\.org/|doi:)", "", raw_doi.strip()).strip()
        if clean and DOI_RE.fullmatch(clean):
            return clean
    if isinstance(raw_url, str) and raw_url.startswith("https://doi.org/"):
        cand = raw_url[len("https://doi.org/") :].strip()
        if cand and DOI_RE.fullmatch(cand):
            return cand
    return None


def load_checked_export(
    export_dir: Path,
    repo_root: Path,
    claims_map_override: Path | None = None,
    *,
    papers_root: str | Path | None = None,
) -> dict[str, Any]:
    """Load and strictly validate `index.json`, every `<disease>.json`, and optional `claims_map.json`."""
    if not export_dir.is_dir():
        raise FileNotFoundError(f"export directory not found: {export_dir}")

    index_doc = _load_json_strict(export_dir / "index.json")
    if not isinstance(index_doc, dict) or index_doc.get("schema_version") != "0.1":
        raise ValueError("index.json must be an object with schema_version '0.1'")

    build_info = index_doc.get("build")
    if not isinstance(build_info, dict) or not isinstance(build_info.get("share_alike"), bool):
        raise ValueError("index.json missing valid build.share_alike boolean")

    share_alike = build_info["share_alike"]
    expected_layers = ["open_core", "share_alike"] if share_alike else ["open_core"]
    if build_info.get("layers") != expected_layers:
        raise ValueError(
            f"index.json build.layers is {build_info.get('layers')!r}; expected {expected_layers!r}"
        )
    allowed_layers: tuple[str, ...] = tuple(expected_layers)

    diseases_index = index_doc.get("diseases")
    if not isinstance(diseases_index, list) or not diseases_index:
        raise ValueError("index.json must list at least one exported disease")

    validator, fast_export_check = _cached_export_validator_pair(
        str((repo_root / "src" / "a4b" / "site_export.schema.json").resolve())
    )
    source_table = _load_source_licence_table(repo_root)

    expected_files = {"index.json"}
    diseases: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, item in enumerate(diseases_index):
        if not isinstance(item, dict):
            raise ValueError(f"index.json diseases[{idx}] must be an object")
        fname = item.get("file")
        if not isinstance(fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(fname) or fname == "index.json":
            raise ValueError(f"index.json diseases[{idx}].file {fname!r} is not a safe plain .json filename")
        d_path = (export_dir / fname).resolve()
        if d_path.parent != export_dir.resolve() or (export_dir / fname).is_symlink():
            raise ValueError(f"index.json diseases[{idx}].file {fname!r} must stay inside export_dir without symlinks")
        expected_files.add(fname)

        d_doc = _load_json_strict(d_path)
        schema_errs = _fast_schema_iter_errors(validator, fast_export_check, d_doc)
        if schema_errs:
            first = schema_errs[0]
            loc = ".".join(str(p) for p in first.absolute_path) or "<root>"
            raise ValueError(f"{fname} failed site_export.schema.json at {loc}: {first.message}")

        _check_layers_and_sources(d_doc, allowed_layers, source_table, fname)

        if d_doc["build"]["share_alike"] != share_alike or d_doc["build"]["layers"] != expected_layers:
            raise ValueError(f"{fname} build layers {d_doc['build']!r} disagree with index.json")

        did = d_doc["disease"]["id"]
        if did in seen_ids:
            raise ValueError(f"duplicate disease {did!r} in index.json")
        seen_ids.add(did)

        if (
            item.get("id") != did
            or item.get("name") != d_doc["disease"]["name"]
            or item.get("genes") != d_doc["stats"]["genes_associated"]
            or item.get("claims") != d_doc["stats"]["claims_from_papers"]
        ):
            raise ValueError(f"index.json summary for {fname} disagrees with {fname} contents")

        for p in d_doc.get("papers", []):
            pid = str(p.get("paper_id", ""))
            if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
                raise ValueError(f"{fname} contains demo paper {pid!r}, which must never reach the site")

        diseases.append(_strip_real_paper_quotes(d_doc))

    claims_map_doc: dict[str, Any] | None = None
    if "claims_map" in index_doc and index_doc["claims_map"] is not None:
        cm_fname = index_doc["claims_map"]
        if not isinstance(cm_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(cm_fname) or cm_fname == "index.json":
            raise ValueError(f"index.json claims_map {cm_fname!r} is not a safe plain .json filename")
        cm_path = (export_dir / cm_fname).resolve()
        if cm_path.parent != export_dir.resolve() or (export_dir / cm_fname).is_symlink():
            raise ValueError(f"index.json claims_map {cm_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(cm_fname)
        claims_map_doc = _validate_claims_map_doc(_load_json_strict(cm_path), repo_root, cm_fname)

    if claims_map_override is not None:
        if claims_map_override.is_symlink():
            raise ValueError("claims_map_override must not be a symlink")
        claims_map_doc = _validate_claims_map_doc(
            _load_json_strict(claims_map_override),
            repo_root,
            claims_map_override.name,
        )

    points_doc: dict[str, Any] | None = None
    if "points" in index_doc and index_doc["points"] is not None:
        pts_fname = index_doc["points"]
        if not isinstance(pts_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(pts_fname) or pts_fname == "index.json":
            raise ValueError(f"index.json points {pts_fname!r} is not a safe plain .json filename")
        pts_path = (export_dir / pts_fname).resolve()
        if pts_path.parent != export_dir.resolve() or (export_dir / pts_fname).is_symlink():
            raise ValueError(f"index.json points {pts_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(pts_fname)
        points_doc = _validate_points_doc(_load_json_strict(pts_path), repo_root, pts_fname)

    contributors_doc: dict[str, Any] | None = None
    if "contributors" in index_doc and index_doc["contributors"] is not None:
        contrib_fname = index_doc["contributors"]
        if not isinstance(contrib_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(contrib_fname) or contrib_fname == "index.json":
            raise ValueError(f"index.json contributors {contrib_fname!r} is not a safe plain .json filename")
        contrib_path = (export_dir / contrib_fname).resolve()
        if contrib_path.parent != export_dir.resolve() or (export_dir / contrib_fname).is_symlink():
            raise ValueError(f"index.json contributors {contrib_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(contrib_fname)
        contributors_doc = _validate_contributors_doc(_load_json_strict(contrib_path), repo_root, contrib_fname)

    paper_reviews: dict[str, dict[str, Any]] | None = None
    if "reviews" in index_doc and index_doc["reviews"] is not None:
        rev_fname = index_doc["reviews"]
        if not isinstance(rev_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(rev_fname) or rev_fname == "index.json":
            raise ValueError(f"index.json reviews {rev_fname!r} is not a safe plain .json filename")
        rev_path = (export_dir / rev_fname).resolve()
        if rev_path.parent != export_dir.resolve() or (export_dir / rev_fname).is_symlink():
            raise ValueError(f"index.json reviews {rev_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(rev_fname)
        rev_doc = _validate_paper_reviews_doc(_load_json_strict(rev_path), repo_root, rev_fname)
        paper_reviews = {p["paper_id"]: p for p in rev_doc["papers"]}

    quests_doc: dict[str, Any] | None = None
    if "quests" in index_doc and index_doc["quests"] is not None:
        q_fname = index_doc["quests"]
        if not isinstance(q_fname, str) or not PLAIN_JSON_FILE_RE.fullmatch(q_fname) or q_fname == "index.json":
            raise ValueError(f"index.json quests {q_fname!r} is not a safe plain .json filename")
        q_path = (export_dir / q_fname).resolve()
        if q_path.parent != export_dir.resolve() or (export_dir / q_fname).is_symlink():
            raise ValueError(f"index.json quests {q_fname!r} must stay inside export_dir without symlinks")
        expected_files.add(q_fname)
        quests_doc = _validate_quests_doc(_load_json_strict(q_path), repo_root, q_fname)

    actual_json_files = {p.name for p in export_dir.glob("*.json")}
    unlisted = sorted(actual_json_files - expected_files)
    if unlisted:
        raise ValueError(f"unlisted JSON files in export_dir not declared in index.json: {unlisted}")

    idx_validator, idx_fast_check = _sub_schema_validator_pair(repo_root, "siteIndex")
    idx_errs = _fast_schema_iter_errors(idx_validator, idx_fast_check, index_doc)
    if idx_errs:
        first_idx = idx_errs[0]
        loc = ".".join(str(p) for p in first_idx.absolute_path) or "<root>"
        raise ValueError(f"index.json failed siteIndex schema at {loc}: {first_idx.message}")

    excluded_entries = list(index_doc.get("excluded_entries") or [])
    idx_counts = index_doc.get("counts")
    if idx_counts is not None and int(idx_counts["excluded_entries"]) != len(excluded_entries):
        raise ValueError(
            f"index.json counts.excluded_entries ({idx_counts['excluded_entries']}) "
            f"disagrees with excluded_entries ({len(excluded_entries)})"
        )
    for item in excluded_entries:
        pid = str(item["paper_id"])
        if pid in DEMO_PAPER_IDS or pid.startswith("PMC_DEMO"):
            raise ValueError(f"index.json excluded_entries contains demo paper {pid!r}, which must never reach the site")
    excl_file = index_doc.get("exclusions_file")
    if excl_file is not None:
        if not isinstance(excl_file, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+\.csv", excl_file):
            raise ValueError(f"index.json exclusions_file {excl_file!r} is not a safe plain .csv filename")
        excl_path = (export_dir / excl_file).resolve()
        if excl_path.parent != export_dir.resolve() or (export_dir / excl_file).is_symlink():
            raise ValueError(f"index.json exclusions_file {excl_file!r} must stay inside export_dir without symlinks")
    legacy_excluded_count = (
        int(idx_counts["legacy_entries_excluded"])
        if idx_counts is not None
        else (int(points_doc["counts"]["entries_left_out"]) if points_doc else 0)
    )

    papers_by_id: dict[str, dict[str, Any]] = {}
    open_sources_by_id: dict[str, dict[str, Any]] = {}
    sa_sources_by_id: dict[str, dict[str, Any]] = {}
    total_claims_on_pages = 0
    total_associated_genes = 0
    total_genes_with_claims = 0

    for d_doc in diseases:
        d_label = f"{d_doc['disease']['name']} ({d_doc['disease']['id']})"
        total_claims_on_pages += int(d_doc["stats"]["claims_from_papers"])
        total_associated_genes += int(d_doc["stats"]["genes_associated"])
        total_genes_with_claims += int(d_doc["coverage"]["genes_with_claims"])

        for p in d_doc["papers"]:
            pid = p["paper_id"]
            raw_journal = p.get("journal")
            journal = raw_journal.strip() if isinstance(raw_journal, str) and raw_journal.strip() else None
            raw_contrib = p.get("contributor")
            contrib = raw_contrib.strip() if isinstance(raw_contrib, str) and raw_contrib.strip() else None
            entry_rel = _safe_entry_rel(p.get("entry_rel"))
            safe_url = _safe_https_url(p.get("url"))
            doi = _normalize_paper_doi(p.get("doi"), safe_url)
            if pid not in papers_by_id:
                papers_by_id[pid] = {
                    "paper_id": pid,
                    "title": p["title"],
                    "year": p["year"],
                    "journal": journal,
                    "contributor": contrib,
                    "entry_rel": entry_rel,
                    "url": safe_url,
                    "doi": doi,
                    "licence": p.get("licence"),
                    "retracted": bool(p["retracted"]),
                    "claims_in_paper": int(p["claims_in_paper"]),
                    "claims_on_exported_pages": int(p["claims_on_page"]),
                    "diseases": [d_label],
                }
            else:
                papers_by_id[pid]["claims_on_exported_pages"] += int(p["claims_on_page"])
                if papers_by_id[pid]["journal"] is None and journal is not None:
                    papers_by_id[pid]["journal"] = journal
                if papers_by_id[pid]["contributor"] is None and contrib is not None:
                    papers_by_id[pid]["contributor"] = contrib
                if papers_by_id[pid]["entry_rel"] is None and entry_rel is not None:
                    papers_by_id[pid]["entry_rel"] = entry_rel
                if papers_by_id[pid]["doi"] is None and doi is not None:
                    papers_by_id[pid]["doi"] = doi
                if d_label not in papers_by_id[pid]["diseases"]:
                    papers_by_id[pid]["diseases"].append(d_label)

        for src in d_doc["sources"]:
            if "open_core" in src["layers"]:
                open_sources_by_id[src["source"]] = src
        if share_alike:
            for sa in d_doc["share_alike_sources"]:
                sa_sources_by_id[sa["source"]] = sa

    if contributors_doc is not None:
        for prof in contributors_doc["contributors"]:
            cname = prof["contributor"]
            for entry in prof["entries"]:
                pid = entry["paper_id"]
                if pid in papers_by_id:
                    if papers_by_id[pid]["contributor"] is None:
                        papers_by_id[pid]["contributor"] = cname
                    if papers_by_id[pid]["entry_rel"] is None:
                        papers_by_id[pid]["entry_rel"] = _safe_entry_rel(entry.get("entry_rel"))

    papers_list = sorted(papers_by_id.values(), key=lambda x: x["paper_id"])
    papers_dir_cand: Path | None = None
    if papers_root is not None:
        cand = Path(papers_root)
        if cand.is_dir() and not cand.is_symlink():
            papers_dir_cand = cand
    else:
        sibling_papers = export_dir.parent / "papers"
        if sibling_papers.is_dir() and not sibling_papers.is_symlink():
            papers_dir_cand = sibling_papers
    if papers_dir_cand is not None:
        _ensure_src_on_path(repo_root)
        from a4b.schema_v02 import safe_yaml_load

        resolved_papers_cand = papers_dir_cand.resolve()
        for p_rec in papers_list:
            if p_rec["doi"] is not None or not p_rec.get("entry_rel"):
                continue
            entry_dir = _safe_entry_dir(papers_dir_cand, resolved_papers_cand, p_rec["entry_rel"])
            if entry_dir is None:
                continue
            paper_yaml = entry_dir / "paper.yaml"
            if paper_yaml.is_file() and not paper_yaml.is_symlink():
                try:
                    p_doc = safe_yaml_load(paper_yaml.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
                    p_doc = None
                if isinstance(p_doc, dict):
                    p_rec["doi"] = _normalize_paper_doi(p_doc.get("doi"))

    total_claims_in_exported_papers = sum(p["claims_in_paper"] for p in papers_list)
    observed_edges = _extract_observed_disease_edges(diseases)
    disease_context_claims = _extract_disease_context_claims(diseases)
    gene_only_claims = _extract_gene_only_claims(diseases)
    disease_open_questions = _extract_disease_open_questions(diseases)

    return {
        "share_alike": share_alike,
        "layers": expected_layers,
        "diseases": diseases,
        "papers": papers_list,
        "open_sources": sorted(open_sources_by_id.values(), key=lambda s: s["source_name"].lower()),
        "share_alike_sources": sorted(sa_sources_by_id.values(), key=lambda s: s["source_name"].lower()),
        "claims_map": claims_map_doc,
        "points": points_doc,
        "contributors": contributors_doc,
        "paper_reviews": paper_reviews,
        "quests": quests_doc,
        "excluded_entries": excluded_entries,
        "observed_disease_edges": observed_edges,
        "disease_context_claims": disease_context_claims,
        "gene_only_claims": gene_only_claims,
        "disease_open_questions": disease_open_questions,
        "counts": {
            "diseases_exported": len(diseases),
            "papers_in_export": len(papers_list),
            "claims_on_exported_pages": total_claims_on_pages,
            "claims_in_exported_papers": total_claims_in_exported_papers,
            "associated_genes_open_core": total_associated_genes,
            "associated_genes_with_claims": total_genes_with_claims,
            "claims_map_links": int(claims_map_doc["counts"]["links"]) if claims_map_doc else 0,
            "claims_map_edges": int(claims_map_doc["counts"]["edge"]) if claims_map_doc else 0,
            "contributors_with_points": int(points_doc["counts"]["contributors"]) if points_doc else 0,
            "total_points": int(points_doc["counts"]["points"]) if points_doc else 0,
            "excluded_entries": len(excluded_entries),
            "legacy_entries_excluded": legacy_excluded_count,
        },
    }


def load_validated_walkthrough(repo_root: Path) -> dict[str, Any]:
    """Validate the invented KAN-163 v0.2 fixture at build time so the walkthrough stays true to the real check."""
    _ensure_src_on_path(repo_root)
    from a4b.grounding import check_closed_access_grounding, check_quote_grounding
    from a4b.schema_v02 import entry_marks, validate_entry

    entry_dir = repo_root / "tests" / "fixtures" / "kan163_walkthrough_entry"
    text_path = repo_root / "tests" / "fixtures" / "kan163_walkthrough_text.txt"
    if not entry_dir.is_dir() or not text_path.is_file():
        raise FileNotFoundError("KAN-163 walkthrough fixture missing under tests/fixtures/")

    errors = validate_entry(entry_dir, repo_root=repo_root, skip_registry=False)
    if errors:
        raise ValueError(f"KAN-163 walkthrough fixture failed schema_v02 validation: {errors[0]}")

    docs = {
        name: yaml.safe_load((entry_dir / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    marks = entry_marks(docs)
    if marks:
        raise ValueError(f"KAN-163 walkthrough fixture produced unexpected marks: {marks[0]}")

    text = text_path.read_text(encoding="utf-8")
    for claim in docs["claims"]["claims"]:
        loc = claim["locator"]
        if claim["rests_on"] in ("text", "both"):
            sha = loc.get("sentence_sha256")
            anchor = loc.get("short_anchor")
            if not sha or not check_closed_access_grounding(sha, anchor, text):
                raise ValueError(f"KAN-163 walkthrough claim {claim['claim_id']} failed sentence_sha256 grounding")
    for mdl in docs["experiments"]["models"]:
        for md in mdl["models_disease"]:
            if not check_quote_grounding(md["quote"], text):
                raise ValueError(f"KAN-163 walkthrough model {mdl['model_id']} quote not grounded in fixture text")

    return docs


_UNDISCLOSED_MODEL_VALUES = frozenset(
    {
        "",
        "undisclosed",
        "not disclosed",
        "not exposed",
        "not exposed by client",
        "not exposed by tool",
        "not exposed by agent",
        "not exposed to agent",
        "not provided",
        "not reported",
        "not specified",
        "not available",
        "not known",
        "unknown",
        "unknown model",
        "model unknown",
        "default",
        "n a",
        "na",
        "none",
        "null",
        "nil",
        "unspecified",
        "unavailable",
        "redacted",
        "withheld",
        "hidden",
        "omitted",
        "tbd",
        "antigravity",
        "agy",
        "agy cli",
        "claude code",
        "cursor",
        "windsurf",
    }
)

_MODEL_QUANT_SUFFIX_RE = re.compile(
    r"(?:[-_:]q\d+(?:_[a-z0-9]+)*|[-_:](?:fp16|bf16|int[48]|awq|gptq|gguf))$",
    re.IGNORECASE,
)
_MODEL_CONTEXT_SUFFIX_RE = re.compile(r"\[\d+[km]\]$", re.IGNORECASE)
_TWO_MODEL_SPLIT_RE = re.compile(
    r"\s*(?:\+|,|;|->|\s+/\s+|\s+&\s+|\s+(?:and|plus|with|then)\s+)\s*",
    re.IGNORECASE,
)


def _is_undisclosed_model_text(text: str) -> bool:
    low = text.strip().lower()
    if not low or low == "<model>":
        return True
    norm = re.sub(r"[^a-z0-9]+", " ", low).strip()
    return (
        not norm
        or norm in _UNDISCLOSED_MODEL_VALUES
        or norm.startswith(("undisclosed ", "not disclosed ", "not exposed "))
    )


def _classify_model(raw_model: Any) -> dict[str, Any]:
    """Classify a self-reported model string into maker (`MODEL_FAMILIES`) and optional canonical label."""
    if not isinstance(raw_model, str):
        return {"maker": "Undisclosed", "label": None, "unlisted_raw": None}
    raw = raw_model.strip()
    if _is_undisclosed_model_text(raw):
        return {"maker": "Undisclosed", "label": None, "unlisted_raw": None}

    first = _TWO_MODEL_SPLIT_RE.split(raw, maxsplit=1)[0].strip()
    first = re.sub(r"\s*\([^)]*\)\s*$", "", first).strip()
    first = re.sub(r"^(?:entry|primary|main)\s*:\s*", "", first, flags=re.IGNORECASE).strip()
    if not first:
        first = raw
    if _is_undisclosed_model_text(first):
        return {"maker": "Undisclosed", "label": None, "unlisted_raw": None}

    cleaned = _MODEL_CONTEXT_SUFFIX_RE.sub("", first.lower()).strip()
    cleaned = _MODEL_QUANT_SUFFIX_RE.sub("", cleaned).strip()
    norm_key = re.sub(r"[\s_.:-]+", " ", cleaned).strip()
    known = _KNOWN_MODEL_BY_KEY.get(norm_key)
    if known is not None:
        maker, label = known
        return {"maker": maker, "label": label, "unlisted_raw": None}

    norm_tokens = re.sub(r"[^a-z0-9]+", " ", cleaned).strip()
    if re.search(r"(?:^|\s)(?:claude|opus|sonnet|haiku|fable)(?:\d|\s|$)", norm_tokens):
        label = "version not given" if norm_tokens in {"claude", "anthropic", "anthropic claude"} else "unlisted version"
        return {"maker": "Claude", "label": label, "unlisted_raw": raw}
    if re.search(r"(?:^|\s)gemini(?:\d|\s|$)", norm_tokens):
        label = "version not given" if norm_tokens in {"gemini", "google gemini"} else "unlisted version"
        return {"maker": "Gemini", "label": label, "unlisted_raw": raw}
    if re.search(r"(?:^|\s)(?:gpt(?:\d|\s|$)|codex(?:\s|$)|o[134](?:\s|$))", norm_tokens):
        label = "version not given" if norm_tokens in {"gpt", "openai", "openai gpt"} else "unlisted version"
        return {"maker": "GPT", "label": label, "unlisted_raw": raw}
    if re.search(r"(?:^|\s)qwen(?:\d|\s|$)", norm_tokens):
        label = "version not given" if norm_tokens == "qwen" else "unlisted version"
        return {"maker": "Qwen", "label": label, "unlisted_raw": raw}

    return {"maker": "Other", "label": None, "unlisted_raw": raw}


def _classify_model_family(raw_model: Any) -> str:
    """Group self-reported model strings into canonical maker/bucket (`Claude`, `Gemini`, `GPT`, `Qwen`, `Undisclosed`, `Other`)."""
    return str(_classify_model(raw_model)["maker"])


def _format_provenance_labels(raw_prov: Any) -> tuple[str | None, str | None]:
    """Return display-safe `(agent_label, model_label)` using only canonical bucket/table labels."""
    if not isinstance(raw_prov, dict):
        return None, None
    agent_label = _classify_agent_tool(raw_prov.get("agent")) if raw_prov.get("agent") is not None else None
    cls = _classify_model(raw_prov.get("model"))
    fam = cls["maker"]
    lbl = cls["label"]
    if lbl in ("unlisted version", "version not given"):
        model_label = f"{fam} ({lbl})"
    elif lbl:
        model_label = lbl
    else:
        model_label = fam
    return agent_label, model_label


def _classify_agent_tool(raw_agent: Any) -> str:
    """Group self-reported agent tool names into clean canonical labels."""
    if not isinstance(raw_agent, str) or not raw_agent.strip():
        return "Other"
    low = raw_agent.strip().lower()
    if "claude" in low:
        return "Claude Code"
    if "antigravity" in low or re.search(r"(?:^|[^a-z0-9])agy(?:$|[^a-z0-9])", low):
        return "Antigravity (agy)"
    if "codex" in low:
        return "Codex"
    if "chatgpt" in low:
        return "ChatGPT"
    return "Other"


def _resolve_papers_root(
    exp_path: Path,
    repo_root: Path,
    papers_root: str | Path | None = None,
) -> Path | None:
    """Resolve `papers_root` safely without failing when absent in synthetic export-only builds."""
    if papers_root is not None:
        cand = Path(papers_root)
        return None if (cand.is_symlink() or not cand.is_dir()) else cand
    sibling = exp_path.parent / "papers"
    if sibling.is_dir() and not sibling.is_symlink():
        return sibling
    default_dir = repo_root / "papers"
    if default_dir.is_dir() and not default_dir.is_symlink():
        return default_dir
    return None


def _safe_entry_dir(papers_root: Path, resolved_root: Path, entry_rel: str | None) -> Path | None:
    """Resolve a validated `papers/<shard>/<paper_id>` directory safely inside `resolved_root` without symlinks."""
    clean_rel = _safe_entry_rel(entry_rel)
    if clean_rel is None:
        return None
    sub = clean_rel[len("papers/"):]
    parts = sub.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    cur = papers_root
    for part in parts:
        cur = cur / part
        if cur.is_symlink() or not cur.exists():
            return None
    if not cur.is_dir():
        return None
    resolved_cur = cur.resolve()
    if not resolved_cur.is_relative_to(resolved_root) or resolved_cur == resolved_root:
        return None
    return cur


def _paper_meta_cache_env_digest(repo_root: Path) -> str:
    h = hashlib.sha256()
    h.update(b"a4b-paper-meta-cache-v2\0")
    for rel in (
        "web/site_data.py",
        "src/a4b/data_tables.py",
        "src/a4b/yaml_bounds.py",
        "src/a4b/schema_v02.py",
        "schema/data_v0.1/data.schema.json",
        "schema/data_v0.1/reproduction.schema.json",
    ):
        p = repo_root / rel
        if p.is_file() and not p.is_symlink():
            raw = p.read_bytes()
            h.update(rel.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
    return h.hexdigest()


def _paper_meta_cache_key(env_digest: str, pid: str, entry_rel: str, entry_dir: Path) -> str | None:
    if entry_dir.is_symlink():
        return None
    h = hashlib.sha256()
    h.update(env_digest.encode("ascii"))
    h.update(b"\0" + pid.encode("utf-8") + b"\0" + entry_rel.encode("utf-8") + b"\0")
    for fname in ("claims.yaml", "paper.yaml", "data.yaml"):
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
    repro_dir = entry_dir / "reproductions"
    if repro_dir.is_symlink():
        return None
    if repro_dir.is_dir():
        for rpath in sorted(repro_dir.iterdir(), key=lambda p: p.name):
            if rpath.is_symlink() or not rpath.is_file():
                return None
            raw = rpath.read_bytes()
            h.update(b"R\0" + rpath.name.encode("utf-8") + b"\0" + str(len(raw)).encode("ascii") + b"\0")
            h.update(raw)
    return h.hexdigest()


def _load_papers_metadata(
    export: dict[str, Any],
    papers_root: Path | None,
    repo_root: Path,
    *,
    yaml_cache: dict[Path, Any] | None = None,
    cache_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Safely inspect `claims.yaml` (`rests_on`), `paper.yaml` (`provenance`), and `data.yaml` for validated exported papers."""
    _ensure_src_on_path(repo_root)
    from a4b.data_tables import check_data_entry
    from a4b.schema_v02 import safe_yaml_load

    schema_root = (
        repo_root
        if (repo_root / "schema" / "data_v0.1" / "data.schema.json").is_file()
        else _repo_root()
    )

    build_cache: Any = None
    meta_env_digest: str | None = None
    if cache_dir is not None and papers_root is not None:
        from a4b._build_cache import BuildCache

        build_cache = BuildCache(cache_dir)
        meta_env_digest = _paper_meta_cache_env_digest(schema_root)
        build_cache.ensure_namespace_digest("paper_meta", meta_env_digest)

    paper_refs: dict[str, dict[str, Any]] = {}
    for p in export.get("papers", []):
        pid = str(p["paper_id"])
        paper_refs[pid] = {
            "paper_id": pid,
            "entry_rel": _safe_entry_rel(p.get("entry_rel")),
            "contributor": p.get("contributor"),
            "in_export_papers": True,
        }
    if export.get("contributors") is not None:
        for prof in export["contributors"].get("contributors", []):
            cname = prof.get("contributor")
            for entry in prof.get("entries", []):
                pid = str(entry["paper_id"])
                erel = _safe_entry_rel(entry.get("entry_rel"))
                if pid not in paper_refs:
                    paper_refs[pid] = {
                        "paper_id": pid,
                        "entry_rel": erel,
                        "contributor": cname,
                        "in_export_papers": False,
                    }
                else:
                    if paper_refs[pid]["entry_rel"] is None and erel is not None:
                        paper_refs[pid]["entry_rel"] = erel
                    if paper_refs[pid]["contributor"] is None and cname is not None:
                        paper_refs[pid]["contributor"] = cname

    resolved_root = (
        papers_root.resolve() if papers_root is not None and papers_root.is_dir() and not papers_root.is_symlink() else None
    )
    by_paper: dict[str, dict[str, Any]] = {}
    unreadable_entries: list[dict[str, str]] = []
    overall = {
        "depth_counts": {k: 0 for k in DEPTH_LABELS},
        "provenance_papers": 0,
        "model_counts": {m: 0 for m in MODEL_FAMILIES},
        "model_detail_counts": {m: {} for m in MODEL_FAMILIES},
        "agent_counts": {a: 0 for a in AGENT_TOOLS},
        "unreadable_entries": unreadable_entries,
    }
    unlisted_models: dict[str, int] = {}
    by_contributor_cf: dict[str, dict[str, Any]] = {}

    def _contrib_bucket(name: str) -> dict[str, Any]:
        return by_contributor_cf.setdefault(
            name.casefold(),
            {
                "depth_counts": {k: 0 for k in DEPTH_LABELS},
                "provenance_papers": 0,
                "model_counts": {m: 0 for m in MODEL_FAMILIES},
                "model_detail_counts": {m: {} for m in MODEL_FAMILIES},
                "agent_counts": {a: 0 for a in AGENT_TOOLS},
                "unreadable_entries": [],
            },
        )

    used_meta_keys: set[str] = set()
    meta_to_store: list[tuple[str, Any]] = []
    entry_dirs_by_pid: dict[str, Path | None] = {}
    meta_keys_by_pid: dict[str, str | None] = {}
    cache_lookup_keys: list[str] = []
    if build_cache is not None and meta_env_digest is not None and resolved_root is not None:
        for pid, ref in paper_refs.items():
            if not ref["entry_rel"]:
                entry_dirs_by_pid[pid] = None
                meta_keys_by_pid[pid] = None
                continue
            edir = _safe_entry_dir(papers_root, resolved_root, ref["entry_rel"])
            entry_dirs_by_pid[pid] = edir
            ck = _paper_meta_cache_key(meta_env_digest, pid, ref["entry_rel"], edir) if edir is not None else None
            meta_keys_by_pid[pid] = ck
            if ck is not None:
                cache_lookup_keys.append(ck)
    cached_meta: dict[str, Any] = (
        build_cache.get_many_json("paper_meta", cache_lookup_keys)
        if (build_cache is not None and cache_lookup_keys)
        else {}
    )

    try:
        for pid, ref in paper_refs.items():
            depth = "Text"
            total_claims = 0
            figure_claims = 0
            has_provenance = False
            model_family: str | None = None
            model_label: str | None = None
            unlisted_raw: str | None = None
            agent_tool: str | None = None
            paper_doi: str | None = None
            entry_errors: list[dict[str, str]] = []

            meta_ck = meta_keys_by_pid.get(pid)
            cached_entry = cached_meta.get(meta_ck) if meta_ck is not None else None
            if isinstance(cached_entry, dict) and isinstance(cached_entry.get("rec"), dict):
                rec = dict(cached_entry["rec"])
                rec["in_export_papers"] = bool(ref["in_export_papers"])
                by_paper[pid] = rec
                has_provenance = bool(rec.get("has_provenance"))
                model_family = rec.get("model_family")
                model_label = rec.get("model_label")
                agent_tool = rec.get("agent_tool")
                depth = str(rec.get("depth") or "Text")
                unlisted_raw = cached_entry.get("unlisted_raw")
                assert meta_ck is not None
                used_meta_keys.add(meta_ck)
            else:
                if papers_root is not None and resolved_root is not None and ref["entry_rel"]:
                    entry_dir = (
                        entry_dirs_by_pid[pid]
                        if pid in entry_dirs_by_pid
                        else _safe_entry_dir(papers_root, resolved_root, ref["entry_rel"])
                    )
                    if entry_dir is not None:
                        claims_path = entry_dir / "claims.yaml"
                        if claims_path.is_file() and not claims_path.is_symlink():
                            try:
                                c_doc = (
                                    yaml_cache[claims_path]
                                    if yaml_cache is not None and claims_path in yaml_cache
                                    else safe_yaml_load(claims_path.read_text(encoding="utf-8"))
                                )
                            except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
                                c_doc = None
                                entry_errors.append({"paper_id": pid, "file": "claims.yaml", "reason": "unreadable_yaml"})
                            else:
                                if yaml_cache is not None and claims_path not in yaml_cache:
                                    yaml_cache[claims_path] = c_doc
                                if not isinstance(c_doc, dict):
                                    entry_errors.append({"paper_id": pid, "file": "claims.yaml", "reason": "invalid_structure"})
                                else:
                                    raw_claims = c_doc.get("claims")
                                    if raw_claims is None:
                                        pass
                                    elif isinstance(raw_claims, list):
                                        finding_claims = [
                                            cl
                                            for cl in raw_claims
                                            if not (isinstance(cl, dict) and cl.get("claim_type") == "open_question")
                                        ]
                                        total_claims = len(finding_claims)
                                        figure_claims = sum(
                                            1
                                            for cl in finding_claims
                                            if isinstance(cl, dict) and cl.get("rests_on") in ("figure", "both")
                                        )
                                        if figure_claims > 0:
                                            depth = "Text + Figures"
                                    else:
                                        entry_errors.append({"paper_id": pid, "file": "claims.yaml", "reason": "invalid_structure"})

                        paper_path = entry_dir / "paper.yaml"
                        if paper_path.is_file() and not paper_path.is_symlink():
                            try:
                                p_doc = (
                                    yaml_cache[paper_path]
                                    if yaml_cache is not None and paper_path in yaml_cache
                                    else safe_yaml_load(paper_path.read_text(encoding="utf-8"))
                                )
                            except (OSError, UnicodeDecodeError, yaml.YAMLError, ValueError):
                                p_doc = None
                                entry_errors.append({"paper_id": pid, "file": "paper.yaml", "reason": "unreadable_yaml"})
                            else:
                                if yaml_cache is not None and paper_path not in yaml_cache:
                                    yaml_cache[paper_path] = p_doc
                                if not isinstance(p_doc, dict):
                                    entry_errors.append({"paper_id": pid, "file": "paper.yaml", "reason": "invalid_structure"})
                                else:
                                    paper_doi = _normalize_paper_doi(p_doc.get("doi"))
                                    raw_prov = p_doc.get("provenance")
                                    if raw_prov is None:
                                        pass
                                    elif isinstance(raw_prov, dict):
                                        has_provenance = True
                                        model_cls = _classify_model(raw_prov.get("model"))
                                        model_family = model_cls["maker"]
                                        model_label = model_cls["label"]
                                        unlisted_raw = model_cls["unlisted_raw"]
                                        agent_tool = _classify_agent_tool(raw_prov.get("agent"))
                                    else:
                                        entry_errors.append({"paper_id": pid, "file": "paper.yaml", "reason": "invalid_structure"})

                        data_path = entry_dir / "data.yaml"
                        if data_path.exists() or data_path.is_symlink():
                            dres = check_data_entry(entry_dir, verify_sources=False, repo_root=schema_root)
                            if not dres.get("passed"):
                                entry_errors.append({"paper_id": pid, "file": "data.yaml", "reason": "invalid_data"})
                            else:
                                statuses = [str(v.get("status") or "") for v in (dres.get("verification_status") or {}).values()]
                                if statuses and "disputed" not in statuses:
                                    if all(s in ("reproduced", "audited") for s in statuses):
                                        depth = f"{depth} + Data (Reproduced)"
                                    else:
                                        depth = f"{depth} + Data"

                rec = {
                    "depth": depth,
                    "doi": paper_doi,
                    "has_provenance": has_provenance,
                    "model_family": model_family,
                    "model_label": model_label,
                    "agent_tool": agent_tool,
                    "total_claims": total_claims,
                    "figure_claims": figure_claims,
                    "has_data": "+ Data" in depth,
                    "has_data_reproduced": "(Reproduced)" in depth,
                    "in_export_papers": bool(ref["in_export_papers"]),
                }
                by_paper[pid] = rec
                if meta_ck is not None and build_cache is not None and not entry_errors:
                    storable_rec = {k: v for k, v in rec.items() if k != "in_export_papers"}
                    meta_to_store.append((meta_ck, {"rec": storable_rec, "unlisted_raw": unlisted_raw}))
                    used_meta_keys.add(meta_ck)

            if ref["in_export_papers"]:
                overall["depth_counts"][depth] += 1
                if has_provenance and model_family is not None and agent_tool is not None:
                    overall["provenance_papers"] += 1
                    overall["model_counts"][model_family] += 1
                    if model_label:
                        dmap = overall["model_detail_counts"][model_family]
                        dmap[model_label] = int(dmap.get(model_label, 0)) + 1
                    if unlisted_raw:
                        unlisted_models[unlisted_raw] = int(unlisted_models.get(unlisted_raw, 0)) + 1
                    overall["agent_counts"][agent_tool] += 1
                unreadable_entries.extend(entry_errors)

            cname = ref.get("contributor")
            if isinstance(cname, str) and cname.strip():
                cb = _contrib_bucket(cname)
                cb["depth_counts"][depth] += 1
                if has_provenance and model_family is not None and agent_tool is not None:
                    cb["provenance_papers"] += 1
                    cb["model_counts"][model_family] += 1
                    if model_label:
                        dmap = cb["model_detail_counts"][model_family]
                        dmap[model_label] = int(dmap.get(model_label, 0)) + 1
                    cb["agent_counts"][agent_tool] += 1
                cb["unreadable_entries"].extend(entry_errors)

        if build_cache is not None:
            if meta_to_store:
                build_cache.put_many_json("paper_meta", meta_to_store)
            if used_meta_keys:
                build_cache.prune("paper_meta", used_meta_keys)
    finally:
        if build_cache is not None:
            build_cache.close()

    return {
        "by_paper": by_paper,
        "overall": overall,
        "by_contributor_cf": by_contributor_cf,
        "unreadable_entries": unreadable_entries,
        "unlisted_models": unlisted_models,
    }


def _merge_unreadable_entries(
    papers_meta: dict[str, Any],
    export: dict[str, Any],
    extra_entries: list[dict[str, str]],
) -> None:
    """Merge shard-builder unreadable-entry records into `papers_meta` without duplicates."""
    if not extra_entries:
        return
    global_list = papers_meta["unreadable_entries"]
    seen_global = {(it["paper_id"], it["file"], it["reason"]) for it in global_list}
    contrib_by_pid: dict[str, str] = {}
    for p in export.get("papers") or []:
        if isinstance(p, dict) and p.get("paper_id") and isinstance(p.get("contributor"), str) and p["contributor"].strip():
            norm_pid = re.sub(r"\s+", " ", str(p["paper_id"])).strip()
            contrib_by_pid[norm_pid] = p["contributor"].strip()
    by_cf = papers_meta.get("by_contributor_cf", {})
    for item in extra_entries:
        key = (item["paper_id"], item["file"], item["reason"])
        if key not in seen_global:
            seen_global.add(key)
            global_list.append(item)
        cname = contrib_by_pid.get(item["paper_id"])
        if cname:
            cb = by_cf.get(cname.casefold())
            if cb is not None:
                cb_list = cb["unreadable_entries"]
                if key not in {(it["paper_id"], it["file"], it["reason"]) for it in cb_list}:
                    cb_list.append(item)


def _load_map_release_meta(path: Path) -> dict[str, Any]:
    """Load and strictly validate `map_release_meta.json` emitted by `a4b build-map-sqlite`."""
    if path.is_symlink():
        raise ValueError(f"map_release_meta must not be a symlink: {path}")
    doc = _load_json_strict(path)
    if not isinstance(doc, dict):
        raise ValueError(f"{path.name} must be a JSON object")
    required_strs = ("filename", "sha256", "built_at", "build_commit", "release_tag", "download_url")
    for key in required_strs:
        val = doc.get(key)
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"{path.name} missing non-empty string {key!r}")
    if not re.fullmatch(r"[0-9a-f]{64}", doc["sha256"]):
        raise ValueError(f"{path.name} sha256 must be 64 lowercase hex characters")
    download_url = _safe_https_url(doc["download_url"])
    if download_url is None:
        raise ValueError(f"{path.name} download_url must be a valid https:// URL")
    sha256_url = _safe_https_url(doc.get("sha256_url")) or f"{download_url}.sha256"
    for int_key in ("size_bytes", "paper_count", "claim_count", "node_count", "link_count"):
        raw_int = doc.get(int_key)
        if not isinstance(raw_int, int) or isinstance(raw_int, bool) or raw_int < 0:
            raise ValueError(f"{path.name} {int_key} must be a non-negative integer")
    if "gz_sha256" in doc and doc["gz_sha256"] is not None:
        if not isinstance(doc["gz_sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", doc["gz_sha256"]):
            raise ValueError(f"{path.name} gz_sha256 must be 64 lowercase hex characters")
    if "gz_size_bytes" in doc and doc["gz_size_bytes"] is not None:
        raw_gz_size = doc["gz_size_bytes"]
        if not isinstance(raw_gz_size, int) or isinstance(raw_gz_size, bool) or raw_gz_size < 0:
            raise ValueError(f"{path.name} gz_size_bytes must be a non-negative integer")
    return {
        **doc,
        "download_url": download_url,
        "sha256_url": sha256_url,
    }


def _read_join_txt_from_docs(repo_root: Path) -> str:
    """Serve `docs/JOIN.md` verbatim at `<site>/join.txt`."""
    join_md = repo_root / "docs" / "JOIN.md"
    if not join_md.is_file():
        raise FileNotFoundError(f"required docs/JOIN.md not found at {join_md}")
    return join_md.read_text(encoding="utf-8")


def _read_datasets_txt_from_docs(repo_root: Path) -> str:
    """Serve `docs/DATASETS.md` verbatim at `<site>/datasets.txt`."""
    docs_dir = repo_root / "docs"
    datasets_md = docs_dir / "DATASETS.md"
    if docs_dir.is_symlink():
        raise ValueError(f"refusing symlinked docs directory {docs_dir}")
    if datasets_md.is_symlink():
        raise ValueError(f"refusing symlinked docs/DATASETS.md at {datasets_md}")
    try:
        st_dir = os.lstat(docs_dir)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"required docs/DATASETS.md not found at {datasets_md}") from exc
    if stat.S_ISLNK(st_dir.st_mode) or not stat.S_ISDIR(st_dir.st_mode):
        raise ValueError(f"docs directory must be a regular directory: {docs_dir}")
    try:
        st_file = os.lstat(datasets_md)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"required docs/DATASETS.md not found at {datasets_md}") from exc
    if stat.S_ISLNK(st_file.st_mode) or not stat.S_ISREG(st_file.st_mode):
        raise ValueError(f"docs/DATASETS.md must be a regular non-symlink file: {datasets_md}")
    resolved_root = repo_root.resolve()
    resolved_md = datasets_md.resolve()
    if resolved_md.parent != (resolved_root / "docs") or not resolved_md.is_relative_to(resolved_root):
        raise ValueError(f"docs/DATASETS.md escapes repository root {resolved_root}: {resolved_md}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(datasets_md, flags)
    with os.fdopen(fd, "r", encoding="utf-8") as fh:
        return fh.read()


def _read_playbook_text_endpoints(repo_root: Path) -> dict[str, str]:
    """Read mode-split playbooks and Format 0.4 quick-reference verbatim for site-root `.txt` publishing."""
    endpoints: dict[str, str] = {}
    for site_name, rel_parts in PLAYBOOK_TEXT_ENDPOINTS:
        src = repo_root.joinpath(*rel_parts)
        if not src.is_file():
            raise FileNotFoundError(f"required playbook text source not found at {src}")
        endpoints[site_name] = src.read_text(encoding="utf-8")
    return endpoints


def _check_safe_out_dir(out_dir: Path, repo_root: Path, export_dir: Path | None) -> None:
    resolved = out_dir.resolve()
    forbidden = {
        Path("/").resolve(),
        repo_root.resolve(),
        (repo_root / "web").resolve(),
        (repo_root / "src").resolve(),
        (repo_root / "docs").resolve(),
        (repo_root / "tests").resolve(),
    }
    if export_dir is not None:
        forbidden.add(export_dir.resolve())
    if resolved in forbidden:
        raise ValueError(f"refusing to overwrite protected directory {resolved}")


def _timestamp_utc(built_at: str | None) -> str:
    if built_at:
        return built_at
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
