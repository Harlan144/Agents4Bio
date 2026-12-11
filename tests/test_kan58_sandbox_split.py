"""KAN-58: step 1 (untrusted parse) and step 2 (trusted checks and models) are separate, and step 2 never touches parse.py."""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys

import pandas as pd
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

import hashlib

from a4b.checker import hash_tables, parse_dataset_to_tables
from a4b.cli import main
from a4b.models import run_dataset_models, run_models_from_tables

DEMO = REPO_ROOT / "examples" / "datasets" / "GSE_DEMO_01"
VECTOR = "GSE_DEMO_01.rapa_vs_veh_liver.parquet"
GOLDEN = Path(__file__).parent / "data" / "demo_reference"

RAISING_ADAPTER = "raise RuntimeError('CONTRIBUTOR_CODE_IMPORTED')\n"

STEP2_PROBE = """
import sys
opened = []
sys.addaudithook(lambda ev, a: opened.append(str(a[0])) if ev == "open" and str(a[0]).endswith("parse.py") else None)
sys.path.insert(0, {src!r})
from a4b.cli import main
rc = main(["model-dataset", {ds!r}, "--tables-dir", {tables!r}, "--out-dir", {out!r}])
bad = [n for n, m in sys.modules.items() if n == "a4b_user_adapter" or str(getattr(m, "__file__", "")).startswith({ds!r})]
print("RESULT", rc, bad, opened)
"""


@pytest.fixture()
def staged(tmp_path: Path) -> dict[str, Path]:
    ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO, ds)
    tables = tmp_path / "tables"
    parse_dataset_to_tables(ds, tables, execute_untrusted=True)
    return {"ds": ds, "tables": tables, "out": tmp_path / "out", "sha": hash_tables(tables)}


def test_step1_requires_opt_in(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        parse_dataset_to_tables(DEMO, tmp_path / "t", execute_untrusted=False)
    assert not (tmp_path / "t").exists()


def test_step1_writes_tables_and_record(staged: dict[str, Path]) -> None:
    rec = json.loads((staged["tables"] / "tables_record.json").read_text())
    assert rec["dataset_id"] == "GSE_DEMO_01"
    assert rec["files"]["samples.parquet"]["n_rows"] == 20
    assert (rec["files"]["matrix.parquet"]["n_rows"], rec["files"]["matrix.parquet"]["n_columns"]) == (43, 20)


def test_step2_runs_with_parse_py_deleted(staged: dict[str, Path]) -> None:
    (staged["ds"] / "parse.py").unlink()
    receipt = run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])
    assert receipt["vector_files"] == [VECTOR]
    assert (staged["out"] / VECTOR).is_file()


@pytest.mark.slow
def test_step2_never_imports_or_opens_contributor_code(staged: dict[str, Path]) -> None:
    (staged["ds"] / "parse.py").write_text(RAISING_ADAPTER)
    code = STEP2_PROBE.format(
        src=str(REPO_ROOT / "src"), ds=str(staged["ds"]), tables=str(staged["tables"]), out=str(staged["out"])
    )
    proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "RESULT 0 [] []"
    assert (staged["out"] / VECTOR).is_file()


def _frames_and_receipt(out: Path) -> tuple[pd.DataFrame, dict]:
    receipt = json.loads((out / "receipt.json").read_text())
    return pd.read_parquet(out / VECTOR), receipt


_RUNTIME_RECEIPT_KEYS = frozenset({"tables_sha256", "image_digest", "python_version", "package_versions"})


def _without_hashes(receipt: dict) -> dict:
    return {k: v for k, v in receipt.items() if k not in _RUNTIME_RECEIPT_KEYS}


def test_two_steps_equal_single_command_exactly(staged: dict[str, Path], tmp_path: Path) -> None:
    run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])
    assert main(["run-dataset", str(DEMO), "--out-dir", str(tmp_path / "single"), "--i-wrote-this-adapter"]) == 0
    two_df, two_rec = _frames_and_receipt(staged["out"])
    one_df, one_rec = _frames_and_receipt(tmp_path / "single")
    pd.testing.assert_frame_equal(two_df, one_df, check_exact=True)
    assert two_rec == one_rec
    assert set(two_rec["tables_sha256"]) == {"samples.parquet", "matrix.parquet"}
    assert sorted(p.name for p in (tmp_path / "single").iterdir()) == [VECTOR, "receipt.json"]


def test_output_matches_stored_origin_main_loosely(staged: dict[str, Path]) -> None:
    """Regression check against the demo output stored by KAN-63 (data-chosen normalization; the demo uses library
    size). Effects, z and p are O(1) or smaller and library versions move values that are truly zero by ~1e-15, so
    compare with atol=rtol=1e-9. Degenerate rows are handled below. normalization_method and normalization_flag are
    compared exactly; normalization_detail is skipped because it prints rounded numbers already compared above."""
    run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])
    new_df, new_rec = _frames_and_receipt(staged["out"])
    old_df = pd.read_parquet(GOLDEN / VECTOR)
    degenerate = (old_df["std_error"].abs() < 1e-6) | (new_df["std_error"].abs() < 1e-6)
    assert degenerate.sum() <= 2
    # A row with effect and standard error both ~0 (a feature adjusted for itself) has a p-value that is a ratio of two
    # rounding errors. Its p, z and, through Benjamini-Hochberg, every q in the same model are not comparable across
    # library versions, so those are skipped for that row / model. Effect and std_error are compared on all rows.
    bad_model = old_df["model_id"].isin(old_df.loc[degenerate, "model_id"])
    for col, skip in (("p_value", degenerate), ("z_stat", degenerate), ("q_value", bad_model)):
        pd.testing.assert_series_equal(old_df.loc[~skip, col], new_df.loc[~skip, col], check_exact=False, rtol=1e-9, atol=1e-9)
    keep = [c for c in old_df.columns if c not in ("p_value", "z_stat", "q_value", "normalization_detail")]
    pd.testing.assert_frame_equal(old_df[keep], new_df[keep], check_exact=False, rtol=1e-9, atol=1e-9)
    assert json.loads((GOLDEN / "receipt.json").read_text()) == _without_hashes(new_rec)


def test_single_command_still_refuses_without_opt_in(tmp_path: Path) -> None:
    with pytest.raises(PermissionError):
        run_dataset_models(DEMO, out_dir=tmp_path, execute_untrusted=False)


def test_step2_fails_when_table_missing(staged: dict[str, Path]) -> None:
    (staged["tables"] / "matrix.parquet").unlink()
    with pytest.raises(ValueError, match="Missing table matrix.parquet"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_step2_fails_when_table_altered(staged: dict[str, Path]) -> None:
    path = staged["tables"] / "samples.parquet"
    df = pd.read_parquet(path)
    df.loc[0, "sex"] = "male" if df.loc[0, "sex"] != "male" else "female"
    df.to_parquet(path)
    with pytest.raises(ValueError, match="changed since it was hashed"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_step2_fails_when_table_is_not_parquet(staged: dict[str, Path]) -> None:
    path = staged["tables"] / "matrix.parquet"
    path.write_bytes(b"not parquet")
    with pytest.raises(ValueError, match="not readable Parquet"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], hash_tables(staged["tables"]))


def test_step2_fails_when_record_absent(staged: dict[str, Path]) -> None:
    (staged["tables"] / "tables_record.json").unlink()
    with pytest.raises(ValueError, match="Missing tables_record.json"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_step2_fails_when_record_malformed(staged: dict[str, Path]) -> None:
    (staged["tables"] / "tables_record.json").write_text("{not json")
    with pytest.raises(ValueError, match="Malformed tables_record.json"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_step2_fails_when_record_shape_disagrees(staged: dict[str, Path]) -> None:
    rec_path = staged["tables"] / "tables_record.json"
    rec = json.loads(rec_path.read_text())
    rec["files"]["samples.parquet"]["n_rows"] = 21
    rec_path.write_text(json.dumps(rec))
    with pytest.raises(ValueError, match="shape"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_step2_fails_when_manifest_changed_after_step1(staged: dict[str, Path]) -> None:
    mf = staged["ds"] / "manifest.yaml"
    mf.write_text(mf.read_text() + "\n# edited\n")
    with pytest.raises(ValueError, match="manifest_sha256 mismatch"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_step2_requires_trusted_hashes_for_both_tables(staged: dict[str, Path]) -> None:
    with pytest.raises(ValueError, match="trusted_sha256 must have exactly"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], {})


def test_hostile_step1_record_cannot_vouch_for_tampered_table(tmp_path: Path) -> None:
    """A table swapped between the trusted hashing and step 2 is caught even when the record was rewritten to match."""
    ds = tmp_path / "GSE_DEMO_01"
    shutil.copytree(DEMO, ds)
    tables = tmp_path / "tables"
    parse_dataset_to_tables(ds, tables, execute_untrusted=True)
    trusted = hash_tables(tables)

    path = tables / "samples.parquet"
    df = pd.read_parquet(path)
    df.loc[0, "sex"] = "male" if df.loc[0, "sex"] != "male" else "female"
    df.to_parquet(path)
    rec_path = tables / "tables_record.json"
    rec = json.loads(rec_path.read_text())
    rec["files"]["samples.parquet"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    rec_path.write_text(json.dumps(rec))

    with pytest.raises(ValueError, match="changed since it was hashed"):
        run_models_from_tables(ds, tables, tmp_path / "out", trusted)

    # Control: had the trusted side hashed after the tampering, nothing would catch it, so the hash must be taken right after step 1.
    run_models_from_tables(ds, tables, tmp_path / "out2", hash_tables(tables))


def _refused_by_both(staged: dict[str, Path], tables: Path, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        hash_tables(tables)
    with pytest.raises(ValueError, match=match):
        run_models_from_tables(staged["ds"], tables, staged["out"], staged["sha"])


@pytest.mark.parametrize("name", ["samples.parquet", "matrix.parquet"])
def test_symlinked_table_is_refused(staged: dict[str, Path], tmp_path: Path, name: str) -> None:
    outside = tmp_path / "outside.parquet"
    shutil.copy(staged["tables"] / name, outside)
    (staged["tables"] / name).unlink()
    (staged["tables"] / name).symlink_to(outside)
    _refused_by_both(staged, staged["tables"], f"symlink: .*{name}")


def test_dangling_symlinked_table_is_refused(staged: dict[str, Path], tmp_path: Path) -> None:
    (staged["tables"] / "samples.parquet").unlink()
    (staged["tables"] / "samples.parquet").symlink_to(tmp_path / "nowhere")
    _refused_by_both(staged, staged["tables"], "symlink: .*samples.parquet")


def test_symlinked_record_is_refused(staged: dict[str, Path], tmp_path: Path) -> None:
    outside = tmp_path / "record_outside.json"
    shutil.copy(staged["tables"] / "tables_record.json", outside)
    (staged["tables"] / "tables_record.json").unlink()
    (staged["tables"] / "tables_record.json").symlink_to(outside)
    with pytest.raises(ValueError, match="symlink: .*tables_record.json"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_symlinked_tables_dir_is_refused(staged: dict[str, Path], tmp_path: Path) -> None:
    link = tmp_path / "tables_link"
    link.symlink_to(staged["tables"], target_is_directory=True)
    _refused_by_both(staged, link, "tables directory that is a symlink: .*tables_link")


def test_record_without_dataset_id_is_a_clear_error(staged: dict[str, Path]) -> None:
    rec_path = staged["tables"] / "tables_record.json"
    rec = json.loads(rec_path.read_text())
    del rec["dataset_id"]
    rec_path.write_text(json.dumps(rec))
    with pytest.raises(ValueError, match="Malformed tables_record.json.*dataset_id"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])


def test_record_with_non_string_dataset_id_is_a_clear_error(staged: dict[str, Path]) -> None:
    rec_path = staged["tables"] / "tables_record.json"
    rec = json.loads(rec_path.read_text())
    rec["dataset_id"] = 7
    rec_path.write_text(json.dumps(rec))
    with pytest.raises(ValueError, match="dataset_id must be a non-empty string"):
        run_models_from_tables(staged["ds"], staged["tables"], staged["out"], staged["sha"])
