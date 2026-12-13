"""KAN-67: tissue-derived m2 composition panels, collinear/df guards, marker exclusion, all-zero exclusion, and model-dependent labelling."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

import numpy as np
import pandas as pd
import pytest
from scipy import stats
import statsmodels.api as sm
from statsmodels.duration.hazard_regression import PHReg
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = REPO_ROOT / "examples"
DEMO_DS = EXAMPLES_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import check_dataset_tables, load_dataset_docs
from a4b.compiler import (
    classify_claim_reproduction,
    compile_map,
    compile_set_evidence,
    render_question_view,
    render_set_evidence_view,
)
from a4b.disease_view import _format_model_entry, classify_recomputed_link
from a4b.models import (
    _build_design_matrix,
    _contrast_normalization,
    _feature_non_estimable_status,
    _fit_feature_ols,
    _normalize_counts,
    _normalize_for_contrast,
    _resolve_composition_adjustment,
    _run_panel_model,
    fit_cox_ph,
    run_dataset_models,
)
from a4b.registry import Registry
from a4b.schema_validator import load_and_validate


SYN_PARSE = """from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "samples.tsv")
    counts = sdk.read_tsv(input_dir, "counts.tsv")
    return samples_df, counts.set_index("feature_id")
"""


def _build_synthetic_dataset(
    tmp_path: Path,
    samples: pd.DataFrame,
    counts: pd.DataFrame,
    *,
    scale: str = "raw_counts",
    contrast_overrides: dict | None = None,
    manifest_overrides: dict | None = None,
) -> Path:
    ds = tmp_path / "SYN_67"
    shutil.copytree(DEMO_DS, ds)
    (ds / "parse.py").write_text(SYN_PARSE, encoding="utf-8")
    shutil.rmtree(ds / "fixtures")
    (ds / "fixtures").mkdir()
    samples.to_csv(ds / "fixtures" / "samples.tsv", sep="\t", index=False)
    counts.rename_axis("feature_id").reset_index().to_csv(ds / "fixtures" / "counts.tsv", sep="\t", index=False)

    man = yaml.safe_load((DEMO_DS / "manifest.yaml").read_text(encoding="utf-8"))
    man.update(
        {
            "dataset_id": "SYN_67",
            "declared_scale": scale,
            "expected_sample_count": len(samples),
            "positive_controls": [],
        }
    )
    if "sex" not in samples.columns:
        man.pop("sex_evidence", None)
    if manifest_overrides:
        man.update(manifest_overrides)
    man["sources"] = [
        {
            "url": None,
            "local_name": name,
            "sha256": hashlib.sha256((ds / "fixtures" / name).read_bytes()).hexdigest(),
            "bytes": (ds / "fixtures" / name).stat().st_size,
        }
        for name in ("samples.tsv", "counts.tsv")
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    cdoc = yaml.safe_load((DEMO_DS / "contrasts" / "rapa_vs_veh_liver.yaml").read_text(encoding="utf-8"))
    for key in ("donor_pool_id", "shared_control_group_id", "composition_marker_column"):
        cdoc.pop(key, None)
    cdoc.update(
        {
            "contrast_id": "SYN_67.c",
            "dataset_id": "SYN_67",
            "case_value": "case",
            "reference_value": "ref",
        }
    )
    if contrast_overrides:
        cdoc.update(contrast_overrides)
    for old_cf in (ds / "contrasts").glob("*.yaml"):
        old_cf.unlink()
    (ds / "contrasts" / "c.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return ds


def test_registry_tissue_composition_panel_lookup() -> None:
    reg = Registry.load(REPO_ROOT)
    liver = reg.composition_panel_for("NCBITaxon:10090", "UBERON:0002107")
    assert liver is not None
    assert liver["anatomy_id"] == "UBERON:0002107"
    assert liver["matched_via"] == "exact"
    assert [m["gene_id"] for m in liver["markers"]] == [
        "ENSMUSG00000029368",
        "ENSMUSG00000024621",
        "ENSMUSG00000025902",
    ]

    human_liver = reg.composition_panel_for("NCBITaxon:9606", "UBERON:0002107")
    assert human_liver is not None
    assert {m["symbol"] for m in human_liver["markers"]} == {"ALB", "CSF1R", "SOX17"}

    # Child brain anatomy UBERON:0004922 (V-SVZ) resolves to UBERON:0000955 (brain) via ontology ancestors
    svz = reg.composition_panel_for("NCBITaxon:10090", "UBERON:0004922")
    assert svz is not None
    assert svz["anatomy_id"] == "UBERON:0000955"
    assert svz["matched_via"] == "ancestor"
    assert reg.composition_panel_for("NCBITaxon:10090", "UBERON:0000468") is None


def test_demo_m2_uses_registry_liver_panel_and_gives_sane_estimates(tmp_path: Path) -> None:
    # Even if contrast file declares composition_marker_column: null or single marker, registry liver panel drives m2
    ds_null = tmp_path / "demo_null"
    shutil.copytree(DEMO_DS, ds_null)
    cpath = ds_null / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc = yaml.safe_load(cpath.read_text(encoding="utf-8"))
    assert load_and_validate(cdoc, "contrast.schema.json", REPO_ROOT) == []
    cdoc["composition_marker_column"] = None
    cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    out_demo = tmp_path / "out_demo"
    out_null = tmp_path / "out_null"
    run_dataset_models(DEMO_DS, out_demo, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    run_dataset_models(ds_null, out_null, repo_root=EXAMPLES_ROOT, execute_untrusted=True)

    df_demo = pd.read_parquet(out_demo / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")
    df_null = pd.read_parquet(out_null / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")
    pd.testing.assert_frame_equal(df_demo, df_null, check_exact=True)

    m2 = df_demo[df_demo["model_id"] == "m2_composition_adjusted"].set_index("feature_id")
    asns = m2.loc["ENSMUSG00000029752"]
    ddx3y = m2.loc["ENSMUSG00000069045"]
    assert asns["model_status"] == "estimable"
    assert -1.6 <= float(asns["effect"]) <= -1.0
    assert float(asns["p_value"]) < 0.01
    assert abs(float(ddx3y["effect"])) < 0.5
    assert float(ddx3y["p_value"]) > 0.05
    assert "composition_panel:UBERON:0002107:" in asns["covariates_included"]

    # Purified single cell_type contrast does not force a bulk tissue panel
    ds_cell = tmp_path / "demo_cell"
    shutil.copytree(DEMO_DS, ds_cell)
    cpath_cell = ds_cell / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc_cell = yaml.safe_load(cpath_cell.read_text(encoding="utf-8"))
    cdoc_cell["composition_marker_column"] = None
    cdoc_cell["context"]["cell_type"] = "CL:0000182"
    cpath_cell.write_text(yaml.safe_dump(cdoc_cell, sort_keys=False), encoding="utf-8")
    out_cell = tmp_path / "out_cell"
    run_dataset_models(ds_cell, out_cell, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    df_cell = pd.read_parquet(out_cell / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")
    m2_cell = df_cell[df_cell["model_id"] == "m2_composition_adjusted"]
    assert set(m2_cell["model_status"]) == {"not_estimable_no_marker"}


def test_adjusted_marker_features_excluded_from_m2_and_bh(tmp_path: Path) -> None:
    out_demo = tmp_path / "out"
    run_dataset_models(DEMO_DS, out_demo, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(out_demo / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")
    m2_mol = obs[(obs["model_id"] == "m2_composition_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index(
        "feature_id"
    )
    panel_markers = {"ENSMUSG00000029368", "ENSMUSG00000024621", "ENSMUSG00000025902"}
    for gid in panel_markers:
        row = m2_mol.loc[gid]
        assert row["model_status"] == "not_estimable_adjusted_marker"
        assert row["covariates_included"] == "[]"
        for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
            assert np.isnan(row[col]), (gid, col)

    non_markers = m2_mol.drop(index=sorted(panel_markers))
    assert non_markers["p_value"].notna().all()
    expected_q = stats.false_discovery_control(non_markers["p_value"].to_numpy(dtype=float), method="bh")
    np.testing.assert_allclose(non_markers["q_value"].to_numpy(dtype=float), expected_q, rtol=1e-6, atol=1e-7)


def test_m2_collinear_and_insufficient_df_guards(tmp_path: Path) -> None:
    rng = np.random.default_rng(42)
    n_per_arm = 5
    sids = [f"S{i:02d}" for i in range(2 * n_per_arm)]
    groups = ["case"] * n_per_arm + ["ref"] * n_per_arm
    is_case = np.array([1.0 if g == "case" else 0.0 for g in groups])
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "treatment": groups})

    # Base counts for 20 synthetic genes (not in registry liver panel)
    base_mat = rng.poisson(200, (20, 2 * n_per_arm)).astype(float) + 20.0
    # G000 is nearly collinear with group (R^2 > 0.98)
    base_mat[0, :] = np.round(100.0 + 400.0 * is_case + rng.normal(0.0, 10.0, 2 * n_per_arm)).clip(1.0)
    # G001 is constant
    base_mat[1, :] = 150.0
    counts = pd.DataFrame(base_mat, index=[f"G{i:03d}" for i in range(20)], columns=sids)

    ds_col = _build_synthetic_dataset(
        tmp_path / "col",
        samples,
        counts,
        contrast_overrides={"composition_marker_column": "G000"},
    )
    out_col = tmp_path / "out_col"
    run_dataset_models(ds_col, out_col, repo_root=REPO_ROOT, execute_untrusted=True)
    obs_col = pd.read_parquet(out_col / "SYN_67.c.parquet")
    assert set(obs_col.loc[obs_col["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}
    m2_col = obs_col[obs_col["model_id"] == "m2_composition_adjusted"]
    assert set(m2_col["model_status"]) == {"not_estimable_collinear_composition"}
    assert (m2_col["covariates_included"] == "[]").all()
    for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
        assert m2_col[col].isna().all()

    # Constant marker also returns not_estimable_collinear_composition
    ds_const = _build_synthetic_dataset(
        tmp_path / "const",
        samples,
        counts,
        contrast_overrides={"composition_marker_column": "G001"},
    )
    out_const = tmp_path / "out_const"
    run_dataset_models(ds_const, out_const, repo_root=REPO_ROOT, execute_untrusted=True)
    obs_const = pd.read_parquet(out_const / "SYN_67.c.parquet")
    assert set(obs_const.loc[obs_const["model_id"] == "m2_composition_adjusted", "model_status"]) == {
        "not_estimable_collinear_composition"
    }

    # Survival Cox PH also guards near-collinear composition covariate
    surv_cov = pd.DataFrame({"comp": is_case * 3.0 + rng.normal(0.0, 0.05, len(is_case))})
    surv_time = np.array([5, 7, 9, 11, 13, 6, 8, 10, 12, 14], dtype=float)
    surv_evt = np.array([1, 1, 0, 1, 1, 1, 0, 1, 1, 1], dtype=int)
    cox_res = fit_cox_ph(surv_time, surv_evt, is_case, covariates=surv_cov, comp_covariates={"comp"})
    assert cox_res["status"] == "not_estimable_collinear_composition"
    assert np.isnan(cox_res["effect"])

    # Insufficient df: 3v3 with batch+sex gives p_m1=4 (df=2, estimable) and p_m2=5 (df=1, insufficient_df_not_estimable)
    sids_3v3 = ["S0", "S1", "S2", "S3", "S4", "S5"]
    samples_3v3 = pd.DataFrame(
        {
            "sample_id": sids_3v3,
            "replicate_unit_id": sids_3v3,
            "treatment": ["case", "case", "case", "ref", "ref", "ref"],
            "batch": ["B1", "B2", "B1", "B1", "B2", "B2"],
            "sex": ["female", "male", "female", "male", "female", "male"],
        }
    )
    mat_3v3 = rng.poisson(200, (12, 6)).astype(float) + 20.0
    mat_3v3[0, :] = [50.0, 120.0, 80.0, 60.0, 110.0, 75.0]
    counts_3v3 = pd.DataFrame(mat_3v3, index=[f"G{i:03d}" for i in range(12)], columns=sids_3v3)
    ds_df = _build_synthetic_dataset(
        tmp_path / "df3v3",
        samples_3v3,
        counts_3v3,
        contrast_overrides={"composition_marker_column": "G000"},
        manifest_overrides={"sex_evidence": "repository_metadata"},
    )
    out_df = tmp_path / "out_df"
    rec_df = run_dataset_models(ds_df, out_df, repo_root=REPO_ROOT, execute_untrusted=True)
    assert any("insufficient_df" in f for f in rec_df["soft_flags"])
    obs_df = pd.read_parquet(out_df / "SYN_67.c.parquet")
    assert set(obs_df.loc[obs_df["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}
    m2_df = obs_df[obs_df["model_id"] == "m2_composition_adjusted"]
    assert set(m2_df["model_status"]) == {"insufficient_df_not_estimable"}
    assert m2_df["effect"].isna().all()


@pytest.mark.parametrize("scale", ["raw_counts", "tpm", "cpm", "normalized_counts"])
def test_never_detected_all_zero_genes_not_measured_and_excluded_from_bh(tmp_path: Path, scale: str) -> None:
    rng = np.random.default_rng(123)
    n_per = 5
    sids = [f"S{i:02d}" for i in range(2 * n_per)]
    groups = ["case"] * n_per + ["ref"] * n_per
    is_case = np.r_[np.ones(n_per), np.zeros(n_per)]
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "treatment": groups})

    # 20 detected genes (non-integer for non-raw_counts scales, integer for raw_counts) + 80 all-zero genes
    n_det, n_zero = 20, 80
    base = np.exp(rng.normal(np.log(200.0), 0.5, n_det))
    lfc = np.zeros(n_det)
    lfc[0] = 1.6  # strong real hit on G000
    mu = base[:, None] * 2.0 ** (lfc[:, None] * is_case[None, :])
    det_mat = rng.poisson(mu).astype(float) + (1.0 if scale == "raw_counts" else 0.25)
    zero_mat = np.zeros((n_zero, 2 * n_per), dtype=float)
    # Include a non-panel marker feature M_COMP so m2 runs on synthetic features too
    marker_row = np.array([[50.0, 120.0, 80.0, 140.0, 60.0, 55.0, 115.0, 75.0, 135.0, 65.0]])
    if scale != "raw_counts":
        marker_row = marker_row + 0.37

    counts = pd.DataFrame(
        np.vstack([det_mat, zero_mat, marker_row]),
        index=[f"G{i:03d}" for i in range(n_det)] + [f"Z{i:03d}" for i in range(n_zero)] + ["M_COMP"],
        columns=sids,
    )
    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        counts,
        scale=scale,
        contrast_overrides={"composition_marker_column": "M_COMP"},
    )
    out = tmp_path / "out"
    run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(out / "SYN_67.c.parquet")

    zero_ids = [f"Z{i:03d}" for i in range(n_zero)]
    det_ids = [f"G{i:03d}" for i in range(n_det)]

    for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"):
        sub = obs[(obs["model_id"] == mid) & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
        z_rows = sub.loc[zero_ids]
        assert not z_rows["measured"].any(), mid
        assert set(z_rows["model_status"]) == {"not_measured"}, mid
        for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
            assert z_rows[col].isna().all(), (mid, col)

        d_rows = sub.loc[det_ids]
        assert d_rows["measured"].all(), mid
        assert set(d_rows["model_status"]) == {"estimable"}, mid
        # Verify BH q_value uses m = n_det (plus M_COMP for m0/m1, NOT M_COMP for m2, and NEVER the 80 all-zero rows!)
        bh_ids = det_ids if mid == "m2_composition_adjusted" else [*det_ids, "M_COMP"]
        bh_rows = sub.loc[bh_ids]
        expected_q = stats.false_discovery_control(bh_rows["p_value"].to_numpy(dtype=float), method="bh")
        np.testing.assert_allclose(bh_rows["q_value"].to_numpy(dtype=float), expected_q, rtol=1e-6, atol=1e-7)
        # Prove all-zero inflation did NOT happen on G000 (m=20 or 21, not 100+)
        assert float(sub.loc["G000", "q_value"]) < 22.0 * float(sub.loc["G000", "p_value"]) + 1e-7


def test_m2_labelled_model_dependent_in_parquet_question_view_and_disease_view(tmp_path: Path) -> None:
    out_dir = tmp_path / "vectors"
    run_dataset_models(DEMO_DS, out_dir, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(out_dir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")

    m2 = obs[obs["model_id"] == "m2_composition_adjusted"]
    m01 = obs[obs["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
    assert bool(m2["model_dependent"].all())
    assert set(m2["model_dependency_label"]) == {"model-dependent"}
    assert not bool(m01["model_dependent"].any())
    assert m01["model_dependency_label"].isna().all()

    db_path = tmp_path / "compiled.sqlite"
    compile_map(out_dir, db_path, repo_root=EXAMPLES_ROOT, include_examples=False)
    qv = render_question_view(db_path)
    m2_lines = [ln for ln in qv.splitlines() if "m2=" in ln]
    assert m2_lines
    assert all("[model-dependent]" in ln for ln in m2_lines), m2_lines

    reg = Registry.load(REPO_ROOT)
    receipt = json.loads((out_dir / "receipt.json").read_text(encoding="utf-8"))
    claim = {"claim_id": "C1", "direction": "decrease", "object": {"id": "ENSMUSG00000029752"}}
    link = {
        "contrast_id": "GSE_DEMO_01.rapa_vs_veh_liver",
        "link_status": "rubric_confirmed",
        "link_type": "direct",
        "feature_id": "ENSMUSG00000029752",
    }
    ev = classify_recomputed_link(claim, link, obs, receipt["soft_flags"], n_bonferroni_tests=1, reg=reg)
    assert ev["models"]["m2_composition_adjusted"]["model_dependent"] is True
    assert ev["models"]["m2_composition_adjusted"]["model_dependency_label"] == "model-dependent"
    assert ev["models"]["m1_replicate_adjusted"]["model_dependent"] is False
    assert "[model-dependent]" in _format_model_entry("m2", ev["models"]["m2_composition_adjusted"])
    assert "[model-dependent]" not in _format_model_entry("m1", ev["models"]["m1_replicate_adjusted"])


def test_b1_not_measured_count_soft_flag_and_claim_reproduction(tmp_path: Path) -> None:
    rng = np.random.default_rng(101)
    n_per = 5
    sids = [f"S{i:02d}" for i in range(2 * n_per)]
    samples = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "treatment": ["case"] * n_per + ["ref"] * n_per}
    )
    det_mat = rng.poisson(200.0, (20, 2 * n_per)).astype(float) + 5.0
    zero_mat = np.zeros((15, 2 * n_per), dtype=float)
    counts = pd.DataFrame(
        np.vstack([det_mat, zero_mat]),
        index=[f"G{i:03d}" for i in range(20)] + [f"Z{i:03d}" for i in range(15)],
        columns=sids,
    )
    ds = _build_synthetic_dataset(tmp_path / "b1", samples, counts, scale="raw_counts")
    out = tmp_path / "out_b1"
    rec = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)
    nm_flags = [
        f
        for f in rec["soft_flags"]
        if "SYN_67.c" in f and "not_measured_all_zero" in f and "15 of 35" in f and "Z000" in f
    ]
    assert nm_flags, rec["soft_flags"]

    obs = pd.read_parquet(out / "SYN_67.c.parquet")
    m0_z0 = obs[(obs["model_id"] == "m0_author") & (obs["feature_id"] == "Z000")].iloc[0]
    repro = classify_claim_reproduction(
        "increase",
        None,
        {"log2fc": 1.2, "p_value": 0.01},
        m0_z0["effect"],
        m0_z0["std_error"],
        observed_p_value=m0_z0["p_value"],
        effect_metric=m0_z0["effect_metric"],
        model_status=m0_z0["model_status"],
        measured=m0_z0["measured"],
        link_status="rubric_confirmed",
        link_type="same_experiment",
        modality_match="same",
        context_match="exact",
    )
    assert repro["direction_agreement"] == "not_comparable"
    assert repro["reproduction_status"] == "not_computable"
    assert "not measured" in repro["detail"]


def test_b2_skipped_panel_markers_too_few_and_fallback_source(tmp_path: Path) -> None:
    alb, csf1r, sox17 = "ENSMUSG00000029368", "ENSMUSG00000024621", "ENSMUSG00000025902"
    rng = np.random.default_rng(202)
    n_per = 5
    sids = [f"S{i:02d}" for i in range(2 * n_per)]
    samples = pd.DataFrame(
        {"sample_id": sids, "replicate_unit_id": sids, "treatment": ["case"] * n_per + ["ref"] * n_per}
    )
    bg = rng.poisson(200.0, (25, 2 * n_per)).astype(float) + 20.0
    csf_row = np.array([[60, 120, 80, 140, 90, 65, 115, 85, 135, 95]], dtype=float)
    alb_zero = np.zeros((1, 2 * n_per), dtype=float)

    # 1. Liver panel with Alb all zero and Sox17 absent -> only Csf1r survives (< 2) -> not_estimable_too_few_panel_markers
    # Even if composition_marker_column is set, a tissue-panel contrast does not fall back to the contributor column.
    counts_few = pd.DataFrame(
        np.vstack([bg, alb_zero, csf_row]),
        index=[f"G{i:03d}" for i in range(25)] + [alb, csf1r],
        columns=sids,
    )
    ds_few = _build_synthetic_dataset(
        tmp_path / "few",
        samples,
        counts_few,
        contrast_overrides={"composition_marker_column": "G000"},
    )
    out_few = tmp_path / "out_few"
    rec_few = run_dataset_models(ds_few, out_few, repo_root=REPO_ROOT, execute_untrusted=True)
    obs_few = pd.read_parquet(out_few / "SYN_67.c.parquet")
    m2_few = obs_few[(obs_few["model_id"] == "m2_composition_adjusted") & (obs_few["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    assert m2_few.loc["G001", "model_status"] == "not_estimable_too_few_panel_markers"
    assert m2_few.loc[alb, "model_status"] == "not_measured"
    assert m2_few.loc["G001", "composition_source"] == "registry_panel"
    assert m2_few.loc["G001", "covariates_included"] == "[]"
    dropped_few = json.loads(m2_few.loc["G001", "covariates_dropped"])
    assert dropped_few[f"composition_panel:UBERON:0002107:{alb}"] == "not_measured: all_zero"
    assert dropped_few[f"composition_panel:UBERON:0002107:{sox17}"] == "not_measured: absent_from_matrix"
    assert any(
        "SYN_67.c" in f and "2 of 3" in f and alb in f and sox17 in f and "not_estimable_too_few_panel_markers" in f
        for f in rec_few["soft_flags"]
    ), rec_few["soft_flags"]

    # 2. Liver panel with log2_intensity where Alb is constant (1 surviving skip) and Csf1r+Sox17 vary (2 surviving -> estimable)
    log_bg = rng.normal(8.0, 0.5, (25, 2 * n_per))
    log_markers = np.vstack([np.full(2 * n_per, 10.0), np.log2(csf_row[0]), np.log2(csf_row[0] * 1.2 + 10.0)])
    counts_two = pd.DataFrame(
        np.vstack([log_bg, log_markers]),
        index=[f"G{i:03d}" for i in range(25)] + [alb, csf1r, sox17],
        columns=sids,
    )
    ds_two = _build_synthetic_dataset(tmp_path / "two", samples, counts_two, scale="log2_intensity")
    out_two = tmp_path / "out_two"
    rec_two = run_dataset_models(ds_two, out_two, repo_root=REPO_ROOT, execute_untrusted=True)
    obs_two = pd.read_parquet(out_two / "SYN_67.c.parquet")
    m2_two = obs_two[(obs_two["model_id"] == "m2_composition_adjusted") & (obs_two["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    assert m2_two.loc["G001", "model_status"] == "estimable"
    assert m2_two.loc["G001", "composition_source"] == "registry_panel"
    assert f"composition_panel:UBERON:0002107:{csf1r}+{sox17}" in json.loads(m2_two.loc["G001", "covariates_included"])
    assert json.loads(m2_two.loc["G001", "covariates_dropped"])[f"composition_panel:UBERON:0002107:{alb}"] == "constant: single unique value"
    assert any("SYN_67.c" in f and "1 of 3" in f and alb in f for f in rec_two["soft_flags"])

    # 3. Contrast-file fallback when no registry panel applies (panel-less anatomy or cell_type) -> composition_source='contrast_file'
    for tag, ctx_override in (
        ("no_panel", {"taxon": "NCBITaxon:10090", "anatomy": "UBERON:0000468", "model_system": "animal_in_vivo"}),
        ("cell_type", {"taxon": "NCBITaxon:10090", "anatomy": "UBERON:0002107", "cell_type": "CL:0000182", "model_system": "animal_in_vivo"}),
    ):
        ds_fb = _build_synthetic_dataset(
            tmp_path / tag,
            samples,
            counts_few,
            contrast_overrides={"composition_marker_column": "G000", "context": ctx_override},
        )
        out_fb = tmp_path / f"out_{tag}"
        run_dataset_models(ds_fb, out_fb, repo_root=REPO_ROOT, execute_untrusted=True)
        obs_fb = pd.read_parquet(out_fb / "SYN_67.c.parquet")
        m2_fb = obs_fb[obs_fb["model_id"] == "m2_composition_adjusted"]
        m01_fb = obs_fb[obs_fb["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
        assert set(m2_fb["composition_source"]) == {"contrast_file"}, tag
        assert m01_fb["composition_source"].isna().all(), tag
        assert (m2_fb.loc[m2_fb["feature_id"] == "G001", "model_status"] == "estimable").all(), tag

    # 4. Checker F7 & checker_panel_df_off killer: 3v3 liver with batch+sex (p_m1=4, n=6) and NO composition_marker_column
    reg = Registry.load(REPO_ROOT)
    sids_3v3 = ["S0", "S1", "S2", "S3", "S4", "S5"]
    samples_3v3 = pd.DataFrame(
        {
            "sample_id": sids_3v3,
            "replicate_unit_id": sids_3v3,
            "treatment": ["case", "case", "case", "ref", "ref", "ref"],
            "batch": ["B1", "B2", "B1", "B1", "B2", "B2"],
            "sex": ["female", "male", "female", "male", "female", "male"],
        }
    )
    mat_3v3_full = pd.DataFrame(
        np.vstack(
            [
                rng.poisson(200, (12, 6)).astype(float) + 20.0,
                np.array([[100, 140, 110, 130, 95, 125], [60, 90, 70, 85, 55, 80], [40, 70, 50, 65, 45, 75]], dtype=float),
            ]
        ),
        index=[f"G{i:03d}" for i in range(12)] + [alb, csf1r, sox17],
        columns=sids_3v3,
    )
    ds_chk_full = _build_synthetic_dataset(
        tmp_path / "chk_full",
        samples_3v3,
        mat_3v3_full,
        manifest_overrides={"sex_evidence": "repository_metadata"},
    )
    man_full, cdocs_full, errs_full = load_dataset_docs(ds_chk_full, REPO_ROOT)
    assert errs_full == []
    res_full, _ = check_dataset_tables(man_full, cdocs_full, samples_3v3, mat_3v3_full, reg)
    assert any("insufficient_df" in f and "m2 requires 5 parameters" in f for f in res_full.soft_flags), res_full.soft_flags

    # F7: if Alb is all-zero and Sox17 is absent (< 2 surviving panel markers), checker does not emit m2 insufficient_df
    mat_3v3_one = mat_3v3_full.drop(index=sox17).copy()
    mat_3v3_one.loc[alb] = 0.0
    res_one, _ = check_dataset_tables(man_full, cdocs_full, samples_3v3, mat_3v3_one, reg)
    assert not any("insufficient_df" in f for f in res_one.soft_flags), res_one.soft_flags


def test_m2_statsmodels_reference_and_weight_sign_and_zscore(tmp_path: Path) -> None:
    alb, csf1r, sox17 = "ENSMUSG00000029368", "ENSMUSG00000024621", "ENSMUSG00000025902"
    rng = np.random.default_rng(303)
    n_per = 7
    n = 2 * n_per
    sids = [f"S{i:02d}" for i in range(n)]
    is_case = np.r_[np.ones(n_per), np.zeros(n_per)]
    c = rng.normal(0.0, 1.0, n) + 1.0 * is_case
    log_mu = rng.normal(8.0, 0.8, (30, 1)) + rng.normal(0.0, 0.28, (30, n))
    log_mu[0] += 1.6 * c  # composition-only confounding on G000
    log_mu[1] += 1.0 * is_case  # true treatment signal on G001
    # Alb has large mean & SD (11 +/- 1.4) and negative loading; Csf1r & Sox17 have smaller SD (6.5 +/- 0.4) and positive loading
    markers = np.vstack([11.0 - 1.4 * c, 6.8 + 0.4 * c, 6.3 + 0.4 * c]) + rng.normal(0.0, 0.15, (3, n))
    counts = pd.DataFrame(
        rng.poisson(2.0 ** np.vstack([log_mu, markers])).astype(float),
        index=[f"G{i:03d}" for i in range(30)] + [alb, csf1r, sox17],
        columns=sids,
    )
    samples = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "treatment": ["case"] * n_per + ["ref"] * n_per})
    ds = _build_synthetic_dataset(tmp_path / "ref", samples, counts)
    out = tmp_path / "out_ref"
    run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(out / "SYN_67.c.parquet")
    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    m2 = obs[(obs["model_id"] == "m2_composition_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")

    method = str(m2["normalization_method"].iloc[0])
    assert method in {"library_size", "median_of_ratios"}
    expr = _normalize_counts(counts, method)
    z = lambda v: (v - v.mean()) / v.std()
    score = (-z(expr.loc[alb].to_numpy()) + z(expr.loc[csf1r].to_numpy()) + z(expr.loc[sox17].to_numpy())) / 3.0
    X = np.column_stack([np.ones(n), is_case, score])
    for gid in [f"G{i:03d}" for i in range(30)]:
        fit = sm.OLS(expr.loc[gid].to_numpy(), X).fit()
        ref = np.array([fit.params[1], fit.bse[1], fit.pvalues[1]])
        got = m2.loc[gid, ["effect", "std_error", "p_value"]].to_numpy(dtype=float)
        np.testing.assert_allclose(got, ref, rtol=1e-4, atol=1e-5)
    assert abs(float(m2.loc["G000", "effect"])) < 0.3 * abs(float(m1.loc["G000", "effect"]))
    assert abs(float(m2.loc["G001", "effect"]) - 1.0) < 0.3


def test_m2_threshold_and_collinearity_mutant_killers(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    n = 12
    g = np.array([1.0] * 6 + [0.0] * 6)
    sids = [f"S{i:02d}" for i in range(n)]
    d_raw = np.array([-1.5, -0.5, 0.0, 0.5, 1.0, 1.5, -1.5, -0.5, 0.0, 0.5, 1.0, 1.5])
    gz = (g - g.mean()) / g.std()
    dz = d_raw - (d_raw @ gz) / (gz @ gz) * gz
    dz = dz / dz.std()
    noise = rng.normal(0.0, 1.0, n)
    noise = noise - (noise @ gz) / (gz @ gz) * gz - (noise @ dz) / (dz @ dz) * dz
    noise = noise / noise.std()

    # 1. full_r2_relaxed killer: R2_group=0.49 < 0.90, R2_full=0.994 >= 0.99, cond=25.9 < 30.0
    c_full = 0.7 * gz + 0.71 * dz + 0.077 * noise
    meta_full = pd.DataFrame(
        {
            "sample_id": sids,
            "treatment": ["case"] * 6 + ["ref"] * 6,
            "depth": 100.0 + 10.0 * dz,
            "comp": c_full,
        }
    )
    X_full, err_full = _build_design_matrix(meta_full, "treatment", "case", ["depth", "comp"], comp_covariates={"comp"})
    assert X_full is None and err_full == "not_estimable_collinear_composition"

    # 2. cond_relaxed killer: R2_group=0.049 < 0.90, R2_full=0.985 < 0.99, cond_m1=4.36 < 30.0, cond=37.3 >= 30.0
    d2 = 0.90 * gz + np.sqrt(1.0 - 0.90**2) * dz
    cc = (gz - d2) / np.std(gz - d2)
    c_cond = np.sqrt(0.985) * cc + np.sqrt(0.015) * noise
    meta_cond = pd.DataFrame(
        {
            "sample_id": sids,
            "treatment": ["case"] * 6 + ["ref"] * 6,
            "depth": 100.0 + 10.0 * d2,
            "comp": c_cond,
        }
    )
    X_cond, err_cond = _build_design_matrix(meta_cond, "treatment", "case", ["depth", "comp"], comp_covariates={"comp"})
    assert X_cond is None and err_cond == "not_estimable_collinear_composition"

    # 3. F5(a): badly conditioned m1 (cond_m1 > 30) with orthogonal comp stays estimable in m2
    d_bad = 0.9994 * gz + np.sqrt(1.0 - 0.9994**2) * dz
    meta_f5a = pd.DataFrame(
        {
            "sample_id": sids,
            "treatment": ["case"] * 6 + ["ref"] * 6,
            "depth": 100.0 + 10.0 * d_bad,
            "comp": noise,
        }
    )
    X_f5a, err_f5a = _build_design_matrix(meta_f5a, "treatment", "case", ["depth", "comp"], comp_covariates={"comp"})
    assert X_f5a is not None and err_f5a is None

    # 4. const_comp_allowed killer: constant numeric composition column returns not_estimable_collinear_composition
    meta_const = pd.DataFrame({"sample_id": sids, "treatment": ["case"] * 6 + ["ref"] * 6, "comp": 5.0})
    X_const, err_const = _build_design_matrix(meta_const, "treatment", "case", ["comp"], comp_covariates={"comp"})
    assert X_const is None and err_const == "not_estimable_collinear_composition"

    # 5. F4: per-feature NaN subset collinearity returns not_estimable_collinear_composition
    comp_f4 = np.array([1.0, 1.0, 1.0, 1.0, 1.0, 0.8, 0.0, 0.0, 0.0, 1.0, 1.0, 2.0])
    # Weakly correlated with g overall (R2 < 0.10), while on first 8 finite samples R2(comp ~ g) >= 0.96
    X_f4 = np.column_stack([np.ones(n), g, comp_f4])
    y_f4 = np.array([2.0, 2.2, 2.1, 1.0, 1.1, 0.9, 1.0, 1.2, np.nan, np.nan, np.nan, np.nan])
    assert _build_design_matrix(
        pd.DataFrame({"sample_id": sids, "treatment": ["case"] * 6 + ["ref"] * 6, "comp": comp_f4}),
        "treatment",
        "case",
        ["comp"],
        comp_covariates={"comp"},
    )[1] is None
    assert all(np.isnan(v) for v in _fit_feature_ols(y_f4, X_f4, comp_indices=[2]))
    assert _feature_non_estimable_status(y_f4, X_f4, "log2FC", comp_indices=[2]) == "not_estimable_collinear_composition"

    # 6. Cox mutant killers: cox_const_comp_allowed and cox_comp_index_shift
    surv_time = np.array([5, 7, 9, 11, 13, 15, 6, 8, 10, 12, 14, 16], dtype=float)
    surv_evt = np.array([1, 1, 0, 1, 1, 1, 1, 0, 1, 1, 1, 1], dtype=int)
    cox_const = fit_cox_ph(surv_time, surv_evt, g, covariates=pd.DataFrame({"comp": np.full(n, 3.0)}), comp_covariates={"comp"})
    assert cox_const["status"] == "not_estimable_collinear_composition"

    # Categorical batch BEFORE comp: balanced across group (R2_batch~group = 0), while comp has R2(comp~group) ~ 0.93 (< 0.99, cond < 30)
    cox_shifted_df = pd.DataFrame(
        {
            "batch": ["B1", "B2", "B1", "B2", "B1", "B2", "B1", "B2", "B1", "B2", "B1", "B2"],
            "comp": g + 0.14 * np.array([1, -1, 1, -1, 0, 0, 1, -1, 1, -1, 0, 0], dtype=float),
        }
    )
    cox_shift = fit_cox_ph(surv_time, surv_evt, g, covariates=cox_shifted_df, comp_covariates={"comp"})
    assert cox_shift["status"] == "not_estimable_collinear_composition"

    # 7. F5(b): zero-total sample (NOT_DEFENSIBLE) with liver panel genes present reports not_estimable_no_defensible_normalization
    alb, csf1r, sox17 = "ENSMUSG00000029368", "ENSMUSG00000024621", "ENSMUSG00000025902"
    raw_nd = pd.DataFrame(
        rng.poisson(100.0, (28, n)).astype(float) + 5.0,
        index=[f"G{i:03d}" for i in range(25)] + [alb, csf1r, sox17],
        columns=sids,
    )
    raw_nd["S00"] = 0.0
    meta_nd = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "treatment": ["case"] * 6 + ["ref"] * 6})
    norm_nd = _contrast_normalization(raw_nd, meta_nd, "treatment", "case", "ref", "raw_counts")
    expr_nd = _normalize_for_contrast(raw_nd, "raw_counts", norm_nd)
    reg = Registry.load(REPO_ROOT)
    cdoc_nd = {"contrast_id": "ND.c", "context": {"taxon": "NCBITaxon:10090", "anatomy": "UBERON:0002107"}}
    comp_nd = _resolve_composition_adjustment(cdoc_nd, {}, reg, expr_nd, raw_nd, meta_nd, sids, "raw_counts")
    meta_nd_m2 = meta_nd.copy()
    if comp_nd.get("values") is not None:
        meta_nd_m2[comp_nd["cov_name"]] = meta_nd_m2["sample_id"].map(comp_nd["values"]).to_numpy(dtype=float)
    m2_nd = _run_panel_model(
        expr_nd,
        raw_nd,
        meta_nd_m2,
        "ND.c",
        "m2_composition_adjusted",
        "treatment",
        "case",
        "ref",
        ["_comp_marker"] if comp_nd["has_marker"] else [],
        "log2FC",
        REPO_ROOT,
        declared_scale="raw_counts",
        comp_covariates=frozenset({"_comp_marker"}) if comp_nd["has_marker"] else frozenset(),
        excluded_marker_features=comp_nd["excluded_markers"],
        composition_source=comp_nd["composition_source"],
    )
    assert set(m2_nd["model_status"]) == {"not_estimable_no_defensible_normalization"}


def test_f2_panel_provenance_and_validation() -> None:
    reg = Registry.load(REPO_ROOT)
    assert reg.composition_marker_panels
    for taxon_id, panels in reg.composition_marker_panels.items():
        for anat_id, panel in panels.items():
            assert isinstance(panel.get("source"), str) and panel["source"].strip(), (taxon_id, anat_id)

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE terms (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
    conn.execute("CREATE TABLE taxa (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
    terms = [
        {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus"},
        {"id": "UBERON:0002107", "type": "anatomy", "name": "liver"},
        {"id": "ENSMUSG00000029368", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Alb"},
    ]
    for t in terms:
        conn.execute("INSERT INTO terms (id, record) VALUES (?, ?)", (t["id"], json.dumps(t)))
    conn.commit()

    base_panel = {
        "NCBITaxon:10090": {
            "UBERON:0002107": {
                "source": "Test Atlas v1",
                "markers": [{"gene_id": "ENSMUSG00000029368", "symbol": "Alb", "weight": -1.0}],
            }
        }
    }
    Registry({"registry_version": "test", "terms": [], "composition_marker_panels": base_panel}, conn, "0")

    bad_source = {
        "NCBITaxon:10090": {
            "UBERON:0002107": {"markers": [{"gene_id": "ENSMUSG00000029368", "symbol": "Alb", "weight": -1.0}]}
        }
    }
    with pytest.raises(ValueError, match="source"):
        Registry({"registry_version": "test", "terms": [], "composition_marker_panels": bad_source}, conn, "0")

    bad_symbol = {
        "NCBITaxon:10090": {
            "UBERON:0002107": {
                "source": "Test Atlas v1",
                "markers": [{"gene_id": "ENSMUSG00000029368", "symbol": "WrongSym", "weight": -1.0}],
            }
        }
    }
    with pytest.raises(ValueError, match="symbol"):
        Registry({"registry_version": "test", "terms": [], "composition_marker_panels": bad_symbol}, conn, "0")


def test_composition_panel_strict_vs_external_custom_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gzip
    from a4b.registry import MONDO_EXACT_SYNONYMS_SHA256

    monkeypatch.delenv("A4B_REGISTRY_INDEX", raising=False)

    def _build_synth_v1(target_dir: Path, terms_records: list[dict], *, with_seed: bool = False) -> None:
        target_dir.mkdir(parents=True, exist_ok=True)
        if with_seed:
            (target_dir / "seed_terms.yaml").write_text(
                (REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            (target_dir / "curated_synonyms.yaml").write_text(
                (REPO_ROOT / "registry" / "curated_synonyms.yaml").read_text(encoding="utf-8"),
                encoding="utf-8",
            )

        def _write_gz(name: str, lines: list[str]) -> str:
            p = target_dir / name
            with gzip.open(p, "wt", encoding="utf-8") as f:
                for ln in lines:
                    f.write(ln + "\n")
            return hashlib.sha256(p.read_bytes()).hexdigest()

        terms_sha = _write_gz("registry_v1_terms.jsonl.gz", [json.dumps(r) for r in terms_records])
        orth_sha = _write_gz(
            "registry_v1_orthologs.tsv.gz",
            ["mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\tis_high_confidence\tgoc_score\twga_coverage"],
        )
        par_sha = _write_gz("registry_v1_parents.tsv.gz", ["child_id\tparent_id\trelation"])
        stax_sha = _write_gz(
            "registry_v1_species_taxa.jsonl.gz",
            [
                json.dumps({"id": "NCBITaxon:9606", "name": "Homo sapiens", "rank": "species", "synonyms": ["human"]}),
                json.dumps({"id": "NCBITaxon:10090", "name": "Mus musculus", "rank": "species", "synonyms": ["mouse"]}),
            ],
        )
        (target_dir / "mondo_exact_synonyms.tsv.gz").write_bytes(
            (REPO_ROOT / "registry" / "mondo_exact_synonyms.tsv.gz").read_bytes()
        )
        manifest = {
            "schema_version": "0.1",
            "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
            "orthologs": {
                "file": "registry_v1_orthologs.tsv.gz",
                "sha256": orth_sha,
                "taxon": "NCBITaxon:10090",
                "source": "synth",
                "release": "1",
                "relations": 0,
            },
            "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha, "relations": 0},
            "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": stax_sha},
            "mondo_exact_synonyms": {"file": "mondo_exact_synonyms.tsv.gz", "sha256": MONDO_EXACT_SYNONYMS_SHA256},
        }
        (target_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    # 1. External custom data_dir omitting UBERON:0000955 loads cleanly and keeps only panels whose refs are present.
    synth_dir = tmp_path / "synth_data_dir"
    _build_synth_v1(
        synth_dir,
        [
            {"id": "ENSMUSG00000024621", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Csf1r", "synonyms": []},
            {"id": "ENSMUSG00000025902", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Sox17", "synonyms": []},
        ],
    )
    ext_reg = Registry.load(REPO_ROOT, data_dir=synth_dir)
    try:
        assert ext_reg.composition_panel_for("NCBITaxon:10090", "UBERON:0002107") is not None
        assert ext_reg.composition_panel_for("NCBITaxon:10090", "UBERON:0000955") is None
        assert ext_reg.composition_panel_for("NCBITaxon:9606", "UBERON:0002107") is None
    finally:
        ext_reg.close()

    # Present terms in an external custom data_dir still enforce symbol/taxon consistency.
    synth_bad_sym = tmp_path / "synth_bad_sym"
    _build_synth_v1(
        synth_bad_sym,
        [
            {"id": "ENSG00000163631", "type": "gene", "taxon": "NCBITaxon:9606", "name": "WrongALB", "synonyms": []},
        ],
    )
    with pytest.raises(ValueError, match="symbol"):
        Registry.load(REPO_ROOT, data_dir=synth_bad_sym)

    # 2. Repo-local Registry.load(tmp_repo) and Registry.load(tmp_repo, data_dir=tmp_repo/"registry") remain strict.
    tmp_repo = tmp_path / "tmp_repo"
    _build_synth_v1(
        tmp_repo / "registry",
        [
            {"id": "ENSMUSG00000024621", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Csf1r", "synonyms": []},
            {"id": "ENSMUSG00000025902", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Sox17", "synonyms": []},
        ],
        with_seed=True,
    )
    with pytest.raises(ValueError, match="UBERON:0000955"):
        Registry.load(tmp_repo)
    with pytest.raises(ValueError, match="UBERON:0000955"):
        Registry.load(tmp_repo, data_dir=tmp_repo / "registry")

    # 3. Direct Registry(...) enforces strict term checks by default and structural/weight checks even when strict_panel_refs=False.
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE terms (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
    conn.execute("CREATE TABLE taxa (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
    for t in (
        {"id": "NCBITaxon:10090", "type": "taxon", "name": "Mus musculus"},
        {"id": "UBERON:0002107", "type": "anatomy", "name": "liver"},
        {"id": "CL:0000182", "type": "cell_type", "name": "hepatocyte"},
        {"id": "ENSMUSG00000029368", "type": "gene", "taxon": "NCBITaxon:10090", "name": "Alb"},
    ):
        conn.execute("INSERT INTO terms (id, record) VALUES (?, ?)", (t["id"], json.dumps(t)))
    conn.commit()

    def _panel(taxon: str = "NCBITaxon:10090", anat: str = "UBERON:0002107", gene: str = "ENSMUSG00000029368", cell_type: str | None = "CL:0000182", weight: float = -1.0) -> dict:
        marker: dict = {"gene_id": gene, "symbol": "Alb", "weight": weight}
        if cell_type is not None:
            marker["cell_type"] = cell_type
        return {taxon: {anat: {"source": "Test Atlas v1", "markers": [marker]}}}

    with pytest.raises(ValueError, match="taxon"):
        Registry({"registry_version": "test", "terms": [], "composition_marker_panels": _panel(taxon="NCBITaxon:999999")}, conn, "0")
    with pytest.raises(ValueError, match="anatomy"):
        Registry({"registry_version": "test", "terms": [], "composition_marker_panels": _panel(anat="UBERON:0000955")}, conn, "0")
    with pytest.raises(ValueError, match="gene"):
        Registry({"registry_version": "test", "terms": [], "composition_marker_panels": _panel(gene="ENSMUSG99999999999")}, conn, "0")
    with pytest.raises(ValueError, match="cell_type"):
        Registry({"registry_version": "test", "terms": [], "composition_marker_panels": _panel(cell_type="CL:9999999")}, conn, "0")

    non_strict = Registry(
        {"registry_version": "test", "terms": [], "composition_marker_panels": _panel(anat="UBERON:0000955")},
        conn,
        "0",
        strict_panel_refs=False,
    )
    assert non_strict.composition_marker_panels == {}
    with pytest.raises(ValueError, match="invalid weight"):
        Registry(
            {"registry_version": "test", "terms": [], "composition_marker_panels": _panel(anat="UBERON:0000955", weight=0.0)},
            conn,
            "0",
            strict_panel_refs=False,
        )
    conn.close()


def test_f3_survival_m2_normalizes_count_panel(tmp_path: Path) -> None:
    alb, csf1r, sox17 = "ENSMUSG00000029368", "ENSMUSG00000024621", "ENSMUSG00000025902"
    rng = np.random.default_rng(404)
    n_per = 8
    n = 2 * n_per
    sids = [f"A{i:02d}" for i in range(n)]
    is_trt = np.r_[np.ones(n_per), np.zeros(n_per)]
    c = rng.normal(0.0, 1.0, n)
    depth_mult = np.array([20.0 if i < n_per else 1.0 for i in range(n)], dtype=float)
    time_vals = np.array([10 + (i % 7) + 2.0 * is_trt[i] + 1.5 * c[i] for i in range(n)], dtype=float)
    event_vals = np.ones(n, dtype=int)

    bg_mu = np.full((30, n), 120.0) * depth_mult[None, :]
    m_mu = np.vstack([400.0 * 2.0 ** (-0.7 * c), 80.0 * 2.0 ** (0.7 * c), 70.0 * 2.0 ** (0.7 * c)]) * depth_mult[None, :]
    counts = pd.DataFrame(
        rng.poisson(np.vstack([bg_mu, m_mu])).astype(float),
        index=[f"G{i:03d}" for i in range(30)] + [alb, csf1r, sox17],
        columns=sids,
    )
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "treatment": ["case"] * n_per + ["ref"] * n_per,
            "time": time_vals,
            "event": event_vals,
        }
    )
    ds = _build_synthetic_dataset(
        tmp_path / "surv",
        samples,
        counts,
        scale="raw_counts",
        manifest_overrides={"modality": "OBI:0000699"},
        contrast_overrides={
            "variable_type": "survival",
            "outcome_feature_id": "MP:0010768",
            "time_column": "time",
            "event_column": "event",
        },
    )
    out = tmp_path / "out_surv"
    run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(out / "SYN_67.c.parquet").set_index("model_id")
    m2 = obs.loc["m2_composition_adjusted"]
    assert m2["model_status"] == "estimable"
    assert m2["composition_source"] == "registry_panel"
    assert "composition_panel:UBERON:0002107:" in m2["covariates_included"]

    # Must match PHReg on library-size / MoR normalized log2 panel score (NOT raw depth-driven counts)
    expr = _normalize_counts(counts, "library_size")
    z = lambda v: (v - v.mean()) / v.std()
    score_norm = (-z(expr.loc[alb].to_numpy()) + z(expr.loc[csf1r].to_numpy()) + z(expr.loc[sox17].to_numpy())) / 3.0
    score_raw = (-z(counts.loc[alb].to_numpy()) + z(counts.loc[csf1r].to_numpy()) + z(counts.loc[sox17].to_numpy())) / 3.0
    ref_norm = PHReg(time_vals, np.column_stack([is_trt, score_norm]), status=event_vals, ties="breslow").fit()
    ref_raw = PHReg(time_vals, np.column_stack([is_trt, score_raw]), status=event_vals, ties="breslow").fit()
    assert abs(float(m2["effect"]) - float(ref_norm.params[0])) < 0.05
    assert abs(float(m2["effect"]) - float(ref_raw.params[0])) > 0.1


def test_f10_set_rollup_carries_m2_model_dependent_label(tmp_path: Path) -> None:
    out_dir = tmp_path / "vectors"
    run_dataset_models(DEMO_DS, out_dir, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    reg = Registry.load(REPO_ROOT)
    rollup = compile_set_evidence("GO:0090398", out_dir, reg, model_id="m2_composition_adjusted")
    assert rollup["model_dependent"] is True
    assert rollup["model_dependency_label"] == "model-dependent"
    assert "[model-dependent]" in render_set_evidence_view(rollup)
