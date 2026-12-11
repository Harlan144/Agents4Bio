"""KAN-141: declared scale ``normalized_counts`` (counts the depositor already normalised for library size)."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from a4b.checker import check_dataset_tables, load_dataset_docs
import json

from a4b.models import MAX_UNCHANGED_SHIFT_LOG2, _normalized_counts_info, run_dataset_models
from a4b.registry import Registry
from a4b.schema_validator import load_and_validate

DEMO_ROOT = Path(__file__).resolve().parents[1] / "examples"
DEMO = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
PARSE = """from a4b import sdk


def load_dataset(input_dir):
    samples_df = sdk.read_tsv(input_dir, "samples.tsv")
    counts = sdk.read_tsv(input_dir, "counts.tsv")
    return samples_df, counts.set_index("feature_id")
"""


def make_matrix(case_scale: float = 1.0, third_scale: float | None = None, seed: int = 0) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Non-integer values, 40 features, 4 samples per arm; case columns multiplied by case_scale, the optional third arm by third_scale."""
    rng = np.random.default_rng(seed)
    arms = [("rapamycin", case_scale), ("vehicle", 1.0)] + ([("other", third_scale)] if third_scale is not None else [])
    base = np.exp(rng.normal(np.log(100.0), 1.0, 40))
    ids, groups, cols = [], [], []
    for arm, scale in arms:
        for i in range(4):
            ids.append(f"{arm[:3]}{i}")
            groups.append(arm)
            cols.append(base * scale * np.exp(rng.normal(0, 0.2, 40)) + 0.37)
    counts = pd.DataFrame(np.column_stack(cols), index=[f"G{i:03d}" for i in range(40)], columns=ids)
    samples = pd.DataFrame({"sample_id": ids, "replicate_unit_id": ids, "treatment": groups})
    return counts, samples


def run_dataset(tmp: Path, counts: pd.DataFrame, samples: pd.DataFrame, scale: str) -> pd.DataFrame:
    ds = tmp / "SYN_01"
    shutil.copytree(DEMO, ds)
    (ds / "parse.py").write_text(PARSE)
    shutil.rmtree(ds / "fixtures")
    (ds / "fixtures").mkdir()
    samples.to_csv(ds / "fixtures" / "samples.tsv", sep="\t", index=False)
    counts.rename_axis("feature_id").reset_index().to_csv(ds / "fixtures" / "counts.tsv", sep="\t", index=False)
    man = yaml.safe_load((DEMO / "manifest.yaml").read_text())
    man.update({"dataset_id": "SYN_01", "expected_sample_count": len(samples), "positive_controls": [], "declared_scale": scale})
    man["sources"] = [
        {"url": None, "local_name": n, "sha256": hashlib.sha256((ds / "fixtures" / n).read_bytes()).hexdigest(), "bytes": (ds / "fixtures" / n).stat().st_size}
        for n in ("samples.tsv", "counts.tsv")
    ]
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False))
    cdoc = yaml.safe_load((DEMO / "contrasts" / "rapa_vs_veh_liver.yaml").read_text())
    for key in ("donor_pool_id", "shared_control_group_id", "composition_marker_column"):
        cdoc.pop(key)
    cdoc.update({"contrast_id": "SYN_01.c", "dataset_id": "SYN_01"})
    for f in (ds / "contrasts").glob("*.yaml"):
        f.unlink()
    (ds / "contrasts" / "c.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False))
    run_dataset_models(ds, tmp / "out", repo_root=DEMO_ROOT.parent, execute_untrusted=True)
    return pd.read_parquet(tmp / "out" / "SYN_01.c.parquet")


def scale_errors(counts: pd.DataFrame, samples: pd.DataFrame) -> list[str]:
    root = DEMO_ROOT.parent
    manifest, contrasts, doc_errors = load_dataset_docs(DEMO, root)
    assert not doc_errors
    manifest = {**manifest, "declared_scale": "normalized_counts", "expected_sample_count": len(samples), "positive_controls": []}
    res, _ = check_dataset_tables(manifest, contrasts, samples, counts, Registry.load(root))
    return [e for e in res.hard_errors if e.startswith("Scale check failed")]


def test_same_matrix_as_cpm_and_normalized_counts_differs_only_in_label_and_detail(tmp_path: Path) -> None:
    counts, samples = make_matrix(case_scale=1.5)
    cpm = run_dataset(tmp_path / "a", counts, samples, "cpm")
    nc = run_dataset(tmp_path / "b", counts, samples, "normalized_counts")
    assert {"m0_author", "m1_replicate_adjusted"} <= set(cpm["model_id"])
    assert len(cpm) == len(nc) and len(cpm) > 0
    keys = ["feature_id", "model_id"]
    a, b = cpm.sort_values(keys).reset_index(drop=True), nc.sort_values(keys).reset_index(drop=True)
    changed = {"normalization_method", "normalization_flag", "normalization_detail"}
    pd.testing.assert_frame_equal(a.drop(columns=list(changed)), b.drop(columns=list(changed)), check_exact=True)
    fitted = a[a["model_id"].isin(["m0_author", "m1_replicate_adjusted"])]
    assert fitted["effect"].notna().all() and fitted["std_error"].notna().all() and fitted["p_value"].notna().all()
    assert set(a["normalization_method"]) == {"log2p1_declared_cpm"}
    assert set(b["normalization_method"]) == {"log2p1_declared_normalized_counts"}
    assert set(a["normalization_flag"]) == {"not_compared"}
    assert set(b["normalization_flag"]) == {"totals_differ_between_arms"}
    detail = b["normalization_detail"].iloc[0]
    shift = np.log2(counts[samples.loc[samples["treatment"] == "rapamycin", "sample_id"]].sum().mean() / counts[samples.loc[samples["treatment"] == "vehicle", "sample_id"]].sum().mean())
    assert f"{shift:+.3f}" in detail and f"{-shift:+.3f}" in detail


@pytest.mark.parametrize("case_scale, fires", [(1.2, True), (0.8, True), (1.08, False), (0.93, False)])
def test_totals_flag_threshold(case_scale: float, fires: bool, tmp_path: Path) -> None:
    counts, samples = make_matrix(case_scale=case_scale)
    nc = run_dataset(tmp_path, counts, samples, "normalized_counts")
    shift = np.log2(counts[samples.loc[samples["treatment"] == "rapamycin", "sample_id"]].sum().mean() / counts[samples.loc[samples["treatment"] == "vehicle", "sample_id"]].sum().mean())
    assert (abs(shift) > MAX_UNCHANGED_SHIFT_LOG2) == fires
    assert set(nc["normalization_flag"]) == {"totals_differ_between_arms" if fires else "not_compared"}
    assert set(nc.loc[nc["model_id"] != "m2_composition_adjusted", "model_status"]) == {"estimable"}
    assert f"{shift:+.3f}" in nc["normalization_detail"].iloc[0]


def test_third_arm_does_not_change_the_totals_or_the_effects(tmp_path: Path) -> None:
    counts, samples = make_matrix(case_scale=1.05, seed=3)
    with_third = make_matrix(case_scale=1.05, third_scale=40.0, seed=3)
    base = run_dataset(tmp_path / "a", counts, samples, "normalized_counts")
    wide = run_dataset(tmp_path / "b", *with_third, "normalized_counts")
    assert set(base["normalization_flag"]) == {"not_compared"} == set(wide["normalization_flag"])
    keys = ["feature_id", "model_id"]
    pd.testing.assert_frame_equal(base.sort_values(keys).reset_index(drop=True), wide.sort_values(keys).reset_index(drop=True), check_exact=True)


def test_all_integer_table_is_refused() -> None:
    counts, samples = make_matrix()
    errs = scale_errors(counts.round(), samples)
    assert any("looks like raw counts" in e and "raw_counts" in e for e in errs), errs


def test_negative_value_is_refused() -> None:
    counts, samples = make_matrix()
    counts.iloc[0, 0] = -1.5
    errs = scale_errors(counts, samples)
    assert any("negative values" in e for e in errs), errs
    assert not any("looks like raw counts" in e for e in errs)


def test_non_integer_non_negative_table_passes_the_scale_check() -> None:
    counts, samples = make_matrix()
    assert scale_errors(counts, samples) == []


def test_made_up_scale_is_refused_by_the_schema() -> None:
    manifest = yaml.safe_load((DEMO / "manifest.yaml").read_text())
    root = DEMO_ROOT.parent
    assert load_and_validate({**manifest, "declared_scale": "normalized_counts"}, "dataset_manifest.schema.json", root) == []
    assert load_and_validate({**manifest, "declared_scale": "deseq2_counts"}, "dataset_manifest.schema.json", root) != []


def arm_shift(counts: pd.DataFrame, samples: pd.DataFrame) -> float:
    case = samples.loc[samples["treatment"] == "rapamycin", "sample_id"]
    ref = samples.loc[samples["treatment"] == "vehicle", "sample_id"]
    return float(np.log2(counts[case].sum().mean() / counts[ref].sum().mean()))


def test_nan_in_one_arm_is_left_out_of_the_totals_and_counted() -> None:
    counts, samples = make_matrix(case_scale=1.0, seed=5)
    expected = arm_shift(counts.iloc[10:], samples)
    holed = counts.copy()
    holed.iloc[:10, 0] = np.nan
    naive = np.log2(holed[samples.loc[samples["treatment"] == "rapamycin", "sample_id"]].sum().mean() / holed[samples.loc[samples["treatment"] == "vehicle", "sample_id"]].sum().mean())
    assert abs(naive - expected) > MAX_UNCHANGED_SHIFT_LOG2
    info = _normalized_counts_info(holed, samples, "treatment", "rapamycin", "vehicle")
    assert info["totals_log2_ratio"] == pytest.approx(expected)
    assert info["normalization_flag"] == "not_compared"
    assert "over 30 features finite in every case and reference sample, 10 left out" in info["normalization_detail"]


def test_no_feature_finite_in_every_sample_fails_loudly() -> None:
    counts, samples = make_matrix()
    counts.iloc[:, 0] = np.nan
    with pytest.raises(ValueError, match="no feature is finite"):
        _normalized_counts_info(counts, samples, "treatment", "rapamycin", "vehicle")


def test_large_one_decimal_values_pass_the_integer_rule() -> None:
    counts, samples = make_matrix()
    big = (counts * 1000 + 60000).round(1)
    assert (big.to_numpy() > 50000).all() and (big.to_numpy() != big.round().to_numpy()).any()
    assert scale_errors(big, samples) == []


def test_replicate_level_values_are_means_of_technical_replicates(tmp_path: Path) -> None:
    counts, samples = make_matrix(case_scale=1.3, seed=7)
    units = ["u0", "u0", "u0", "u1", "u1", "u2", "u3", "u3"]
    samples = samples.assign(replicate_unit_id=units)
    mean_totals = counts.T.groupby(units).mean().T
    unit_group = samples.drop_duplicates("replicate_unit_id").set_index("replicate_unit_id")["treatment"]
    case_u = [u for u in mean_totals.columns if unit_group[u] == "rapamycin"]
    ref_u = [u for u in mean_totals.columns if unit_group[u] == "vehicle"]
    mean_shift = float(np.log2(mean_totals[case_u].sum().mean() / mean_totals[ref_u].sum().mean()))
    sum_totals = counts.T.groupby(units).sum().T
    sum_shift = float(np.log2(sum_totals[case_u].sum().mean() / sum_totals[ref_u].sum().mean()))
    assert abs(mean_shift - sum_shift) > 0.05
    cpm = run_dataset(tmp_path / "a", counts, samples, "cpm")
    nc = run_dataset(tmp_path / "b", counts, samples, "normalized_counts")
    keys = ["feature_id", "model_id"]
    changed = ["normalization_method", "normalization_flag", "normalization_detail"]
    pd.testing.assert_frame_equal(
        cpm.sort_values(keys).reset_index(drop=True).drop(columns=changed), nc.sort_values(keys).reset_index(drop=True).drop(columns=changed), check_exact=True
    )
    detail = nc["normalization_detail"].iloc[0]
    assert f"{mean_shift:+.3f}" in detail and f"{sum_shift:+.3f}" not in detail
    assert "mean of replicate-level values" in detail


def test_detail_wording_is_plain_and_never_says_library_size_normalised() -> None:
    counts, samples = make_matrix(case_scale=1.5)
    detail = _normalized_counts_info(counts, samples, "treatment", "rapamycin", "vehicle")["normalization_detail"]
    assert "already normalised by the depositor" in detail
    assert "library-size normalised" not in detail
    assert "scaled to equal totals" in detail and "whether most features are unchanged" in detail


def test_receipt_carries_the_flag_line(tmp_path: Path) -> None:
    counts, samples = make_matrix(case_scale=1.5, seed=2)
    run_dataset(tmp_path / "a", counts, samples, "normalized_counts")
    shift = arm_shift(counts, samples)
    receipt = json.loads((tmp_path / "a" / "out" / "receipt.json").read_text())
    assert f"SYN_01.c: totals_differ_between_arms, log2(mean column total case / reference) {shift:+.3f}" in receipt["soft_flags"]
    counts2, samples2 = make_matrix(case_scale=1.0, seed=2)
    run_dataset(tmp_path / "b", counts2, samples2, "normalized_counts")
    receipt2 = json.loads((tmp_path / "b" / "out" / "receipt.json").read_text())
    assert not any("totals_differ_between_arms" in f for f in receipt2["soft_flags"])


def test_all_zero_sample_and_infinite_value_are_refused() -> None:
    counts, samples = make_matrix()
    zeroed = counts.copy()
    zeroed.iloc[:, 0] = 0.0
    errs = scale_errors(zeroed, samples)
    assert any("all values zero" in e and samples["sample_id"].iloc[0] in e for e in errs), errs
    inf = counts.copy()
    inf.iloc[3, 2] = np.inf
    errs = scale_errors(inf, samples)
    assert any("infinite values" in e for e in errs), errs


def test_model_guard_fails_loudly_on_a_zero_arm() -> None:
    counts, samples = make_matrix()
    counts[samples.loc[samples["treatment"] == "rapamycin", "sample_id"]] = 0.0
    with pytest.raises(ValueError, match="not positive"):
        _normalized_counts_info(counts, samples, "treatment", "rapamycin", "vehicle")


def test_integer_message_mentions_rounded_normalised_tables() -> None:
    counts, samples = make_matrix()
    errs = scale_errors(counts.round(), samples)
    assert any("rounded a normalised table" in e and "ask the maintainers" in e for e in errs), errs


def test_nan_plus_zeros_and_all_nan_samples_fail_checker_and_model() -> None:
    counts, samples = make_matrix()
    case_sid = samples.loc[samples["treatment"] == "rapamycin", "sample_id"].iloc[0]
    ref_sid = samples.loc[samples["treatment"] == "vehicle", "sample_id"].iloc[0]

    nan_zero = counts.copy()
    nan_zero[case_sid] = 0.0
    nan_zero.loc[nan_zero.index[0], case_sid] = np.nan
    errs = scale_errors(nan_zero, samples)
    assert any(case_sid in e for e in errs), errs
    with pytest.raises(ValueError, match=case_sid):
        _normalized_counts_info(nan_zero, samples, "treatment", "rapamycin", "vehicle")

    nan_zero_ref = counts.copy()
    nan_zero_ref[ref_sid] = 0.0
    nan_zero_ref.loc[nan_zero_ref.index[0], ref_sid] = np.nan
    with pytest.raises(ValueError, match=ref_sid):
        _normalized_counts_info(nan_zero_ref, samples, "treatment", "rapamycin", "vehicle")

    all_nan = counts.copy()
    all_nan[case_sid] = np.nan
    errs = scale_errors(all_nan, samples)
    assert any("no finite values" in e and case_sid in e for e in errs), errs
    with pytest.raises(ValueError, match="no feature is finite"):
        _normalized_counts_info(all_nan, samples, "treatment", "rapamycin", "vehicle")


def test_normalized_counts_runs_scale_check_without_not_run() -> None:
    counts, samples = make_matrix()
    root = DEMO_ROOT.parent
    manifest, contrasts, doc_errors = load_dataset_docs(DEMO, root)
    assert not doc_errors
    manifest = {**manifest, "declared_scale": "normalized_counts", "expected_sample_count": len(samples), "positive_controls": []}
    res, _ = check_dataset_tables(manifest, contrasts, samples, counts, Registry.load(root))
    assert not any(e.startswith("not_run: scale_check") for e in res.not_run), res.not_run
