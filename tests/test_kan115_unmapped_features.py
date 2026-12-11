"""KAN-115: never drop unmapped features silently; report them and fail wrong-species/ID-type inputs."""

from __future__ import annotations

import csv
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys

import pandas as pd
import pyarrow.parquet as pq
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
DEMO_DS = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, sdk
from a4b.checker import (
    _execute_adapter,
    check_dataset_dir,
    check_dataset_tables,
    hash_tables,
    load_dataset_docs,
    parse_dataset_to_tables,
    write_unmapped_features_csv,
)
from a4b.compiler import compile_map, render_question_view
from a4b.disease_view import classify_recomputed_link
from a4b.models import run_dataset_models, run_models_from_tables
from a4b.registry import Registry

MOUSE = "NCBITaxon:10090"


def _copy_demo_with_counts(
    tmp_path: Path, counts_df: pd.DataFrame, *, scale: str = "raw_counts", clear_controls: bool = False
) -> Path:
    ds = tmp_path / "datasets" / "GSE_DEMO_01"
    shutil.copytree(DEMO_DS, ds)
    counts_path = ds / "fixtures" / "raw_counts.tsv"
    counts_df.to_csv(counts_path, sep="\t", index=False)

    man = yaml.safe_load((ds / "manifest.yaml").read_text(encoding="utf-8"))
    man["declared_scale"] = scale
    if clear_controls or scale == "phenotype_measurements":
        man["positive_controls"] = []
        cpath = ds / "contrasts" / "rapa_vs_veh_liver.yaml"
        cdoc = yaml.safe_load(cpath.read_text(encoding="utf-8"))
        cdoc["composition_marker_column"] = None
        cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    man["sources"][1]["sha256"] = hashlib.sha256(counts_path.read_bytes()).hexdigest()
    man["sources"][1]["bytes"] = counts_path.stat().st_size
    (ds / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    return ds


def _read_unmapped_csv(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def test_sdk_map_features_keeps_unmapped_under_unresolved_by_default() -> None:
    raw = ["Atf4", "NovelProteinX", "UNRESOLVED:AlreadyMarked", ""]
    mapping, rate = sdk.map_features(raw, taxon=MOUSE, repo_root=REPO_ROOT)
    assert mapping == {
        "Atf4": "ENSMUSG00000042406",
        "NovelProteinX": "UNRESOLVED:NovelProteinX",
        "UNRESOLVED:AlreadyMarked": "UNRESOLVED:AlreadyMarked",
    }
    assert rate == pytest.approx(0.25)

    mapped_only, rate_only = sdk.map_features(raw, taxon=MOUSE, repo_root=REPO_ROOT, keep_unmapped=False)
    assert mapped_only == {"Atf4": "ENSMUSG00000042406"}
    assert rate_only == pytest.approx(0.25)


def test_half_unmapped_dataset_retains_all_features_and_reports_unmapped(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    # Keep Atf4 (positive control), Csf1r (composition marker), Xist/Ddx3y (sex markers); replace 20 with unmapped symbols.
    protected = {"Atf4", "Csf1r", "Xist", "Ddx3y"}
    replace_idx = [i for i, sym in enumerate(counts["gene_symbol"]) if sym not in protected][:20]
    unmapped_raw = [f"NovelReadout_{k:02d}" for k in range(len(replace_idx))]
    for idx, name in zip(replace_idx, unmapped_raw):
        counts.at[idx, "gene_symbol"] = name
    expected_unresolved = [f"UNRESOLVED:{name}" for name in unmapped_raw]

    ds = _copy_demo_with_counts(tmp_path, counts)
    check_out = tmp_path / "check_out"
    res, tables = check_dataset_dir(ds, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=check_out)
    assert res.passed, res.hard_errors
    assert tables is not None and len(tables[1]) == len(counts)
    assert res.info["n_features"] == 43
    assert res.info["n_mapped_features"] == 23
    assert res.info["n_unmapped_features"] == 20
    assert res.info["unmapped_features"] == expected_unresolved
    assert res.info["feature_mapping_rate"] == pytest.approx(23 / 43, abs=1e-4)
    flag_hits = [f for f in res.soft_flags if f.startswith("unmapped_features: 20 of 43")]
    assert len(flag_hits) == 1 and all(u in flag_hits[0] for u in expected_unresolved)

    csv_rows = _read_unmapped_csv(check_out / "unmapped_features.csv")
    assert [r["feature_id"] for r in csv_rows] == expected_unresolved
    assert [r["source_id"] for r in csv_rows] == unmapped_raw
    assert all(r["status"] == "kept_unresolved" and r["reason"] == "unmapped_feature" for r in csv_rows)

    tables_dir = tmp_path / "tables"
    rec = parse_dataset_to_tables(ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert rec["n_unmapped_features"] == 20
    assert rec["unmapped_features_file"] == "unmapped_features.csv"
    assert len(_read_unmapped_csv(tables_dir / "unmapped_features.csv")) == 20

    out_dir = tmp_path / "models_out"
    receipt = run_models_from_tables(ds, tables_dir, out_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)
    assert receipt["unmapped_features_file"] == "unmapped_features.csv"
    assert receipt["info"]["n_unmapped_features"] == 20
    assert len(_read_unmapped_csv(out_dir / "unmapped_features.csv")) == 20

    obs = pq.read_table(out_dir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet").to_pandas()
    m1 = obs[(obs["model_id"] == "m1_replicate_adjusted") & (obs["feature_type"] == "molecular_or_trait")]
    assert set(expected_unresolved) <= set(m1["feature_id"])
    assert len(m1) == 43
    assert not m1[m1["feature_id"].isin(expected_unresolved)]["mapped"].any()
    assert m1[~m1["feature_id"].isin(expected_unresolved)]["mapped"].all()

    # Compiled SQLite retains every unmapped observation row cleanly.
    db_path = tmp_path / "compiled.sqlite"
    iso_root = tmp_path / "iso_root"
    iso_root.mkdir()
    for name in ("concepts", "registry", "schema", "signatures"):
        (iso_root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    (iso_root / "datasets").mkdir()
    shutil.copytree(ds, iso_root / "datasets" / "GSE_DEMO_01")
    compile_map(out_dir, db_path, repo_root=iso_root)
    with sqlite3.connect(db_path) as conn:
        n_unresolved_db = conn.execute(
            "SELECT COUNT(DISTINCT feature_id) FROM observations WHERE feature_id LIKE 'UNRESOLVED:%'"
        ).fetchone()[0]
    assert n_unresolved_db == 20


def test_unresolved_phenotype_readouts_pass_without_80pct_block(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t").iloc[:8].copy()
    bw_names = [f"body_weight_pct_initial_day{d}" for d in range(8)]
    counts["gene_symbol"] = bw_names
    ds = _copy_demo_with_counts(tmp_path, counts, scale="phenotype_measurements")

    out_dir = tmp_path / "bw_out"
    receipt = run_dataset_models(ds, out_dir=out_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert receipt["info"]["n_features"] == 8
    assert receipt["info"]["n_mapped_features"] == 0
    assert receipt["info"]["n_unmapped_features"] == 8
    assert receipt["info"]["feature_mapping_rate"] == 0.0
    assert receipt["info"]["unmapped_features"] == [f"UNRESOLVED:{n}" for n in bw_names]
    assert len(_read_unmapped_csv(out_dir / "unmapped_features.csv")) == 8

    obs = pq.read_table(out_dir / "GSE_DEMO_01.rapa_vs_veh_liver.parquet").to_pandas()
    m1 = obs[obs["model_id"] == "m1_replicate_adjusted"]
    assert len(m1) == 8
    assert (m1["effect_metric"] == "mean_difference").all()
    assert not m1["mapped"].any()


@pytest.mark.parametrize(
    "bad_features, err_substr",
    [
        # Wrong species: human Ensembl IDs passed through sdk.map_features(taxon=mouse) -> UNRESOLVED:ENSG...
        (["ENSG00000141510", "ENSG00000111640", "ENSG00000163631", "ENSG00000075624"], "match registry IDs from other species"),
        # Wrong species: unmapped Ensembl gene IDs from another species not in registry
        (["ENSPTRG00000000001", "ENSPTRG00000000002", "ENSPTRG00000000003", "ENSPTRG00000000004"], "unmapped Ensembl gene IDs"),
        # Wrong species: human-specific gene symbols not in mouse
        (["HLA-A", "HLA-B", "CXCL8", "APOL1"], "Species mismatch"),
        # Wrong ID type: Ensembl transcript IDs, RefSeq IDs, Affy probe IDs, bare integers
        (["ENSMUST00000005671", "ENSMUST00000084343", "ENSMUST00000023456", "ENSMUST00000099999"], "Wrong feature ID type"),
        (["NM_009716", "NM_012055", "NM_145158", "NM_008084"], "Wrong feature ID type"),
        (["1415670_at", "1415671_at", "1415672_s_at", "1415673_at"], "Wrong feature ID type"),
        (["0", "1", "2", "3"], "Wrong feature ID type"),
    ],
)
def test_wrong_species_and_wrong_id_types_fail_loudly(
    tmp_path: Path, bad_features: list[str], err_substr: str
) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t").iloc[: len(bad_features)].copy()
    counts["gene_symbol"] = bad_features
    ds = _copy_demo_with_counts(tmp_path, counts, clear_controls=True)
    res, _ = check_dataset_dir(ds, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any(err_substr in e for e in res.hard_errors), res.hard_errors


def test_empty_unresolved_identifier_is_an_error(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    ds = _copy_demo_with_counts(tmp_path, counts)
    (ds / "parse.py").write_text(
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    c = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    c['feature_id'] = ['UNRESOLVED:'] + list(c['gene_symbol'].iloc[1:])\n"
        "    return s, c.drop(columns=['gene_symbol']).set_index('feature_id')\n",
        encoding="utf-8",
    )
    res, _ = check_dataset_dir(ds, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any("Empty 'UNRESOLVED:' feature identifier" in e for e in res.hard_errors)


def test_sdk_map_features_rejects_empty_unresolved_and_normalizes_missing() -> None:
    raw = ["Atf4", None, float("nan"), pd.NA, "UNRESOLVED:", "UNRESOLVED:   ", "UNRESOLVED:\t\n", "UNRESOLVED:  spaced  "]
    mapping, rate = sdk.map_features(raw, taxon=MOUSE, repo_root=REPO_ROOT)
    assert mapping == {
        "Atf4": "ENSMUSG00000042406",
        "UNRESOLVED:  spaced": "UNRESOLVED:spaced",
    }
    assert rate == pytest.approx(1 / len(raw))


@pytest.mark.parametrize(
    "bad_fid, substr",
    [
        ("", "Empty or non-string"),
        ("   ", "Empty or non-string"),
        (0, "Empty or non-string"),
        ("multi\nline_feature", "forbidden control or newline"),
        ("tab\tfeature", "forbidden control or newline"),
        ("cr\rfeature", "forbidden control or newline"),
        ("nul\x00feature", "forbidden control or newline"),
    ],
)
def test_check_dataset_tables_rejects_blank_nonstring_and_control_features(bad_fid, substr: str) -> None:
    manifest, contrasts, _ = load_dataset_docs(DEMO_DS, DEMO_ROOT)
    samples, matrix = _execute_adapter(DEMO_DS / "parse.py", DEMO_DS / "fixtures")
    reg = Registry.load(DEMO_ROOT)
    bad_mat = matrix.copy()
    bad_mat.index = [bad_fid, *list(bad_mat.index[1:])]
    res, _ = check_dataset_tables(manifest, contrasts, samples, bad_mat, reg)
    assert not res.passed
    assert any(substr in e for e in res.hard_errors), res.hard_errors


def test_write_unmapped_features_csv_neutralizes_formulas_and_newlines(tmp_path: Path) -> None:
    payloads = [
        "=CMD|'/C calc'!A0",
        "+1+1",
        "-1+1",
        "@SUM(1+1)",
        "\t=1+1",
        "\r=1+1",
        "  =1+1",
        'UNRESOLVED:=HYPERLINK("http://example.com","x")',
        "multi\nline_feature",
    ]
    out_csv = write_unmapped_features_csv(tmp_path / "out", "=DS", payloads)
    rows = _read_unmapped_csv(out_csv)
    assert len(rows) == len(payloads)
    assert all(r["dataset_id"] == "'=DS" for r in rows)
    for row in rows[:7]:
        assert row["feature_id"].startswith("'")
        assert row["source_id"].startswith("'")
    assert rows[7]["source_id"].startswith("'=")
    assert "\n" not in rows[8]["feature_id"] and "\r" not in rows[8]["feature_id"]


def test_unmapped_artifact_refuses_symlinks_fifos_and_oversized_outputs(tmp_path: Path) -> None:
    real_target = tmp_path / "real_target"
    real_target.mkdir()
    sym_dir = tmp_path / "sym_out"
    sym_dir.symlink_to(real_target)
    with pytest.raises(ValueError, match=r"Refusing .*that is a symlink"):
        write_unmapped_features_csv(sym_dir, "DS", ["UNRESOLVED:foo"])
    assert not (real_target / "unmapped_features.csv").exists()

    # Symlinked target file must not be overwritten.
    secret = tmp_path / "secret.txt"
    secret.write_text("do_not_touch", encoding="utf-8")
    out_dir = tmp_path / "out_dir"
    out_dir.mkdir()
    (out_dir / "unmapped_features.csv").symlink_to(secret)
    with pytest.raises(ValueError, match=r"Refusing .*that is a symlink"):
        write_unmapped_features_csv(out_dir, "DS", ["UNRESOLVED:foo"])
    assert secret.read_text(encoding="utf-8") == "do_not_touch"

    # FIFO target must fail immediately without blocking.
    fifo_dir = tmp_path / "fifo_dir"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "unmapped_features.csv")
    with pytest.raises(ValueError, match="not a regular file"):
        write_unmapped_features_csv(fifo_dir, "DS", ["UNRESOLVED:foo"])

    # Size and row caps fail cleanly.
    with pytest.raises(ValueError, match="exceeding cap"):
        write_unmapped_features_csv(tmp_path / "cap1", "DS", ["UNRESOLVED:a", "UNRESOLVED:b"], max_rows=1)
    with pytest.raises(ValueError, match="byte cap"):
        write_unmapped_features_csv(tmp_path / "cap2", "DS", ["UNRESOLVED:" + "x" * 200], max_bytes=50)

    # check_dataset_dir, parse_dataset_to_tables, and run_models_from_tables also refuse symlinked dirs.
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    counts.at[0, "gene_symbol"] = "NovelSym"
    ds = _copy_demo_with_counts(tmp_path / "ds_copy", counts, clear_controls=True)
    with pytest.raises(ValueError, match="symlink"):
        check_dataset_dir(ds, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=sym_dir)
    sym_tables = tmp_path / "sym_tables"
    sym_tables.symlink_to(real_target)
    with pytest.raises(ValueError, match="symlink"):
        parse_dataset_to_tables(ds, sym_tables, repo_root=DEMO_ROOT, execute_untrusted=True)
    tables_dir = tmp_path / "real_tables"
    parse_dataset_to_tables(ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    with pytest.raises(ValueError, match="symlink"):
        run_models_from_tables(ds, tables_dir, sym_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)


def test_failed_check_writes_no_artifact_and_clears_stale_file(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    counts.at[0, "gene_symbol"] = "NovelX"
    ds = _copy_demo_with_counts(tmp_path, counts, clear_controls=True)
    out_dir = tmp_path / "check_out"
    res, _ = check_dataset_dir(ds, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=out_dir)
    assert res.passed and (out_dir / "unmapped_features.csv").is_file()

    # Re-running cleanly into the same out_dir with 0 unmapped features removes stale unmapped_features.csv.
    clean_res, _ = check_dataset_dir(DEMO_DS, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=out_dir)
    assert clean_res.passed and not (out_dir / "unmapped_features.csv").exists()

    # A failing check never writes unmapped_features.csv.
    bad_counts = counts.iloc[:4].copy()
    bad_counts["gene_symbol"] = ["HLA-A", "HLA-B", "CXCL8", "APOL1"]
    bad_ds = _copy_demo_with_counts(tmp_path / "bad", bad_counts, clear_controls=True)
    bad_out = tmp_path / "bad_out"
    bad_res, _ = check_dataset_dir(bad_ds, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=bad_out)
    assert not bad_res.passed and not (bad_out / "unmapped_features.csv").exists()


def test_disease_view_treats_mapped_false_without_prefix_as_not_testable() -> None:
    contrast_df = pd.DataFrame(
        [
            {
                "model_id": mid,
                "model_status": "estimable",
                "feature_id": "RAW_CUSTOM_FEATURE",
                "feature_type": "molecular_or_trait",
                "effect": 1.5,
                "effect_metric": "log2FC",
                "std_error": 0.2,
                "p_value": 1e-4,
                "q_value": 1e-3,
                "n_units_case": 5,
                "n_units_ref": 5,
                "measured": True,
                "mapped": False,
                "normalization_method": "library_size",
                "normalization_flag": "methods_agree",
            }
            for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted")
        ]
    )
    ev = classify_recomputed_link(
        {"claim_id": "c01", "direction": "increase", "object": {"id": "RAW_CUSTOM_FEATURE"}},
        {"contrast_id": "DS.c", "feature_id": "RAW_CUSTOM_FEATURE", "link_status": "proposed", "link_type": "same_experiment"},
        contrast_df,
        [],
        1,
    )
    assert ev["agreement_label"] == "not testable" and "unmapped" in ev["not_testable_reason"]


def test_cli_check_dataset_out_dir_writes_unmapped_features_csv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    counts.at[0, "gene_symbol"] = "NovelCliSym"
    ds = _copy_demo_with_counts(tmp_path, counts, clear_controls=True)
    cli_out = tmp_path / "cli_out"
    monkeypatch.chdir(REPO_ROOT)

    assert cli.main(["check-dataset", str(ds), "--i-wrote-this-adapter", "--out-dir", str(cli_out)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["passed"] is True
    assert payload["info"]["unmapped_features_file"] == "unmapped_features.csv"
    rows = _read_unmapped_csv(cli_out / "unmapped_features.csv")
    assert len(rows) == 1
    assert rows[0]["feature_id"] == "UNRESOLVED:NovelCliSym"
    assert rows[0]["source_id"] == "NovelCliSym"


def test_demo_adapter_retains_empty_ids_so_checker_fails_loudly(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    free = [i for i, sym in enumerate(counts["gene_symbol"]) if sym not in {"Atf4", "Csf1r", "Xist", "Ddx3y"}]
    counts.at[free[0], "gene_symbol"] = None
    counts.at[free[1], "gene_symbol"] = ""
    ds = _copy_demo_with_counts(tmp_path, counts)

    res, _ = check_dataset_dir(ds, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res.passed
    assert any("Empty or non-string feature identifier" in e for e in res.hard_errors), res.hard_errors


def test_species_mismatch_thresholds_and_mouse_unmapped_symbols(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    protected = {"Atf4", "Csf1r", "Xist", "Ddx3y"}
    free = [i for i, sym in enumerate(counts["gene_symbol"]) if sym not in protected]

    # B3: 40/43 mapped mouse genes + 3 genuine unmapped mouse symbols (which happen to exist in other taxa) must pass.
    mouse_ok = counts.copy()
    for idx, sym in zip(free, ["Defa4", "Ear7", "H2afb1"]):
        mouse_ok.at[idx, "gene_symbol"] = sym
    res_ok, _ = check_dataset_dir(_copy_demo_with_counts(tmp_path / "ok", mouse_ok), repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res_ok.passed, res_ok.hard_errors
    assert res_ok.info["n_unmapped_features"] == 3

    # c8: 10 of 43 features (~23%, >= 20% and < 90%, <= 33 mapped) match other-species symbols -> fail loudly.
    human_mix = counts.copy()
    human_10 = ["HLA-A", "HLA-B", "HLA-C", "HLA-DRA", "HLA-DRB1", "HLA-DQA1", "HLA-DQB1", "CXCL8", "APOL1", "IL32"]
    for idx, sym in zip(free, human_10):
        human_mix.at[idx, "gene_symbol"] = sym
    res_20, _ = check_dataset_dir(_copy_demo_with_counts(tmp_path / "pct20", human_mix), repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res_20.passed
    assert any("Species mismatch" in e for e in res_20.hard_errors), res_20.hard_errors

    # c9: 1 mapped + 10 novel unmapped + 2 human-only (2 > 1 mapped, < 3, < 20% of 13) -> fail loudly.
    small = counts.iloc[:13].copy()
    small["gene_symbol"] = ["Atf4", *(f"NovelMouseGene_{k}" for k in range(10)), "HLA-A", "HLA-B"]
    res_gt_mapped, _ = check_dataset_dir(
        _copy_demo_with_counts(tmp_path / "gt_mapped", small, clear_controls=True),
        repo_root=DEMO_ROOT,
        execute_untrusted=True,
    )
    assert not res_gt_mapped.passed
    assert any("Species mismatch" in e for e in res_gt_mapped.hard_errors), res_gt_mapped.hard_errors


def test_versioned_ensembl_ids_and_own_species_prefix_handling() -> None:
    mapping, rate = sdk.map_features(
        ["ENSMUSG00000042406.15", "ENSG00000141510.12"], taxon=MOUSE, repo_root=REPO_ROOT
    )
    assert mapping == {
        "ENSMUSG00000042406.15": "ENSMUSG00000042406",
        "ENSG00000141510.12": "UNRESOLVED:ENSG00000141510.12",
    }
    assert rate == pytest.approx(0.5)

    manifest, contrasts, _ = load_dataset_docs(DEMO_DS, DEMO_ROOT)
    samples, matrix = _execute_adapter(DEMO_DS / "parse.py", DEMO_DS / "fixtures")
    reg = Registry.load(DEMO_ROOT)
    # Unmapped Ensembl gene ID with the declared taxon's own prefix (ENSMUSG) must not be rejected as foreign.
    manifest_no_ctrl = {**manifest, "positive_controls": []}
    own_unmapped = matrix.copy()
    own_unmapped.index = ["UNRESOLVED:ENSMUSG99900000001.1", *list(own_unmapped.index[1:])]
    res_own, _ = check_dataset_tables(manifest_no_ctrl, contrasts, samples, own_unmapped, reg)
    assert res_own.passed, res_own.hard_errors

    # All-versioned unmapped own-taxon Ensembl IDs also stay unresolved without a species-mismatch error.
    contrasts_no_marker = [{**c, "composition_marker_column": None} for c in contrasts]
    all_own = matrix.iloc[:4].copy()
    all_own.index = [f"UNRESOLVED:ENSMUSG9990000000{i}.2" for i in range(4)]
    res_all_own, _ = check_dataset_tables(manifest_no_ctrl, contrasts_no_marker, samples, all_own, reg)
    assert res_all_own.passed, res_all_own.hard_errors


def test_wrong_id_type_majority_threshold_and_single_numeric_unmapped(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    # F2: 1 numeric ID among 4 unmapped features (25% < 50%) is kept unresolved rather than refused.
    one_num = counts.iloc[:4].copy()
    one_num["gene_symbol"] = ["NovelA", "NovelB", "NovelC", "12345"]
    res_ok, _ = check_dataset_dir(
        _copy_demo_with_counts(tmp_path / "one_num", one_num, clear_controls=True),
        repo_root=DEMO_ROOT,
        execute_untrusted=True,
    )
    assert res_ok.passed, res_ok.hard_errors
    assert res_ok.info["n_unmapped_features"] == 4

    # c12: 6 wrong-ID rows out of 10 total (60% >= 50%, < 99%) must still fail loudly.
    six_of_ten = counts.iloc[:10].copy()
    protected = ["Atf4", "Csf1r", "Xist", "Ddx3y"]
    six_of_ten["gene_symbol"] = protected + [f"ENSMUST0000000567{k}" for k in range(6)]
    res_bad, _ = check_dataset_dir(
        _copy_demo_with_counts(tmp_path / "six_of_ten", six_of_ten),
        repo_root=DEMO_ROOT,
        execute_untrusted=True,
    )
    assert not res_bad.passed
    assert any("Wrong feature ID type" in e for e in res_bad.hard_errors), res_bad.hard_errors


def test_empty_matrix_rejected_and_stale_csv_cleared_across_parse_and_models(tmp_path: Path) -> None:
    manifest, contrasts, _ = load_dataset_docs(DEMO_DS, DEMO_ROOT)
    samples, matrix = _execute_adapter(DEMO_DS / "parse.py", DEMO_DS / "fixtures")
    reg = Registry.load(DEMO_ROOT)
    empty_res, _ = check_dataset_tables({**manifest, "positive_controls": []}, contrasts, samples, matrix.iloc[0:0], reg)
    assert not empty_res.passed
    assert any("no features" in e for e in empty_res.hard_errors)

    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    counts.at[0, "gene_symbol"] = "NovelStale"
    ds = _copy_demo_with_counts(tmp_path, counts, clear_controls=True)

    tables_dir = tmp_path / "tables"
    parse_dataset_to_tables(ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert (tables_dir / "unmapped_features.csv").is_file()
    parse_dataset_to_tables(DEMO_DS, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not (tables_dir / "unmapped_features.csv").exists()

    out_dir = tmp_path / "models_out"
    parse_dataset_to_tables(ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    run_models_from_tables(ds, tables_dir, out_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)
    assert (out_dir / "unmapped_features.csv").is_file()
    parse_dataset_to_tables(DEMO_DS, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    run_models_from_tables(DEMO_DS, tables_dir, out_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)
    assert not (out_dir / "unmapped_features.csv").exists()


def test_bare_unprefixed_unmapped_features_mark_mapped_false_across_all_models(tmp_path: Path) -> None:
    counts = pd.read_csv(DEMO_DS / "fixtures" / "raw_counts.tsv", sep="\t")
    protected = {"Atf4", "Csf1r", "Xist", "Ddx3y"}
    target_idx = next(i for i, sym in enumerate(counts["gene_symbol"]) if sym not in protected)
    counts.at[target_idx, "gene_symbol"] = "BareNovelFeature"

    bare_parse = (
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    c = sdk.read_tsv(input_dir, 'raw_counts.tsv')\n"
        "    raw_ids = c['gene_symbol'].where(c['gene_symbol'].notna(), '').astype(str).str.strip()\n"
        "    mp, _ = sdk.map_features(raw_ids, taxon='NCBITaxon:10090', keep_unmapped=False)\n"
        "    c['feature_id'] = raw_ids.map(mp).fillna(raw_ids)\n"
        "    return s, c.drop(columns=['gene_symbol']).set_index('feature_id')\n"
    )

    # Path A: replicate m0, m1, and m2 with an index-feature marker (kills m1, m4, m5, m6).
    ds_rep = _copy_demo_with_counts(tmp_path / "rep_mode", counts)
    (ds_rep / "parse.py").write_text(bare_parse, encoding="utf-8")
    out_rep = tmp_path / "out_rep"
    run_dataset_models(ds_rep, out_dir=out_rep, repo_root=DEMO_ROOT, execute_untrusted=True)
    obs_rep = pq.read_table(out_rep / "GSE_DEMO_01.rapa_vs_veh_liver.parquet").to_pandas()
    for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"):
        sub = obs_rep[(obs_rep["model_id"] == mid) & (obs_rep["feature_type"] == "molecular_or_trait")]
        bare_rows = sub[sub["feature_id"] == "BareNovelFeature"]
        assert len(bare_rows) == 1 and not bool(bare_rows.iloc[0]["mapped"]), (mid, bare_rows)
        assert sub[sub["feature_id"] != "BareNovelFeature"]["mapped"].all(), mid

    # Path B: sample-level m0 + metadata-column m2 (kills m3 and m7).
    ds_samp = _copy_demo_with_counts(tmp_path / "samp_mode", counts)
    (ds_samp / "parse.py").write_text(bare_parse, encoding="utf-8")
    ss_path = ds_samp / "fixtures" / "sample_sheet.tsv"
    ss_df = pd.read_csv(ss_path, sep="\t")
    ss_df["comp_col"] = [float(i % 5 + 1) + 0.1 * (i // 4) for i in range(len(ss_df))]
    ss_df.to_csv(ss_path, sep="\t", index=False)
    man = yaml.safe_load((ds_samp / "manifest.yaml").read_text(encoding="utf-8"))
    man["sources"][0]["sha256"] = hashlib.sha256(ss_path.read_bytes()).hexdigest()
    man["sources"][0]["bytes"] = ss_path.stat().st_size
    (ds_samp / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
    cpath = ds_samp / "contrasts" / "rapa_vs_veh_liver.yaml"
    cdoc = yaml.safe_load(cpath.read_text(encoding="utf-8"))
    cdoc["author_model_spec"]["unit"] = "sample"
    cdoc["composition_marker_column"] = "comp_col"
    cpath.write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")

    out_samp = tmp_path / "out_samp"
    run_dataset_models(ds_samp, out_dir=out_samp, repo_root=DEMO_ROOT, execute_untrusted=True)
    obs_samp = pq.read_table(out_samp / "GSE_DEMO_01.rapa_vs_veh_liver.parquet").to_pandas()
    for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"):
        sub = obs_samp[(obs_samp["model_id"] == mid) & (obs_samp["feature_type"] == "molecular_or_trait")]
        bare_rows = sub[sub["feature_id"] == "BareNovelFeature"]
        assert len(bare_rows) == 1 and not bool(bare_rows.iloc[0]["mapped"]), (mid, bare_rows)


def test_cross_taxon_hits_same_taxon_guard() -> None:
    reg = Registry.load(REPO_ROOT)
    assert reg.cross_taxon_hits(["Atf4"], MOUSE) == {"id_hits": [], "other_taxon_names": []}


def test_compile_excludes_unresolved_from_priors_repro_and_unmentioned_hits(tmp_path: Path) -> None:
    iso_root = tmp_path / "iso_root"
    iso_root.mkdir()
    for name in ("concepts", "registry", "schema", "signatures"):
        (iso_root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    (iso_root / "datasets").mkdir()
    (iso_root / "papers").mkdir()

    # Build 5 synthetic contrasts with significant UNRESOLVED:SharedUnres to verify empirical priors ignore unresolved IDs.
    vec_dir = tmp_path / "vectors"
    vec_dir.mkdir()
    contrasts_meta = []
    for k in range(5):
        ds_id = f"GSE_SYN_{k}"
        cid = f"{ds_id}.c1"
        ddir = iso_root / "datasets" / ds_id
        shutil.copytree(DEMO_DS, ddir)
        man = yaml.safe_load((ddir / "manifest.yaml").read_text(encoding="utf-8"))
        man["dataset_id"] = ds_id
        (ddir / "manifest.yaml").write_text(yaml.safe_dump(man, sort_keys=False), encoding="utf-8")
        for old_cf in (ddir / "contrasts").glob("*.yaml"):
            cdoc = yaml.safe_load(old_cf.read_text(encoding="utf-8"))
            old_cf.unlink()
            cdoc["dataset_id"] = ds_id
            cdoc["contrast_id"] = cid
            (ddir / "contrasts" / "c1.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
        contrasts_meta.append(cid)
        rows = []
        for mid in ("m0_author", "m1_replicate_adjusted", "m2_composition_adjusted"):
            for fid, mapped_val, eff, qv in (
                ("ENSMUSG00000042406", True, 1.5, 0.001),
                ("UNRESOLVED:SharedUnres", False, 3.0, 0.001),
            ):
                rows.append(
                    {
                        "contrast_id": cid,
                        "model_id": mid,
                        "model_status": "estimable",
                        "feature_id": fid,
                        "feature_type": "molecular_or_trait",
                        "effect": eff,
                        "effect_metric": "log2FC",
                        "std_error": 0.2,
                        "p_value": 1e-4,
                        "q_value": qv,
                        "z_stat": 4.0,
                        "n_units_case": 5,
                        "n_units_ref": 5,
                        "n_eff": 5.0,
                        "mean_abundance": 5.0,
                        "fraction_detected_case": 1.0,
                        "fraction_detected_ref": 1.0,
                        "hurdle_p_value": 1.0,
                        "measured": True,
                        "mapped": mapped_val,
                    }
                )
        pq.write_table(pd.DataFrame(rows).pipe(lambda df: __import__("pyarrow").Table.from_pandas(df, preserve_index=False)), vec_dir / f"{cid}.parquet")

    # Copy demo paper and point one link to UNRESOLVED:SharedUnres on GSE_SYN_0.c1.
    pdir = iso_root / "papers" / "PMC_DEMO" / "PMC0000001"
    shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", pdir)
    (pdir / "links.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": "PMC0000001",
                "links": [
                    {
                        "claim_id": "PMC0000001.c01",
                        "contrast_id": contrasts_meta[0],
                        "link_status": "proposed",
                        "link_type": "same_experiment",
                        "variable_match": "exact",
                        "context_match": "exact",
                        "modality_match": "same",
                        "feature_id": "UNRESOLVED:SharedUnres",
                        "notes": "Synthetic link to unresolved feature.",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "compiled.sqlite"
    compile_map(vec_dir, db_path, repo_root=iso_root)
    with sqlite3.connect(db_path) as conn:
        n_obs = conn.execute("SELECT COUNT(*) FROM observations WHERE feature_id = 'UNRESOLVED:SharedUnres'").fetchone()[0]
        assert n_obs == 15  # 5 contrasts * 3 models retained
        # Empirical priors must NOT mark UNRESOLVED:SharedUnres as a generic responder.
        is_gen = conn.execute(
            "SELECT DISTINCT is_generic_responder FROM observations WHERE feature_id = 'UNRESOLVED:SharedUnres'"
        ).fetchall()
        assert is_gen == [(0,)]
        # Link reproduction must NOT score an unresolved feature as reproduced/discrepant.
        repro_status = conn.execute("SELECT reproduction_status FROM links").fetchone()[0]
        assert repro_status == "not_computable"

    report = render_question_view(db_path)
    assert "UNRESOLVED:SharedUnres" not in report
    assert "not_computable" in report
