"""KAN-133: PyDESeq2 median-of-ratios size factors, scipy Benjamini-Hochberg FDR, OLS accuracy, and invariances."""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path
import shutil

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from pydeseq2 import __version__ as PYDESEQ2_VERSION
from pydeseq2.preprocessing import deseq2_norm
import pytest
from scipy import stats
import statsmodels.api as sm
from statsmodels.stats.multitest import multipletests
import yaml

from a4b.models import (
    MOR_MIN_FEATURES,
    _bh,
    _build_design_matrix,
    _contrast_normalization,
    _fit_all_features,
    _fit_feature_ols,
    _normalize_counts,
    _normalize_for_contrast,
    _run_panel_model,
    _size_factors,
    run_dataset_models,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = REPO_ROOT / "examples"
DEMO_DS = EXAMPLES_ROOT / "datasets" / "GSE_DEMO_01"
GOLDEN_DEMO = REPO_ROOT / "tests" / "data" / "demo_reference" / "GSE_DEMO_01.rapa_vs_veh_liver.parquet"


def _baseline_size_factors(counts: pd.DataFrame, method: str) -> pd.Series:
    if method == "median_of_ratios":
        log_counts = np.log(counts.loc[(counts > 0).all(axis=1)])
        return np.exp(log_counts.subtract(log_counts.mean(axis=1), axis=0).median(axis=0))
    lib_sizes = counts.sum(axis=0)
    return lib_sizes / np.exp(np.log(lib_sizes).mean())


def _simulate_nb_counts(
    seed: int,
    lfc: np.ndarray,
    *,
    base: np.ndarray | None = None,
    n_per_group: int = 5,
    extra_arm_scale: float | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    n_genes = len(lfc)
    if base is None:
        base = np.exp(rng.normal(np.log(150.0), 1.5, n_genes))
    n_main = 2 * n_per_group
    depth_main = np.exp(rng.normal(0.0, 0.3, n_main))
    is_case = np.r_[np.ones(n_per_group), np.zeros(n_per_group)]
    mu = base[:, None] * depth_main[None, :] * 2.0 ** (lfc[:, None] * is_case[None, :])
    size = np.broadcast_to((1.0 / (0.05 + 1.0 / base))[:, None], mu.shape)
    mat = rng.negative_binomial(size, size / (size + mu)).astype(float)
    sample_ids = [f"S{i:02d}" for i in range(n_main)]
    groups = ["case"] * n_per_group + ["ref"] * n_per_group
    if extra_arm_scale is not None:
        extra_depth = np.full(3, extra_arm_scale)
        mu_extra = base[:, None] * extra_depth[None, :]
        size_extra = np.broadcast_to((1.0 / (0.05 + 1.0 / base))[:, None], mu_extra.shape)
        mat_extra = rng.negative_binomial(size_extra, size_extra / (size_extra + mu_extra)).astype(float)
        mat_extra[:, -1] = 0.0
        mat = np.column_stack([mat, mat_extra])
        sample_ids.extend(["T00", "T01", "T02"])
        groups.extend(["third"] * 3)
    meta = pd.DataFrame({"sample_id": sample_ids, "replicate_unit_id": sample_ids, "group": groups})
    counts = pd.DataFrame(mat, index=[f"G{i:05d}" for i in range(n_genes)], columns=sample_ids)
    return counts, meta


def _fit_sim_contrast(counts: pd.DataFrame, meta: pd.DataFrame, tmp_path: Path, case_val: str = "case", ref_val: str = "ref") -> pd.DataFrame:
    info = _contrast_normalization(counts, meta, "group", case_val, ref_val, "raw_counts")
    s_ids = list(meta.loc[meta["group"].isin([case_val, ref_val]), "sample_id"])
    expr = _normalize_for_contrast(counts[s_ids], "raw_counts", info)
    res = _run_panel_model(expr, counts, meta, "sim", "m1_replicate_adjusted", "group", case_val, ref_val, [], "log2FC", tmp_path)
    return res.set_index("feature_id")


def test_pydeseq2_version_and_no_homemade_norm_or_bh() -> None:
    parts = tuple(int(p) for p in PYDESEQ2_VERSION.split(".")[:3])
    assert (0, 7, 0) <= parts < (0, 8, 0)

    src_text = (REPO_ROOT / "src" / "a4b" / "models.py").read_text(encoding="utf-8")
    assert "multipletests" not in src_text
    assert "deseq2_norm" in src_text
    assert "false_discovery_control" in src_text

    tree = ast.parse(src_text)
    size_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_size_factors")
    bh_fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_bh")
    size_calls = {ast.unparse(node.func) for node in ast.walk(size_fn) if isinstance(node, ast.Call)}
    bh_calls = {ast.unparse(node.func) for node in ast.walk(bh_fn) if isinstance(node, ast.Call)}
    assert "deseq2_norm" in size_calls
    assert "stats.gmean" in size_calls
    assert "stats.false_discovery_control" in bh_calls


def test_deseq2_norm_orientation_threshold_and_normalized_counts_rule(tmp_path: Path) -> None:
    rng = np.random.default_rng(17)
    n_genes = 1200
    base = np.exp(rng.normal(np.log(200.0), 0.9, n_genes)) + 10.0
    depths = np.array([0.4, 0.8, 1.0, 1.5, 2.2, 0.5, 1.1, 1.8, 2.5, 0.9])
    mu = base[:, None] * depths[None, :]
    counts_mat = rng.poisson(mu).astype(float)
    counts_mat[:50, 0] = 0.0  # Include rows with zeros in some samples
    s_ids = [f"S{i:02d}" for i in range(len(depths))]
    counts = pd.DataFrame(counts_mat, index=[f"G{i:04d}" for i in range(n_genes)], columns=s_ids)

    got_sf = _size_factors(counts, "median_of_ratios")
    _, direct_sf = deseq2_norm(counts.T)
    base_sf = _baseline_size_factors(counts, "median_of_ratios")
    assert np.max(np.abs(got_sf.to_numpy() - direct_sf)) == 0.0
    assert np.max(np.abs(got_sf.to_numpy() - base_sf.to_numpy())) < 1e-14
    # Confirm transpose matters: passing untransposed counts gives gene-length factors, not sample-length
    assert deseq2_norm(counts)[1].shape == (n_genes,)

    # Below 1,000 shared non-zero features, deliberate fallback to library_size (not DESeq2 poscounts)
    sparse_counts = counts.iloc[:MOR_MIN_FEATURES - 1].copy()
    meta = pd.DataFrame({"sample_id": s_ids, "replicate_unit_id": s_ids, "group": ["case"] * 5 + ["ref"] * 5})
    info = _contrast_normalization(sparse_counts, meta, "group", "case", "ref", "raw_counts")
    assert info["normalization_method"] == "library_size"

    # KAN-141: declared_scale == normalized_counts never routes into deseq2_norm
    nc_info = _contrast_normalization(counts + 0.25, meta, "group", "case", "ref", "normalized_counts")
    assert nc_info["normalization_method"] == "log2p1_declared_normalized_counts"
    nc_expr = _normalize_for_contrast(counts + 0.25, "normalized_counts", nc_info)
    pd.testing.assert_frame_equal(nc_expr, np.log2(counts + 1.25), check_exact=True)


def test_median_of_ratios_drops_rows_with_any_nan() -> None:
    rng = np.random.default_rng(19)
    n_genes = 20
    depths = np.array([0.5, 0.9, 1.2, 1.7, 0.8, 1.4])
    base = np.exp(rng.normal(np.log(200.0), 0.7, n_genes)) + 20.0
    counts_mat = rng.poisson(base[:, None] * depths[None, :]).astype(float) + 5.0
    s_ids = [f"S{i:02d}" for i in range(len(depths))]
    counts = pd.DataFrame(counts_mat, index=[f"G{i:02d}" for i in range(n_genes)], columns=s_ids)

    counts_with_nan = counts.copy()
    counts_with_nan.iloc[0, 0] = np.nan  # single NaN cell in an otherwise positive row
    counts_with_nan.iloc[1, :] = np.nan  # all-NaN row

    sf_nan = _size_factors(counts_with_nan, "median_of_ratios")
    sf_clean = _size_factors(counts_with_nan.dropna(), "median_of_ratios")
    assert np.isfinite(sf_nan).all() and (sf_nan > 0).all()
    pd.testing.assert_series_equal(sf_nan, sf_clean, check_exact=True)


def test_bh_matches_statsmodels_and_handles_nonfinite() -> None:
    rng = np.random.default_rng(42)
    p_vals = pd.Series(rng.uniform(0.0, 1.0, 250), index=[f"f{i}" for i in range(250)])
    p_vals.iloc[[0, 17, 100, 249]] = [np.nan, np.inf, 0.0, 1.0]
    got = _bh(p_vals)
    ok = np.isfinite(p_vals.to_numpy(dtype=float))
    expected = multipletests(p_vals.to_numpy(dtype=float)[ok], method="fdr_bh")[1]
    assert np.max(np.abs(got.to_numpy()[ok] - expected)) < 1e-15
    assert got.iloc[[0, 17]].isna().all()
    assert _bh(pd.Series([np.nan, np.nan])).isna().all()


def test_vectorized_ols_matches_statsmodels_across_designs_and_bad_scaling() -> None:
    rng = np.random.default_rng(123)
    n = 16
    s_ids = [f"S{i:02d}" for i in range(n)]
    is_case = np.r_[np.ones(8), np.zeros(8)]
    batch = np.array([0.0, 1.0, 0.0, 1.0] * 4)
    z = rng.normal(0.0, 1.0, n)
    w = rng.normal(0.0, 1.0, n)

    designs = {
        "two_arm": np.column_stack([np.ones(n), is_case]),
        "batch_plus_z": np.column_stack([np.ones(n), is_case, batch, z]),
        "bad_scale_1e6_and_1e_6": np.column_stack([np.ones(n), is_case, 1e6 * z, 1e-6 * w]),
        "large_offset_1e7": np.column_stack([np.ones(n), is_case, 1e7 + np.arange(float(n))]),
    }

    max_diff = 0.0
    for name, X in designs.items():
        Y = rng.normal(4.0, 0.8, (60, n)) + 0.9 * is_case[None, :]
        # Include missing values on two features and a constant row to exercise fallbacks
        Y[5, 2] = np.nan
        Y[9, [1, 7]] = np.nan
        Y[12, :] = 3.5
        expr_df = pd.DataFrame(Y, index=[f"F{i:03d}" for i in range(60)], columns=s_ids)
        got = _fit_all_features(expr_df, s_ids, X).to_numpy(dtype=float)

        ref = np.full_like(got, np.nan)
        for i in range(Y.shape[0]):
            mask = np.isfinite(Y[i]) & np.all(np.isfinite(X), axis=1)
            ym, Xm = Y[i, mask], X[mask]
            if np.std(ym) < 1e-12:
                ref[i] = [0.0, np.nan, 1.0]
            else:
                r = sm.OLS(ym, Xm).fit()
                ref[i] = [r.params[1], r.bse[1], r.pvalues[1]]

        finite_mask = np.isfinite(got) & np.isfinite(ref)
        diff = float(np.max(np.abs(got[finite_mask] - ref[finite_mask])))
        max_diff = max(max_diff, diff)
        assert np.allclose(got, ref, rtol=1e-8, atol=1e-10, equal_nan=True), f"{name}: diff={diff}"

    # Collinear design checks (including across a 1e12 covariate scale gap)
    col_meta = pd.DataFrame(
        {
            "sample_id": s_ids,
            "group": ["case"] * 8 + ["ref"] * 8,
            "dup_cov": is_case * 1e6,
            "c_big": 1e6 * z,
            "c_tiny": 1e-6 * (z + 0.25 * is_case),
        }
    )
    X_col, err = _build_design_matrix(col_meta, "group", "case", ["dup_cov"])
    assert X_col is None and err == "collinear_not_estimable"
    X_col2, err2 = _build_design_matrix(col_meta, "group", "case", ["c_big", "c_tiny"])
    assert X_col2 is None and err2 == "collinear_not_estimable"
    assert all(np.isnan(v) for v in _fit_feature_ols(rng.normal(size=n), np.column_stack([np.ones(n), is_case, is_case])))
    print(f"statsmodels OLS max_abs_diff across designs (incl. 1e6/1e-6 scaling): {max_diff:.3e}")


def test_before_vs_after_demo_and_synthetic_cases(tmp_path: Path) -> None:
    # 1. GSE_DEMO_01 m0/m1 against frozen golden reference and baseline arithmetic
    demo_out = tmp_path / "demo_out"
    run_dataset_models(DEMO_DS, out_dir=demo_out, repo_root=EXAMPLES_ROOT, execute_untrusted=True)
    new_demo = pd.read_parquet(demo_out / "GSE_DEMO_01.rapa_vs_veh_liver.parquet")
    old_demo = pd.read_parquet(GOLDEN_DEMO)
    m01_old = old_demo["model_id"].isin(["m0_author", "m1_replicate_adjusted"])
    m01_new = new_demo["model_id"].isin(["m0_author", "m1_replicate_adjusted"])
    demo_max_diff = 0.0
    for col in ("effect", "std_error", "p_value", "q_value"):
        a = old_demo.loc[m01_old, col].to_numpy(dtype=float)
        b = new_demo.loc[m01_new, col].to_numpy(dtype=float)
        m = np.isfinite(a) & np.isfinite(b)
        demo_max_diff = max(demo_max_diff, float(np.max(np.abs(a[m] - b[m]))))
    new_m2 = new_demo[new_demo["model_id"] == "m2_composition_adjusted"]
    assert not (new_m2["std_error"].dropna().abs() < 1e-6).any()

    # 2. Synthetic cases matching test_kan63 and test_kan56
    rng = np.random.default_rng(1)
    lfc10 = np.zeros(5000)
    idx10 = rng.choice(5000, 500, replace=False)
    lfc10[idx10] = rng.uniform(0.8, 2.0, len(idx10)) * rng.choice([-1.0, 1.0], len(idx10))
    c10, m10 = _simulate_nb_counts(1, lfc10)

    base_small = np.array([400.0, 450.0, 380.0, 420.0, 350.0, 500.0, 3000.0, 2500.0, 1500.0, 2000.0])
    lfc_small = np.r_[-1.35, -1.10, -1.20, -1.00, -1.50, -1.30, 0.0, 0.0, 0.0, 0.0]
    c_small, m_small = _simulate_nb_counts(7, lfc_small, base=base_small)

    lfc_null = np.zeros(5000)
    c_null, m_null = _simulate_nb_counts(5, lfc_null)

    lfc_low_n = np.zeros(1500)
    lfc_low_n[:600] = 1.5
    c_low_n, m_low_n = _simulate_nb_counts(11, lfc_low_n, n_per_group=2)

    max_sf_diff = 0.0
    max_eff_diff = 0.0
    max_q_diff = 0.0

    for label, counts, meta in (
        ("5000_10pct", c10, m10),
        ("small_10gene", c_small, m_small),
        ("null_5000", c_null, m_null),
        ("low_n_1500", c_low_n, m_low_n),
    ):
        info = _contrast_normalization(counts, meta, "group", "case", "ref", "raw_counts")
        method = info["normalization_method"]
        s_ids = list(meta["sample_id"])
        sub_counts = counts[s_ids]
        sf_new = _size_factors(sub_counts, method)
        sf_old = _baseline_size_factors(sub_counts, method)
        max_sf_diff = max(max_sf_diff, float(np.max(np.abs(sf_new.to_numpy() - sf_old.to_numpy()))))

        expr_new = _normalize_counts(sub_counts, method)
        expr_old = np.log2(sub_counts.divide(sf_old, axis=1) + 1.0)
        case_ids = list(meta.loc[meta["group"] == "case", "sample_id"])
        ref_ids = list(meta.loc[meta["group"] == "ref", "sample_id"])
        if label == "low_n_1500":
            eff_new = expr_new[case_ids].mean(axis=1) - expr_new[ref_ids].mean(axis=1)
            eff_old = expr_old[case_ids].mean(axis=1) - expr_old[ref_ids].mean(axis=1)
            max_eff_diff = max(max_eff_diff, float(np.max(np.abs(eff_new.to_numpy() - eff_old.to_numpy()))))
        else:
            X = np.column_stack([np.ones(len(s_ids)), (meta["group"] == "case").to_numpy(dtype=float)])
            fit_new = _fit_all_features(expr_new, s_ids, X)
            fit_old = _fit_all_features(expr_old, s_ids, X)
            max_eff_diff = max(max_eff_diff, float(np.max(np.abs(fit_new["beta"].to_numpy() - fit_old["beta"].to_numpy()))))
            q_new = _bh(fit_new["p"])
            q_old = pd.Series(multipletests(fit_old["p"].to_numpy(dtype=float), method="fdr_bh")[1], index=fit_old.index)
            max_q_diff = max(max_q_diff, float(np.max(np.abs(q_new.to_numpy() - q_old.to_numpy()))))

    assert demo_max_diff < 1e-6
    assert max_sf_diff < 1e-12
    assert max_eff_diff < 1e-12
    assert max_q_diff < 1e-12
    print(f"before_vs_after max diffs: demo={demo_max_diff:.3e}, sf={max_sf_diff:.3e}, effect={max_eff_diff:.3e}, q={max_q_diff:.3e}")


def test_contrast_invariance_third_arm_swap_arms_and_shuffle(tmp_path: Path) -> None:
    rng = np.random.default_rng(29)
    for n_genes in (1200, 120):  # exercises both median_of_ratios and library_size paths
        lfc = np.zeros(n_genes)
        lfc[: n_genes // 10] = rng.uniform(0.8, 1.8, n_genes // 10) * rng.choice([-1.0, 1.0], n_genes // 10)
        counts_with_third, meta_with_third = _simulate_nb_counts(31 + n_genes, lfc, extra_arm_scale=50.0)
        two_arm_mask = meta_with_third["group"].isin(["case", "ref"])
        meta_two = meta_with_third.loc[two_arm_mask].reset_index(drop=True)
        counts_two = counts_with_third[list(meta_two["sample_id"])]

        base = _fit_sim_contrast(counts_two, meta_two, tmp_path / f"base_{n_genes}")
        third = _fit_sim_contrast(counts_with_third, meta_with_third, tmp_path / f"third_{n_genes}")
        pd.testing.assert_frame_equal(base, third, check_exact=True)

        # Swapping case and reference flips every effect and z_stat cleanly
        swapped = _fit_sim_contrast(counts_two, meta_two, tmp_path / f"swap_{n_genes}", case_val="ref", ref_val="case")
        assert base["normalization_method"].iloc[0] == swapped["normalization_method"].iloc[0]
        assert base["normalization_flag"].iloc[0] == swapped["normalization_flag"].iloc[0]
        assert np.allclose(swapped["effect"].to_numpy(dtype=float), -base["effect"].to_numpy(dtype=float), rtol=1e-6, atol=1e-6)
        assert np.allclose(swapped["z_stat"].to_numpy(dtype=float), -base["z_stat"].to_numpy(dtype=float), rtol=1e-6, atol=1e-6)
        assert np.allclose(swapped["std_error"].to_numpy(dtype=float), base["std_error"].to_numpy(dtype=float), rtol=1e-6, atol=1e-6)
        assert np.allclose(swapped["p_value"].to_numpy(dtype=float), base["p_value"].to_numpy(dtype=float), rtol=1e-6, atol=1e-6)
        assert np.allclose(swapped["q_value"].to_numpy(dtype=float), base["q_value"].to_numpy(dtype=float), rtol=1e-6, atol=1e-6)

        # Shuffling sample columns and gene rows changes nothing
        row_perm = rng.permutation(counts_two.index.to_numpy())
        col_perm = rng.permutation(counts_two.columns.to_numpy())
        meta_perm = meta_two.set_index("sample_id").loc[col_perm].reset_index()
        shuffled = _fit_sim_contrast(counts_two.loc[row_perm, col_perm], meta_perm, tmp_path / f"shuf_{n_genes}").loc[base.index]
        for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
            assert np.allclose(shuffled[col].to_numpy(dtype=float), base[col].to_numpy(dtype=float), rtol=1e-6, atol=1e-6, equal_nan=True)
        assert shuffled["normalization_method"].iloc[0] == base["normalization_method"].iloc[0]
        assert shuffled["normalization_flag"].iloc[0] == base["normalization_flag"].iloc[0]
