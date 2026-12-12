"""KAN-69: exact Hedges' g standardization and honest mean_difference labelling on non-count scales."""

from __future__ import annotations

import hashlib
from pathlib import Path
import shutil
import sys

import numpy as np
import pandas as pd
import pytest
from scipy import stats
import statsmodels.api as sm
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_DS = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import check_dataset_tables  # noqa: E402
from a4b.compiler import classify_claim_reproduction, classify_model_comparison  # noqa: E402
from a4b.disease_view import classify_recomputed_link  # noqa: E402
from a4b.models import (  # noqa: E402
    LOW_N_STATUS,
    _contrast_effect_metric,
    _contrast_normalization,
    _fit_all_features,
    _fit_feature_hedges_g,
    _fit_feature_ols,
    _normalize_for_contrast,
    _run_panel_model,
    _run_survival_contrast_models,
    run_dataset_models,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402
from a4b.sdk import survival_matrix  # noqa: E402

CONTRAST_ID = "SYN_69.c"
SYN_PARSE = """from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "samples.tsv")
    counts = sdk.read_tsv(input_dir, "counts.tsv")
    return samples_df, counts.set_index("feature_id")
"""


def _build_synthetic_dataset(
    tmp_path: Path,
    samples: pd.DataFrame,
    matrix: pd.DataFrame,
    *,
    declared_scale: str = "phenotype_measurements",
    contrast_extra: dict | None = None,
    manifest_extra: dict | None = None,
) -> Path:
    ds = tmp_path / "SYN_69"
    shutil.copytree(DEMO_DS, ds)
    (ds / "parse.py").write_text(SYN_PARSE, encoding="utf-8")
    shutil.rmtree(ds / "fixtures")
    (ds / "fixtures").mkdir()
    samples.to_csv(ds / "fixtures" / "samples.tsv", sep="\t", index=False)
    matrix.rename_axis("feature_id").reset_index().to_csv(ds / "fixtures" / "counts.tsv", sep="\t", index=False)

    man = yaml.safe_load((DEMO_DS / "manifest.yaml").read_text(encoding="utf-8"))
    man.update(
        {
            "dataset_id": "SYN_69",
            "declared_scale": declared_scale,
            "expected_sample_count": len(samples),
            "positive_controls": [],
        }
    )
    if manifest_extra:
        man.update(manifest_extra)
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
    for key in ("donor_pool_id", "shared_control_group_id", "dropped_covariates", "author_model_spec"):
        cdoc.pop(key, None)
    cdoc.update(
        {
            "contrast_id": CONTRAST_ID,
            "dataset_id": "SYN_69",
            "case_value": "rapamycin",
            "reference_value": "vehicle",
            "composition_marker_column": None,
        }
    )
    if contrast_extra:
        cdoc.update(contrast_extra)
    for old_cf in (ds / "contrasts").glob("*.yaml"):
        old_cf.unlink()
    (ds / "contrasts" / "c.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return ds


def test_hedges_g_exact_hand_calculation_and_se(tmp_path: Path) -> None:
    # Unequal arms (n1=4, n2=5 -> df=7) so J = 1 - 3/(4*7 - 1) = 24/27 = 8/9 is exact and non-trivial.
    case_vals = np.array([10.0, 12.0, 14.0, 16.0])
    ref_vals = np.array([4.0, 6.0, 8.0, 10.0, 12.0])
    n1, n2 = len(case_vals), len(ref_vals)
    df = n1 + n2 - 2
    ss1 = float(np.sum((case_vals - case_vals.mean()) ** 2))
    ss2 = float(np.sum((ref_vals - ref_vals.mean()) ** 2))
    s_pooled = float(np.sqrt((ss1 + ss2) / df))
    d = float(case_vals.mean() - ref_vals.mean()) / s_pooled
    j_corr = 1.0 - 3.0 / (4.0 * df - 1.0)
    expected_g = j_corr * d
    expected_se = j_corr * float(np.sqrt((n1 + n2) / (n1 * n2) + (d ** 2) / (2.0 * (n1 + n2))))
    expected_p = float(stats.ttest_ind(case_vals, ref_vals, equal_var=True).pvalue)
    expected_z = float(stats.norm.isf(expected_p / 2.0))

    sids = [f"S{i:02d}" for i in range(n1 + n2)]
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "treatment": ["rapamycin"] * n1 + ["vehicle"] * n2,
        }
    )
    matrix = pd.DataFrame(
        [
            np.r_[case_vals, ref_vals],
            -np.r_[case_vals, ref_vals],
        ],
        index=["UNRESOLVED:trait_pos", "UNRESOLVED:trait_neg"],
        columns=sids,
    )

    X = np.column_stack([np.ones(n1 + n2), np.r_[np.ones(n1), np.zeros(n2)]])
    g_single, se_single, p_single = _fit_feature_hedges_g(np.r_[case_vals, ref_vals], X)
    assert g_single == pytest.approx(expected_g, rel=1e-12, abs=1e-12)
    assert se_single == pytest.approx(expected_se, rel=1e-12, abs=1e-12)
    assert p_single == pytest.approx(expected_p, rel=1e-12, abs=1e-12)

    batch_fit = _fit_all_features(matrix, sids, X, metric_name="hedges_g")
    assert batch_fit.loc["UNRESOLVED:trait_pos", "beta"] == pytest.approx(expected_g, rel=1e-12)
    assert batch_fit.loc["UNRESOLVED:trait_pos", "se"] == pytest.approx(expected_se, rel=1e-12)
    assert batch_fit.loc["UNRESOLVED:trait_pos", "p"] == pytest.approx(expected_p, rel=1e-12)

    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        matrix,
        declared_scale="phenotype_measurements",
        contrast_extra={
            "author_model_spec": {"unit": "replicate", "effect_metric": "hedges_g"},
            "dropped_covariates": {
                "batch": "not_measured",
                "sex": "not_measured",
                "depth": "not_measured",
            },
        },
    )
    assert load_and_validate(yaml.safe_load((ds / "contrasts" / "c.yaml").read_text()), "contrast.schema.json", REPO_ROOT) == []

    vdir = tmp_path / "vectors"
    run_dataset_models(ds, vdir, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(vdir / f"{CONTRAST_ID}.parquet")
    assert "SMD_or_diff" not in set(obs["effect_metric"])

    for mid in ("m0_author", "m1_replicate_adjusted"):
        sub = obs[obs["model_id"] == mid].set_index("feature_id")
        assert set(sub["model_status"]) == {"estimable"}
        assert set(sub["effect_metric"]) == {"hedges_g"}
        row_pos = sub.loc["UNRESOLVED:trait_pos"]
        assert float(row_pos["effect"]) == pytest.approx(expected_g, rel=1e-5, abs=1e-5)
        assert float(row_pos["std_error"]) == pytest.approx(expected_se, rel=1e-5, abs=1e-5)
        assert float(row_pos["p_value"]) == pytest.approx(expected_p, rel=1e-5, abs=1e-6)
        assert float(row_pos["z_stat"]) == pytest.approx(expected_z, rel=1e-4, abs=1e-4)
        row_neg = sub.loc["UNRESOLVED:trait_neg"]
        assert float(row_neg["effect"]) == pytest.approx(-expected_g, rel=1e-5, abs=1e-5)
        assert float(row_neg["z_stat"]) == pytest.approx(-expected_z, rel=1e-4, abs=1e-4)

    # Large separation: p, q, and z_stat must match the OLS t-test rather than saturating at sqrt(2N).
    y_big = np.array([999.0, 1000.0, 1001.0, -1.0, 0.0, 1.0])
    X_big = np.column_stack([np.ones(6), np.r_[np.ones(3), np.zeros(3)]])
    p_ols_big = float(stats.ttest_ind(y_big[:3], y_big[3:], equal_var=True).pvalue)
    _, _, p_row_big = _fit_feature_hedges_g(y_big, X_big)
    df_big = pd.DataFrame([y_big], index=["f"], columns=[f"s{i}" for i in range(6)])
    p_batch_big = float(_fit_all_features(df_big, list(df_big.columns), X_big, metric_name="hedges_g").loc["f", "p"])
    assert p_row_big == pytest.approx(p_ols_big, rel=1e-12, abs=1e-12)
    assert p_batch_big == pytest.approx(p_ols_big, rel=1e-12, abs=1e-12)
    assert p_row_big < 1e-6


@pytest.mark.parametrize("declared_scale", ["phenotype_measurements", "summary_statistics"])
def test_non_count_default_emits_mean_difference_with_and_without_covariates(
    tmp_path: Path, declared_scale: str
) -> None:
    # Mirrors percentage-point phenotype data (e.g. body weight change) with sex & batch covariates.
    sids = [f"S{i:02d}" for i in range(12)]
    treatment = ["rapamycin"] * 6 + ["vehicle"] * 6
    sex = ["female", "male"] * 6
    batch = [1, 1, 2, 2, 1, 2, 1, 1, 2, 2, 1, 2]
    is_case = np.array([1.0 if t == "rapamycin" else 0.0 for t in treatment])
    is_male = np.array([1.0 if s == "male" else 0.0 for s in sex])
    is_b2 = np.array([1.0 if b == 2 else 0.0 for b in batch])
    noise = np.array([-0.8, 0.5, 0.3, -0.4, 0.6, -0.2, 0.4, -0.5, 0.2, -0.3, 0.7, -0.5])
    y_bw = -24.5 * is_case + 3.0 * is_male - 1.5 * is_b2 + noise

    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "treatment": treatment,
            "sex": sex,
            "batch": batch,
        }
    )
    matrix = pd.DataFrame([y_bw], index=["UNRESOLVED:body_weight_pct"], columns=sids)
    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        matrix,
        declared_scale=declared_scale,
        manifest_extra={"sex_evidence": "paper_text"},
        contrast_extra={"dropped_covariates": {"depth": "not_measured"}},
    )
    vdir = tmp_path / "vectors"
    run_dataset_models(ds, vdir, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(vdir / f"{CONTRAST_ID}.parquet")
    assert set(obs["effect_metric"]) == {"mean_difference"}
    assert "SMD_or_diff" not in set(obs["effect_metric"])

    m0 = obs[obs["model_id"] == "m0_author"].iloc[0]
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"].iloc[0]

    ols_m0 = sm.OLS(y_bw, np.column_stack([np.ones(12), is_case])).fit()
    ols_m1 = sm.OLS(y_bw, np.column_stack([np.ones(12), is_case, is_b2, is_male])).fit()

    assert float(m0["effect"]) == pytest.approx(float(y_bw[:6].mean() - y_bw[6:].mean()), rel=1e-5, abs=1e-5)
    assert float(m0["std_error"]) == pytest.approx(float(ols_m0.bse[1]), rel=1e-5, abs=1e-5)
    assert float(m0["p_value"]) == pytest.approx(float(ols_m0.pvalues[1]), rel=1e-5, abs=1e-6)

    assert float(m1["effect"]) == pytest.approx(float(ols_m1.params[1]), rel=1e-5, abs=1e-5)
    assert float(m1["std_error"]) == pytest.approx(float(ols_m1.bse[1]), rel=1e-5, abs=1e-5)
    assert float(m1["p_value"]) == pytest.approx(float(ols_m1.pvalues[1]), rel=1e-5, abs=1e-6)


def test_hedges_g_with_covariates_and_signatures(tmp_path: Path) -> None:
    rng = np.random.default_rng(69)
    sids = [f"S{i:02d}" for i in range(12)]
    treatment = ["rapamycin"] * 6 + ["vehicle"] * 6
    sex = ["female", "male"] * 6
    batch = [1, 1, 2, 2, 1, 2, 1, 1, 2, 2, 1, 2]
    is_case = np.array([1.0 if t == "rapamycin" else 0.0 for t in treatment])
    is_male = np.array([1.0 if s == "male" else 0.0 for s in sex])
    is_b2 = np.array([1.0 if b == 2 else 0.0 for b in batch])

    # Include ATF4 signature members so _score_signatures_replicate_level executes as well.
    sig_genes = ["ENSMUSG00000029752", "ENSMUSG00000038508", "ENSMUSG00000030827", "ENSMUSG00000040010"]
    rows = [
        -2.5 * is_case + 1.2 * is_male - 0.6 * is_b2 + rng.normal(0.0, 0.7, 12) + 10.0
        for _ in sig_genes
    ]
    matrix = pd.DataFrame(rows, index=sig_genes, columns=sids)
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "treatment": treatment,
            "sex": sex,
            "batch": batch,
        }
    )
    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        matrix,
        declared_scale="phenotype_measurements",
        manifest_extra={"sex_evidence": "paper_text"},
        contrast_extra={
            "author_model_spec": {"unit": "replicate", "effect_metric": "hedges_g"},
            "dropped_covariates": {"depth": "not_measured"},
        },
    )
    vdir = tmp_path / "vectors"
    run_dataset_models(ds, vdir, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(vdir / f"{CONTRAST_ID}.parquet")
    assert set(obs["effect_metric"]) == {"hedges_g"}

    m1_mol = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    X_m1 = np.column_stack([np.ones(12), is_case, is_b2, is_male])
    for fid in sig_genes:
        g_exp, se_exp, p_exp = _fit_feature_hedges_g(matrix.loc[fid].to_numpy(dtype=float), X_m1)
        p_ols = float(sm.OLS(matrix.loc[fid].to_numpy(dtype=float), X_m1).fit().pvalues[1])
        assert p_exp == pytest.approx(p_ols, rel=1e-12, abs=1e-12)
        assert float(m1_mol.loc[fid, "effect"]) == pytest.approx(g_exp, rel=1e-5, abs=1e-5)
        assert float(m1_mol.loc[fid, "std_error"]) == pytest.approx(se_exp, rel=1e-5, abs=1e-5)
        assert float(m1_mol.loc[fid, "p_value"]) == pytest.approx(p_exp, rel=1e-5, abs=1e-6)

    # Consistent unadjusted pooled SD across m0 and m1 preserves covariate attenuation detection.
    grp = np.r_[np.ones(6), np.zeros(6)]
    cov_b = np.array([1, 1, 1, 1, 0, 0, 1, 1, 0, 0, 0, 0], dtype=float)
    noise = np.array([0.1, -0.1, 0.05, -0.05, 0.1, -0.1, 0.08, -0.08, 0.03, -0.03, 0.06, -0.06])
    y_att = grp + 3.0 * cov_b + noise
    X0_att = np.column_stack([np.ones(12), grp])
    X1_att = np.column_stack([np.ones(12), grp, cov_b])
    cmp_md = classify_model_comparison(*_fit_feature_ols(y_att, X0_att)[:2], *_fit_feature_ols(y_att, X1_att)[:2])
    g0_att, s0_att, _ = _fit_feature_hedges_g(y_att, X0_att)
    g1_att, s1_att, _ = _fit_feature_hedges_g(y_att, X1_att)
    cmp_hg = classify_model_comparison(g0_att, s0_att, g1_att, s1_att)
    assert cmp_md != "holds" and cmp_hg != "holds"
    assert g1_att < g0_att

    # Signature rows must also compute Hedges' g rather than unstandardized OLS.
    m1_sig = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_id"] == "SIG:ATF4_TARGETS_V1")].iloc[0]
    assert m1_sig["effect_metric"] == "hedges_g"
    sig_yaml = yaml.safe_load((REPO_ROOT / "signatures" / "atf4_amino_acid_stress.yaml").read_text(encoding="utf-8"))
    weights = np.array([float(m["weight"]) for m in sig_yaml["members"] if m["feature_id"] in matrix.index])
    present_ids = [m["feature_id"] for m in sig_yaml["members"] if m["feature_id"] in matrix.index]
    composite = np.sum(matrix.loc[present_ids].to_numpy(dtype=float) * weights[:, None], axis=0) / np.sum(np.abs(weights))
    g_sig, se_sig, p_sig = _fit_feature_hedges_g(composite, X_m1)
    assert float(m1_sig["effect"]) == pytest.approx(g_sig, rel=1e-5, abs=1e-5)
    assert float(m1_sig["std_error"]) == pytest.approx(se_sig, rel=1e-5, abs=1e-5)
    assert float(m1_sig["p_value"]) == pytest.approx(p_sig, rel=1e-5, abs=1e-6)


def test_hedges_g_and_mean_difference_edge_cases(tmp_path: Path) -> None:
    sids = ["C1", "C2", "C3", "R1", "R2", "R3"]
    meta = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "group": ["case", "case", "case", "ref", "ref", "ref"],
        }
    )
    expr = pd.DataFrame(
        [
            [5.0, 5.0, 5.0, 5.0, 5.0, 5.0],          # constant everywhere
            [10.0, 10.0, 10.0, 5.0, 5.0, 5.0],      # zero pooled SD with non-zero difference (batch path)
            [10.0, 10.0, np.nan, 5.0, 5.0, 5.0],    # zero pooled SD with non-zero difference (row path)
            [10.0, 12.0, np.nan, 4.0, 6.0, 8.0],    # missing value in one arm (n1=2, n2=3 -> df=3)
            [10.0, np.nan, np.nan, 4.0, np.nan, 6.0],  # df=1 -> insufficient for Hedges' g
            [np.nan, np.nan, np.nan, 4.0, 6.0, 8.0],   # single arm only
        ],
        index=["const_all", "zero_sd_diff", "zero_sd_diff_row", "one_missing", "too_few_df", "one_arm_only"],
        columns=sids,
    )
    info = _contrast_normalization(expr, meta, "group", "case", "ref", "phenotype_measurements")
    norm_expr = _normalize_for_contrast(expr, "phenotype_measurements", info)

    res = _run_panel_model(
        norm_expr, expr, meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "hedges_g", tmp_path
    ).set_index("feature_id")
    assert set(res["effect_metric"]) == {"hedges_g"}

    # Constant everywhere: 0.0 effect, NaN SE, p=1.0, z=0.0
    assert float(res.loc["const_all", "effect"]) == 0.0
    assert np.isnan(res.loc["const_all", "std_error"])
    assert float(res.loc["const_all", "p_value"]) == 1.0
    assert float(res.loc["const_all", "z_stat"]) == 0.0

    # Zero pooled SD with differing means: NaN and non-estimable status on both batch and row paths
    X_zero = np.column_stack([np.ones(6), np.r_[np.ones(3), np.zeros(3)]])
    assert all(np.isnan(v) for v in _fit_feature_hedges_g(np.array([10.0, 10.0, 10.0, 5.0, 5.0, 5.0]), X_zero))
    for zero_fid in ("zero_sd_diff", "zero_sd_diff_row"):
        assert res.loc[zero_fid, "model_status"] == "not_estimable_zero_variance"
        for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
            assert np.isnan(res.loc[zero_fid, col])

    # Missing value in case arm: matches exact hand calculation on n1=2, n2=3 (df=3)
    c_ok = np.array([10.0, 12.0])
    r_ok = np.array([4.0, 6.0, 8.0])
    sp = np.sqrt((np.sum((c_ok - 11.0) ** 2) + np.sum((r_ok - 6.0) ** 2)) / 3.0)
    d_ok = (11.0 - 6.0) / sp
    j_ok = 1.0 - 3.0 / (4.0 * 3.0 - 1.0)
    g_ok = j_ok * d_ok
    se_ok = j_ok * np.sqrt((2 + 3) / (2 * 3) + d_ok ** 2 / (2 * 5))
    p_ok = float(stats.ttest_ind(c_ok, r_ok, equal_var=True).pvalue)
    assert float(res.loc["one_missing", "effect"]) == pytest.approx(g_ok, rel=1e-5)
    assert float(res.loc["one_missing", "std_error"]) == pytest.approx(se_ok, rel=1e-5)
    assert float(res.loc["one_missing", "p_value"]) == pytest.approx(p_ok, rel=1e-5)

    for bad_fid in ("too_few_df", "one_arm_only"):
        assert res.loc[bad_fid, "model_status"] != "estimable"
        assert np.isnan(res.loc[bad_fid, "effect"])
        assert np.isnan(res.loc[bad_fid, "p_value"])

    # Low-n descriptive fallback emits mean_difference (matching _descriptive_diff), never hedges_g
    low_sids = ["C1", "C2", "R1", "R2"]
    low_meta = pd.DataFrame(
        {"sample_id": low_sids, "replicate_unit_id": low_sids, "group": ["case", "case", "ref", "ref"]}
    )
    low_expr = pd.DataFrame([[10.0, 14.0, 4.0, 8.0]], index=["G1"], columns=low_sids)
    low_info = _contrast_normalization(low_expr, low_meta, "group", "case", "ref", "phenotype_measurements")
    low_norm = _normalize_for_contrast(low_expr, "phenotype_measurements", low_info)
    low_res = _run_panel_model(
        low_norm, low_expr, low_meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "hedges_g", tmp_path
    ).set_index("feature_id")
    assert low_res.loc["G1", "model_status"] == LOW_N_STATUS
    assert low_res.loc["G1", "effect_metric"] == "mean_difference"
    assert float(low_res.loc["G1", "effect"]) == pytest.approx(6.0)
    assert np.isnan(low_res.loc["G1", "std_error"]) and np.isnan(low_res.loc["G1", "p_value"])

    # Collinear covariate -> not_estimable with NaN values
    col_meta = meta.copy()
    col_meta["cov"] = [1.0, 1.0, 1.0, 0.0, 0.0, 0.0]
    col_res = _run_panel_model(
        norm_expr, expr, col_meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", ["cov"], "hedges_g", tmp_path
    )
    assert set(col_res["model_status"]) == {"collinear_not_estimable"}
    assert col_res["effect"].isna().all()
    assert col_res["p_value"].isna().all()

    # Reject legacy ambiguous label and incompatible scale/metric combinations
    with pytest.raises(ValueError, match="Unsupported effect_metric"):
        _run_panel_model(
            norm_expr, expr, meta, "sim", "m1_replicate_adjusted", "group", "case", "ref", [], "SMD_or_diff", tmp_path
        )

    bad_ds = _build_synthetic_dataset(
        tmp_path / "bad_scale",
        meta,
        pd.DataFrame([[10, 12, 14, 4, 6, 8]], index=["ENSMUSG00000042406"], columns=sids),
        declared_scale="log2_intensity",
        contrast_extra={
            "group_column": "group",
            "case_value": "case",
            "reference_value": "ref",
            "author_model_spec": {"unit": "replicate", "effect_metric": "hedges_g"},
            "dropped_covariates": {"batch": "not_measured", "sex": "not_measured", "depth": "not_measured"},
        },
    )
    with pytest.raises(ValueError, match="incompatible"):
        run_dataset_models(bad_ds, tmp_path / "bad_out", repo_root=REPO_ROOT, execute_untrusted=True)

    for bad_metric in ("log2FC", "SMD_or_diff", "log_HR"):
        with pytest.raises(ValueError, match="unsupported author_model_spec.effect_metric"):
            _contrast_effect_metric("phenotype_measurements", {"contrast_id": "c", "author_model_spec": {"effect_metric": bad_metric}})


def test_constant_and_zero_variance_batch_vs_row_parity(tmp_path: Path) -> None:
    sids = ["C1", "C2", "C3", "C4", "R1", "R2", "R3", "R4"]
    meta_complete = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "group": ["case"] * 4 + ["ref"] * 4,
            "batch": [1, 2, 1, 2, 1, 2, 1, 2],
        }
    )
    meta_nan_cov = meta_complete.copy()
    meta_nan_cov["batch"] = [1.0, 2.0, 1.0, np.nan, 1.0, 2.0, 1.0, 2.0]

    # Constant everywhere, zero within-group SD with differing means, and covariate-only (zero residual SD, zero group effect)
    expr = pd.DataFrame(
        [
            [5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0, 5.0],
            [10.0, 10.0, 10.0, 10.0, 5.0, 5.0, 5.0, 5.0],
            [1.0, 2.0, 1.0, 2.0, 1.0, 2.0, 1.0, 2.0],
            [11.0, 12.0, 10.5, 13.0, 4.0, 6.0, 5.5, 7.0],
        ],
        index=["const_all", "zero_sd_diff", "cov_only_zero_resid", "normal"],
        columns=sids,
    )
    info = _contrast_normalization(expr, meta_complete, "group", "case", "ref", "phenotype_measurements")
    norm_expr = _normalize_for_contrast(expr, "phenotype_measurements", info)

    # Row-path fixture drops C4 in covariates (or via NaN in C4) while preserving identical finite subset
    expr_row = expr.copy()
    expr_row.loc[:, "C4"] = np.nan
    norm_row = _normalize_for_contrast(expr_row, "phenotype_measurements", info)

    for metric in ("hedges_g", "mean_difference"):
        for covs in ([], ["batch"]):
            res_batch = _run_panel_model(
                norm_expr.drop(columns=["C4"]),
                expr.drop(columns=["C4"]),
                meta_complete[meta_complete["sample_id"] != "C4"].reset_index(drop=True),
                "sim",
                "m1_replicate_adjusted",
                "group",
                "case",
                "ref",
                covs,
                metric,
                tmp_path,
            ).set_index("feature_id")
            res_row = _run_panel_model(
                norm_row,
                expr_row,
                meta_complete if not covs else meta_nan_cov,
                "sim",
                "m1_replicate_adjusted",
                "group",
                "case",
                "ref",
                covs,
                metric,
                tmp_path,
            ).set_index("feature_id")

            for fid in ("const_all", "zero_sd_diff", "cov_only_zero_resid"):
                assert res_batch.loc[fid, "effect_metric"] == res_row.loc[fid, "effect_metric"] == metric
                assert res_batch.loc[fid, "model_status"] == res_row.loc[fid, "model_status"]
                for col in ("effect", "std_error", "p_value", "q_value"):
                    b_val = float(res_batch.loc[fid, col])
                    r_val = float(res_row.loc[fid, col])
                    if np.isnan(b_val):
                        assert np.isnan(r_val), f"{metric} {covs} {fid} {col}: batch=NaN vs row={r_val}"
                    else:
                        assert r_val == pytest.approx(b_val, rel=1e-6, abs=1e-6)

            assert res_batch.loc["const_all", "model_status"] == "estimable"
            assert float(res_batch.loc["const_all", "effect"]) == 0.0
            assert float(res_batch.loc["const_all", "p_value"]) == 1.0
            assert float(res_batch.loc["const_all", "q_value"]) == pytest.approx(1.0)
            if metric == "hedges_g":
                assert res_batch.loc["zero_sd_diff", "model_status"] == "not_estimable_zero_variance"
                assert np.isnan(res_batch.loc["zero_sd_diff", "effect"])
                assert np.isnan(res_batch.loc["zero_sd_diff", "p_value"])
                assert np.isnan(res_batch.loc["zero_sd_diff", "q_value"])

    # Direct fitter parity check on constant & zero-residual-variance rows with covariates
    X3 = np.column_stack([np.ones(6), [1, 1, 1, 0, 0, 0], [0, 1, 0, 1, 0, 1]])
    y_df = pd.DataFrame(
        [[5.0] * 6, [10.0, 10.0, 10.0, 5.0, 5.0, 5.0], [1.0, 2.0, 1.0, 2.0, 1.0, 2.0]],
        index=["const", "zero_sd", "cov_only"],
        columns=[f"s{i}" for i in range(6)],
    )
    for metric in ("hedges_g", "mean_difference"):
        batch_df = _fit_all_features(y_df, list(y_df.columns), X3, metric_name=metric)
        row_fn = _fit_feature_hedges_g if metric == "hedges_g" else _fit_feature_ols
        for fid in y_df.index:
            r_vals = row_fn(y_df.loc[fid].to_numpy(dtype=float), X3)
            b_vals = tuple(batch_df.loc[fid, ["beta", "se", "p"]].to_numpy(dtype=float))
            for bv, rv in zip(b_vals, r_vals):
                if np.isnan(bv):
                    assert np.isnan(rv)
                else:
                    assert rv == pytest.approx(bv, rel=1e-12, abs=1e-12)


def test_survival_contrast_refuses_effect_metric_and_schema_rejects_log_hr(session_reg: Registry) -> None:
    base_contrast = {
        "schema_version": "0.1",
        "contrast_id": "SYN_SURV.c1",
        "dataset_id": "SYN_SURV",
        "question_title": "Survival?",
        "variable": {"kind": "drug"},
        "variable_type": "survival",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090"},
    }
    # Schema rejects log_HR in author_model_spec.effect_metric for both survival and non-survival contrasts.
    assert load_and_validate({**base_contrast, "author_model_spec": {"effect_metric": "log_HR"}}, "contrast.schema.json", REPO_ROOT) != []
    non_surv = {**base_contrast, "variable_type": "two_group", "author_model_spec": {"effect_metric": "log_HR"}}
    assert load_and_validate(non_surv, "contrast.schema.json", REPO_ROOT) != []

    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "SYN_SURV",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0002186",
        "declared_scale": "time_to_event",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": 6,
        "sources": [{"url": None, "local_name": "a.tsv", "sha256": "0" * 64, "bytes": 1}],
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    samples = pd.DataFrame(
        {
            "sample_id": ["S1", "S2", "S3", "S4", "S5", "S6"],
            "replicate_unit_id": ["S1", "S2", "S3", "S4", "S5", "S6"],
            "treatment": ["treated", "treated", "treated", "control", "control", "control"],
            "time": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
            "event": [1, 1, 0, 1, 0, 0],
        }
    )
    matrix = survival_matrix(samples)

    for disallowed in ("hedges_g", "mean_difference", "log2FC"):
        bad_surv = {**base_contrast, "author_model_spec": {"unit": "replicate", "effect_metric": disallowed}}
        res, _ = check_dataset_tables(manifest, [bad_surv], samples, matrix, session_reg)
        assert not res.passed
        assert any("effect_metric" in err and "survival" in err for err in res.hard_errors)

        ok_res, _ = check_dataset_tables(manifest, [base_contrast], samples, matrix, session_reg)
        assert ok_res.passed
        with pytest.raises(ValueError, match="not allowed for survival contrasts"):
            _run_survival_contrast_models(bad_surv, samples, matrix, ok_res)


def test_compiler_and_disease_view_support_hedges_g_and_mean_difference(session_reg: Registry) -> None:
    exact_kw = dict(
        model_status="estimable",
        measured=True,
        link_status="rubric_confirmed",
        link_type="same_experiment",
        modality_match="same",
        context_match="exact",
    )

    # compiler: hedges_g matches hedges_g, rejects raw diff / Cohen's d / smd / log2FC
    r_hg = classify_claim_reproduction("increase", None, {"hedges_g": 0.80}, 0.82, 0.30, effect_metric="hedges_g", **exact_kw)
    assert r_hg["reproduction_status"] == "reproduced_exact"
    assert r_hg["compared_quantity"] == "effect"
    for wrong_stats in ({"cohens_d": 0.80}, {"smd": 0.80}, {"mean_diff": 0.80}, {"log2_fold_change": 0.80}):
        r_bad = classify_claim_reproduction("increase", None, wrong_stats, 0.80, 0.30, effect_metric="hedges_g", **exact_kw)
        assert r_bad["reproduction_status"] == "not_computable"

    # compiler: mean_difference matches mean_diff / mean_difference, rejects hedges_g / log2FC
    r_md = classify_claim_reproduction(
        "decrease", None, {"mean_difference": -24.5}, -24.0, 1.26, effect_metric="mean_difference", **exact_kw
    )
    assert r_md["reproduction_status"] == "reproduced_exact"
    for wrong_stats in ({"hedges_g": -1.5}, {"log2_fold_change": -1.5}):
        r_bad = classify_claim_reproduction(
            "decrease", None, wrong_stats, -1.5, 0.2, effect_metric="mean_difference", **exact_kw
        )
        assert r_bad["reproduction_status"] == "not_computable"

    # compiler: unpaired t_value on hedges_g row must not treat g / SE(g) as OLS t
    y1_t = np.array([9.0, 10.0, 11.0])
    y2_t = np.array([0.0, 1.0, 2.0])
    t_true = float(stats.ttest_ind(y1_t, y2_t).statistic)
    X_t = np.column_stack([np.ones(6), np.r_[np.ones(3), np.zeros(3)]])
    g_t, se_g_t, _ = _fit_feature_hedges_g(np.r_[y1_t, y2_t], X_t)
    b_t, se_ols_t, _ = _fit_feature_ols(np.r_[y1_t, y2_t], X_t)
    r_hg_t = classify_claim_reproduction("increase", None, {"test": "unpaired t-test", "t_value": t_true}, g_t, se_g_t, effect_metric="hedges_g", **exact_kw)
    assert r_hg_t["reproduction_status"] == "not_computable"
    assert r_hg_t["observed_value"] is None
    r_md_t = classify_claim_reproduction("increase", None, {"test": "unpaired t-test", "t_value": t_true}, b_t, se_ols_t, effect_metric="mean_difference", **exact_kw)
    assert r_md_t["reproduction_status"] == "reproduced_exact"

    # disease_view: both hedges_g and mean_difference are testable when estimable; not_testable remains not testable
    resolved_fid = "ENSMUSG00000029752"

    def _dv_df(metric: str, status: str = "estimable") -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "contrast_id": "SYN.c",
                    "model_id": mid,
                    "model_status": status,
                    "feature_id": resolved_fid,
                    "feature_type": "molecular_or_trait",
                    "effect": -1.5,
                    "effect_metric": metric,
                    "std_error": 0.3 if status == "estimable" else np.nan,
                    "p_value": 0.001 if status == "estimable" else np.nan,
                    "q_value": 0.002 if status == "estimable" else np.nan,
                    "n_units_case": 5,
                    "n_units_ref": 5,
                    "measured": True,
                    "normalization_method": "declared_scale_unchanged",
                    "normalization_flag": "not_compared",
                }
                for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted")
            ]
        )

    claim = {"claim_id": "c1", "direction": "decrease", "object": {"id": resolved_fid}}
    link = {"contrast_id": "SYN.c", "link_status": "rubric_confirmed", "link_type": "same_experiment", "feature_id": resolved_fid}

    for metric in ("hedges_g", "mean_difference"):
        ev = classify_recomputed_link(claim, link, _dv_df(metric), [], 1, session_reg)
        assert ev["agreement_label"] == "agrees"
        assert ev["effect_metric"] == metric

    ev_nt = classify_recomputed_link(claim, link, _dv_df("not_testable"), [], 1, session_reg)
    assert ev_nt["agreement_label"] == "not testable"
    assert "not testable" in ev_nt["not_testable_reason"]


@pytest.mark.slow
def test_log2fc_scales_unchanged(tmp_path: Path) -> None:
    out_dir = tmp_path / "demo_out"
    run_dataset_models(DEMO_DS, out_dir, repo_root=REPO_ROOT / "examples", execute_untrusted=True)
    obs = pd.read_parquet(out_dir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")
    assert set(obs["effect_metric"]) == {"log2FC"}
