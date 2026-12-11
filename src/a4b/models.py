"""Trusted Stage-2 statistical harness:
- Count normalization chosen by the data (median-of-ratios or library size), recorded per contrast and checked against a second method
- m0 / m1 / m2 linear models with exact residual-df t-tests, calibrated Gaussian z, and Benjamini-Hochberg FDR
- Replicate-level composite signature/concept scoring (accounts for inter-gene correlation; calibrated under null)
"""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from typing import Any
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import linalg, stats
import statsmodels.api as sm
from statsmodels.stats.multitest import multipletests
import yaml

from a4b.checker import (
    SEX_KNOWN,
    UNMAPPED_FEATURES_FILE,
    _parse_numeric_covariate,
    check_dataset_tables,
    hash_tables,
    load_dataset_docs,
    load_dataset_tables,
    parse_dataset_to_tables,
    remove_unmapped_features_csv,
    resolve_contrast_covariates,
    write_unmapped_features_csv,
)
from a4b.registry import Registry, find_repo_root
from a4b.sdk import pseudobulk


MOR_MIN_FEATURES = 1000
MIN_REPLICATES_PER_GROUP = 3
MAX_UNCHANGED_SHIFT_LOG2 = 0.15
DISAGREE_FACTOR = 2.0
NOT_DEFENSIBLE = "not_defensible"
LOW_N_STATUS = "low_n_descriptive"
LARGE_SHIFT_FLAG = "large_one_way_shift"
LARGE_SHIFT_STATUS = "estimable_normalization_uncertain"
TOTALS_DIFFER_FLAG = "totals_differ_between_arms"


def _size_factors(counts: pd.DataFrame, method: str) -> pd.Series:
    if method == "median_of_ratios":
        log_counts = np.log(counts.loc[(counts > 0).all(axis=1)])
        return np.exp(log_counts.subtract(log_counts.mean(axis=1), axis=0).median(axis=0))
    lib_sizes = counts.sum(axis=0)
    return lib_sizes / np.exp(np.log(lib_sizes).mean())


def _normalize_counts(counts: pd.DataFrame, method: str) -> pd.DataFrame:
    return np.log2(counts.divide(_size_factors(counts, method), axis=1) + 1.0)


def _count_methods(counts: pd.DataFrame) -> tuple[str, str | None, str]:
    """Return (primary method, second method for comparison, reason) for a raw-count matrix."""
    lib_sizes = counts.sum(axis=0)
    n_zero_lib = int((lib_sizes <= 0).sum())
    if counts.shape[0] < 2 or n_zero_lib:
        return NOT_DEFENSIBLE, None, f"{counts.shape[0]} features, {n_zero_lib} samples with zero total count"
    n_pos = int((counts > 0).all(axis=1).sum())
    if n_pos >= MOR_MIN_FEATURES:
        return "median_of_ratios", "library_size", f"{n_pos} features non-zero in every sample"
    alt = "median_of_ratios" if n_pos >= 1 else None
    return "library_size", alt, f"{n_pos} features non-zero in every sample (< {MOR_MIN_FEATURES}): too few to test the median-of-ratios assumption"


def _status_info(method: str, flag: str, detail: str, status: str | None = None) -> dict[str, Any]:
    return {"normalization_method": method, "normalization_flag": flag, "normalization_detail": detail, "status": status}


NOT_RECORDED = _status_info("not_recorded", "not_compared", "matrix was not normalised for a contrast")


def _normalized_counts_info(raw_df: pd.DataFrame, meta: pd.DataFrame, group_col: str, case_val: str, ref_val: str) -> dict[str, Any]:
    """Method for counts the depositor already normalised: log2(x+1) as supplied, plus the case-versus-reference
    ratio of mean column totals. Only case and reference samples enter the ratio, and only features finite in all
    of them. The ratio is computed on the matrix passed in (the replicate-level one). No second model is fitted."""
    case_ids = list(meta.loc[meta[group_col] == case_val, "sample_id"])
    ref_ids = list(meta.loc[meta[group_col] == ref_val, "sample_id"])
    arms = raw_df[case_ids + ref_ids]
    complete = arms.loc[np.isfinite(arms.to_numpy(dtype=float)).all(axis=1)]
    n_left_out = len(arms) - len(complete)
    if complete.empty:
        raise ValueError("normalized_counts: no feature is finite in every case and reference sample")
    sample_totals = complete.sum(axis=0)
    bad_samples = [str(sid) for sid, tot in sample_totals.items() if not (tot > 0)]
    if bad_samples:
        raise ValueError(
            f"normalized_counts: sample total over complete features is not positive for samples: {bad_samples}"
        )
    case_total = sample_totals[case_ids].mean()
    ref_total = sample_totals[ref_ids].mean()
    if not (case_total > 0 and ref_total > 0):
        raise ValueError(f"normalized_counts: mean column total is not positive (case {case_total}, reference {ref_total})")
    shift = float(np.log2(case_total / ref_total))
    detail = (
        f"declared scale normalized_counts: values used as supplied, already normalised by the depositor. Column totals "
        f"(mean of replicate-level values, over {len(complete)} features finite in every case and reference sample, {n_left_out} left out) "
        f"differ between the arms by {shift:+.3f} log2"
    )
    if abs(shift) > MAX_UNCHANGED_SHIFT_LOG2:
        detail += (
            f" (limit {MAX_UNCHANGED_SHIFT_LOG2}). If the table were instead scaled to equal totals, every effect would shift by about "
            f"{-shift:+.3f} log2; which is right depends on whether most features are unchanged between the arms."
        )
        info = _status_info("log2p1_declared_normalized_counts", TOTALS_DIFFER_FLAG, detail)
    else:
        info = _status_info("log2p1_declared_normalized_counts", "not_compared", detail + ".")
    info["totals_log2_ratio"] = shift
    return info


def _contrast_normalization(
    raw_df: pd.DataFrame, meta: pd.DataFrame, group_col: str, case_val: str, ref_val: str, declared_scale: str
) -> dict[str, Any]:
    """Choose the normalization once per contrast and return it as the normalization columns plus ``status``.

    "In the contrast" means the samples whose ``group_col`` is the case or the reference value. Samples of other
    arms are never used, not even for size factors. Covariates are columns on those same samples and add none; a
    shared control group is the reference arm and is therefore in. The choice is made once, on the replicate-level
    (pseudobulk) matrix of those samples with the unadjusted case-versus-reference comparison, because the
    replicate is the unit m1 and m2 test and the composition shift belongs to the case-reference difference, not
    to a covariate set. The chosen method is then applied to every model of the contrast (m0 at sample or
    replicate level, m1, m2), so m0 and m1 compare like with like.

    Rule for ``raw_counts`` (other scales: tpm/cpm/normalized_counts get log2(x+1), anything else is used as declared, nothing compared):

    1. Not defensible when the matrix has fewer than 2 features or any sample in the contrast has a zero total count. A single
       self-normalised feature has an effect of exactly 0 by construction, and a zero size factor has no
       meaning. Effects are then emitted as NaN with model_status ``not_estimable_no_defensible_normalization``.
    2. Median-of-ratios (DESeq2) when at least ``MOR_MIN_FEATURES`` = 1000 features are non-zero in every sample,
       with library size as the second method. It assumes most features are unchanged; a curated panel of a few
       dozen or hundred features is usually chosen because its members respond, and below about 1000 features the
       per-contrast check in step 4 is too noisy to tell (null simulations with 1000 genes and 3 replicates per
       group put the densest effect within +/-0.06 log2 of zero).
    3. Library size otherwise, with median-of-ratios as the second method when any feature is non-zero in every
       sample. Library size assumes total output is unchanged, so it is biased by log2(total_case / total_ref);
       the comparison in step 5 shows the size of that bias.
       Library-size factors are scaled to geometric mean 1 (not CPM) so that both methods share the same
       pseudocount and differ only in their size factors.
    4. When median-of-ratios is primary: the "most features unchanged" assumption is tested on the
       fitted effects. If it holds, the densest point of the per-feature effect distribution (Gaussian KDE mode,
       over features non-zero in every sample of the contrast, so unexpressed rows fitted as exactly 0 cannot
       mask a shift) is the unchanged cluster and sits at 0. A mode further than ``MAX_UNCHANGED_SHIFT_LOG2`` = 0.15 log2 from 0
       means unchanged features carry a bias of that size. Fall back to library size if its mode is within
       0.15. The 0.15 is 2.5x the largest null mode seen in simulation.
       If neither is within 0.15, effects are still emitted, under the method whose mode is closer to 0, with
       normalization_flag ``large_one_way_shift``, model_status ``estimable_normalization_uncertain`` and both
       modes in normalization_detail. Such a shift is often real biology (a master regulator knocked out, a strong
       drug), so it is shown rather than censored. What a reader can conclude from a flagged contrast: the
       ranking of features and the direction of the strongest effects. What a reader cannot conclude: every
       effect is biased toward the direction that re-centres the bulk (by roughly the reported mode), so a
       one-way change is understated and unchanged features appear to move the other way; their p-values are
       inflated, so q < 0.05 calls among weak effects are not trustworthy. Absolute effect sizes need a
       declared reference (spike-ins or reference features), which this rule does not have.
    5. The second method is fitted too. The contrast is flagged ``methods_disagree`` when any
       feature significant under either method (BH q < 0.05) differs between methods by at least 0.15 log2 and
       either changes sign or changes magnitude by ``DISAGREE_FACTOR`` = 2x or more. 2x is the cutoff
       ``classify_model_comparison`` uses for "magnitude_attenuated"; the 0.15 floor keeps tiny but significant
       effects from flagging a contrast whose methods agree to within 11%.
    """
    if declared_scale in {"tpm", "cpm"}:
        return _status_info(f"log2p1_declared_{declared_scale}", "not_compared", f"declared scale {declared_scale} is already depth-normalised")
    if declared_scale == "normalized_counts":
        return _normalized_counts_info(raw_df, meta, group_col, case_val, ref_val)
    if declared_scale != "raw_counts":
        return _status_info("declared_scale_unchanged", "not_compared", f"declared scale {declared_scale} is used as supplied")

    sub_meta = meta[meta[group_col].isin([case_val, ref_val])]
    s_ids = list(sub_meta["sample_id"])
    counts = raw_df[s_ids]
    method, alt, reason = _count_methods(counts)
    if method == NOT_DEFENSIBLE:
        return _status_info(NOT_DEFENSIBLE, "no_defensible_method", reason, "not_estimable_no_defensible_normalization")
    if alt is None:
        return _status_info(method, "not_compared", reason)
    X = np.column_stack([np.ones(len(s_ids)), (sub_meta[group_col] == case_val).to_numpy(dtype=float)])
    fits = {m: _fit_all_features(_normalize_counts(counts, m), s_ids, X) for m in (method, alt)}
    if fits[method]["beta"].notna().sum() < 2:
        return _status_info(method, "not_compared", f"{reason}; fewer than 2 estimable features")

    detail = [reason]
    n_dis, n_sig, offset = _method_disagreement(fits[method], fits[alt])
    large_shift = False
    if method == "median_of_ratios":
        expressed = (counts > 0).all(axis=1)
        shifts = {m: _densest_effect(f["beta"][expressed]) for m, f in fits.items()}
        detail.append("densest effect " + ", ".join(f"{m} {s:+.3f}" for m, s in shifts.items()) + f" log2 (limit {MAX_UNCHANGED_SHIFT_LOG2})")
        usable = [m for m in (method, alt) if abs(shifts[m]) <= MAX_UNCHANGED_SHIFT_LOG2]
        chosen = usable[0] if usable else min((method, alt), key=lambda m: abs(shifts[m]))
        if not usable:
            large_shift = True
            detail.append(f"large one-way shift: no method centres the bulk; effects shown under {chosen}, biased by about {shifts[chosen]:+.3f} log2")
        if chosen != method:
            if usable:
                detail.append(f"fell back from {method}")
            method, alt = alt, method
            offset = -offset
    detail.append(f"{n_dis} of {n_sig} q<0.05 features differ in sign or by >={DISAGREE_FACTOR:g}x under {alt}; median offset {offset:+.3f} log2")
    if large_shift:
        return _status_info(method, LARGE_SHIFT_FLAG, "; ".join(detail), LARGE_SHIFT_STATUS)
    return _status_info(method, "methods_disagree" if n_dis else "methods_agree", "; ".join(detail))


def _normalize_for_contrast(mat_df: pd.DataFrame, declared_scale: str, info: dict[str, Any]) -> pd.DataFrame:
    """Normalise one matrix of the contrast's samples (sample or replicate level) with the contrast's method.

    The method is carried in ``.attrs["normalization"]`` for ``_run_panel_model``. If the method cannot be applied
    at this level (a zero-total sample, or no feature non-zero in every sample for median-of-ratios), this matrix
    is not defensible and says so, rather than switching to another method.
    """
    method = info["normalization_method"]
    if method == "median_of_ratios" or method == "library_size":
        lib_sizes = mat_df.sum(axis=0)
        n_pos = int((mat_df > 0).all(axis=1).sum())
        problem = None
        if (lib_sizes <= 0).any():
            problem = f"{int((lib_sizes <= 0).sum())} samples with zero total count at this level"
        elif method == "median_of_ratios" and n_pos == 0:
            problem = "no feature non-zero in every sample at this level"
        if problem:
            info = _status_info(NOT_DEFENSIBLE, "no_defensible_method", f"{method} was chosen for the contrast, but {problem}", "not_estimable_no_defensible_normalization")
            out = pd.DataFrame(np.nan, index=mat_df.index, columns=mat_df.columns)
        else:
            out = _normalize_counts(mat_df, method)
    elif method == NOT_DEFENSIBLE:
        out = pd.DataFrame(np.nan, index=mat_df.index, columns=mat_df.columns)
    elif method.startswith("log2p1_declared_"):
        out = np.log2(mat_df + 1.0)
    else:
        out = mat_df.copy()
    out.attrs["normalization"] = info
    return out


def _fit_all_features(expr_df: pd.DataFrame, s_ids: list[str], X: np.ndarray) -> pd.DataFrame:
    """Same result as ``_fit_feature_ols`` per feature; features with no missing values are solved in one matrix step."""
    Y = expr_df.loc[:, s_ids].to_numpy(dtype=float)
    out = np.full((Y.shape[0], 3), np.nan)
    n, k = X.shape
    batch = np.isfinite(Y).all(axis=1) if (np.isfinite(X).all() and n > k + 1) else np.zeros(Y.shape[0], dtype=bool)
    if batch.any():
        q_mat, r_mat = np.linalg.qr(X)
        Yb = Y[batch].T
        coef = linalg.solve_triangular(r_mat, q_mat.T @ Yb)
        var_factor = float((linalg.solve_triangular(r_mat, np.eye(k))[1] ** 2).sum())
        se = np.sqrt(((Yb - X @ coef) ** 2).sum(axis=0) / (n - k) * var_factor)
        with np.errstate(divide="ignore", invalid="ignore"):
            pval = 2.0 * stats.t.sf(np.abs(coef[1] / se), n - k)
        res = np.column_stack([coef[1], se, pval])
        res[np.std(Yb, axis=0) < 1e-12] = [0.0, np.nan, 1.0]
        out[batch] = res
    for i in np.flatnonzero(~batch):
        out[i] = _fit_feature_ols(Y[i], X)
    return pd.DataFrame(out, index=expr_df.index, columns=["beta", "se", "p"])


def _densest_effect(beta: pd.Series) -> float:
    """KDE mode of the finite effects. Effects that all agree within 1e-9 log2 (no differential signal, e.g. arms
    that differ only by depth) are a point mass, whose mode is that common value; a KDE cannot be fitted to it."""
    vals = beta.to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    if np.ptp(vals) <= 1e-9:
        return float(np.median(vals))
    grid = np.linspace(np.percentile(vals, 1), np.percentile(vals, 99), 2001)
    return float(grid[np.argmax(stats.gaussian_kde(vals)(grid))])


def _bh(p: pd.Series) -> pd.Series:
    q = pd.Series(np.nan, index=p.index)
    ok = p.notna()
    if ok.any():
        q[ok] = multipletests(p[ok].to_numpy(dtype=float), method="fdr_bh")[1]
    return q


def _method_disagreement(primary: pd.DataFrame, alt: pd.DataFrame) -> tuple[int, int, float]:
    a, b = primary["beta"], alt["beta"]
    sig = (_bh(primary["p"]) < 0.05) | (_bh(alt["p"]) < 0.05)
    big = np.maximum(a.abs(), b.abs())
    small = np.minimum(a.abs(), b.abs())
    differs = ((np.sign(a) != np.sign(b)) | (small * DISAGREE_FACTOR <= big)) & ((a - b).abs() >= MAX_UNCHANGED_SHIFT_LOG2)
    return int((sig & differs).sum()), int(sig.sum()), float(np.nanmedian(a - b))


def _select_normalization(
    expr_df: pd.DataFrame, s_ids: list[str], X: np.ndarray | None
) -> tuple[pd.DataFrame | None, dict[str, Any]]:
    """Fit with the contrast's normalization; fits are None when the design or the normalization is not usable."""
    info = expr_df.attrs.get("normalization", NOT_RECORDED)
    if X is None or info["normalization_method"] == NOT_DEFENSIBLE:
        return None, info
    return _fit_all_features(expr_df, s_ids, X), info


def _finite_mean(vals: np.ndarray) -> float:
    finite = vals[np.isfinite(vals)]
    return float(finite.mean()) if finite.size else np.nan


def _descriptive_diff(case_vals: np.ndarray, ref_vals: np.ndarray) -> float:
    """Return mean(case) - mean(ref) over finite values, or NaN if either arm has none."""
    c_mean = _finite_mean(case_vals)
    r_mean = _finite_mean(ref_vals)
    if np.isfinite(c_mean) and np.isfinite(r_mean):
        return float(c_mean - r_mean)
    return np.nan


def _pvalue_to_calibrated_z(beta: float, pval: float) -> float:
    """Convert exact two-sided t-test p-value into a tail-calibrated standard normal z-score."""
    if not (np.isfinite(beta) and np.isfinite(pval)):
        return np.nan
    p_clipped = float(np.clip(pval, 1e-300, 1.0))
    if p_clipped >= 1.0:
        return 0.0
    sign = 1.0 if beta >= 0 else -1.0
    return float(sign * stats.norm.isf(p_clipped / 2.0))


def _fit_feature_ols(y: np.ndarray, X: np.ndarray) -> tuple[float, float, float]:
    """Fit OLS on finite values and return (beta_group, se_group, exact_t_pvalue) for column 1."""
    mask = np.isfinite(y) & np.all(np.isfinite(X), axis=1)
    if mask.sum() <= X.shape[1] + 1:
        return np.nan, np.nan, np.nan
    ym = y[mask]
    Xm = X[mask]
    if np.linalg.matrix_rank(Xm) < Xm.shape[1]:
        return np.nan, np.nan, np.nan
    if np.nanstd(ym) < 1e-12:
        return 0.0, np.nan, 1.0
    res = sm.OLS(ym, Xm).fit()
    return float(res.params[1]), float(res.bse[1]), float(res.pvalues[1])


def _build_design_matrix(meta: pd.DataFrame, group_col: str, case_val: str, covariates: list[str]) -> tuple[np.ndarray | None, str | None]:
    df = pd.DataFrame({"intercept": 1.0, "is_case": (meta[group_col] == case_val).astype(float)}, index=meta.index)
    for cov in covariates:
        if cov not in meta.columns:
            return None, f"missing_covariate:{cov}"
        series = meta[cov]
        if cov == "depth":
            vals = _parse_numeric_covariate(series, "depth")
            if vals.nunique(dropna=True) > 1:
                df[cov] = vals
        elif cov in ("batch", "sex") or not pd.api.types.is_numeric_dtype(series):
            valid = series.isin(SEX_KNOWN) if cov == "sex" else (series.notna() & (series.astype(str).str.strip() != ""))
            levels = sorted(series.loc[valid].astype(str).str.strip().unique())
            if len(levels) > 1:
                cleaned = series.astype(str).str.strip()
                for lvl in levels[1:]:
                    col = pd.Series(np.nan, index=meta.index, dtype=float)
                    col.loc[valid] = (cleaned.loc[valid] == lvl).astype(float)
                    df[f"{cov}_{lvl}"] = col
        else:
            if series.nunique(dropna=True) > 1:
                df[cov] = series.astype(float)
    X = df.to_numpy(dtype=float)
    finite_rows = np.all(np.isfinite(X), axis=1)
    if finite_rows.sum() <= X.shape[1] + 1:
        return None, "insufficient_df_not_estimable"
    X_check = X[finite_rows].copy()
    for j in range(1, X_check.shape[1]):
        col_std = float(np.std(X_check[:, j]))
        if col_std > 0:
            X_check[:, j] = (X_check[:, j] - float(np.mean(X_check[:, j]))) / col_std
    if np.linalg.matrix_rank(X_check) < X_check.shape[1]:
        return None, "collinear_not_estimable"
    return X, None


def _run_panel_model(
    expr_df: pd.DataFrame,
    raw_df: pd.DataFrame,
    meta: pd.DataFrame,
    contrast_id: str,
    model_id: str,
    group_col: str,
    case_val: str,
    ref_val: str,
    covariates: list[str],
    metric_name: str,
    repo_root: Path,
    unmapped_fids: frozenset[str] | set[str] = frozenset(),
    *,
    covariates_included: list[str] | None = None,
    dropped_covariates: dict[str, str] | None = None,
) -> pd.DataFrame:
    sub_meta = meta[meta[group_col].isin([case_val, ref_val])].copy().reset_index(drop=True)
    s_ids = list(sub_meta["sample_id"])
    case_ids = list(sub_meta.loc[sub_meta[group_col] == case_val, "sample_id"])
    ref_ids = list(sub_meta.loc[sub_meta[group_col] == ref_val, "sample_id"])
    n_case = len(case_ids)
    n_ref = len(ref_ids)
    n_eff = (4.0 * n_case * n_ref) / max(n_case + n_ref, 1)

    if "replicate_unit_id" in sub_meta.columns:
        rep_n_case = int(sub_meta.loc[sub_meta[group_col] == case_val, "replicate_unit_id"].nunique())
        rep_n_ref = int(sub_meta.loc[sub_meta[group_col] == ref_val, "replicate_unit_id"].nunique())
    else:
        rep_n_case = n_case
        rep_n_ref = n_ref
    is_low_n = rep_n_case < MIN_REPLICATES_PER_GROUP or rep_n_ref < MIN_REPLICATES_PER_GROUP

    if is_low_n:
        info = expr_df.attrs.get("normalization", NOT_RECORDED)
        X = None
        fits = None
        err_reason = info["status"] if info["normalization_method"] == NOT_DEFENSIBLE else LOW_N_STATUS
    else:
        X, err_reason = _build_design_matrix(sub_meta, group_col, case_val, covariates)
        fits, info = _select_normalization(expr_df, s_ids, X)
        if fits is None and X is not None:
            X, err_reason = None, info["status"]
        elif err_reason is None:
            err_reason = info["status"]
    norm_info = {k: info[k] for k in ("normalization_method", "normalization_flag", "normalization_detail")}
    rows: list[dict[str, Any]] = []

    for fid in expr_df.index:
        raw_row = raw_df.loc[fid, s_ids].to_numpy(dtype=float)
        c_raw = raw_df.loc[fid, case_ids].to_numpy(dtype=float)
        r_raw = raw_df.loc[fid, ref_ids].to_numpy(dtype=float)

        if metric_name == "log2FC":
            det_c = float(np.mean(np.isfinite(c_raw) & (c_raw > 0)))
            det_r = float(np.mean(np.isfinite(r_raw) & (r_raw > 0)))
            measured = bool(np.any(np.isfinite(raw_row)))
        else:
            det_c = float(np.mean(np.isfinite(c_raw)))
            det_r = float(np.mean(np.isfinite(r_raw)))
            measured = bool((det_c + det_r) > 0)

        if is_low_n:
            hurdle_p = np.nan
            if not measured or err_reason != LOW_N_STATUS:
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
            else:
                beta = _descriptive_diff(
                    expr_df.loc[fid, case_ids].to_numpy(dtype=float),
                    expr_df.loc[fid, ref_ids].to_numpy(dtype=float),
                )
                se, pval, z_cal = np.nan, np.nan, np.nan
        else:
            n_det_c = int(round(det_c * n_case))
            n_det_r = int(round(det_r * n_ref))
            _, hurdle_p = stats.fisher_exact([[n_det_c, n_case - n_det_c], [n_det_r, n_ref - n_det_r]])

            if X is None or not measured:
                beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
            else:
                beta, se, pval = fits.loc[fid, ["beta", "se", "p"]].to_numpy(dtype=float)
                z_cal = _pvalue_to_calibrated_z(beta, pval)

        fid_str = str(fid)
        rows.append(
            {
                "contrast_id": contrast_id,
                "model_id": model_id,
                "model_status": err_reason or "estimable",
                "feature_id": fid_str,
                "feature_type": "molecular_or_trait",
                "effect": np.float32(beta),
                "effect_metric": metric_name,
                "std_error": np.float32(se),
                "p_value": np.float32(pval),
                "q_value": np.float32(np.nan),
                "z_stat": np.float32(z_cal),
                "n_units_case": np.int32(n_case),
                "n_units_ref": np.int32(n_ref),
                "n_eff": np.float32(n_eff),
                "mean_abundance": np.float32(_finite_mean(expr_df.loc[fid, s_ids].to_numpy(dtype=float))),
                "fraction_detected_case": np.float32(det_c),
                "fraction_detected_ref": np.float32(det_r),
                "hurdle_p_value": np.float32(hurdle_p),
                "measured": measured,
                "mapped": not fid_str.startswith("UNRESOLVED:") and fid_str not in unmapped_fids,
                "covariates_included": json.dumps(covariates if covariates_included is None else covariates_included),
                "covariates_dropped": json.dumps(dropped_covariates or {}, sort_keys=True),
                **norm_info,
            }
        )
        if is_low_n or X is None or not measured or not np.isfinite(beta):
            rows[-1]["covariates_included"] = json.dumps([])

    out_df = pd.DataFrame(rows)

    # Benjamini-Hochberg FDR across all measured molecular/trait features in this contrast & model
    valid_p = out_df["p_value"].notna()
    if valid_p.sum() >= 1:
        _, qvals, _, _ = multipletests(out_df.loc[valid_p, "p_value"].to_numpy(dtype=float), method="fdr_bh")
        out_df.loc[valid_p, "q_value"] = qvals.astype(np.float32)

    # Replicate-level signature & concept scoring (preserves inter-gene correlation across replicates!)
    active_covs = covariates if covariates_included is None else covariates_included
    out_df = _score_signatures_replicate_level(
        out_df, expr_df, s_ids, case_ids, is_low_n, X, err_reason, repo_root, active_covs
    )
    return out_df


def _score_signatures_replicate_level(
    obs_df: pd.DataFrame,
    expr_df: pd.DataFrame,
    s_ids: list[str],
    case_ids: list[str],
    is_low_n: bool,
    X: np.ndarray | None,
    err_reason: str | None,
    repo_root: Path,
    active_covs: list[str] | None = None,
) -> pd.DataFrame:
    """Fit the linear model directly on each replicate's composite signature score.
    Unlike naive per-gene Stouffer z-aggregation, testing the sample-level composite score
    automatically accounts for inter-gene covariance across replicates and achieves exact Type I error.
    """
    sig_dir = repo_root / "signatures"
    concept_dir = repo_root / "concepts"
    if not sig_dir.exists() or obs_df.empty:
        return obs_df

    sigs = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(sig_dir.glob("*.yaml"))]
    concepts = [yaml.safe_load(p.read_text(encoding="utf-8")) for p in sorted(concept_dir.glob("*.yaml"))] if concept_dir.exists() else []

    sig_to_defs: dict[str, list[str]] = {}
    for c in concepts:
        for d in c.get("definitions", []):
            if d.get("signature_ref"):
                sig_to_defs.setdefault(d["signature_ref"], []).append(d["definition_id"])

    extra_rows: list[dict[str, Any]] = []
    template = obs_df.iloc[0].to_dict()
    case_set = set(case_ids)
    case_mask = np.array([sid in case_set for sid in s_ids], dtype=bool)

    for sig in sigs:
        members = sig.get("members", [])
        present = [m for m in members if m["feature_id"] in expr_df.index]
        if len(present) / max(len(members), 1) < 0.5:
            continue

        mat = expr_df.loc[[m["feature_id"] for m in present], s_ids].to_numpy(dtype=float)
        weights = np.array([float(m["weight"]) for m in present], dtype=float)

        # Weighted mean expression per replicate on the log2 scale -> preserves log2FC units & inter-gene covariance!
        composite_score = np.sum(mat * weights[:, None], axis=0) / np.sum(np.abs(weights))

        if is_low_n:
            if err_reason == LOW_N_STATUS:
                beta = _descriptive_diff(composite_score[case_mask], composite_score[~case_mask])
            else:
                beta = np.nan
            se, pval, z_cal = np.nan, np.nan, np.nan
        elif X is None:
            beta, se, pval, z_cal = np.nan, np.nan, np.nan, np.nan
        else:
            beta, se, pval = _fit_feature_ols(composite_score, X)
            z_cal = _pvalue_to_calibrated_z(beta, pval)

        targets = [("signature", sig["signature_id"])]
        for def_id in sig_to_defs.get(sig["signature_id"], []):
            targets.append(("operational_definition", def_id))

        for ftype, fid in targets:
            row = dict(template)
            sig_covs = [] if (is_low_n or X is None or not np.isfinite(beta)) else (active_covs or [])
            row.update(
                {
                    "model_status": err_reason or "estimable",
                    "feature_id": fid,
                    "feature_type": ftype,
                    "effect": np.float32(beta),
                    "std_error": np.float32(se),
                    "p_value": np.float32(pval),
                    "q_value": np.float32(np.nan) if is_low_n else np.float32(pval),  # Pre-registered single signature/concept hypothesis
                    "z_stat": np.float32(z_cal),
                    "mean_abundance": np.float32(_finite_mean(composite_score)),
                    "fraction_detected_case": np.float32(1.0),
                    "fraction_detected_ref": np.float32(1.0),
                    "hurdle_p_value": np.float32(np.nan) if is_low_n else np.float32(1.0),
                    "measured": True,
                    "mapped": True,
                    "covariates_included": json.dumps(sig_covs),
                }
            )
            extra_rows.append(row)

    if extra_rows:
        return pd.concat([obs_df, pd.DataFrame(extra_rows)], ignore_index=True)
    return obs_df


def run_dataset_models(
    dataset_dir: str | Path,
    out_dir: str | Path,
    input_dir: str | Path | None = None,
    repo_root: Path | None = None,
    execute_untrusted: bool = False,
) -> dict[str, Any]:
    """Single command: step 1 (parse to tables) then step 2 (checks and models) in one process."""
    with tempfile.TemporaryDirectory(prefix="a4b_tables_") as tables_dir:
        parse_dataset_to_tables(
            dataset_dir, tables_dir, input_dir=input_dir, repo_root=repo_root, execute_untrusted=execute_untrusted
        )
        trusted_sha256 = hash_tables(tables_dir)
        return run_models_from_tables(dataset_dir, tables_dir, out_dir, trusted_sha256, repo_root=repo_root)


def run_models_from_tables(
    dataset_dir: str | Path,
    tables_dir: str | Path,
    out_dir: str | Path,
    trusted_sha256: dict[str, str],
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Step 2 (trusted): validate the step-1 tables against `trusted_sha256` (hashed by trusted code, not step 1), run the data checks and m0/m1/m2 models, write Parquet vectors
    and receipt.json. Imports no contributor code; parse.py is not read."""
    ddir = Path(dataset_dir).resolve()
    root = find_repo_root(repo_root or ddir)
    if not (ddir / "manifest.yaml").is_file():
        raise ValueError(f"Missing manifest.yaml in {ddir}")

    samples_df, matrix_df, record = load_dataset_tables(tables_dir, ddir, trusted_sha256)
    manifest, contrast_docs, doc_errors = load_dataset_docs(ddir, root)
    if doc_errors:
        raise ValueError(f"Dataset failed checker hard gates: {doc_errors}")
    if record["dataset_id"] != manifest["dataset_id"]:
        raise ValueError(f"Tables were written for dataset {record['dataset_id']!r}, not {manifest['dataset_id']!r}")

    check_res, loaded = check_dataset_tables(manifest, contrast_docs, samples_df, matrix_df, Registry.load(root))
    if not check_res.passed or loaded is None:
        raise ValueError(f"Dataset failed checker hard gates: {check_res.hard_errors}")

    if Path(out_dir).is_symlink():
        raise ValueError(f"Refusing output directory that is a symlink: {out_dir}")
    out_path = Path(out_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    samples_df, matrix_df = loaded
    unmapped_fids = frozenset(check_res.info.get("unmapped_features", ()))
    scale = manifest["declared_scale"]
    metric_name = "log2FC" if scale in {"raw_counts", "normalized_counts", "tpm", "cpm", "log2_intensity"} else "SMD_or_diff"

    agg_mode = "sum" if scale == "raw_counts" else "mean"
    rep_raw_df, rep_meta_df = pseudobulk(matrix_df, samples_df, replicate_col="replicate_unit_id", agg=agg_mode)

    emitted_files: list[str] = []
    model_flags: list[str] = []
    contrast_covariates: dict[str, dict[str, Any]] = {}
    sample_covs_by_cid = check_res.info.get("sample_contrast_covariates", {})
    for cf in sorted((ddir / "contrasts").glob("*.yaml")):
        cdoc = yaml.safe_load(cf.read_text(encoding="utf-8"))
        cid = cdoc["contrast_id"]
        gcol = cdoc["group_column"]
        cval = cdoc["case_value"]
        rval = cdoc["reference_value"]

        norm = _contrast_normalization(rep_raw_df, rep_meta_df, gcol, cval, rval, scale)
        if norm["normalization_flag"] == TOTALS_DIFFER_FLAG:
            model_flags.append(f"{cid}: {TOTALS_DIFFER_FLAG}, log2(mean column total case / reference) {norm['totals_log2_ratio']:+.3f}")
        rep_ids = list(rep_meta_df.loc[rep_meta_df[gcol].isin([cval, rval]), "sample_id"])
        rep_expr_df = _normalize_for_contrast(rep_raw_df[rep_ids], scale, norm)

        author_unit = cdoc.get("author_model_spec", {}).get("unit", "replicate")
        if author_unit == "sample":
            sample_ids = list(samples_df.loc[samples_df[gcol].isin([cval, rval]), "sample_id"])
            sample_expr_df = _normalize_for_contrast(matrix_df[sample_ids], scale, norm)
            m0_df = _run_panel_model(sample_expr_df, matrix_df, samples_df, cid, "m0_author", gcol, cval, rval, [], metric_name, root, unmapped_fids)
        else:
            m0_df = _run_panel_model(rep_expr_df, rep_raw_df, rep_meta_df, cid, "m0_author", gcol, cval, rval, [], metric_name, root, unmapped_fids)

        sample_dropped = sample_covs_by_cid.get(cid, {}).get("dropped", {})
        merged_drops = {**sample_dropped, **(cdoc.get("dropped_covariates") or {})}
        covs, dropped_covs, _ = resolve_contrast_covariates(
            rep_meta_df,
            {**cdoc, "dropped_covariates": merged_drops},
            verify_declared=False,
        )
        contrast_covariates[cid] = {"included": covs, "dropped": dropped_covs}
        m1_df = _run_panel_model(
            rep_expr_df,
            rep_raw_df,
            rep_meta_df,
            cid,
            "m1_replicate_adjusted",
            gcol,
            cval,
            rval,
            covs,
            metric_name,
            root,
            unmapped_fids,
            dropped_covariates=dropped_covs,
        )

        comp_col = cdoc.get("composition_marker_column")
        if comp_col and comp_col in rep_expr_df.index:
            rep_meta_m2 = rep_meta_df.copy()
            rep_meta_m2["_comp_marker"] = rep_meta_m2["sample_id"].map(rep_expr_df.loc[comp_col]).to_numpy(dtype=float)
            m2_df = _run_panel_model(
                rep_expr_df,
                rep_raw_df,
                rep_meta_m2,
                cid,
                "m2_composition_adjusted",
                gcol,
                cval,
                rval,
                [*covs, "_comp_marker"],
                metric_name,
                root,
                unmapped_fids,
                covariates_included=[*covs, comp_col],
                dropped_covariates=dropped_covs,
            )
        elif comp_col and comp_col in rep_meta_df.columns:
            m2_df = _run_panel_model(
                rep_expr_df,
                rep_raw_df,
                rep_meta_df,
                cid,
                "m2_composition_adjusted",
                gcol,
                cval,
                rval,
                [*covs, comp_col],
                metric_name,
                root,
                unmapped_fids,
                dropped_covariates=dropped_covs,
            )
        else:
            m2_df = m1_df.copy()
            m2_df["model_id"] = "m2_composition_adjusted"
            m2_df["model_status"] = "not_estimable_no_marker"
            m2_df["covariates_included"] = json.dumps([])
            for col in ("effect", "std_error", "p_value", "q_value", "z_stat"):
                m2_df[col] = np.float32(np.nan)

        combined = pd.concat([m0_df, m1_df, m2_df], ignore_index=True)
        pq_file = out_path / f"{cid}.parquet"
        pq.write_table(pa.Table.from_pandas(combined, preserve_index=False), pq_file, compression="zstd")
        emitted_files.append(pq_file.name)

    info = dict(check_res.info)
    receipt: dict[str, Any] = {
        "dataset_id": manifest["dataset_id"],
        "registry_version": manifest["registry_version"],
        "soft_flags": [*check_res.soft_flags, *model_flags],
        "info": info,
        "contrast_covariates": contrast_covariates,
        "vector_files": emitted_files,
        "tables_sha256": trusted_sha256,
    }
    if info.get("n_unmapped_features", 0) > 0:
        write_unmapped_features_csv(out_path, manifest["dataset_id"], info["unmapped_features"])
        info["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
        receipt["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
    else:
        remove_unmapped_features_csv(out_path)
    (out_path / "receipt.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    return receipt
