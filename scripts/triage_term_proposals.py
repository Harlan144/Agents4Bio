#!/usr/bin/env python3
"""KAN-238 Phase 2: Triage `term-proposal` GitHub issues alongside `unresolved_term_candidates` (`a4b_map.sqlite`).

Read-only triage helper that never auto-merges or edits `registry/` in place. Ranks recurring
candidates, checks blocklist/paralog/Registry invariants, applies the species-rebuild paper
threshold (>= 3 papers, or >= 2 for major model organisms), and emits owner-reviewable JSON
or candidate `curated_synonyms.yaml` patches.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b._sqlite import sqlite3  # noqa: E402
from a4b.registry import Registry, find_repo_root, validate_curated_synonyms_doc  # noqa: E402
from a4b.term_proposals import (  # noqa: E402
    GENE_KINDS,
    PROPOSAL_TYPES,
    REGISTRY_TYPE_BY_KIND,
    UPSTREAM_REPO,
    TermProposalError,
    _ambiguous_gene_matches,
    _exact_registry_matches,
    assert_no_leaks,
    fetch_term_proposal_issues,
    is_blocklisted_label,
    normalize_term_label,
    parse_issue_metadata,
    sanitize_error_message,
)

DEFAULT_SPECIES_THRESHOLD = 3
MAJOR_MODEL_THRESHOLD = 2

# Major genetic model organisms not yet in registry/species.yaml that qualify at >= 2 papers.
MAJOR_MODEL_ORGANISM_TAXA = frozenset({
    "NCBITaxon:4530",    # Oryza sativa
    "NCBITaxon:4896",    # Schizosaccharomyces pombe
    "NCBITaxon:4577",    # Zea mays
    "NCBITaxon:8355",    # Xenopus laevis
    "NCBITaxon:562",     # Escherichia coli
    "NCBITaxon:83333",   # Escherichia coli K-12
    "NCBITaxon:1423",    # Bacillus subtilis
    "NCBITaxon:224308",  # Bacillus subtilis subsp. subtilis str. 168
    "NCBITaxon:44689",   # Dictyostelium discoideum
    "NCBITaxon:3055",    # Chlamydomonas reinhardtii
    "NCBITaxon:5141",    # Neurospora crassa
    "NCBITaxon:6238",    # Caenorhabditis briggsae
    "NCBITaxon:105023",  # Nothobranchius furzeri
})

_TAXON_RE = re.compile(r"^NCBITaxon:[0-9]+$")


class TriageError(RuntimeError):
    """Raised when triage inputs are missing, symlinked, or malformed."""


def load_issues_from_json(path: Path) -> list[dict[str, Any]]:
    name = path.name
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise TriageError(f"issues JSON file not found: {name}") from exc
    except OSError as exc:
        raise TriageError(f"cannot stat {name}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise TriageError(f"{name} must be a regular file, not a symlink")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise TriageError(f"invalid JSON in {name}: {exc}") from exc
    if not isinstance(raw, list):
        raise TriageError(f"{name} must contain a JSON list of issue objects")
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise TriageError(f"{name}[{idx}] must be a JSON object")
        if "pull_request" in item:
            continue
        out.append(parse_issue_metadata(item))
    return out


def load_unresolved_candidates_from_sqlite(db_path: Path) -> list[dict[str, Any]]:
    name = db_path.name
    try:
        st = os.lstat(db_path)
    except FileNotFoundError as exc:
        raise TriageError(f"map SQLite DB not found: {name}") from exc
    except OSError as exc:
        raise TriageError(f"cannot stat {name}: {type(exc).__name__}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise TriageError(f"{name} must be a regular file, not a symlink")

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='unresolved_term_candidates'"
        ).fetchone()
        if row is None:
            raise TriageError(f"{name} has no 'unresolved_term_candidates' table")
        cols = {
            r[1]
            for r in conn.execute("PRAGMA table_info(unresolved_term_candidates)").fetchall()
        }
        required = {"kind", "canonical_label", "sample_label", "paper_count", "occurrence_count", "suggested_action"}
        missing = sorted(required - cols)
        if missing:
            raise TriageError(f"{name} unresolved_term_candidates missing columns: {missing}")
        rows = conn.execute(
            "SELECT kind, canonical_label, sample_label, paper_count, occurrence_count, suggested_action "
            "FROM unresolved_term_candidates "
            "ORDER BY paper_count DESC, occurrence_count DESC, kind ASC, canonical_label ASC"
        ).fetchall()
    except sqlite3.Error as exc:
        raise TriageError(f"failed reading {name}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()

    return [
        {
            "kind": str(r[0]),
            "canonical_label": str(r[1]),
            "sample_label": str(r[2]),
            "paper_count": int(r[3]),
            "occurrence_count": int(r[4]),
            "suggested_action": str(r[5] or ""),
        }
        for r in rows
    ]


def _merged_pmcids(papers_root: Path | None) -> set[str]:
    if papers_root is None or not papers_root.is_dir():
        return set()
    found: set[str] = set()
    for path in papers_root.glob("PMC*/PMC*/paper.yaml"):
        found.add(path.parent.name)
    return found


def species_rebuild_threshold(
    taxon: str | None,
    *,
    major_model_taxa: frozenset[str] = MAJOR_MODEL_ORGANISM_TAXA,
) -> int:
    if taxon and taxon in major_model_taxa:
        return MAJOR_MODEL_THRESHOLD
    return DEFAULT_SPECIES_THRESHOLD


def _evaluate_candidate(
    *,
    reg: Registry,
    kind: str,
    canonical_label: str,
    sample_label: str,
    proposal_types: set[str],
    candidate_curies: set[str],
    taxon: str | None,
    effective_paper_count: int,
    major_model_taxa: frozenset[str],
) -> tuple[str, str, dict[str, Any] | None]:
    """Return (disposition, reason, optional_curated_synonym_patch)."""
    if kind == "other":
        return "reject_other_kind", "kind 'other' is paper-scoped and excluded from catalogue", None
    if is_blocklisted_label(sample_label) or is_blocklisted_label(canonical_label):
        return "reject_blocklist", "matches generic comparator/experimental blocklist", None
    if len(candidate_curies) > 1:
        return (
            "conflicting_candidate_curies",
            f"conflicting candidate CURIEs proposed: {', '.join(sorted(candidate_curies))}",
            None,
        )
    candidate_curie = next(iter(candidate_curies)) if candidate_curies else None

    # Species gene table requests (T4 threshold)
    if "species_gene_table" in proposal_types or (kind == "organism" and candidate_curie and _TAXON_RE.fullmatch(candidate_curie)):
        target_taxon = taxon or (candidate_curie if candidate_curie and _TAXON_RE.fullmatch(candidate_curie) else None)
        if not target_taxon:
            hits = reg.lookup_taxon(sample_label, limit=5, emit_notices=False)
            for h in hits:
                if h and (h["name"].casefold() == sample_label.casefold() or any(str(s).casefold() == sample_label.casefold() for s in h.get("synonyms", []))):
                    target_taxon = h["id"]
                    break
        if target_taxon and reg.has_gene_table(target_taxon):
            return "already_resolved_in_registry", f"{target_taxon} already has a gene table", None
        threshold = species_rebuild_threshold(target_taxon, major_model_taxa=major_model_taxa)
        is_major = bool(target_taxon and target_taxon in major_model_taxa)
        if effective_paper_count >= threshold:
            return (
                "species_rebuild_ready",
                f"meets species rebuild threshold ({effective_paper_count} >= {threshold} papers; major_model={is_major})",
                None,
            )
        return (
            "species_below_threshold",
            f"below species rebuild threshold ({effective_paper_count} < {threshold} papers; major_model={is_major})",
            None,
        )

    # Paralog / short gene symbol guard
    if kind in GENE_KINDS:
        if "protein_family_or_group" in proposal_types and len(proposal_types) == 1:
            return "protein_family_review", "requires owner review for FPLX:/protein-family representation", None
        if len(sample_label.strip()) <= 4:
            return (
                "reject_paralog_ambiguous",
                f"short {kind} symbol {sample_label!r} (<= 4 chars) cannot be auto-mapped to a single gene",
                None,
            )
        multi_hits = _ambiguous_gene_matches(reg, sample_label, taxon)
        if len(multi_hits) > 1:
            return (
                "reject_paralog_ambiguous",
                f"ambiguous {kind} symbol matching {len(multi_hits)} registry genes",
                None,
            )

    # Already resolved in Registry?
    exact = _exact_registry_matches(reg, kind, sample_label, taxon)
    if exact:
        best = exact[0]
        return (
            "already_resolved_in_registry",
            f"already resolves to {best['id']} ({best['name']})",
            None,
        )

    # Curated synonym candidate for an existing v1 ID?
    if candidate_curie and ("synonym_or_alias_for_existing_id" in proposal_types or not proposal_types):
        v1_rec = reg.v1_term(candidate_curie) if hasattr(reg, "v1_term") else reg._db_get(candidate_curie, taxa=False)
        expected_type = REGISTRY_TYPE_BY_KIND.get(kind)
        if v1_rec is not None and (not expected_type or v1_rec.get("type") == expected_type):
            clean_syn = sample_label.strip()
            if any(c in sample_label for c in "\n\r\t") or not clean_syn or len(clean_syn) <= 4:
                return (
                    "invalid_synonym_label",
                    "synonym label must be a single-line string > 4 chars for curated_synonyms.yaml",
                    None,
                )
            patch = {
                "id": candidate_curie,
                "type": v1_rec["type"],
                "add_synonyms": [clean_syn],
            }
            return (
                "curated_synonym_ready",
                f"validated against v1 term {candidate_curie} ({v1_rec['name']}) for curated_synonyms.yaml",
                patch,
            )
        if v1_rec is None and reg.get(candidate_curie) is not None:
            return (
                "seed_only_or_non_v1_target",
                f"candidate {candidate_curie} is seed-only, taxon, or label-conflicted (absent from v1 terms) and cannot target curated_synonyms.yaml",
                None,
            )
        if "synonym_or_alias_for_existing_id" in proposal_types:
            return (
                "invalid_candidate_curie",
                f"candidate {candidate_curie} missing or type-mismatched in Registry",
                None,
            )

    if "map_inclusion_or_tier2_alias" in proposal_types or kind in {
        "measured_outcome",
        "pathway_or_process",
        "cellular_component",
        "exposure",
        "complex",
        "gene_set",
    }:
        return "tier2_alias_review", "candidate for owner-reviewed map_aliases.yaml or ontology expansion", None

    return "ontology_subset_review", "requires owner review for registry_v1 ontology/subset expansion", None


def triage_proposals(
    *,
    issues: list[dict[str, Any]],
    map_candidates: list[dict[str, Any]] | None = None,
    reg: Registry | None = None,
    repo_root: Path | None = None,
    papers_root: Path | None = None,
    major_model_taxa: frozenset[str] = MAJOR_MODEL_ORGANISM_TAXA,
    include_closed: bool = False,
) -> dict[str, Any]:
    """Join GitHub `term-proposal` issues with `unresolved_term_candidates` and classify/rank each candidate."""
    root = repo_root
    if root is None:
        try:
            root = find_repo_root()
        except FileNotFoundError:
            root = None
    own_reg = reg is None
    active_reg = reg if reg is not None else Registry.load(repo_root=root)
    merged_pmcids = _merged_pmcids(papers_root if papers_root is not None else (root / "papers" if root else None))

    try:
        grouped: dict[tuple[str, str], dict[str, Any]] = {}

        def _ensure(kind: str, canonical_label: str, sample_label: str) -> dict[str, Any]:
            k = (kind, canonical_label)
            if k not in grouped:
                grouped[k] = {
                    "kind": kind,
                    "canonical_label": canonical_label,
                    "sample_label": sample_label,
                    "issue_numbers": set(),
                    "issue_urls": set(),
                    "issue_pmcids": set(),
                    "merged_issue_pmcids": set(),
                    "unmerged_issue_actors": set(),
                    "proposal_types": set(),
                    "candidate_curies": set(),
                    "taxa": set(),
                    "map_paper_count": 0,
                    "occurrence_count": 0,
                    "suggested_action": "",
                }
            return grouped[k]

        for iss in issues:
            if not include_closed and iss.get("state") != "open":
                continue
            num = int(iss.get("number") or 0)
            url = str(iss.get("url") or "")
            author = str(iss.get("author") or "").strip().lower()
            iss_pmcids = set(iss.get("pmcids") or ())
            for item in iss.get("items") or []:
                if not isinstance(item, dict):
                    continue
                kind = str(item.get("target_kind") or item.get("kind") or "").strip()
                label = str(item.get("surface_label") or item.get("label") or "").strip()
                if not kind or not label:
                    continue
                canon = normalize_term_label(label)
                if not canon:
                    continue
                bucket = _ensure(kind, canon, label)
                if num:
                    bucket["issue_numbers"].add(num)
                if url:
                    bucket["issue_urls"].add(url)
                item_pmcid = str(item.get("pmcid") or "").strip()
                row_pmcids = set(iss_pmcids) or ({item_pmcid} if item_pmcid else set())
                bucket["issue_pmcids"].update(row_pmcids)
                row_merged = {p for p in row_pmcids if p in merged_pmcids}
                bucket["merged_issue_pmcids"].update(row_merged)
                if not row_merged or (row_pmcids - merged_pmcids):
                    actor = author or (f"issue:{num}" if num else f"issue:{len(bucket['unmerged_issue_actors']) + 1}")
                    bucket["unmerged_issue_actors"].add(actor)
                ptype = str(item.get("proposal_type") or "").strip()
                if ptype in PROPOSAL_TYPES:
                    bucket["proposal_types"].add(ptype)
                curie = item.get("candidate_curie")
                if isinstance(curie, str) and curie.strip() and curie.strip().upper() != "NONE":
                    bucket["candidate_curies"].add(curie.strip())
                taxon = item.get("taxon")
                if isinstance(taxon, str) and _TAXON_RE.fullmatch(taxon.strip()):
                    bucket["taxa"].add(taxon.strip())

        for mc in map_candidates or []:
            kind = str(mc.get("kind") or "").strip()
            sample = str(mc.get("sample_label") or mc.get("canonical_label") or "").strip()
            canon = normalize_term_label(str(mc.get("canonical_label") or sample))
            if not kind or not canon:
                continue
            bucket = _ensure(kind, canon, sample or canon)
            bucket["map_paper_count"] = max(bucket["map_paper_count"], int(mc.get("paper_count") or 0))
            bucket["occurrence_count"] = max(bucket["occurrence_count"], int(mc.get("occurrence_count") or 0))
            if mc.get("suggested_action"):
                bucket["suggested_action"] = str(mc["suggested_action"])

        ranked_rows: list[dict[str, Any]] = []
        patch_by_id: dict[str, dict[str, Any]] = {}

        for bucket in grouped.values():
            issue_count = len(bucket["issue_numbers"])
            issue_pmcids = sorted(bucket["issue_pmcids"])
            if bucket["map_paper_count"] > 0:
                effective_paper_count = bucket["map_paper_count"] + len(bucket["unmerged_issue_actors"])
            else:
                effective_paper_count = len(bucket["merged_issue_pmcids"]) + len(bucket["unmerged_issue_actors"])

            taxon = sorted(bucket["taxa"])[0] if bucket["taxa"] else None
            disposition, reason, patch = _evaluate_candidate(
                reg=active_reg,
                kind=bucket["kind"],
                canonical_label=bucket["canonical_label"],
                sample_label=bucket["sample_label"],
                proposal_types=bucket["proposal_types"],
                candidate_curies=bucket["candidate_curies"],
                taxon=taxon,
                effective_paper_count=effective_paper_count,
                major_model_taxa=major_model_taxa,
            )
            if patch is not None:
                tid = patch["id"]
                existing_patch = patch_by_id.setdefault(
                    tid,
                    {"id": tid, "type": patch["type"], "add_synonyms": []},
                )
                for syn in patch["add_synonyms"]:
                    if syn.casefold() not in {s.casefold() for s in existing_patch["add_synonyms"]}:
                        existing_patch["add_synonyms"].append(syn)

            ranked_rows.append({
                "kind": bucket["kind"],
                "canonical_label": bucket["canonical_label"],
                "sample_label": bucket["sample_label"],
                "issue_count": issue_count,
                "issue_numbers": sorted(bucket["issue_numbers"]),
                "issue_urls": sorted(bucket["issue_urls"]),
                "issue_pmcids": issue_pmcids,
                "map_paper_count": bucket["map_paper_count"],
                "effective_paper_count": effective_paper_count,
                "occurrence_count": bucket["occurrence_count"],
                "suggested_action": bucket["suggested_action"],
                "proposal_types": sorted(bucket["proposal_types"]),
                "candidate_curies": sorted(bucket["candidate_curies"]),
                "taxa": sorted(bucket["taxa"]),
                "disposition": disposition,
                "reason": reason,
            })

        ranked_rows.sort(
            key=lambda r: (
                -(r["issue_count"] + r["map_paper_count"]),
                -r["occurrence_count"],
                r["kind"],
                r["canonical_label"],
            )
        )
        curated_patch = {
            "schema_version": "0.1",
            "synonyms": [patch_by_id[k] for k in sorted(patch_by_id)],
        }
        validated_entries = validate_curated_synonyms_doc(curated_patch, "curated_synonyms_patch")
        for tid, entry in validated_entries.items():
            v1_rec = active_reg.v1_term(tid) if hasattr(active_reg, "v1_term") else active_reg._db_get(tid, taxa=False)
            if v1_rec is None:
                raise TriageError(f"curated_synonyms_patch references non-v1 term ID {tid!r}")
            if v1_rec.get("type") != entry["type"]:
                raise TriageError(
                    f"curated_synonyms_patch type mismatch on {tid!r}: {entry['type']!r} != {v1_rec.get('type')!r}"
                )
        return {
            "total_candidates": len(ranked_rows),
            "candidates": ranked_rows,
            "curated_synonyms_patch": curated_patch,
        }
    finally:
        if own_reg:
            active_reg.close()


def render_triage_markdown(report: dict[str, Any]) -> str:
    lines = [
        f"# Term Proposal Triage ({report['total_candidates']} candidate(s))",
        "",
        "| Rank | Kind | Sample label | Issues | Map papers | Occurrences | Disposition | Reason |",
        "| ---: | :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
    ]
    for idx, row in enumerate(report["candidates"], start=1):
        lines.append(
            f"| {idx} | `{row['kind']}` | `{row['sample_label']}` | {row['issue_count']} | "
            f"{row['map_paper_count']} | {row['occurrence_count']} | `{row['disposition']}` | {row['reason']} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--issues-json", type=Path, help="Local JSON array of GitHub issue payloads (offline mode)")
    src.add_argument("--repo", default=None, help=f"GitHub OWNER/REPO to query via REST API (e.g. {UPSTREAM_REPO})")
    ap.add_argument("--map-db", type=Path, default=None, help="Optional path to a4b_map.sqlite holding unresolved_term_candidates")
    ap.add_argument("--papers-root", type=Path, default=None, help="Optional papers/ folder to avoid double-counting merged PMCIDs")
    ap.add_argument("--major-model-taxon", action="append", default=[], help="Additional NCBITaxon:<digits> treated as major model organism (>=2 papers)")
    ap.add_argument("--include-closed", action="store_true", help="Include closed issues in triage")
    ap.add_argument("--curated-patch-out", type=Path, default=None, help="Optional path to write candidate curated_synonyms.yaml patch")
    ap.add_argument("--json", action="store_true", help="Print structured JSON report")
    args = ap.parse_args(argv)

    try:
        if args.issues_json is not None:
            issues = load_issues_from_json(args.issues_json)
        else:
            issues = fetch_term_proposal_issues(args.repo or UPSTREAM_REPO, use_cache=False)

        map_candidates = load_unresolved_candidates_from_sqlite(args.map_db) if args.map_db is not None else []
        extra_major = set(MAJOR_MODEL_ORGANISM_TAXA)
        for tx in args.major_model_taxon:
            if not _TAXON_RE.fullmatch(tx.strip()):
                raise TriageError(f"--major-model-taxon must match NCBITaxon:<digits>, got {tx!r}")
            extra_major.add(tx.strip())

        report = triage_proposals(
            issues=issues,
            map_candidates=map_candidates,
            papers_root=args.papers_root,
            major_model_taxa=frozenset(extra_major),
            include_closed=args.include_closed,
        )
        rendered = json.dumps(report, indent=2) if args.json else render_triage_markdown(report)
        assert_no_leaks(rendered, "triage report")
        if args.curated_patch_out is not None:
            if args.curated_patch_out.is_symlink():
                raise TriageError(f"refusing symlink --curated-patch-out {args.curated_patch_out.name}")
            validate_curated_synonyms_doc(report["curated_synonyms_patch"], "curated_synonyms_patch")
            patch_yaml = yaml.safe_dump(report["curated_synonyms_patch"], sort_keys=False)
            assert_no_leaks(patch_yaml, "curated_synonyms patch")
            args.curated_patch_out.parent.mkdir(parents=True, exist_ok=True)
            args.curated_patch_out.write_text(patch_yaml, encoding="utf-8")
        print(rendered, end="" if rendered.endswith("\n") else "\n")
        return 0
    except (TriageError, TermProposalError, RuntimeError) as exc:
        print(f"triage_term_proposals failed: {sanitize_error_message(str(exc))}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
