"""KAN-119: a check that does not run says so, with its reason, instead of passing silently."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys

import pandas as pd
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.checker import _execute_adapter, _undeclared_reads, check_dataset_dir, check_dataset_tables, load_dataset_docs
from a4b.cli import main
from a4b.registry import Registry

ATF4 = "ENSMUSG00000042406"  # lower in rapamycin in the demo
ALB = "ENSMUSG00000029368"
RISING = "ENSMUSG00000025583"  # higher in rapamycin in the demo
TSC2 = "ENSMUSG00000002496"  # a registry gene absent from the demo matrix
CONTRAST = "GSE_DEMO_01.rapa_vs_veh_liver"
KINDS = "knockout, knockdown, crispri, overexpression"


@pytest.fixture(scope="module")
def demo() -> dict:
    manifest, contrasts, errors = load_dataset_docs(DEMO_DS, DEMO_ROOT)
    assert errors == []
    samples, matrix = _execute_adapter(DEMO_DS / "parse.py", DEMO_DS / "fixtures")
    return {"manifest": manifest, "contrasts": contrasts, "samples": samples, "matrix": matrix, "reg": Registry.load(DEMO_ROOT)}


def _check(demo: dict, manifest=None, contrasts=None, samples=None, matrix=None):
    res, _ = check_dataset_tables(
        demo["manifest"] if manifest is None else manifest,
        demo["contrasts"] if contrasts is None else contrasts,
        demo["samples"] if samples is None else samples,
        demo["matrix"] if matrix is None else matrix,
        demo["reg"],
    )
    return res


def _knockout(demo: dict, target: str) -> tuple[dict, list[dict]]:
    manifest = copy.deepcopy(demo["manifest"])
    manifest["positive_controls"] = []
    contrasts = copy.deepcopy(demo["contrasts"])
    contrasts[0]["variable"] = {"kind": "knockout", "target": target}
    return manifest, contrasts


def _entries(res, check: str) -> list[str]:
    return [e for e in res.not_run if e.startswith(f"not_run: {check}")]


def _copy_demo(tmp_path: Path) -> Path:
    cdir = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, cdir)
    return cdir


def _write_manifest(cdir: Path, man: dict) -> None:
    (cdir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False))


def test_clean_demo_lists_only_the_clone_check_as_not_run(demo: dict) -> None:
    res = _check(demo)
    assert res.passed and res.hard_errors == []
    assert res.not_run == [
        f"not_run: replicate_clone_check[{CONTRAST}]: some samples share a replicate_unit_id; "
        "the dispersion test runs only when every sample is its own unit"
    ]
    assert res.soft_flags == res.not_run


def test_removing_sex_column_is_reported_not_run(tmp_path: Path) -> None:
    cdir = _copy_demo(tmp_path)
    sheet = cdir / "fixtures" / "sample_sheet.tsv"
    sdf = pd.read_csv(sheet, sep="\t").drop(columns=["sex"])
    sdf.to_csv(sheet, sep="\t", index=False)
    man = yaml.safe_load((cdir / "manifest.yaml").read_text())
    man["sources"][0]["sha256"] = hashlib.sha256(sheet.read_bytes()).hexdigest()
    man["sources"][0]["bytes"] = sheet.stat().st_size
    _write_manifest(cdir, man)

    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    entry = "not_run: sex_marker_check: samples_df has no 'sex' column"
    assert entry in res.not_run and entry in res.soft_flags
    assert res.passed, res.hard_errors
    assert res.info["sample_contrast_covariates"][CONTRAST] == {
        "included": ["batch"],
        "dropped": {
            "sex": "not_measured: no column in sample table",
            "depth": "not_measured: no column in sample table",
        },
    }


def test_single_sex_cohort_is_reported_not_run(demo: dict) -> None:
    res = _check(demo, samples=demo["samples"].assign(sex="male"))
    assert res.passed
    assert _entries(res, "sex_marker_check") == [
        "not_run: sex_marker_check: needs samples with sex 'female' and with sex 'male'; the sex column holds ['male']"
    ]


def test_target_check_fires_on_resolved_target_that_does_not_change(demo: dict) -> None:
    flat = demo["matrix"].copy()
    flat.loc[ALB, :] = 1000.0
    expected = f"biological_anomaly_review: target {ALB} did not decrease in rapamycin (1000.00 vs 1000.00)"

    manifest, contrasts = _knockout(demo, ALB)
    res_auto = _check(demo, manifest, contrasts, matrix=flat)
    assert expected in res_auto.soft_flags and _entries(res_auto, "perturbation_target") == []

    manifest = copy.deepcopy(demo["manifest"])
    manifest["positive_controls"][0]["target_feature"] = ALB
    res_ctrl = _check(demo, manifest, matrix=flat)
    assert expected in res_ctrl.soft_flags and _entries(res_ctrl, "positive_control") == []


def test_target_check_fires_on_wrong_direction_and_is_quiet_on_a_real_knockdown(demo: dict) -> None:
    manifest, contrasts = _knockout(demo, RISING)
    res = _check(demo, manifest, contrasts)
    assert any(f.startswith(f"biological_anomaly_review: target {RISING} did not decrease") for f in res.soft_flags)

    manifest, contrasts = _knockout(demo, ATF4)
    res = _check(demo, manifest, contrasts)
    assert not any("biological_anomaly_review" in f for f in res.soft_flags)
    assert _entries(res, "perturbation_target") == []


@pytest.mark.parametrize(
    "target, reason",
    [
        ("UNRESOLVED:Tsc2", "target UNRESOLVED:Tsc2 is unresolved, so it cannot be found in matrix_df"),
        (TSC2, f"target {TSC2} is not in matrix_df"),
    ],
)
def test_contrast_target_that_cannot_be_checked_is_flagged(demo: dict, target: str, reason: str) -> None:
    manifest, contrasts = _knockout(demo, target)
    res = _check(demo, manifest, contrasts)
    entry = f"not_run: perturbation_target[{CONTRAST}]: {reason}"
    assert res.passed and entry in res.not_run and entry in res.soft_flags


@pytest.mark.parametrize(
    "change, reason",
    [
        ({"case_value": "rapamycn"}, "no samples with treatment == 'rapamycn' or no samples with treatment == 'vehicle'"),
        ({"target_feature": TSC2}, f"target {TSC2} is not in matrix_df"),
        ({"group_column": "arm"}, "group_column 'arm' is not in samples_df"),
    ],
)
def test_declared_positive_control_that_cannot_run_blocks(demo: dict, change: dict, reason: str) -> None:
    manifest = copy.deepcopy(demo["manifest"])
    manifest["positive_controls"][0].update(change)
    res = _check(demo, manifest)
    entry = f"not_run: positive_control[0]: {reason}"
    assert not res.passed and entry in res.hard_errors and entry in res.not_run


def test_non_count_scale_reports_clone_check_not_run_while_scale_check_runs(demo: dict) -> None:
    manifest = copy.deepcopy(demo["manifest"])
    manifest["declared_scale"] = "cpm"
    cpm_matrix = demo["matrix"].astype(float).div(demo["matrix"].sum(axis=0), axis=1) * 1e6
    res = _check(demo, manifest, matrix=cpm_matrix)
    assert res.passed, res.hard_errors
    assert not any(e.startswith("not_run: scale_check") for e in res.not_run), res.not_run
    assert (
        f"not_run: replicate_clone_check[{CONTRAST}]: declared_scale is 'cpm'; the dispersion test runs only on raw_counts"
        in res.not_run
    )


def test_missing_expected_sample_count_is_reported_not_run(demo: dict) -> None:
    manifest = copy.deepcopy(demo["manifest"])
    del manifest["expected_sample_count"]
    res = _check(demo, manifest)
    assert "not_run: sample_count_check: manifest.yaml has no expected_sample_count" in res.not_run


def test_static_only_states_adapter_not_executed(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["check-dataset", str(DEMO_DS), "--static-only"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["passed"] is True and out["info"]["mode"] == "static_only"
    assert len(out["not_run"]) == 1 and out["not_run"][0].startswith("not_run: adapter_execution: parse.py was not executed")
    assert out["soft_flags"] == out["not_run"]


@pytest.mark.parametrize(
    "call, message",
    [
        ('sdk.read_tsv(input_dir, "converted_counts.tsv")', "parse.py reads 'converted_counts.tsv', which is not listed in manifest.yaml sources"),
        ('sdk.read_tsv(input_dir, filename="converted_counts.tsv")', "parse.py reads 'converted_counts.tsv'"),
        ('sdk.read_tsv(input_dir, "raw_" + "counts.tsv")', "must be a string literal"),
        ('sdk.read_tsv(input_dir, **{"filename": "raw_counts.tsv"})', "read_tsv takes (input_dir, filename, encoding) without * or **"),
        ('sdk.read_csv(*[input_dir, "raw_counts.tsv"])', "read_csv takes (input_dir, filename, encoding) without * or **"),
        ('sdk.read_excel(input_dir, "other.xlsx", "Sheet1", "A1:B2")', "parse.py reads 'other.xlsx', which is not listed in manifest.yaml sources"),
        ('sdk.read_excel(input_dir, filename="other.xlsx", sheet="Sheet1")', "parse.py reads 'other.xlsx', which is not listed in manifest.yaml sources"),
        ('sdk.read_excel(input_dir, "raw_counts.tsv", "Sheet1", "A1:B2")', "is not declared under that source's 'sheets'"),
    ],
)
def test_static_check_fails_when_adapter_reads_an_undeclared_file(tmp_path: Path, call: str, message: str) -> None:
    cdir = _copy_demo(tmp_path)
    parse_py = cdir / "parse.py"
    parse_py.write_text(parse_py.read_text().replace('sdk.read_tsv(input_dir, "raw_counts.tsv")', call))
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert not res.passed
    assert any(e.startswith("ADAPTER_INPUT: Line ") and message in e for e in res.hard_errors), res.hard_errors


def test_aliased_reader_is_checked(tmp_path: Path) -> None:
    cdir = _copy_demo(tmp_path)
    parse_py = cdir / "parse.py"
    text = parse_py.read_text().replace("from a4b import sdk\n", "from a4b import sdk\nfrom a4b.sdk import read_tsv as rt\n")
    parse_py.write_text(text.replace('sdk.read_tsv(input_dir, "raw_counts.tsv")', 'rt(input_dir, "converted_counts.tsv")'))
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert any("parse.py reads 'converted_counts.tsv'" in e for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize("value", [None, "from_the_abstract"])
def test_manifest_without_valid_replicate_unit_evidence_is_refused(tmp_path: Path, value: str | None) -> None:
    cdir = _copy_demo(tmp_path)
    man = yaml.safe_load((cdir / "manifest.yaml").read_text())
    if value is None:
        del man["replicate_unit_evidence"]
    else:
        man["replicate_unit_evidence"] = value
    _write_manifest(cdir, man)
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert not res.passed
    assert any(e.startswith("SCHEMA[manifest.yaml]") and "replicate_unit_evidence" in e for e in res.hard_errors), res.hard_errors


def _demo_with(tmp_path: Path, manifest_change=None, variable=None) -> Path:
    cdir = _copy_demo(tmp_path)
    if manifest_change is not None:
        man = yaml.safe_load((cdir / "manifest.yaml").read_text())
        manifest_change(man)
        _write_manifest(cdir, man)
    if variable is not None:
        cpath = cdir / "contrasts" / "rapa_vs_veh_liver.yaml"
        cdoc = yaml.safe_load(cpath.read_text())
        if variable == "absent":
            del cdoc["variable"]
        else:
            cdoc["variable"] = variable
        cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False))
    return cdir


@pytest.mark.parametrize(
    "control, schema_text",
    [
        ({"kind": "perturbation_target"}, "missing required property 'target_feature'"),
        ({}, "missing required property 'kind'"),
        ({"kind": "marker"}, "positive_controls[0].kind"),
        ({"target_feature": ["a"]}, "positive_controls[0].target_feature"),
        ({"group_column": 5}, "positive_controls[0].group_column"),
        ({"case_value": None}, "positive_controls[0].case_value"),
        ({"reference_value": None}, "positive_controls[0].reference_value"),
        ({"expected_direction": ["decrease"]}, "positive_controls[0].expected_direction"),
        ({"expected_direction": None}, "positive_controls[0].expected_direction"),
        ({"note": "extra"}, "note"),
    ],
)
def test_malformed_positive_control_is_refused_not_raised(tmp_path: Path, control: dict, schema_text: str) -> None:
    def change(man: dict) -> None:
        if control == {} or control == {"kind": "perturbation_target"}:
            man["positive_controls"] = [control]
        else:
            man["positive_controls"][0].update(control)

    cdir = _demo_with(tmp_path, manifest_change=change)
    for execute in (False, True):
        res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=execute)
        assert not res.passed
        assert any(e.startswith("SCHEMA[manifest.yaml]") and schema_text in e for e in res.hard_errors), res.hard_errors


@pytest.mark.filterwarnings("error::RuntimeWarning")
@pytest.mark.parametrize(
    "variable, reason",
    [
        ({}, None),
        ({"target": ATF4}, f"variable has no kind, not one of knockout, knockdown, crispri, overexpression, so target {ATF4} was not checked for a change in direction"),
        (
            {"kind": ["knockout"], "target": ATF4},
            f"variable.kind is ['knockout'], not one of knockout, knockdown, crispri, overexpression, so target {ATF4} was not checked for a change in direction",
        ),
        (
            {"kind": {"a": 1}, "target": ATF4},
            f"variable.kind is {{'a': 1}}, not one of knockout, knockdown, crispri, overexpression, so target {ATF4} was not checked for a change in direction",
        ),
        ({"kind": "knockout"}, "target is missing or not a string"),
        ({"kind": "knockout", "target": None}, "target is missing or not a string"),
        ({"kind": "knockout", "target": [ATF4]}, "target is missing or not a string"),
        ({"kind": "overexpression", "target": 7}, "target is missing or not a string"),
    ],
)
def test_sparse_contrast_variable_never_raises(tmp_path: Path, variable: dict, reason: str | None) -> None:
    cdir = _demo_with(tmp_path, variable=variable)
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res.passed
    entries = _entries(res, "perturbation_target")
    assert entries == ([] if reason is None else [f"not_run: perturbation_target[{CONTRAST}]: {reason}"])


def test_contrast_without_variable_is_refused(tmp_path: Path) -> None:
    res, _ = check_dataset_dir(_demo_with(tmp_path, variable="absent"), repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res.passed and any("missing required property 'variable'" in e for e in res.hard_errors)


def test_same_target_flag_is_reported_once(demo: dict) -> None:
    manifest, contrasts = _knockout(demo, RISING)
    manifest["positive_controls"] = [copy.deepcopy(demo["manifest"]["positive_controls"][0])]
    manifest["positive_controls"][0]["target_feature"] = RISING
    res = _check(demo, manifest, contrasts)
    assert len([f for f in res.soft_flags if f.startswith(f"biological_anomaly_review: target {RISING}")]) == 1


@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_all_nan_marker_or_target_in_one_group_is_not_run_without_warnings(demo: dict) -> None:
    samples = demo["samples"]
    matrix = demo["matrix"].copy()
    females = list(samples.loc[samples["sex"] == "female", "sample_id"])
    rapa = list(samples.loc[samples["treatment"] == "rapamycin", "sample_id"])
    matrix.loc["ENSMUSG00000086503", females] = float("nan")
    matrix.loc[ATF4, rapa] = float("nan")
    res = _check(demo, matrix=matrix)
    assert _entries(res, "sex_marker_check") == [
        "not_run: sex_marker_check: sex markers ENSMUSG00000086503, ENSMUSG00000069045 have no values in one sex"
    ]
    assert _entries(res, "positive_control[0]") == [
        f"not_run: positive_control[0]: target {ATF4} has no values in 'rapamycin' or 'vehicle'"
    ]
    assert not res.passed


def _int_coded(demo: dict) -> tuple[dict, list[dict], pd.DataFrame]:
    manifest = copy.deepcopy(demo["manifest"])
    manifest["positive_controls"][0].update(case_value="1", reference_value="0")
    contrasts = copy.deepcopy(demo["contrasts"])
    contrasts[0].update(case_value="1", reference_value="0")
    samples = demo["samples"].assign(treatment=demo["samples"]["treatment"].map({"rapamycin": 1, "vehicle": 0}))
    return manifest, contrasts, samples


def test_integer_coded_group_column_runs_the_declared_positive_control(demo: dict) -> None:
    manifest, contrasts, samples = _int_coded(demo)
    matrix = demo["matrix"].copy()
    matrix.loc[ATF4, :] = 1000.0
    res = _check(demo, manifest, contrasts, samples, matrix)
    assert _entries(res, "positive_control") == []
    assert f"biological_anomaly_review: target {ATF4} did not decrease in 1 (1000.00 vs 1000.00)" in res.soft_flags


def test_integer_coded_group_column_matches_the_contrast_arms(demo: dict) -> None:
    manifest, contrasts, samples = _int_coded(demo)
    res = _check(demo, manifest, contrasts, samples)
    assert not any("matches no sample" in e for e in res.hard_errors), res.hard_errors
    assert not any("low_n" in f for f in res.soft_flags), res.soft_flags


def _write_bytes_and_check(cdir: Path, name: str, data: bytes):
    (cdir / name).write_bytes(data)
    return check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)[0]


@pytest.mark.parametrize("name", ["manifest.yaml", "contrasts/rapa_vs_veh_liver.yaml"])
@pytest.mark.parametrize("text", ["a: [unclosed\n", "a: 1\n---\nb: 2\n"])
def test_invalid_or_multi_document_dataset_yaml_fails_cleanly(tmp_path: Path, name: str, text: str) -> None:
    res = _write_bytes_and_check(_copy_demo(tmp_path), name, text.encode())
    label = name.split("/")[-1]
    assert not res.passed and any(e.startswith(f"{label} is not readable YAML: ") for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize("execute", [False, True])
def test_parse_py_that_is_not_utf8_fails_cleanly(tmp_path: Path, execute: bool) -> None:
    cdir = _copy_demo(tmp_path)
    (cdir / "parse.py").write_bytes(b'"""caf\xe9"""\n' + (DEMO_DS / "parse.py").read_bytes())
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=execute)
    assert not res.passed and any(e.startswith("ADAPTER_INPUT: parse.py is not UTF-8 text: ") for e in res.hard_errors), res.hard_errors


@pytest.mark.parametrize("returns", ["None, None", "[1], [2]", "'ab', 'cd'"])
def test_adapter_returning_something_other_than_two_tables_fails_cleanly(tmp_path: Path, returns: str) -> None:
    cdir = _copy_demo(tmp_path)
    parse_py = cdir / "parse.py"
    parse_py.write_text(parse_py.read_text().replace("return samples_df, matrix_df", f"return {returns}"))
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res.hard_errors == ["Adapter must return (samples_df, matrix_df) as two pandas DataFrames"]


def test_text_cell_in_the_matrix_names_a_feature_and_sample(demo: dict) -> None:
    matrix = demo["matrix"].astype(object)
    sample = demo["samples"]["sample_id"].iloc[2]
    matrix.loc[ATF4, sample] = "NA"
    matrix.loc[ALB, sample] = "n.d."
    first, value = sorted([(list(matrix.index).index(ATF4), (ATF4, "NA")), (list(matrix.index).index(ALB), (ALB, "n.d."))])[0][1]
    res = _check(demo, matrix=matrix)
    assert res.hard_errors == [f"matrix_df holds text, not numbers, in 2 cells (first: feature '{first}', sample '{sample}', value {value!r})"]


def test_duplicate_sample_columns_in_the_matrix_are_an_error(demo: dict) -> None:
    matrix = demo["matrix"]
    sample = demo["samples"]["sample_id"].iloc[0]
    dup = pd.concat([matrix, matrix[[sample]]], axis=1)
    res = _check(demo, matrix=dup)
    assert res.hard_errors == [f"matrix_df has duplicate sample columns: ['{sample}']"]


def test_dataset_outside_a_datasets_folder_reports_the_folder_rule_not_run(tmp_path: Path) -> None:
    cdir = _copy_demo(tmp_path)
    entry = (
        "not_run: dataset_id_folder_check: manifest.yaml dataset_id was not compared with the folder name because "
        "'GSE_DEMO_01' is not inside a folder named 'datasets'"
    )
    for execute in (False, True):
        res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=execute)
        assert entry in res.not_run and entry in res.soft_flags


@pytest.mark.parametrize(
    "extra, message",
    [
        ("    match input_dir:\n        case input_dir:\n            pass\n", "must not be reassigned"),
        ("    for input_dir in []:\n        pass\n", "must not be reassigned"),
        ("    return load_dataset('/elsewhere')\n", "must not decorate, call, reference or reassign load_dataset"),
    ],
)
def test_other_ways_to_change_the_input_folder_are_refused(tmp_path: Path, extra: str, message: str) -> None:
    parse_py = tmp_path / "parse.py"
    parse_py.write_text(f'from a4b import sdk\n\n\ndef load_dataset(input_dir):\n{extra}    return sdk.read_tsv(input_dir, "a.tsv"), None\n')
    errors = _undeclared_reads(parse_py, {"sources": [{"local_name": "a.tsv"}]})
    assert any(message in e for e in errors), errors


CONTRAST_FILE = Path("contrasts") / "rapa_vs_veh_liver.yaml"


def _edit_contrast(cdir: Path, **changes) -> None:
    cpath = cdir / CONTRAST_FILE
    cdoc = yaml.safe_load(cpath.read_text())
    cdoc.update(changes)
    cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False))


@pytest.mark.parametrize("arm", ["case_value", "reference_value"])
def test_contrast_arm_matching_no_sample_is_an_error(tmp_path: Path, arm: str) -> None:
    cdir = _copy_demo(tmp_path)
    _edit_contrast(cdir, **{arm: "zz"})
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert f"Contrast '{CONTRAST}': {arm} 'zz' matches no sample in column 'treatment'" in res.hard_errors


@pytest.mark.parametrize("units", [["M06"], ["M06", "M07"]])
def test_arm_with_one_or_two_units_is_only_flagged(demo: dict, units: list[str]) -> None:
    samples = demo["samples"]
    keep = samples[(samples["treatment"] == "vehicle") | samples["replicate_unit_id"].isin(units)]
    manifest = copy.deepcopy(demo["manifest"])
    del manifest["expected_sample_count"]
    res = _check(demo, manifest, samples=keep.reset_index(drop=True))
    assert res.passed, res.hard_errors
    assert f"design_flag[{CONTRAST}]: low_n (n_case={len(units)}, n_ref=5 replicate units)" in res.soft_flags


@pytest.mark.parametrize("marker, error", [("zz", True), (None, False), ("batch", False), (ATF4, False)])
def test_composition_marker_must_name_a_column_or_feature(tmp_path: Path, marker: str | None, error: bool) -> None:
    cdir = _copy_demo(tmp_path)
    _edit_contrast(cdir, composition_marker_column=marker)
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=True)
    message = f"Contrast '{CONTRAST}': composition_marker_column 'zz' is neither a samples_df column nor a matrix_df feature"
    assert (message in res.hard_errors) is error
    assert res.passed is not error


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"dataset_id": "zz"}, "rapa_vs_veh_liver.yaml: dataset_id 'zz' differs from manifest.yaml dataset_id 'GSE_DEMO_01'"),
        (
            {"contrast_id": "zz.rapa_vs_veh_liver"},
            "rapa_vs_veh_liver.yaml: contrast_id 'zz.rapa_vs_veh_liver' must be 'GSE_DEMO_01.rapa_vs_veh_liver' (dataset_id, a dot, the file name)",
        ),
        (
            {"contrast_id": "GSE_DEMO_01.other"},
            "rapa_vs_veh_liver.yaml: contrast_id 'GSE_DEMO_01.other' must be 'GSE_DEMO_01.rapa_vs_veh_liver' (dataset_id, a dot, the file name)",
        ),
    ],
)
def test_contrast_ids_must_agree_with_manifest_and_file(tmp_path: Path, changes: dict, message: str) -> None:
    cdir = _copy_demo(tmp_path)
    _edit_contrast(cdir, **changes)
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert not res.passed and message in res.hard_errors, res.hard_errors


def test_manifest_dataset_id_must_match_its_datasets_folder(tmp_path: Path) -> None:
    cdir = tmp_path / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, cdir)
    man = yaml.safe_load((cdir / "manifest.yaml").read_text())
    man["dataset_id"] = "zz"
    _write_manifest(cdir, man)
    _edit_contrast(cdir, dataset_id="zz", contrast_id="zz.rapa_vs_veh_liver")
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert not res.passed
    assert res.hard_errors == ["manifest.yaml dataset_id 'zz' differs from its folder name 'GSE_DEMO_01'"]


@pytest.mark.parametrize("kind", ["KO", "Knockout", "conditional_knockout", "deletion", "sirna"])
def test_unrecognised_perturbation_kind_is_not_run_when_the_target_is_a_matrix_feature(demo: dict, kind: str) -> None:
    contrasts = copy.deepcopy(demo["contrasts"])
    contrasts[0]["variable"] = {"kind": kind, "target": ATF4}
    res = _check(demo, contrasts=contrasts)
    entry = (
        f"not_run: perturbation_target[{CONTRAST}]: variable.kind is {kind!r}, not one of {KINDS}, "
        f"so target {ATF4} was not checked for a change in direction"
    )
    assert res.passed and entry in res.not_run and entry in res.soft_flags


@pytest.mark.parametrize("target", ["DB00877", TSC2])
def test_unrecognised_perturbation_kind_needs_no_entry_for_a_target_outside_the_matrix(demo: dict, target: str) -> None:
    contrasts = copy.deepcopy(demo["contrasts"])
    contrasts[0]["variable"] = {"kind": "drug_treatment", "target": target}
    assert _entries(_check(demo, contrasts=contrasts), "perturbation_target") == []


PARSE_READ = 'sdk.read_tsv(input_dir, "raw_counts.tsv")'
FOLDER_MESSAGE = "input_dir must be load_dataset's own first parameter 'input_dir', passed unchanged"


def _static_errors(tmp_path: Path, mutate) -> list[str]:
    cdir = _copy_demo(tmp_path)
    parse_py = cdir / "parse.py"
    parse_py.write_text(mutate(parse_py.read_text()))
    res, _ = check_dataset_dir(cdir, repo_root=DEMO_ROOT, execute_untrusted=False)
    return res.hard_errors


@pytest.mark.parametrize(
    "call",
    [
        'sdk.read_tsv(input_dir + "/../../elsewhere", "raw_counts.tsv")',
        'sdk.read_tsv(somewhere, "raw_counts.tsv")',
        'sdk.read_tsv(input_dir=input_dir + "/x", filename="raw_counts.tsv")',
        'sdk.read_tsv(filename="raw_counts.tsv")',
        'sdk.read_csv(input_dir + "/x", "raw_counts.tsv")',
        'sdk.read_excel(input_dir + "/x", "raw_counts.tsv", "Sheet1", "A1:B2")',
    ],
)
def test_adapter_read_must_pass_the_input_folder_unchanged(tmp_path: Path, call: str) -> None:
    errors = _static_errors(tmp_path, lambda t: t.replace(PARSE_READ, call))
    assert any(e.startswith("ADAPTER_INPUT: Line ") and FOLDER_MESSAGE in e for e in errors), errors


def test_adapter_read_with_the_folder_as_keyword_still_passes(tmp_path: Path) -> None:
    assert _static_errors(tmp_path, lambda t: t.replace(PARSE_READ, 'sdk.read_tsv(input_dir=input_dir, filename="raw_counts.tsv")')) == []


def test_reassigned_input_folder_parameter_is_refused(tmp_path: Path) -> None:
    errors = _static_errors(tmp_path, lambda t: t.replace("def load_dataset(input_dir):\n", 'def load_dataset(input_dir):\n    input_dir = "/elsewhere"\n'))
    assert any("load_dataset's parameter 'input_dir' must not be reassigned" in e for e in errors), errors


def test_adapter_read_outside_load_dataset_is_refused(tmp_path: Path) -> None:
    parse_py = tmp_path / "parse.py"
    parse_py.write_text('from a4b import sdk\n\n\ndef helper(input_dir):\n    return sdk.read_tsv(input_dir, "a.tsv")\n')
    errors = _undeclared_reads(parse_py, {"sources": [{"local_name": "a.tsv"}]})
    assert "parse.py must define a module-level load_dataset(input_dir), whose folder parameter the reads must use" in errors


def test_read_in_another_function_is_not_the_load_dataset_parameter(tmp_path: Path) -> None:
    parse_py = tmp_path / "parse.py"
    parse_py.write_text(
        'from a4b import sdk\n\n\ndef helper(input_dir):\n    return sdk.read_tsv(input_dir, "a.tsv")\n\n\n'
        "def load_dataset(input_dir):\n    return helper(input_dir), None\n"
    )
    errors = _undeclared_reads(parse_py, {"sources": [{"local_name": "a.tsv"}]})
    assert len(errors) == 1 and FOLDER_MESSAGE in errors[0]
