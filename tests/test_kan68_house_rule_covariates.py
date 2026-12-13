"""KAN-68: house-rule covariates (batch, sex, depth) and explicit dropped_covariates declarations."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys

import numpy as np
import pandas as pd
import pytest
import statsmodels.api as sm
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import check_dataset_dir, check_dataset_tables, load_dataset_docs
from a4b.models import run_dataset_models
from a4b.registry import Registry
from a4b.schema_validator import load_and_validate

CONTRAST_ID = "SYN_68.c"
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
    contrast_extra: dict | None = None,
    manifest_extra: dict | None = None,
) -> Path:
    ds = tmp_path / "SYN_68"
    shutil.copytree(DEMO_DS, ds)
    (ds / "parse.py").write_text(SYN_PARSE, encoding="utf-8")
    shutil.rmtree(ds / "fixtures")
    (ds / "fixtures").mkdir()
    samples.to_csv(ds / "fixtures" / "samples.tsv", sep="\t", index=False)
    counts.rename_axis("feature_id").reset_index().to_csv(ds / "fixtures" / "counts.tsv", sep="\t", index=False)

    man = yaml.safe_load((DEMO_DS / "manifest.yaml").read_text(encoding="utf-8"))
    man.update(
        {
            "dataset_id": "SYN_68",
            "declared_scale": "log2_intensity",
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
    for key in ("donor_pool_id", "shared_control_group_id", "dropped_covariates"):
        cdoc.pop(key, None)
    cdoc.update(
        {
            "contrast_id": CONTRAST_ID,
            "dataset_id": "SYN_68",
            "case_value": "rapamycin",
            "reference_value": "vehicle",
            "composition_marker_column": "G000",
        }
    )
    if contrast_extra:
        cdoc.update(contrast_extra)
    for old_cf in (ds / "contrasts").glob("*.yaml"):
        old_cf.unlink()
    (ds / "contrasts" / "c.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return ds


def _make_balanced_data(seed: int = 7) -> tuple[pd.DataFrame, pd.DataFrame]:
    rng = np.random.default_rng(seed)
    n = 16
    sids = [f"S{i:02d}" for i in range(n)]
    treatment = ["rapamycin"] * 8 + ["vehicle"] * 8
    batch = [1, 1, 2, 2, 1, 1, 3, 3, 1, 1, 2, 2, 1, 1, 3, 3]
    sex = ["female", "male"] * 8
    depth = np.linspace(1.0e6, 2.5e6, n) + rng.normal(0.0, 5e4, n)
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "treatment": treatment,
            "batch": batch,
            "sex": sex,
            "depth": depth,
        }
    )

    is_case = np.array([1.0 if t == "rapamycin" else 0.0 for t in treatment])
    is_b2 = np.array([1.0 if b == 2 else 0.0 for b in batch])
    is_b3 = np.array([1.0 if b == 3 else 0.0 for b in batch])
    is_male = np.array([1.0 if sx == "male" else 0.0 for sx in sex])
    depth_z = (depth - depth.mean()) / depth.std()

    n_genes = 20
    mat = (
        8.0
        + rng.normal(0.0, 0.2, (n_genes, n))
        + 0.7 * is_b2[None, :]
        - 0.5 * is_b3[None, :]
        + 0.9 * is_male[None, :]
        + 0.4 * depth_z[None, :]
    )
    mat[1, :] += 1.25 * is_case
    mat[0, :] += 0.6 * is_case
    counts = pd.DataFrame(mat, index=[f"G{i:03d}" for i in range(n_genes)], columns=sids)
    return samples, counts


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"covariates": ["batch"]},
        {"covariates": []},
        {"dropped_covariates": ["sex"]},
        {"dropped_covariates": {"age": "not_measured"}},
        {"dropped_covariates": {"sex": ""}},
        {"dropped_covariates": {"sex": "   "}},
        {"dropped_covariates": {"batch": None}},
        {"dropped_covariates": {"depth": 123}},
        {"dropped_covariates": {"batch": "x"}},
        {"dropped_covariates": {"batch": "collinear_with_group:"}},
        {"dropped_covariates": {"batch": "other_reason: note"}},
    ],
)
def test_schema_and_checker_reject_free_covariates_and_invalid_drops(tmp_path: Path, bad_fields: dict) -> None:
    samples, counts = _make_balanced_data()
    ds = _build_synthetic_dataset(tmp_path, samples, counts, contrast_extra=bad_fields)

    cdoc = yaml.safe_load((ds / "contrasts" / "c.yaml").read_text(encoding="utf-8"))
    assert load_and_validate(cdoc, "contrast.schema.json", REPO_ROOT)

    static_res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=False)
    assert not static_res.passed
    assert any("SCHEMA[c.yaml]" in e for e in static_res.hard_errors)

    # Direct Python call to check_dataset_tables without schema pre-check also fails loudly.
    manifest = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    direct_res, _ = check_dataset_tables(manifest, [cdoc], samples, counts, Registry.load(REPO_ROOT))
    assert not direct_res.passed
    if bad_fields.get("dropped_covariates") in ({"sex": ""}, {"sex": "   "}):
        assert any("must be a non-empty reason string" in e for e in direct_res.hard_errors)


def test_house_rule_adjusts_batch_sex_depth_in_m1_and_m2(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    ds = _build_synthetic_dataset(tmp_path, samples, counts)
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)

    assert receipt["info"]["sample_contrast_covariates"][CONTRAST_ID] == {
        "included": ["batch", "sex", "depth"],
        "dropped": {},
    }
    assert receipt["contrast_covariates"][CONTRAST_ID] == {
        "included": ["batch", "sex", "depth"],
        "dropped": {},
    }

    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    m0 = obs[(obs["model_id"] == "m0_author") & (obs["feature_id"] == "G001")].iloc[0]
    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_id"] == "G001")].iloc[0]
    m2 = obs[(obs["model_id"] == "m2_composition_adjusted") & (obs["feature_id"] == "G001")].iloc[0]

    assert json.loads(m0["covariates_included"]) == []
    assert json.loads(m0["covariates_dropped"]) == {}
    assert json.loads(m1["covariates_included"]) == ["batch", "sex", "depth"]
    assert json.loads(m1["covariates_dropped"]) == {}
    assert json.loads(m2["covariates_included"]) == ["batch", "sex", "depth", "G000"]
    assert json.loads(m2["covariates_dropped"]) == {}

    # Verify m1 treats integer-coded batch as categorical dummies and adjusts for sex and depth exactly like statsmodels.
    X_ref = np.column_stack(
        [
            np.ones(len(samples)),
            (samples["treatment"] == "rapamycin").to_numpy(dtype=float),
            (samples["batch"] == 2).to_numpy(dtype=float),
            (samples["batch"] == 3).to_numpy(dtype=float),
            (samples["sex"] == "male").to_numpy(dtype=float),
            samples["depth"].to_numpy(dtype=float),
        ]
    )
    fit_ref = sm.OLS(counts.loc["G001", samples["sample_id"]].to_numpy(dtype=float), X_ref).fit()
    assert float(m1["effect"]) == pytest.approx(float(fit_ref.params[1]), rel=1e-5, abs=1e-5)
    assert float(m1["std_error"]) == pytest.approx(float(fit_ref.bse[1]), rel=1e-5, abs=1e-5)
    assert float(m1["p_value"]) == pytest.approx(float(fit_ref.pvalues[1]), rel=1e-5, abs=1e-6)


def test_declared_dropped_covariate_excludes_it_and_records_reason(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    samples["sex"] = samples["treatment"].map({"rapamycin": "female", "vehicle": "male"})

    # Without dropped_covariates, sex collinearity triggers batch_collinear flag and makes m1/m2 not_estimable.
    ds_raw = _build_synthetic_dataset(tmp_path / "raw", samples, counts)
    rec_raw = run_dataset_models(ds_raw, tmp_path / "out_raw", repo_root=REPO_ROOT, execute_untrusted=True)
    assert any("batch_collinear (sex is 100% confounded with treatment" in f for f in rec_raw["soft_flags"])
    assert any("confounded_with_contrast (sex is 100% confounded with treatment" in f for f in rec_raw["soft_flags"])
    obs_raw = pd.read_parquet(tmp_path / "out_raw" / f"{CONTRAST_ID}.parquet")
    assert set(obs_raw.loc[obs_raw["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"collinear_not_estimable"}
    assert set(obs_raw.loc[obs_raw["model_id"] == "m1_replicate_adjusted", "covariates_included"]) == {"[]"}

    # With explicit dropped_covariates, sex is excluded, batch and depth remain adjusted, and reason is recorded.
    reason = "collinear_with_group: 100% confounded with treatment arm"
    ds_drop = _build_synthetic_dataset(
        tmp_path / "drop",
        samples,
        counts,
        contrast_extra={"dropped_covariates": {"sex": reason}},
    )
    rec_drop = run_dataset_models(ds_drop, tmp_path / "out_drop", repo_root=REPO_ROOT, execute_untrusted=True)

    assert rec_drop["contrast_covariates"][CONTRAST_ID] == {
        "included": ["batch", "depth"],
        "dropped": {"sex": reason},
    }
    assert any(f"design_note[{CONTRAST_ID}]: dropped_covariate (sex: {reason})" == f for f in rec_drop["soft_flags"])
    assert not any("batch_collinear" in f for f in rec_drop["soft_flags"])
    assert any("confounded_with_contrast (sex is 100% confounded with treatment" in f for f in rec_drop["soft_flags"])

    obs_drop = pd.read_parquet(tmp_path / "out_drop" / f"{CONTRAST_ID}.parquet")
    m1 = obs_drop[obs_drop["model_id"] == "m1_replicate_adjusted"]
    m2 = obs_drop[obs_drop["model_id"] == "m2_composition_adjusted"]
    assert set(m1["model_status"]) == {"estimable"}
    assert set(m2.loc[m2["feature_id"] != "G000", "model_status"]) == {"estimable"}
    assert set(m2.loc[m2["feature_id"] == "G000", "model_status"]) == {"not_estimable_adjusted_marker"}
    assert json.loads(m1["covariates_included"].iloc[0]) == ["batch", "depth"]
    assert json.loads(m1["covariates_dropped"].iloc[0]) == {"sex": reason}
    m2_g1 = m2[m2["feature_id"] == "G001"].iloc[0]
    assert json.loads(m2_g1["covariates_included"]) == ["batch", "depth", "G000"]
    assert json.loads(m2_g1["covariates_dropped"]) == {"sex": reason}


def test_constant_all_missing_and_declared_incomplete_covariates(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    samples["batch"] = "B1"  # constant across all samples
    samples["depth"] = np.nan  # all-missing
    samples.loc[1, "sex"] = "unknown"  # partly missing, declared below

    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        counts,
        contrast_extra={"dropped_covariates": {"sex": "incomplete: 1 of 16 unknown"}},
    )
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)

    cov_meta = receipt["contrast_covariates"][CONTRAST_ID]
    assert cov_meta["included"] == []
    assert cov_meta["dropped"] == {
        "batch": "constant: single unique value in contrast",
        "sex": "incomplete: 1 of 16 unknown",
        "depth": "not_measured: all values missing in contrast",
    }
    assert any("depth_incomplete (16 of 16" in f for f in receipt["soft_flags"])
    assert any("sex_incomplete (1 of 16" in f for f in receipt["soft_flags"])

    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"]
    assert set(m1["model_status"]) == {"estimable"}
    assert json.loads(m1["covariates_included"].iloc[0]) == []
    assert json.loads(m1["covariates_dropped"].iloc[0]) == cov_meta["dropped"]


@pytest.mark.parametrize("cov, bad_val", [("batch", np.nan), ("batch", "   "), ("sex", "unknown"), ("depth", np.nan)])
def test_partly_missing_covariate_without_declaration_fails_loudly(tmp_path: Path, cov: str, bad_val) -> None:
    samples, counts = _make_balanced_data()
    if cov == "batch":
        samples["batch"] = samples["batch"].astype(object)
    samples.loc[3, cov] = bad_val
    ds = _build_synthetic_dataset(tmp_path, samples, counts)

    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any(f"house covariate '{cov}' is partly missing" in e for e in res.hard_errors), res.hard_errors


def test_partly_missing_constant_batch_also_fails_without_declaration(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    samples["batch"] = "B1"
    samples.loc[2, "batch"] = np.nan
    ds = _build_synthetic_dataset(tmp_path, samples, counts)
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any("house covariate 'batch' is partly missing" in e for e in res.hard_errors)


@pytest.mark.parametrize(
    "setup_kind, dropped, expected_err",
    [
        ("balanced", {"batch": "collinear_with_group: x"}, "estimable and not collinear"),
        ("balanced", {"batch": "not_measured: x"}, "valid 'batch' values"),
        ("balanced", {"batch": "constant: x"}, "distinct values in contrast"),
        ("balanced", {"batch": "incomplete: x"}, "complete across all"),
        ("absent_depth", {"depth": "constant"}, "absent from samples_df"),
        ("all_na_depth", {"depth": "constant"}, "all values of 'depth' are missing"),
        ("partly_na_batch", {"batch": "constant"}, "partly missing"),
        ("constant_batch", {"batch": "collinear_with_group"}, "constant in contrast"),
    ],
)
def test_declared_drop_reason_verified_against_sample_data(
    tmp_path: Path, setup_kind: str, dropped: dict[str, str], expected_err: str
) -> None:
    samples, counts = _make_balanced_data()
    if setup_kind == "absent_depth":
        samples = samples.drop(columns=["depth"])
    elif setup_kind == "all_na_depth":
        samples["depth"] = np.nan
    elif setup_kind == "partly_na_batch":
        samples.loc[0, "batch"] = np.nan
    elif setup_kind == "constant_batch":
        samples["batch"] = "B1"

    ds = _build_synthetic_dataset(tmp_path, samples, counts, contrast_extra={"dropped_covariates": dropped})
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any(expected_err in e for e in res.hard_errors), res.hard_errors


def test_valid_declared_drops_for_absent_and_constant_covariates_pass(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    samples = samples.drop(columns=["depth"])
    samples["batch"] = "B1"
    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        counts,
        contrast_extra={
            "dropped_covariates": {
                "depth": "not_measured: depth not collected",
                "batch": "constant: single sequencing batch",
            }
        },
    )
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert res.passed, res.hard_errors
    assert res.info["sample_contrast_covariates"][CONTRAST_ID] == {
        "included": ["sex"],
        "dropped": {
            "batch": "constant: single sequencing batch",
            "depth": "not_measured: depth not collected",
        },
    }


@pytest.mark.parametrize("bad_col", ["Batch", " batch", "BATCH ", "Depth", " depth", "DEPTH "])
def test_misspelled_batch_or_depth_column_refused(tmp_path: Path, bad_col: str) -> None:
    samples, counts = _make_balanced_data()
    base = "batch" if bad_col.strip().lower() == "batch" else "depth"
    samples = samples.rename(columns={base: bad_col})
    ds = _build_synthetic_dataset(tmp_path, samples, counts)
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any(f"samples_df column '{bad_col}' must be named exactly '{base}'" in e for e in res.hard_errors)


def test_absent_house_columns_recorded_explicitly_in_receipt_and_parquet(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    samples = samples.drop(columns=["batch", "depth"])
    ds = _build_synthetic_dataset(tmp_path, samples, counts)
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)

    expected = {
        "included": ["sex"],
        "dropped": {
            "batch": "not_measured: no column in sample table",
            "depth": "not_measured: no column in sample table",
        },
    }
    assert receipt["info"]["sample_contrast_covariates"][CONTRAST_ID] == expected
    assert receipt["contrast_covariates"][CONTRAST_ID] == expected
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"]
    assert json.loads(m1["covariates_dropped"].iloc[0]) == expected["dropped"]


@pytest.mark.parametrize("bad_depth", ["not_a_number", -10.0, np.inf, -np.inf])
def test_invalid_or_negative_depth_fails_checker_once_and_checks_non_contrast_samples(
    tmp_path: Path, bad_depth
) -> None:
    samples, counts = _make_balanced_data()
    samples["depth"] = samples["depth"].astype(object)
    samples.loc[2, "depth"] = bad_depth
    ds = _build_synthetic_dataset(tmp_path / "in_contrast", samples, counts)
    res, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res.passed
    depth_errs = [e for e in res.hard_errors if "column 'depth'" in e]
    assert len(depth_errs) == 1, res.hard_errors

    # Also test bad depth in a sample outside the contrast (kills dataset-level depth parse mutant p03 and p02).
    samples2, counts2 = _make_balanced_data()
    extra = samples2.iloc[[0]].copy()
    extra["sample_id"] = "S_OUTSIDE"
    extra["replicate_unit_id"] = "S_OUTSIDE"
    extra["treatment"] = "third_arm"
    extra["depth"] = bad_depth
    samples2 = pd.concat([samples2, extra], ignore_index=True)
    counts2 = counts2.copy()
    counts2["S_OUTSIDE"] = counts2["S00"]
    ds2 = _build_synthetic_dataset(tmp_path / "outside", samples2, counts2)
    res2, _ = check_dataset_dir(ds2, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res2.passed
    assert any("S_OUTSIDE" in e and "column 'depth'" in e for e in res2.hard_errors), res2.hard_errors


def test_boolean_depth_fails_checker_loudly(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    ds = _build_synthetic_dataset(tmp_path / "bool_col", samples.assign(depth=True), counts)
    res_tsv, _ = check_dataset_dir(ds, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res_tsv.passed
    assert any("must be numeric, got boolean" in e for e in res_tsv.hard_errors), res_tsv.hard_errors

    # Direct DataFrame check with mixed float + Python bool in a single cell.
    s_mix = samples.copy()
    s_mix["depth"] = s_mix["depth"].astype(object)
    s_mix.loc[4, "depth"] = False
    manifest = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    cdoc = yaml.safe_load((ds / "contrasts" / "c.yaml").read_text(encoding="utf-8"))
    res_tbl, _ = check_dataset_tables(manifest, [cdoc], s_mix, counts, Registry.load(REPO_ROOT))
    assert not res_tbl.passed
    assert any("must be numeric, got boolean" in e for e in res_tbl.hard_errors)


def test_depth_collinearity_and_joint_collinearity_flags(tmp_path: Path) -> None:
    # Individual depth collinearity (kills k02).
    s_depth, c_depth = _make_balanced_data()
    s_depth["depth"] = np.where(s_depth["treatment"] == "rapamycin", 1.0e6, 2.0e6)
    ds_d = _build_synthetic_dataset(tmp_path / "dcol", s_depth, c_depth)
    rec_d = run_dataset_models(ds_d, tmp_path / "out_d", repo_root=REPO_ROOT, execute_untrusted=True)
    assert any("batch_collinear (depth is 100% confounded with treatment" in f for f in rec_d["soft_flags"])
    obs_d = pd.read_parquet(tmp_path / "out_d" / f"{CONTRAST_ID}.parquet")
    m1_d = obs_d[obs_d["model_id"] == "m1_replicate_adjusted"]
    assert set(m1_d["model_status"]) == {"collinear_not_estimable"}
    assert set(m1_d["covariates_included"]) == {"[]"}

    # Joint batch + sex collinearity when neither is individually confounded with treatment (kills k03).
    s_joint, c_joint = _make_balanced_data()
    s_joint["batch"] = np.where(s_joint["sex"] == "male", 2, 1)
    ds_j = _build_synthetic_dataset(tmp_path / "jcol", s_joint, c_joint)
    rec_j = run_dataset_models(ds_j, tmp_path / "out_j", repo_root=REPO_ROOT, execute_untrusted=True)
    assert any("batch_collinear (batch, sex, depth are collinear with treatment" in f for f in rec_j["soft_flags"])
    obs_j = pd.read_parquet(tmp_path / "out_j" / f"{CONTRAST_ID}.parquet")
    assert set(obs_j.loc[obs_j["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"collinear_not_estimable"}


def test_insufficient_df_emits_flag_and_writes_empty_covariates_included(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    keep = ["S00", "S02", "S06", "S08", "S10", "S14"]  # 3v3, 3 batch levels + sex + depth -> p=6 for n=6
    samples = samples[samples["sample_id"].isin(keep)].reset_index(drop=True)
    counts = counts[keep]
    ds = _build_synthetic_dataset(tmp_path, samples, counts)
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)

    assert any(f.startswith(f"design_flag[{CONTRAST_ID}]: insufficient_df") for f in receipt["soft_flags"])
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"]
    m2 = obs[obs["model_id"] == "m2_composition_adjusted"]
    assert set(m1["model_status"]) == {"insufficient_df_not_estimable"}
    assert set(m2["model_status"]) == {"insufficient_df_not_estimable"}
    assert (m1["covariates_included"] == "[]").all()
    assert (m2["covariates_included"] == "[]").all()


def test_lane_level_depth_is_summed_in_pseudobulk_and_varying_batch_fails(tmp_path: Path) -> None:
    units, _ = _make_balanced_data()
    rng = np.random.default_rng(19)
    rows = []
    for _, u in units.iterrows():
        for lane, frac in (("L1", 0.2), ("L2", 0.8)):
            r = u.copy()
            r["sample_id"] = f"{u['sample_id']}_{lane}"
            r["replicate_unit_id"] = u["sample_id"]
            r["depth"] = float(u["depth"]) * frac * (1.0 + 0.3 * rng.random())
            rows.append(r)
    lanes = pd.DataFrame(rows).reset_index(drop=True)
    mat = pd.DataFrame(
        rng.poisson(50, (20, len(lanes))),
        index=[f"G{i:03d}" for i in range(20)],
        columns=lanes["sample_id"],
    )
    ds = _build_synthetic_dataset(
        tmp_path / "lanes",
        lanes,
        mat,
        manifest_extra={"declared_scale": "raw_counts"},
    )
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    m1_row = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_id"] == "G001")].iloc[0]
    assert m1_row["model_status"] == "estimable"

    # Recompute exact unit-level normalized log2(counts/size_factor + 1) and OLS with summed lane depth.
    from a4b.sdk import pseudobulk
    from a4b.models import _contrast_normalization, _normalize_for_contrast

    rep_raw, rep_meta = pseudobulk(mat, lanes, replicate_col="replicate_unit_id", agg="sum")
    expected_depth = lanes.groupby("replicate_unit_id", sort=False)["depth"].sum()
    np.testing.assert_allclose(
        rep_meta.set_index("replicate_unit_id")["depth"].reindex(expected_depth.index).to_numpy(dtype=float),
        expected_depth.to_numpy(dtype=float),
    )
    norm = _contrast_normalization(rep_raw, rep_meta, "treatment", "rapamycin", "vehicle", "raw_counts")
    rep_expr = _normalize_for_contrast(rep_raw, "raw_counts", norm)
    X_ref = np.column_stack(
        [
            np.ones(len(rep_meta)),
            (rep_meta["treatment"] == "rapamycin").to_numpy(dtype=float),
            (rep_meta["batch"] == 2).to_numpy(dtype=float),
            (rep_meta["batch"] == 3).to_numpy(dtype=float),
            (rep_meta["sex"] == "male").to_numpy(dtype=float),
            rep_meta["depth"].to_numpy(dtype=float),
        ]
    )
    fit_ref = sm.OLS(rep_expr.loc["G001", rep_meta["sample_id"]].to_numpy(dtype=float), X_ref).fit()
    assert float(m1_row["effect"]) == pytest.approx(float(fit_ref.params[1]), rel=1e-5, abs=1e-5)
    assert float(m1_row["p_value"]) == pytest.approx(float(fit_ref.pvalues[1]), rel=1e-5, abs=1e-6)
    assert receipt["contrast_covariates"][CONTRAST_ID]["included"] == ["batch", "sex", "depth"]

    # Varying batch across lanes of the same replicate unit must fail loudly.
    bad_lanes = lanes.copy()
    bad_lanes.loc[0, "batch"] = 3
    ds_bad = _build_synthetic_dataset(
        tmp_path / "bad_lanes",
        bad_lanes,
        mat,
        manifest_extra={"declared_scale": "raw_counts"},
    )
    res_bad, _ = check_dataset_dir(ds_bad, repo_root=REPO_ROOT, execute_untrusted=True)
    assert not res_bad.passed
    assert any("column 'batch' varies across lanes of replicate_unit_id" in e for e in res_bad.hard_errors)


def test_sample_level_drop_carried_to_unit_level(tmp_path: Path) -> None:
    """Constant lane depth across mixed 1-lane and 2-lane units stays dropped at unit level (kills m03)."""
    units, _ = _make_balanced_data()
    rng = np.random.default_rng(23)
    rows = []
    for idx, u in units.iterrows():
        n_lanes = 2 if idx % 2 == 0 else 1
        for k in range(n_lanes):
            r = u.copy()
            r["sample_id"] = f"{u['sample_id']}_L{k + 1}"
            r["replicate_unit_id"] = u["sample_id"]
            r["depth"] = 1.0e6
            rows.append(r)
    lanes = pd.DataFrame(rows).reset_index(drop=True)
    mat = pd.DataFrame(
        rng.poisson(50, (20, len(lanes))),
        index=[f"G{i:03d}" for i in range(20)],
        columns=lanes["sample_id"],
    )
    ds = _build_synthetic_dataset(
        tmp_path,
        lanes,
        mat,
        manifest_extra={"declared_scale": "raw_counts"},
    )
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)
    assert receipt["info"]["sample_contrast_covariates"][CONTRAST_ID]["dropped"] == {
        "depth": "constant: single unique value in contrast"
    }
    assert receipt["contrast_covariates"][CONTRAST_ID]["dropped"] == {
        "depth": "constant: single unique value in contrast"
    }
    assert "depth" not in receipt["contrast_covariates"][CONTRAST_ID]["included"]


def test_group_column_equal_to_house_covariate_is_not_adjusted(tmp_path: Path) -> None:
    samples, counts = _make_balanced_data()
    ds = _build_synthetic_dataset(
        tmp_path,
        samples,
        counts,
        contrast_extra={"group_column": "sex", "case_value": "male", "reference_value": "female"},
    )
    out = tmp_path / "out"
    receipt = run_dataset_models(ds, out, repo_root=REPO_ROOT, execute_untrusted=True)

    assert receipt["contrast_covariates"][CONTRAST_ID] == {
        "included": ["batch", "depth"],
        "dropped": {"sex": "collinear_with_group: is contrast group_column 'sex'"},
    }
    obs = pd.read_parquet(out / f"{CONTRAST_ID}.parquet")
    assert set(obs.loc[obs["model_id"] == "m1_replicate_adjusted", "model_status"]) == {"estimable"}


def test_repo_demo_and_gse229552_contrasts_pass_house_rule_validation() -> None:
    demo_res, _ = check_dataset_dir(DEMO_DS, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert demo_res.passed, demo_res.hard_errors
    assert demo_res.info["sample_contrast_covariates"] == {
        "GSE_DEMO_01.rapa_vs_veh_liver": {
            "included": ["batch", "sex"],
            "dropped": {"depth": "not_measured: no column in sample table"},
        }
    }

    gse229552 = REPO_ROOT / "datasets" / "GSE229552"
    _, gse_contrasts, gse_errs = load_dataset_docs(gse229552, REPO_ROOT)
    assert gse_errs == []
    assert "dropped_covariates" in gse_contrasts[0] and "sex" in gse_contrasts[0]["dropped_covariates"]
    gse_res, _ = check_dataset_dir(gse229552, repo_root=REPO_ROOT, static_only=True)
    assert gse_res.passed, gse_res.hard_errors
