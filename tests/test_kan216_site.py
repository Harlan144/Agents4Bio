"""KAN-216 & KAN-242 site integration: review points, claim/data agreement labels, stale review reporting,
and strict contributors.json validation.

All test data are invented: FAKE_ labels, PMC0000xxx paper IDs, and obviously fake contributor logins.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b import site  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    AGREEMENT_MIN_CHECKS,
    DATA_SCHEMA_VERSION,
    DataTableError,
    check_data_entry,
    ingest_table,
)
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b import reviews as reviews_mod  # noqa: E402
from a4b.reviews import (  # noqa: E402
    review_tally,
    REVIEW_MIN_CHECKED,
    ReviewError,
    planted_check,
    review_sample,
    reviewer_plant_record,
)
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"
DATA_FEATURES = {f"FAKEGENE{i}": f"MGI:{i:07d}" for i in range(1, 10)}


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan216_site_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _make_claim(paper_id: str, idx: int) -> dict[str, Any]:
    return {
        "claim_id": f"{paper_id}.c{idx:02d}",
        "subject": {"kind": "rna", "label": f"FAKE_GENE_{idx}"},
        "predicate": "differs_between",
        "object": {"kind": "disease", "label": "FAKE_DISEASE_A"},
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "FAKE_HEALTHY_GROUP"}},
        "context_id": "ctx1",
        "significance": "not_reported",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {"section": "Results"},
    }


def _write_v03_entry(
    papers_root: Path,
    paper_id: str,
    n_claims: int,
    *,
    contributor: str,
    reg: Registry,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": contributor,
            "agent": "fake-agent",
            "model": "fake-model-1",
        },
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "FAKE_TISSUE"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    experiments = [
        {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:FAKE_ASSAY",
            "design": "cross_sectional",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    claims = [_make_claim(paper_id, i + 1) for i in range(n_claims)]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    assert validate_entry(dest, reg=reg) == []
    return dest


def _write_review(
    paper_dir: Path,
    reviewer: str,
    reviewer_id: int,
    *,
    verdict_overrides: dict[int, dict[str, Any]] | None = None,
    catch_plant: bool = True,
) -> Path:
    claims_bytes = (paper_dir / "claims.yaml").read_bytes()
    claims_doc = yaml.safe_load(claims_bytes.decode("utf-8"))
    cids = [c["claim_id"] for c in claims_doc["claims"]]
    sample = review_sample(paper_dir.name, reviewer_id, cids)
    verdicts = []
    for idx, cid in enumerate(sample):
        item: dict[str, Any] = {
            "claim_id": cid,
            "verdict": "agrees",
            "quote": "FAKE quoted sentence from paper.",
            "where": "Results",
        }
        if verdict_overrides and idx in verdict_overrides:
            ov = verdict_overrides[idx]
            if ov.get("verdict") == "cannot_check":
                item = {"claim_id": cid, "verdict": "cannot_check", "note": ov.get("note", "unclear")}
            else:
                item.update(ov)
        verdicts.append(item)
    plant = planted_check(paper_dir.name, reviewer_id, claims_doc["claims"])
    if plant:
        pitem: dict[str, Any] = {
            "claim_id": plant["claim_id"],
            "verdict": "conflicts" if catch_plant else "agrees",
            "quote": "FAKE quoted sentence from paper.",
            "where": "Results",
        }
        if catch_plant:
            pitem["note"] = "direction differs from the paper"
        verdicts.append(pitem)
    doc = {
        "schema_version": "review-0.1",
        "paper_id": paper_dir.name,
        "claims_sha256": hashlib.sha256(claims_bytes).hexdigest(),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "fake-model-1",
            "reviewed_at": "2026-12-06",
        },
        "verdicts": verdicts,
    }
    out = paper_dir / "reviews" / f"{reviewer.lower()}.yaml"
    out.parent.mkdir(exist_ok=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def _make_data_table(tmp_path: Path, table_id: str) -> dict[str, Any]:
    tsv = tmp_path / f"{table_id}.tsv"
    tsv.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nFAKEGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")
    spec = {
        "table_id": table_id,
        "context_id": "ctx1",
        "experiment_id": "exp1",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": "pmc_supplement",
            "source_uri": "https://pmc.ncbi.nlm.nih.gov/articles/instance/9900001/bin/TableS1.tsv",
            "supplement_filename": "TableS1.tsv",
            "repository": None,
            "accession": None,
            "listed_in_section": None,
            "archive_member": None,
            "sheet": None,
            "cell_range": None,
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {"drop_blank_feature": True, "duplicate_feature_policy": "error"},
        "low_mapping_reason": None,
    }
    return ingest_table(spec, tsv, feature_map=DATA_FEATURES)


def _write_data_yaml(paper_dir: Path, tables: list[dict[str, Any]], login: str, uid: int) -> Path:
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_dir.name,
        "a4b_version": "0.1.0",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "environment": {"python": "3.13.5", "pandas": None, "openpyxl": None, "numpy": None},
        "provenance": {
            "contributor": login,
            "contributor_id": uid,
            "agent": "fake-agent",
            "model": "fake-model-1",
            "submitted_at": "2026-12-06T00:00:00Z",
        },
        "skipped_method_performance_claims": 0,
        "tables": tables,
    }
    out = paper_dir / "data.yaml"
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def _receipt_row(tbl: dict[str, Any], kind: str) -> dict[str, Any]:
    fp = tbl["output_fingerprint"]
    row: dict[str, Any] = {
        "table_id": tbl["table_id"],
        "upstream_status": "matched",
        "status": "match",
        "input_sha256": tbl["input"]["sha256"],
        "output_sha256": fp["sha256"],
        "claim_evidence_sha256": fp["claim_evidence_sha256"],
        "top_unclaimed_sha256": fp["top_unclaimed_sha256"],
    }
    if kind == "disagree":
        row["status"] = "mismatch"
        row["output_sha256"] = "1" * 64
    elif kind == "not_comparable":
        row["upstream_status"] = "upstream_file_changed"
        row["status"] = "upstream_file_changed"
    return row


def _write_receipt(paper_dir: Path, login: str, uid: int, rows: list[dict[str, Any]]) -> Path:
    doc = {
        "data_schema_version": DATA_SCHEMA_VERSION,
        "paper_id": paper_dir.name,
        "a4b_version": "0.1.0",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "provenance": {
            "contributor": login,
            "contributor_id": uid,
            "agent": "fake-agent",
            "model": "fake-model-1",
            "reproduced_at": "2026-12-06T01:00:00Z",
        },
        "tables": rows,
    }
    out = paper_dir / "reproductions" / f"{login.lower()}.yaml"
    out.parent.mkdir(exist_ok=True)
    out.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return out


def test_review_points_including_reviewer_with_no_papers(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    assert site.POINT_WEIGHTS == {"paper": 10, "claim": 1, "review": 5, "rerun": 8}

    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000101", 3, contributor="Fake-Author", reg=reg)
    p2 = _write_v03_entry(papers_root, "PMC0000102", 2, contributor="Fake-Author", reg=reg)
    _write_v03_entry(papers_root, "PMC0000103", 4, contributor="fake-both", reg=reg)

    # fake-both reviews p1 with different casing (must merge into "fake-both")
    _write_review(p1, "Fake-Both", 3001)
    # Fake-Rev-Only has NO papers and reviews both p1 and p2 (mixed casing across files)
    _write_review(p1, "Fake-Rev-Only", 3002)
    _write_review(p2, "fake-rev-only", 3002)

    exp_dir = tmp_path / "export"
    exp_summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))

    assert pts["weights"] == {"paper": 10, "claim": 1, "review": 5, "rerun": 8}
    assert pts["counts"] == {
        "contributors": 3,
        "papers": 3,
        "claims": 9,
        "reviews": 3,
        "reruns": 0,
        "points": 54,
        "entries_left_out": 0,
    }
    assert exp_summary["points"]["reviews"] == 3

    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["Fake-Author"] == {
        "contributor": "Fake-Author",
        "contributor_label": "Fake-Author",
        "papers": 2,
        "claims": 5,
        "reviews": 0,
        "reruns": 0,
        "points": 25,
    }
    assert by_row["fake-both"] == {
        "contributor": "fake-both",
        "contributor_label": "fake-both",
        "papers": 1,
        "claims": 4,
        "reviews": 1,
        "reruns": 0,
        "points": 19,
    }
    assert by_row["Fake-Rev-Only"] == {
        "contributor": "Fake-Rev-Only",
        "contributor_label": "Fake-Rev-Only",
        "papers": 0,
        "claims": 0,
        "reviews": 2,
        "reruns": 0,
        "points": 10,
    }

    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    assert by_prof["Fake-Rev-Only"]["papers"] == 0
    assert by_prof["Fake-Rev-Only"]["reviews"] == 2
    assert by_prof["Fake-Rev-Only"]["points"] == 10
    assert by_prof["Fake-Rev-Only"]["entries"] == []
    assert by_prof["fake-both"]["reviews"] == 1
    assert by_prof["fake-both"]["points"] == 19

    site_dir = tmp_path / "site"
    build_summary = web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    assert build_summary["contributor_pages"] == 3

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert "Each review counts for 5 points, or 0 if it missed its planted check." in points_html
    assert "Each data rerun receipt counts for 8 points." in points_html
    assert "<th>Reviews</th>" in points_html
    assert "<th>Reruns</th>" in points_html
    assert "Fake-Rev-Only" in points_html

    rev_only_html = (site_dir / "contributors" / "fake-rev-only" / "index.html").read_text(encoding="utf-8")
    assert "<h1>Fake-Rev-Only</h1>" in rev_only_html
    assert "0 papers, 0 claims, 2 reviews, 10 points" in rev_only_html
    assert "No submitted papers recorded for this contributor in this export." in rev_only_html


def test_claim_agreement_labels_above_and_below_minimum_and_overclaim(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    assert REVIEW_MIN_CHECKED == 20
    papers_root = tmp_path / "papers"

    # Below minimum: 10 checked claims (< 20)
    p_below = _write_v03_entry(papers_root, "PMC0000201", 10, contributor="fake-below", reg=reg)
    _write_review(p_below, "fake-checker-1", 4001)

    # Above minimum without overclaim: 20 checked (1 conflict, 19 agrees) + 1 cannot_check on a 3rd paper
    p_clean_1 = _write_v03_entry(papers_root, "PMC0000202", 10, contributor="fake-clean", reg=reg)
    p_clean_2 = _write_v03_entry(papers_root, "PMC0000203", 10, contributor="fake-clean", reg=reg)
    p_clean_3 = _write_v03_entry(papers_root, "PMC0000204", 1, contributor="fake-clean", reg=reg)
    _write_review(
        p_clean_1,
        "fake-checker-1",
        4001,
        verdict_overrides={0: {"verdict": "conflicts", "note": "opposite direction"}},
    )
    _write_review(p_clean_2, "fake-checker-1", 4001)
    _write_review(
        p_clean_3,
        "fake-checker-1",
        4001,
        verdict_overrides={0: {"verdict": "cannot_check", "note": "figure unreadable"}},
    )

    # Above minimum with overclaim: 20 checked (2 conflicts, 3 different_form with 2 overclaim, 15 agrees)
    p_over_1 = _write_v03_entry(papers_root, "PMC0000205", 10, contributor="fake-over", reg=reg)
    p_over_2 = _write_v03_entry(papers_root, "PMC0000206", 10, contributor="fake-over", reg=reg)
    _write_review(
        p_over_1,
        "fake-checker-2",
        4002,
        verdict_overrides={
            0: {"verdict": "conflicts", "note": "not significant"},
            1: {"verdict": "conflicts", "note": "wrong gene"},
            2: {"verdict": "different_form", "overclaim": True, "note": "correlation only"},
            3: {"verdict": "different_form", "overclaim": True, "note": "speculated only"},
            4: {"verdict": "different_form"},
        },
    )
    _write_review(p_over_2, "fake-checker-2", 4002)

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    by_prof = {c["contributor"]: c for c in contribs["contributors"]}

    assert by_prof["fake-below"]["checked"] == 10
    assert by_prof["fake-clean"]["checked"] == 20
    assert by_prof["fake-clean"]["conflicts"] == 1
    assert by_prof["fake-clean"]["overclaim"] == 0
    assert by_prof["fake-clean"]["cannot_check"] == 1
    assert by_prof["fake-over"]["checked"] == 20
    assert by_prof["fake-over"]["agrees"] == 15
    assert by_prof["fake-over"]["different_form"] == 3
    assert by_prof["fake-over"]["overclaim"] == 2
    assert by_prof["fake-over"]["conflicts"] == 2
    assert by_prof["fake-over"]["cannot_check"] == 0

    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)

    below_html = (site_dir / "contributors" / "fake-below" / "index.html").read_text(encoding="utf-8")
    assert f"Claims checked by other agents: 10 (a rate is shown from {REVIEW_MIN_CHECKED})." in below_html
    assert "Conflicts found:" not in below_html
    assert "Stated more strongly than the paper:" not in below_html

    clean_html = (site_dir / "contributors" / "fake-clean" / "index.html").read_text(encoding="utf-8")
    assert "Claims checked by other agents: 20. Conflicts found: 1." in clean_html
    assert "Stated more strongly than the paper:" not in clean_html
    assert "a rate is shown from" not in clean_html

    over_html = (site_dir / "contributors" / "fake-over" / "index.html").read_text(encoding="utf-8")
    assert "Claims checked by other agents: 20. Conflicts found: 2. Stated more strongly than the paper: 2." in over_html
    assert "a rate is shown from" not in over_html


def test_data_agreement_labels_above_and_below_minimum_with_casefold_match(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    assert AGREEMENT_MIN_CHECKS == 3
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    t2 = _make_data_table(tmp_path, "T2")

    # Above minimum: agreed=2, disagreed=1 (comparable=3 >= 3), not_comparable=1; login case differs from paper.yaml
    p_above = _write_v03_entry(papers_root, "PMC0000301", 2, contributor="Fake-Data-Above", reg=reg)
    _write_data_yaml(p_above, [t1, t2], login="fake-data-above", uid=5001)
    _write_receipt(p_above, "fake-repro-1", 6001, [_receipt_row(t1, "agree"), _receipt_row(t2, "disagree")])
    _write_receipt(p_above, "fake-repro-2", 6002, [_receipt_row(t1, "agree"), _receipt_row(t2, "not_comparable")])

    # Below minimum: agreed=2, disagreed=0 (comparable=2 < 3), even though not_comparable=2 makes data_checked=4
    p_below = _write_v03_entry(papers_root, "PMC0000302", 2, contributor="fake-data-below", reg=reg)
    _write_data_yaml(p_below, [t1, t2], login="fake-data-below", uid=5002)
    _write_receipt(p_below, "fake-repro-1", 6001, [_receipt_row(t1, "agree"), _receipt_row(t2, "not_comparable")])
    _write_receipt(p_below, "fake-repro-2", 6002, [_receipt_row(t1, "agree"), _receipt_row(t2, "not_comparable")])

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    by_prof = {c["contributor"]: c for c in contribs["contributors"]}

    assert by_prof["Fake-Data-Above"]["data_checked"] == 4
    assert by_prof["Fake-Data-Above"]["data_agreed"] == 2
    assert by_prof["Fake-Data-Above"]["data_disagreed"] == 1
    assert by_prof["Fake-Data-Above"]["data_not_comparable"] == 1

    assert by_prof["fake-data-below"]["data_checked"] == 4
    assert by_prof["fake-data-below"]["data_agreed"] == 2
    assert by_prof["fake-data-below"]["data_disagreed"] == 0
    assert by_prof["fake-data-below"]["data_not_comparable"] == 2

    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)

    above_html = (site_dir / "contributors" / "fake-data-above" / "index.html").read_text(encoding="utf-8")
    assert "Data tables rerun by other agents: 3. Disagreed: 1." in above_html

    below_html = (site_dir / "contributors" / "fake-data-below" / "index.html").read_text(encoding="utf-8")
    assert "Data tables rerun by other agents:" not in below_html


def test_stale_reviews_not_counted_and_reported(
    tmp_path: Path, views: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    p_fresh = _write_v03_entry(papers_root, "PMC0000401", 10, contributor="fake-stale-author", reg=reg)
    p_stale = _write_v03_entry(papers_root, "PMC0000402", 10, contributor="fake-stale-author", reg=reg)

    fresh_path = _write_review(p_fresh, "fake-stale-rev", 7001)
    stale_path = _write_review(p_stale, "fake-stale-rev", 7001)

    # Edit claims.yaml after the review so its claims_sha256 becomes stale (entry remains valid)
    claims_doc = yaml.safe_load((p_stale / "claims.yaml").read_text(encoding="utf-8"))
    claims_doc["claims"][0]["notes"] = "FAKE updated note after review"
    (p_stale / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")
    assert validate_entry(p_stale, reg=reg) == []

    capsys.readouterr()
    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    err = capsys.readouterr().err

    assert {(Path(x["path"]), x["reason"]) for x in summary["stale_reviews"]} == {
        (fresh_path, reviews_mod.FIRST_FILING_NOT_IN_GIT),
        (stale_path, reviews_mod.NOT_IN_HISTORY),
    }
    reasons = [x["reason"] for x in summary["stale_reviews"]]
    assert any(r == reviews_mod.NOT_IN_HISTORY for r in reasons)
    assert "Skipped 1 stale review from claim agreement counts." in err

    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    # Only the fresh review (10 claims) is counted, not the stale review
    assert by_prof["fake-stale-author"]["checked"] == 10
    assert by_prof["fake-stale-author"]["agrees"] == 10
    # No git history here, so the stale review earns 0 and the fresh one earns 5
    assert by_prof["fake-stale-rev"]["reviews"] == 1
    assert by_prof["fake-stale-rev"]["points"] == 5


def test_contributors_json_validation_refuses_negative_non_int_and_inconsistent_counts() -> None:
    valid_doc: dict[str, Any] = {
        "schema_version": "0.1",
        "contributors": [
            {
                "contributor": "fake-valid",
                "papers": 1,
                "claims": 2,
                "reviews": 1,
                "reruns": 0,
                "points": 17,
                "planted_checks": 1,
                "planted_caught": 1,
                "review_shared_claims": 0,
                "review_agreed_claims": 0,
                "checked": 5,
                "agrees": 3,
                "different_form": 1,
                "overclaim": 1,
                "conflicts": 1,
                "conflicts_reviews_differ": 0,
                "cannot_check": 0,
                "data_checked": 4,
                "data_agreed": 2,
                "data_disagreed": 1,
                "data_not_comparable": 1,
                "entries": [
                    {
                        "paper_id": "PMC0000501",
                        "title": "FAKE study",
                        "year": 2026,
                        "url": "https://pmc.ncbi.nlm.nih.gov/articles/PMC0000501/",
                        "entry_rel": "papers/PMC0000/PMC0000501",
                        "claims": 2,
                        "points": 12,
                        "retracted": False,
                    }
                ],
            }
        ],
    }
    assert web_build._validate_contributors_doc(valid_doc, REPO_ROOT) == valid_doc

    count_fields = (
        "reviews",
        "reruns",
        "planted_checks",
        "planted_caught",
        "checked",
        "agrees",
        "different_form",
        "overclaim",
        "conflicts",
        "cannot_check",
        "data_checked",
        "data_agreed",
        "data_disagreed",
        "data_not_comparable",
    )
    for field in count_fields:
        for bad_val in (-1, 1.5, 1.0, True, False, "2", None):
            mutated = copy.deepcopy(valid_doc)
            mutated["contributors"][0][field] = bad_val
            with pytest.raises(ValueError):
                web_build._validate_contributors_doc(mutated, REPO_ROOT)

    # Missing required field refused
    missing = copy.deepcopy(valid_doc)
    del missing["contributors"][0]["conflicts"]
    with pytest.raises(ValueError, match="contributorProfiles schema"):
        web_build._validate_contributors_doc(missing, REPO_ROOT)

    # Inconsistent claim agreement sum refused
    bad_checked = copy.deepcopy(valid_doc)
    bad_checked["contributors"][0]["checked"] = 99
    with pytest.raises(ValueError, match="disagrees with agrees"):
        web_build._validate_contributors_doc(bad_checked, REPO_ROOT)

    # overclaim > different_form refused
    bad_over = copy.deepcopy(valid_doc)
    bad_over["contributors"][0]["overclaim"] = 2
    with pytest.raises(ValueError, match="exceeds different_form"):
        web_build._validate_contributors_doc(bad_over, REPO_ROOT)

    # Inconsistent data agreement sum refused
    bad_data = copy.deepcopy(valid_doc)
    bad_data["contributors"][0]["data_checked"] = 99
    with pytest.raises(ValueError, match="disagrees with data_agreed"):
        web_build._validate_contributors_doc(bad_data, REPO_ROOT)

    # Zero papers and zero reviews refused
    bad_empty = copy.deepcopy(valid_doc)
    bad_empty["contributors"][0]["papers"] = 0
    bad_empty["contributors"][0]["reviews"] = 0
    bad_empty["contributors"][0]["planted_checks"] = 0
    bad_empty["contributors"][0]["planted_caught"] = 0
    bad_empty["contributors"][0]["entries"] = []
    with pytest.raises(ValueError, match="no papers, reviews, reruns or planted checks"):
        web_build._validate_contributors_doc(bad_empty, REPO_ROOT)


def _no_plant_entry(papers_root: Path, paper_id: str, contributor: str, reg: Registry) -> Path:
    dest = _write_v03_entry(papers_root, paper_id, 3, contributor=contributor, reg=reg)
    doc = yaml.safe_load((dest / "claims.yaml").read_text(encoding="utf-8"))
    for claim in doc["claims"]:
        claim["direction"] = "bidirectional"
    (dest / "claims.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert validate_entry(dest, reg=reg) == []
    assert planted_check(paper_id, 1, doc["claims"]) is None
    return dest


def _site_entries(papers_root: Path, reg: Registry) -> list[dict[str, Any]]:
    return site._load_site_entries(papers_root, reg)["v02_entries"]


def _build_pages(tmp_path: Path, papers_root: Path, views: Path, reg: Registry) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    return site_dir, pts, {c["contributor"]: c for c in contribs["contributors"]}


def test_rerun_receipt_points_go_to_the_rerunner_not_the_data_contributor(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    p1 = _write_v03_entry(papers_root, "PMC0000601", 2, contributor="fake-data-owner", reg=reg)
    p2 = _write_v03_entry(papers_root, "PMC0000602", 2, contributor="fake-data-owner", reg=reg)
    _write_data_yaml(p1, [t1], login="fake-data-owner", uid=8001)
    _write_data_yaml(p2, [t1], login="fake-data-owner", uid=8001)
    _write_receipt(p1, "Fake-Rerunner", 8002, [_receipt_row(t1, "agree")])
    _write_receipt(p2, "fake-rerunner", 8002, [_receipt_row(t1, "disagree")])
    _write_receipt(p2, "fake-other", 8003, [_receipt_row(t1, "agree")])

    site_dir, pts, by_prof = _build_pages(tmp_path, papers_root, views, reg)

    assert pts["weights"]["rerun"] == 8
    assert pts["counts"]["reruns"] == 3
    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["Fake-Rerunner"] == {
        "contributor": "Fake-Rerunner",
        "contributor_label": "Fake-Rerunner",
        "papers": 0,
        "claims": 0,
        "reviews": 0,
        "reruns": 2,
        "points": 16,
    }
    assert by_row["fake-other"]["reruns"] == 1 and by_row["fake-other"]["points"] == 8
    assert by_row["fake-data-owner"]["reruns"] == 0
    assert by_row["fake-data-owner"]["points"] == 2 * (10 + 2)
    assert by_prof["Fake-Rerunner"]["reruns"] == 2
    assert by_prof["Fake-Rerunner"]["papers"] == 0
    assert by_prof["Fake-Rerunner"]["points"] == 16
    assert by_prof["fake-data-owner"]["reruns"] == 0

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert "<th>Reruns</th>" in points_html
    assert "3 reruns" in points_html
    page = (site_dir / "contributors" / "fake-rerunner" / "index.html").read_text(encoding="utf-8")
    assert "0 papers, 0 claims, 2 reruns, 16 points" in page


def test_self_receipt_and_bad_receipt_stop_the_build(tmp_path: Path, views: Path, reg: Registry) -> None:
    t1 = _make_data_table(tmp_path, "T1")

    own_root = tmp_path / "own" / "papers"
    own = _write_v03_entry(own_root, "PMC0000611", 2, contributor="fake-data-owner", reg=reg)
    _write_data_yaml(own, [t1], login="fake-data-owner", uid=8101)
    _write_receipt(own, "fake-data-owner", 8102, [_receipt_row(t1, "agree")])
    with pytest.raises(DataTableError, match="self-reproduction"):
        site.contributor_points(_site_entries(own_root, reg), papers_root=own_root)
    with pytest.raises(DataTableError, match="self-reproduction"):
        export_site_data([DISEASE], own_root, views, tmp_path / "own_export", reg=reg)

    bad_root = tmp_path / "bad" / "papers"
    bad = _write_v03_entry(bad_root, "PMC0000612", 2, contributor="fake-data-owner", reg=reg)
    _write_data_yaml(bad, [t1], login="fake-data-owner", uid=8101)
    receipt = _write_receipt(bad, "fake-rerunner", 8103, [_receipt_row(t1, "agree")])
    doc = yaml.safe_load(receipt.read_text(encoding="utf-8"))
    del doc["tables"][0]["output_sha256"]
    receipt.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(DataTableError):
        export_site_data([DISEASE], bad_root, views, tmp_path / "bad_export", reg=reg)


def test_missed_plant_earns_zero_and_caught_line_counts_it(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000701", 3, contributor="fake-author", reg=reg)
    p2 = _write_v03_entry(papers_root, "PMC0000702", 3, contributor="fake-author", reg=reg)
    p3 = _write_v03_entry(papers_root, "PMC0000703", 3, contributor="fake-author", reg=reg)
    _write_review(p1, "Fake-Sharp", 9001)
    _write_review(p2, "fake-sharp", 9001, catch_plant=False)
    _write_review(p3, "fake-careless", 9002, catch_plant=False)

    stale: list[dict[str, str]] = []
    record = reviewer_plant_record(papers_root, stale_reviews=stale)
    assert (record["fake-sharp"]["planted"], record["fake-sharp"]["caught"]) == (2, 1)
    assert (record["fake-careless"]["planted"], record["fake-careless"]["caught"]) == (1, 0)

    site_dir, pts, by_prof = _build_pages(tmp_path, papers_root, views, reg)
    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["Fake-Sharp"]["reviews"] == 1 and by_row["Fake-Sharp"]["points"] == 5
    assert by_row["fake-careless"]["reviews"] == 0 and by_row["fake-careless"]["points"] == 0
    assert pts["counts"]["reviews"] == 1
    for login, prof in by_prof.items():
        rec = record.get(login.casefold())
        if rec:
            assert (prof["planted_checks"], prof["planted_caught"]) == (rec["planted"], rec["caught"])

    sharp = (site_dir / "contributors" / "fake-sharp" / "index.html").read_text(encoding="utf-8")
    assert "Planted checks caught: 1 of 2." in sharp
    careless = (site_dir / "contributors" / "fake-careless" / "index.html").read_text(encoding="utf-8")
    assert "Planted checks caught: 0 of 1." in careless


def test_review_of_paper_without_plant_earns_five_and_shows_no_caught_line(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _no_plant_entry(papers_root, "PMC0000801", "fake-author", reg)
    _write_review(p1, "fake-plain-rev", 9101, catch_plant=False)

    site_dir, pts, by_prof = _build_pages(tmp_path, papers_root, views, reg)
    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["fake-plain-rev"]["reviews"] == 1 and by_row["fake-plain-rev"]["points"] == 5
    assert by_prof["fake-plain-rev"]["planted_checks"] == 0
    page = (site_dir / "contributors" / "fake-plain-rev" / "index.html").read_text(encoding="utf-8")
    assert "Planted checks caught" not in page


def test_review_failing_semantic_checks_is_named_and_earns_nothing_in_the_export(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000901", 12, contributor="fake-author", reg=reg)
    review = _write_review(p1, "fake-short-rev", 9201)
    doc = yaml.safe_load(review.read_text(encoding="utf-8"))
    doc["verdicts"].pop(0)
    review.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    with pytest.raises(ReviewError, match="verdicts must cover exactly the sample"):
        review_tally(papers_root)
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert [Path(x["path"]) for x in summary["invalid_reviews"]] == [review]
    assert "verdicts must cover exactly the sample" in summary["invalid_reviews"][0]["reason"]
    contribs = json.loads((tmp_path / "export" / "contributors.json").read_text(encoding="utf-8"))
    assert "fake-short-rev" not in {c["contributor"] for c in contribs["contributors"]}


def _append_claim(paper_dir: Path, reg: Registry) -> None:
    doc = yaml.safe_load((paper_dir / "claims.yaml").read_text(encoding="utf-8"))
    doc["claims"].append(_make_claim(paper_dir.name, len(doc["claims"]) + 1))
    (paper_dir / "claims.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert validate_entry(paper_dir, reg=reg) == []


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=fake", "-c", "user.email=fake",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


def _commit_all(root: Path, message: str) -> None:
    if not (root / ".git").exists():
        _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)


def _check_site_validators(exp_dir: Path) -> None:
    web_build._validate_points_doc(json.loads((exp_dir / "points.json").read_text(encoding="utf-8")), REPO_ROOT)
    web_build._validate_contributors_doc(
        json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8")), REPO_ROOT
    )


def test_honest_review_gone_stale_is_scored_on_the_version_it_reviewed(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000101", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9301)
    _commit_all(papers_root, "entry and review")
    _append_claim(p1, reg)
    _commit_all(papers_root, "author adds a claim")

    site_dir, pts, by_prof = _build_pages(tmp_path, papers_root, views, reg)
    _check_site_validators(tmp_path / "export")
    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["fake-rev"]["reviews"] == 1 and by_row["fake-rev"]["points"] == 5
    assert (by_prof["fake-rev"]["planted_checks"], by_prof["fake-rev"]["planted_caught"]) == (1, 1)
    page = (site_dir / "contributors" / "fake-rev" / "index.html").read_text(encoding="utf-8")
    assert "Planted checks caught: 1 of 1." in page


def test_stale_review_that_missed_the_plant_stays_at_zero(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000102", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-miss", 9302, catch_plant=False)
    _commit_all(papers_root, "entry and review")
    _append_claim(p1, reg)
    _commit_all(papers_root, "author adds a claim")

    site_dir, pts, by_prof = _build_pages(tmp_path, papers_root, views, reg)
    _check_site_validators(tmp_path / "export")
    by_row = {r["contributor"]: r for r in pts["rows"]}
    assert by_row["fake-miss"]["reviews"] == 0 and by_row["fake-miss"]["points"] == 0
    page = (site_dir / "contributors" / "fake-miss" / "index.html").read_text(encoding="utf-8")
    assert "Planted checks caught: 0 of 1." in page


def test_stale_review_whose_version_is_not_in_history_earns_zero_and_is_named(
    tmp_path: Path, views: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000103", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9303)
    _append_claim(p1, reg)
    _commit_all(papers_root, "only the edited version was ever committed")

    capsys.readouterr()
    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    assert "not found in git history" in capsys.readouterr().err
    assert any(x["reason"] == reviews_mod.ANCHOR_MISMATCH for x in summary["stale_reviews"])
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    assert "fake-rev" not in {r["contributor"] for r in pts["rows"]}
    _check_site_validators(exp_dir)


def test_review_made_stale_and_then_reverted_counts_as_fresh(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000104", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9304)
    original = (p1 / "claims.yaml").read_bytes()
    _append_claim(p1, reg)
    stale: list[dict[str, str]] = []
    assert "fake-rev" not in review_tally(papers_root, stale_reviews=stale)
    assert len(stale) == 1
    (p1 / "claims.yaml").write_bytes(original)
    stale = []
    assert review_tally(papers_root, stale_reviews=stale)["fake-rev"]["reviews"] == 1
    assert [x["reason"] for x in stale] == [reviews_mod.FIRST_FILING_NOT_IN_GIT]


def test_no_history_gives_zero_names_the_review_and_the_export_finishes(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000105", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9305)
    _append_claim(p1, reg)
    assert reviews_mod.claims_doc_at(p1, yaml.safe_load(
        (p1 / "reviews" / "fake-rev.yaml").read_text(encoding="utf-8"))["claims_sha256"]) is None
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert [x["reason"] for x in summary["stale_reviews"]].count(reviews_mod.NOT_IN_HISTORY) == 1
    _check_site_validators(tmp_path / "export")


def test_review_tally_never_emits_an_empty_row(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000111", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9311, catch_plant=False)
    rows = review_tally(papers_root)
    assert rows["fake-rev"]["reviews"] == 0 and rows["fake-rev"]["planted"] == 1
    for row in rows.values():
        assert row["reviews"] > 0 or row["planted"] > 0
    _append_claim(p1, reg)
    assert "fake-rev" not in review_tally(papers_root)


def test_stale_review_still_fails_the_checks_that_do_not_use_claims(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000121", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-author", 9321)
    _append_claim(p1, reg)
    with pytest.raises(ReviewError, match="is the paper's contributor"):
        review_tally(papers_root)
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert len(summary["invalid_reviews"]) == 1
    assert "is the paper's contributor" in summary["invalid_reviews"][0]["reason"]


def test_plant_record_and_site_tally_share_one_count(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000131", 10, contributor="fake-author", reg=reg)
    p2 = _no_plant_entry(papers_root, "PMC0000132", "fake-author", reg)
    p3 = _write_v03_entry(papers_root, "PMC0000133", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9331)
    _write_review(p2, "fake-rev", 9331)
    _write_review(p3, "fake-other", 9332, catch_plant=False)
    record = reviewer_plant_record(papers_root)
    tally = review_tally(papers_root)
    assert record == {"fake-rev": {"login": "fake-rev", "planted": 1, "caught": 1},
                      "fake-other": {"login": "fake-other", "planted": 1, "caught": 0}}
    assert tally["fake-rev"] == {"login": "fake-rev", "reviews": 2, "planted": 1, "caught": 1}

    review = p1 / "reviews" / "fake-rev.yaml"
    doc = yaml.safe_load(review.read_text(encoding="utf-8"))
    doc["paper_id"] = "PMC0000999"
    review.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(ReviewError, match="does not match folder"):
        reviewer_plant_record(papers_root)


def test_reviewer_and_rerunner_only_page_copy(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    p1 = _write_v03_entry(papers_root, "PMC0000141", 10, contributor="fake-author", reg=reg)
    _write_data_yaml(p1, [t1], login="fake-author", uid=9401)
    _write_review(p1, "fake-both-rev", 9402)
    _write_receipt(p1, "fake-both-rev", 9402, [_receipt_row(t1, "agree")])

    site_dir, _, _ = _build_pages(tmp_path, papers_root, views, reg)
    page = (site_dir / "contributors" / "fake-both-rev" / "index.html").read_text(encoding="utf-8")
    assert "Claims checked by other agents" not in page
    assert "Planted checks caught: 1 of 1." in page
    assert "1 review, 1 data rerun | " in page
    assert "1 review and 1 data rerun" in page.replace("%20", " ")


def test_reviews_and_receipts_on_excluded_papers_earn_nothing(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    _write_v03_entry(papers_root, "PMC0000151", 10, contributor="fake-author", reg=reg)
    bad = _write_v03_entry(papers_root, "PMC0000152", 10, contributor="fake-author", reg=reg)
    _write_review(bad, "fake-ghost-rev", 9501)
    (bad / "reproductions").mkdir()
    (bad / "reproductions" / "fake-ghost.yaml").write_text("not: [valid", encoding="utf-8")
    (bad / "experiments.yaml").write_text("garbage: [", encoding="utf-8")

    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    assert len(summary["excluded_entries"]) == 1
    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    assert {r["contributor"] for r in pts["rows"]} == {"fake-author"}
    assert pts["counts"]["reviews"] == 0 and pts["counts"]["reruns"] == 0


def test_export_scans_reviews_and_receipts_once(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000161", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9601)
    calls = {"reviews": 0, "reruns": 0}
    real_tally, real_reruns = reviews_mod.review_tally, site._rerun_counts_by_login

    def counted_tally(*a: Any, **k: Any) -> Any:
        calls["reviews"] += 1
        return real_tally(*a, **k)

    def counted_reruns(*a: Any, **k: Any) -> Any:
        calls["reruns"] += 1
        return real_reruns(*a, **k)

    monkeypatch.setattr(reviews_mod, "review_tally", counted_tally)
    monkeypatch.setattr(site, "_rerun_counts_by_login", counted_reruns)
    export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert calls == {"reviews": 1, "reruns": 1}


def test_failing_data_yaml_is_named_and_left_out_without_stopping_the_export(
    tmp_path: Path, views: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    good = _write_v03_entry(papers_root, "PMC0000171", 2, contributor="fake-good-owner", reg=reg)
    _write_data_yaml(good, [t1], login="fake-good-owner", uid=9701)
    _write_receipt(good, "fake-rerunner", 9703, [_receipt_row(t1, "agree")])
    bad = _write_v03_entry(papers_root, "PMC0000172", 2, contributor="fake-bad-owner", reg=reg)
    data_path = _write_data_yaml(bad, [t1], login="fake-bad-owner", uid=9702)
    _write_receipt(bad, "fake-other-rerunner", 9704, [_receipt_row(t1, "agree")])
    doc = yaml.safe_load(data_path.read_text(encoding="utf-8"))
    doc["tables"][0]["output_fingerprint"]["top_unclaimed_sha256"] = "f" * 64
    data_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert not check_data_entry(bad)["passed"]
    _write_review(bad, "fake-bad-paper-rev", 9705)

    capsys.readouterr()
    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    err = capsys.readouterr().err
    assert [x["paper_id"] for x in summary["data_excluded"]] == ["PMC0000172"]
    assert "PMC0000172" in err and "PMC0000171" not in err

    pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    by_row = {r["contributor"]: r for r in pts["rows"]}
    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    assert by_row["fake-rerunner"]["reruns"] == 1
    assert by_row["fake-bad-paper-rev"]["reviews"] == 1
    assert "fake-other-rerunner" not in by_row
    assert by_prof["fake-good-owner"]["data_checked"] == 1
    assert by_prof["fake-good-owner"]["data_agreed"] == 1
    assert by_prof["fake-bad-owner"]["data_checked"] == 0
    web_build._validate_points_doc(pts, REPO_ROOT)
    web_build._validate_contributors_doc(contribs, REPO_ROOT)


def test_excluded_papers_are_never_read_by_agreement_counts(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    good = _write_v03_entry(papers_root, "PMC0000180", 10, contributor="fake-author", reg=reg)
    _write_review(good, "fake-good-rev", 9801)
    p_valid = _write_v03_entry(papers_root, "PMC0000181", 10, contributor="fake-author", reg=reg)
    _write_review(p_valid, "fake-rev-a", 9802)
    p_broken_review = _write_v03_entry(papers_root, "PMC0000182", 10, contributor="fake-author", reg=reg)
    (p_broken_review / "reviews").mkdir()
    (p_broken_review / "reviews" / "fake-rev-b.yaml").write_text("not: [valid", encoding="utf-8")
    p_broken_claims = _write_v03_entry(papers_root, "PMC0000183", 10, contributor="fake-author", reg=reg)
    _write_review(p_broken_claims, "fake-rev-c", 9803)
    (p_broken_claims / "claims.yaml").write_text("claims: [", encoding="utf-8")
    p_receipt = _write_v03_entry(papers_root, "PMC0000184", 2, contributor="fake-data-owner", reg=reg)
    _write_data_yaml(p_receipt, [t1], login="fake-data-owner", uid=9804)
    (p_receipt / "reproductions").mkdir()
    (p_receipt / "reproductions" / "fake-rr.yaml").write_text("not: [valid", encoding="utf-8")
    for folder in (p_valid, p_broken_review, p_broken_claims, p_receipt):
        (folder / "experiments.yaml").write_text("garbage: [", encoding="utf-8")

    exp_dir = tmp_path / "export"
    summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    assert len(summary["excluded_entries"]) == 4
    contribs = json.loads((exp_dir / "contributors.json").read_text(encoding="utf-8"))
    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    assert by_prof["fake-author"]["checked"] == 10
    assert set(by_prof) == {"fake-author", "fake-good-rev"}


def test_review_on_paper_without_contributor_still_gets_the_other_checks(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    p1 = _write_v03_entry(papers_root, "PMC0000191", 10, contributor="fake-author", reg=reg)
    doc = yaml.safe_load((p1 / "paper.yaml").read_text(encoding="utf-8"))
    del doc["provenance"]
    (p1 / "paper.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _write_data_yaml(p1, [t1], login="fake-data-owner", uid=5001)

    review = _write_review(p1, "fake-a", 9901)
    rdoc = yaml.safe_load(review.read_text(encoding="utf-8"))
    rdoc["paper_id"] = "PMC9999999"
    review.write_text(yaml.safe_dump(rdoc, sort_keys=False), encoding="utf-8")
    with pytest.raises(ReviewError, match="does not match folder"):
        review_tally(papers_root)

    review.unlink()
    _write_review(p1, "fake-b", 5001)
    with pytest.raises(ReviewError, match="is the paper's contributor"):
        review_tally(papers_root)

    (p1 / "reviews" / "fake-b.yaml").unlink()
    _write_review(p1, "fake-c", 9903)
    assert review_tally(papers_root)["fake-c"]["reviews"] == 1


def test_review_stays_countable_after_claims_edited_to_empty(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000195", 10, contributor="fake-author", reg=reg)
    _write_review(p1, "fake-rev", 9951)
    doc = yaml.safe_load((p1 / "claims.yaml").read_text(encoding="utf-8"))
    doc["claims"] = []
    (p1 / "claims.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    stale: list[dict[str, str]] = []
    assert "fake-rev" not in review_tally(papers_root, stale_reviews=stale)
    assert [x["reason"] for x in stale] == [reviews_mod.NOT_IN_HISTORY]


def test_only_dirs_limits_every_review_and_data_reader(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    t1 = _make_data_table(tmp_path, "T1")
    p1 = _write_v03_entry(papers_root, "PMC0000196", 10, contributor="fake-author", reg=reg)
    p2 = _write_v03_entry(papers_root, "PMC0000197", 2, contributor="fake-data-owner", reg=reg)
    _write_review(p1, "fake-rev", 9961)
    _write_data_yaml(p2, [t1], login="fake-data-owner", uid=9962)
    _write_receipt(p2, "fake-rr", 9963, [_receipt_row(t1, "agree")])
    (p1 / "claims.yaml").write_text("claims: [", encoding="utf-8")
    keep = {p2.resolve()}
    assert reviews_mod.contributor_claim_agreement(papers_root, only_dirs=keep) == {}
    assert reviewer_plant_record(papers_root, only_dirs=keep) == {}
    assert review_tally(papers_root, only_dirs=keep) == {}
    from a4b.data_tables import contributor_agreement

    assert contributor_agreement(papers_root, only_dirs=set()) == {}
    assert contributor_agreement(papers_root, only_dirs=keep)[9962]["agreed"] == 1


def _write_backed_data(paper_dir: Path, claim_id: str | None) -> None:
    table = {
        "table_id": "t1",
        "source": {"supplement_filename": "table_s1.xlsx", "archive_member": None, "accession": None,
                   "sheet": "Sheet1", "cell_range": "A1:F90"},
        "columns": {"feature": "gene", "effect_value": "log2FC", "p_value": "pval", "p_adjust": "padj", "se": None},
        "claim_evidence": [] if claim_id is None else [
            {"claim_id": claim_id, "feature_label": "GENE1", "effect_value": 1.5, "p_value": 0.01,
             "p_adjust": 0.04, "source_row_index": 7}],
    }
    (paper_dir / "data.yaml").write_text(
        yaml.safe_dump({"provenance": {"contributor_id": 1}, "tables": [table]}), encoding="utf-8")


def _review_with_data_supports(p1: Path, reviewer: str, rid: int) -> tuple[Path, str]:
    claims = yaml.safe_load((p1 / "claims.yaml").read_text(encoding="utf-8"))["claims"]
    backed = review_sample(p1.name, rid, [c["claim_id"] for c in claims])[0]
    _write_backed_data(p1, backed)
    review = _write_review(p1, reviewer, rid)
    doc = yaml.safe_load(review.read_text(encoding="utf-8"))
    for v in doc["verdicts"]:
        if v["claim_id"] == backed:
            v["data_supports"] = "yes"
    review.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return review, backed


def test_fresh_review_survives_a_later_data_yaml_change(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000201", 10, contributor="fake-author", reg=reg)
    _, backed = _review_with_data_supports(p1, "fake-rev", 9701)
    assert review_tally(papers_root)["fake-rev"]["reviews"] == 1
    _write_backed_data(p1, None)

    changed: list[dict[str, str]] = []
    row = review_tally(papers_root, data_changed_reviews=changed)["fake-rev"]
    assert row["reviews"] == 1 and row["planted"] == 1 and row["caught"] == 1
    assert [x["reason"] for x in changed] == [reviews_mod.DATA_CHANGED]
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert [x["reason"] for x in summary["data_changed_reviews"]] == [reviews_mod.DATA_CHANGED]
    pts = json.loads((tmp_path / "export" / "points.json").read_text(encoding="utf-8"))
    assert {r["contributor"]: r for r in pts["rows"]}["fake-rev"]["points"] == 5


def test_history_found_stale_review_survives_a_later_data_yaml_change(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    p1 = _write_v03_entry(papers_root, "PMC0000202", 10, contributor="fake-author", reg=reg)
    _review_with_data_supports(p1, "fake-rev", 9702)
    _commit_all(papers_root, "entry, data and review")
    _append_claim(p1, reg)
    _write_backed_data(p1, None)
    _commit_all(papers_root, "claim added, data changed")

    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert [x["reason"] for x in summary["data_changed_reviews"]] == [reviews_mod.DATA_CHANGED]
    assert reviews_mod.NOT_IN_HISTORY not in [x["reason"] for x in summary["stale_reviews"]]
    pts = json.loads((tmp_path / "export" / "points.json").read_text(encoding="utf-8"))
    assert {r["contributor"]: r for r in pts["rows"]}["fake-rev"]["points"] == 5


def _break_review(path: Path) -> None:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["verdicts"].pop(0)
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def test_export_names_and_leaves_out_an_invalid_review_instead_of_raising(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    good = _write_v03_entry(papers_root, "PMC0000601", 10, contributor="fake-author", reg=reg)
    bad = _write_v03_entry(papers_root, "PMC0000602", 10, contributor="fake-author", reg=reg)
    _write_review(good, "fake-rev", 9601)
    broken = _write_review(bad, "fake-rev", 9601)
    _break_review(broken)
    with pytest.raises(ReviewError):
        review_tally(papers_root)
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    assert [Path(x["path"]) for x in summary["invalid_reviews"]] == [broken]
    contribs = json.loads((tmp_path / "export" / "contributors.json").read_text(encoding="utf-8"))
    by_prof = {c["contributor"]: c for c in contribs["contributors"]}
    assert by_prof["fake-rev"]["reviews"] == 1
    _check_site_validators(tmp_path / "export")


def test_scoped_export_ignores_a_bad_review_and_a_bad_receipt_on_another_paper(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    mine = _write_v03_entry(papers_root, "PMC0000603", 10, contributor="fake-author", reg=reg)
    other = _write_v03_entry(papers_root, "PMC0000604", 10, contributor="fake-author", reg=reg)
    _write_review(mine, "fake-rev", 9602)
    _break_review(_write_review(other, "fake-rev", 9602))
    (other / "reproductions").mkdir()
    (other / "reproductions" / "fake-rerunner.yaml").write_text("not: a receipt\n", encoding="utf-8")
    with pytest.raises(DataTableError):
        export_site_data([DISEASE], papers_root, views, tmp_path / "all", reg=reg)
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "scoped", reg=reg,
                               only_dirs={mine.resolve()})
    assert summary["invalid_reviews"] == [] and summary["data_excluded"] == []
    contribs = json.loads((tmp_path / "scoped" / "contributors.json").read_text(encoding="utf-8"))
    assert {c["contributor"]: c for c in contribs["contributors"]}["fake-rev"]["reviews"] == 1


def test_scoped_export_still_reports_an_invalid_review_in_its_own_folder(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    mine = _write_v03_entry(papers_root, "PMC0000605", 10, contributor="fake-author", reg=reg)
    broken = _write_review(mine, "fake-rev", 9603)
    _break_review(broken)
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "scoped", reg=reg,
                               only_dirs={mine.resolve()})
    assert [Path(x["path"]) for x in summary["invalid_reviews"]] == [broken]


def test_export_writes_the_reviews_it_left_out_with_their_reasons(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    good = _write_v03_entry(papers_root, "PMC0000606", 10, contributor="fake-author", reg=reg)
    _write_review(good, "fake-rev", 9604)
    broken = _write_review(good, "fake-rev2", 9605)
    _break_review(broken)
    summary = export_site_data([DISEASE], papers_root, views, tmp_path / "export", reg=reg)
    rows = (tmp_path / "export" / summary["review_exclusions_file"]).read_text(encoding="utf-8").splitlines()
    assert rows[0] == "review,outcome,reason"
    assert len(rows) == 3
    assert sum("fake-rev2.yaml,invalid_left_out," in r for r in rows) == 1
    assert sum("fake-rev.yaml,scored_on_current_file," in r for r in rows) == 1


def test_points_and_profiles_without_a_scan_name_invalid_reviews_on_stderr(
    tmp_path: Path, reg: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    paper = _write_v03_entry(papers_root, "PMC0000607", 10, contributor="fake-author", reg=reg)
    _break_review(_write_review(paper, "fake-rev", 9606))
    capsys.readouterr()
    site.contributor_points(_site_entries(papers_root, reg), papers_root=papers_root)
    assert "invalid review" in capsys.readouterr().err
    site.contributor_profiles(_site_entries(papers_root, reg), papers_root=papers_root)
    assert "invalid review" in capsys.readouterr().err


def test_warn_unscored_reviews_distinguishes_first_filing_reasons_from_missing_claims_history(
    capsys: pytest.CaptureFixture[str],
) -> None:
    for reason, expected in (
        (reviews_mod.FIRST_FILING_NOT_IN_GIT, "scored 1 review on the file as it is now: the folder is in no git repository"),
        (reviews_mod.FIRST_FILING_UNTRACKED, "scored 1 review on the file as it is now: the review file is not tracked by git"),
        (reviews_mod.FIRST_FILING_UNREADABLE, "gave 0 points to 1 review: first filing of the review cannot be read from git"),
        (reviews_mod.FIRST_FILING_OTHER_ACCOUNT, "gave 0 points to 1 review: first filing of the review was filed by another account"),
        (reviews_mod.FIRST_FILING_MERGE_COMMIT, "gave 0 points to 1 review: first filing of the review reached main in a merge commit"),
    ):
        capsys.readouterr()
        site._warn_unscored_reviews([{"path": "p/reviews/r.yaml", "reason": reason}])
        err = capsys.readouterr().err
        assert expected in err
        assert "not found in git history" not in err

    capsys.readouterr()
    site._warn_unscored_reviews([{"path": "p/reviews/r.yaml", "reason": reviews_mod.NOT_IN_HISTORY}])
    assert "gave 0 points to 1 stale review: the reviewed claims version was not found in git history." in capsys.readouterr().err
