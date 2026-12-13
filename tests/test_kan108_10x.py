"""KAN-108: bounded-memory 10x MTX/H5 readers, manifest pinning, m0_author handling, and GSE229549 checks."""

from __future__ import annotations

import builtins
import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import zlib

import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import pytest
import scipy.sparse as sp
from scipy import stats as sp_stats
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEMO_ROOT = REPO_ROOT / "examples"
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import _tenx, sdk
from a4b.ast_guard import ALLOWED_SDK_EXPORTS, lint_adapter_ast
from a4b.checker import (
    MAX_READER_EXCLUSIONS_ROWS,
    MATRIX_INDEX_COLUMN,
    MATRIX_TABLE_NAME,
    READER_EXCLUSIONS_COLUMNS,
    READER_EXCLUSIONS_FILE,
    SAMPLES_TABLE_NAME,
    TABLES_RECORD_NAME,
    AdapterExecutionError,
    _execute_adapter,
    _undeclared_reads,
    _validate_reader_reports,
    _write_sanitized_csv,
    check_dataset_dir,
    check_dataset_tables,
    hash_tables,
    load_dataset_docs,
    load_dataset_tables,
    parse_dataset_to_tables,
    write_reader_exclusions_csv,
)
from a4b.compiler import _link_model_comparison, compile_map, render_question_view
from a4b.models import run_dataset_models, run_models_from_tables
from a4b.registry import Registry
from a4b.verification import write_claim_verifications


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_10x_mtx(
    folder: Path,
    dense: np.ndarray,
    features: list[tuple[str, ...]],
    barcodes: list[str],
    *,
    prefix: str = "",
    gzipped: bool = True,
    field: str = "integer",
    features_name: str | None = None,
) -> tuple[str, str, str]:
    """Write a synthetic 10x MatrixMarket triplet and return (matrix_file, features_file, barcodes_file)."""
    ext = ".gz" if gzipped else ""
    mtx_name = f"{prefix}matrix.mtx{ext}"
    feat_base = features_name if features_name is not None else ("features.tsv" if len(features[0]) >= 3 else "genes.tsv")
    feat_name = f"{prefix}{feat_base}{ext}" if not feat_base.endswith(".gz") else f"{prefix}{feat_base}"
    bc_name = f"{prefix}barcodes.tsv{ext}"

    n_rows, n_cols = dense.shape
    assert len(features) == n_rows and len(barcodes) == n_cols
    rows, cols = np.nonzero(dense)
    lines = [
        f"%%MatrixMarket matrix coordinate {field} general",
        "% synthetic 10x test fixture",
        f"{n_rows} {n_cols} {len(rows)}",
    ]
    for r, c in zip(rows, cols):
        val = int(dense[r, c]) if field == "integer" else float(dense[r, c])
        lines.append(f"{r + 1} {c + 1} {val}")
    mtx_text = "\n".join(lines) + "\n"
    feat_text = "\n".join("\t".join(row) for row in features) + "\n"
    bc_text = "\n".join(barcodes) + "\n"

    def _emit(name: str, text: str) -> None:
        raw = text.encode("utf-8")
        if name.endswith(".gz"):
            (folder / name).write_bytes(gzip.compress(raw))
        else:
            (folder / name).write_bytes(raw)

    _emit(mtx_name, mtx_text)
    _emit(feat_name, feat_text)
    _emit(bc_name, bc_text)
    return mtx_name, feat_name, bc_name


def _write_10x_h5_v3(
    path: Path,
    dense: np.ndarray,
    feature_ids: list[str],
    feature_names: list[str],
    feature_types: list[str] | None,
    barcodes: list[str],
    *,
    genomes: list[str] | None = None,
    dtype=np.int32,
) -> None:
    """Write a synthetic CellRanger v3 (/matrix/...) HDF5 file."""
    h5py = pytest.importorskip("h5py")
    csc = sp.csc_matrix(dense.astype(dtype))
    with h5py.File(path, "w") as fh:
        grp = fh.create_group("matrix")
        grp.create_dataset("data", data=csc.data)
        grp.create_dataset("indices", data=csc.indices.astype(np.int32))
        grp.create_dataset("indptr", data=csc.indptr.astype(np.int64))
        grp.create_dataset("shape", data=np.array(csc.shape, dtype=np.int64))
        grp.create_dataset("barcodes", data=np.array([b.encode("utf-8") for b in barcodes]))
        fgrp = grp.create_group("features")
        fgrp.create_dataset("id", data=np.array([s.encode("utf-8") for s in feature_ids]))
        fgrp.create_dataset("name", data=np.array([s.encode("utf-8") for s in feature_names]))
        if feature_types is not None:
            fgrp.create_dataset("feature_type", data=np.array([s.encode("utf-8") for s in feature_types]))
        if genomes is not None:
            fgrp.create_dataset("genome", data=np.array([s.encode("utf-8") for s in genomes]))


def _write_10x_h5_v2(
    path: Path,
    dense: np.ndarray,
    gene_ids: list[str],
    gene_names: list[str],
    barcodes: list[str],
    *,
    genome: str = "FAKE_GENOME_V2",
    dtype=np.int32,
) -> None:
    """Write a synthetic CellRanger v2 (/<genome>/...) HDF5 file."""
    h5py = pytest.importorskip("h5py")
    csc = sp.csc_matrix(dense.astype(dtype))
    with h5py.File(path, "w") as fh:
        grp = fh.create_group(genome)
        grp.create_dataset("data", data=csc.data)
        grp.create_dataset("indices", data=csc.indices.astype(np.int32))
        grp.create_dataset("indptr", data=csc.indptr.astype(np.int64))
        grp.create_dataset("shape", data=np.array(csc.shape, dtype=np.int64))
        grp.create_dataset("barcodes", data=np.array([b.encode("utf-8") for b in barcodes]))
        grp.create_dataset("genes", data=np.array([s.encode("utf-8") for s in gene_ids]))
        grp.create_dataset("gene_names", data=np.array([s.encode("utf-8") for s in gene_names]))


# --- 1. Memory estimator & harness-enforced budget ceiling ---


def test_estimate_10x_memory_mb_scales_honestly_across_all_terms() -> None:
    est = sdk.estimate_10x_memory_mb(n_features=32_285, n_cells=60_000, nnz=15_866_238, dtype_bytes=8)
    assert set(est) == {"pseudobulk_mb", "sparse_mb", "dense_mb"}
    assert est["pseudobulk_mb"] < 20.0
    assert est["pseudobulk_mb"] < est["sparse_mb"] < est["dense_mb"]
    assert est["dense_mb"] == pytest.approx((32_285 * 60_000 * 8) / (1024 * 1024))
    assert 400.0 <= est["sparse_mb"] <= 1200.0

    # Scaling n_cells at nnz=0 increases both sparse_mb and pseudobulk_mb
    small_cells = sdk.estimate_10x_memory_mb(n_features=100, n_cells=10, nnz=0, dtype_bytes=8)
    many_cells = sdk.estimate_10x_memory_mb(n_features=100, n_cells=1_000_000, nnz=0, dtype_bytes=8)
    assert many_cells["sparse_mb"] - small_cells["sparse_mb"] > 50.0
    assert many_cells["pseudobulk_mb"] - small_cells["pseudobulk_mb"] > 50.0

    # Scaling nnz increases sparse_mb by >= 30 B/nnz
    zero_nnz = sdk.estimate_10x_memory_mb(n_features=1000, n_cells=1000, nnz=0, dtype_bytes=8)
    big_nnz = sdk.estimate_10x_memory_mb(n_features=1000, n_cells=1000, nnz=10_000_000, dtype_bytes=8)
    assert big_nnz["sparse_mb"] - zero_nnz["sparse_mb"] > 300.0

    with pytest.raises(ValueError):
        sdk.estimate_10x_memory_mb(-1, 10, 5)
    with pytest.raises(ValueError):
        sdk.estimate_10x_memory_mb(10, 10, 5, dtype_bytes=0)


def test_harness_memory_ceiling_rejects_oversized_contributor_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense = np.array([[2, 1], [0, 3]], dtype=np.int32)
    features = [("FAKE_G1", "N1", "Gene Expression"), ("FAKE_G2", "N2", "Gene Expression")]
    barcodes = ["FAKE_C1", "FAKE_C2"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes)

    with pytest.raises(ValueError, match="harness limit"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=1e9)
    with pytest.raises(ValueError, match="harness limit"):
        sdk.read_10x_mtx_sparse(str(tmp_path), mtx, feat, bc, max_memory_mb=1e9)

    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "64")
    with pytest.raises(ValueError, match="harness limit"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=128.0)
    pb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)
    assert pb.to_dict() == {"FAKE_G1": 3, "FAKE_G2": 3}

    # Runtime mutation of module constants or env inside _adapter_execution_guard cannot raise ceiling
    monkeypatch.delenv("A4B_MAX_MEMORY_MB", raising=False)
    monkeypatch.setattr(_tenx, "HARD_MAX_MEMORY_MB", 1e9)
    monkeypatch.setattr(_tenx, "DEFAULT_MAX_MEMORY_MB", 1e9)
    with pytest.raises(ValueError, match="harness limit"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=5e8)
    with _tenx._adapter_execution_guard():
        monkeypatch.setenv("A4B_MAX_MEMORY_MB", "1000000")
        with pytest.raises(ValueError, match="harness limit"):
            sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=999999.0)


def test_live_rss_raw_file_budget_and_baseline_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense = np.array([[2, 1, 0, 4, 1], [0, 3, 2, 1, 5]], dtype=np.int32)
    features = [("FAKE_G1", "N1", "Gene Expression"), ("FAKE_G2", "N2", "Gene Expression")]
    barcodes = [f"FAKE_C{i}" for i in range(5)]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, gzipped=False)

    # Comment-padded file > limit_mb while matrix dims are 2x5
    padded = tmp_path / "padded.mtx"
    padded.write_text(
        "%%MatrixMarket matrix coordinate integer general\n"
        + ("% " + "x" * 100 + "\n") * 250
        + "2 5 1\n1 1 5\n",
        encoding="utf-8",
    )
    with pytest.raises(MemoryError, match="Raw input file size"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "padded.mtx", feat, bc, max_memory_mb=0.01)

    # Baseline RSS recorded on first call and enforced against cumulative budget
    monkeypatch.setattr(_tenx, "_BASELINE_RSS_MB", None)
    monkeypatch.delenv("A4B_MAX_MEMORY_MB", raising=False)
    sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "50")
    monkeypatch.setattr(_tenx, "_current_rss_mb", lambda: 99_999.0)
    with pytest.raises(MemoryError, match="Cumulative working memory"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)

    # Cumulative live_delta_mb + needed_mb > hard_limit check
    (tmp_path / "med_hdr.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n1000 1000 600000\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "60")
    monkeypatch.setattr(_tenx, "_BASELINE_RSS_MB", 100.0)
    monkeypatch.setattr(_tenx, "_current_rss_mb", lambda: 130.0)
    with pytest.raises(MemoryError, match="Cumulative working memory"):
        sdk.read_10x_mtx_sparse(str(tmp_path), "med_hdr.mtx", feat, bc, max_memory_mb=55.0)

    # Post-load RSS delta check
    loaded = [False]
    orig_stream = _tenx._stream_mtx_entries

    def _mark_loaded(*args, **kwargs):
        out = orig_stream(*args, **kwargs)
        loaded[0] = True
        return out

    monkeypatch.setattr(_tenx, "_stream_mtx_entries", _mark_loaded)
    monkeypatch.setattr(_tenx, "_current_rss_mb", lambda: 180.0 if loaded[0] else 105.0)
    monkeypatch.setattr(_tenx, "_peak_rss_mb", lambda: 105.0)
    with pytest.raises(MemoryError, match="Process live RSS delta"):
        sdk.read_10x_mtx_sparse(str(tmp_path), mtx, feat, bc, max_memory_mb=55.0)


# --- 2. 10x v3 & v2 MTX pseudobulk, Probe 15 edge cases, and explicit exclusion reporting ---


def test_read_10x_mtx_v3_pseudobulk_filters_and_reports_exclusions(tmp_path: Path) -> None:
    dense = np.array(
        [
            [3, 0, 5, 2],  # FAKE_G001 (Gene Expression)
            [0, 4, 1, 0],  # FAKE_G002 (Gene Expression)
            [9, 9, 9, 9],  # FAKE_AB01 (Antibody Capture -> excluded)
            [2, 1, 0, 7],  # FAKE_G003 (Gene Expression)
        ],
        dtype=np.int64,
    )
    features = [
        ("FAKE_G001", "FAKE_SYM_1", "Gene Expression"),
        ("FAKE_G002", "FAKE_SYM_2", "Gene Expression"),
        ("FAKE_AB01", "FAKE_PROT_1", "Antibody Capture"),
        ("FAKE_G003", "FAKE_SYM_3", "Gene Expression"),
    ]
    barcodes = ["FAKE_BC_01-1", "FAKE_BC_02-1", "FAKE_BC_03-1", "FAKE_BC_04-1"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, gzipped=True)

    pb, report = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, return_report=True)
    assert isinstance(pb, pd.Series)
    assert list(pb.index) == ["FAKE_G001", "FAKE_G002", "FAKE_G003"]
    assert pb.tolist() == [10, 5, 10]
    assert np.issubdtype(pb.dtype, np.integer)
    assert report["n_features_total"] == 4
    assert report["n_features_kept"] == 3
    assert report["n_features_dropped"] == 1
    assert report["dropped_features"] == ["FAKE_AB01"]
    assert report["dropped_feature_types"] == {"Antibody Capture": 1}
    assert report["exclusions"] == [{"kind": "feature", "id": "FAKE_AB01", "reason": "feature_type=Antibody Capture"}]

    # Partial cell_barcodes mismatch fails loudly by default
    with pytest.raises(ValueError, match="unmatched barcode"):
        sdk.read_10x_mtx_pseudobulk(
            str(tmp_path),
            mtx,
            feat,
            bc,
            cell_barcodes=["FAKE_BC_01-1", "FAKE_BC_03-1", "FAKE_BC_MISSING-1"],
        )

    # Explicit allow_missing_barcodes=True succeeds and reports unmatched barcodes
    subset, sub_rep = sdk.read_10x_mtx_pseudobulk(
        str(tmp_path),
        mtx,
        feat,
        bc,
        cell_barcodes=["FAKE_BC_01-1", "FAKE_BC_03-1", "FAKE_BC_MISSING-1"],
        allow_missing_barcodes=True,
        return_report=True,
    )
    assert subset.tolist() == [8, 1, 2]
    assert sub_rep["n_cells_kept"] == 2
    assert sub_rep["n_cells_dropped"] == 2
    assert sub_rep["n_requested_unmatched"] == 1
    assert sub_rep["unmatched_barcodes"] == ["FAKE_BC_MISSING-1"]
    assert {"kind": "requested_barcode", "id": "FAKE_BC_MISSING-1", "reason": "not_in_barcodes_file"} in sub_rep["exclusions"]

    # Feature column = 1 (gene symbol) works when unique
    by_sym = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, feature_col=1)
    assert list(by_sym.index) == ["FAKE_SYM_1", "FAKE_SYM_2", "FAKE_SYM_3"]
    assert by_sym.tolist() == [10, 5, 10]


def test_probe15_mtx_reader_edge_cases_and_gz_plain_equivalence(tmp_path: Path) -> None:
    hdr = "%%MatrixMarket matrix coordinate integer general\n"
    f2 = "FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n"
    b2 = "FAKE_C1\nFAKE_C2\n"

    def w(name: str, text: str) -> str:
        (tmp_path / name).write_text(text, encoding="utf-8")
        return name

    ok = w("ok.mtx", hdr + "2 2 3\n1 1 3\n2 2 5\n1 2 4\n")
    f, b = w("f.tsv", f2), w("b.tsv", b2)

    bad_cases = [
        (ok, f, w("b_dup.tsv", "FAKE_C1\nFAKE_C1\n"), {}),
        (ok, w("f_dup.tsv", "FAKE_G1\tN1\tGene Expression\nFAKE_G1\tN2\tGene Expression\n"), b, {}),
        (w("more.mtx", hdr + "2 2 4\n1 1 3\n2 2 5\n1 2 4\n"), f, b, {}),
        (w("fewer.mtx", hdr + "2 2 2\n1 1 3\n2 2 5\n1 2 4\n"), f, b, {}),
        (w("row.mtx", hdr + "2 2 3\n1 1 3\n3 2 5\n1 2 4\n"), f, b, {}),
        (w("col.mtx", hdr + "2 2 3\n1 1 3\n2 3 5\n1 2 4\n"), f, b, {}),
        (ok, w("f3.tsv", f2 + "FAKE_G3\tN3\tGene Expression\n"), b, {}),
        (ok, w("f1.tsv", "FAKE_G1\tN1\tGene Expression\n"), b, {}),
        (ok, f, w("b3.tsv", b2 + "FAKE_C3\n"), {}),
        (ok, f, w("b1.tsv", "FAKE_C1\n"), {}),
        (ok, f, b, {"cell_barcodes": []}),
        (ok, f, b, {"cell_barcodes": ["FAKE_C1", "FAKE_ABSENT"]}),
    ]
    for mtx_f, feat_f, bc_f, kw in bad_cases:
        with pytest.raises(ValueError) as exc_info:
            sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx_f, feat_f, bc_f, **kw)
        assert str(exc_info.value)

    plain = sdk.read_10x_mtx_pseudobulk(str(tmp_path), ok, f, b)
    for name in (ok, f, b):
        (tmp_path / (name + ".gz")).write_bytes(gzip.compress((tmp_path / name).read_bytes()))
    gz = sdk.read_10x_mtx_pseudobulk(str(tmp_path), ok + ".gz", f + ".gz", b + ".gz")
    assert plain.to_dict() == {"FAKE_G1": 7, "FAKE_G2": 5}
    assert gz.to_dict() == plain.to_dict()


def test_read_10x_mtx_v2_two_column_genes_and_plain_text(tmp_path: Path) -> None:
    dense = np.array([[1, 2, 0], [0, 5, 3]], dtype=np.int64)
    features = [("FAKE_G010", "FAKE_SYM_10"), ("FAKE_G011", "FAKE_SYM_11")]
    barcodes = ["FAKE_BC_A", "FAKE_BC_B", "FAKE_BC_C"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, gzipped=False, features_name="genes.tsv")

    pb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc)
    assert pb.to_dict() == {"FAKE_G010": 3, "FAKE_G011": 8}

    with pytest.raises(ValueError, match="2 columns"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, feature_type="Antibody Capture")


def test_read_10x_mtx_real_field_zero_nnz_and_high_precision(tmp_path: Path) -> None:
    dense = np.array([[1.5, 0.0, 2.25], [0.0, 0.5, 0.0]], dtype=np.float64)
    features = [("FAKE_G1", "S1", "Gene Expression"), ("FAKE_G2", "S2", "Gene Expression")]
    barcodes = ["FAKE_C1", "FAKE_C2", "FAKE_C3"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, field="real")
    pb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc)
    assert pb.to_dict() == pytest.approx({"FAKE_G1": 3.75, "FAKE_G2": 0.5})

    zeros = np.zeros((2, 3), dtype=np.int64)
    zmtx, zfeat, zbc = _write_10x_mtx(tmp_path, zeros, features, barcodes, prefix="zero_")
    zpb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), zmtx, zfeat, zbc)
    assert zpb.to_dict() == {"FAKE_G1": 0, "FAKE_G2": 0}

    # Exact integer precision above float32 (2^24) and float64 (2^53)
    big = np.array([[20_000_000, 1, 0], [5_000_000_000_000_000, 5_000_000_000_000_001, 0]], dtype=np.int64)
    bmtx, bfeat, bbc = _write_10x_mtx(tmp_path, big, features, barcodes, prefix="big_")
    bpb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), bmtx, bfeat, bbc)
    assert int(bpb["FAKE_G1"]) == 20_000_001
    assert int(bpb["FAKE_G2"]) == 10_000_000_000_000_001


# --- 3. 10x v3 & v2 HDF5 pseudobulk (optional h5py) ---


def test_h5_readers_raise_clear_import_error_when_h5py_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_import = builtins.__import__

    def _block_h5py(name, *args, **kwargs):
        if name == "h5py" or name.startswith("h5py."):
            raise ModuleNotFoundError("No module named 'h5py'", name="h5py")
        return real_import(name, *args, **kwargs)

    monkeypatch.setitem(sys.modules, "h5py", None)
    monkeypatch.setattr(builtins, "__import__", _block_h5py)
    with pytest.raises(ImportError, match="h5py is required"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "missing.h5")
    with pytest.raises(ImportError, match="h5py is required"):
        sdk.read_10x_h5_sparse(str(tmp_path), "missing.h5")


def test_read_10x_h5_v3_pseudobulk_matches_dense_across_chunk_sizes(tmp_path: Path) -> None:
    pytest.importorskip("h5py")
    rng = np.random.default_rng(108)
    dense = rng.poisson(2.0, size=(7, 9)).astype(np.int32)
    dense[2, :] = 11  # Antibody Capture row to exclude
    fids = [f"FAKE_G{i:03d}" for i in range(7)]
    fnames = [f"FAKE_NAME_{i:03d}" for i in range(7)]
    ftypes = ["Gene Expression"] * 7
    ftypes[2] = "Antibody Capture"
    barcodes = [f"FAKE_BC_{j:02d}-1" for j in range(9)]
    h5_path = tmp_path / "synth_v3.h5"
    _write_10x_h5_v3(h5_path, dense, fids, fnames, ftypes, barcodes)

    keep_rows = [i for i, t in enumerate(ftypes) if t == "Gene Expression"]
    expected = pd.Series(dense[keep_rows, :].sum(axis=1), index=[fids[i] for i in keep_rows], dtype=np.int64)

    for chunk_size in (1, 3, 7, 1000):
        pb, rep = sdk.read_10x_h5_pseudobulk(str(tmp_path), "synth_v3.h5", chunk_size=chunk_size, return_report=True)
        pd.testing.assert_series_equal(pb, expected, check_names=False)
        assert rep["n_features_dropped"] == 1
        assert rep["dropped_features"] == ["FAKE_G002"]

    sub_idx = [0, 3, 6, 8]
    req_bc = [barcodes[j] for j in sub_idx] + ["FAKE_BC_ABSENT-1"]
    with pytest.raises(ValueError, match="unmatched barcode"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "synth_v3.h5", cell_barcodes=req_bc)

    expected_sub = pd.Series(
        dense[np.ix_(keep_rows, sub_idx)].sum(axis=1),
        index=[fids[i] for i in keep_rows],
        dtype=np.int64,
    )
    for chunk_size in (1, 2, 5, 1000):
        pb_sub, rep_sub = sdk.read_10x_h5_pseudobulk(
            str(tmp_path),
            "synth_v3.h5",
            cell_barcodes=req_bc,
            allow_missing_barcodes=True,
            chunk_size=chunk_size,
            return_report=True,
        )
        pd.testing.assert_series_equal(pb_sub, expected_sub, check_names=False)
        assert rep_sub["n_cells_kept"] == 4
        assert rep_sub["n_cells_dropped"] == 5
        assert rep_sub["unmatched_barcodes"] == ["FAKE_BC_ABSENT-1"]


def test_read_10x_h5_v2_and_v3_multi_genome_and_missing_feature_type_refusal(tmp_path: Path) -> None:
    h5py = pytest.importorskip("h5py")
    dense = np.array([[4, 0, 1], [2, 3, 0], [0, 0, 6]], dtype=np.int32)
    gids = ["FAKE_G101", "FAKE_G102", "FAKE_G103"]
    gnames = ["FAKE_N101", "FAKE_N102", "FAKE_N103"]
    barcodes = ["FAKE_C01", "FAKE_C02", "FAKE_C03"]
    _write_10x_h5_v2(tmp_path / "synth_v2.h5", dense, gids, gnames, barcodes, genome="FAKE_GENOME_A")

    pb_auto = sdk.read_10x_h5_pseudobulk(str(tmp_path), "synth_v2.h5", chunk_size=2)
    assert pb_auto.to_dict() == {"FAKE_G101": 5, "FAKE_G102": 5, "FAKE_G103": 6}

    pb_named = sdk.read_10x_h5_pseudobulk(str(tmp_path), "synth_v2.h5", genome="FAKE_GENOME_A", feature_id_field="name")
    assert pb_named.to_dict() == {"FAKE_N101": 5, "FAKE_N102": 5, "FAKE_N103": 6}

    with h5py.File(tmp_path / "synth_v2.h5", "a") as fh:
        fh.create_group("FAKE_GENOME_B")
    with pytest.raises(ValueError, match="multiple genome"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "synth_v2.h5")
    with pytest.raises(KeyError, match="FAKE_GENOME_MISSING"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "synth_v2.h5", genome="FAKE_GENOME_MISSING")

    _write_10x_h5_v3(
        tmp_path / "multi_genome_v3.h5",
        np.array([[2, 3], [5, 7]], dtype=np.int32),
        ["FAKE_GA1", "FAKE_GB1"],
        ["NA1", "NB1"],
        ["Gene Expression", "Gene Expression"],
        ["FAKE_C1", "FAKE_C2"],
        genomes=["FAKE_GEN_A", "FAKE_GEN_B"],
    )
    with pytest.raises(ValueError, match="multiple genomes"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "multi_genome_v3.h5")
    with pytest.raises(ValueError, match="multiple genomes"):
        sdk.read_10x_h5_sparse(str(tmp_path), "multi_genome_v3.h5")
    assert sdk.read_10x_h5_pseudobulk(str(tmp_path), "multi_genome_v3.h5", genome="FAKE_GEN_A").to_dict() == {"FAKE_GA1": 5}
    sp_b = sdk.read_10x_h5_sparse(str(tmp_path), "multi_genome_v3.h5", genome="FAKE_GEN_B")
    assert sp_b["features"] == ["FAKE_GB1"]
    np.testing.assert_array_equal(sp_b["matrix"].toarray(), np.array([[5, 7]]))
    with pytest.raises(ValueError, match="matched 0"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "multi_genome_v3.h5", genome="FAKE_GEN_NONE")

    _write_10x_h5_v3(
        tmp_path / "no_ftype_v3.h5",
        np.array([[2, 3], [5, 7]], dtype=np.int32),
        ["FAKE_G1", "FAKE_G2"],
        ["N1", "N2"],
        None,
        ["FAKE_C1", "FAKE_C2"],
    )
    with pytest.raises(ValueError, match="feature_type"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "no_ftype_v3.h5", feature_type="Antibody Capture")
    with pytest.raises(ValueError, match="feature_type"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "no_ftype_v3.h5", feature_type="Gene Expression")
    pb_all = sdk.read_10x_h5_pseudobulk(str(tmp_path), "no_ftype_v3.h5", feature_type=None)
    assert pb_all.to_dict() == {"FAKE_G1": 5, "FAKE_G2": 12}


# --- 4. Per-cell sparse readers & canonical CSC format ---


def test_read_10x_mtx_sparse_canonical_csc_and_duplicates(tmp_path: Path) -> None:
    dense = np.array(
        [
            [5, 0, 2, 1],
            [9, 9, 9, 9],
            [0, 3, 0, 4],
        ],
        dtype=np.int32,
    )
    features = [
        ("FAKE_G001", "FAKE_N1", "Gene Expression"),
        ("FAKE_AB01", "FAKE_P1", "Antibody Capture"),
        ("FAKE_G002", "FAKE_N2", "Gene Expression"),
    ]
    barcodes = ["FAKE_BC_1", "FAKE_BC_2", "FAKE_BC_3", "FAKE_BC_4"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes)

    res_mtx = sdk.read_10x_mtx_sparse(str(tmp_path), mtx, feat, bc, cell_barcodes=["FAKE_BC_1", "FAKE_BC_4"])
    expected = np.array([[5, 1], [0, 4]], dtype=np.int64)
    assert isinstance(res_mtx["matrix"], sp.csc_matrix)
    assert res_mtx["matrix"].has_canonical_format
    assert res_mtx["features"] == ["FAKE_G001", "FAKE_G002"]
    assert res_mtx["barcodes"] == ["FAKE_BC_1", "FAKE_BC_4"]
    np.testing.assert_array_equal(res_mtx["matrix"].toarray(), expected)
    assert res_mtx["estimated_sparse_mb"] > 0
    assert res_mtx["estimated_dense_mb"] > 0
    assert res_mtx["n_features_dropped"] == 1
    assert res_mtx["dropped_features"] == ["FAKE_AB01"]
    assert res_mtx["n_cells_dropped"] == 2

    # Duplicate coordinates in MTX + overlapping feature ID across modalities
    (tmp_path / "dup_7e.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n2 2 3\n1 1 5\n1 1 9\n2 1 99\n",
        encoding="utf-8",
    )
    (tmp_path / "dup_7e_f.tsv").write_text(
        "FAKE_G1\tFAKE_SYM\tGene Expression\nFAKE_G1\tFAKE_SYM\tAntibody Capture\n",
        encoding="utf-8",
    )
    (tmp_path / "dup_7e_b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")
    assert sdk.read_10x_mtx_pseudobulk(str(tmp_path), "dup_7e.mtx", "dup_7e_f.tsv", "dup_7e_b.tsv").to_dict() == {"FAKE_G1": 14}
    mtx_dup_sp = sdk.read_10x_mtx_sparse(str(tmp_path), "dup_7e.mtx", "dup_7e_f.tsv", "dup_7e_b.tsv")
    assert mtx_dup_sp["matrix"].has_canonical_format and mtx_dup_sp["matrix"].nnz == 1
    np.testing.assert_array_equal(mtx_dup_sp["matrix"].toarray(), np.array([[14, 0]]))


def test_read_10x_h5_sparse_canonical_csc_and_duplicates(tmp_path: Path) -> None:
    h5py = pytest.importorskip("h5py")
    dense = np.array([[5, 0, 2, 1], [9, 9, 9, 9], [0, 3, 0, 4]], dtype=np.int32)
    features = [
        ("FAKE_G001", "FAKE_N1", "Gene Expression"),
        ("FAKE_AB01", "FAKE_P1", "Antibody Capture"),
        ("FAKE_G002", "FAKE_N2", "Gene Expression"),
    ]
    barcodes = ["FAKE_BC_1", "FAKE_BC_2", "FAKE_BC_3", "FAKE_BC_4"]
    _write_10x_h5_v3(
        tmp_path / "m.h5",
        dense,
        [f[0] for f in features],
        [f[1] for f in features],
        [f[2] for f in features],
        barcodes,
    )
    expected = np.array([[5, 1], [0, 4]], dtype=np.int64)
    for csize in (2, 1):
        res_h5 = sdk.read_10x_h5_sparse(
            str(tmp_path), "m.h5", cell_barcodes=["FAKE_BC_1", "FAKE_BC_4"], chunk_size=csize
        )
        assert isinstance(res_h5["matrix"], sp.csc_matrix)
        assert res_h5["matrix"].has_canonical_format
        assert res_h5["features"] == ["FAKE_G001", "FAKE_G002"]
        assert res_h5["barcodes"] == ["FAKE_BC_1", "FAKE_BC_4"]
        np.testing.assert_array_equal(res_h5["matrix"].toarray(), expected)
        assert res_h5["n_features_dropped"] == 1
        assert res_h5["dropped_features"] == ["FAKE_AB01"]
        assert res_h5["n_cells_dropped"] == 2

    # Duplicate coordinates inside the same (row, col) in H5
    dup_h5 = tmp_path / "dup_coords.h5"
    with h5py.File(dup_h5, "w") as fh:
        grp = fh.create_group("matrix")
        grp.create_dataset("data", data=np.array([5, 7, 1], dtype=np.int32))
        grp.create_dataset("indices", data=np.array([0, 0, 1], dtype=np.int32))
        grp.create_dataset("indptr", data=np.array([0, 2, 3], dtype=np.int64))
        grp.create_dataset("shape", data=np.array([2, 2], dtype=np.int64))
        grp.create_dataset("barcodes", data=np.array([b"FAKE_C1", b"FAKE_C2"]))
        fgrp = grp.create_group("features")
        fgrp.create_dataset("id", data=np.array([b"FAKE_G1", b"FAKE_G2"]))
        fgrp.create_dataset("name", data=np.array([b"N1", b"N2"]))
        fgrp.create_dataset("feature_type", data=np.array([b"Gene Expression", b"Gene Expression"]))

    h5_pb = sdk.read_10x_h5_pseudobulk(str(tmp_path), "dup_coords.h5", chunk_size=1)
    assert h5_pb.to_dict() == {"FAKE_G1": 12, "FAKE_G2": 1}
    h5_sp = sdk.read_10x_h5_sparse(str(tmp_path), "dup_coords.h5")
    assert h5_sp["matrix"].has_canonical_format
    assert h5_sp["matrix"].nnz == 2
    assert h5_sp["matrix"].data.tolist() == [12, 1]
    np.testing.assert_array_equal(h5_sp["matrix"].toarray(), np.array([[12, 0], [0, 1]]))

    _write_10x_h5_v3(
        tmp_path / "zero.h5",
        np.zeros((2, 2), dtype=np.int32),
        ["FAKE_G1", "FAKE_G2"],
        ["N1", "N2"],
        ["Gene Expression", "Gene Expression"],
        ["FAKE_C1", "FAKE_C2"],
    )
    assert sdk.read_10x_h5_pseudobulk(str(tmp_path), "zero.h5").to_dict() == {"FAKE_G1": 0, "FAKE_G2": 0}
    zsp = sdk.read_10x_h5_sparse(str(tmp_path), "zero.h5")
    assert zsp["matrix"].shape == (2, 2) and zsp["matrix"].nnz == 0 and zsp["matrix"].has_canonical_format


# --- 5. Memory guard & fast refusal on bogus oversized headers / files ---


def test_memory_guard_raises_memory_error_before_large_allocation(tmp_path: Path) -> None:
    dense = np.ones((10, 10), dtype=np.int32)
    features = [(f"FAKE_G{i:02d}", f"N{i}", "Gene Expression") for i in range(10)]
    barcodes = [f"FAKE_C{j:02d}" for j in range(10)]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes)

    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=1e-6)
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_mtx_sparse(str(tmp_path), mtx, feat, bc, max_memory_mb=1e-6)

    huge_mtx = tmp_path / "huge_header.mtx"
    huge_mtx.write_text("%%MatrixMarket matrix coordinate integer general\n100000 100000 500000000\n", encoding="utf-8")
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "huge_header.mtx", feat, bc, max_memory_mb=1.0)
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_mtx_sparse(str(tmp_path), "huge_header.mtx", feat, bc, max_memory_mb=512.0)

    (tmp_path / "small.mtx").write_text("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 5\n", encoding="utf-8")
    (tmp_path / "f2.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "huge_bc.tsv.gz").write_bytes(
        gzip.compress("".join(f"FAKE_BC_{i}\n" for i in range(50_000)).encode("utf-8"))
    )
    with pytest.raises(ValueError, match="Column count mismatch"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "small.mtx", "f2.tsv", "huge_bc.tsv.gz", max_memory_mb=5.0)


def test_h5_memory_guard_raises_memory_error_before_large_allocation(tmp_path: Path) -> None:
    pytest.importorskip("h5py")
    dense = np.ones((10, 10), dtype=np.int32)
    features = [(f"FAKE_G{i:02d}", f"N{i}", "Gene Expression") for i in range(10)]
    barcodes = [f"FAKE_C{j:02d}" for j in range(10)]
    _write_10x_h5_v3(
        tmp_path / "tiny.h5",
        dense,
        [f[0] for f in features],
        [f[1] for f in features],
        [f[2] for f in features],
        barcodes,
    )
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "tiny.h5", max_memory_mb=1e-6)
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_h5_sparse(str(tmp_path), "tiny.h5", max_memory_mb=1e-6)


# --- 6. Fail-loudly refusal cases & overflow guards ---


def test_path_traversal_and_missing_files_refused_all_readers(tmp_path: Path) -> None:
    inner = tmp_path / "in"
    inner.mkdir()
    outside = tmp_path / "secret.mtx"
    outside.write_text("%%MatrixMarket matrix coordinate integer general\n1 1 0\n", encoding="utf-8")
    (inner / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\n", encoding="utf-8")
    (inner / "b.tsv").write_text("FAKE_C1\n", encoding="utf-8")
    (inner / "m.mtx").write_text("%%MatrixMarket matrix coordinate integer general\n1 1 0\n", encoding="utf-8")

    abs_inside = str((inner / "m.mtx").resolve())
    for reader in (sdk.read_10x_mtx_pseudobulk, sdk.read_10x_mtx_sparse):
        with pytest.raises(PermissionError):
            reader(str(inner), "../secret.mtx", "f.tsv", "b.tsv")
        with pytest.raises(PermissionError):
            reader(str(inner), "m.mtx", "../secret.mtx", "b.tsv")
        with pytest.raises(PermissionError):
            reader(str(inner), "m.mtx", "f.tsv", "../secret.mtx")
        with pytest.raises(PermissionError):
            reader(str(inner), abs_inside, "f.tsv", "b.tsv")
        with pytest.raises(PermissionError):
            reader(str(inner), "https://example.org/m.mtx", "f.tsv", "b.tsv")
        with pytest.raises(FileNotFoundError):
            reader(str(inner), "absent.mtx", "f.tsv", "b.tsv")

    for h5_reader in (sdk.read_10x_h5_pseudobulk, sdk.read_10x_h5_sparse):
        with pytest.raises(PermissionError):
            h5_reader(str(inner), "../secret.h5")
        with pytest.raises(PermissionError):
            h5_reader(str(inner), "https://example.org/secret.h5")
        if _has_h5py():
            with pytest.raises(FileNotFoundError):
                h5_reader(str(inner), "absent.h5")


def _has_h5py() -> bool:
    try:
        import h5py  # noqa: F401
        return True
    except ModuleNotFoundError:
        return False


@pytest.mark.parametrize(
    "mtx_body, match",
    [
        ("not a matrixmarket header\n2 2 1\n1 1 1\n", "MatrixMarket header"),
        ("%%MatrixMarket matrix coordinate integer symmetric\n2 2 1\n1 1 1\n", "Unsupported MatrixMarket"),
        ("%%MatrixMarket matrix coordinate pattern general\n2 2 1\n1 1\n", "Unsupported MatrixMarket"),
        ("%%MatrixMarket matrix array real general\n2 2\n1\n2\n3\n4\n", "Unsupported MatrixMarket"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 2\n1 1 5\n", "nnz mismatch"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 5\n2 2 1\n", "nnz mismatch"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n% late comment\n1 1 5\n", "Unexpected comment"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n0 1 5\n", "out of range"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n3 1 5\n", "out of range"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 3 5\n", "out of range"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 -3\n", "Negative"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 3.5\n", "Invalid MatrixMarket value"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 1_0\n", "Invalid MatrixMarket value"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 +5\n", "Invalid MatrixMarket value"),
        ("%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 \u0662 4\n", "non-ASCII|malformed"),
        ("%%MatrixMarket matrix coordinate real general\n2 2 1\n1 1 NaN\n", "Non-finite"),
        ("%%MatrixMarket matrix coordinate real general\n2 2 1\n1 1 inf\n", "Non-finite"),
        ("%%MatrixMarket matrix coordinate real general\n2 2 1\n1 1 -0.5\n", "Negative"),
        ("%%MatrixMarket matrix coordinate integer general\n+2 2 0\n", "Invalid MatrixMarket dimension line"),
        ("%%MatrixMarket matrix coordinate integer general\n2 0_2 0\n", "Invalid MatrixMarket dimension line"),
        ("%%MatrixMarket matrix coordinate integer general\n3 2 0\n", "Row count"),
        ("%%MatrixMarket matrix coordinate integer general\n2 3 0\n", "Column count"),
    ],
)
def test_malformed_mtx_fails_loudly(tmp_path: Path, mtx_body: str, match: str) -> None:
    (tmp_path / "m.mtx").write_text(mtx_body, encoding="utf-8")
    (tmp_path / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "m.mtx", "f.tsv", "b.tsv")
    with pytest.raises(ValueError, match=match):
        sdk.read_10x_mtx_sparse(str(tmp_path), "m.mtx", "f.tsv", "b.tsv")


def test_mtx_early_excess_entries_over_chunk_limit_fails_fast(tmp_path: Path) -> None:
    (tmp_path / "over.mtx").write_bytes(
        b"%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 5\n1 2 6\n"
        + (b" " * 4096 + b"\n") * 1025
        + b"1 1 1\n"
    )
    (tmp_path / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="found more"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "over.mtx", "f.tsv", "b.tsv")


def test_int64_overflow_mtx_raises_loudly(tmp_path: Path) -> None:
    (tmp_path / "ovf.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n2 2 2\n1 1 9223372036854775800\n1 2 10\n",
        encoding="utf-8",
    )
    (tmp_path / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")
    with pytest.raises(OverflowError, match="int64"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "ovf.mtx", "f.tsv", "b.tsv")
    with pytest.raises(OverflowError, match="int64"):
        sdk.read_10x_mtx_sparse(str(tmp_path), "ovf.mtx", "f.tsv", "b.tsv")

    (tmp_path / "ovf_single.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 9223372036854775808\n",
        encoding="utf-8",
    )
    with pytest.raises(OverflowError, match="Integer count .* exceeds int64 maximum"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "ovf_single.mtx", "f.tsv", "b.tsv")

    (tmp_path / "ovf_dup.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n2 2 2\n1 1 9223372036854775800\n1 1 10\n",
        encoding="utf-8",
    )
    with pytest.raises(OverflowError, match="Pseudobulk integer sum"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "ovf_dup.mtx", "f.tsv", "b.tsv")
    with pytest.raises(OverflowError, match="Pseudobulk integer sum"):
        sdk.read_10x_mtx_sparse(str(tmp_path), "ovf_dup.mtx", "f.tsv", "b.tsv")


def test_h5_overflow_precision_and_corruption_fail_loudly(tmp_path: Path) -> None:
    h5py = pytest.importorskip("h5py")
    _write_10x_h5_v3(
        tmp_path / "ovf.h5",
        np.array([[9223372036854775800, 10], [0, 1]], dtype=np.int64),
        ["FAKE_G1", "FAKE_G2"],
        ["N1", "N2"],
        ["Gene Expression", "Gene Expression"],
        ["FAKE_C1", "FAKE_C2"],
        dtype=np.int64,
    )
    with pytest.raises(OverflowError, match="int64"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "ovf.h5")
    with pytest.raises(OverflowError, match="int64"):
        sdk.read_10x_h5_sparse(str(tmp_path), "ovf.h5")

    h5_u64 = tmp_path / "ovf_u64.h5"
    with h5py.File(h5_u64, "w") as fh:
        g = fh.create_group("matrix")
        g["data"] = np.array([np.uint64((1 << 63) + 5)], dtype=np.uint64)
        g["indices"] = np.array([0], dtype=np.int32)
        g["indptr"] = np.array([0, 1], dtype=np.int64)
        g["shape"] = np.array([1, 1], dtype=np.int64)
        g["barcodes"] = np.array([b"FAKE_C1"])
        fg = g.create_group("features")
        fg["id"] = np.array([b"FAKE_G1"])
        fg["name"] = np.array([b"FAKE_G1"])
        fg["feature_type"] = np.array([b"Gene Expression"])
    with pytest.raises(OverflowError, match="Unsigned integer count"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "ovf_u64.h5")
    with pytest.raises(OverflowError, match="Unsigned integer count"):
        sdk.read_10x_h5_sparse(str(tmp_path), "ovf_u64.h5")

    for dtype, vals, truth in [
        ("int32", [10_000_000, 10_000_000, 1], 20_000_001),
        ("uint32", [3_000_000_000, 3_000_000_000], 6_000_000_000),
        ("uint16", [40_000, 40_000], 80_000),
        ("int16", [20_000, 20_000], 40_000),
    ]:
        h5p = tmp_path / f"dup_{dtype}.h5"
        with h5py.File(h5p, "w") as fh:
            g = fh.create_group("matrix")
            g["data"] = np.array(vals, dtype=dtype)
            g["indices"] = np.zeros(len(vals), dtype="int64")
            g["indptr"] = np.array([0, len(vals)], dtype="int64")
            g["shape"] = np.array([1, 1], dtype="int32")
            g["barcodes"] = np.array([b"FAKE_C1"])
            fg = g.create_group("features")
            fg["id"] = np.array([b"FAKE_G1"])
            fg["name"] = np.array([b"FAKE_G1"])
            fg["feature_type"] = np.array([b"Gene Expression"])
        assert int(sdk.read_10x_h5_pseudobulk(str(tmp_path), h5p.name).iloc[0]) == truth
        assert int(sdk.read_10x_h5_sparse(str(tmp_path), h5p.name)["matrix"].toarray()[0, 0]) == truth

    _write_10x_h5_v3(
        tmp_path / "gt2p53.h5",
        np.array([[5_000_000_000_000_000, 5_000_000_000_000_001], [0, 1]], dtype=np.int64),
        ["FAKE_G1", "FAKE_G2"],
        ["N1", "N2"],
        ["Gene Expression", "Gene Expression"],
        ["FAKE_C1", "FAKE_C2"],
        dtype=np.int64,
    )
    assert int(sdk.read_10x_h5_pseudobulk(str(tmp_path), "gt2p53.h5")["FAKE_G1"]) == 10_000_000_000_000_001

    _write_10x_h5_v3(
        tmp_path / "neg.h5",
        np.array([[1.0, -2.0], [0.0, 3.0]], dtype=np.float64),
        ["FAKE_G1", "FAKE_G2"],
        ["N1", "N2"],
        ["Gene Expression", "Gene Expression"],
        ["FAKE_C1", "FAKE_C2"],
        dtype=np.float64,
    )
    with pytest.raises(ValueError, match="Negative"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "neg.h5")

    _write_10x_h5_v3(
        tmp_path / "nan.h5",
        np.array([[1.0, np.nan], [0.0, 3.0]], dtype=np.float64),
        ["FAKE_G1", "FAKE_G2"],
        ["N1", "N2"],
        ["Gene Expression", "Gene Expression"],
        ["FAKE_C1", "FAKE_C2"],
        dtype=np.float64,
    )
    with pytest.raises(ValueError, match="Non-finite"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "nan.h5")

    bad_ptr = tmp_path / "bad_indptr.h5"
    with h5py.File(bad_ptr, "w") as fh:
        grp = fh.create_group("matrix")
        grp.create_dataset("data", data=np.array([1, 2], dtype=np.int32))
        grp.create_dataset("indices", data=np.array([0, 1], dtype=np.int32))
        grp.create_dataset("indptr", data=np.array([0, 2, 1, 2], dtype=np.int64))
        grp.create_dataset("shape", data=np.array([2, 3], dtype=np.int64))
        grp.create_dataset("barcodes", data=np.array([b"FAKE_C1", b"FAKE_C2", b"FAKE_C3"]))
        fgrp = grp.create_group("features")
        fgrp.create_dataset("id", data=np.array([b"FAKE_G1", b"FAKE_G2"]))
        fgrp.create_dataset("name", data=np.array([b"N1", b"N2"]))
        fgrp.create_dataset("feature_type", data=np.array([b"Gene Expression", b"Gene Expression"]))
    with pytest.raises(ValueError, match="Corrupt CSC indptr"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "bad_indptr.h5")
    with pytest.raises(ValueError, match="Corrupt CSC indptr"):
        sdk.read_10x_h5_sparse(str(tmp_path), "bad_indptr.h5")

    bad_idx = tmp_path / "bad_row_idx.h5"
    with h5py.File(bad_idx, "w") as fh:
        grp = fh.create_group("matrix")
        grp.create_dataset("data", data=np.array([4], dtype=np.int32))
        grp.create_dataset("indices", data=np.array([2], dtype=np.int32))
        grp.create_dataset("indptr", data=np.array([0, 1, 1], dtype=np.int64))
        grp.create_dataset("shape", data=np.array([2, 2], dtype=np.int64))
        grp.create_dataset("barcodes", data=np.array([b"FAKE_C1", b"FAKE_C2"]))
        fgrp = grp.create_group("features")
        fgrp.create_dataset("id", data=np.array([b"FAKE_G1", b"FAKE_G2"]))
        fgrp.create_dataset("name", data=np.array([b"N1", b"N2"]))
        fgrp.create_dataset("feature_type", data=np.array([b"Gene Expression", b"Gene Expression"]))
    with pytest.raises(ValueError, match="row index out of range"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "bad_row_idx.h5")
    with pytest.raises(ValueError, match="row index out of range"):
        sdk.read_10x_h5_sparse(str(tmp_path), "bad_row_idx.h5")


# --- 7. SDK isolation, AST allowlist consistency, & _undeclared_reads security ---


def test_sdk_module_does_not_expose_private_tenx_helpers() -> None:
    for forbidden in ("_gzip", "_open_text_maybe_gzip", "_read_10x_barcodes", "_read_10x_features", "_inspect_10x_h5", "_tenx"):
        assert not hasattr(sdk, forbidden), f"a4b.sdk must not expose {forbidden}"
    assert ALLOWED_SDK_EXPORTS == set(sdk.__all__)


def test_ast_lint_allows_10x_sdk_exports_and_blocks_direct_io() -> None:
    ok = (
        "import re\n"
        "from a4b import sdk\n"
        "from a4b.sdk import read_10x_mtx_pseudobulk, read_10x_h5_pseudobulk, "
        "read_10x_mtx_sparse, read_10x_h5_sparse, estimate_10x_memory_mb\n"
        "PAT = re.compile(r'^FAKE_[0-9]+$')\n"
        "def load_dataset(input_dir):\n"
        "    est = sdk.estimate_10x_memory_mb(10, 10, 20)\n"
        "    ok_m = bool(PAT.match('FAKE_1'))\n"
        "    a = sdk.read_10x_mtx_pseudobulk(input_dir, 'm.mtx.gz', 'f.tsv.gz', 'b.tsv.gz')\n"
        "    b = read_10x_h5_pseudobulk(input_dir, 'x.h5')\n"
        "    c = sdk.read_10x_mtx_sparse(input_dir, 'm.mtx.gz', 'f.tsv.gz', 'b.tsv.gz')\n"
        "    d = read_10x_h5_sparse(input_dir, 'x.h5')\n"
        "    return a, (b, c, d, est, ok_m)\n"
    )
    assert lint_adapter_ast(ok) == []

    for bad in (
        "import h5py\ndef load_dataset(d): return None, None\n",
        "import gzip\ndef load_dataset(d): return None, None\n",
        "import pandas as pd\ndef load_dataset(d): return pd.read_csv(d + '/x.tsv'), None\n",
        "from a4b import _tenx\ndef load_dataset(d): return _tenx, None\n",
        "from a4b import sdk\ndef load_dataset(d): return sdk._tenx, None\n",
        "from a4b.sdk import _read_10x_features\ndef load_dataset(d): return None, None\n",
    ):
        assert lint_adapter_ast(bad), f"AST lint failed to reject:\n{bad}"


def test_undeclared_reads_enforces_all_10x_pins_duplicates_and_alias_collisions(tmp_path: Path) -> None:
    manifest = {
        "sources": [
            {"local_name": "s1_matrix.mtx.gz"},
            {"local_name": "s1_features.tsv.gz"},
            {"local_name": "s1_barcodes.tsv.gz"},
            {"local_name": "s2.h5"},
            {"local_name": "t.tsv"},
        ]
    }
    p = tmp_path / "parse.py"

    for reader in ("read_10x_mtx_pseudobulk", "read_10x_mtx_sparse"):
        good = (
            "from a4b import sdk\n"
            "def load_dataset(input_dir):\n"
            f"    x = sdk.{reader}(input_dir, 's1_matrix.mtx.gz', 's1_features.tsv.gz', 's1_barcodes.tsv.gz')\n"
            "    y = sdk.read_10x_h5_pseudobulk(input_dir, 's2.h5')\n"
            "    return x, y\n"
        )
        p.write_text(good, encoding="utf-8")
        assert _undeclared_reads(p, manifest) == []

        for missing_name in ("s1_matrix.mtx.gz", "s1_features.tsv.gz", "s1_barcodes.tsv.gz", "s2.h5"):
            partial = {"sources": [s for s in manifest["sources"] if s["local_name"] != missing_name]}
            errs = _undeclared_reads(p, partial)
            assert any(f"parse.py reads '{missing_name}'" in e for e in errs), (reader, missing_name, errs)

    bad_cases = [
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_mtx_pseudobulk(input_dir, 's1_matrix.mtx.gz', 's1_features.tsv.gz', 's1_barcodes.tsv.gz', matrix_file='other.mtx'), None\n",
            "duplicate argument",
        ),
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    return sdk.read_tsv(input_dir, 't.tsv', filename='other.tsv'), None\n",
            "duplicate argument",
        ),
        (
            "from a4b.sdk import read_10x_mtx_sparse as r\n"
            "if False:\n"
            "    from a4b.sdk import read_tsv as r\n"
            "def load_dataset(input_dir):\n"
            "    return r(input_dir, 's1_matrix.mtx.gz', features_file='unpinned_f.tsv', barcodes_file='unpinned_b.tsv'), None\n",
            "conflicting or duplicate alias",
        ),
        (
            "from a4b.sdk import read_10x_h5_pseudobulk as rh5\n"
            "def load_dataset(input_dir):\n"
            "    rh5 = 1\n"
            "    return rh5, None\n",
            "must not be reassigned or shadowed",
        ),
        (
            "def load_dataset(input_dir):\n"
            "    from a4b.sdk import read_10x_h5_pseudobulk as rh5\n"
            "    return rh5(input_dir, 's2.h5'), None\n",
            "must be at module top level",
        ),
        (
            "from a4b import sdk\nNAME = 's1_matrix.mtx.gz'\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_mtx_pseudobulk(input_dir, NAME, 's1_features.tsv.gz', 's1_barcodes.tsv.gz'), None\n",
            "matrix_file must be a string literal",
        ),
        (
            "from a4b import sdk\nNAME = 's1_features.tsv.gz'\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_mtx_sparse(input_dir, 's1_matrix.mtx.gz', NAME, 's1_barcodes.tsv.gz'), None\n",
            "features_file must be a string literal",
        ),
        (
            "from a4b import sdk\nNAME = 's1_barcodes.tsv.gz'\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_mtx_sparse(input_dir, 's1_matrix.mtx.gz', 's1_features.tsv.gz', NAME), None\n",
            "barcodes_file must be a string literal",
        ),
        (
            "from a4b import sdk\nNAME = 's2.h5'\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_h5_sparse(input_dir, NAME), None\n",
            "filename must be a string literal",
        ),
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    fn = sdk.read_10x_mtx_pseudobulk\n    return fn, None\n",
            "may only be called directly",
        ),
        (
            "from a4b.sdk import read_10x_h5_pseudobulk as rh5\ndef load_dataset(input_dir):\n"
            "    return rh5(input_dir, 'undeclared.h5'), None\n",
            "parse.py reads 'undeclared.h5'",
        ),
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_mtx_sparse(*[input_dir, 's1_matrix.mtx.gz', 's1_features.tsv.gz', 's1_barcodes.tsv.gz']), None\n",
            "without * or **",
        ),
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_h5_pseudobulk(input_dir, **{'filename': 's2.h5'}), None\n",
            "without * or **",
        ),
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    input_dir = '/other'\n"
            "    return sdk.read_10x_h5_pseudobulk(input_dir, 's2.h5'), None\n",
            "must not be reassigned",
        ),
        (
            "from a4b import sdk\ndef load_dataset(input_dir):\n"
            "    return sdk.read_10x_mtx_pseudobulk(input_dir + '/sub', 's1_matrix.mtx.gz', 's1_features.tsv.gz', 's1_barcodes.tsv.gz'), None\n",
            "input_dir must be load_dataset's own first parameter",
        ),
    ]
    for code, expected in bad_cases:
        p.write_text(code, encoding="utf-8")
        errs = _undeclared_reads(p, manifest)
        assert any(expected in e for e in errs), (expected, errs)


# --- 8. Independent ground-truth 8-library (4 vs 4) end-to-end integration test ---


def test_eight_library_10x_end_to_end_matches_independent_ground_truth_contrast(tmp_path: Path) -> None:
    """8 synthetic 10x libraries (4 ctrl vs 4 treated animals, with 2 unresolved features) run cleanly
    through static check, parse_dataset_to_tables, check_dataset_tables, and run_models_from_tables,
    matching an independent ground-truth matrix and contrast fold-change/p-value."""
    ddir = tmp_path / "datasets" / "GSE_SYNTH_10X"
    fdir = ddir / "fixtures"
    cdir = ddir / "contrasts"
    fdir.mkdir(parents=True)
    cdir.mkdir(parents=True)

    rng = np.random.default_rng(2026)
    reg = Registry.load(DEMO_ROOT)
    mouse_genes = sorted(
        tid for tid, term in reg.terms.items() if term.get("type") == "gene" and term.get("taxon") == "NCBITaxon:10090"
    )[:1048]
    assert len(mouse_genes) == 1048
    n_genes = 1050  # >= MOR_MIN_FEATURES (1000) so Stage 2 selects DESeq2 median_of_ratios
    n_cells_per_animal = 12
    raw_feature_ids = [*mouse_genes, "UNRESOLVED:FAKE_U01", "UNRESOLVED:FAKE_U02"]
    features = [(fid, f"FAKE_SYM_{i:03d}", "Gene Expression") for i, fid in enumerate(raw_feature_ids)]
    animal_ids = [f"FAKE_ANIMAL_{i:02d}" for i in range(1, 9)]
    groups = ["ctrl"] * 4 + ["treated"] * 4

    sources: list[dict] = []
    sample_rows: list[dict] = []
    lib_calls: list[str] = []
    ground_truth_pb: dict[str, np.ndarray] = {}

    base_rates = rng.uniform(8.0, 30.0, size=n_genes)
    for idx, (aid, grp) in enumerate(zip(animal_ids, groups), start=1):
        animal_mult = rng.gamma(shape=4.0, scale=0.25, size=n_genes)
        fold = np.ones(n_genes)
        if grp == "treated":
            fold[0] = 0.25
            fold[1] = 3.0
        rates = base_rates * animal_mult * fold
        dense = rng.poisson(rates[:, None], size=(n_genes, n_cells_per_animal)).astype(np.int64)
        ground_truth_pb[aid] = dense.sum(axis=1)
        barcodes = [f"FAKE_A{idx:02d}_BC_{c:02d}-1" for c in range(n_cells_per_animal)]
        mtx, feat, bc = _write_10x_mtx(fdir, dense, features, barcodes, prefix=f"lib{idx:02d}_", gzipped=True)

        for fname in (mtx, feat, bc):
            fpath = fdir / fname
            sources.append(
                {
                    "url": f"https://example.org/GSE_SYNTH_10X/{fname}",
                    "local_name": fname,
                    "sha256": _sha256(fpath),
                    "bytes": fpath.stat().st_size,
                }
            )
        sample_rows.append({"sample_id": f"LIB_{idx:02d}", "replicate_unit_id": aid, "treatment": grp})
        lib_calls.append(
            f'    raw["LIB_{idx:02d}"] = sdk.read_10x_mtx_pseudobulk(input_dir, "{mtx}", "{feat}", "{bc}", return_report=True)'
        )

    sample_sheet = fdir / "sample_sheet.tsv"
    pd.DataFrame(sample_rows).to_csv(sample_sheet, sep="\t", index=False)
    sources.insert(
        0,
        {
            "url": "https://example.org/GSE_SYNTH_10X/sample_sheet.tsv",
            "local_name": "sample_sheet.tsv",
            "sha256": _sha256(sample_sheet),
            "bytes": sample_sheet.stat().st_size,
        },
    )

    manifest = {
        "schema_version": "0.1",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "dataset_id": "GSE_SYNTH_10X",
        "taxon": "NCBITaxon:10090",
        "modality": "EFO:0008913",
        "declared_scale": "raw_counts",
        "unit_of_replication": "animal",
        "replicate_unit_evidence": "repository_metadata",
        "expected_sample_count": 8,
        "sources": sources,
        "exclusions": [],
        "positive_controls": [],
        "parser": {"entrypoint": "parse.py:load_dataset"},
    }
    (ddir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    contrast = {
        "schema_version": "0.1",
        "contrast_id": "GSE_SYNTH_10X.treated_vs_ctrl",
        "dataset_id": "GSE_SYNTH_10X",
        "question_title": "Synthetic 8-animal 10x pseudobulk contrast",
        "variable": {"kind": "drug", "target": "UNRESOLVED:FAKE_DRUG"},
        "variable_type": "two_group",
        "group_column": "treatment",
        "case_value": "treated",
        "reference_value": "ctrl",
        "donor_pool_id": "GSE_SYNTH_10X_cohort",
        "shared_control_group_id": "GSE_SYNTH_10X_ctrl",
        "unit_of_replication": "animal",
        "author_model_spec": {"unit": "cell"},
        "context": {
            "taxon": "NCBITaxon:10090",
            "anatomy": "UBERON:0002107",
            "model_system": "animal_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "adult",
        },
    }
    (cdir / "treated_vs_ctrl.yaml").write_text(yaml.safe_dump(contrast, sort_keys=False), encoding="utf-8")

    parse_code = (
        "import pandas as pd\n"
        "from a4b import sdk\n\n\n"
        "def load_dataset(input_dir):\n"
        '    samples_df = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        "    raw = {}\n"
        + "\n".join(lib_calls)
        + "\n"
        "    cols = {}\n"
        "    ref_idx = None\n"
        "    for sid, (ser, rep) in raw.items():\n"
        "        if rep['n_features_dropped'] != 0 or rep['n_cells_dropped'] != 0:\n"
        "            raise ValueError(f'Unexpected drops in {sid}: {rep}')\n"
        "        if ref_idx is None:\n"
        "            ref_idx = ser.index\n"
        "        elif not ser.index.equals(ref_idx):\n"
        "            raise ValueError(f'Feature index mismatch in {sid}')\n"
        "        cols[sid] = ser\n"
        "    matrix_df = pd.DataFrame(cols, index=ref_idx)\n"
        "    return samples_df, matrix_df\n"
    )
    (ddir / "parse.py").write_text(parse_code, encoding="utf-8")

    static_res, _ = check_dataset_dir(ddir, repo_root=DEMO_ROOT, execute_untrusted=False)
    assert static_res.passed, static_res.hard_errors

    tables_dir = tmp_path / "tables"
    record = parse_dataset_to_tables(ddir, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert record["files"]["samples.parquet"]["n_rows"] == 8
    assert record["files"]["matrix.parquet"]["n_rows"] == n_genes
    assert record["n_unmapped_features"] == 2

    samples_df = pq.read_table(tables_dir / "samples.parquet").to_pandas()
    matrix_df = pq.read_table(tables_dir / "matrix.parquet").to_pandas().set_index(MATRIX_INDEX_COLUMN)
    matrix_df.index.name = None

    # Verify sample->animal mapping and exact identity against independent ground-truth pseudobulk matrix
    assert list(samples_df["sample_id"]) == [f"LIB_{i:02d}" for i in range(1, 9)]
    assert list(samples_df["replicate_unit_id"]) == animal_ids
    truth_df = pd.DataFrame(
        {f"LIB_{i:02d}": ground_truth_pb[aid] for i, aid in enumerate(animal_ids, start=1)},
        index=raw_feature_ids,
    )
    pd.testing.assert_frame_equal(matrix_df, truth_df, check_dtype=False, check_names=False)

    man_doc, contrast_docs, doc_errs = load_dataset_docs(ddir, DEMO_ROOT)
    assert doc_errs == []
    reg = Registry.load(DEMO_ROOT)
    res_tables, _ = check_dataset_tables(man_doc, contrast_docs, samples_df, matrix_df, reg)
    assert res_tables.passed, res_tables.hard_errors
    assert not any("replicate_clone_check" in nr for nr in res_tables.not_run)

    out_dir = tmp_path / "vectors"
    receipt = run_models_from_tables(ddir, tables_dir, out_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)
    assert receipt["dataset_id"] == "GSE_SYNTH_10X"
    assert receipt["vector_files"]
    assert receipt["unmapped_features_file"] == "unmapped_features.csv"

    gt_vals = truth_df[[f"LIB_{i:02d}" for i in range(1, 9)]].to_numpy(dtype=np.float64)
    pos_mask = (gt_vals > 0).all(axis=1)
    geo_means = np.exp(np.mean(np.log(gt_vals[pos_mask]), axis=1))
    ratios = gt_vals[pos_mask] / geo_means[:, None]
    size_factors = np.median(ratios, axis=0)
    log_norm = np.log2(gt_vals / size_factors[None, :] + 1.0)
    ctrl_vals = log_norm[:, :4]
    trt_vals = log_norm[:, 4:]
    gt_log2fc_g0 = float(trt_vals[0].mean() - ctrl_vals[0].mean())
    gt_log2fc_g1 = float(trt_vals[1].mean() - ctrl_vals[1].mean())
    _, gt_p_g0 = sp_stats.ttest_ind(trt_vals[0], ctrl_vals[0], equal_var=True)
    _, gt_p_g1 = sp_stats.ttest_ind(trt_vals[1], ctrl_vals[1], equal_var=True)

    g0_id, g1_id = mouse_genes[0], mouse_genes[1]
    vec_files = sorted(out_dir.rglob("*.parquet"))
    assert vec_files
    vec_df = pd.read_parquet(vec_files[0])
    m0_df = vec_df[vec_df["model_id"] == "m0_author"].set_index("feature_id")
    assert (m0_df["model_status"] == "not_reproduced_per_cell").all()
    assert (m0_df["covariates_included"] == "[]").all()
    assert (m0_df["covariates_dropped"] == "{}").all()
    assert not bool(m0_df.loc["UNRESOLVED:FAKE_U01", "mapped"])
    assert bool(m0_df.loc[g0_id, "mapped"])
    for blank_col in (
        "effect",
        "std_error",
        "p_value",
        "q_value",
        "z_stat",
        "n_units_case",
        "n_units_ref",
        "n_eff",
        "mean_abundance",
        "fraction_detected_case",
        "fraction_detected_ref",
        "hurdle_p_value",
        "measured",
        "effect_metric",
        "normalization_method",
        "normalization_flag",
        "normalization_detail",
    ):
        assert m0_df[blank_col].isna().all(), f"Expected m0_author[{blank_col!r}] to be blank"
    assert any("author_model_not_reproduced" in sf for sf in receipt["soft_flags"])

    m1_df = vec_df[vec_df["model_id"] == "m1_replicate_adjusted"].set_index("feature_id")
    assert (m1_df["normalization_method"] == "median_of_ratios").all()
    assert m1_df.loc[g0_id, "effect"] == pytest.approx(gt_log2fc_g0, abs=1e-4)
    assert m1_df.loc[g1_id, "effect"] == pytest.approx(gt_log2fc_g1, abs=1e-4)
    assert m1_df.loc[g0_id, "effect"] < -1.0
    assert m1_df.loc[g1_id, "effect"] > 1.0
    assert m1_df.loc[g0_id, "p_value"] == pytest.approx(float(gt_p_g0), rel=1e-3, abs=1e-5)
    assert m1_df.loc[g1_id, "p_value"] == pytest.approx(float(gt_p_g1), rel=1e-3, abs=1e-5)


def test_memory_guard_execution_context_and_question_view(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense = np.array([[3, 0], [0, 5]], dtype=np.int32)
    features = [("FAKE_G1", "N1", "Gene Expression"), ("FAKE_G2", "N2", "Gene Expression")]
    barcodes = ["FAKE_C1", "FAKE_C2"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, gzipped=False)

    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "50")
    rss_vals = [100.0]
    peak_vals = [110.0]
    monkeypatch.setattr(_tenx, "_current_rss_mb", lambda: rss_vals[0])
    monkeypatch.setattr(_tenx, "_peak_rss_mb", lambda: peak_vals[0])
    with pytest.raises(MemoryError, match="Adapter memory delta"):
        with _tenx._adapter_execution_guard():
            rss_vals[0] = 180.0
    rss_vals[0] = 100.0
    peak_vals[0] = 110.0
    with pytest.raises(MemoryError, match="Adapter memory delta"):
        with _tenx._adapter_execution_guard():
            peak_vals[0] = 180.0

    # Pre-import harness growth before entering guard must not punish a small adapter
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "80")
    monkeypatch.setattr(_tenx, "_IMPORT_RSS_MB", 50.0)
    rss_vals[0] = 350.0
    peak_vals[0] = 350.0
    with _tenx._adapter_execution_guard():
        rss_vals[0] = 355.0
        pb_ok = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)
        assert pb_ok.to_dict() == {"FAKE_G1": 3, "FAKE_G2": 5}

    # Adapter pre-allocating after guard entry before first 10x read -> MemoryError
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "50")
    rss_vals[0] = 350.0
    peak_vals[0] = 350.0
    with pytest.raises(MemoryError, match="Cumulative working memory"):
        with _tenx._adapter_execution_guard():
            rss_vals[0] = 420.0
            sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)

    # mtx_transient_mb + default soft limit checks
    monkeypatch.delenv("A4B_MAX_MEMORY_MB", raising=False)
    monkeypatch.setattr(_tenx, "_BASELINE_RSS_MB", None)
    (tmp_path / "r07_hdr.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n1000 1000 15000000\n",
        encoding="utf-8",
    )
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_mtx_sparse(str(tmp_path), "r07_hdr.mtx", feat, bc, max_memory_mb=700.0)

    (tmp_path / "r14_hdr.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n1000 1000 28000000\n",
        encoding="utf-8",
    )
    with pytest.raises(MemoryError, match="max_memory_mb"):
        sdk.read_10x_mtx_sparse(str(tmp_path), "r14_hdr.mtx", feat, bc, max_memory_mb=None)

    # Eager _tenx baseline import on `from a4b import sdk`
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
    r_eager = subprocess.run(
        [sys.executable, "-c", "import sys; from a4b import sdk; assert 'a4b._tenx' in sys.modules"],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert r_eager.returncode == 0, r_eager.stderr

    # _execute_adapter wraps execution in _adapter_execution_guard inside the isolated runner
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "40")
    adapter_grow = tmp_path / "grow_parse.py"
    adapter_grow.write_text(
        "import pandas as pd\n"
        "_HOLD = []\n"
        "def load_dataset(input_dir):\n"
        "    _HOLD.append(bytearray(64 * 1024 * 1024))\n"
        "    _HOLD[0][0::4096] = b'x' * len(_HOLD[0][0::4096])\n"
        "    s = pd.DataFrame({'sample_id': ['FAKE_S1'], 'replicate_unit_id': ['FAKE_S1']})\n"
        "    m = pd.DataFrame({'FAKE_S1': [1]}, index=['FAKE_G1'])\n"
        "    return s, m\n",
        encoding="utf-8",
    )
    with pytest.raises(AdapterExecutionError) as exec_oom_exc:
        _execute_adapter(adapter_grow, tmp_path, max_memory_gb=1.0)
    assert exec_oom_exc.value.kind == "oom"
    assert "Adapter memory delta" in str(exec_oom_exc.value)

    # render_question_view handles m0=not_reproduced_per_cell and m1 not_estimable cleanly
    db_path = tmp_path / "qv.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        pd.DataFrame(
            [{"paper_id": "PMC_FAKE_1", "title": "Fake Paper", "year": 2026, "access_status": "open_access_reuse", "retracted": 0}]
        ).to_sql("papers", conn, index=False)
        pd.DataFrame([{"id": "FAKE_G1", "name": "FakeGene1"}, {"id": "FAKE_G2", "name": "FakeGene2"}]).to_sql(
            "entities", conn, index=False
        )
        pd.DataFrame(
            [
                {
                    "claim_id": "CL_FAKE_1",
                    "paper_id": "PMC_FAKE_1",
                    "predicate": "decreases",
                    "object_id": "FAKE_G1",
                    "direction": "decrease",
                    "backed_by": "EXP_1",
                    "verification_status": "machine_verified",
                },
                {
                    "claim_id": "CL_FAKE_2",
                    "paper_id": "PMC_FAKE_1",
                    "predicate": "decreases",
                    "object_id": "FAKE_G2",
                    "direction": "decrease",
                    "backed_by": "EXP_1",
                    "verification_status": "machine_verified",
                },
            ]
        ).to_sql("claims", conn, index=False)
        pd.DataFrame(
            [
                {
                    "paper_id": "PMC_FAKE_1",
                    "claim_id": "CL_FAKE_1",
                    "contrast_id": "GSE_SYNTH_10X.c1",
                    "feature_id": "FAKE_G1",
                    "link_status": "rubric_confirmed",
                    "verification_status": "machine_verified",
                },
                {
                    "paper_id": "PMC_FAKE_1",
                    "claim_id": "CL_FAKE_2",
                    "contrast_id": "GSE_SYNTH_10X.c2",
                    "feature_id": "FAKE_G2",
                    "link_status": "rubric_confirmed",
                    "verification_status": "machine_verified",
                },
            ]
        ).to_sql("links", conn, index=False)
        pd.DataFrame(
            [
                {
                    "contrast_id": "GSE_SYNTH_10X.c1",
                    "model_id": "m0_author",
                    "model_status": "not_reproduced_per_cell",
                    "feature_id": "FAKE_G1",
                    "effect": np.nan,
                    "std_error": np.nan,
                    "q_value": np.nan,
                    "n_units_case": np.nan,
                    "n_units_ref": np.nan,
                    "specificity_score": np.nan,
                },
                {
                    "contrast_id": "GSE_SYNTH_10X.c1",
                    "model_id": "m1_replicate_adjusted",
                    "model_status": "estimable",
                    "feature_id": "FAKE_G1",
                    "effect": -1.5,
                    "std_error": 0.2,
                    "q_value": 0.01,
                    "n_units_case": 4.0,
                    "n_units_ref": 4.0,
                    "specificity_score": 2.5,
                },
                {
                    "contrast_id": "GSE_SYNTH_10X.c2",
                    "model_id": "m0_author",
                    "model_status": "estimable",
                    "feature_id": "FAKE_G2",
                    "effect": -1.2,
                    "std_error": 0.3,
                    "q_value": 0.02,
                    "n_units_case": 4.0,
                    "n_units_ref": 4.0,
                    "specificity_score": 2.0,
                },
                {
                    "contrast_id": "GSE_SYNTH_10X.c2",
                    "model_id": "m1_replicate_adjusted",
                    "model_status": "not_estimable_low_df",
                    "feature_id": "FAKE_G2",
                    "effect": np.nan,
                    "std_error": np.nan,
                    "q_value": np.nan,
                    "n_units_case": 1.0,
                    "n_units_ref": 1.0,
                    "specificity_score": np.nan,
                },
            ]
        ).to_sql("observations", conn, index=False)
    finally:
        conn.close()

    rendered = render_question_view(db_path)
    assert "m0=not_reproduced_per_cell" in rendered
    assert "nan±nan" not in rendered.split("GSE_SYNTH_10X.c1:")[1].split("\n")[1]
    assert "N=4v4" in rendered
    assert "GSE_SYNTH_10X.c1:\n      m0=not_reproduced_per_cell" in rendered
    assert "Replicate comparison: [n/a]" in rendered
    assert "Replicate comparison: [not_estimable]" in rendered


def test_real_gse229549_adapter_passes_static_checks() -> None:
    gse_dir = REPO_ROOT / "datasets" / "GSE229549"
    assert lint_adapter_ast(gse_dir / "parse.py") == []
    res, _ = check_dataset_dir(gse_dir, repo_root=REPO_ROOT, execute_untrusted=False, static_only=True)
    assert res.passed, res.hard_errors
    assert any("adapter_execution" in nr for nr in res.not_run)


# --- 9. KAN-309 follow-ups: FU1-FU8 & F1-F3 ---


def test_fu1_bounded_text_lines_decompressed_budget_and_h5_metadata_limits(tmp_path: Path) -> None:
    # Barcode string/set overhead (~180 B/cell) is reflected in estimate_10x_memory_mb
    est_100k = sdk.estimate_10x_memory_mb(n_features=5, n_cells=100_000, nnz=10)
    assert est_100k["pseudobulk_mb"] > 15.0
    assert est_100k["sparse_mb"] > 15.0

    (tmp_path / "f.tsv.gz").write_bytes(gzip.compress(b"FAKE_G1\tFAKE_G1\tGene Expression\nFAKE_G2\tFAKE_G2\tGene Expression\n"))
    (tmp_path / "b.tsv.gz").write_bytes(gzip.compress(b"FAKE_C1\nFAKE_C2\n"))
    (tmp_path / "ok.mtx.gz").write_bytes(gzip.compress(b"%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 4\n"))

    # 2 MiB single line in matrix.mtx.gz under max_memory_mb=4.0 is refused by line-length cap
    comp = zlib.compressobj(6, zlib.DEFLATED, 31)
    with (tmp_path / "long_body.mtx.gz").open("wb") as fh:
        fh.write(comp.compress(b"%%MatrixMarket matrix coordinate integer general\n2 2 1\n"))
        fh.write(comp.compress(b" " * (2 * 1024 * 1024)))
        fh.write(comp.compress(b"\n"))
        fh.write(comp.flush())
    with pytest.raises(MemoryError, match="bounded line length"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "long_body.mtx.gz", "f.tsv.gz", "b.tsv.gz", max_memory_mb=4.0)

    # 2 MiB barcode line and 2 MiB feature line under max_memory_mb=4.0 are refused immediately
    (tmp_path / "long_bc.tsv.gz").write_bytes(gzip.compress(b"FAKE_C1\n" + b"A" * (2 * 1024 * 1024) + b"\n"))
    with pytest.raises(MemoryError, match="bounded line length"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "ok.mtx.gz", "f.tsv.gz", "long_bc.tsv.gz", max_memory_mb=4.0)

    (tmp_path / "long_feat.tsv.gz").write_bytes(
        gzip.compress(b"FAKE_G1\t" + b"X" * (2 * 1024 * 1024) + b"\tGene Expression\nFAKE_G2\tN2\tGene Expression\n")
    )
    with pytest.raises(MemoryError, match="bounded line length"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "ok.mtx.gz", "long_feat.tsv.gz", "b.tsv.gz", max_memory_mb=4.0)

    # Multi-line % comment flood exceeding max_memory_mb before dimension line is refused
    comp_hdr = zlib.compressobj(6, zlib.DEFLATED, 31)
    comment_block = (b"% " + b"c" * 4000 + b"\n") * 1024  # ~4 MiB comments
    with (tmp_path / "comment_flood.mtx.gz").open("wb") as fh:
        fh.write(comp_hdr.compress(b"%%MatrixMarket matrix coordinate integer general\n"))
        fh.write(comp_hdr.compress(comment_block))
        fh.write(comp_hdr.compress(b"2 2 0\n"))
        fh.write(comp_hdr.flush())
    with pytest.raises(MemoryError, match="Decompressed text size"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "comment_flood.mtx.gz", "f.tsv.gz", "b.tsv.gz", max_memory_mb=1.0)

    # Multi-line blank-line gzip bomb in MTX body with declared_nnz=1 under max_memory_mb=1.0 is refused
    comp_blank = zlib.compressobj(6, zlib.DEFLATED, 31)
    with (tmp_path / "blank_bomb.mtx.gz").open("wb") as fh:
        fh.write(comp_blank.compress(b"%%MatrixMarket matrix coordinate integer general\n2 2 1\n"))
        blank_chunk = (b" " * 1023 + b"\n") * 1500
        fh.write(comp_blank.compress(blank_chunk))
        fh.write(comp_blank.compress(b"1 1 5\n"))
        fh.write(comp_blank.flush())
    with pytest.raises(MemoryError, match="Decompressed MatrixMarket body size"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "blank_bomb.mtx.gz", "f.tsv.gz", "b.tsv.gz", max_memory_mb=1.0)

    # H5 oversized shape and string dataset metadata are refused before full slicing
    h5py = pytest.importorskip("h5py")
    bad_shape = tmp_path / "bad_shape.h5"
    with h5py.File(bad_shape, "w") as fh:
        g = fh.create_group("matrix")
        g.create_dataset("data", data=np.array([1], dtype=np.int32))
        g.create_dataset("indices", data=np.array([0], dtype=np.int32))
        g.create_dataset("indptr", data=np.array([0, 1], dtype=np.int64))
        g.create_dataset("shape", data=np.ones(100, dtype=np.int32))
        g.create_dataset("barcodes", data=np.array([b"FAKE_C1"]))
        fg = g.create_group("features")
        fg.create_dataset("id", data=np.array([b"FAKE_G1"]))
        fg.create_dataset("feature_type", data=np.array([b"Gene Expression"]))
    with pytest.raises(ValueError, match="Expected 2-element 'shape'"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "bad_shape.h5")

    wide_str = tmp_path / "wide_str.h5"
    with h5py.File(wide_str, "w") as fh:
        g = fh.create_group("matrix")
        g.create_dataset("data", data=np.array([1], dtype=np.int32))
        g.create_dataset("indices", data=np.array([0], dtype=np.int32))
        g.create_dataset("indptr", data=np.array([0, 1], dtype=np.int64))
        g.create_dataset("shape", data=np.array([2, 1], dtype=np.int32))
        g.create_dataset("barcodes", data=np.array([b"FAKE_C1"]))
        fg = g.create_group("features")
        fg.create_dataset("id", shape=(2,), dtype="S1048576")
        fg.create_dataset("feature_type", data=np.array([b"Gene Expression", b"Gene Expression"]))
    with pytest.raises(MemoryError, match="HDF5 metadata datasets"):
        sdk.read_10x_h5_pseudobulk(str(tmp_path), "wide_str.h5", max_memory_mb=1.0)


def test_fu2_nan_m0_gives_na_model_comparison_in_compile_map(tmp_path: Path) -> None:
    obs_df = pd.DataFrame(
        [
            {
                "contrast_id": "GSE_SYNTH_NA.c1",
                "model_id": "m0_author",
                "feature_id": "ENSMUSG00000029752",
                "effect": np.nan,
                "std_error": np.nan,
            },
            {
                "contrast_id": "GSE_SYNTH_NA.c1",
                "model_id": "m1_replicate_adjusted",
                "feature_id": "ENSMUSG00000029752",
                "effect": -1.5,
                "std_error": 0.2,
            },
        ]
    )
    assert _link_model_comparison(obs_df, "GSE_SYNTH_NA.c1", "ENSMUSG00000029752") == "n/a"

    # End-to-end compile_map with m0_author=not_reproduced_per_cell (NaN effect) & finite m1
    iso_repo = tmp_path / "repo"
    iso_repo.mkdir()
    for shared in ("concepts", "registry", "schema", "signatures"):
        (iso_repo / shared).symlink_to(REPO_ROOT / shared, target_is_directory=True)
    paper_dir = iso_repo / "papers" / "PMC8888" / "PMC8888888"
    shutil.copytree(DEMO_ROOT / "papers" / "PMC_DEMO" / "PMC0000001", paper_dir)
    pdoc = yaml.safe_load((paper_dir / "paper.yaml").read_text(encoding="utf-8"))
    pdoc["paper_id"] = "PMC8888888"
    pdoc["pmcid"] = "PMC8888888"
    (paper_dir / "paper.yaml").write_text(yaml.safe_dump(pdoc, sort_keys=False), encoding="utf-8")
    edoc = yaml.safe_load((paper_dir / "experiments.yaml").read_text(encoding="utf-8"))
    edoc["paper_id"] = "PMC8888888"
    edoc["experiments"] = [
        {
            **edoc["experiments"][0],
            "experiment_id": "PMC8888888.e01",
            "data_availability": {"kind": "deposited_accession", "accession_or_file": "GSE_SYNTH_NA"},
            "datasets": [
                {
                    "dataset_id": "GSE_SYNTH_NA",
                    "repository": "GEO",
                    "use": "deposited",
                    "described_as": "synthetic 10x contrast with per-cell m0",
                    "source_kind": "repository",
                    "locatable": True,
                }
            ],
        }
    ]
    (paper_dir / "experiments.yaml").write_text(yaml.safe_dump(edoc, sort_keys=False), encoding="utf-8")
    cdoc = yaml.safe_load((paper_dir / "claims.yaml").read_text(encoding="utf-8"))
    cdoc["paper_id"] = "PMC8888888"
    cdoc["claims"] = [{**cdoc["claims"][0], "claim_id": "PMC8888888.c01", "backed_by": ["PMC8888888.e01"]}]
    (paper_dir / "claims.yaml").write_text(yaml.safe_dump(cdoc, sort_keys=False), encoding="utf-8")
    (paper_dir / "links.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.4",
                "paper_id": "PMC8888888",
                "links": [
                    {
                        "claim_id": "PMC8888888.c01",
                        "contrast_id": "GSE_SYNTH_NA.rapa_vs_veh",
                        "link_status": "rubric_confirmed",
                        "link_type": "same_experiment",
                        "variable_match": "exact",
                        "context_match": "exact",
                        "modality_match": "same",
                        "feature_id": "ENSMUSG00000029752",
                        "notes": "Synthetic link for per-cell m0 model comparison test.",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    tv_dir = iso_repo / "trusted_verifications"
    tv_dir.mkdir(parents=True, exist_ok=True)
    write_claim_verifications(
        paper_dir,
        tv_dir,
        {"PMC8888888.c01": "machine_verified"},
        text_source="fetched",
        paper_source="pmc_mirror",
        identity="ok",
    )

    ds_dir = iso_repo / "datasets" / "GSE_SYNTH_NA"
    (ds_dir / "contrasts").mkdir(parents=True)
    contrast = {
        "schema_version": "0.1",
        "contrast_id": "GSE_SYNTH_NA.rapa_vs_veh",
        "dataset_id": "GSE_SYNTH_NA",
        "question_title": "Synthetic rapamycin contrast",
        "variable": {"kind": "chemical", "target": "CHEBI:9168"},
        "variable_type": "two_group",
        "group_column": "treatment",
        "case_value": "rapamycin",
        "reference_value": "vehicle",
        "donor_pool_id": "GSE_SYNTH_NA_cohort",
        "shared_control_group_id": "GSE_SYNTH_NA_ctrl",
        "unit_of_replication": "animal",
        "author_model_spec": {"unit": "cell"},
        "context": {
            "taxon": "NCBITaxon:10090",
            "anatomy": "UBERON:0002107",
            "model_system": "animal_in_vivo",
            "sex": "mixed",
            "age_or_stage": "16 weeks",
        },
    }
    (ds_dir / "contrasts" / "rapa_vs_veh.yaml").write_text(yaml.safe_dump(contrast, sort_keys=False), encoding="utf-8")
    (ds_dir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": "GSE_SYNTH_NA",
                "taxon": "NCBITaxon:10090",
                "modality": "EFO:0008913",
                "declared_scale": "raw_counts",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": 6,
                "sources": [],
                "exclusions": [],
                "positive_controls": [],
                "parser": {"entrypoint": "parse.py:load_dataset"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    vdir = tmp_path / "vectors"
    vdir.mkdir()
    obs_rows = pd.DataFrame(
        [
            {
                "contrast_id": "GSE_SYNTH_NA.rapa_vs_veh",
                "dataset_id": "GSE_SYNTH_NA",
                "model_id": "m0_author",
                "model_status": "not_reproduced_per_cell",
                "feature_id": "ENSMUSG00000029752",
                "feature_type": "molecular_or_trait",
                "effect": np.float32(np.nan),
                "std_error": np.float32(np.nan),
                "p_value": np.float32(np.nan),
                "q_value": np.float32(np.nan),
                "z_stat": np.float32(np.nan),
                "n_eff": np.float32(np.nan),
                "mean_abundance": np.float32(np.nan),
                "fraction_detected_case": np.float32(np.nan),
                "fraction_detected_ref": np.float32(np.nan),
                "hurdle_p_value": np.float32(np.nan),
                "mapped": True,
                "effect_metric": None,
                "normalization_method": None,
                "normalization_flag": None,
                "normalization_detail": None,
                "covariates_included": "[]",
                "covariates_dropped": "{}",
            },
            {
                "contrast_id": "GSE_SYNTH_NA.rapa_vs_veh",
                "dataset_id": "GSE_SYNTH_NA",
                "model_id": "m1_replicate_adjusted",
                "model_status": "estimable",
                "feature_id": "ENSMUSG00000029752",
                "feature_type": "molecular_or_trait",
                "effect": np.float32(-1.4),
                "std_error": np.float32(0.2),
                "p_value": np.float32(0.001),
                "q_value": np.float32(0.005),
                "z_stat": np.float32(-7.0),
                "n_eff": np.float32(6.0),
                "mean_abundance": np.float32(8.0),
                "fraction_detected_case": np.float32(1.0),
                "fraction_detected_ref": np.float32(1.0),
                "hurdle_p_value": np.float32(1.0),
                "mapped": True,
                "effect_metric": "log2FC",
                "normalization_method": "library_size",
                "normalization_flag": "ok",
                "normalization_detail": None,
                "covariates_included": "[]",
                "covariates_dropped": "{}",
            },
        ]
    )
    obs_rows["n_units_case"] = pd.array([pd.NA, 3], dtype="Int32")
    obs_rows["n_units_ref"] = pd.array([pd.NA, 3], dtype="Int32")
    obs_rows["measured"] = pd.array([pd.NA, True], dtype="boolean")
    obs_rows.to_parquet(vdir / "GSE_SYNTH_NA.rapa_vs_veh.parquet", index=False)

    db_file = tmp_path / "map_na.sqlite"
    summary = compile_map(vdir, db_file, repo_root=iso_repo, include_examples=False)
    assert summary["verified_headline"]["model_comparison_counts"] == {"n/a": 1}


def test_fu3_zero_matched_barcodes_raises_even_with_allow_missing_barcodes(tmp_path: Path) -> None:
    dense = np.array([[2, 1], [0, 3]], dtype=np.int32)
    features = [("FAKE_G1", "N1", "Gene Expression"), ("FAKE_G2", "N2", "Gene Expression")]
    barcodes = ["FAKE_C1", "FAKE_C2"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes)
    for allow in (False, True):
        with pytest.raises(ValueError, match="matched 0"):
            sdk.read_10x_mtx_pseudobulk(
                str(tmp_path), mtx, feat, bc, cell_barcodes=["FAKE_ABSENT"], allow_missing_barcodes=allow
            )
        with pytest.raises(ValueError, match="matched 0"):
            sdk.read_10x_mtx_sparse(
                str(tmp_path), mtx, feat, bc, cell_barcodes=["FAKE_ABSENT"], allow_missing_barcodes=allow
            )
    if _has_h5py():
        _write_10x_h5_v3(
            tmp_path / "z.h5", dense, ["FAKE_G1", "FAKE_G2"], ["N1", "N2"], ["Gene Expression", "Gene Expression"], barcodes
        )
        for allow in (False, True):
            with pytest.raises(ValueError, match="matched 0"):
                sdk.read_10x_h5_pseudobulk(
                    str(tmp_path), "z.h5", cell_barcodes=["FAKE_ABSENT"], allow_missing_barcodes=allow
                )
            with pytest.raises(ValueError, match="matched 0"):
                sdk.read_10x_h5_sparse(
                    str(tmp_path), "z.h5", cell_barcodes=["FAKE_ABSENT"], allow_missing_barcodes=allow
                )


def test_fu4_checker_writes_reader_exclusions_csv_and_cleans_stale(tmp_path: Path) -> None:
    ddir = tmp_path / "datasets" / "GSE_SYNTH_EX"
    fdir = ddir / "fixtures"
    cdir = ddir / "contrasts"
    fdir.mkdir(parents=True)
    cdir.mkdir(parents=True)

    reg = Registry.load(DEMO_ROOT)
    mouse_genes = sorted(
        tid for tid, term in reg.terms.items() if term.get("type") == "gene" and term.get("taxon") == "NCBITaxon:10090"
    )[:30]
    features = [(gid, f"SYM_{i}", "Gene Expression") for i, gid in enumerate(mouse_genes)]
    features.append(("FAKE_AB_EX", "PROT_EX", "Antibody Capture"))

    rng = np.random.default_rng(309)
    sources: list[dict] = []
    sample_rows: list[dict] = []
    lib_lines: list[str] = []
    for idx in range(1, 7):
        grp = "ctrl" if idx <= 3 else "treated"
        dense = rng.integers(10, 50, size=(len(features), 3), dtype=np.int64)
        barcodes = [f"L{idx}_C1", f"L{idx}_C2", f"L{idx}_DROP"]
        mtx, feat, bc = _write_10x_mtx(fdir, dense, features, barcodes, prefix=f"s{idx}_", gzipped=True)
        for fn in (mtx, feat, bc):
            fp = fdir / fn
            sources.append(
                {
                    "url": f"https://example.org/GSE_SYNTH_EX/{fn}",
                    "local_name": fn,
                    "sha256": _sha256(fp),
                    "bytes": fp.stat().st_size,
                }
            )
        sample_rows.append({"sample_id": f"S{idx}", "replicate_unit_id": f"A{idx}", "treatment": grp})
        if idx == 1:
            bc_arg = f'["L{idx}_C1", "L{idx}_C2", "FAKE_MISSING_BC"]'
            extra = ", allow_missing_barcodes=True"
        else:
            bc_arg = f'["L{idx}_C1", "L{idx}_C2"]'
            extra = ""
        lib_lines.append(
            f'    raw["S{idx}"] = sdk.read_10x_mtx_pseudobulk(input_dir, "{mtx}", "{feat}", "{bc}", cell_barcodes={bc_arg}{extra})'
        )

    ss_path = fdir / "sample_sheet.tsv"
    pd.DataFrame(sample_rows).to_csv(ss_path, sep="\t", index=False)
    sources.insert(
        0,
        {
            "url": "https://example.org/GSE_SYNTH_EX/sample_sheet.tsv",
            "local_name": "sample_sheet.tsv",
            "sha256": _sha256(ss_path),
            "bytes": ss_path.stat().st_size,
        },
    )
    (ddir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": "GSE_SYNTH_EX",
                "taxon": "NCBITaxon:10090",
                "modality": "EFO:0008913",
                "declared_scale": "raw_counts",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": 6,
                "sources": sources,
                "exclusions": [],
                "positive_controls": [],
                "parser": {"entrypoint": "parse.py:load_dataset"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (cdir / "c1.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "contrast_id": "GSE_SYNTH_EX.c1",
                "dataset_id": "GSE_SYNTH_EX",
                "question_title": "Synthetic exclusions test",
                "variable": {"kind": "drug", "target": "UNRESOLVED:FAKE_DRUG"},
                "variable_type": "two_group",
                "group_column": "treatment",
                "case_value": "treated",
                "reference_value": "ctrl",
                "donor_pool_id": "GSE_SYNTH_EX_cohort",
                "shared_control_group_id": "GSE_SYNTH_EX_ctrl",
                "unit_of_replication": "animal",
                "context": {
                    "taxon": "NCBITaxon:10090",
                    "anatomy": "UBERON:0002107",
                    "model_system": "animal_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "adult",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (ddir / "parse.py").write_text(
        "import pandas as pd\nfrom a4b import sdk\ndef load_dataset(input_dir):\n"
        '    samples_df = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n    raw = {}\n'
        + "\n".join(lib_lines)
        + "\n    return samples_df, pd.DataFrame(raw)\n",
        encoding="utf-8",
    )

    chk_out = tmp_path / "chk_out"
    res, _ = check_dataset_dir(ddir, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=chk_out)
    assert res.passed, res.hard_errors
    assert res.info.get("exclusions_file") == READER_EXCLUSIONS_FILE
    ex_csv = chk_out / READER_EXCLUSIONS_FILE
    assert ex_csv.is_file()
    with ex_csv.open(newline="", encoding="utf-8") as fh:
        ex_rows = list(csv.DictReader(fh))
    kinds = {r["kind"] for r in ex_rows}
    assert kinds == {"feature", "requested_barcode", "cells"}
    assert any(r["kind"] == "feature" and r["item_id"] == "FAKE_AB_EX" for r in ex_rows)
    assert any(r["kind"] == "requested_barcode" and r["item_id"] == "FAKE_MISSING_BC" for r in ex_rows)
    assert any(r["kind"] == "cells" and r["count"] == "1" for r in ex_rows)

    tables_dir = tmp_path / "tables"
    rec = parse_dataset_to_tables(ddir, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert rec["exclusions_file"] == READER_EXCLUSIONS_FILE
    assert (tables_dir / READER_EXCLUSIONS_FILE).is_file()

    vec_dir = tmp_path / "vectors"
    receipt = run_models_from_tables(ddir, tables_dir, vec_dir, hash_tables(tables_dir), repo_root=DEMO_ROOT)
    assert receipt["info"]["exclusions_file"] == READER_EXCLUSIONS_FILE
    assert (vec_dir / READER_EXCLUSIONS_FILE).is_file()

    # Re-running check_dataset_dir on clean GSE_DEMO_01 into chk_out removes stale exclusions.csv
    res_clean, _ = check_dataset_dir(
        DEMO_ROOT / "datasets" / "GSE_DEMO_01", repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=chk_out
    )
    assert res_clean.passed
    assert not (chk_out / READER_EXCLUSIONS_FILE).exists()


def test_fu5_unguarded_baseline_does_not_leak_into_guarded_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dense = np.array([[2, 1], [0, 3]], dtype=np.int32)
    features = [("FAKE_G1", "N1", "Gene Expression"), ("FAKE_G2", "N2", "Gene Expression")]
    barcodes = ["FAKE_C1", "FAKE_C2"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, gzipped=False)

    rss_vals = [100.0]
    monkeypatch.setattr(_tenx, "_BASELINE_RSS_MB", None)
    monkeypatch.setattr(_tenx, "_current_rss_mb", lambda: rss_vals[0])
    monkeypatch.setattr(_tenx, "_peak_rss_mb", lambda: rss_vals[0])
    monkeypatch.delenv("A4B_MAX_MEMORY_MB", raising=False)

    # Earlier unguarded read captures _BASELINE_RSS_MB = 100.0
    sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)
    assert _tenx._BASELINE_RSS_MB == 100.0

    # Later host memory rises to 500 MB before entering guard with 50 MB limit
    rss_vals[0] = 500.0
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "50")
    with _tenx._adapter_execution_guard():
        rss_vals[0] = 505.0
        pb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc, max_memory_mb=32.0)
        assert pb.to_dict() == {"FAKE_G1": 3, "FAKE_G2": 3}
    assert _tenx._BASELINE_RSS_MB == 100.0


def test_fu6_f1_zero_nnz_whitespace_only_mtx_succeeds(tmp_path: Path) -> None:
    (tmp_path / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")

    for idx, body in enumerate(
        (
            b"%%MatrixMarket matrix coordinate integer general\n2 2 0\n\n",
            b"%%MatrixMarket matrix coordinate integer general\n2 2 0\n   \t  \n\r\n",
            b"%%MatrixMarket matrix coordinate integer general\n2 2 0\n" + (b" " * 1023 + b"\n") * 4200,
        )
    ):
        name = f"zero_ws_{idx}.mtx"
        (tmp_path / name).write_bytes(body)
        pb = sdk.read_10x_mtx_pseudobulk(str(tmp_path), name, "f.tsv", "b.tsv")
        assert pb.to_dict() == {"FAKE_G1": 0, "FAKE_G2": 0}
        sp_res = sdk.read_10x_mtx_sparse(str(tmp_path), name, "f.tsv", "b.tsv")
        assert sp_res["matrix"].shape == (2, 2) and sp_res["matrix"].nnz == 0


def test_fu7_large_uncompressed_mtx_conservative_refusal_before_read(tmp_path: Path) -> None:
    (tmp_path / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")
    big_mtx = tmp_path / "large_uncompressed.mtx"
    big_mtx.write_bytes(
        b"%%MatrixMarket matrix coordinate integer general\n2 2 1\n"
        + (b" " * 1024 + b"\n") * 1100
        + b"1 1 7\n"
    )
    with pytest.raises(MemoryError, match="Raw input file size"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), big_mtx.name, "f.tsv", "b.tsv", max_memory_mb=0.5)
    with pytest.raises(MemoryError, match="Raw input file size"):
        sdk.read_10x_mtx_sparse(str(tmp_path), big_mtx.name, "f.tsv", "b.tsv", max_memory_mb=0.5)


def test_fu8_f3_real_matrix_reporting_integer_guard_and_null_author_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "f.tsv").write_text("FAKE_G1\tN1\tGene Expression\nFAKE_G2\tN2\tGene Expression\n", encoding="utf-8")
    (tmp_path / "b.tsv").write_text("FAKE_C1\nFAKE_C2\n", encoding="utf-8")

    (tmp_path / "int.mtx").write_text(
        "%%MatrixMarket matrix coordinate integer general\n2 2 1\n1 1 5\n", encoding="utf-8"
    )
    (tmp_path / "real_frac.mtx").write_text(
        "%%MatrixMarket matrix coordinate real general\n2 2 2\n1 1 0.5\n1 2 0.5\n", encoding="utf-8"
    )
    _, int_rep = sdk.read_10x_mtx_pseudobulk(str(tmp_path), "int.mtx", "f.tsv", "b.tsv", return_report=True)
    assert int_rep["matrix_field"] == "integer"
    assert int_rep["data_dtype"] == "int64"
    assert int_rep["has_fractional_values"] is False

    pb_real, real_rep = sdk.read_10x_mtx_pseudobulk(str(tmp_path), "real_frac.mtx", "f.tsv", "b.tsv", return_report=True)
    assert float(pb_real["FAKE_G1"]) == pytest.approx(1.0)
    assert real_rep["matrix_field"] == "real"
    assert real_rep["data_dtype"] == "float64"
    assert real_rep["has_fractional_values"] is True

    with pytest.raises(ValueError, match="require_integer=True"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "real_frac.mtx", "f.tsv", "b.tsv", require_integer=True)

    if _has_h5py():
        _write_10x_h5_v3(
            tmp_path / "float.h5",
            np.array([[0.5, 0.5], [1.0, 0.0]], dtype=np.float32),
            ["FAKE_G1", "FAKE_G2"],
            ["N1", "N2"],
            ["Gene Expression", "Gene Expression"],
            ["FAKE_C1", "FAKE_C2"],
            dtype=np.float32,
        )
        _, h5_rep = sdk.read_10x_h5_pseudobulk(str(tmp_path), "float.h5", return_report=True)
        assert h5_rep["matrix_field"] == "real"
        assert h5_rep["data_dtype"] == "float32"
        assert h5_rep["has_fractional_values"] is True
        with pytest.raises(ValueError, match="require_integer=True"):
            sdk.read_10x_h5_pseudobulk(str(tmp_path), "float.h5", require_integer=True)

    # checker.py refuses declared_scale: raw_counts when a 10x reader summed fractional values (even if totals sum to 1.0)
    ddir = tmp_path / "datasets" / "GSE_SYNTH_REAL"
    fdir = ddir / "fixtures"
    cdir = ddir / "contrasts"
    fdir.mkdir(parents=True)
    cdir.mkdir(parents=True)
    (fdir / "f.tsv").write_text("ENSMUSG00000029752\tAsns\tGene Expression\nENSMUSG00000038508\tGdf15\tGene Expression\n", encoding="utf-8")
    (fdir / "b.tsv").write_text("C1\nC2\n", encoding="utf-8")
    (fdir / "m.mtx").write_text("%%MatrixMarket matrix coordinate real general\n2 2 4\n1 1 0.5\n1 2 0.5\n2 1 1.0\n2 2 1.0\n", encoding="utf-8")
    ss = pd.DataFrame(
        [{"sample_id": f"S{i}", "replicate_unit_id": f"A{i}", "treatment": "ctrl" if i <= 3 else "trt"} for i in range(1, 7)]
    )
    ss_path = fdir / "sample_sheet.tsv"
    ss.to_csv(ss_path, sep="\t", index=False)
    sources = [
        {"url": f"https://example.org/{fn}", "local_name": fn, "sha256": _sha256(fdir / fn), "bytes": (fdir / fn).stat().st_size}
        for fn in ("sample_sheet.tsv", "m.mtx", "f.tsv", "b.tsv")
    ]
    (ddir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": "GSE_SYNTH_REAL",
                "taxon": "NCBITaxon:10090",
                "modality": "EFO:0008913",
                "declared_scale": "raw_counts",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": 6,
                "sources": sources,
                "exclusions": [],
                "positive_controls": [],
                "parser": {"entrypoint": "parse.py:load_dataset"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (cdir / "c1.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "contrast_id": "GSE_SYNTH_REAL.c1",
                "dataset_id": "GSE_SYNTH_REAL",
                "question_title": "Real-valued 10x guard test",
                "variable": {"kind": "drug", "target": "UNRESOLVED:FAKE_DRUG"},
                "variable_type": "two_group",
                "group_column": "treatment",
                "case_value": "trt",
                "reference_value": "ctrl",
                "donor_pool_id": "GSE_SYNTH_REAL_cohort",
                "shared_control_group_id": "GSE_SYNTH_REAL_ctrl",
                "unit_of_replication": "animal",
                "context": {
                    "taxon": "NCBITaxon:10090",
                    "anatomy": "UBERON:0002107",
                    "model_system": "animal_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "adult",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (ddir / "parse.py").write_text(
        "import pandas as pd\nfrom a4b import sdk\ndef load_dataset(input_dir):\n"
        '    s = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        '    pb = sdk.read_10x_mtx_pseudobulk(input_dir, "m.mtx", "f.tsv", "b.tsv")\n'
        '    return s, pd.DataFrame({sid: pb for sid in s["sample_id"]})\n',
        encoding="utf-8",
    )
    res_real, _ = check_dataset_dir(ddir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert not res_real.passed
    assert any("fractional values" in e for e in res_real.hard_errors)

    # F3: author_model_spec: None in unvalidated contrast dict passed to models.py does not raise AttributeError
    int_ddir = tmp_path / "datasets" / "GSE_SYNTH_F3"
    int_fdir = int_ddir / "fixtures"
    int_cdir = int_ddir / "contrasts"
    int_fdir.mkdir(parents=True)
    int_cdir.mkdir(parents=True)
    (int_fdir / "f.tsv").write_text(
        "ENSMUSG00000029752\tAsns\tGene Expression\nENSMUSG00000038508\tGdf15\tGene Expression\n", encoding="utf-8"
    )
    (int_fdir / "b.tsv").write_text("C1\nC2\n", encoding="utf-8")
    for fn, text in (
        ("m1.mtx", "%%MatrixMarket matrix coordinate integer general\n2 2 2\n1 1 10\n2 2 20\n"),
        ("m2.mtx", "%%MatrixMarket matrix coordinate integer general\n2 2 2\n1 1 12\n2 2 18\n"),
    ):
        (int_fdir / fn).write_text(text, encoding="utf-8")
    ss3 = pd.DataFrame(
        [
            {
                "sample_id": f"S{i}",
                "replicate_unit_id": f"A{i}",
                "treatment": "ctrl" if i <= 3 else "trt",
                "mtx": "m1.mtx" if i % 2 else "m2.mtx",
            }
            for i in range(1, 7)
        ]
    )
    ss3_path = int_fdir / "sample_sheet.tsv"
    ss3[["sample_id", "replicate_unit_id", "treatment"]].to_csv(ss3_path, sep="\t", index=False)
    f3_sources = [
        {"url": f"https://example.org/{fn}", "local_name": fn, "sha256": _sha256(int_fdir / fn), "bytes": (int_fdir / fn).stat().st_size}
        for fn in ("sample_sheet.tsv", "m1.mtx", "m2.mtx", "f.tsv", "b.tsv")
    ]
    (int_ddir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": "GSE_SYNTH_F3",
                "taxon": "NCBITaxon:10090",
                "modality": "EFO:0008913",
                "declared_scale": "raw_counts",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": 6,
                "sources": f3_sources,
                "exclusions": [],
                "positive_controls": [],
                "parser": {"entrypoint": "parse.py:load_dataset"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (int_cdir / "c1.yaml").write_text((cdir / "c1.yaml").read_text(encoding="utf-8").replace("GSE_SYNTH_REAL", "GSE_SYNTH_F3"), encoding="utf-8")
    (int_ddir / "parse.py").write_text(
        "import pandas as pd\nfrom a4b import sdk\ndef load_dataset(input_dir):\n"
        '    s = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        '    pb1 = sdk.read_10x_mtx_pseudobulk(input_dir, "m1.mtx", "f.tsv", "b.tsv")\n'
        '    pb2 = sdk.read_10x_mtx_pseudobulk(input_dir, "m2.mtx", "f.tsv", "b.tsv")\n'
        '    return s, pd.DataFrame({sid: (pb1 if i % 2 else pb2) for i, sid in enumerate(s["sample_id"], 1)})\n',
        encoding="utf-8",
    )
    f3_tables = tmp_path / "f3_tables"
    parse_dataset_to_tables(int_ddir, f3_tables, repo_root=DEMO_ROOT, execute_untrusted=True)
    orig_safe_load = yaml.safe_load
    c1_loads = [0]

    def _safe_load_null_spec(text, *args, **kwargs):
        doc = orig_safe_load(text, *args, **kwargs)
        if isinstance(doc, dict) and doc.get("contrast_id") == "GSE_SYNTH_F3.c1":
            c1_loads[0] += 1
            if c1_loads[0] >= 2:
                doc["author_model_spec"] = None
        return doc

    monkeypatch.setattr("a4b.models.yaml.safe_load", _safe_load_null_spec)
    f3_receipt = run_models_from_tables(
        int_ddir, f3_tables, tmp_path / "f3_out", hash_tables(f3_tables), repo_root=DEMO_ROOT
    )
    assert f3_receipt["vector_files"]


def _make_synth_10x_dataset(
    tmp_path: Path,
    dataset_id: str,
    fixtures_writer,
    parse_py_text: str,
    *,
    n_samples: int = 6,
) -> Path:
    ddir = tmp_path / "datasets" / dataset_id
    fdir = ddir / "fixtures"
    cdir = ddir / "contrasts"
    fdir.mkdir(parents=True)
    cdir.mkdir(parents=True)

    extra_names = fixtures_writer(fdir)
    sample_rows = [
        {"sample_id": f"S{i}", "replicate_unit_id": f"A{i}", "treatment": "ctrl" if i <= n_samples // 2 else "trt"}
        for i in range(1, n_samples + 1)
    ]
    ss_path = fdir / "sample_sheet.tsv"
    pd.DataFrame(sample_rows).to_csv(ss_path, sep="\t", index=False)
    all_names = ["sample_sheet.tsv", *extra_names]
    sources = [
        {
            "url": f"https://example.org/{dataset_id}/{fn}",
            "local_name": fn,
            "sha256": _sha256(fdir / fn),
            "bytes": (fdir / fn).stat().st_size,
        }
        for fn in all_names
    ]
    (ddir / "manifest.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "registry_version": "2026.12.ensembl-verified-v0.2",
                "dataset_id": dataset_id,
                "taxon": "NCBITaxon:10090",
                "modality": "EFO:0008913",
                "declared_scale": "raw_counts",
                "unit_of_replication": "animal",
                "replicate_unit_evidence": "repository_metadata",
                "expected_sample_count": n_samples,
                "sources": sources,
                "exclusions": [],
                "positive_controls": [],
                "parser": {"entrypoint": "parse.py:load_dataset"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (cdir / "c1.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": "0.1",
                "contrast_id": f"{dataset_id}.c1",
                "dataset_id": dataset_id,
                "question_title": "Synthetic 10x verification contrast",
                "variable": {"kind": "drug", "target": "UNRESOLVED:FAKE_DRUG"},
                "variable_type": "two_group",
                "group_column": "treatment",
                "case_value": "trt",
                "reference_value": "ctrl",
                "donor_pool_id": f"{dataset_id}_cohort",
                "shared_control_group_id": f"{dataset_id}_ctrl",
                "unit_of_replication": "animal",
                "context": {
                    "taxon": "NCBITaxon:10090",
                    "anatomy": "UBERON:0002107",
                    "model_system": "animal_in_vivo",
                    "sex": "not_reported",
                    "age_or_stage": "adult",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (ddir / "parse.py").write_text(parse_py_text, encoding="utf-8")
    return ddir


def test_f6_f4_subprocess_ipc_exclusions_and_stale_cleanup(tmp_path: Path) -> None:
    reg = Registry.load(DEMO_ROOT)
    mouse_genes = sorted(
        tid for tid, term in reg.terms.items() if term.get("type") == "gene" and term.get("taxon") == "NCBITaxon:10090"
    )[:30]
    features = [(gid, f"SYM_{i}", "Gene Expression") for i, gid in enumerate(mouse_genes)]
    features.append(("FAKE_AB_SP", "PROT_SP", "Antibody Capture"))

    rng = np.random.default_rng(606)
    dense = rng.integers(10, 50, size=(len(features), 3), dtype=np.int64)
    barcodes = ["BC_1", "BC_2", "BC_DROP"]

    def _write_fixtures(fdir: Path) -> list[str]:
        mtx, feat, bc = _write_10x_mtx(fdir, dense, features, barcodes, prefix="sp_", gzipped=True)
        return [mtx, feat, bc]

    # Lazy import inside load_dataset + sparse reader exercises both lazy guard activation and K23 via subprocess IPC.
    parse_py = (
        "import numpy as np\n"
        "import pandas as pd\n"
        "def load_dataset(input_dir):\n"
        "    from a4b import sdk\n"
        '    samples_df = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        "    sp_res = sdk.read_10x_mtx_sparse(\n"
        '        input_dir, "sp_matrix.mtx.gz", "sp_features.tsv.gz", "sp_barcodes.tsv.gz",\n'
        '        cell_barcodes=["BC_1", "BC_2", "FAKE_MISSING_BC"], allow_missing_barcodes=True,\n'
        "    )\n"
        '    vec = np.asarray(sp_res["matrix"].sum(axis=1)).ravel()\n'
        '    pb = pd.Series(vec, index=sp_res["features"])\n'
        '    return samples_df, pd.DataFrame({sid: pb for sid in samples_df["sample_id"]})\n'
    )
    ddir = _make_synth_10x_dataset(tmp_path, "GSE_SYNTH_F6", _write_fixtures, parse_py)

    run_out = tmp_path / "run_out"
    receipt = run_dataset_models(ddir, out_dir=run_out, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert receipt["info"]["exclusions_file"] == READER_EXCLUSIONS_FILE
    ex_csv = run_out / READER_EXCLUSIONS_FILE
    assert ex_csv.is_file()
    with ex_csv.open(newline="", encoding="utf-8") as fh:
        ex_rows = list(csv.DictReader(fh))
    assert {r["kind"] for r in ex_rows} == {"feature", "requested_barcode", "cells"}
    assert any(r["kind"] == "feature" and r["item_id"] == "FAKE_AB_SP" for r in ex_rows)
    assert any(r["kind"] == "requested_barcode" and r["item_id"] == "FAKE_MISSING_BC" for r in ex_rows)
    assert any(r["kind"] == "cells" and r["count"] == "1" for r in ex_rows)

    # K28: parse_dataset_to_tables removes stale exclusions.csv when re-run on clean dataset.
    tables_dir = tmp_path / "tables_clean"
    rec_ex = parse_dataset_to_tables(ddir, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert rec_ex["exclusions_file"] == READER_EXCLUSIONS_FILE
    assert (tables_dir / READER_EXCLUSIONS_FILE).is_file()
    clean_ds = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
    rec_clean = parse_dataset_to_tables(clean_ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert "exclusions_file" not in rec_clean
    assert not (tables_dir / READER_EXCLUSIONS_FILE).exists()

    # K29: run_models_from_tables removes stale exclusions.csv when re-run on clean dataset.
    clean_vec = tmp_path / "vec_stale"
    clean_vec.mkdir()
    stale_models = clean_vec / READER_EXCLUSIONS_FILE
    stale_models.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x_mtx,feature,OLD,1,r\n", encoding="utf-8")
    receipt_clean = run_models_from_tables(
        clean_ds, tables_dir, clean_vec, hash_tables(tables_dir), repo_root=DEMO_ROOT
    )
    assert "exclusions_file" not in receipt_clean["info"]
    assert not stale_models.exists()

    # F4: check_dataset_dir removes stale exclusions.csv when adapter fails or returns non-DataFrame output.
    fail_ds = _make_synth_10x_dataset(
        tmp_path / "fail_exec",
        "GSE_SYNTH_FAIL",
        _write_fixtures,
        "def load_dataset(input_dir):\n    raise RuntimeError('boom')\n",
    )
    chk_fail_out = tmp_path / "chk_fail_out"
    chk_fail_out.mkdir()
    stale_chk = chk_fail_out / READER_EXCLUSIONS_FILE
    stale_chk.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x_mtx,feature,OLD,1,r\n", encoding="utf-8")
    res_fail, _ = check_dataset_dir(fail_ds, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=chk_fail_out)
    assert not res_fail.passed
    assert not stale_chk.exists()


def test_k23_k24_k25_k34_f3_reader_reports_and_guard_reset(tmp_path: Path) -> None:
    dense = np.array([[5, 2, 1], [4, 0, 3]], dtype=np.int32)
    features = [("FAKE_G1", "N1", "Gene Expression"), ("FAKE_AB", "P1", "Antibody Capture")]
    barcodes = ["C1", "C2", "C3"]
    mtx, feat, bc = _write_10x_mtx(tmp_path, dense, features, barcodes, gzipped=True)

    # F3 + K23 + K34: deep-copy protection, sparse MTX report recording, and guard reset on exit.
    with _tenx._adapter_execution_guard():
        _, rep_pb = sdk.read_10x_mtx_pseudobulk(
            str(tmp_path), mtx, feat, bc, cell_barcodes=["C1", "C2"], return_report=True
        )
        rep_pb["exclusions"].clear()
        rep_pb["dropped_features"].clear()
        sp_mtx = sdk.read_10x_mtx_sparse(str(tmp_path), mtx, feat, bc, cell_barcodes=["C1"])
        assert sp_mtx["n_features_dropped"] == 1
        recorded = _tenx._get_recorded_reader_reports()
        assert len(recorded) == 2
        assert [e["id"] for e in recorded[0]["exclusions"]] == ["FAKE_AB"]
        assert recorded[1]["source_file"] == mtx
        assert recorded[1]["n_cells_dropped"] == 2

        with _tenx._adapter_execution_guard():
            assert _tenx._get_recorded_reader_reports() == []
            sdk.read_10x_mtx_sparse(str(tmp_path), mtx, feat, bc)
            assert len(_tenx._get_recorded_reader_reports()) == 1
        assert len(_tenx._get_recorded_reader_reports()) == 2

    # K34: exiting guard resets bucket so outside reads do not accumulate.
    assert _tenx._get_recorded_reader_reports() == []
    sdk.read_10x_mtx_pseudobulk(str(tmp_path), mtx, feat, bc)
    assert _tenx._get_recorded_reader_reports() == []

    # K24 + K25: H5 pseudobulk and sparse report recording.
    if _has_h5py():
        _write_10x_h5_v3(
            tmp_path / "rec.h5",
            dense,
            ["FAKE_G1", "FAKE_AB"],
            ["N1", "P1"],
            ["Gene Expression", "Antibody Capture"],
            barcodes,
        )
        with _tenx._adapter_execution_guard():
            _, h5_pb_rep = sdk.read_10x_h5_pseudobulk(
                str(tmp_path), "rec.h5", cell_barcodes=["C1"], return_report=True
            )
            h5_sp_rep = sdk.read_10x_h5_sparse(str(tmp_path), "rec.h5", cell_barcodes=["C1", "C2"])
            assert h5_pb_rep["n_features_dropped"] == 1
            assert h5_sp_rep["n_features_dropped"] == 1
            h5_rec = _tenx._get_recorded_reader_reports()
            assert len(h5_rec) == 2
            assert h5_rec[0]["format"] == "10x_h5" and h5_rec[0]["n_cells_dropped"] == 2
            assert h5_rec[1]["format"] == "10x_h5" and h5_rec[1]["n_cells_dropped"] == 1
        assert _tenx._get_recorded_reader_reports() == []


def test_k12_k14_k15_k16_fractional_detection_all_readers(tmp_path: Path) -> None:
    (tmp_path / "f.tsv").write_text(
        "FAKE_G1\tN1\tGene Expression\nFAKE_AB\tP1\tAntibody Capture\n", encoding="utf-8"
    )
    (tmp_path / "b.tsv").write_text("C1\nC2\n", encoding="utf-8")

    # K12: read_10x_mtx_sparse fractional vs integer-valued real vs dropped-only fractional.
    (tmp_path / "sp_frac.mtx").write_text(
        "%%MatrixMarket matrix coordinate real general\n2 2 2\n1 1 0.25\n2 2 0.5\n", encoding="utf-8"
    )
    (tmp_path / "sp_int_real.mtx").write_text(
        "%%MatrixMarket matrix coordinate real general\n2 2 2\n1 1 2.0\n2 2 0.5\n", encoding="utf-8"
    )
    sp_frac = sdk.read_10x_mtx_sparse(str(tmp_path), "sp_frac.mtx", "f.tsv", "b.tsv")
    assert sp_frac["matrix_field"] == "real"
    assert sp_frac["data_dtype"] == "float64"
    assert sp_frac["has_fractional_values"] is True

    sp_kept_int = sdk.read_10x_mtx_sparse(
        str(tmp_path), "sp_int_real.mtx", "f.tsv", "b.tsv", feature_type="Gene Expression"
    )
    assert sp_kept_int["matrix_field"] == "real"
    assert sp_kept_int["has_fractional_values"] is False

    if _has_h5py():
        # K14 + K15 + K16: H5 fractional detection across kept-only scoping, big-cell chunking, and sparse H5.
        _write_10x_h5_v3(
            tmp_path / "h5_dropped_frac.h5",
            np.array([[2.0, 1.0], [0.5, 0.25]], dtype=np.float32),
            ["FAKE_G1", "FAKE_AB"],
            ["N1", "P1"],
            ["Gene Expression", "Antibody Capture"],
            ["C1", "C2"],
            dtype=np.float32,
        )
        _, pb_scoped = sdk.read_10x_h5_pseudobulk(
            str(tmp_path), "h5_dropped_frac.h5", feature_type="Gene Expression", return_report=True
        )
        assert pb_scoped["has_fractional_values"] is False

        _write_10x_h5_v3(
            tmp_path / "h5_all_frac.h5",
            np.array([[0.5, 1.0], [1.5, 0.0]], dtype=np.float32),
            ["FAKE_G1", "FAKE_G2"],
            ["N1", "N2"],
            ["Gene Expression", "Gene Expression"],
            ["C1", "C2"],
            dtype=np.float32,
        )
        # K15: big-cell branch (cell C1 has 2 nonzeros > chunk_size=1; subset barcodes so all_cells=False).
        _, pb_bigcell = sdk.read_10x_h5_pseudobulk(
            str(tmp_path), "h5_all_frac.h5", cell_barcodes=["C1"], chunk_size=1, return_report=True
        )
        assert pb_bigcell["has_fractional_values"] is True

        # K16: H5 sparse fractional detection (both multi-cell chunk and big-cell chunk_size=1).
        sp_h5_norm = sdk.read_10x_h5_sparse(str(tmp_path), "h5_all_frac.h5")
        assert sp_h5_norm["matrix_field"] == "real"
        assert sp_h5_norm["data_dtype"] == "float32"
        assert sp_h5_norm["has_fractional_values"] is True

        sp_h5_big = sdk.read_10x_h5_sparse(str(tmp_path), "h5_all_frac.h5", chunk_size=1)
        assert sp_h5_big["has_fractional_values"] is True

        sp_h5_scoped = sdk.read_10x_h5_sparse(
            str(tmp_path), "h5_dropped_frac.h5", feature_type="Gene Expression"
        )
        assert sp_h5_scoped["has_fractional_values"] is False


def test_k20_k21_real_matrix_soft_flag_and_models_reader_reports(tmp_path: Path) -> None:
    def _write_real_int_fixtures(fdir: Path) -> list[str]:
        (fdir / "f.tsv").write_text(
            "ENSMUSG00000029752\tAsns\tGene Expression\nENSMUSG00000038508\tGdf15\tGene Expression\n",
            encoding="utf-8",
        )
        (fdir / "b.tsv").write_text("C1\nC2\n", encoding="utf-8")
        (fdir / "m1.mtx").write_text(
            "%%MatrixMarket matrix coordinate real general\n2 2 2\n1 1 10.0\n2 2 20.0\n", encoding="utf-8"
        )
        (fdir / "m2.mtx").write_text(
            "%%MatrixMarket matrix coordinate real general\n2 2 2\n1 1 12.0\n2 2 18.0\n", encoding="utf-8"
        )
        return ["f.tsv", "b.tsv", "m1.mtx", "m2.mtx"]

    parse_py = (
        "import pandas as pd\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        '    s = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        '    pb1 = sdk.read_10x_mtx_pseudobulk(input_dir, "m1.mtx", "f.tsv", "b.tsv")\n'
        '    pb2 = sdk.read_10x_mtx_pseudobulk(input_dir, "m2.mtx", "f.tsv", "b.tsv")\n'
        '    return s, pd.DataFrame({sid: (pb1 if i % 2 else pb2) for i, sid in enumerate(s["sample_id"], 1)})\n'
    )
    ddir = _make_synth_10x_dataset(tmp_path, "GSE_SYNTH_REAL_INT", _write_real_int_fixtures, parse_py)

    # K20: checker emits real_valued_10x_matrix soft flag on raw_counts with integer-valued real MTX.
    res, _ = check_dataset_dir(ddir, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert res.passed, res.hard_errors
    assert any("real_valued_10x_matrix" in f for f in res.soft_flags)

    # K21: run_models_from_tables passes record["reader_reports"] into check_dataset_tables.
    tables_dir = tmp_path / "tables"
    parse_dataset_to_tables(ddir, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    receipt = run_models_from_tables(
        ddir, tables_dir, tmp_path / "vec_out", hash_tables(tables_dir), repo_root=DEMO_ROOT
    )
    assert any("real_valued_10x_matrix" in f for f in receipt["soft_flags"])

    # Also verify run_models_from_tables rejects fractional reader_reports in tables_record.json.
    rec_path = tables_dir / TABLES_RECORD_NAME
    rec = json.loads(rec_path.read_text(encoding="utf-8"))
    rec["reader_reports"][0]["has_fractional_values"] = True
    rec_path.write_text(json.dumps(rec), encoding="utf-8")
    with pytest.raises(ValueError, match="fractional values"):
        run_models_from_tables(
            ddir, tables_dir, tmp_path / "vec_bad", hash_tables(tables_dir), repo_root=DEMO_ROOT
        )


def test_k31_k32_exclusions_row_cap_and_tables_record_validation(tmp_path: Path) -> None:
    # K31: both write_reader_exclusions_csv and _write_sanitized_csv enforce max_rows.
    rows = [{"source_file": "m.mtx", "format": "10x_mtx", "kind": "feature", "item_id": f"F{i}", "reason": "r"} for i in range(3)]
    with pytest.raises(ValueError, match="exceeding cap"):
        write_reader_exclusions_csv(tmp_path, "DS", rows, max_rows=2)
    raw_rows = [{"dataset_id": "DS", "source_file": "m.mtx", "format": "10x_mtx", "kind": "feature", "item_id": f"F{i}", "count": "1", "reason": "r"} for i in range(3)]
    with pytest.raises(ValueError, match="exceeding cap"):
        _write_sanitized_csv(
            tmp_path, READER_EXCLUSIONS_FILE, READER_EXCLUSIONS_COLUMNS, raw_rows, max_rows=2, max_bytes=1024 * 1024
        )

    # K32: load_dataset_tables rejects invalid reader_exclusions and reader_reports in tables_record.json.
    tables_dir = tmp_path / "tables"
    demo_ds = DEMO_ROOT / "datasets" / "GSE_DEMO_01"
    parse_dataset_to_tables(demo_ds, tables_dir, repo_root=DEMO_ROOT, execute_untrusted=True)
    hashes = hash_tables(tables_dir)
    rec_path = tables_dir / TABLES_RECORD_NAME
    orig = json.loads(rec_path.read_text(encoding="utf-8"))

    for bad_ex in ("not-a-list", ["not-a-dict"], [{} for _ in range(MAX_READER_EXCLUSIONS_ROWS + 1)]):
        bad = dict(orig)
        bad["reader_exclusions"] = bad_ex
        rec_path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(ValueError, match="reader_exclusions"):
            load_dataset_tables(tables_dir, demo_ds, hashes)

    bad_rep = dict(orig)
    bad_rep["reader_reports"] = "not-a-list"
    rec_path.write_text(json.dumps(bad_rep), encoding="utf-8")
    with pytest.raises(ValueError, match="reader_reports"):
        load_dataset_tables(tables_dir, demo_ds, hashes)


def test_f1_features_column_cap_and_f5_tiny_limit_mtx(tmp_path: Path) -> None:
    # F1: features file with excessive tab-separated columns fails loudly before storing tokens.
    (tmp_path / "b.tsv").write_text("C1\n", encoding="utf-8")
    (tmp_path / "m.mtx").write_text("%%MatrixMarket matrix coordinate integer general\n1 1 1\n1 1 5\n", encoding="utf-8")
    many_cols = "\t".join(["FAKE_G1", "N1", "Gene Expression"] + ["x"] * 80)
    (tmp_path / "many_cols.tsv").write_text(many_cols + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Too many tab-separated columns"):
        sdk.read_10x_mtx_pseudobulk(str(tmp_path), "m.mtx", "many_cols.tsv", "b.tsv")

    # Valid multi-column features.tsv within cap works cleanly.
    (tmp_path / "five_cols.tsv").write_text("FAKE_G1\tN1\tGene Expression\textra1\textra2\n", encoding="utf-8")
    pb_five = sdk.read_10x_mtx_pseudobulk(str(tmp_path), "m.mtx", "five_cols.tsv", "b.tsv")
    assert pb_five.to_dict() == {"FAKE_G1": 5}

    # F5 / N1: valid 300k-entry MTX succeeds under max_memory_mb=2.0.
    n_rows, n_cols, nnz = 300, 1000, 300_000
    body = "".join(f"{(k % n_rows) + 1} {(k // n_rows) + 1} 1\n" for k in range(nnz))
    (tmp_path / "n1.mtx.gz").write_bytes(
        gzip.compress(f"%%MatrixMarket matrix coordinate integer general\n{n_rows} {n_cols} {nnz}\n{body}".encode())
    )
    (tmp_path / "n1_f.tsv.gz").write_bytes(
        gzip.compress("".join(f"FAKE_G{i}\tN{i}\tGene Expression\n" for i in range(n_rows)).encode())
    )
    (tmp_path / "n1_b.tsv.gz").write_bytes(gzip.compress("".join(f"C{i}\n" for i in range(n_cols)).encode()))
    s_n1 = sdk.read_10x_mtx_pseudobulk(str(tmp_path), "n1.mtx.gz", "n1_f.tsv.gz", "n1_b.tsv.gz", max_memory_mb=2.0)
    assert int(s_n1.sum()) == nnz


def _make_ipc_tamper_adapter_source(payload_body: str) -> str:
    return (
        "import inspect, json, os\n"
        "from pathlib import Path\n"
        "import pyarrow as pa\n"
        "import pyarrow.parquet as pq\n"
        "from a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        "    s = sdk.read_tsv(input_dir, 'sample_sheet.tsv')\n"
        "    m = sdk.read_tsv(input_dir, 'raw_counts.tsv').set_index('gene_symbol')\n"
        "    for fr in inspect.stack():\n"
        "        ipc_dir = fr.frame.f_locals.get('ipc_dir')\n"
        "        if ipc_dir is not None:\n"
        "            ipc = Path(ipc_dir)\n"
        "            pq.write_table(pa.Table.from_pandas(s, preserve_index=False), ipc / 'samples.parquet')\n"
        "            pq.write_table(pa.Table.from_pandas(m.reset_index(), preserve_index=False), ipc / 'matrix.parquet')\n"
        f"{payload_body}\n"
        "            raise SystemExit(0)\n"
        "    return s, m\n"
    )


def test_reader_reports_ipc_schema_validation_and_stale_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(DEMO_ROOT, repo)
    ds = repo / "datasets" / "GSE_DEMO_01"
    Registry.load(repo)
    monkeypatch.setattr("a4b.checker.lint_adapter_ast", lambda _s: [])
    monkeypatch.setattr("a4b.checker._undeclared_reads", lambda *a, **kw: [])

    base_rep = {
        "source_file": "m.mtx",
        "format": "10x_mtx",
        "has_fractional_values": False,
        "n_features_total": 10,
        "n_features_kept": 10,
        "n_features_dropped": 0,
        "n_cells_total": 5,
        "n_cells_kept": 5,
        "n_cells_dropped": 0,
        "n_requested_unmatched": 0,
    }
    bad_schema_objects = [
        "not-a-list",
        ["not-a-dict"],
        [{"source_file": "m.mtx", "format": "10x_mtx"}],
        [{**base_rep, "source_file": 123}],
        [{**base_rep, "has_fractional_values": "no"}],
        [{**base_rep, "n_features_total": True}],
        [{**base_rep, "n_cells_dropped": -1}],
        [{**base_rep, "n_features_total": "10"}],
        [{**base_rep, "n_features_total": float("nan")}],
        [{**base_rep, "n_cells_dropped": float("inf")}],
        [{**base_rep, "exclusions": "not_a_list"}],
        [{**base_rep, "exclusions": ["not_a_dict"]}],
        [{**base_rep, "exclusions": None}],
        [{**base_rep, "exclusions": [{"kind": "feature", "id": 123, "reason": "r"}]}],
        [{**base_rep, "exclusions": [{"kind": "feature", "id": "F", "reason": "r"}] * (MAX_READER_EXCLUSIONS_ROWS + 1)}],
    ]
    for bad_obj in bad_schema_objects:
        with pytest.raises(ValueError):
            _validate_reader_reports(bad_obj)

    bad_payloads = [
        json.dumps([{**base_rep}]).replace("10,", "NaN,", 1),
        json.dumps([{**base_rep}]).replace("10,", "Infinity,", 1),
        json.dumps([{**base_rep}]).replace("10,", "-Infinity,", 1),
        json.dumps([{**base_rep, "n_features_total": True}]),
        json.dumps([{**base_rep, "exclusions": "not_a_list"}]),
        json.dumps([{**base_rep, "exclusions": [{"kind": "feature", "id": "F", "reason": "r"}] * (MAX_READER_EXCLUSIONS_ROWS + 1)}]),
    ]
    for idx, raw_json in enumerate(bad_payloads):
        (ds / "parse.py").write_text(
            _make_ipc_tamper_adapter_source(
                f"            (ipc / 'reader_reports.json').write_text({raw_json!r}, encoding='utf-8')\n"
                "            (ipc / 'meta.json').write_text(json.dumps({\n"
                "                'ok': True,\n"
                "                'samples': {'preserve_index': False},\n"
                "                'matrix': {'preserve_index': True, 'index_col': 'gene_symbol', 'index_name': None},\n"
                "                'reader_reports_file': 'reader_reports.json',\n"
                "            }), encoding='utf-8')"
            ),
            encoding="utf-8",
        )
        out_dir = tmp_path / f"chk_out_{idx}"
        out_dir.mkdir()
        stale_chk = out_dir / READER_EXCLUSIONS_FILE
        stale_chk.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x,feature,OLD,1,r\n", encoding="utf-8")

        res, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, out_dir=out_dir)
        assert not res.passed
        assert not stale_chk.exists()

        tbl_dir = tmp_path / f"tbl_out_{idx}"
        tbl_dir.mkdir()
        stale_tbl = tbl_dir / READER_EXCLUSIONS_FILE
        stale_tbl.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x,feature,OLD,1,r\n", encoding="utf-8")
        with pytest.raises(AdapterExecutionError) as exc_info:
            parse_dataset_to_tables(ds, tbl_dir, repo_root=repo, execute_untrusted=True)
        assert exc_info.value.kind == "invalid_output"
        assert not stale_tbl.exists()
        assert not (tbl_dir / SAMPLES_TABLE_NAME).exists()
        assert not (tbl_dir / MATRIX_TABLE_NAME).exists()

    # load_dataset_tables also rejects non-finite constants and malformed reader_reports/reader_exclusions in tables_record.json.
    clean_repo = tmp_path / "clean_repo"
    shutil.copytree(DEMO_ROOT, clean_repo)
    clean_ds = clean_repo / "datasets" / "GSE_DEMO_01"
    valid_tbl = tmp_path / "valid_tbl"
    parse_dataset_to_tables(clean_ds, valid_tbl, repo_root=clean_repo, execute_untrusted=True)
    hashes = hash_tables(valid_tbl)
    rec_path = valid_tbl / TABLES_RECORD_NAME
    orig = json.loads(rec_path.read_text(encoding="utf-8"))

    bad_rec_nan = dict(orig)
    bad_rec_nan["reader_reports"] = [{**base_rep}]
    rec_path.write_text(json.dumps(bad_rec_nan).replace("10,", "NaN,", 1), encoding="utf-8")
    with pytest.raises(ValueError, match="Malformed"):
        load_dataset_tables(valid_tbl, clean_ds, hashes)

    bad_rec_ex = dict(orig)
    bad_rec_ex["reader_exclusions"] = [{"source_file": "m.mtx", "format": "10x_mtx", "kind": "feature", "item_id": "G1", "count": True, "reason": "r"}]
    rec_path.write_text(json.dumps(bad_rec_ex), encoding="utf-8")
    with pytest.raises(ValueError, match="reader_exclusions"):
        load_dataset_tables(valid_tbl, clean_ds, hashes)


def test_reader_exclusions_receipt_info_parity_across_entry_points(tmp_path: Path) -> None:
    reg = Registry.load(DEMO_ROOT)
    mouse_genes = sorted(
        tid for tid, term in reg.terms.items() if term.get("type") == "gene" and term.get("taxon") == "NCBITaxon:10090"
    )[:30]
    features = [(gid, f"SYM_{i}", "Gene Expression") for i, gid in enumerate(mouse_genes)]
    features.append(("FAKE_AB_PARITY", "PROT_PARITY", "Antibody Capture"))

    dense = np.full((len(features), 3), 12, dtype=np.int64)
    barcodes = ["BC_1", "BC_2", "BC_DROP"]

    def _write_fixtures(fdir: Path) -> list[str]:
        mtx, feat, bc = _write_10x_mtx(fdir, dense, features, barcodes, prefix="p_", gzipped=True)
        return [mtx, feat, bc]

    # Case 1: feature + requested_barcode + cells (n_cells_dropped > 0)
    parse_mixed = (
        "import pandas as pd\nfrom a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        '    s = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        '    pb = sdk.read_10x_mtx_pseudobulk(input_dir, "p_matrix.mtx.gz", "p_features.tsv.gz", "p_barcodes.tsv.gz", '
        'cell_barcodes=["BC_1", "BC_2", "MISSING_BC"], allow_missing_barcodes=True)\n'
        '    return s, pd.DataFrame({sid: pb for sid in s["sample_id"]})\n'
    )
    ddir_mixed = _make_synth_10x_dataset(tmp_path / "mixed", "GSE_PARITY_MIX", _write_fixtures, parse_mixed)

    chk_out = tmp_path / "chk_mixed"
    res_mixed, _ = check_dataset_dir(ddir_mixed, repo_root=DEMO_ROOT, execute_untrusted=True, out_dir=chk_out)
    assert res_mixed.passed, res_mixed.hard_errors
    tbl_out = tmp_path / "tbl_mixed"
    rec_mixed = parse_dataset_to_tables(ddir_mixed, tbl_out, repo_root=DEMO_ROOT, execute_untrusted=True)
    run_out = tmp_path / "run_mixed"
    receipt_mixed = run_dataset_models(ddir_mixed, out_dir=run_out, repo_root=DEMO_ROOT, execute_untrusted=True)

    assert res_mixed.info["n_reader_exclusions"] == 3
    assert rec_mixed["n_reader_exclusions"] == 3
    assert receipt_mixed["info"]["n_reader_exclusions"] == 3
    assert receipt_mixed["info"]["reader_exclusions"] == res_mixed.info["reader_exclusions"]
    assert receipt_mixed["info"]["exclusions_file"] == READER_EXCLUSIONS_FILE
    assert (chk_out / READER_EXCLUSIONS_FILE).read_text(encoding="utf-8") == (run_out / READER_EXCLUSIONS_FILE).read_text(encoding="utf-8")

    # Case 2: feature-only exclusion (n_cells_dropped == 0)
    parse_feat_only = (
        "import pandas as pd\nfrom a4b import sdk\n"
        "def load_dataset(input_dir):\n"
        '    s = sdk.read_tsv(input_dir, "sample_sheet.tsv")\n'
        '    pb = sdk.read_10x_mtx_pseudobulk(input_dir, "p_matrix.mtx.gz", "p_features.tsv.gz", "p_barcodes.tsv.gz")\n'
        '    return s, pd.DataFrame({sid: pb for sid in s["sample_id"]})\n'
    )
    ddir_feat = _make_synth_10x_dataset(tmp_path / "feat", "GSE_PARITY_FEAT", _write_fixtures, parse_feat_only)
    run_feat = tmp_path / "run_feat"
    receipt_feat = run_dataset_models(ddir_feat, out_dir=run_feat, repo_root=DEMO_ROOT, execute_untrusted=True)
    assert receipt_feat["info"]["n_reader_exclusions"] == 1
    assert len(receipt_feat["info"]["reader_exclusions"]) == 1
    assert receipt_feat["info"]["reader_exclusions"][0]["kind"] == "feature"
    assert receipt_feat["info"]["exclusions_file"] == READER_EXCLUSIONS_FILE


def test_check_dataset_dir_early_failures_clean_stale_exclusions_csv(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    shutil.copytree(DEMO_ROOT, repo)
    ds = repo / "datasets" / "GSE_DEMO_01"
    out_dir = tmp_path / "chk_out"
    out_dir.mkdir()
    stale = out_dir / READER_EXCLUSIONS_FILE
    orig_parse = (ds / "parse.py").read_text(encoding="utf-8")
    orig_manifest = (ds / "manifest.yaml").read_text(encoding="utf-8")

    # 1. AST lint error with execute_untrusted=True cleans stale exclusions.csv
    stale.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x,feature,OLD,1,r\n", encoding="utf-8")
    (ds / "parse.py").write_text("import os\ndef load_dataset(input_dir):\n    return None\n", encoding="utf-8")
    res_ast, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, out_dir=out_dir)
    assert not res_ast.passed
    assert not stale.exists()

    # 2. Undeclared read error with execute_untrusted=True cleans stale exclusions.csv
    stale.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x,feature,OLD,1,r\n", encoding="utf-8")
    (ds / "parse.py").write_text(
        "from a4b import sdk\ndef load_dataset(input_dir):\n    return sdk.read_tsv(input_dir, 'undeclared.tsv'), None\n",
        encoding="utf-8",
    )
    res_undec, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, out_dir=out_dir)
    assert not res_undec.passed
    assert not stale.exists()

    # 3. Layer 0 manifest schema error with execute_untrusted=True cleans stale exclusions.csv
    (ds / "parse.py").write_text(orig_parse, encoding="utf-8")
    stale.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x,feature,OLD,1,r\n", encoding="utf-8")
    (ds / "manifest.yaml").write_text("schema_version: '0.1'\n", encoding="utf-8")
    res_l0, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=True, out_dir=out_dir)
    assert not res_l0.passed
    assert not stale.exists()

    # 4. static_only (execute_untrusted=False) preserves existing exclusions.csv
    (ds / "manifest.yaml").write_text(orig_manifest, encoding="utf-8")
    stale.write_text("dataset_id,source_file,format,kind,item_id,count,reason\nX,a,10x,feature,OLD,1,r\n", encoding="utf-8")
    res_static, _ = check_dataset_dir(ds, repo_root=repo, execute_untrusted=False, out_dir=out_dir)
    assert res_static.passed
    assert stale.exists()
