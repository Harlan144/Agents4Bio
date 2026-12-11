"""KAN-143: a contrast confounded with sex carries a visible flag, and sex needs a recorded source."""

from __future__ import annotations

import copy
from pathlib import Path
import shutil
import sys

import numpy as np
import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import _execute_adapter, check_dataset_tables, hash_tables, load_dataset_docs, parse_dataset_to_tables
from a4b.models import run_models_from_tables
from a4b.registry import Registry

CONTRAST = "GSE_DEMO_01.rapa_vs_veh_liver"


@pytest.fixture(scope="module")
def demo() -> dict:
    manifest, contrasts, errors = load_dataset_docs(DEMO_DS, DEMO_ROOT)
    assert errors == []
    samples, matrix = _execute_adapter(DEMO_DS / "parse.py", DEMO_DS / "fixtures")
    return {"manifest": manifest, "contrasts": contrasts, "samples": samples, "matrix": matrix, "reg": Registry.load(DEMO_ROOT)}


def _check(
    demo: dict,
    samples=None,
    matrix=None,
    manifest: dict | None = None,
    dropped_covariates: dict[str, str] | None = None,
):
    contrasts = copy.deepcopy(demo["contrasts"])
    manifest = copy.deepcopy(demo["manifest"] if manifest is None else manifest)
    manifest["expected_sample_count"] = len(demo["samples"] if samples is None else samples)
    if dropped_covariates is not None:
        contrasts[0]["dropped_covariates"] = dropped_covariates
    res, _ = check_dataset_tables(
        manifest,
        contrasts,
        demo["samples"] if samples is None else samples,
        demo["matrix"] if matrix is None else matrix,
        demo["reg"],
    )
    return res


def _confounded(demo: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Keep female rapamycin and male vehicle samples only, so sex tracks treatment and the sex markers still agree."""
    s = demo["samples"]
    keep = s[((s["treatment"] == "rapamycin") & (s["sex"] == "female")) | ((s["treatment"] == "vehicle") & (s["sex"] == "male"))]
    return keep.reset_index(drop=True), demo["matrix"][list(keep["sample_id"])]


def _sex_flags(res) -> list[str]:
    return [f for f in res.soft_flags if f.startswith(f"design_flag[{CONTRAST}]: confounded_with_contrast")]


def test_demo_not_confounded(demo):
    res = _check(demo)
    assert res.passed, res.hard_errors
    assert _sex_flags(res) == []


def test_confounded_flag_names_sex_and_group_without_error(demo):
    samples, matrix = _confounded(demo)
    res = _check(demo, samples, matrix, dropped_covariates={"sex": "collinear_with_group: 100% confounded with treatment"})
    assert res.passed, res.hard_errors
    (flag,) = _sex_flags(res)
    assert "sex" in flag and "treatment" in flag and "cannot be separated from a sex effect" in flag
    assert "inferred from expression" not in flag


def test_flag_says_when_sex_was_inferred(demo):
    manifest = copy.deepcopy(demo["manifest"])
    manifest["sex_evidence"] = "inferred_from_expression"
    samples, matrix = _confounded(demo)
    res = _check(demo, samples, matrix, manifest=manifest, dropped_covariates={"sex": "collinear_with_group: 100% confounded with treatment"})
    (flag,) = _sex_flags(res)
    assert "sex was inferred from expression" in flag


def test_sex_as_covariate_gives_both_flags(demo):
    samples, matrix = _confounded(demo)
    res = _check(demo, samples, matrix)
    assert res.passed, res.hard_errors
    assert len(_sex_flags(res)) == 1
    assert any("batch_collinear (sex is 100% confounded" in f for f in res.soft_flags)


def test_ambiguous_sample_counts_as_its_own_value(demo):
    s, matrix = _confounded(demo)
    s.loc[0, "sex"] = "ambiguous"
    res = _check(demo, s, matrix, dropped_covariates={"sex": "collinear_with_group: 100% confounded with treatment"})
    assert len(_sex_flags(res)) == 1


def test_ambiguous_value_in_both_arms_breaks_the_confound(demo):
    s, matrix = _confounded(demo)
    s.loc[s["treatment"] == "rapamycin", "sex"] = ["ambiguous"] + ["female"] * (int((s["treatment"] == "rapamycin").sum()) - 1)
    s.loc[s["treatment"] == "vehicle", "sex"] = ["ambiguous"] + ["male"] * (int((s["treatment"] == "vehicle").sum()) - 1)
    res = _check(demo, s, matrix)
    assert _sex_flags(res) == []


def test_third_arm_does_not_affect_result(demo):
    s, matrix = _confounded(demo)
    third = s[s["treatment"] == "vehicle"].copy()
    third["treatment"] = "other_drug"
    third["sex"] = "female"
    third["sample_id"] = third["sample_id"] + "_x"
    third["replicate_unit_id"] = third["replicate_unit_id"] + "_x"
    matrix = matrix.copy()
    for old, new in zip(s.loc[third.index, "sample_id"], third["sample_id"]):
        matrix[new] = matrix[old]
    res = _check(demo, pd.concat([s, third], ignore_index=True), matrix, dropped_covariates={"sex": "collinear_with_group: 100% confounded with treatment"})
    assert len(_sex_flags(res)) == 1


def test_missing_sex_evidence_refused(demo):
    manifest = copy.deepcopy(demo["manifest"])
    del manifest["sex_evidence"]
    res = _check(demo, manifest=manifest)
    assert not res.passed
    assert any("no sex_evidence" in e for e in res.hard_errors)


def test_bad_sex_evidence_refused_by_schema(tmp_path):
    ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)
    text = (ds / "manifest.yaml").read_text().replace("sex_evidence: repository_metadata", "sex_evidence: guessed")
    (ds / "manifest.yaml").write_text(text)
    _, _, errors = load_dataset_docs(ds, DEMO_ROOT)
    assert any("sex_evidence" in e for e in errors)


def _set_sex(s: pd.DataFrame, case, ref) -> pd.DataFrame:
    s = s.copy()
    s["sex"] = s["treatment"].map({"rapamycin": None, "vehicle": None}).astype(object)
    for arm, values in (("rapamycin", case), ("vehicle", ref)):
        idx = s.index[s["treatment"] == arm]
        s.loc[idx, "sex"] = [values[k % len(values)] for k in range(len(idx))]
    return s


def _notes(res) -> list[str]:
    return [f for f in res.soft_flags if f.startswith(f"design_note[{CONTRAST}]: sex_incomplete")]


@pytest.mark.parametrize("empty", [None, float("nan"), ""])
def test_arm_with_no_sex_values_is_not_flagged_and_noted_with_count(demo, empty):
    base, matrix = _confounded(demo)
    s = _set_sex(base, [empty], ["male", "female", "female"])
    res = _check(demo, s, matrix, dropped_covariates={"sex": "incomplete: no sex values in rapamycin arm"})
    assert res.passed, res.hard_errors
    assert _sex_flags(res) == []
    n_case = int((s["treatment"] == "rapamycin").sum())
    (note,) = _notes(res)
    assert f"{n_case} of {len(s)} case and reference samples have no known sex" in note


def test_arm_all_unknown_is_not_flagged(demo):
    base, matrix = _confounded(demo)
    res = _check(
        demo,
        _set_sex(base, ["unknown"], ["male", "female"]),
        matrix,
        dropped_covariates={"sex": "incomplete: rapamycin arm all unknown"},
    )
    assert _sex_flags(res) == []
    assert len(_notes(res)) == 1


def test_unknown_in_both_arms_is_ignored_and_counted_in_the_flag(demo):
    base, matrix = _confounded(demo)
    s = _set_sex(base, ["female", "unknown"], ["male", "unknown"])
    res = _check(demo, s, matrix, dropped_covariates={"sex": "incomplete: unknown sex in both arms"})
    (flag,) = _sex_flags(res)
    n_unknown = int((s["sex"] == "unknown").sum())
    assert f"{n_unknown} of {len(s)} case and reference samples have no known sex and were left out" in flag
    assert _notes(res) == []


def test_fully_known_design_has_no_note(demo):
    base, matrix = _confounded(demo)
    res = _check(demo, base, matrix, dropped_covariates={"sex": "collinear_with_group: 100% confounded with treatment"})
    assert _notes(res) == []
    assert "no known sex" not in _sex_flags(res)[0]


def test_ambiguous_in_one_arm_is_still_flagged(demo):
    base, matrix = _confounded(demo)
    res = _check(demo, _set_sex(base, ["ambiguous"], ["male", "female"]), matrix, dropped_covariates={"sex": "collinear_with_group: 100% confounded with treatment"})
    assert len(_sex_flags(res)) == 1


@pytest.mark.parametrize("typed", ["Male", "male ", "FEMALE", "M"])
def test_sex_label_not_exactly_allowed_is_refused_with_value_and_sample(demo, typed):
    base, matrix = _confounded(demo)
    s = base.copy()
    s.loc[0, "sex"] = typed
    res = _check(demo, s, matrix)
    assert not res.passed
    sid = s.loc[0, "sample_id"]
    assert any(f"sex value {typed!r} is not one of female, male, ambiguous, unknown" in e and sid in e for e in res.hard_errors)


@pytest.mark.parametrize("name", ["Sex", " sex", "SEX "])
def test_sex_column_with_other_spelling_refused(demo, name):
    s = demo["samples"].rename(columns={"sex": name})
    res = _check(demo, s)
    assert not res.passed
    assert any(f"samples_df column '{name}' must be named exactly 'sex'" in e for e in res.hard_errors)


def test_sex_inferred_column_is_not_policed(demo):
    s = demo["samples"].rename(columns={"sex": "sex_inferred"})
    res = _check(demo, s)
    assert not any("sex" in e and "exactly" in e for e in res.hard_errors)
    assert _sex_flags(res) == []


def test_flag_reaches_receipt_and_effects_are_reported(demo, tmp_path):
    ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)
    cfile = ds / "contrasts" / "rapa_vs_veh_liver.yaml"
    cfile.write_text(cfile.read_text() + '\ndropped_covariates:\n  sex: "collinear_with_group: 100% confounded with treatment"\n')
    tables = tmp_path / "tables"
    parse_dataset_to_tables(ds, tables, execute_untrusted=True)
    s = pd.read_parquet(tables / "samples.parquet")
    s["sex"] = s["treatment"].map({"rapamycin": "ambiguous", "vehicle": "male"})
    s.to_parquet(tables / "samples.parquet")
    receipt = run_models_from_tables(ds, tables, tmp_path / "out", hash_tables(tables))
    flags = [f for f in receipt["soft_flags"] if f.startswith(f"design_flag[{CONTRAST}]: confounded_with_contrast")]
    assert len(flags) == 1 and "sex is 100% confounded with treatment" in flags[0]
    assert receipt["contrast_covariates"][CONTRAST] == {
        "included": ["batch"],
        "dropped": {
            "sex": "collinear_with_group: 100% confounded with treatment",
            "depth": "not_measured: no column in sample table",
        },
    }
    vec = pd.read_parquet(tmp_path / "out" / f"{CONTRAST}.parquet")
    for model in ("m0_author", "m1_replicate_adjusted"):
        rows = vec[vec["model_id"] == model]
        assert len(rows) > 0, model
        assert (rows["model_status"] == "estimable").all(), (model, rows["model_status"].unique())
        assert np.isfinite(rows["effect"].astype(float)).all(), model


def test_integer_coded_group_column_triggers_sex_confound_and_design_checks(demo):
    samples, matrix = _confounded(demo)
    samples = samples.assign(treatment=samples["treatment"].map({"rapamycin": 1, "vehicle": 0}))
    contrasts = copy.deepcopy(demo["contrasts"])
    contrasts[0].update(case_value="1", reference_value="0", dropped_covariates={"sex": "collinear_with_group: confounded"})
    manifest = copy.deepcopy(demo["manifest"])
    manifest["expected_sample_count"] = len(samples)
    manifest["positive_controls"][0].update(case_value="1", reference_value="0")
    res, _ = check_dataset_tables(manifest, contrasts, samples, matrix, demo["reg"])
    assert res.passed, res.hard_errors
    assert len(_sex_flags(res)) == 1
    assert any("low_n (n_case=2, n_ref=2 replicate units)" in f for f in res.soft_flags), res.soft_flags
