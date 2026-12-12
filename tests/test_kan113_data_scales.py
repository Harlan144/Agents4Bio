"""KAN-113: per-scale validation, dispersion/total checks across scales, and proteomics log2_intensity + hurdle_proteomics."""

from __future__ import annotations

import csv
import hashlib
import json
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
DEMO_ROOT = REPO_ROOT / "examples"
DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import check_dataset_dir, check_dataset_tables, hash_tables, load_dataset_docs, parse_dataset_to_tables  # noqa: E402
from a4b.models import LOW_N_STATUS, _contrast_normalization, _normalize_for_contrast, _run_panel_model, run_dataset_models, run_models_from_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_validator import load_and_validate  # noqa: E402
from a4b.sdk import survival_matrix  # noqa: E402

ALL_SCALES = (
    "raw_counts",
    "normalized_counts",
    "tpm",
    "cpm",
    "log2_intensity",
    "summary_statistics",
    "phenotype_measurements",
    "time_to_event",
)

PARSE_PY = """from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "samples.tsv")
    mat_df = sdk.read_tsv(input_dir, "matrix.tsv").set_index("feature_id")
    return samples_df, mat_df
"""


def _base_manifest(scale: str, n_samples: int, *, exclusions: list[dict[str, str]] | None = None) -> dict:
    return {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "SYN_113",
        "taxon": "NCBITaxon:10090",
        "modality": "OBI:0000615" if scale == "log2_intensity" else "OBI:0001271",
        "declared_scale": scale,
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "paper_text",
        "expected_sample_count": n_samples + len(exclusions or []),
        "sources": [{"url": None, "local_name": "matrix.tsv", "sha256": "0" * 64, "bytes": 1}],
        "exclusions": exclusions or [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }


def _base_contrast(*, variable_type: str = "two_group", extra: dict | None = None) -> dict:
    doc = {
        "schema_version": "0.1",
        "contrast_id": "SYN_113.c1",
        "dataset_id": "SYN_113",
        "question_title": "Synthetic contrast for KAN-113",
        "variable": {"kind": "drug", "target": "UNRESOLVED:compound"},
        "variable_type": variable_type,
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "control",
        "unit_of_replication": "animal",
        "context": {"taxon": "NCBITaxon:10090", "anatomy": "UBERON:0002107", "model_system": "animal_in_vivo"},
    }
    if extra:
        doc.update(extra)
    return doc


def _samples(n_per_arm: int = 4, *, include_covariates: bool = False) -> pd.DataFrame:
    sids = [f"C{i}" for i in range(n_per_arm)] + [f"R{i}" for i in range(n_per_arm)]
    df = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": sids,
            "treatment": ["treated"] * n_per_arm + ["control"] * n_per_arm,
        }
    )
    if include_covariates:
        df["batch"] = (["b1", "b2"] * ((2 * n_per_arm + 1) // 2))[: 2 * n_per_arm]
        df["sex"] = (["female", "male"] * ((2 * n_per_arm + 1) // 2))[: 2 * n_per_arm]
    return df


def _matrix_for_scale(scale: str, samples: pd.DataFrame, *, n_features: int = 30, case_mult: float = 1.0) -> pd.DataFrame:
    sids = list(samples["sample_id"])
    if scale == "time_to_event":
        s_surv = samples.assign(
            time=[float(i + 1) for i in range(len(sids))],
            event=[1 if i % 2 == 0 else 0 for i in range(len(sids))],
        )
        return survival_matrix(s_surv)

    rng = np.random.default_rng(113)
    fids = [f"UNRESOLVED:feat_{i:03d}" for i in range(n_features)]
    is_case = np.array([1.0 if g == "treated" else 0.0 for g in samples["treatment"]])
    if scale == "raw_counts":
        base = rng.integers(50, 500, size=(n_features, len(sids))).astype(float)
        data = np.round(base * np.where(is_case[None, :] > 0.5, case_mult, 1.0))
    elif scale in {"normalized_counts", "tpm", "cpm"}:
        base = rng.uniform(10.0, 400.0, size=(n_features, len(sids))) + 0.37
        data = base * np.where(is_case[None, :] > 0.5, case_mult, 1.0)
    else:
        data = rng.normal(0.0, 1.5, size=(n_features, len(sids)))
        data[0, :] += 1.5 * is_case
    return pd.DataFrame(data, index=fids, columns=sids)


def _write_dataset(
    root: Path,
    samples: pd.DataFrame,
    matrix: pd.DataFrame,
    *,
    scale: str,
    contrast_extra: dict | None = None,
    manifest_extra: dict | None = None,
    input_subdir: str = "fixtures",
) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    for shared in ("registry", "schema", "concepts", "signatures"):
        dst = root / shared
        if not dst.exists():
            dst.symlink_to((REPO_ROOT / shared).resolve())

    ds = root / "datasets" / "SYN_113"
    data_dir = ds / input_subdir if input_subdir == "fixtures" else root / input_subdir
    data_dir.mkdir(parents=True, exist_ok=True)
    (ds / "contrasts").mkdir(parents=True, exist_ok=True)
    (ds / "parse.py").write_text(PARSE_PY, encoding="utf-8")

    samples.to_csv(data_dir / "samples.tsv", sep="\t", index=False)
    matrix.rename_axis("feature_id").reset_index().to_csv(data_dir / "matrix.tsv", sep="\t", index=False)

    man = _base_manifest(scale, len(samples))
    if manifest_extra:
        man.update(manifest_extra)
    man["sources"] = [
        {
            "url": None,
            "local_name": name,
            "sha256": hashlib.sha256((data_dir / name).read_bytes()).hexdigest(),
            "bytes": (data_dir / name).stat().st_size,
        }
        for name in ("samples.tsv", "matrix.tsv")
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")

    vtype = "survival" if scale == "time_to_event" else "two_group"
    cdoc = _base_contrast(variable_type=vtype, extra=contrast_extra)
    (ds / "contrasts" / "c1.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    return ds, data_dir


def test_schema_enum_and_all_eight_scales_pass_without_scale_check_not_run() -> None:
    schema = json.loads((REPO_ROOT / "schema" / "v0.1" / "dataset_manifest.schema.json").read_text(encoding="utf-8"))
    assert tuple(schema["properties"]["declared_scale"]["enum"]) == ALL_SCALES

    reg = Registry.load(REPO_ROOT)
    samples = _samples(4)
    for scale in ALL_SCALES:
        man = _base_manifest(scale, len(samples))
        assert load_and_validate(man, "dataset_manifest.schema.json", REPO_ROOT) == []
        vtype = "survival" if scale == "time_to_event" else "two_group"
        cdoc = _base_contrast(variable_type=vtype)
        s_in = samples
        if scale == "time_to_event":
            s_in = samples.assign(time=[float(i + 1) for i in range(len(samples))], event=[1, 0, 1, 0, 1, 0, 1, 0])
        mat = _matrix_for_scale(scale, s_in)
        res, _ = check_dataset_tables(man, [cdoc], s_in, mat, reg)
        assert res.passed, (scale, res.hard_errors)
        assert not any(e.startswith("not_run: scale_check") for e in res.not_run), (scale, res.not_run)

    bad_man = _base_manifest("tpm", len(samples))
    bad_man["declared_scale"] = "fpkm"
    assert load_and_validate(bad_man, "dataset_manifest.schema.json", REPO_ROOT) != []


@pytest.mark.parametrize("scale", ["raw_counts", "normalized_counts", "tpm", "cpm"])
def test_non_negative_and_infinite_checks_fail_loudly_on_count_and_expression_scales(scale: str) -> None:
    reg = Registry.load(REPO_ROOT)
    samples = _samples(4)
    cdoc = _base_contrast()
    mat = _matrix_for_scale(scale, samples)

    neg = mat.copy()
    neg.iloc[0, 0] = -0.25 if scale != "raw_counts" else -1.0
    res_neg, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, neg, reg)
    assert not res_neg.passed
    assert any(f"Scale check failed: {scale} contains negative values" in e for e in res_neg.hard_errors)

    inf_df = mat.copy()
    inf_df.iloc[1, 1] = np.inf
    res_inf, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, inf_df, reg)
    assert not res_inf.passed
    assert any(f"Scale check failed: {scale} contains infinite values" in e for e in res_inf.hard_errors)

    all_nan = mat.copy()
    all_nan.iloc[:, 0] = np.nan
    res_nan, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, all_nan, reg)
    assert not res_nan.passed
    assert any(f"Scale check failed: {scale} samples with no finite values" in e for e in res_nan.hard_errors)

    if scale in {"normalized_counts", "tpm", "cpm"}:
        all_zero = mat.copy()
        all_zero.iloc[:, 0] = 0.0
        res_zero, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, all_zero, reg)
        assert not res_zero.passed
        assert any(f"Scale check failed: {scale} samples with all values zero" in e for e in res_zero.hard_errors)


def test_raw_counts_specific_and_tpm_cpm_non_1e6_subset_boundaries() -> None:
    reg = Registry.load(REPO_ROOT)
    samples = _samples(4)
    cdoc = _base_contrast()

    # raw_counts refuses non-integer floats (even at >1e5 magnitude via rtol=0.0), NaN cells, and soft-flags <25 features
    non_int = _matrix_for_scale("raw_counts", samples, n_features=10)
    non_int.iloc[0, 0] = 200000.4
    res_raw, _ = check_dataset_tables(_base_manifest("raw_counts", len(samples)), [cdoc], samples, non_int, reg)
    assert not res_raw.passed
    assert any("non-integer floats" in e for e in res_raw.hard_errors)
    assert any("small_feature_panel: only 10 features in raw_counts" in f for f in res_raw.soft_flags)

    nan_raw = _matrix_for_scale("raw_counts", samples, n_features=30)
    nan_raw.iloc[0, 0] = np.nan
    res_raw_nan, _ = check_dataset_tables(_base_manifest("raw_counts", len(samples)), [cdoc], samples, nan_raw, reg)
    assert not res_raw_nan.passed
    assert any("raw_counts contains missing (NaN) values" in e for e in res_raw_nan.hard_errors)

    # tpm/cpm allow curated subset panels whose column sums are != 1e6, while normalized_counts/tpm/cpm refuse all-integers
    for scale in ("tpm", "cpm"):
        sub_mat = _matrix_for_scale(scale, samples, n_features=12)
        assert (sub_mat.sum(axis=0) < 1e5).all()
        res_sub, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, sub_mat, reg)
        assert res_sub.passed, res_sub.hard_errors
        assert not any("suspected_log_scale" in f for f in res_sub.soft_flags)

    int_counts = _matrix_for_scale("raw_counts", samples, n_features=30)
    for scale in ("normalized_counts", "tpm", "cpm"):
        res_int, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, int_counts, reg)
        assert not res_int.passed
        assert any("looks like raw counts" in e for e in res_int.hard_errors)

    # Large-panel (>=1000 features) log2-transformed values declared tpm/cpm/normalized_counts trigger suspected_log_scale soft flag
    rng = np.random.default_rng(1133)
    big_tpm = rng.lognormal(3.0, 2.0, size=(1200, len(samples)))
    big_tpm = big_tpm / big_tpm.sum(axis=0) * 1e6
    big_tpm_df = pd.DataFrame(big_tpm, index=[f"UNRESOLVED:g_{i:04d}" for i in range(1200)], columns=list(samples["sample_id"]))
    big_log_df = np.log2(big_tpm_df + 1.0)
    for scale in ("normalized_counts", "tpm", "cpm"):
        res_log, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, big_log_df, reg)
        assert res_log.passed
        assert any(f"suspected_log_scale: {scale}" in f for f in res_log.soft_flags), res_log.soft_flags
        res_lin, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, big_tpm_df, reg)
        assert res_lin.passed
        assert not any("suspected_log_scale" in f for f in res_lin.soft_flags)


@pytest.mark.parametrize("scale", ["log2_intensity", "phenotype_measurements", "summary_statistics"])
def test_signed_scales_allow_negative_zero_and_nan_but_refuse_inf_and_empty_samples(scale: str) -> None:
    reg = Registry.load(REPO_ROOT)
    samples = _samples(4)
    cdoc = _base_contrast()
    mat = pd.DataFrame(
        [
            [-3.5, -1.2, 0.0, 2.4, -0.5, 0.0, np.nan, 1.1],
            [0.0, np.nan, -2.1, 1.0, 3.3, -1.7, 0.2, -0.8],
        ],
        index=["UNRESOLVED:kan113_readout_1", "UNRESOLVED:kan113_readout_2"],
        columns=list(samples["sample_id"]),
    )
    res_ok, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, mat, reg)
    assert res_ok.passed, res_ok.hard_errors

    bad_inf = mat.copy()
    bad_inf.iloc[0, 1] = -np.inf
    res_inf, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, bad_inf, reg)
    assert not res_inf.passed
    assert any(f"Scale check failed: {scale} contains infinite values" in e for e in res_inf.hard_errors)

    bad_empty = mat.copy()
    bad_empty.iloc[:, 0] = np.nan
    res_empty, _ = check_dataset_tables(_base_manifest(scale, len(samples)), [cdoc], samples, bad_empty, reg)
    assert not res_empty.passed
    assert any(f"Scale check failed: {scale} samples with no finite values" in e for e in res_empty.hard_errors)


def test_log2_intensity_refuses_linear_values_and_flags_zero_for_missing() -> None:
    reg = Registry.load(REPO_ROOT)
    samples = _samples(4)
    cdoc = _base_contrast()
    rng = np.random.default_rng(1131)
    log2_vals = rng.normal(25.0, 2.0, size=(30, len(samples)))
    log2_df = pd.DataFrame(log2_vals, index=[f"UNRESOLVED:p_{i:02d}" for i in range(30)], columns=list(samples["sample_id"]))

    res_ok, _ = check_dataset_tables(_base_manifest("log2_intensity", len(samples)), [cdoc], samples, log2_df, reg)
    assert res_ok.passed, res_ok.hard_errors
    assert not any("suspected_zero_for_missing" in f for f in res_ok.soft_flags)

    boundary_ok = log2_df.copy()
    boundary_ok.iloc[0, 0] = 64.0
    res_64, _ = check_dataset_tables(_base_manifest("log2_intensity", len(samples)), [cdoc], samples, boundary_ok, reg)
    assert res_64.passed, res_64.hard_errors

    linear_df = 2.0 ** log2_df
    res_lin, _ = check_dataset_tables(_base_manifest("log2_intensity", len(samples)), [cdoc], samples, linear_df, reg)
    assert not res_lin.passed
    assert any("values > 64" in e for e in res_lin.hard_errors)

    over_64 = log2_df.copy()
    over_64.iloc[0, 0] = 64.1
    res_641, _ = check_dataset_tables(_base_manifest("log2_intensity", len(samples)), [cdoc], samples, over_64, reg)
    assert not res_641.passed
    assert any("values > 64" in e for e in res_641.hard_errors)

    zero_for_missing = log2_df.copy()
    zero_for_missing.iloc[:10, :] = 0.0
    res_zero_flag, _ = check_dataset_tables(_base_manifest("log2_intensity", len(samples)), [cdoc], samples, zero_for_missing, reg)
    assert res_zero_flag.passed, res_zero_flag.hard_errors
    assert any("suspected_zero_for_missing" in f for f in res_zero_flag.soft_flags)


def test_time_to_event_rejects_inf_empty_sample_and_missing_survival_contrast() -> None:
    reg = Registry.load(REPO_ROOT)
    samples = _samples(4).assign(time=[1.0, 2.0, 3.0, 4.0, 2.0, 3.0, 4.0, 5.0], event=[1, 0, 1, 0, 1, 0, 1, 0])
    mat = survival_matrix(samples)
    surv_c = _base_contrast(variable_type="survival")

    inf_mat = mat.copy()
    inf_mat.iloc[0, 0] = np.inf
    res_inf, _ = check_dataset_tables(_base_manifest("time_to_event", len(samples)), [surv_c], samples, inf_mat, reg)
    assert not res_inf.passed
    assert any("Scale check failed: time_to_event contains infinite values" in e for e in res_inf.hard_errors)

    empty_mat = pd.DataFrame(np.nan, index=["UNRESOLVED:aux"], columns=list(samples["sample_id"]))
    res_empty, _ = check_dataset_tables(_base_manifest("time_to_event", len(samples)), [surv_c], samples, empty_mat, reg)
    assert not res_empty.passed
    assert any("Scale check failed: time_to_event samples with no finite values" in e for e in res_empty.hard_errors)

    res_no_surv, _ = check_dataset_tables(
        _base_manifest("time_to_event", len(samples)), [_base_contrast(variable_type="two_group")], samples, mat, reg
    )
    assert not res_no_surv.passed
    assert any("declared_scale is 'time_to_event' but no contrast has variable_type 'survival'" in e for e in res_no_surv.hard_errors)


def test_dispersion_clone_check_and_stem_check_across_scales() -> None:
    reg = Registry.load(REPO_ROOT)
    samples = _samples(4)

    # Stem check catches undeclared technical suffixes on non-raw_counts scales too
    stem_samples = samples.copy()
    stem_samples.loc[0, "sample_id"] = "M01_L1"
    stem_samples.loc[0, "replicate_unit_id"] = "M01_L1"
    stem_samples.loc[1, "sample_id"] = "M01_L2"
    stem_samples.loc[1, "replicate_unit_id"] = "M01_L2"
    for scale in ("raw_counts", "normalized_counts", "tpm", "cpm", "log2_intensity"):
        mat = _matrix_for_scale(scale, stem_samples)
        res_stem, _ = check_dataset_tables(_base_manifest(scale, len(stem_samples)), [_base_contrast()], stem_samples, mat, reg)
        assert not res_stem.passed
        assert any("Undeclared technical replicates" in e for e in res_stem.hard_errors)

    # Poisson dispersion clone detector runs only on raw_counts and reports explicit not_run on every non-raw_counts scale
    for scale in ALL_SCALES:
        if scale == "raw_counts":
            continue
        s_in = samples.assign(time=[float(i + 1) for i in range(len(samples))], event=[1, 0, 1, 0, 1, 0, 1, 0]) if scale == "time_to_event" else samples
        mat = _matrix_for_scale(scale, s_in)
        vtype = "survival" if scale == "time_to_event" else "two_group"
        res, _ = check_dataset_tables(_base_manifest(scale, len(s_in)), [_base_contrast(variable_type=vtype)], s_in, mat, reg)
        assert res.passed, (scale, res.hard_errors)
        assert (
            f"not_run: replicate_clone_check[SYN_113.c1]: declared_scale is '{scale}'; the dispersion test runs only on raw_counts"
            in res.not_run
        )


def test_models_normalization_totals_and_effect_metrics_across_all_scales(tmp_path: Path) -> None:
    samples = _samples(4)
    for scale in ("normalized_counts", "tpm", "cpm"):
        mat = _matrix_for_scale(scale, samples, n_features=20, case_mult=2.0)
        ds, _ = _write_dataset(tmp_path / scale, samples, mat, scale=scale)
        out = tmp_path / f"out_{scale}"
        receipt = run_dataset_models(ds, out, repo_root=tmp_path / scale, execute_untrusted=True)
        obs = pd.read_parquet(out / "SYN_113.c1.parquet")
        assert set(obs["effect_metric"]) == {"log2FC"}
        assert set(obs["normalization_method"]) == {f"log2p1_declared_{scale}"}
        if scale == "normalized_counts":
            assert set(obs["normalization_flag"]) == {"totals_differ_between_arms"}
            assert any("totals_differ_between_arms" in f for f in receipt["soft_flags"])
        else:
            assert set(obs["normalization_flag"]) == {"not_compared"}
            assert not any("totals_differ_between_arms" in f for f in receipt["soft_flags"])

    # Real shipped datasets continue to pass static checks cleanly
    res_demo, _ = check_dataset_dir(DEMO_DS, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res_demo.passed, res_demo.hard_errors
    res_gse229552, _ = check_dataset_dir(REPO_ROOT / "datasets" / "GSE229552", repo_root=REPO_ROOT, static_only=True)
    assert res_gse229552.passed, res_gse229552.hard_errors


def test_proteomics_log2_intensity_hurdle_end_to_end_with_input_dir_and_exclusions(tmp_path: Path) -> None:
    # 4 treated vs 4 control animals; one treated animal has 2 technical MS injections averaged by pseudobulk(mean),
    # plus 1 excluded sample recorded in manifest.exclusions and staged outside fixtures via --input-dir.
    sids = ["C1_a", "C1_b", "C2", "C3", "C4", "R1", "R2", "R3", "R4"]
    units = ["C1", "C1", "C2", "C3", "C4", "R1", "R2", "R3", "R4"]
    groups = ["treated"] * 5 + ["control"] * 4
    batch = ["b1", "b1", "b2", "b1", "b2", "b1", "b2", "b1", "b2"]
    sex = ["female", "female", "male", "female", "male", "female", "male", "female", "male"]
    samples = pd.DataFrame(
        {
            "sample_id": sids,
            "replicate_unit_id": units,
            "treatment": groups,
            "batch": batch,
            "sex": sex,
        }
    )

    # Features exercise:
    # - P_SIGNED: negative & 0.0 finite log2 intensities (must count as detected=1.0, NOT undetected!)
    # - P_DROPOUT: partial NaNs in both arms (>=3 finite per arm) -> OLS on finite values + Fisher hurdle p-value
    # - P_SPARSE: only 1/4 finite case replicate unit (<3 finite units/arm) -> low_n_descriptive, no p/q/z, hurdle still runs
    # - P_CASE_ONLY: detected in all 4 treated units, NaN in all 4 control units -> hurdle_p < 0.05, OLS collinear_not_estimable
    # - P_ZERO_VAR: identical finite values across all samples -> effect=0.0, se=NaN, p=1.0, z=0.0
    # - P_ALL_NAN: all NaN -> measured=False, effect=NaN, hurdle_p=1.0
    # - ENSMUSG00000042406 (Atf4): mapped feature with real differential signal
    # - Xist / Ddx3y: sex markers matching female/male labels
    mat = pd.DataFrame(
        {
            "C1_a": [-2.0, 20.0, 26.0, 22.0, 5.0, np.nan, 18.0, 12.0, 1.0],
            "C1_b": [-1.0, 22.0, 26.0, 24.0, 5.0, np.nan, 18.4, 12.2, 1.2],  # C1 mean: -1.5, 21.0, 26.0, 23.0, 5.0
            "C2": [0.0, 22.5, np.nan, 24.0, 5.0, np.nan, 19.1, 2.0, 10.0],
            "C3": [-0.5, np.nan, np.nan, 22.5, 5.0, np.nan, 17.5, 11.8, 0.8],
            "C4": [-1.0, 21.5, np.nan, 23.5, 5.0, np.nan, 18.8, 1.8, 9.8],
            "R1": [-3.5, 17.0, 20.0, np.nan, 5.0, np.nan, 14.0, 12.1, 0.9],
            "R2": [-3.0, 17.5, 21.0, np.nan, 5.0, np.nan, 15.2, 2.2, 10.2],
            "R3": [-4.0, 18.0, 22.0, np.nan, 5.0, np.nan, 13.8, 11.9, 1.1],
            "R4": [-3.2, np.nan, 21.5, np.nan, 5.0, np.nan, 14.6, 2.1, 10.1],
        },
        index=[
            "UNRESOLVED:P_SIGNED",
            "UNRESOLVED:P_DROPOUT",
            "UNRESOLVED:P_SPARSE",
            "UNRESOLVED:P_CASE_ONLY",
            "UNRESOLVED:P_ZERO_VAR",
            "UNRESOLVED:P_ALL_NAN",
            "ENSMUSG00000042406",
            "ENSMUSG00000086503",
            "ENSMUSG00000069045",
        ],
    )

    exclusions = [{"sample_id": "QC_FAIL_1", "reason": "Empty MS injection (zero identified peptides)"}]
    ds, staged_dir = _write_dataset(
        tmp_path / "repo",
        samples,
        mat,
        scale="log2_intensity",
        manifest_extra={"sex_evidence": "paper_text", "exclusions": exclusions, "expected_sample_count": len(samples) + 1},
        contrast_extra={
            "author_model_spec": {"unit": "replicate", "test": "hurdle_proteomics", "effect_metric": "log2FC"},
            "dropped_covariates": {"depth": "not_measured"},
        },
        input_subdir="staged_proteomics",
    )

    res_chk, _ = check_dataset_dir(ds, input_dir=staged_dir, repo_root=tmp_path / "repo", execute_untrusted=True, out_dir=tmp_path / "chk")
    assert res_chk.passed, res_chk.hard_errors
    assert res_chk.info["n_unmapped_features"] == 6
    assert (tmp_path / "chk" / "unmapped_features.csv").is_file()

    tables_dir = tmp_path / "tables"
    out_dir = tmp_path / "vectors"
    parse_dataset_to_tables(ds, tables_dir, input_dir=staged_dir, repo_root=tmp_path / "repo", execute_untrusted=True)
    receipt = run_models_from_tables(ds, tables_dir, out_dir, hash_tables(tables_dir), repo_root=tmp_path / "repo")
    assert receipt["unmapped_features_file"] == "unmapped_features.csv"

    with (out_dir / "unmapped_features.csv").open(newline="", encoding="utf-8") as fh:
        unmapped_rows = list(csv.DictReader(fh))
    assert {r["source_id"] for r in unmapped_rows} == {"P_SIGNED", "P_DROPOUT", "P_SPARSE", "P_CASE_ONLY", "P_ZERO_VAR", "P_ALL_NAN"}

    obs = pd.read_parquet(out_dir / "SYN_113.c1.parquet")
    assert set(obs["effect_metric"]) == {"log2FC"}
    assert set(obs["normalization_method"]) == {"declared_scale_unchanged"}

    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    # Unmapped features kept with mapped=False, mapped features have mapped=True
    assert bool(m1.loc["UNRESOLVED:P_SIGNED", "mapped"]) is False
    assert bool(m1.loc["ENSMUSG00000042406", "mapped"]) is True

    # Negative and zero log2 intensities MUST count as detected (1.0 in both arms, NOT 0.0!)
    assert float(m1.loc["UNRESOLVED:P_SIGNED", "fraction_detected_case"]) == pytest.approx(1.0)
    assert float(m1.loc["UNRESOLVED:P_SIGNED", "fraction_detected_ref"]) == pytest.approx(1.0)
    assert float(m1.loc["UNRESOLVED:P_SIGNED", "hurdle_p_value"]) == pytest.approx(1.0)
    assert bool(m1.loc["UNRESOLVED:P_SIGNED", "measured"]) is True

    # Exact m1 OLS verification on P_SIGNED (replicate-averaged C1=-1.5, C2=0.0, C3=-0.5, C4=-1.0; R=-3.5,-3.0,-4.0,-3.2)
    y_rep = np.array([-1.5, 0.0, -0.5, -1.0, -3.5, -3.0, -4.0, -3.2])
    is_case = np.array([1, 1, 1, 1, 0, 0, 0, 0], dtype=float)
    is_b2 = np.array([0, 1, 0, 1, 0, 1, 0, 1], dtype=float)
    is_male = np.array([0, 1, 0, 1, 0, 1, 0, 1], dtype=float)  # Note: batch b2 == male here, so check m0_author exact OLS and m1 collinearity!
    # Because b2 == male in 8 balanced samples, m1 drops collinear or marks collinear; verify m0_author exact OLS!
    m0 = obs[(obs["model_id"] == "m0_author") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
    ols_signed = sm.OLS(y_rep, np.column_stack([np.ones(8), is_case])).fit()
    assert float(m0.loc["UNRESOLVED:P_SIGNED", "effect"]) == pytest.approx(float(ols_signed.params[1]), rel=1e-5)
    assert float(m0.loc["UNRESOLVED:P_SIGNED", "std_error"]) == pytest.approx(float(ols_signed.bse[1]), rel=1e-5)
    assert float(m0.loc["UNRESOLVED:P_SIGNED", "p_value"]) == pytest.approx(float(ols_signed.pvalues[1]), rel=1e-5)

    # P_DROPOUT: 3/4 finite in case, 3/4 finite in ref -> exact OLS on 6 finite values + Fisher exact [[3,1],[3,1]]
    y_drop = np.array([21.0, 22.5, 21.5, 17.0, 17.5, 18.0])
    x_drop = np.column_stack([np.ones(6), np.array([1.0, 1.0, 1.0, 0.0, 0.0, 0.0])])
    ols_drop = sm.OLS(y_drop, x_drop).fit()
    _, exp_hurdle_drop = stats.fisher_exact([[3, 1], [3, 1]])
    assert float(m0.loc["UNRESOLVED:P_DROPOUT", "fraction_detected_case"]) == pytest.approx(0.75)
    assert float(m0.loc["UNRESOLVED:P_DROPOUT", "fraction_detected_ref"]) == pytest.approx(0.75)
    assert float(m0.loc["UNRESOLVED:P_DROPOUT", "hurdle_p_value"]) == pytest.approx(exp_hurdle_drop, rel=1e-5)
    assert float(m0.loc["UNRESOLVED:P_DROPOUT", "effect"]) == pytest.approx(float(ols_drop.params[1]), rel=1e-5)
    assert float(m0.loc["UNRESOLVED:P_DROPOUT", "p_value"]) == pytest.approx(float(ols_drop.pvalues[1]), rel=1e-5)

    # P_SPARSE: 1/4 finite unit in case, 4/4 in ref -> low_n_descriptive (no p/q/z, descriptive effect, hurdle_p runs)
    _, exp_hurdle_sparse = stats.fisher_exact([[1, 3], [4, 0]])
    assert m0.loc["UNRESOLVED:P_SPARSE", "model_status"] == LOW_N_STATUS
    assert float(m0.loc["UNRESOLVED:P_SPARSE", "effect"]) == pytest.approx(26.0 - 21.125)
    assert np.isnan(m0.loc["UNRESOLVED:P_SPARSE", "std_error"])
    assert np.isnan(m0.loc["UNRESOLVED:P_SPARSE", "p_value"])
    assert np.isnan(m0.loc["UNRESOLVED:P_SPARSE", "q_value"])
    assert np.isnan(m0.loc["UNRESOLVED:P_SPARSE", "z_stat"])
    assert m0.loc["UNRESOLVED:P_SPARSE", "covariates_included"] == "[]"
    assert float(m0.loc["UNRESOLVED:P_SPARSE", "hurdle_p_value"]) == pytest.approx(exp_hurdle_sparse, rel=1e-5)

    # P_CASE_ONLY: detected in 4/4 case, 0/4 ref -> hurdle_p = 2/70 = 0.0285714, OLS collinear_not_estimable
    _, exp_hurdle_case = stats.fisher_exact([[4, 0], [0, 4]])
    assert bool(m0.loc["UNRESOLVED:P_CASE_ONLY", "measured"]) is True
    assert float(m0.loc["UNRESOLVED:P_CASE_ONLY", "fraction_detected_case"]) == pytest.approx(1.0)
    assert float(m0.loc["UNRESOLVED:P_CASE_ONLY", "fraction_detected_ref"]) == pytest.approx(0.0)
    assert float(m0.loc["UNRESOLVED:P_CASE_ONLY", "hurdle_p_value"]) == pytest.approx(exp_hurdle_case, rel=1e-5)
    assert m0.loc["UNRESOLVED:P_CASE_ONLY", "model_status"] == "collinear_not_estimable"
    assert np.isnan(m0.loc["UNRESOLVED:P_CASE_ONLY", "effect"])

    # P_ZERO_VAR: zero variance across arms -> effect=0.0, se=NaN, p=1.0, z=0.0
    assert float(m0.loc["UNRESOLVED:P_ZERO_VAR", "effect"]) == 0.0
    assert np.isnan(m0.loc["UNRESOLVED:P_ZERO_VAR", "std_error"])
    assert float(m0.loc["UNRESOLVED:P_ZERO_VAR", "p_value"]) == 1.0
    assert float(m0.loc["UNRESOLVED:P_ZERO_VAR", "z_stat"]) == 0.0

    # P_ALL_NAN: measured=False, effect=NaN, hurdle_p=1.0
    assert bool(m0.loc["UNRESOLVED:P_ALL_NAN", "measured"]) is False
    assert float(m0.loc["UNRESOLVED:P_ALL_NAN", "hurdle_p_value"]) == pytest.approx(1.0)
    assert np.isnan(m0.loc["UNRESOLVED:P_ALL_NAN", "effect"])


def test_proteomics_low_n_descriptive_guard_and_imputed_table(tmp_path: Path) -> None:
    # Low-n <3 per arm on log2_intensity: negative values still count as detected, hurdle_p_value is NaN, descriptive log2FC
    low_samples = _samples(2)
    low_mat = pd.DataFrame(
        [[-2.0, -1.0, -4.0, np.nan], [5.0, 5.0, 5.0, 5.0]],
        index=["UNRESOLVED:neg_low", "UNRESOLVED:const_low"],
        columns=list(low_samples["sample_id"]),
    )
    info = _contrast_normalization(low_mat, low_samples, "treatment", "treated", "control", "log2_intensity")
    expr = _normalize_for_contrast(low_mat, "log2_intensity", info)
    res = _run_panel_model(
        expr, low_mat, low_samples, "SYN_LOW.c", "m1_replicate_adjusted", "treatment", "treated", "control", [], "log2FC", tmp_path, declared_scale="log2_intensity"
    ).set_index("feature_id")
    assert set(res["model_status"]) == {LOW_N_STATUS}
    assert float(res.loc["UNRESOLVED:neg_low", "fraction_detected_case"]) == pytest.approx(1.0)
    assert float(res.loc["UNRESOLVED:neg_low", "fraction_detected_ref"]) == pytest.approx(0.5)
    assert float(res.loc["UNRESOLVED:neg_low", "effect"]) == pytest.approx(-1.5 - (-4.0))
    assert res["hurdle_p_value"].isna().all()
    assert res["p_value"].isna().all() and res["q_value"].isna().all() and res["z_stat"].isna().all()

    # Pre-imputed proteomics (no NaNs, including <=0 values) gives fraction_detected=1.0 and hurdle_p_value=1.0
    imp_samples = _samples(3)
    imp_mat = pd.DataFrame(
        [[-2.0, -1.5, 0.0, -3.5, -4.0, -3.0]],
        index=["UNRESOLVED:imputed_p"],
        columns=list(imp_samples["sample_id"]),
    )
    imp_info = _contrast_normalization(imp_mat, imp_samples, "treatment", "treated", "control", "log2_intensity")
    imp_expr = _normalize_for_contrast(imp_mat, "log2_intensity", imp_info)
    imp_res = _run_panel_model(
        imp_expr, imp_mat, imp_samples, "SYN_IMP.c", "m1_replicate_adjusted", "treatment", "treated", "control", [], "log2FC", tmp_path, declared_scale="log2_intensity"
    ).set_index("feature_id")
    assert float(imp_res.loc["UNRESOLVED:imputed_p", "fraction_detected_case"]) == pytest.approx(1.0)
    assert float(imp_res.loc["UNRESOLVED:imputed_p", "fraction_detected_ref"]) == pytest.approx(1.0)
    assert float(imp_res.loc["UNRESOLVED:imputed_p", "hurdle_p_value"]) == pytest.approx(1.0)


def test_linear_count_scales_treat_zero_as_undetected_in_hurdle(tmp_path: Path) -> None:
    samples = _samples(4)
    _, exp_hurdle = stats.fisher_exact([[2, 2], [4, 0]])
    for scale in ("raw_counts", "normalized_counts", "tpm", "cpm"):
        mat = _matrix_for_scale(scale, samples, n_features=30)
        mat.iloc[0, :2] = 0.0  # 2 of 4 treated samples are zero -> fraction_detected_case must be 0.5, not 1.0
        ds, _ = _write_dataset(tmp_path / scale, samples, mat, scale=scale)
        out = tmp_path / f"out_{scale}"
        run_dataset_models(ds, out, repo_root=tmp_path / scale, execute_untrusted=True)
        obs = pd.read_parquet(out / "SYN_113.c1.parquet")
        m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")].set_index("feature_id")
        fid = mat.index[0]
        assert float(m1.loc[fid, "fraction_detected_case"]) == pytest.approx(0.5), scale
        assert float(m1.loc[fid, "fraction_detected_ref"]) == pytest.approx(1.0), scale
        assert float(m1.loc[fid, "hurdle_p_value"]) == pytest.approx(exp_hurdle, rel=1e-5), scale


def test_join_md_documents_all_scales_and_hurdle_proteomics_within_size_cap() -> None:
    join_text = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert len(join_text.encode("utf-8")) < 25_000
    for token in (*ALL_SCALES, "hurdle_proteomics", "--input-dir"):
        assert token in join_text, f"docs/JOIN.md missing {token!r}"
