"""KAN-56: enforce the 3-per-group minimum for contrasts as descriptive-only with low_n flag and no p/q/z."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

from a4b.checker import hash_tables, parse_dataset_to_tables
from a4b.compiler import compile_map, render_question_view
from a4b.disease_view import _format_model_entry, classify_recomputed_link
from a4b.models import (
    LOW_N_STATUS,
    _contrast_normalization,
    _normalize_for_contrast,
    _run_panel_model,
    run_dataset_models,
    run_models_from_tables,
)
from a4b.registry import Registry
from a4b.sdk import pseudobulk

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = REPO_ROOT / "examples"
DEMO_DS = EXAMPLES_ROOT / "datasets" / "GSE_DEMO_01"
CONTRAST_ID = "GSE_DEMO_01.rapa_vs_veh_liver"


def _subset_demo_dataset(
    tmp_path: Path,
    keep_units: list[str],
    *,
    author_unit: str = "replicate",
    drop_marker: bool = False,
    dropped_covariates: dict[str, str] | None = None,
) -> tuple[Path, Path]:
    """Create an isolated examples-like repo root with GSE_DEMO_01 subsetted to `keep_units`."""
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    for name in ("registry", "schema", "concepts", "signatures"):
        (root / name).symlink_to((EXAMPLES_ROOT / name).resolve())
    for name in ("papers", "trusted_corpus", "trusted_verifications"):
        shutil.copytree(EXAMPLES_ROOT / name, root / name)

    ds = root / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)

    samples = pd.read_csv(ds / "fixtures" / "sample_sheet.tsv", sep="\t")
    samples = samples[samples["replicate_unit_id"].isin(keep_units)].reset_index(drop=True)
    keep_cols = ["gene_symbol", *samples["sample_id"]]
    counts = pd.read_csv(ds / "fixtures" / "raw_counts.tsv", sep="\t")[keep_cols]

    samples.to_csv(ds / "fixtures" / "sample_sheet.tsv", sep="\t", index=False)
    counts.to_csv(ds / "fixtures" / "raw_counts.tsv", sep="\t", index=False)

    manifest = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    manifest["expected_sample_count"] = len(samples)
    for src in manifest["sources"]:
        fpath = ds / "fixtures" / src["local_name"]
        src["sha256"] = hashlib.sha256(fpath.read_bytes()).hexdigest()
        src["bytes"] = fpath.stat().st_size
    (ds / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    cpath = ds / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc = yaml.safe_load(cpath.read_text(encoding="utf-8"))
    cdoc["author_model_spec"] = {"unit": author_unit, "test": "ols_log1p"}
    if dropped_covariates is not None:
        cdoc["dropped_covariates"] = dropped_covariates
    if drop_marker:
        cdoc["composition_marker_column"] = None
        cdoc["context"]["anatomy"] = "UBERON:0000468"
    cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return root, ds


def _assert_descriptive_only(df: pd.DataFrame) -> None:
    assert not df.empty
    assert set(df["model_status"]) == {LOW_N_STATUS}
    assert df["p_value"].isna().all()
    assert df["q_value"].isna().all()
    assert df["z_stat"].isna().all()
    assert df["std_error"].isna().all()
    assert df["hurdle_p_value"].isna().all()
    assert df.loc[df["measured"], "effect"].notna().all()


def test_2v2_contrast_end_to_end_descriptive_only_with_low_n_flag(tmp_path: Path) -> None:
    root, ds = _subset_demo_dataset(tmp_path, ["M01", "M02", "M06", "M07"])
    tables = tmp_path / "tables"
    out = tmp_path / "out"

    parse_dataset_to_tables(ds, tables, repo_root=root, execute_untrusted=True)
    receipt = run_models_from_tables(ds, tables, out, hash_tables(tables), repo_root=root)

    assert f"design_flag[{CONTRAST_ID}]: low_n (n_case=2, n_ref=2 replicate units)" in receipt["soft_flags"]

    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    assert set(obs["model_id"]) == {"m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"}
    assert {"molecular_or_trait", "signature", "operational_definition"} <= set(obs["feature_type"])
    _assert_descriptive_only(obs)
    assert (obs["n_units_case"] == 2).all()
    assert (obs["n_units_ref"] == 2).all()
    assert obs["mean_abundance"].notna().all()
    assert obs["fraction_detected_case"].notna().all()
    assert obs["fraction_detected_ref"].notna().all()
    assert (obs["covariates_included"] == "[]").all()

    # Check descriptive effect matches exact normalized mean(case) - mean(ref)
    samples_df = pd.read_parquet(tables / "samples.parquet")
    matrix_df = pd.read_parquet(tables / "matrix.parquet").set_index("feature_id")
    rep_raw, rep_meta = pseudobulk(matrix_df, samples_df, replicate_col="replicate_unit_id", agg="sum")
    norm = _contrast_normalization(rep_raw, rep_meta, "treatment", "rapamycin", "vehicle", "raw_counts")
    rep_ids = list(rep_meta.loc[rep_meta["treatment"].isin(["rapamycin", "vehicle"]), "sample_id"])
    rep_expr = _normalize_for_contrast(rep_raw[rep_ids], "raw_counts", norm)
    case_ids = list(rep_meta.loc[rep_meta["treatment"] == "rapamycin", "sample_id"])
    ref_ids = list(rep_meta.loc[rep_meta["treatment"] == "vehicle", "sample_id"])
    expected_lfc = rep_expr[case_ids].mean(axis=1) - rep_expr[ref_ids].mean(axis=1)

    for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"):
        mol = obs[(obs["model_id"] == mid) & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
        np.testing.assert_allclose(
            mol.loc[expected_lfc.index, "effect"].to_numpy(dtype=float),
            expected_lfc.to_numpy(dtype=float),
            rtol=1e-5,
            atol=1e-5,
        )


def test_sample_level_m0_is_also_descriptive_when_replicate_units_under_3(tmp_path: Path) -> None:
    """2 mice per arm x 2 technical lanes = 4 samples per arm, yet only 2 replicate units per arm."""
    root, ds = _subset_demo_dataset(tmp_path, ["M01", "M02", "M06", "M07"], author_unit="sample")
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=root, execute_untrusted=True)

    assert f"design_flag[{CONTRAST_ID}]: low_n (n_case=2, n_ref=2 replicate units)" in receipt["soft_flags"]
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    m0 = obs[obs["model_id"] == "m0_author"]
    assert (m0["n_units_case"] == 4).all()
    assert (m0["n_units_ref"] == 4).all()
    _assert_descriptive_only(m0)


@pytest.mark.parametrize(
    "keep_units, exp_case, exp_ref",
    [
        (["M01", "M02", "M03", "M04", "M05", "M06"], 1, 5),
        (["M01", "M02", "M03", "M04", "M05", "M06", "M07"], 2, 5),
        (["M01", "M02", "M06", "M07", "M08"], 3, 2),
    ],
)
def test_asymmetric_low_n_contrasts_suppress_inference(
    tmp_path: Path, keep_units: list[str], exp_case: int, exp_ref: int
) -> None:
    root, ds = _subset_demo_dataset(tmp_path, keep_units)
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=root, execute_untrusted=True)

    assert f"design_flag[{CONTRAST_ID}]: low_n (n_case={exp_case}, n_ref={exp_ref} replicate units)" in receipt["soft_flags"]
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    _assert_descriptive_only(obs)


def test_low_n_preserves_not_estimable_no_marker_and_no_defensible_norm(tmp_path: Path) -> None:
    # Missing marker in m2 remains not_estimable_no_marker while m0/m1 are low_n_descriptive
    root, ds = _subset_demo_dataset(tmp_path / "no_marker", ["M01", "M02", "M06", "M07"], drop_marker=True)
    out = tmp_path / "out_no_marker"
    run_dataset_models(ds, out, repo_root=root, execute_untrusted=True)
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    _assert_descriptive_only(obs[obs["model_id"].isin(["m0_author", "m1_replicate_adjusted"])])
    m2 = obs[obs["model_id"] == "m2_composition_adjusted"]
    assert set(m2["model_status"]) == {"not_estimable_no_marker"}
    for col in ("effect", "std_error", "p_value", "q_value", "z_stat", "hurdle_p_value"):
        assert m2[col].isna().all()

    # Zero-total sample in 2v2 keeps not_estimable_no_defensible_normalization
    counts = pd.DataFrame(
        [[10.0, 20.0, 0.0, 40.0], [5.0, 15.0, 0.0, 25.0]],
        index=["G1", "G2"],
        columns=["C1", "C2", "R1", "R2"],
    )
    meta = pd.DataFrame(
        {
            "sample_id": ["C1", "C2", "R1", "R2"],
            "replicate_unit_id": ["C1", "C2", "R1", "R2"],
            "group": ["case", "case", "ref", "ref"],
        }
    )
    info = _contrast_normalization(counts, meta, "group", "case", "ref", "raw_counts")
    expr = _normalize_for_contrast(counts, "raw_counts", info)
    res = _run_panel_model(expr, counts, meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "log2FC", tmp_path)
    assert set(res["model_status"]) == {"not_estimable_no_defensible_normalization"}
    assert res["effect"].isna().all()
    assert res["p_value"].isna().all() and res["q_value"].isna().all() and res["z_stat"].isna().all()


def test_low_n_large_shift_keeps_flag_and_uses_low_n_status(tmp_path: Path) -> None:
    rng = np.random.default_rng(11)
    n_genes = 1500
    base = np.exp(rng.normal(np.log(200.0), 1.0, n_genes))
    lfc = np.zeros(n_genes)
    lfc[:600] = 1.5  # 40% one-way shift
    mu = base[:, None] * 2.0 ** (lfc[:, None] * np.array([1.0, 1.0, 0.0, 0.0])[None, :])
    size = np.broadcast_to((1.0 / (0.05 + 1.0 / base))[:, None], mu.shape)
    mat = rng.negative_binomial(size, size / (size + mu)).astype(float)
    sids = ["C1", "C2", "R1", "R2"]
    counts = pd.DataFrame(mat, index=[f"G{i:04d}" for i in range(n_genes)], columns=sids)
    meta = pd.DataFrame({"sample_id": sids, "replicate_unit_id": sids, "group": ["case", "case", "ref", "ref"]})
    info = _contrast_normalization(counts, meta, "group", "case", "ref", "raw_counts")
    assert info["normalization_flag"] == "large_one_way_shift"
    expr = _normalize_for_contrast(counts, "raw_counts", info)
    res = _run_panel_model(expr, counts, meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "log2FC", tmp_path)
    assert set(res["normalization_flag"]) == {"large_one_way_shift"}
    _assert_descriptive_only(res)


def test_low_n_non_count_scale_computes_mean_difference(tmp_path: Path) -> None:
    expr = pd.DataFrame(
        [[10.0, 12.0, 6.0, 8.0], [np.nan, np.nan, 4.0, 6.0]],
        index=["G1", "G2"],
        columns=["C1", "C2", "R1", "R2"],
    )
    meta = pd.DataFrame(
        {
            "sample_id": ["C1", "C2", "R1", "R2"],
            "replicate_unit_id": ["C1", "C2", "R1", "R2"],
            "group": ["case", "case", "ref", "ref"],
        }
    )
    info = _contrast_normalization(expr, meta, "group", "case", "ref", "log2_intensity")
    norm_expr = _normalize_for_contrast(expr, "log2_intensity", info)
    res = _run_panel_model(
        norm_expr, expr, meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "mean_difference", tmp_path
    ).set_index("feature_id")
    assert res.loc["G1", "model_status"] == LOW_N_STATUS
    assert res.loc["G1", "effect_metric"] == "mean_difference"
    assert res.loc["G1", "effect"] == pytest.approx(4.0)
    assert np.isnan(res.loc["G2", "effect"])
    assert res["p_value"].isna().all() and res["q_value"].isna().all() and res["z_stat"].isna().all()


@pytest.mark.slow
def test_low_n_2v2_downstream_compiler_and_disease_view(tmp_path: Path, session_reg: Registry) -> None:
    root, ds = _subset_demo_dataset(tmp_path, ["M01", "M02", "M06", "M07"])
    vdir = tmp_path / "vectors"
    run_dataset_models(ds, vdir, repo_root=root, execute_untrusted=True)

    db_path = tmp_path / "compiled.sqlite"
    summary = compile_map(vdir, db_path, repo_root=root)
    assert summary["n_observations"] > 0
    conn = sqlite3.connect(db_path)
    try:
        obs = pd.read_sql_query("SELECT * FROM observations", conn)
    finally:
        conn.close()
    _assert_descriptive_only(obs)
    assert "specificity_z" not in obs.columns
    assert obs["specificity_score"].isna().all()
    assert obs["specificity_is_placeholder"].astype(bool).all()

    view_txt = render_question_view(db_path)
    assert "[not_estimable]" in view_txt
    assert f"[{LOW_N_STATUS}]" in view_txt
    assert "UNMENTIONED_IN_SOURCE_PAPER" not in view_txt

    pq_df = pq.read_table(vdir / f"{CONTRAST_ID}.parquet").to_pandas()
    receipt = json.loads((vdir / "receipt.json").read_text(encoding="utf-8"))
    claim = {"claim_id": "C1", "direction": "decrease", "object": {"id": "ENSMUSG00000042406"}}
    link = {"contrast_id": CONTRAST_ID, "link_status": "rubric_confirmed", "link_type": "direct", "feature_id": "ENSMUSG00000042406"}
    ev = classify_recomputed_link(claim, link, pq_df, receipt["soft_flags"], n_bonferroni_tests=1, reg=session_reg)
    assert ev["agreement_label"] == "not testable"
    assert LOW_N_STATUS in ev["not_testable_reason"]
    assert ev["low_power_note"] == "low-powered (n=2 vs 2)"
    assert any("low_n" in f for f in ev["receipt_flags"])
    m1_ev = ev["models"]["m1_replicate_adjusted"]
    assert m1_ev["model_status"] == LOW_N_STATUS
    assert m1_ev["effect"] is not None
    assert m1_ev["std_error"] is None
    assert m1_ev["p_value"] is None
    assert m1_ev["q_value"] is None
    assert _format_model_entry("m1", m1_ev) == f"m1={LOW_N_STATUS}"


@pytest.mark.slow
def test_3v3_and_full_demo_remain_estimable_with_inference(tmp_path: Path) -> None:
    root, ds = _subset_demo_dataset(tmp_path / "3v3", ["M01", "M02", "M03", "M06", "M07", "M08"])
    out_3v3 = tmp_path / "out_3v3"
    receipt = run_dataset_models(ds, out_3v3, repo_root=root, execute_untrusted=True)
    assert not any("low_n" in f for f in receipt["soft_flags"]), receipt["soft_flags"]

    obs = pd.read_parquet(out_3v3 / f"{CONTRAST_ID}.parquet")
    m01 = obs[obs["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
    assert set(m01["model_status"]) == {"estimable"}
    assert m01["effect"].notna().all()
    assert m01["std_error"].notna().all()
    assert m01["p_value"].notna().all()
    assert m01["q_value"].notna().all()
    assert m01["z_stat"].notna().all()
    assert m01["hurdle_p_value"].notna().all()
    m2_3v3 = obs[obs["model_id"] == "m2_composition_adjusted"]
    assert set(m2_3v3["model_status"]) == {"insufficient_df_not_estimable"}
    assert (m2_3v3["covariates_included"] == "[]").all()
    assert any("insufficient_df" in f for f in receipt["soft_flags"])

    out_full = tmp_path / "out_full"
    full_receipt = run_dataset_models(DEMO_DS, out_full, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    assert not any("low_n" in f for f in full_receipt["soft_flags"]), full_receipt["soft_flags"]
    full_obs = pd.read_parquet(out_full / f"{CONTRAST_ID}.parquet")
    full_m01 = full_obs[full_obs["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
    assert set(full_m01["model_status"]) == {"estimable"}
    assert full_m01["p_value"].notna().all()
    assert full_m01["q_value"].notna().all()
    assert full_m01["z_stat"].notna().all()
    full_m2 = full_obs[full_obs["model_id"] == "m2_composition_adjusted"]
    panel_markers = {"ENSMUSG00000029368", "ENSMUSG00000024621", "ENSMUSG00000025902"}
    assert set(full_m2.loc[full_m2["feature_id"].isin(panel_markers), "model_status"]) == {"not_estimable_adjusted_marker"}
    non_markers = full_m2[~full_m2["feature_id"].isin(panel_markers)]
    assert set(non_markers["model_status"]) == {"estimable"}
    assert non_markers["p_value"].notna().all()
    assert non_markers["q_value"].notna().all()
    assert non_markers["z_stat"].notna().all()
