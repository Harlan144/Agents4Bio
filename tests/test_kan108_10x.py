"""KAN-108: bounded-memory 10x MTX/H5 readers, manifest pinning, m0_author handling, and GSE229549 checks."""

from __future__ import annotations

import builtins
import gzip
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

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
    MATRIX_INDEX_COLUMN,
    _execute_adapter,
    _undeclared_reads,
    check_dataset_dir,
    check_dataset_tables,
    hash_tables,
    load_dataset_docs,
    parse_dataset_to_tables,
)
from a4b.compiler import render_question_view
from a4b.models import run_models_from_tables
from a4b.registry import Registry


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

    # _execute_adapter wraps execution in _adapter_execution_guard
    monkeypatch.setenv("A4B_MAX_MEMORY_MB", "40")
    rss_vals[0] = 200.0
    peak_vals[0] = 200.0
    adapter_grow = tmp_path / "grow_parse.py"
    adapter_grow.write_text(
        "import pandas as pd\n"
        "def load_dataset(input_dir):\n"
        "    s = pd.DataFrame({'sample_id': ['FAKE_S1'], 'replicate_unit_id': ['FAKE_S1']})\n"
        "    m = pd.DataFrame({'FAKE_S1': [1]}, index=['FAKE_G1'])\n"
        "    return s, m\n",
        encoding="utf-8",
    )
    orig_df = pd.DataFrame

    def _df_grow(*args, **kwargs):
        rss_vals[0] = 270.0
        return orig_df(*args, **kwargs)

    monkeypatch.setattr(pd, "DataFrame", _df_grow)
    with pytest.raises(MemoryError, match="Adapter memory delta"):
        _execute_adapter(adapter_grow, tmp_path)
    monkeypatch.setattr(pd, "DataFrame", orig_df)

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
