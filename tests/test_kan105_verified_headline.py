"""KAN-105: count only verified claims in the compiled headline view and label unverified/disputed claims separately."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import socket
import sqlite3
import sys
from typing import Any

import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from a4b import paper_check_v02, paper_text  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.compiler import (  # noqa: E402
    LINK_COLUMNS,
    VERIFIED_STATUSES,
    _claim_verification_status,
    compile_map,
    render_question_view,
)
from a4b.reviews import planted_check, review_task  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    patch_registry_load,
)

HUMAN = "NCBITaxon:9606"
CONTRAST_ID = "GSE_SYNTH_105.ko_vs_ctrl"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(paper_text, "_http_get", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("no http")))
    patch_registry_load(monkeypatch)


def _bio_claim(
    claim_id: str,
    *,
    gene_id: str,
    gene_label: str,
    quote: str,
    as_object: bool = False,
) -> dict[str, Any]:
    if as_object:
        return {
            "claim_id": claim_id,
            "subject": {
                "action": "treatment",
                "entity": {"kind": "chemical", "id": "CHEBI:9168", "label": "rapamycin"},
            },
            "predicate": "decreases",
            "object": {"kind": "rna", "label": gene_label, "id": gene_id},
            "direction": "decrease",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CTRL"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": quote},
        }
    return {
        "claim_id": claim_id,
        "subject": {"kind": "rna", "label": gene_label, "id": gene_id},
        "predicate": "differs_between",
        "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CTRL"}},
        "context_id": "ctx1",
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": quote},
    }


def _write_entry(
    papers_root: Path,
    paper_id: str,
    claims: list[dict[str, Any]],
    *,
    links: list[dict[str, Any]] | None = None,
    contributor: str = "fake_contrib",
    retracted: bool = False,
) -> Path:
    folder = papers_root / paper_id[:7] / paper_id
    folder.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE study {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": retracted,
        "provenance": {"contributor": contributor, "agent": "fake-agent", "model": "fake-model"},
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
            "cell_type": [],
            "disease_state": {"kind": "disease", "label": "synthetic fixture condition A", "id": SYNTH_DISEASE},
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
    (folder / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (folder / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (folder / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    if links is not None:
        (folder / "links.yaml").write_text(
            yaml.safe_dump({**head, "links": links}, sort_keys=False),
            encoding="utf-8",
        )
    return folder


def _write_review(
    folder: Path,
    reviewer: str,
    reviewer_id: int,
    verdicts_by_cid: dict[str, dict[str, Any]],
) -> None:
    raw = (folder / "claims.yaml").read_bytes()
    claims = yaml.safe_load(raw)["claims"]
    plant = planted_check(folder.name, reviewer_id, claims)
    verdicts: list[dict[str, Any]] = []
    for cl in review_task(folder.name, reviewer_id, claims):
        cid = cl["claim_id"]
        if plant is not None and cid == plant["claim_id"]:
            verdicts.append(
                {
                    "claim_id": cid,
                    "verdict": "conflicts",
                    "quote": "A sentence from the paper.",
                    "where": "Results",
                    "note": "Planted check flipped.",
                }
            )
            continue
        spec = verdicts_by_cid[cid]
        item: dict[str, Any] = {
            "claim_id": cid,
            "verdict": spec["verdict"],
            "quote": "A sentence from the paper.",
            "where": "Results",
        }
        if spec["verdict"] == "conflicts":
            item["note"] = "Disputed in synthetic review."
        verdicts.append(item)
    doc = {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": hashlib.sha256(raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "fake-model",
            "reviewed_at": "2026-12-10",
        },
        "verdicts": verdicts,
    }
    rpath = folder / "reviews" / f"{reviewer.lower()}.yaml"
    rpath.parent.mkdir(exist_ok=True)
    rpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")


def _write_contrast_and_vectors(repo: Path, vectors_dir: Path) -> None:
    cdir = repo / "datasets" / "GSE_SYNTH_105" / "contrasts"
    cdir.mkdir(parents=True, exist_ok=True)
    (cdir / "ko_vs_ctrl.yaml").write_text(
        f"contrast_id: {CONTRAST_ID}\ndataset_id: GSE_SYNTH_105\nquestion_title: Synthetic KO\nunit_of_replication: donor\n",
        encoding="utf-8",
    )
    features = [
        # holds: beta_m0=1.2, beta_m1=1.1
        ("SYNTH_MV_FEAT", 1.2, 0.15, 1.1, 0.18, 0.002),
        # magnitude_attenuated: beta_m0=1.2, beta_m1=0.25
        ("SYNTH_RV_FEAT", 1.2, 0.15, 0.25, 0.18, 0.01),
        # sign_reversed: beta_m0=1.2, beta_m1=-1.0 (unverified claim must not leak into verified rollup)
        ("SYNTH_UV_FEAT", 1.2, 0.15, -1.0, 0.18, 0.003),
        # magnitude_attenuated: beta_m0=1.2, beta_m1=0.30 (disputed claim must not leak into verified rollup)
        ("SYNTH_DP_FEAT", 1.2, 0.15, 0.30, 0.18, 0.02),
    ]
    rows: list[dict[str, Any]] = []
    for fid, eff0, se0, eff1, se1, q1 in features:
        rows.extend(
            [
                {
                    "contrast_id": CONTRAST_ID,
                    "model_id": "m0_author",
                    "model_status": "estimable",
                    "feature_id": fid,
                    "effect": eff0,
                    "std_error": se0,
                    "q_value": 0.001,
                    "z_stat": eff0 / se0,
                    "n_units_case": 4,
                    "n_units_ref": 4,
                },
                {
                    "contrast_id": CONTRAST_ID,
                    "model_id": "m1_replicate_adjusted",
                    "model_status": "estimable",
                    "feature_id": fid,
                    "effect": eff1,
                    "std_error": se1,
                    "q_value": q1,
                    "z_stat": eff1 / se1,
                    "n_units_case": 4,
                    "n_units_ref": 4,
                },
                {
                    "contrast_id": CONTRAST_ID,
                    "model_id": "m2_composition_adjusted",
                    "model_status": "estimable",
                    "feature_id": fid,
                    "effect": eff1,
                    "std_error": se1,
                    "q_value": q1,
                    "z_stat": eff1 / se1,
                    "n_units_case": 4,
                    "n_units_ref": 4,
                },
            ]
        )
    vectors_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(vectors_dir / f"{CONTRAST_ID}.parquet")


def _link(claim_id: str, feature_id: str, *, link_status: str = "rubric_confirmed") -> dict[str, Any]:
    return {
        "claim_id": claim_id,
        "contrast_id": CONTRAST_ID,
        "link_status": link_status,
        "link_type": "same_experiment",
        "variable_match": "exact",
        "context_match": "exact",
        "modality_match": "same",
        "feature_id": feature_id,
        "notes": "Synthetic link",
    }


def _repo_skeleton(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    return repo


@pytest.mark.slow
def test_verified_only_headline_and_labelled_sections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert VERIFIED_STATUSES == {"machine_verified", "reader_verified"}
    assert "verification_status" in LINK_COLUMNS

    repo = _repo_skeleton(tmp_path)
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vectors = tmp_path / "vectors"
    _write_contrast_and_vectors(repo, vectors)

    # 1. machine_verified
    p_mv = "PMC0000851"
    q_mv = "SYNTH_GENE_A increased in synthetic condition A."
    f_mv = _write_entry(
        papers,
        p_mv,
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q_mv)],
        links=[_link("c01", "SYNTH_MV_FEAT")],
        contributor="fake_contrib_mv",
    )
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(f"## Results\n{q_mv}\n", "fetched", {"pmcid": p_mv}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(f_mv, verifications_dir=vdir)["result"] == "passed"

    # 2. reader_verified
    p_rv = "PMC0000852"
    f_rv = _write_entry(
        papers,
        p_rv,
        [_bio_claim("c01", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote="SYNTH_GENE_B increased.")],
        links=[_link("c01", "SYNTH_RV_FEAT")],
        contributor="fake_contrib_rv",
    )
    _write_review(f_rv, "fake-rev-rv", 701, {"c01": {"verdict": "agrees"}})

    # 3. unverified
    p_uv = "PMC0000853"
    _write_entry(
        papers,
        p_uv,
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote="Unverified gene RNA increased.")],
        links=[_link("c01", "SYNTH_UV_FEAT")],
        contributor="fake_contrib_uv",
    )

    # 4. disputed
    p_dp = "PMC0000854"
    f_dp = _write_entry(
        papers,
        p_dp,
        [_bio_claim("c01", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote="Disputed claim.")],
        links=[_link("c01", "SYNTH_DP_FEAT")],
        contributor="fake_contrib_dp",
    )
    _write_review(f_dp, "fake-rev-dp", 702, {"c01": {"verdict": "conflicts"}})

    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vectors, db_path, repo_root=repo)

    assert summary["n_papers"] == 4
    assert summary["n_claims"] == 4
    assert summary["n_verified_claims"] == 2
    assert summary["n_unverified_claims"] == 1
    assert summary["n_disputed_claims"] == 1
    assert summary["claims_by_verification_status"] == {
        "unverified": 1,
        "machine_verified": 1,
        "reader_verified": 1,
        "disputed": 1,
    }
    assert summary["n_links"] == 4
    assert summary["n_verified_links"] == 2
    assert summary["n_unverified_links"] == 1
    assert summary["n_disputed_links"] == 1
    assert summary["n_verified_rubric_confirmed_links"] == 2
    assert summary["links_by_verification_status"] == {
        "unverified": 1,
        "machine_verified": 1,
        "reader_verified": 1,
        "disputed": 1,
    }
    assert summary["verified_headline"] == {
        "verified_statuses": ["machine_verified", "reader_verified"],
        "excludes_retracted": True,
        "n_claims": 2,
        "n_papers": 2,
        "n_links": 2,
        "n_rubric_confirmed_links": 2,
        "claims_by_verification_status": {"machine_verified": 1, "reader_verified": 1},
        "links_by_verification_status": {"machine_verified": 1, "reader_verified": 1},
        "model_comparison_counts": {"holds": 1, "magnitude_attenuated": 1},
        "link_reproduction_counts": {"not_computable": 2},
    }

    conn = sqlite3.connect(db_path)
    try:
        link_statuses = dict(conn.execute("SELECT claim_id, verification_status FROM links"))
    finally:
        conn.close()
    assert link_statuses == {
        f"{p_mv}.c01": "machine_verified",
        f"{p_rv}.c01": "reader_verified",
        f"{p_uv}.c01": "unverified",
        f"{p_dp}.c01": "disputed",
    }

    view = render_question_view(db_path)
    assert "Headline Verified Claims (machine_verified + reader_verified): 2 (machine_verified=1, reader_verified=1)" in view
    assert "Non-Headline Claims: unverified=1, disputed=1 (total_claims=4)" in view
    assert (
        "Link Counts by Claim Status: verified=2 (machine_verified=1, reader_verified=1; rubric_confirmed_verified=2), "
        "unverified=1, disputed=1 (total_links=4)"
    ) in view

    sec1 = view.split("1. VERIFIED HEADLINE CLAIMS")[1].split("2. MODEL SENSITIVITY")[0]
    sec2 = view.split("2. MODEL SENSITIVITY")[1].split("UNVERIFIED CLAIMS & LINKS")[0]
    sec_uv = view.split("UNVERIFIED CLAIMS & LINKS")[1].split("DISPUTED CLAIMS & LINKS")[0]
    sec_dp = view.split("DISPUTED CLAIMS & LINKS")[1].split("3. MEASURED IN DATASET")[0]

    assert f"{p_mv}.c01" in sec1 and f"{p_rv}.c01" in sec1
    assert f"{p_uv}.c01" not in sec1 and f"{p_dp}.c01" not in sec1

    assert "n=2 (holds=1, magnitude_attenuated=1)" in sec2
    assert f"{p_mv}.c01" in sec2 and f"{p_rv}.c01" in sec2
    assert f"{p_uv}.c01" not in sec2 and f"{p_dp}.c01" not in sec2
    assert "sign_reversed" not in sec2

    assert f"[{p_uv}.c01] [unverified]" in sec_uv
    assert f"{p_uv}.c01 <-> {CONTRAST_ID}" in sec_uv
    assert f"{p_mv}.c01" not in sec_uv and f"{p_dp}.c01" not in sec_uv

    assert f"[{p_dp}.c01] [disputed]" in sec_dp
    assert f"{p_dp}.c01 <-> {CONTRAST_ID}" in sec_dp
    assert f"{p_mv}.c01" not in sec_dp and f"{p_uv}.c01" not in sec_dp


@pytest.mark.slow
def test_one_verified_and_one_unverified_claim_without_vectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_skeleton(tmp_path)
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vectors = tmp_path / "empty_vectors"
    vectors.mkdir()

    p1 = "PMC0000861"
    q1 = "SYNTH_GENE_A decreased in synthetic condition A."
    f1 = _write_entry(
        papers,
        p1,
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q1, as_object=True)],
        contributor="fake_contrib_one",
    )
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(f"## Results\n{q1}\n", "fetched", {"pmcid": p1}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(f1, verifications_dir=vdir)["result"] == "passed"

    p2 = "PMC0000862"
    _write_entry(
        papers,
        p2,
        [
            _bio_claim(
                "c01",
                gene_id=SYNTH_GENE_B,
                gene_label="SYNTH_GENE_B",
                quote="SYNTH_GENE_B decreased.",
                as_object=True,
            )
        ],
        contributor="fake_contrib_two",
    )

    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vectors, db_path, repo_root=repo)
    assert summary["n_claims"] == 2
    assert summary["n_verified_claims"] == 1
    assert summary["n_unverified_claims"] == 1
    assert summary["n_disputed_claims"] == 0
    assert summary["claims_by_verification_status"] == {
        "unverified": 1,
        "machine_verified": 1,
        "reader_verified": 0,
        "disputed": 0,
    }

    view = render_question_view(db_path)
    assert "1. VERIFIED HEADLINE CLAIMS (machine_verified / reader_verified only; n=1):" in view
    assert "Headline Verified Claims (machine_verified + reader_verified): 1 (machine_verified=1, reader_verified=0)" in view
    assert "Non-Headline Claims: unverified=1, disputed=0 (total_claims=2)" in view
    sec1 = view.split("1. VERIFIED HEADLINE CLAIMS")[1].split("2. MODEL SENSITIVITY")[0]
    sec_uv = view.split("UNVERIFIED CLAIMS & LINKS")[1].split("DISPUTED CLAIMS & LINKS")[0]
    assert f"{p1}.c01" in sec1 and f"{p2}.c01" not in sec1
    assert f"[{p2}.c01] [unverified]" in sec_uv and f"{p1}.c01" not in sec_uv

    # Target feature scoping filters counts and sections to that feature
    scoped_view = render_question_view(db_path, target_feature_id=SYNTH_GENE_B)
    assert "1. VERIFIED HEADLINE CLAIMS (machine_verified / reader_verified only; n=0):" in scoped_view
    assert "Headline Verified Claims (machine_verified + reader_verified): 0 (machine_verified=0, reader_verified=0)" in scoped_view
    assert "Non-Headline Claims: unverified=1, disputed=0 (total_claims=1)" in scoped_view
    assert f"{p1}.c01" not in scoped_view and f"{p2}.c01" in scoped_view


@pytest.mark.slow
def test_kan64_reproduction_respects_verified_bucketing_and_lists_unobserved_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_skeleton(tmp_path)
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vectors = tmp_path / "vectors"
    _write_contrast_and_vectors(repo, vectors)
    # Add effect_metric='log2FC' and measured=True so KAN-64 classifies reproduction.
    pq_path = vectors / f"{CONTRAST_ID}.parquet"
    obs = pd.read_parquet(pq_path)
    obs["effect_metric"] = "log2FC"
    obs["measured"] = True
    obs.to_parquet(pq_path)

    p_mv = "PMC0000871"
    q_mv = "SYNTH_GENE_A increased (log2FC = 1.2)."
    c_mv = {
        **_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q_mv),
        "claim_type": "quantitative_result",
        "reported_stats": {"log2_fold_change": 1.2},
    }
    f_mv = _write_entry(papers, p_mv, [c_mv], links=[_link("c01", "SYNTH_MV_FEAT")])
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(f"## Results\n{q_mv}\n", "fetched", {"pmcid": p_mv}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(f_mv, verifications_dir=vdir)["result"] == "passed"

    p_uv = "PMC0000872"
    c_uv1 = {
        **_bio_claim("c01", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote="Unverified quantitative claim."),
        "claim_type": "quantitative_result",
        "reported_stats": {"log2_fold_change": 4.0},
    }
    c_uv2 = _bio_claim("c02", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote="Unobserved linked claim.")
    _write_entry(
        papers,
        p_uv,
        [c_uv1, c_uv2],
        links=[_link("c01", "SYNTH_UV_FEAT"), _link("c02", "SYNTH_NO_OBS_FEAT", link_status="proposed")],
    )

    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vectors, db_path, repo_root=repo)
    assert summary["verified_headline"]["link_reproduction_counts"] == {"reproduced_exact": 1}
    assert summary["link_reproduction_counts_by_verification_bucket"]["verified"] == {"reproduced_exact": 1}
    assert summary["link_reproduction_counts_by_verification_bucket"]["unverified"] == {
        "not_reproduced": 1,
        "not_computable": 1,
    }
    assert summary["link_reproduction_counts"] == {
        "reproduced_exact": 1,
        "not_reproduced": 1,
        "not_computable": 1,
    }

    view = render_question_view(db_path)
    sec2 = view.split("2. MODEL SENSITIVITY")[1].split("UNVERIFIED CLAIMS & LINKS")[0]
    sec_uv = view.split("UNVERIFIED CLAIMS & LINKS")[1].split("DISPUTED CLAIMS & LINKS")[0]

    assert "reproduction (verified links): reproduced_exact=1" in sec2
    assert f"{p_mv}.c01 <-> {CONTRAST_ID}" in sec2
    assert "Reproduction: [reproduced_exact]" in sec2
    assert f"{p_uv}.c01" not in sec2 and f"{p_uv}.c02" not in sec2

    # Unverified links (including link without observations, F6) are both counted and listed.
    assert "claims=2, links=2" in view
    assert f"{p_uv}.c01 <-> {CONTRAST_ID}" in sec_uv
    assert "Reproduction: [not_reproduced]" in sec_uv
    assert f"{p_uv}.c02 <-> {CONTRAST_ID}" in sec_uv
    assert "Reproduction: [not_computable]" in sec_uv


@pytest.mark.slow
def test_strict_verification_status_refusals_and_link_claim_consistency(tmp_path: Path) -> None:
    assert _claim_verification_status({}, "PMC0000999", "c01") == "unverified"
    assert _claim_verification_status({"PMC0000999.c01": "machine_verified"}, "PMC0000999", "c02") == "unverified"
    for bad in ("bogus", "MACHINE_VERIFIED", " machine_verified ", ""):
        with pytest.raises(ValueError, match="unknown claim verification status"):
            _claim_verification_status({"PMC0000999.c01": bad}, "PMC0000999", "c01")

    repo = _repo_skeleton(tmp_path)
    _write_entry(
        repo / "papers",
        "PMC0000881",
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote="Unverified claim.")],
        links=[_link("c01", "SYNTH_UV_FEAT", link_status="proposed")],
    )
    vectors = tmp_path / "vec"
    _write_contrast_and_vectors(repo, vectors)
    base_db = tmp_path / "base.sqlite"
    compile_map(vectors, base_db, repo_root=repo)

    def _with_db_edit(*sqls: str) -> Path:
        copy_db = tmp_path / f"mut_{abs(hash(sqls))}.sqlite"
        copy_db.write_bytes(base_db.read_bytes())
        conn = sqlite3.connect(copy_db)
        try:
            for sql in sqls:
                conn.execute(sql)
            conn.commit()
        finally:
            conn.close()
        return copy_db

    # Null claim status falls back to unverified, never verified; mismatched link still raises ValueError.
    null_claim_db = _with_db_edit("UPDATE claims SET verification_status = NULL")
    null_claim_view = render_question_view(null_claim_db)
    assert "Headline Verified Claims (machine_verified + reader_verified): 0" in null_claim_view
    assert "Non-Headline Claims: unverified=1, disputed=0 (total_claims=1)" in null_claim_view

    null_claim_mismatch_db = _with_db_edit(
        "UPDATE claims SET verification_status = NULL",
        "UPDATE links SET verification_status = 'machine_verified'",
    )
    with pytest.raises(ValueError, match="disagrees with claim status"):
        render_question_view(null_claim_mismatch_db)

    both_null_db = tmp_path / "both_null.sqlite"
    both_null_db.write_bytes(base_db.read_bytes())
    conn = sqlite3.connect(both_null_db)
    try:
        conn.execute("UPDATE claims SET verification_status = NULL")
        conn.execute("UPDATE links SET verification_status = NULL")
        conn.commit()
    finally:
        conn.close()
    null_view = render_question_view(both_null_db)
    assert "Headline Verified Claims (machine_verified + reader_verified): 0" in null_view
    assert "Non-Headline Claims: unverified=1, disputed=0 (total_claims=1)" in null_view

    # Unknown, cased, or whitespace-padded claim or link statuses must raise ValueError.
    for bad_val in ("bogus", "MACHINE_VERIFIED", " machine_verified ", ""):
        bad_claim_db = _with_db_edit(f"UPDATE claims SET verification_status = {bad_val!r}")
        with pytest.raises(ValueError, match="unknown claim verification status"):
            render_question_view(bad_claim_db)

        bad_link_db = _with_db_edit(f"UPDATE links SET verification_status = {bad_val!r}")
        with pytest.raises(ValueError, match="unknown link verification status"):
            render_question_view(bad_link_db)

    # Link status disagreeing with its claim's status must raise ValueError.
    mismatch_db = _with_db_edit("UPDATE links SET verification_status = 'machine_verified'")
    with pytest.raises(ValueError, match="disagrees with claim status"):
        render_question_view(mismatch_db)


@pytest.mark.slow
def test_no_bare_claim_id_status_borrowing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _claim_verification_status({"PMC0000875.c01": "machine_verified"}, "PMC0000877", "PMC0000875.c01") == "unverified"

    repo = _repo_skeleton(tmp_path)
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"

    def _write_v01(folder_id: str, claims_pid: str, claims: list[dict[str, Any]], links: list[dict[str, Any]] | None = None) -> Path:
        d = papers / folder_id[:7] / folder_id
        d.mkdir(parents=True)
        (d / "paper.yaml").write_text(
            yaml.safe_dump(
                {"schema_version": "0.1", "paper_id": folder_id, "title": f"Legacy {folder_id}", "year": 2020, "access_status": "open_access_reuse"},
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        (d / "claims.yaml").write_text(yaml.safe_dump({"paper_id": claims_pid, "claims": claims}, sort_keys=False), encoding="utf-8")
        if links is not None:
            (d / "links.yaml").write_text(yaml.safe_dump({"paper_id": folder_id, "links": links}, sort_keys=False), encoding="utf-8")
        return d

    def _v01_claim(cid: str) -> dict[str, Any]:
        return {
            "claim_id": cid,
            "subject": {"id": SYNTH_GENE_A},
            "predicate": "differs_between",
            "object": {"id": SYNTH_DISEASE},
            "direction": "increase",
            "context_id": "ctx1",
            "backed_by": ["exp1"],
            "locator": {"quote": "Legacy quote."},
        }

    p_dir = _write_v01("PMC0000875", "PMC0000875", [_v01_claim("c01")])
    raw = (p_dir / "claims.yaml").read_bytes()
    vdir.mkdir(exist_ok=True)
    (vdir / "PMC0000875.claims.json").write_text(
        json.dumps(
            {
                "schema_version": "claim-verification-0.1",
                "paper_id": "PMC0000875",
                "claims_content_sha256": claims_content_sha256(raw),
                "access_status": "open_access_reuse",
                "text_source": "fetched",
                "paper_source": "europepmc",
                "identity": "fake",
                "claims": {"PMC0000875.c01": {"status": "machine_verified", "grounded_quote": True}},
            }
        ),
        encoding="utf-8",
    )
    _write_v01("PMC0000876", "PMC0000876", [_v01_claim("c01")], links=[_link("PMC0000875.c01", "SYNTH_UV_FEAT", link_status="proposed")])
    _write_v01("PMC0000877", "PMC0000899", [_v01_claim("PMC0000875.c01")])

    vectors = tmp_path / "vec"
    vectors.mkdir()
    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vectors, db_path, repo_root=repo)
    assert summary["n_verified_claims"] == 1
    assert summary["n_verified_links"] == 0
    conn = sqlite3.connect(db_path)
    try:
        claims = {(p, c): s for p, c, s in conn.execute("SELECT paper_id, claim_id, verification_status FROM claims")}
        links = {(p, c): s for p, c, s in conn.execute("SELECT paper_id, claim_id, verification_status FROM links")}
    finally:
        conn.close()
    assert claims[("PMC0000875", "c01")] == "machine_verified"
    assert claims[("PMC0000877", "PMC0000875.c01")] == "unverified"
    assert links[("PMC0000876", "PMC0000875.c01")] == "unverified"


@pytest.mark.slow
def test_retracted_paper_excluded_from_verified_headline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_skeleton(tmp_path)
    papers = repo / "papers"
    vdir = repo / "trusted_verifications"
    vectors = tmp_path / "vec"
    _write_contrast_and_vectors(repo, vectors)

    q_keep = "SYNTH_GENE_A increased in kept study."
    f_keep = _write_entry(
        papers,
        "PMC0000891",
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q_keep)],
        links=[_link("c01", "SYNTH_MV_FEAT")],
    )
    q_ret = "SYNTH_GENE_B increased in retracted study."
    f_ret = _write_entry(
        papers,
        "PMC0000892",
        [_bio_claim("c01", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote=q_ret)],
        links=[_link("c01", "SYNTH_RV_FEAT")],
        retracted=True,
    )

    def _fake_fetch(pmcid: str, *_a: Any, **_kw: Any) -> paper_text.ArticleRecord:
        txt = q_keep if pmcid == "PMC0000891" else q_ret
        return paper_text.ArticleRecord(f"## Results\n{txt}\n", "fetched", {"pmcid": pmcid}, "europepmc", [], None)

    monkeypatch.setattr(paper_check_v02, "fetch_open_access_record", _fake_fetch)
    assert paper_check_v02.check_entry(f_keep, verifications_dir=vdir)["result"] == "passed"
    assert paper_check_v02.check_entry(f_ret, verifications_dir=vdir)["result"] == "passed"

    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vectors, db_path, repo_root=repo)
    assert summary["n_retracted_claims"] == 1
    assert summary["n_retracted_links"] == 1
    assert summary["n_verified_claims"] == 1
    assert summary["n_verified_links"] == 1
    assert summary["verified_headline"]["excludes_retracted"] is True
    assert summary["verified_headline"]["n_claims"] == 1
    assert summary["verified_headline"]["n_papers"] == 1
    assert summary["verified_headline"]["n_links"] == 1

    view = render_question_view(db_path)
    assert "Headline Verified Claims (machine_verified + reader_verified): 1 (machine_verified=1, reader_verified=0)" in view
    sec1 = view.split("1. VERIFIED HEADLINE CLAIMS")[1].split("2. MODEL SENSITIVITY")[0]
    sec2 = view.split("2. MODEL SENSITIVITY")[1].split("UNVERIFIED CLAIMS & LINKS")[0]
    sec_ret = view.split("RETRACTED CLAIMS & LINKS")[1].split("3. MEASURED IN DATASET")[0]
    assert "PMC0000891.c01" in sec1 and "PMC0000892.c01" not in sec1
    assert "PMC0000891.c01" in sec2 and "PMC0000892.c01" not in sec2
    assert "PMC0000892.c01" in sec_ret


@pytest.mark.slow
def test_include_examples_reads_examples_trusted_verifications(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_skeleton(tmp_path)
    (repo / "papers").mkdir()
    ex_papers = repo / "examples" / "papers"
    ex_vdir = repo / "examples" / "trusted_verifications"
    q_ex = "SYNTH_GENE_A increased in synthetic example."
    f_ex = _write_entry(
        ex_papers,
        "PMC0000895",
        [_bio_claim("c01", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote=q_ex)],
    )
    monkeypatch.setattr(
        paper_check_v02,
        "fetch_open_access_record",
        lambda *_a, **_kw: paper_text.ArticleRecord(f"## Results\n{q_ex}\n", "fetched", {"pmcid": "PMC0000895"}, "europepmc", [], None),
    )
    assert paper_check_v02.check_entry(f_ex, verifications_dir=ex_vdir)["result"] == "passed"

    vectors = tmp_path / "vec"
    vectors.mkdir()
    summary = compile_map(vectors, tmp_path / "a4b.sqlite", repo_root=repo, include_examples=True)
    assert summary["n_verified_claims"] == 1
    assert summary["claims_by_verification_status"]["machine_verified"] == 1
