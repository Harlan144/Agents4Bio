"""KAN-70: stratified leave-one-group-out empirical specificity priors, placeholder marking, and specificity_score."""

from __future__ import annotations

from pathlib import Path
import inspect
import shutil
import sqlite3
import sys

import numpy as np
import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.compiler import (  # noqa: E402
    DEFAULT_PLACEHOLDER_PRIOR,
    MIN_EMPIRICAL_PRIOR_CONTRASTS,
    _normalise_stratum_label,
    _score_observations_specificity,
    compile_map,
    compute_specificity_score,
    render_question_view,
)
from a4b.models import LARGE_SHIFT_STATUS, LOW_N_STATUS  # noqa: E402
from a4b.registry import Registry  # noqa: E402


def _make_repo(tmp_path: Path, *, seed_priors: dict[str, float] | None = None) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    if seed_priors is None:
        (repo / "registry").symlink_to(REPO_ROOT / "registry", target_is_directory=True)
    else:
        reg_dir = repo / "registry"
        shutil.copytree(REPO_ROOT / "registry", reg_dir, ignore=shutil.ignore_patterns("build"))
        seed_path = reg_dir / "seed_terms.yaml"
        doc = yaml.safe_load(seed_path.read_text(encoding="utf-8"))
        doc["specificity_priors"] = dict(seed_priors)
        doc["specificity_priors_metadata"] = {
            "is_placeholder": True,
            "status": "placeholder",
            "note": "Synthetic seed placeholder priors for test.",
        }
        seed_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    (repo / "schema").symlink_to(REPO_ROOT / "schema", target_is_directory=True)
    return repo


def _add_contrast(
    repo: Path,
    vdir: Path,
    *,
    dataset_id: str,
    contrast_id: str,
    modality: str | None,
    species: str | None,
    rows: list[dict],
    donor_pool_id: str | None = None,
    shared_control_group_id: str | None = None,
    include_context_taxon: bool = True,
) -> None:
    ds_dir = repo / "datasets" / dataset_id
    c_dir = ds_dir / "contrasts"
    c_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = ds_dir / "manifest.yaml"
    if not manifest_path.exists():
        manifest_doc: dict = {
            "schema_version": "0.1",
            "registry_version": "2026.12.ensembl-verified-v0.2",
            "dataset_id": dataset_id,
            "declared_scale": "log2_intensity",
            "unit_of_replication": "animal",
            "replicate_unit_evidence": "repository_metadata",
            "sources": [{"local_name": "data.tsv", "sha256": "0" * 64, "bytes": 10}],
            "parser": {"entrypoint": "parse.py:load_dataset"},
        }
        if species is not None:
            manifest_doc["taxon"] = species
        if modality is not None:
            manifest_doc["modality"] = modality
        manifest_path.write_text(yaml.safe_dump(manifest_doc, sort_keys=False), encoding="utf-8")
    contrast_name = contrast_id.split(".", 1)[-1]
    contrast_doc: dict = {
        "schema_version": "0.1",
        "contrast_id": contrast_id,
        "dataset_id": dataset_id,
        "question_title": f"Question for {contrast_id}",
        "variable": {"kind": "perturbation", "target": "T1"},
        "variable_type": "two_group",
        "group_column": "group",
        "case_value": "case",
        "reference_value": "ref",
        "unit_of_replication": "animal",
        "context": {"taxon": species} if (species is not None and include_context_taxon) else {},
    }
    if donor_pool_id is not None:
        contrast_doc["donor_pool_id"] = donor_pool_id
    if shared_control_group_id is not None:
        contrast_doc["shared_control_group_id"] = shared_control_group_id
    (c_dir / f"{contrast_name}.yaml").write_text(
        yaml.safe_dump(contrast_doc, sort_keys=False),
        encoding="utf-8",
    )
    pd.DataFrame(rows).to_parquet(vdir / f"{contrast_id}.parquet")


def _obs_row(
    contrast_id: str,
    feature_id: str,
    *,
    q_value: float,
    z_stat: float,
    model_id: str = "m1_replicate_adjusted",
    model_status: str = "estimable",
    effect: float = 1.5,
    std_error: float = 0.25,
    measured: bool = True,
    mapped: bool = True,
) -> dict:
    return {
        "contrast_id": contrast_id,
        "model_id": model_id,
        "model_status": model_status,
        "feature_id": feature_id,
        "effect": np.float32(effect),
        "std_error": np.float32(std_error),
        "p_value": np.float32(q_value / 2.0 if np.isfinite(q_value) else np.nan),
        "q_value": np.float32(q_value),
        "z_stat": np.float32(z_stat),
        "n_units_case": np.int32(4),
        "n_units_ref": np.int32(4),
        "measured": measured,
        "mapped": mapped,
    }


def test_seed_terms_marks_specificity_priors_as_placeholder() -> None:
    seed_doc = yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    assert seed_doc["specificity_priors"] == {}
    meta = seed_doc["specificity_priors_metadata"]
    assert meta["is_placeholder"] is True
    assert meta["status"] == "placeholder"
    assert "per feature" in meta["note"]

    reg = Registry.load(REPO_ROOT)
    assert reg.specificity_priors == {}
    assert reg.specificity_priors_is_placeholder is True

    # Seed priors are ALWAYS placeholder regardless of YAML is_placeholder flags, and dead kwarg is removed.
    assert "seed_is_placeholder" not in inspect.signature(_score_observations_specificity).parameters
    for data in (
        {"registry_version": "x", "terms": [], "specificity_priors": {"values": {"G": 0.48}, "is_placeholder": False}},
        {
            "registry_version": "x",
            "terms": [],
            "specificity_priors": {"G": 0.48},
            "specificity_priors_metadata": {"is_placeholder": False},
        },
    ):
        custom_reg = Registry(data, sqlite3.connect(":memory:"), "0")
        assert custom_reg.specificity_priors_is_placeholder is True
        obs = pd.DataFrame([_obs_row("DS0.c", "G", q_value=0.001, z_stat=4.0)])
        scored, _, _ = _score_observations_specificity(
            obs,
            {"DS0.c": ("OBI:0001271", "NCBITaxon:10090")},
            dict(custom_reg.specificity_priors),
        )
        assert scored.loc[0, "prior_source"] == "seed_placeholder"
        assert bool(scored.loc[0, "specificity_is_placeholder"]) is True

    # Direct _score_observations_specificity also validates seed_priors values loudly.
    for bad in (True, False, -0.1, 1.1, float("nan")):
        with pytest.raises(ValueError, match="seed_priors"):
            _score_observations_specificity(
                pd.DataFrame([_obs_row("DS0.c", "G", q_value=0.001, z_stat=4.0)]),
                {"DS0.c": ("OBI:0001271", "NCBITaxon:10090")},
                {"G": bad},
            )

    # Booleans and out-of-range numbers fail validation loudly in Registry.
    for bad in (True, False, -0.1, 1.1, float("nan")):
        with pytest.raises(ValueError, match="specificity_priors"):
            Registry(
                {"registry_version": "x", "terms": [], "specificity_priors": {"G": bad}},
                sqlite3.connect(":memory:"),
                "0",
            )


def test_empirical_priors_stratified_by_modality_and_species(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    vdir = tmp_path / "vectors"
    vdir.mkdir()

    # 1. Start with 5 Mouse RNA-seq contrasts: each contrast only has 4 OTHER contrasts (< 5) -> placeholder!
    for idx in range(5):
        cid = f"DS_MRNA_{idx}.c"
        rows = [
            _obs_row(cid, "SHARED_GENE", q_value=0.001, z_stat=4.0),
            _obs_row(cid, "ONE_OTHER_HIT", q_value=0.001 if idx in (0, 1) else 0.50, z_stat=4.0),
            _obs_row(cid, "SPECIFIC_MOUSE", q_value=0.001 if idx == 0 else 0.50, z_stat=4.0),
        ]
        if idx == 0:
            rows.append(_obs_row(cid, "UNMEASURED_IN_OTHER", q_value=0.001, z_stat=4.0))
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_MRNA_{idx}",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            rows=rows,
        )

    # 2. Human RNA-seq (OBI:0001271, NCBITaxon:9606): 5 contrasts (only 4 other < 5) -> placeholder!
    for idx in range(5):
        cid = f"DS_HRNA_{idx}.c"
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_HRNA_{idx}",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:9606",
            rows=[_obs_row(cid, "HUMAN_GENE", q_value=0.001, z_stat=4.0)],
        )

    # 3. Mouse Proteomics (OBI:0000615, NCBITaxon:10090): 3 contrasts -> placeholder!
    for idx in range(3):
        cid = f"DS_MPROT_{idx}.c"
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_MPROT_{idx}",
            contrast_id=cid,
            modality="OBI:0000615",
            species="NCBITaxon:10090",
            rows=[_obs_row(cid, "SHARED_GENE", q_value=0.001, z_stat=4.0)],
        )

    db_5 = tmp_path / "a4b_5.sqlite"
    compile_map(vdir, db_5, repo_root=repo)
    conn = sqlite3.connect(db_5)
    try:
        obs5 = pd.read_sql_query("SELECT * FROM observations", conn)
    finally:
        conn.close()
    assert (obs5["prior_source"] == "placeholder").all()
    assert obs5["specificity_is_placeholder"].astype(bool).all()
    assert np.allclose(obs5["specificity_prior"], DEFAULT_PLACEHOLDER_PRIOR)

    # Add 6th Mouse RNA-seq contrast: now each of the 6 has 5 OTHER contrasts (>= 5)!
    cid_m5 = "DS_MRNA_5.c"
    _add_contrast(
        repo,
        vdir,
        dataset_id="DS_MRNA_5",
        contrast_id=cid_m5,
        modality="OBI:0001271",
        species="NCBITaxon:10090",
        rows=[
            _obs_row(cid_m5, "SHARED_GENE", q_value=0.50, z_stat=0.5),
            _obs_row(cid_m5, "ONE_OTHER_HIT", q_value=0.50, z_stat=0.5),
            _obs_row(cid_m5, "SPECIFIC_MOUSE", q_value=0.50, z_stat=0.5),
        ],
    )

    db_path = tmp_path / "a4b.sqlite"
    summary = compile_map(vdir, db_path, repo_root=repo)
    assert summary["specificity_metric"] == "specificity_score"
    assert summary["specificity_min_contrasts"] == MIN_EMPIRICAL_PRIOR_CONTRASTS

    conn = sqlite3.connect(db_path)
    try:
        obs = pd.read_sql_query("SELECT * FROM observations", conn)
        strata = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
        contrasts_tbl = pd.read_sql_query("SELECT * FROM contrasts", conn)
    finally:
        conn.close()

    assert "specificity_z" not in obs.columns
    assert {"modality", "species"} <= set(contrasts_tbl.columns)

    c0 = obs[obs["contrast_id"] == "DS_MRNA_0.c"].set_index("feature_id")
    # SHARED_GENE is DE in 0..4 and non-DE in 5 -> from c0's view, 4/5 = 0.80 in other contrasts.
    assert c0.loc["SHARED_GENE", "prior_source"] == "empirical_contrasts"
    assert bool(c0.loc["SHARED_GENE", "specificity_is_placeholder"]) is False
    assert c0.loc["SHARED_GENE", "specificity_prior"] == pytest.approx(0.80)
    assert bool(c0.loc["SHARED_GENE", "is_generic_responder"]) is True

    # ONE_OTHER_HIT is DE in 0 and 1 -> from c0's view, 1/5 = 0.20 (NOT generic responder!).
    assert c0.loc["ONE_OTHER_HIT", "prior_source"] == "empirical_contrasts"
    assert c0.loc["ONE_OTHER_HIT", "specificity_prior"] == pytest.approx(0.20)
    assert bool(c0.loc["ONE_OTHER_HIT", "is_generic_responder"]) is False

    # SPECIFIC_MOUSE is DE only in c0 -> from c0's view, 0/5 = 0.00 (measured rare, outranks placeholder!).
    assert c0.loc["SPECIFIC_MOUSE", "prior_source"] == "empirical_contrasts"
    assert bool(c0.loc["SPECIFIC_MOUSE", "specificity_is_placeholder"]) is False
    assert c0.loc["SPECIFIC_MOUSE", "specificity_prior"] == pytest.approx(0.0)
    assert bool(c0.loc["SPECIFIC_MOUSE", "is_generic_responder"]) is False

    # UNMEASURED_IN_OTHER was measured in 0 other contrasts (< 5) -> placeholder 0.05 in the same stratum.
    assert c0.loc["UNMEASURED_IN_OTHER", "prior_source"] == "placeholder"
    assert bool(c0.loc["UNMEASURED_IN_OTHER", "specificity_is_placeholder"]) is True
    assert c0.loc["UNMEASURED_IN_OTHER", "specificity_prior"] == pytest.approx(0.05)
    assert c0.loc["UNMEASURED_IN_OTHER", "specificity_prior"] == pytest.approx(DEFAULT_PLACEHOLDER_PRIOR)

    assert (
        c0.loc["SPECIFIC_MOUSE", "specificity_score"]
        > c0.loc["UNMEASURED_IN_OTHER", "specificity_score"]
        > c0.loc["ONE_OTHER_HIT", "specificity_score"]
        > c0.loc["SHARED_GENE", "specificity_score"]
    )

    # Human RNA-seq (5 total -> 4 other) and Mouse Proteomics (3 total) remain placeholder.
    hrna = obs[(obs["modality"] == "OBI:0001271") & (obs["species"] == "NCBITaxon:9606")]
    assert (hrna["prior_source"] == "placeholder").all()
    assert hrna["specificity_is_placeholder"].astype(bool).all()
    assert hrna["specificity_prior"].iloc[0] == pytest.approx(DEFAULT_PLACEHOLDER_PRIOR)
    assert not hrna["is_generic_responder"].astype(bool).any()

    mprot = obs[(obs["modality"] == "OBI:0000615") & (obs["species"] == "NCBITaxon:10090")]
    assert (mprot["prior_source"] == "placeholder").all()
    assert mprot["specificity_is_placeholder"].astype(bool).all()
    assert mprot["specificity_prior"].iloc[0] == pytest.approx(DEFAULT_PLACEHOLDER_PRIOR)

    strata_map = {(r["modality"], r["species"]): r for _, r in strata.iterrows()}
    assert int(strata_map[("OBI:0001271", "NCBITaxon:10090")]["n_valid_m1_contrasts"]) == 6
    assert strata_map[("OBI:0001271", "NCBITaxon:10090")]["prior_source"] == "mixed"
    assert strata_map[("OBI:0001271", "NCBITaxon:10090")]["is_placeholder"] == 1
    assert strata_map[("OBI:0001271", "NCBITaxon:9606")]["is_placeholder"] == 1
    assert strata_map[("OBI:0000615", "NCBITaxon:10090")]["is_placeholder"] == 1

    # Adding the 6th Human RNA-seq contrast promotes ONLY Human RNA-seq to empirical_contrasts.
    cid_h5 = "DS_HRNA_5.c"
    _add_contrast(
        repo,
        vdir,
        dataset_id="DS_HRNA_5",
        contrast_id=cid_h5,
        modality="OBI:0001271",
        species="NCBITaxon:9606",
        rows=[_obs_row(cid_h5, "HUMAN_GENE", q_value=0.001, z_stat=4.0)],
    )
    db_path_6 = tmp_path / "a4b_6.sqlite"
    compile_map(vdir, db_path_6, repo_root=repo)
    conn = sqlite3.connect(db_path_6)
    try:
        obs6 = pd.read_sql_query("SELECT * FROM observations", conn)
        strata6 = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()
    hrna6 = obs6[(obs6["modality"] == "OBI:0001271") & (obs6["species"] == "NCBITaxon:9606")]
    assert (hrna6["prior_source"] == "empirical_contrasts").all()
    assert not hrna6["specificity_is_placeholder"].astype(bool).any()
    assert hrna6["specificity_prior"].iloc[0] == pytest.approx(1.0)
    assert hrna6["is_generic_responder"].astype(bool).all()
    strata6_map = {(r["modality"], r["species"]): r for _, r in strata6.iterrows()}
    assert strata6_map[("OBI:0001271", "NCBITaxon:9606")]["is_placeholder"] == 0


def test_excluded_statuses_do_not_count_toward_stratum_minimum(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    vdir = tmp_path / "vectors"
    vdir.mkdir()

    # 3 valid estimable + 2 normalization-uncertain + 1 low_n + 1 NaN q_value = only 3 valid (<5).
    statuses = [
        ("estimable", 0.001, 4.0),
        ("estimable", 0.001, 4.0),
        ("estimable", 0.001, 4.0),
        (LARGE_SHIFT_STATUS, 0.001, 4.0),
        (LARGE_SHIFT_STATUS, 0.001, 4.0),
        (LOW_N_STATUS, float("nan"), float("nan")),
        ("estimable", float("nan"), float("nan")),
    ]
    for idx, (status, qv, zv) in enumerate(statuses):
        cid = f"DS_EX_{idx}.c"
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_EX_{idx}",
            contrast_id=cid,
            modality="rna_seq",
            species="NCBITaxon:9606",
            rows=[_obs_row(cid, "GENE_A", q_value=qv, z_stat=zv, model_status=status)],
        )

    db_path = tmp_path / "excluded.sqlite"
    summary = compile_map(vdir, db_path, repo_root=repo)
    assert summary["n_m1_rows_excluded_normalization_uncertain"] == 2

    conn = sqlite3.connect(db_path)
    try:
        obs = pd.read_sql_query("SELECT * FROM observations", conn)
        strata = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()

    assert int(strata.loc[0, "n_valid_m1_contrasts"]) == 3
    assert bool(strata.loc[0, "is_placeholder"]) is True
    assert (obs["prior_source"] == "placeholder").all()
    assert obs["specificity_is_placeholder"].astype(bool).all()
    assert np.allclose(obs["specificity_prior"], DEFAULT_PLACEHOLDER_PRIOR)


def test_seed_placeholder_render_question_view_and_empirical_precedence(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path, seed_priors={"GENE_SEED": 0.60, "GENE_SEED_2": 0.60})
    vdir = tmp_path / "vectors"
    vdir.mkdir()

    for idx in range(3):
        cid = f"DS_SEED_{idx}.c"
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_SEED_{idx}",
            contrast_id=cid,
            modality="rna_seq",
            species="NCBITaxon:10090",
            rows=[
                _obs_row(cid, "GENE_SEED", q_value=0.001, z_stat=4.0),
                _obs_row(cid, "GENE_SEED_2", q_value=0.50, z_stat=0.5),
                _obs_row(cid, "GENE_NOVEL", q_value=0.001, z_stat=4.0),
            ],
        )

    db_under5 = tmp_path / "under5.sqlite"
    compile_map(vdir, db_under5, repo_root=repo)
    conn = sqlite3.connect(db_under5)
    try:
        obs_u5 = pd.read_sql_query("SELECT * FROM observations WHERE feature_id='GENE_SEED_2'", conn)
    finally:
        conn.close()
    assert (obs_u5["prior_source"] == "seed_placeholder").all()
    assert obs_u5["specificity_is_placeholder"].astype(bool).all()
    assert obs_u5["specificity_prior"].iloc[0] == pytest.approx(0.60)
    assert obs_u5["is_generic_responder"].astype(bool).all()

    view_under5 = render_question_view(db_under5)
    assert "specificity_z" not in view_under5
    assert "specificity_score=" in view_under5
    assert "PLACEHOLDER_PRIOR:seed_placeholder" in view_under5
    assert "PLACEHOLDER_PRIOR:placeholder" in view_under5
    assert "GENERIC_RESPONDER_FLAGGED" in view_under5
    assert "UNMENTIONED_IN_SOURCE_PAPER" in view_under5

    # Overrides (both feature-keyed and stratum-keyed) remain explicitly marked placeholder/override.
    for ov_key in ("GENE_NOVEL", ("rna_seq", "NCBITaxon:10090", "GENE_NOVEL")):
        db_ov = tmp_path / "override.sqlite"
        compile_map(vdir, db_ov, repo_root=repo, prior_overrides={ov_key: 0.45})
        conn = sqlite3.connect(db_ov)
        try:
            obs_ov = pd.read_sql_query("SELECT * FROM observations WHERE feature_id='GENE_NOVEL'", conn)
        finally:
            conn.close()
        assert (obs_ov["prior_source"] == "override").all()
        assert obs_ov["specificity_is_placeholder"].astype(bool).all()
        assert obs_ov["is_generic_responder"].astype(bool).all()
        assert "PLACEHOLDER_PRIOR:override" in render_question_view(db_ov)

    # Once >= 5 OTHER independent contrasts exist (6 total), empirical measurements replace seed placeholders.
    for idx in range(3, 6):
        cid = f"DS_SEED_{idx}.c"
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_SEED_{idx}",
            contrast_id=cid,
            modality="rna_seq",
            species="NCBITaxon:10090",
            rows=[
                _obs_row(cid, "GENE_SEED", q_value=0.50, z_stat=0.5),
                _obs_row(cid, "GENE_SEED_2", q_value=0.001 if idx == 3 else 0.50, z_stat=4.0 if idx == 3 else 0.5),
                _obs_row(cid, "GENE_NOVEL", q_value=0.001, z_stat=4.0),
            ],
        )
    db_emp = tmp_path / "emp_wins.sqlite"
    compile_map(vdir, db_emp, repo_root=repo)
    conn = sqlite3.connect(db_emp)
    try:
        obs_emp = pd.read_sql_query("SELECT * FROM observations WHERE feature_id='GENE_SEED_2'", conn)
    finally:
        conn.close()
    assert (obs_emp["prior_source"] == "empirical_contrasts").all()
    assert not obs_emp["specificity_is_placeholder"].astype(bool).any()
    # Non-hit contrasts see 1/5 = 0.20; contrast 3 sees 0/5 = 0.0.
    by_cid = obs_emp.set_index("contrast_id")
    assert by_cid.loc["DS_SEED_0.c", "specificity_prior"] == pytest.approx(0.20)
    assert by_cid.loc["DS_SEED_3.c", "specificity_prior"] == pytest.approx(0.0)
    assert not obs_emp["is_generic_responder"].astype(bool).any()
    view_emp = render_question_view(db_emp)
    assert "prior=empirical_contrasts" in view_emp
    assert "PLACEHOLDER_PRIOR" not in view_emp


def test_non_independent_contrasts_do_not_pool_as_empirical(tmp_path: Path) -> None:
    # Case A: 6 contrasts from ONE dataset sharing a control group count as 1 group -> placeholder.
    repo_one = _make_repo(tmp_path / "one")
    vdir_one = tmp_path / "v_one"
    vdir_one.mkdir()
    for i in range(6):
        cid = f"DS_ONE.c{i}"
        _add_contrast(
            repo_one,
            vdir_one,
            dataset_id="DS_ONE",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            shared_control_group_id="CTRL_1",
            rows=[_obs_row(cid, "G", q_value=0.001, z_stat=4.0)],
        )
    db_one = tmp_path / "one.sqlite"
    compile_map(vdir_one, db_one, repo_root=repo_one)
    conn = sqlite3.connect(db_one)
    try:
        obs_one = pd.read_sql_query("SELECT * FROM observations", conn)
        strata_one = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()
    assert (obs_one["prior_source"] == "placeholder").all()
    assert obs_one["specificity_is_placeholder"].astype(bool).all()
    assert int(strata_one.loc[0, "n_independent_groups"]) == 1

    # Case B: 6 distinct dataset_ids sharing donor_pool_id also collapse to 1 group -> placeholder.
    repo_pool = _make_repo(tmp_path / "pool")
    vdir_pool = tmp_path / "v_pool"
    vdir_pool.mkdir()
    for i in range(6):
        cid = f"DS_POOL_{i}.c"
        _add_contrast(
            repo_pool,
            vdir_pool,
            dataset_id=f"DS_POOL_{i}",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            donor_pool_id="SHARED_POOL",
            rows=[_obs_row(cid, "G", q_value=0.001, z_stat=4.0)],
        )
    db_pool = tmp_path / "pool.sqlite"
    compile_map(vdir_pool, db_pool, repo_root=repo_pool)
    conn = sqlite3.connect(db_pool)
    try:
        obs_pool = pd.read_sql_query("SELECT * FROM observations", conn)
    finally:
        conn.close()
    assert (obs_pool["prior_source"] == "placeholder").all()

    # Case C: 1 multi-contrast dataset (4 contrasts: 2 hits, 2 non-hits -> group rate 0.50) +
    # 5 independent datasets (all non-hits -> rate 0.0). Each independent group has weight 1.
    repo_mix = _make_repo(tmp_path / "mix")
    vdir_mix = tmp_path / "v_mix"
    vdir_mix.mkdir()
    for i in range(4):
        cid = f"DS_MULTI.c{i}"
        _add_contrast(
            repo_mix,
            vdir_mix,
            dataset_id="DS_MULTI",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            rows=[_obs_row(cid, "G", q_value=0.001 if i < 2 else 0.50, z_stat=4.0)],
        )
    for i in range(5):
        cid = f"DS_IND_{i}.c"
        _add_contrast(
            repo_mix,
            vdir_mix,
            dataset_id=f"DS_IND_{i}",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            rows=[_obs_row(cid, "G", q_value=0.50, z_stat=1.0)],
        )
    db_mix = tmp_path / "mix.sqlite"
    compile_map(vdir_mix, db_mix, repo_root=repo_mix)
    conn = sqlite3.connect(db_mix)
    try:
        obs_mix = pd.read_sql_query("SELECT * FROM observations", conn).set_index("contrast_id")
    finally:
        conn.close()
    # From DS_MULTI's view: 5 other independent groups, all 0 -> 0.0.
    assert obs_mix.loc["DS_MULTI.c0", "specificity_prior"] == pytest.approx(0.0)
    # From DS_IND_0's view: DS_MULTI contributes 0.50 as 1 group + four 0.0 groups -> 0.50 / 5 = 0.10.
    assert obs_mix.loc["DS_IND_0.c", "specificity_prior"] == pytest.approx(0.10)

    # Case D: 6 distinct dataset_ids sharing shared_control_group_id only (no donor_pool_id) -> 1 group.
    repo_ctrl = _make_repo(tmp_path / "ctrl_only")
    vdir_ctrl = tmp_path / "v_ctrl_only"
    vdir_ctrl.mkdir()
    for i in range(6):
        cid = f"DS_CTRL_{i}.c"
        _add_contrast(
            repo_ctrl,
            vdir_ctrl,
            dataset_id=f"DS_CTRL_{i}",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            shared_control_group_id="CTRL_SHARED_ONLY",
            rows=[_obs_row(cid, "G", q_value=0.001, z_stat=4.0)],
        )
    db_ctrl = tmp_path / "ctrl_only.sqlite"
    compile_map(vdir_ctrl, db_ctrl, repo_root=repo_ctrl)
    conn = sqlite3.connect(db_ctrl)
    try:
        obs_ctrl = pd.read_sql_query("SELECT * FROM observations", conn)
        strata_ctrl = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()
    assert (obs_ctrl["prior_source"] == "placeholder").all()
    assert obs_ctrl["specificity_is_placeholder"].astype(bool).all()
    assert int(strata_ctrl.loc[0, "n_independent_groups"]) == 1

    # Case E: 6 distinct dataset_ids sharing donor_pool_id with surrounding whitespace collapse to 1 group.
    repo_ws = _make_repo(tmp_path / "pool_ws")
    vdir_ws = tmp_path / "v_pool_ws"
    vdir_ws.mkdir()
    ws_ids = ["POOL_WS", " POOL_WS", "POOL_WS ", "  POOL_WS  ", "\tPOOL_WS", "POOL_WS\n"]
    for i, pool_id in enumerate(ws_ids):
        cid = f"DS_WS_{i}.c"
        _add_contrast(
            repo_ws,
            vdir_ws,
            dataset_id=f"DS_WS_{i}",
            contrast_id=cid,
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            donor_pool_id=pool_id,
            rows=[_obs_row(cid, "G", q_value=0.001, z_stat=4.0)],
        )
    db_ws = tmp_path / "pool_ws.sqlite"
    compile_map(vdir_ws, db_ws, repo_root=repo_ws)
    conn = sqlite3.connect(db_ws)
    try:
        obs_ws = pd.read_sql_query("SELECT * FROM observations", conn)
        strata_ws = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()
    assert (obs_ws["prior_source"] == "placeholder").all()
    assert obs_ws["specificity_is_placeholder"].astype(bool).all()
    assert int(strata_ws.loc[0, "n_independent_groups"]) == 1


def test_unknown_stratum_never_pools_as_empirical_and_labels_normalise(tmp_path: Path, session_reg: Registry) -> None:
    # Unknown-like modality or species (blank, whitespace, case-insensitive unknown/NA/n/a) never pool or count as valid.
    for mod, sp in (
        ("", ""),
        ("", "NCBITaxon:10090"),
        ("  ", "NCBITaxon:10090"),
        ("unknown", "NCBITaxon:10090"),
        ("Unknown", "NCBITaxon:10090"),
        ("NA", "NCBITaxon:10090"),
        ("n/a", "NCBITaxon:10090"),
        ("OBI:0001271", "unknown"),
        ("OBI:0001271", " N/A "),
    ):
        rows = [
            _obs_row(f"DS{i}.c", "G", q_value=0.001, z_stat=4.0)
            for i in range(6)
        ]
        strata = {f"DS{i}.c": (mod, sp) for i in range(6)}
        scored, _, st = _score_observations_specificity(pd.DataFrame(rows), strata, {})
        assert (scored["prior_source"] == "placeholder").all()
        assert scored["specificity_is_placeholder"].astype(bool).all()
        assert st[0]["is_placeholder"] is True
        assert st[0]["n_valid_m1_contrasts"] == 0
        assert st[0]["n_independent_groups"] == 0
        if mod.strip().lower() in ("", "unknown", "na", "n/a"):
            assert st[0]["modality"] == "unknown"

    # Lowercase/underscore CURIE prefixes normalize to canonical CURIEs, and ambiguous labels remain as written.
    assert _normalise_stratum_label("obi_0001271", kind="assay") == "OBI:0001271"
    assert _normalise_stratum_label("ncbitaxon_10090", kind="taxon") == "NCBITaxon:10090"
    ambig_reg = Registry(
        {
            "registry_version": "x",
            "terms": [
                {"id": "TEST:0000001", "type": "assay", "name": "Assay One", "synonyms": ["shared_assay_label"]},
                {"id": "TEST:0000002", "type": "assay", "name": "Assay Two", "synonyms": ["shared_assay_label"]},
            ],
        },
        session_reg._db,
        session_reg.v1_snapshot_sha256,
    )
    assert _normalise_stratum_label("shared_assay_label", kind="assay", reg=ambig_reg) == "shared_assay_label"

    # Labels like "Mus musculus" and "RNA-seq assay" normalize to NCBITaxon:10090 and OBI:0001271.
    repo = _make_repo(tmp_path)
    vdir = tmp_path / "vectors"
    vdir.mkdir()
    for i in range(3):
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_CURIE_{i}",
            contrast_id=f"DS_CURIE_{i}.c",
            modality="OBI:0001271",
            species="NCBITaxon:10090",
            rows=[_obs_row(f"DS_CURIE_{i}.c", "G_NORM", q_value=0.001, z_stat=4.0)],
        )
    for i in range(3):
        _add_contrast(
            repo,
            vdir,
            dataset_id=f"DS_NAME_{i}",
            contrast_id=f"DS_NAME_{i}.c",
            modality="RNA-seq assay",
            species="Mus musculus",
            include_context_taxon=(i != 0),
            rows=[_obs_row(f"DS_NAME_{i}.c", "G_NORM", q_value=0.001, z_stat=4.0)],
        )
    db_norm = tmp_path / "norm.sqlite"
    compile_map(vdir, db_norm, repo_root=repo)
    conn = sqlite3.connect(db_norm)
    try:
        obs_norm = pd.read_sql_query("SELECT * FROM observations", conn)
        strata_norm = pd.read_sql_query("SELECT * FROM specificity_strata", conn)
    finally:
        conn.close()
    assert len(strata_norm) == 1
    assert strata_norm.loc[0, "modality"] == "OBI:0001271"
    assert strata_norm.loc[0, "species"] == "NCBITaxon:10090"
    assert int(strata_norm.loc[0, "n_valid_m1_contrasts"]) == 6
    assert (obs_norm["prior_source"] == "empirical_contrasts").all()


def test_strata_prior_source_is_order_independent() -> None:
    base = [
        _obs_row("DS0.c", "A_OVR", q_value=0.001, z_stat=4.0),
        _obs_row("DS0.c", "B_NONE", q_value=0.001, z_stat=4.0),
    ]
    strata = {"DS0.c": ("OBI:0001271", "NCBITaxon:10090")}
    _, _, st_fwd = _score_observations_specificity(
        pd.DataFrame(base), strata, {}, prior_overrides={"A_OVR": 0.2}
    )
    _, _, st_rev = _score_observations_specificity(
        pd.DataFrame(base[::-1]), strata, {}, prior_overrides={"A_OVR": 0.2}
    )
    assert st_fwd[0]["prior_source"] == st_rev[0]["prior_source"] == "mixed"


def test_boundary_filters_duplicates_and_generic_threshold() -> None:
    strata = {f"DS{i}.c": ("OBI:0001271", "NCBITaxon:10090") for i in range(11)}
    rows: list[dict] = []

    # Contrasts 0..9 form 10 background contrasts for contrast 10.
    for i in range(10):
        cid = f"DS{i}.c"
        # Duplicate rows in contrast 0 for G_DUP: q=0.01 and q=0.80 must collapse to min (hit).
        if i == 0:
            rows.append(_obs_row(cid, "G_DUP", q_value=0.80, z_stat=0.5))
            rows.append(_obs_row(cid, "G_DUP", q_value=0.01, z_stat=4.0))
        else:
            rows.append(_obs_row(cid, "G_DUP", q_value=0.50, z_stat=0.5))

        # Boundary q<0.05 cutoff: q=0.04 is a hit (contrast 0), q=0.06 is NOT a hit (contrasts 1..9).
        rows.append(_obs_row(cid, "G_QBOUND", q_value=0.04 if i == 0 else 0.06, z_stat=3.0))

        # Exact generic threshold 0.30: 3/10 hits -> 0.30 >= 0.30 -> generic responder.
        rows.append(_obs_row(cid, "G_EXACT30", q_value=0.001 if i < 3 else 0.50, z_stat=4.0))

        # mapped=False row on G_UNMAP_ONLY must stay out of empirical computation (only 4 mapped others).
        rows.append(_obs_row(cid, "G_UNMAP_ONLY", q_value=0.001, z_stat=4.0, mapped=(i < 4)))

        # measured=False row on G_UNMEAS_FILT must stay out of empirical computation (only 4 measured others).
        rows.append(_obs_row(cid, "G_UNMEAS_FILT", q_value=0.001, z_stat=4.0, measured=(i < 4)))

    # Scored contrast 10 + an unmapped-only contrast 11 that must not inflate n_valid_m1_contrasts.
    for fid in ("G_DUP", "G_QBOUND", "G_EXACT30", "G_UNMAP_ONLY", "G_UNMEAS_FILT"):
        rows.append(_obs_row("DS10.c", fid, q_value=0.50, z_stat=1.0))
    rows.append(_obs_row("DS_UNMAP_CONTRAST.c", "G_DUP", q_value=0.001, z_stat=4.0, mapped=False))
    strata["DS_UNMAP_CONTRAST.c"] = ("OBI:0001271", "NCBITaxon:10090")

    scored, _, st = _score_observations_specificity(pd.DataFrame(rows), strata, {})
    c10 = scored[scored["contrast_id"] == "DS10.c"].set_index("feature_id")

    # Duplicate rows collapse to min q -> 1/10 = 0.10 (kills dup_rows_max_q).
    assert c10.loc["G_DUP", "specificity_prior"] == pytest.approx(0.10)
    # q=0.04 hit vs q=0.06 non-hit -> 1/10 = 0.10 (kills hit_q_010).
    assert c10.loc["G_QBOUND", "specificity_prior"] == pytest.approx(0.10)
    # 3/10 = 0.30 >= 0.30 -> flagged generic (kills generic_strict).
    assert c10.loc["G_EXACT30", "specificity_prior"] == pytest.approx(0.30)
    assert bool(c10.loc["G_EXACT30", "is_generic_responder"]) is True
    # Only 4 mapped / 4 measured other contrasts -> placeholder (kills no_mapped_filter & no_measured_filter).
    assert c10.loc["G_UNMAP_ONLY", "prior_source"] == "placeholder"
    assert c10.loc["G_UNMEAS_FILT", "prior_source"] == "placeholder"
    # Unmapped-only contrast does not count toward n_valid_m1_contrasts (11, not 12).
    assert st[0]["n_valid_m1_contrasts"] == 11


def test_specificity_score_definition_monotonicity_and_validation(tmp_path: Path) -> None:
    # Exact formula check: |z| * clip(-log10(clip(prior, 0.01, 0.90)), 0.05, 2.0)
    assert compute_specificity_score(-4.0, 0.01) == pytest.approx(8.0)
    assert compute_specificity_score(4.0, 0.0) == pytest.approx(8.0)
    assert compute_specificity_score(4.0, 0.05) == pytest.approx(4.0 * (-np.log10(0.05)))
    assert compute_specificity_score(4.0, 0.90) == pytest.approx(4.0 * 0.05)
    assert compute_specificity_score(4.0, 1.0) == pytest.approx(4.0 * 0.05)
    assert np.isnan(compute_specificity_score(np.nan, 0.05))

    # Strictly monotonic increasing in |z|
    z_scores = [compute_specificity_score(z, 0.10) for z in (0.5, 1.5, 3.0, 6.0)]
    assert z_scores == sorted(z_scores) and len(set(z_scores)) == 4

    # Strictly monotonic decreasing in prior across [0.01, 0.90]
    p_scores = [compute_specificity_score(3.0, p) for p in (0.01, 0.05, 0.20, 0.50, 0.90)]
    assert p_scores == sorted(p_scores, reverse=True) and len(set(p_scores)) == 5

    # Loudly reject invalid prior_overrides
    repo = _make_repo(tmp_path)
    vdir = tmp_path / "vectors"
    vdir.mkdir()
    _add_contrast(
        repo,
        vdir,
        dataset_id="DS0",
        contrast_id="DS0.c",
        modality="rna_seq",
        species="NCBITaxon:10090",
        rows=[_obs_row("DS0.c", "G1", q_value=0.01, z_stat=3.0)],
    )
    for bad_prior in (-0.1, 1.1, float("nan"), True):
        with pytest.raises(ValueError, match="prior_overrides"):
            compile_map(vdir, tmp_path / "bad.sqlite", repo_root=repo, prior_overrides={"G1": bad_prior})
