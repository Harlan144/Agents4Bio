"""Internal bounded-memory 10x Genomics MTX/H5 readers using pure stdlib, numpy, pandas, and scipy.sparse.

Public entry points are re-exported from `a4b.sdk`; contributor adapters must never import `a4b._tenx` directly.

Memory scaling note (pseudobulk vs dense cell matrices):
    A 10x library with 32,000 features x 60,000 cells holds ~15.4 GiB as a dense float64 pandas DataFrame
    (or ~7.7 GiB as float32), which exceeds typical container and HPC worker memory budgets even for a single
    library. By contrast:
    - `read_10x_*_pseudobulk` streams MatrixMarket or HDF5 chunks directly into a 1D feature accumulator (~0.25 MiB)
      without ever materializing the per-cell matrix or densifying cell slices.
    - `read_10x_*_sparse` returns a canonical `scipy.sparse.csc_matrix` (`sum_duplicates()` + `sort_indices()`)
      for bounded-memory sparse inspection or custom replicate aggregation (per-cell `m0` modelling is not built
      into the dataset model pipeline).
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import gc
import gzip
import math
import os
import pathlib
import re
import resource
import sys
from typing import Any, Iterable

import numpy as np
import pandas as pd
import scipy.sparse as sp

# Default memory ceilings (MiB), captured once into closure cells at module import; runtime mutation of these
# module attributes has no effect. Controlled externally via A4B_MAX_MEMORY_MB.
HARD_MAX_MEMORY_MB: float = 2048.0
DEFAULT_MAX_MEMORY_MB: float = 1536.0
_MIB: float = float(1024 * 1024)
_INT64_MAX: int = (1 << 63) - 1

# Strict ASCII MatrixMarket patterns (rejects underscores like '1_0', leading '+', non-ASCII digits, negatives, NaN/Inf).
_MTX_DIM_INT_RE = re.compile(rb"^[0-9]+$")
_BIG_INT_TOKEN_RE = re.compile(rb"(?:^|[ \t])[0-9]{8,}(?:[ \t\r\n]|$)")
_MTX_INT_BLOCK_RE = re.compile(
    rb"^(?:[ \t]*(?:[1-9][0-9]*[ \t]+[1-9][0-9]*[ \t]+[0-9]+[ \t]*\r?\n|\r?\n))*$"
)
_MTX_REAL_BLOCK_RE = re.compile(
    rb"^(?:[ \t]*(?:[1-9][0-9]*[ \t]+[1-9][0-9]*[ \t]+(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[ \t]*\r?\n|\r?\n))*$"
)
_MTX_INT_LINE_RE = re.compile(rb"^[ \t]*([1-9][0-9]*)[ \t]+([1-9][0-9]*)[ \t]+([0-9]+)[ \t]*$")
_MTX_REAL_LINE_RE = re.compile(
    rb"^[ \t]*([1-9][0-9]*)[ \t]+([1-9][0-9]*)[ \t]+((?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)[ \t]*$"
)

_BASELINE_RSS_MB: float | None = None


def _build_harness_guard():
    hard_cap = float(HARD_MAX_MEMORY_MB)
    soft_cap = float(DEFAULT_MAX_MEMORY_MB)
    state: list[float | None] = [None]
    limit_var: contextvars.ContextVar[float | None] = contextvars.ContextVar("a4b_sandbox_limit_mb", default=None)
    base_var: contextvars.ContextVar[float | None] = contextvars.ContextVar("a4b_sandbox_base_rss_mb", default=None)
    reports_var: contextvars.ContextVar[list[dict[str, Any]] | None] = contextvars.ContextVar(
        "a4b_sandbox_reader_reports", default=None
    )

    class _SandboxToken:
        __slots__ = ("prev_state", "reports_tok", "limit_tok", "base_tok")

        def __init__(self, prev_state, reports_tok, limit_tok, base_tok) -> None:
            self.prev_state = prev_state
            self.reports_tok = reports_tok
            self.limit_tok = limit_tok
            self.base_tok = base_tok

    def default_hard() -> float:
        return hard_cap

    def default_soft() -> float:
        return soft_cap

    def frozen_hard() -> float | None:
        return state[0]

    def ctx_frozen_hard() -> float | None:
        return limit_var.get()

    def set_ctx_base(val: float | None) -> None:
        base_var.set(val)

    def get_ctx_base() -> float | None:
        return base_var.get()

    def record_reader_report(report: dict[str, Any]) -> None:
        bucket = reports_var.get()
        if bucket is not None:
            bucket.append(copy.deepcopy(report))

    def get_reader_reports() -> list[dict[str, Any]]:
        bucket = reports_var.get()
        return [copy.deepcopy(item) for item in bucket] if bucket is not None else []

    def enter_sandbox(limit_mb: float | None):
        prev = state[0]
        state[0] = limit_mb
        return _SandboxToken(prev, reports_var.set([]), limit_var.set(limit_mb), base_var.set(None))

    def exit_sandbox(tok) -> None:
        if isinstance(tok, _SandboxToken):
            state[0] = tok.prev_state
            limit_var.reset(tok.limit_tok)
            base_var.reset(tok.base_tok)
            reports_var.reset(tok.reports_tok)

    return (
        default_hard,
        default_soft,
        frozen_hard,
        ctx_frozen_hard,
        set_ctx_base,
        get_ctx_base,
        record_reader_report,
        get_reader_reports,
        enter_sandbox,
        exit_sandbox,
    )


(
    _default_hard_mb,
    _default_soft_mb,
    _frozen_hard_mb,
    _ctx_frozen_hard_mb,
    _set_ctx_sandbox_base_mb,
    _get_ctx_sandbox_base_mb,
    _record_reader_report,
    _get_recorded_reader_reports,
    _enter_sandbox_limit,
    _exit_sandbox_limit,
) = _build_harness_guard()
del _build_harness_guard


def _current_rss_mb() -> float:
    """Return current process resident memory in MiB (VmRSS on Linux, ru_maxrss fallback elsewhere)."""
    status_path = pathlib.Path("/proc/self/status")
    if status_path.exists():
        for line in status_path.read_text(encoding="ascii", errors="ignore").splitlines():
            if line.startswith("VmRSS:"):
                parts = line.split()
                if len(parts) >= 2:
                    return float(int(parts[1])) / 1024.0
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return float(usage) / _MIB
    return float(usage) / 1024.0


_IMPORT_RSS_MB: float = _current_rss_mb()
_ENV_LIMIT_AT_IMPORT: bool = bool(os.environ.get("A4B_MAX_MEMORY_MB", "").strip())


def _peak_rss_mb() -> float:
    """Return process high-water mark RSS in MiB."""
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    if sys.platform == "darwin":
        return float(usage) / _MIB
    return float(usage) / 1024.0


def _ensure_baseline_rss() -> None:
    """Record process baseline RSS on first 10x reader use (budget check for honest adapters)."""
    global _BASELINE_RSS_MB
    pre_import_delta_mb = (
        max(0.0, _current_rss_mb() - _IMPORT_RSS_MB)
        if (_ENV_LIMIT_AT_IMPORT or _frozen_hard_mb() is not None or _ctx_frozen_hard_mb() is not None)
        else 0.0
    )
    if _BASELINE_RSS_MB is None:
        _BASELINE_RSS_MB = _current_rss_mb()
        if _BASELINE_RSS_MB is not None:
            _BASELINE_RSS_MB = max(0.0, _BASELINE_RSS_MB - pre_import_delta_mb)
            _set_ctx_sandbox_base_mb(_BASELINE_RSS_MB)


def get_hard_max_memory_mb() -> float:
    """Return the active harness-enforced memory ceiling in MiB (respecting A4B_MAX_MEMORY_MB if set)."""
    raw = os.environ.get("A4B_MAX_MEMORY_MB")
    if raw is None or not raw.strip():
        val = _default_hard_mb()
    else:
        try:
            val = float(raw)
        except ValueError as exc:
            raise ValueError(f"Invalid A4B_MAX_MEMORY_MB environment variable: {raw!r}") from exc
        if not math.isfinite(val) or val <= 0.0:
            raise ValueError(f"A4B_MAX_MEMORY_MB must be positive and finite, got {raw!r}")
    frozen = _frozen_hard_mb()
    ctx_frozen = _ctx_frozen_hard_mb()
    if ctx_frozen is not None:
        frozen = ctx_frozen if frozen is None else min(frozen, ctx_frozen)
    if frozen is not None and val > frozen:
        return frozen
    return val


def _bind_hard_limit_getter(fn):
    def _effective_hard_limit() -> float:
        return min(get_hard_max_memory_mb(), fn())

    return _effective_hard_limit


_effective_hard_max_memory_mb = _bind_hard_limit_getter(get_hard_max_memory_mb)
del _bind_hard_limit_getter


@contextlib.contextmanager
def _adapter_execution_guard():
    """In-process memory budget check around adapter execution (OS isolation lives in the container)."""
    global _IMPORT_RSS_MB, _BASELINE_RSS_MB
    frozen = _effective_hard_max_memory_mb()
    entry_rss = _current_rss_mb()
    entry_peak = _peak_rss_mb()
    prev_import_rss = _IMPORT_RSS_MB
    prev_baseline_rss = _BASELINE_RSS_MB
    _IMPORT_RSS_MB = entry_rss
    _BASELINE_RSS_MB = None
    prev_frozen = _enter_sandbox_limit(frozen)
    try:
        yield
        ctx_base = _get_ctx_sandbox_base_mb()
        base_rss = ctx_base if ctx_base is not None else entry_rss
        peak_now = _peak_rss_mb()
        cur_rss = max(_current_rss_mb(), peak_now) if peak_now > entry_peak else _current_rss_mb()
        if cur_rss - base_rss > frozen:
            raise MemoryError(
                f"Adapter memory delta ({cur_rss - base_rss:.2f} MB) exceeds harness limit ({frozen:.2f} MB)"
            )
    finally:
        _exit_sandbox_limit(prev_frozen)
        _IMPORT_RSS_MB = prev_import_rss
        _BASELINE_RSS_MB = prev_baseline_rss


def _resolve_memory_limit_mb(max_memory_mb: float | None) -> float:
    hard_limit = _effective_hard_max_memory_mb()
    if max_memory_mb is None:
        return min(_default_soft_mb(), hard_limit)
    if isinstance(max_memory_mb, bool) or not isinstance(max_memory_mb, (int, float)):
        raise ValueError(f"max_memory_mb must be a positive number, got {max_memory_mb!r}")
    val = float(max_memory_mb)
    if not math.isfinite(val) or val <= 0.0:
        raise ValueError(f"max_memory_mb must be positive and finite, got {max_memory_mb!r}")
    if val > hard_limit:
        raise ValueError(
            f"Requested max_memory_mb ({val:.2f} MB) exceeds the harness limit ({hard_limit:.2f} MB); "
            "adapters may lower max_memory_mb, never raise it above the harness ceiling"
        )
    return val


def _validate_chunk_size(chunk_size: int) -> int:
    if isinstance(chunk_size, bool) or not isinstance(chunk_size, int) or chunk_size <= 0:
        raise ValueError(f"chunk_size must be a positive integer, got {chunk_size!r}")
    return chunk_size


def _safe_resolve(base_dir: str | pathlib.Path, filename: str) -> pathlib.Path:
    if not isinstance(filename, str) or "://" in filename or filename.startswith("/"):
        raise PermissionError(f"Only relative filenames inside input_dir are permitted: {filename!r}")
    base = pathlib.Path(base_dir).resolve()
    target = (base / filename).resolve()
    if base not in target.parents and target != base:
        raise PermissionError(f"Path traversal outside input directory blocked: {filename}")
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Input file not found: {filename}")
    return target


def estimate_10x_memory_mb(n_features: int, n_cells: int, nnz: int, dtype_bytes: int = 8) -> dict[str, float]:
    """Estimate working memory (MiB) for streaming pseudobulk, per-cell sparse CSC, and dense 10x matrices."""
    for name, val in (("n_features", n_features), ("n_cells", n_cells), ("nnz", nnz)):
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise ValueError(f"{name} must be a non-negative integer, got {val!r}")
    if isinstance(dtype_bytes, bool) or not isinstance(dtype_bytes, int) or dtype_bytes <= 0:
        raise ValueError(f"dtype_bytes must be a positive integer, got {dtype_bytes!r}")

    pseudobulk_bytes = n_features * (max(dtype_bytes, 8) + 128) + n_cells * 180
    sparse_bytes = nnz * (dtype_bytes + 32) + (n_cells + 1) * 180 + n_features * 128
    dense_bytes = n_features * n_cells * dtype_bytes
    return {
        "pseudobulk_mb": pseudobulk_bytes / _MIB,
        "sparse_mb": sparse_bytes / _MIB,
        "dense_mb": dense_bytes / _MIB,
    }


def _check_memory_budget(
    needed_mb: float,
    limit_mb: float,
    *,
    label: str,
    n_features: int,
    n_cells: int,
    nnz: int,
) -> None:
    if needed_mb > limit_mb:
        raise MemoryError(
            f"Estimated {label} working memory ({needed_mb:.2f} MB) exceeds "
            f"max_memory_mb ({limit_mb:.2f} MB) for {n_features} features x {n_cells} cells ({nnz} nnz)"
        )
    hard_limit = _effective_hard_max_memory_mb()
    if _BASELINE_RSS_MB is not None:
        live_delta_mb = max(0.0, _current_rss_mb() - _BASELINE_RSS_MB)
        if live_delta_mb + needed_mb > hard_limit:
            raise MemoryError(
                f"Cumulative working memory ({live_delta_mb:.2f} MB live + {needed_mb:.2f} MB needed = "
                f"{live_delta_mb + needed_mb:.2f} MB) exceeds harness limit ({hard_limit:.2f} MB) "
                f"for {n_features} features x {n_cells} cells ({nnz} nnz)"
            )


def _check_raw_file_budget(paths: list[tuple[str, pathlib.Path]], limit_mb: float) -> None:
    """Conservatively reject oversized input files on disk before decompressing or reading into RAM."""
    total_bytes = sum(p.stat().st_size for _, p in paths)
    total_mb = total_bytes / _MIB
    if total_mb > limit_mb:
        names = ", ".join(name for name, _ in paths)
        raise MemoryError(
            f"Raw input file size ({total_mb:.2f} MB across {names}) exceeds max_memory_mb ({limit_mb:.2f} MB)"
        )


_DEFAULT_MAX_TEXT_LINE_BYTES: int = 1024 * 1024


def _max_text_line_bytes(limit_mb: float) -> int:
    return min(_DEFAULT_MAX_TEXT_LINE_BYTES, max(8192, int((limit_mb * _MIB) // 8)))


def _readline_bounded(fh, max_line_bytes: int, filename: str) -> bytes:
    raw = fh.readline(max_line_bytes + 1)
    if len(raw) > max_line_bytes:
        raise MemoryError(f"Line in {filename} exceeds bounded line length ({max_line_bytes} bytes)")
    return raw


def _iter_bounded_lines(
    fh,
    filename: str,
    max_line_bytes: int,
    max_total_bytes: int,
    byte_counter: list[int],
):
    while True:
        raw = _readline_bounded(fh, max_line_bytes, filename)
        if not raw:
            break
        byte_counter[0] += len(raw)
        if byte_counter[0] > max_total_bytes:
            raise MemoryError(
                f"Decompressed text size ({byte_counter[0] / _MIB:.2f} MB while reading {filename}) "
                f"exceeds max_memory_mb ({max_total_bytes / _MIB:.2f} MB)"
            )
        yield raw


def _check_post_load_rss(limit_mb: float, context: str, pre_peak_mb: float | None = None) -> None:
    """Check actual process RSS delta after loading so multi-call adapters cannot silently blow past the harness limit."""
    if _BASELINE_RSS_MB is None:
        return
    hard_limit = _effective_hard_max_memory_mb()
    cur_rss = _current_rss_mb()
    if pre_peak_mb is not None:
        peak_now = _peak_rss_mb()
        if peak_now > pre_peak_mb:
            cur_rss = max(cur_rss, peak_now)
    live_delta_mb = max(0.0, cur_rss - _BASELINE_RSS_MB)
    if live_delta_mb > hard_limit:
        raise MemoryError(
            f"Process live RSS delta ({live_delta_mb:.2f} MB) after {context} exceeds harness limit ({hard_limit:.2f} MB)"
        )


def _is_gzip_file(path: pathlib.Path) -> bool:
    with path.open("rb") as probe:
        magic = probe.read(2)
    return path.suffix.lower() == ".gz" or magic == b"\x1f\x8b"


def _open_binary_maybe_gzip(path: pathlib.Path):
    if _is_gzip_file(path):
        return gzip.open(path, "rb")
    return path.open("rb")


def _decode_h5_strings(values: np.ndarray, label: str) -> list[str]:
    out: list[str] = []
    for raw in values:
        if isinstance(raw, (bytes, np.bytes_)):
            out.append(raw.decode("utf-8", errors="strict"))
        elif isinstance(raw, str):
            out.append(raw)
        else:
            raise ValueError(f"Expected string/bytes entries in {label}, got {type(raw).__name__}")
    return out


def _read_h5_strings_bounded(
    ds,
    label: str,
    filename: str,
    *,
    chunk_size: int,
    limit_mb: float,
    pre_peak_mb: float,
) -> list[str]:
    total = int(ds.shape[0])
    step = max(1, min(chunk_size, 100_000))
    max_bytes = int(limit_mb * _MIB)
    decoded_bytes = 0
    out: list[str] = []
    for start in range(0, total, step):
        end = min(start + step, total)
        part = _decode_h5_strings(ds[start:end], label)
        for s in part:
            decoded_bytes += len(s.encode("utf-8")) + 64
        if decoded_bytes > max_bytes:
            raise MemoryError(
                f"HDF5 string dataset {label} ({decoded_bytes / _MIB:.2f} MB) exceeds max_memory_mb ({limit_mb:.2f} MB)"
            )
        out.extend(part)
        _check_post_load_rss(limit_mb, f"reading {label} of {filename}", pre_peak_mb=pre_peak_mb)
    return out


def _check_unique_nonempty(values: list[str], kind: str, filename: str) -> None:
    seen: set[str] = set()
    dups: list[str] = []
    for i, val in enumerate(values):
        if not val:
            raise ValueError(f"Empty {kind} entry at position {i} in {filename}")
        if val in seen:
            dups.append(val)
        else:
            seen.add(val)
    if dups:
        sample = sorted(set(dups))[:5]
        raise ValueError(f"Duplicate {kind} in {filename} ({len(dups)} duplicates, e.g. {sample})")


def _filter_barcodes(
    barcodes: list[str],
    filename: str,
    cell_barcodes: Iterable[str] | None,
    *,
    allow_missing_barcodes: bool,
) -> tuple[np.ndarray, list[str], list[str]]:
    if not barcodes:
        raise ValueError(f"Barcodes file {filename} is empty")
    _check_unique_nonempty(barcodes, "barcodes", filename)
    if cell_barcodes is None:
        return np.ones(len(barcodes), dtype=bool), barcodes, []
    if isinstance(cell_barcodes, (str, bytes)):
        raise TypeError("cell_barcodes must be an iterable of barcode strings, not a single string")
    req_list = list(cell_barcodes)
    if not req_list:
        raise ValueError("cell_barcodes cannot be empty")
    if not all(isinstance(b, str) for b in req_list):
        raise TypeError("All entries in cell_barcodes must be strings")
    requested = set(req_list)
    barcode_set = set(barcodes)
    unmatched = sorted(requested - barcode_set)
    keep_mask = np.array([b in requested for b in barcodes], dtype=bool)
    kept = [b for b, keep in zip(barcodes, keep_mask) if keep]
    if not kept:
        raise ValueError(f"cell_barcodes matched 0 of {len(barcodes)} barcodes in {filename}")
    if unmatched and not allow_missing_barcodes:
        raise ValueError(
            f"cell_barcodes contained {len(unmatched)} unmatched barcode(s) not found in {filename} "
            f"(e.g. {unmatched[:5]}); pass allow_missing_barcodes=True to allow partial matching"
        )
    return keep_mask, kept, unmatched


_MAX_FEATURE_COLS = 64


def _read_10x_features(
    path: pathlib.Path,
    filename: str,
    *,
    feature_type: str | None,
    feature_col: int,
    expected_rows: int,
    matrix_file: str,
    max_line_bytes: int,
    max_total_bytes: int,
    byte_counter: list[int],
) -> tuple[np.ndarray, list[str], list[dict[str, str]], dict[str, int], int]:
    if isinstance(feature_col, bool) or not isinstance(feature_col, int) or feature_col < 0:
        raise ValueError(f"feature_col must be a non-negative integer, got {feature_col!r}")
    if feature_col >= _MAX_FEATURE_COLS:
        raise ValueError(f"feature_col={feature_col} exceeds maximum supported column index ({_MAX_FEATURE_COLS - 1})")
    feature_ids: list[str] = []
    feature_types: list[str] | None = None
    ncols: int | None = None
    with _open_binary_maybe_gzip(path) as fh:
        for lineno, raw in enumerate(
            _iter_bounded_lines(fh, filename, max_line_bytes, max_total_bytes, byte_counter),
            start=1,
        ):
            if lineno > expected_rows:
                raise ValueError(
                    f"Row count mismatch: {matrix_file} declares {expected_rows} rows, "
                    f"{filename} has more than {expected_rows}"
                )
            line = raw.decode("utf-8", errors="strict").rstrip("\r\n")
            if not line:
                raise ValueError(f"Blank line at line {lineno} in {filename}")
            line_ncols = line.count("\t") + 1
            if line_ncols > _MAX_FEATURE_COLS:
                raise ValueError(
                    f"Too many tab-separated columns ({line_ncols} > {_MAX_FEATURE_COLS}) at line {lineno} of {filename}"
                )
            if ncols is None:
                if line_ncols < 2:
                    raise ValueError(f"Expected at least 2 tab-separated columns in {filename}, got {line_ncols}")
                ncols = line_ncols
                if feature_col >= ncols:
                    raise ValueError(f"feature_col={feature_col} out of range for {filename} with {ncols} columns")
                if ncols >= 3:
                    feature_types = []
            elif line_ncols != ncols:
                raise ValueError(
                    f"Inconsistent column count at line {lineno} of {filename}: expected {ncols}, got {line_ncols}"
                )
            cols = line.split("\t")
            feature_ids.append(cols[feature_col])
            if feature_types is not None:
                feature_types.append(cols[2])
    if not feature_ids or ncols is None:
        raise ValueError(f"Features file {filename} is empty")
    if len(feature_ids) != expected_rows:
        raise ValueError(
            f"Row count mismatch: {matrix_file} declares {expected_rows} rows, {filename} has {len(feature_ids)}"
        )

    dropped_features: list[dict[str, str]] = []
    dropped_type_counts: dict[str, int] = {}
    if feature_types is not None:
        if feature_type is None:
            keep_mask = np.ones(len(feature_ids), dtype=bool)
        else:
            keep_mask = np.array([ft == feature_type for ft in feature_types], dtype=bool)
            if not keep_mask.any():
                avail = sorted(set(feature_types))
                raise ValueError(
                    f"feature_type {feature_type!r} matched 0 features in {filename}; available types: {avail}"
                )
            for fid, ftype, keep in zip(feature_ids, feature_types, keep_mask):
                if not keep:
                    dropped_type_counts[ftype] = dropped_type_counts.get(ftype, 0) + 1
                    dropped_features.append({"id": fid, "reason": f"feature_type={ftype}"})
    else:
        if feature_type is not None and feature_type != "Gene Expression":
            raise ValueError(
                f"{filename} has 2 columns (10x v2 format without feature_type); "
                f"cannot filter for feature_type={feature_type!r}"
            )
        keep_mask = np.ones(len(feature_ids), dtype=bool)

    kept_ids = [fid for fid, keep in zip(feature_ids, keep_mask) if keep]
    _check_unique_nonempty(kept_ids, "feature IDs", filename)
    return keep_mask, kept_ids, dropped_features, dropped_type_counts, ncols


def _read_10x_barcodes(
    path: pathlib.Path,
    filename: str,
    *,
    cell_barcodes: Iterable[str] | None,
    allow_missing_barcodes: bool,
    expected_cols: int,
    matrix_file: str,
    max_line_bytes: int,
    max_total_bytes: int,
    byte_counter: list[int],
) -> tuple[np.ndarray, list[str], list[str]]:
    barcodes: list[str] = []
    with _open_binary_maybe_gzip(path) as fh:
        for lineno, raw in enumerate(
            _iter_bounded_lines(fh, filename, max_line_bytes, max_total_bytes, byte_counter),
            start=1,
        ):
            if lineno > expected_cols:
                raise ValueError(
                    f"Column count mismatch: {matrix_file} declares {expected_cols} columns, "
                    f"{filename} has more than {expected_cols}"
                )
            line = raw.decode("utf-8", errors="strict").rstrip("\r\n")
            if not line:
                raise ValueError(f"Blank line at line {lineno} in {filename}")
            if "\t" in line:
                raise ValueError(f"Unexpected tab character at line {lineno} in {filename}")
            barcodes.append(line)
    if len(barcodes) != expected_cols:
        raise ValueError(
            f"Column count mismatch: {matrix_file} declares {expected_cols} columns, {filename} has {len(barcodes)}"
        )
    return _filter_barcodes(barcodes, filename, cell_barcodes, allow_missing_barcodes=allow_missing_barcodes)


def _parse_mtx_header_binary(
    fh,
    filename: str,
    *,
    max_line_bytes: int,
    max_total_bytes: int,
    byte_counter: list[int],
) -> tuple[str, int, int, int, int]:
    first_raw = _readline_bounded(fh, max_line_bytes, filename)
    if not first_raw:
        raise ValueError(f"Empty MatrixMarket file: {filename}")
    byte_counter[0] += len(first_raw)
    if byte_counter[0] > max_total_bytes:
        raise MemoryError(
            f"Decompressed header size ({byte_counter[0] / _MIB:.2f} MB in {filename}) "
            f"exceeds max_memory_mb ({max_total_bytes / _MIB:.2f} MB)"
        )
    try:
        first = first_raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Non-ASCII MatrixMarket header in {filename}") from exc
    header_parts = first.strip().split()
    if len(header_parts) != 5 or header_parts[0] != "%%MatrixMarket":
        raise ValueError(f"Invalid MatrixMarket header in {filename}: {first.strip()!r}")
    obj, fmt, field, symmetry = (p.lower() for p in header_parts[1:5])
    if obj != "matrix" or fmt != "coordinate" or field not in {"integer", "real"} or symmetry != "general":
        raise ValueError(
            f"Unsupported MatrixMarket format in {filename}: {first.strip()!r} "
            "(expected '%%MatrixMarket matrix coordinate integer|real general')"
        )

    lineno = 1
    for raw in _iter_bounded_lines(fh, filename, max_line_bytes, max_total_bytes, byte_counter):
        lineno += 1
        stripped = raw.strip()
        if not stripped or stripped.startswith(b"%"):
            continue
        dims = stripped.split()
        if len(dims) != 3 or not all(_MTX_DIM_INT_RE.fullmatch(tok) for tok in dims):
            raise ValueError(
                f"Invalid MatrixMarket dimension line {lineno} in {filename}: "
                f"{stripped.decode('utf-8', errors='replace')!r}"
            )
        n_rows, n_cols, nnz = int(dims[0]), int(dims[1]), int(dims[2])
        if n_rows <= 0 or n_cols <= 0 or nnz < 0:
            raise ValueError(f"Invalid MatrixMarket dimensions ({n_rows}, {n_cols}, {nnz}) in {filename}")
        return field, n_rows, n_cols, nnz, lineno
    raise ValueError(f"MatrixMarket file {filename} ended before dimension line")


def _accumulate_int64_checked(totals: np.ndarray, indices: np.ndarray, values: np.ndarray, filename: str) -> None:
    """Add integer values into int64 `totals` at `indices`, raising OverflowError before int64 wraparound."""
    if indices.size == 0:
        return
    if int(values.max()) <= (1 << 31) and int(totals.max()) <= (1 << 61) and indices.size <= (1 << 30):
        np.add.at(totals, indices, values)
        return
    for r, v in zip(indices.tolist(), values.tolist()):
        tot = int(totals[r]) + int(v)
        if tot > _INT64_MAX:
            raise OverflowError(
                f"Pseudobulk integer sum ({tot}) for feature index {r} in {filename} exceeds int64 maximum"
            )
        totals[r] = tot


def _check_array_int64_overflow(row_indices: np.ndarray, values: np.ndarray, filename: str) -> None:
    """Detect int64 overflow across row sums of COO/CSC integer entries before scipy merges duplicates."""
    if values.size == 0 or not np.issubdtype(values.dtype, np.integer):
        return
    if int(values.max()) <= (1 << 31) and values.size <= (1 << 31):
        return
    row_totals: dict[int, int] = {}
    for r, v in zip(row_indices.tolist(), values.tolist()):
        tot = row_totals.get(r, 0) + int(v)
        if tot > _INT64_MAX:
            raise OverflowError(
                f"Pseudobulk integer sum ({tot}) for feature index {r} in {filename} exceeds int64 maximum"
            )
        row_totals[r] = tot


def _build_report(
    *,
    fmt: str,
    source_file: str,
    matrix_field: str,
    data_dtype: str,
    has_fractional_values: bool,
    n_features_total: int,
    kept_features: list[str],
    dropped_features: list[dict[str, str]],
    dropped_feature_types: dict[str, int],
    n_cells_total: int,
    kept_barcodes: list[str],
    unmatched_barcodes: list[str],
    nnz: int,
    est: dict[str, float],
) -> dict[str, Any]:
    exclusions: list[dict[str, str]] = [
        {"kind": "feature", "id": item["id"], "reason": item["reason"]} for item in dropped_features
    ]
    for bc in unmatched_barcodes:
        exclusions.append({"kind": "requested_barcode", "id": bc, "reason": "not_in_barcodes_file"})
    return {
        "format": fmt,
        "source_file": source_file,
        "matrix_field": matrix_field,
        "data_dtype": data_dtype,
        "has_fractional_values": bool(has_fractional_values),
        "n_features_total": n_features_total,
        "n_features_kept": len(kept_features),
        "n_features_dropped": n_features_total - len(kept_features),
        "dropped_features": [item["id"] for item in dropped_features],
        "dropped_feature_types": dropped_feature_types,
        "n_cells_total": n_cells_total,
        "n_cells_kept": len(kept_barcodes),
        "n_cells_dropped": n_cells_total - len(kept_barcodes),
        "n_requested_unmatched": len(unmatched_barcodes),
        "unmatched_barcodes": unmatched_barcodes,
        "exclusions": exclusions,
        "nnz": nnz,
        "estimated_pseudobulk_mb": est["pseudobulk_mb"],
        "estimated_sparse_mb": est["sparse_mb"],
        "estimated_dense_mb": est["dense_mb"],
    }


def _stream_mtx_entries(
    fh,
    filename: str,
    field: str,
    n_rows: int,
    n_cols: int,
    declared_nnz: int,
    start_lineno: int,
    on_chunk,
    *,
    max_line_bytes: int,
    max_body_overhead_bytes: int,
) -> None:
    """Strictly validate MatrixMarket body in 4 MiB byte chunks and pass 0-based (rows, cols, vals) to `on_chunk`."""
    block_re = _MTX_INT_BLOCK_RE if field == "integer" else _MTX_REAL_BLOCK_RE
    line_re = _MTX_INT_LINE_RE if field == "integer" else _MTX_REAL_LINE_RE
    val_dtype = np.int64 if field == "integer" else np.float64
    entries_read = 0
    lineno = start_lineno
    buf_lines: list[bytes] = []
    buf_bytes = 0
    chunk_limit = min(4 * 1024 * 1024, max(64 * 1024, max_body_overhead_bytes // 4))

    def _parse_slow(lines: list[bytes], base_lineno: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        r_list: list[int] = []
        c_list: list[int] = []
        v_list: list[int | float] = []
        for idx, raw_line in enumerate(lines):
            cur_lineno = base_lineno + idx
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith(b"%"):
                raise ValueError(f"Unexpected comment line {cur_lineno} after dimensions in {filename}")
            m = line_re.fullmatch(stripped)
            if m is None:
                text = stripped.decode("utf-8", errors="replace")
                parts = stripped.split()
                if len(parts) != 3:
                    raise ValueError(f"Malformed MatrixMarket entry at line {cur_lineno} in {filename}: {text!r}")
                r_tok, c_tok, v_tok = parts
                if not _MTX_DIM_INT_RE.fullmatch(r_tok) or not _MTX_DIM_INT_RE.fullmatch(c_tok):
                    raise ValueError(
                        f"Invalid non-ASCII or malformed indices at line {cur_lineno} in {filename}: {text!r}"
                    )
                r_val, c_val = int(r_tok), int(c_tok)
                if r_val < 1 or r_val > n_rows or c_val < 1 or c_val > n_cols:
                    raise ValueError(
                        f"MatrixMarket index ({r_val}, {c_val}) out of range (1..{n_rows}, 1..{n_cols}) "
                        f"at line {cur_lineno} in {filename}"
                    )
                v_str = v_tok.decode("utf-8", errors="replace")
                if v_tok.startswith(b"-"):
                    raise ValueError(f"Negative count {v_str!r} at line {cur_lineno} in {filename}")
                if field == "real" and v_str.lower() in {
                    "nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity"
                }:
                    raise ValueError(f"Non-finite count {v_str!r} at line {cur_lineno} in {filename}")
                raise ValueError(f"Invalid MatrixMarket value {v_str!r} at line {cur_lineno} in {filename}")
            r_val = int(m.group(1))
            c_val = int(m.group(2))
            if r_val < 1 or r_val > n_rows or c_val < 1 or c_val > n_cols:
                raise ValueError(
                    f"MatrixMarket index ({r_val}, {c_val}) out of range (1..{n_rows}, 1..{n_cols}) "
                    f"at line {cur_lineno} in {filename}"
                )
            if field == "integer":
                iv = int(m.group(3))
                if iv > _INT64_MAX:
                    raise OverflowError(
                        f"Integer count {iv} at line {cur_lineno} in {filename} exceeds int64 maximum"
                    )
                v_val: int | float = iv
            else:
                fv = float(m.group(3))
                if not math.isfinite(fv):
                    raise ValueError(f"Non-finite count at line {cur_lineno} in {filename}")
                if fv < 0.0:
                    raise ValueError(f"Negative count {fv} at line {cur_lineno} in {filename}")
                v_val = fv
            r_list.append(r_val - 1)
            c_list.append(c_val - 1)
            v_list.append(v_val)
        return (
            np.asarray(r_list, dtype=np.int64),
            np.asarray(c_list, dtype=np.int64),
            np.asarray(v_list, dtype=val_dtype),
        )

    def _flush(lines: list[bytes], base_lineno: int) -> int:
        if not lines:
            return 0
        block = b"".join(lines)
        if not block.strip():
            return 0
        if not block.endswith(b"\n"):
            block += b"\n"
        if field == "integer" and block_re.fullmatch(block) and not _BIG_INT_TOKEN_RE.search(block):
            arr = np.fromstring(block.decode("ascii"), dtype=np.int64, sep=" ")
            if arr.size == 0:
                return 0
            triples = arr.reshape(-1, 3)
            bad = (triples[:, 0] > n_rows) | (triples[:, 1] > n_cols)
            if bool(bad.any()):
                bad_idx = int(np.flatnonzero(bad)[0])
                r_v, c_v = int(triples[bad_idx, 0]), int(triples[bad_idx, 1])
                raise ValueError(
                    f"MatrixMarket index ({r_v}, {c_v}) out of range (1..{n_rows}, 1..{n_cols}) "
                    f"near line {base_lineno + bad_idx} in {filename}"
                )
            r_arr = triples[:, 0] - 1
            c_arr = triples[:, 1] - 1
            v_arr = triples[:, 2]
        else:
            r_arr, c_arr, v_arr = _parse_slow(lines, base_lineno)
        count = int(r_arr.size)
        if entries_read + count > declared_nnz:
            raise ValueError(
                f"MatrixMarket nnz mismatch in {filename}: header declares {declared_nnz} entries, found more"
            )
        if count > 0:
            on_chunk(r_arr, c_arr, v_arr)
        return count

    base_lineno = lineno + 1
    body_bytes = 0
    while True:
        raw = _readline_bounded(fh, max_line_bytes, filename)
        if not raw:
            break
        body_bytes += len(raw)
        lineno += 1
        buf_lines.append(raw)
        buf_bytes += len(raw)
        if buf_bytes >= chunk_limit:
            entries_read += _flush(buf_lines, base_lineno)
            buf_lines.clear()
            buf_bytes = 0
            base_lineno = lineno + 1
        if body_bytes > max_body_overhead_bytes + entries_read * 256:
            raise MemoryError(
                f"Decompressed MatrixMarket body size ({body_bytes / _MIB:.2f} MB in {filename}) "
                f"exceeds bounded streaming budget"
            )

    if buf_lines:
        entries_read += _flush(buf_lines, base_lineno)

    if entries_read != declared_nnz:
        raise ValueError(
            f"MatrixMarket nnz mismatch in {filename}: header declares {declared_nnz} entries, read {entries_read}"
        )


def _read_mtx_common(
    input_dir: str,
    matrix_file: str,
    features_file: str,
    barcodes_file: str,
    *,
    feature_type: str | None,
    feature_col: int,
    cell_barcodes: Iterable[str] | None,
    allow_missing_barcodes: bool,
    limit_mb: float,
    mode: str,
    require_integer: bool = False,
) -> tuple[pd.Series | sp.csc_matrix, list[str], list[str], dict[str, Any]]:
    mtx_path = _safe_resolve(input_dir, matrix_file)
    feat_path = _safe_resolve(input_dir, features_file)
    bc_path = _safe_resolve(input_dir, barcodes_file)
    _check_raw_file_budget(
        [(matrix_file, mtx_path), (features_file, feat_path), (barcodes_file, bc_path)],
        limit_mb,
    )
    _ensure_baseline_rss()
    pre_peak_mb = _peak_rss_mb()
    max_line_bytes = _max_text_line_bytes(limit_mb)
    max_text_bytes = int(limit_mb * _MIB)
    text_bytes = [0]

    with _open_binary_maybe_gzip(mtx_path) as fh:
        field, n_rows, n_cols, declared_nnz, header_lineno = _parse_mtx_header_binary(
            fh,
            matrix_file,
            max_line_bytes=max_line_bytes,
            max_total_bytes=max_text_bytes,
            byte_counter=text_bytes,
        )
        if require_integer and field != "integer":
            raise ValueError(
                f"Expected integer MatrixMarket matrix in {matrix_file} when require_integer=True, got field={field!r}"
            )
        est = estimate_10x_memory_mb(n_rows, n_cols, declared_nnz, dtype_bytes=8)
        mtx_transient_mb = (declared_nnz * 24) / _MIB if mode == "sparse" else 0.0
        needed_mb = (est["pseudobulk_mb"] if mode == "pseudobulk" else est["sparse_mb"]) + mtx_transient_mb
        _check_memory_budget(needed_mb, limit_mb, label=mode, n_features=n_rows, n_cells=n_cols, nnz=declared_nnz)

        feat_keep, kept_features, dropped_features, dropped_types, _ = _read_10x_features(
            feat_path,
            features_file,
            feature_type=feature_type,
            feature_col=feature_col,
            expected_rows=n_rows,
            matrix_file=matrix_file,
            max_line_bytes=max_line_bytes,
            max_total_bytes=max_text_bytes,
            byte_counter=text_bytes,
        )
        bc_keep, kept_barcodes, unmatched = _read_10x_barcodes(
            bc_path,
            barcodes_file,
            cell_barcodes=cell_barcodes,
            allow_missing_barcodes=allow_missing_barcodes,
            expected_cols=n_cols,
            matrix_file=matrix_file,
            max_line_bytes=max_line_bytes,
            max_total_bytes=max_text_bytes,
            byte_counter=text_bytes,
        )

        _check_memory_budget(needed_mb, limit_mb, label=mode, n_features=n_rows, n_cells=n_cols, nnz=declared_nnz)

        is_int = field == "integer"
        val_dtype = np.int64 if is_int else np.float64
        has_fractional = [False]

        if mode == "pseudobulk":
            totals = np.zeros(n_rows, dtype=val_dtype)

            def _on_pb_chunk(r_arr: np.ndarray, c_arr: np.ndarray, v_arr: np.ndarray) -> None:
                mask = feat_keep[r_arr] & bc_keep[c_arr]
                if not bool(mask.any()):
                    return
                r_k = r_arr[mask]
                v_k = v_arr[mask]
                if is_int:
                    _accumulate_int64_checked(totals, r_k, v_k, matrix_file)
                else:
                    if not has_fractional[0] and bool((v_k != np.floor(v_k)).any()):
                        has_fractional[0] = True
                    np.add.at(totals, r_k, v_k)

            _stream_mtx_entries(
                fh,
                matrix_file,
                field,
                n_rows,
                n_cols,
                declared_nnz,
                header_lineno,
                _on_pb_chunk,
                max_line_bytes=max_line_bytes,
                max_body_overhead_bytes=max_text_bytes,
            )
            payload: pd.Series | sp.csc_matrix = pd.Series(totals[feat_keep], index=kept_features, name="counts")
        else:
            idx_dtype = np.int32 if max(n_rows, n_cols) < 2**31 else np.int64
            row_map = np.full(n_rows, -1, dtype=idx_dtype)
            row_map[feat_keep] = np.arange(len(kept_features), dtype=idx_dtype)
            col_map = np.full(n_cols, -1, dtype=idx_dtype)
            col_map[bc_keep] = np.arange(len(kept_barcodes), dtype=idx_dtype)

            rows_buf = np.empty(declared_nnz, dtype=idx_dtype)
            cols_buf = np.empty(declared_nnz, dtype=idx_dtype)
            vals_buf = np.empty(declared_nnz, dtype=val_dtype)
            pos = [0]

            def _on_sp_chunk(r_arr: np.ndarray, c_arr: np.ndarray, v_arr: np.ndarray) -> None:
                nr = row_map[r_arr]
                nc = col_map[c_arr]
                mask = (nr >= 0) & (nc >= 0)
                cnt = int(mask.sum())
                if cnt == 0:
                    return
                v_k = v_arr[mask]
                if not is_int and not has_fractional[0] and bool((v_k != np.floor(v_k)).any()):
                    has_fractional[0] = True
                start = pos[0]
                end = start + cnt
                rows_buf[start:end] = nr[mask]
                cols_buf[start:end] = nc[mask]
                vals_buf[start:end] = v_k
                pos[0] = end

            _stream_mtx_entries(
                fh,
                matrix_file,
                field,
                n_rows,
                n_cols,
                declared_nnz,
                header_lineno,
                _on_sp_chunk,
                max_line_bytes=max_line_bytes,
                max_body_overhead_bytes=max_text_bytes,
            )
            kept_nnz = pos[0]
            if is_int and kept_nnz > 0:
                _check_array_int64_overflow(rows_buf[:kept_nnz], vals_buf[:kept_nnz], matrix_file)
            csc = sp.csc_matrix(
                (vals_buf[:kept_nnz], (rows_buf[:kept_nnz], cols_buf[:kept_nnz])),
                shape=(len(kept_features), len(kept_barcodes)),
                dtype=val_dtype,
            )
            csc.sum_duplicates()
            csc.sort_indices()
            payload = csc

    _check_post_load_rss(limit_mb, f"loading {matrix_file}", pre_peak_mb=pre_peak_mb)
    report = _build_report(
        fmt="10x_mtx",
        source_file=matrix_file,
        matrix_field=field,
        data_dtype=np.dtype(val_dtype).name,
        has_fractional_values=has_fractional[0],
        n_features_total=n_rows,
        kept_features=kept_features,
        dropped_features=dropped_features,
        dropped_feature_types=dropped_types,
        n_cells_total=n_cols,
        kept_barcodes=kept_barcodes,
        unmatched_barcodes=unmatched,
        nnz=declared_nnz,
        est=est,
    )
    return payload, kept_features, kept_barcodes, report


def read_10x_mtx_pseudobulk(
    input_dir: str,
    matrix_file: str,
    features_file: str,
    barcodes_file: str,
    *,
    feature_type: str | None = "Gene Expression",
    feature_col: int = 0,
    cell_barcodes: Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
    return_report: bool = False,
    require_integer: bool = False,
) -> pd.Series | tuple[pd.Series, dict[str, Any]]:
    """Stream a 10x MatrixMarket triplet (.mtx/.mtx.gz + features/genes + barcodes) into a pseudobulk count
    Series indexed by feature ID, without ever materializing or densifying the per-cell matrix.

    Pass `return_report=True` to receive `(series, report)` with explicit exclusion counts and dropped feature IDs
    (since pandas drops `Series.attrs` on `pd.DataFrame` / `pd.concat`).
    """
    limit_mb = _resolve_memory_limit_mb(max_memory_mb)
    series, _, _, report = _read_mtx_common(
        input_dir,
        matrix_file,
        features_file,
        barcodes_file,
        feature_type=feature_type,
        feature_col=feature_col,
        cell_barcodes=cell_barcodes,
        allow_missing_barcodes=allow_missing_barcodes,
        limit_mb=limit_mb,
        mode="pseudobulk",
        require_integer=require_integer,
    )
    assert isinstance(series, pd.Series)
    series.attrs.update(report)
    _record_reader_report(report)
    if return_report:
        return series, report
    return series


def read_10x_mtx_sparse(
    input_dir: str,
    matrix_file: str,
    features_file: str,
    barcodes_file: str,
    *,
    feature_type: str | None = "Gene Expression",
    feature_col: int = 0,
    cell_barcodes: Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
) -> dict[str, Any]:
    """Read a 10x MatrixMarket triplet into a canonical `scipy.sparse.csc_matrix`
    (features x kept cells, `sum_duplicates()` + `sort_indices()`) under `max_memory_mb`."""
    limit_mb = _resolve_memory_limit_mb(max_memory_mb)
    csc, kept_features, kept_barcodes, report = _read_mtx_common(
        input_dir,
        matrix_file,
        features_file,
        barcodes_file,
        feature_type=feature_type,
        feature_col=feature_col,
        cell_barcodes=cell_barcodes,
        allow_missing_barcodes=allow_missing_barcodes,
        limit_mb=limit_mb,
        mode="sparse",
    )
    _record_reader_report(report)
    out = dict(report)
    out["matrix"] = csc
    out["features"] = kept_features
    out["barcodes"] = kept_barcodes
    return out


def _import_h5py():
    try:
        import h5py
    except ModuleNotFoundError as exc:
        raise ImportError(
            "h5py is required to read 10x HDF5 (.h5) files; install h5py or use MatrixMarket (.mtx/.mtx.gz)"
        ) from exc
    return h5py


def _inspect_10x_h5(
    fh,
    filename: str,
    *,
    genome: str | None,
    feature_type: str | None,
    feature_id_field: str,
    cell_barcodes: Iterable[str] | None,
    allow_missing_barcodes: bool,
    limit_mb: float,
    mode: str,
    chunk_size: int,
):
    h5py = _import_h5py()

    if feature_id_field not in {"id", "name"}:
        raise ValueError(f"feature_id_field must be 'id' or 'name', got {feature_id_field!r}")
    _ensure_baseline_rss()
    pre_peak_mb = _peak_rss_mb()
    top_groups = [k for k in fh.keys() if isinstance(fh[k], h5py.Group)]
    if not top_groups:
        raise ValueError(f"HDF5 file {filename} contains no top-level groups")

    is_v3 = "matrix" in fh and isinstance(fh["matrix"], h5py.Group) and "features" in fh["matrix"]
    if is_v3:
        grp = fh["matrix"]
        fgrp = grp["features"]
        if feature_id_field not in fgrp:
            raise KeyError(f"Dataset '/matrix/features/{feature_id_field}' not found in {filename}")
        feat_ds = fgrp[feature_id_field]
        ftype_ds = fgrp["feature_type"] if "feature_type" in fgrp else None
        genome_ds = fgrp["genome"] if "genome" in fgrp else None
        if feature_type is not None and ftype_ds is None:
            raise ValueError(
                f"10x v3 HDF5 file {filename} has no '/matrix/features/feature_type' dataset; "
                f"cannot filter for feature_type={feature_type!r} (pass feature_type=None to keep all features)"
            )
        if genome is not None and genome_ds is None:
            raise KeyError(f"Genome {genome!r} requested but '/matrix/features/genome' is absent in {filename}")
    else:
        if genome is not None:
            if genome not in fh or not isinstance(fh[genome], h5py.Group):
                raise KeyError(f"Genome group {genome!r} not found in {filename}; available groups: {top_groups}")
            grp = fh[genome]
        elif len(top_groups) == 1:
            grp = fh[top_groups[0]]
        else:
            raise ValueError(f"10x v2 HDF5 file {filename} has multiple genome groups {top_groups}; specify genome=")
        v2_key = "genes" if feature_id_field == "id" else "gene_names"
        if v2_key not in grp:
            raise KeyError(f"Dataset '{v2_key}' not found in group '{grp.name}' of {filename}")
        feat_ds = grp[v2_key]
        ftype_ds = None
        genome_ds = None
        if feature_type is not None and feature_type != "Gene Expression":
            raise ValueError(
                f"10x v2 HDF5 file {filename} has no feature_type dataset; "
                f"cannot filter for feature_type={feature_type!r}"
            )

    for req in ("shape", "barcodes", "indptr", "indices", "data"):
        if req not in grp:
            raise KeyError(f"Required 10x HDF5 dataset '{req}' missing from '{grp.name}' in {filename}")

    shape_ds = grp["shape"]
    if shape_ds.ndim != 1 or shape_ds.shape != (2,) or not np.issubdtype(shape_ds.dtype, np.integer):
        raise ValueError(f"Expected 2-element 'shape' dataset in {filename}, got shape {shape_ds.shape}")
    shape_raw = shape_ds[:]
    n_features, n_cells = int(shape_raw[0]), int(shape_raw[1])
    if n_features <= 0 or n_cells <= 0:
        raise ValueError(f"Invalid matrix shape ({n_features}, {n_cells}) in {filename}")

    data_ds = grp["data"]
    indices_ds = grp["indices"]
    indptr_ds = grp["indptr"]
    barcodes_ds = grp["barcodes"]
    if data_ds.ndim != 1 or indices_ds.ndim != 1 or indptr_ds.ndim != 1:
        raise ValueError(f"CSC datasets (data, indices, indptr) must be 1D in {filename}")
    nnz = int(data_ds.shape[0])
    if int(indices_ds.shape[0]) != nnz:
        raise ValueError(f"indices length ({indices_ds.shape[0]}) != data length ({nnz}) in {filename}")
    if int(indptr_ds.shape[0]) != n_cells + 1:
        raise ValueError(f"indptr length ({indptr_ds.shape[0]}) != n_cells + 1 ({n_cells + 1}) in {filename}")
    if barcodes_ds.ndim != 1 or int(barcodes_ds.shape[0]) != n_cells:
        raise ValueError(f"barcodes length ({barcodes_ds.shape[0]}) != n_cells ({n_cells}) in {filename}")
    if feat_ds.ndim != 1 or int(feat_ds.shape[0]) != n_features:
        raise ValueError(f"features length ({feat_ds.shape[0]}) != n_features ({n_features}) in {filename}")
    if ftype_ds is not None and feature_type is not None:
        if ftype_ds.ndim != 1 or int(ftype_ds.shape[0]) != n_features:
            raise ValueError(f"feature_type length ({ftype_ds.shape[0]}) != n_features ({n_features}) in {filename}")
    if genome_ds is not None:
        if genome_ds.ndim != 1 or int(genome_ds.shape[0]) != n_features:
            raise ValueError(f"genome length ({genome_ds.shape[0]}) != n_features ({n_features}) in {filename}")

    if np.issubdtype(data_ds.dtype, np.bool_) or not (
        np.issubdtype(data_ds.dtype, np.integer) or np.issubdtype(data_ds.dtype, np.floating)
    ):
        raise ValueError(f"Unsupported non-numeric data dtype {data_ds.dtype} in {filename}")
    if not np.issubdtype(indices_ds.dtype, np.integer) or not np.issubdtype(indptr_ds.dtype, np.integer):
        raise ValueError(f"indices and indptr must have integer dtypes in {filename}")

    indptr_bytes = (n_cells + 1) * max(8, int(indptr_ds.dtype.itemsize))
    str_ds_bytes = 0
    for s_ds in (feat_ds, ftype_ds if (ftype_ds is not None and feature_type is not None) else None, genome_ds, barcodes_ds):
        if s_ds is not None:
            str_ds_bytes += int(s_ds.shape[0]) * int(s_ds.dtype.itemsize)
    if (indptr_bytes + str_ds_bytes) / _MIB > limit_mb:
        raise MemoryError(
            f"HDF5 metadata datasets ({(indptr_bytes + str_ds_bytes) / _MIB:.2f} MB in {filename}) "
            f"exceed max_memory_mb ({limit_mb:.2f} MB)"
        )

    item_bytes = max(8, int(data_ds.dtype.itemsize))
    est = estimate_10x_memory_mb(n_features, n_cells, nnz, dtype_bytes=item_bytes)
    if mode == "pseudobulk":
        chunk_buf_mb = (min(nnz, chunk_size) * (8 + item_bytes)) / _MIB
        needed_mb = est["pseudobulk_mb"] + chunk_buf_mb
    else:
        needed_mb = est["sparse_mb"]
    _check_memory_budget(needed_mb, limit_mb, label=mode, n_features=n_features, n_cells=n_cells, nnz=nnz)

    indptr = np.asarray(indptr_ds[:], dtype=np.int64)
    if int(indptr[0]) != 0 or int(indptr[-1]) != nnz or bool((indptr[1:] < indptr[:-1]).any()):
        raise ValueError(f"Corrupt CSC indptr in {filename}: expected 0..{nnz} non-decreasing")

    raw_features = _read_h5_strings_bounded(
        feat_ds, f"{filename}:features", filename, chunk_size=chunk_size, limit_mb=limit_mb, pre_peak_mb=pre_peak_mb
    )
    feat_keep = np.ones(n_features, dtype=bool)
    dropped_features: list[dict[str, str]] = []
    dropped_types: dict[str, int] = {}

    ftypes: list[str] | None = None
    if ftype_ds is not None and feature_type is not None:
        ftypes = _read_h5_strings_bounded(
            ftype_ds,
            f"{filename}:feature_type",
            filename,
            chunk_size=chunk_size,
            limit_mb=limit_mb,
            pre_peak_mb=pre_peak_mb,
        )
        if len(ftypes) != n_features:
            raise ValueError(f"feature_type length ({len(ftypes)}) != n_features ({n_features}) in {filename}")
        ftype_mask = np.array([t == feature_type for t in ftypes], dtype=bool)
        if not ftype_mask.any():
            raise ValueError(
                f"feature_type {feature_type!r} matched 0 features in {filename}; "
                f"available types: {sorted(set(ftypes))}"
            )
        feat_keep &= ftype_mask

    genomes: list[str] | None = None
    if genome_ds is not None:
        genomes = _read_h5_strings_bounded(
            genome_ds,
            f"{filename}:genome",
            filename,
            chunk_size=chunk_size,
            limit_mb=limit_mb,
            pre_peak_mb=pre_peak_mb,
        )
        if len(genomes) != n_features:
            raise ValueError(f"genome length ({len(genomes)}) != n_features ({n_features}) in {filename}")
        unique_genomes = sorted(set(genomes))
        if genome is None and len(unique_genomes) > 1:
            raise ValueError(
                f"10x v3 HDF5 file {filename} has multiple genomes {unique_genomes}; specify genome="
            )
        if genome is not None:
            g_mask = np.array([g == genome for g in genomes], dtype=bool)
            if not g_mask.any():
                raise ValueError(
                    f"genome {genome!r} matched 0 features in {filename}; available genomes: {unique_genomes}"
                )
            feat_keep &= g_mask

    if not feat_keep.any():
        raise ValueError(
            f"Combined feature_type={feature_type!r} and genome={genome!r} matched 0 features in {filename}"
        )

    for i, keep in enumerate(feat_keep):
        if not keep:
            reasons = []
            if ftypes is not None and feature_type is not None and ftypes[i] != feature_type:
                reasons.append(f"feature_type={ftypes[i]}")
                dropped_types[ftypes[i]] = dropped_types.get(ftypes[i], 0) + 1
            if genomes is not None and genome is not None and genomes[i] != genome:
                reasons.append(f"genome={genomes[i]}")
            dropped_features.append({"id": raw_features[i], "reason": ";".join(reasons) or "filtered"})

    kept_features = [f for f, keep in zip(raw_features, feat_keep) if keep]
    _check_unique_nonempty(kept_features, "feature IDs", filename)

    raw_barcodes = _read_h5_strings_bounded(
        barcodes_ds, f"{filename}:barcodes", filename, chunk_size=chunk_size, limit_mb=limit_mb, pre_peak_mb=pre_peak_mb
    )
    bc_keep, kept_barcodes, unmatched = _filter_barcodes(
        raw_barcodes, filename, cell_barcodes, allow_missing_barcodes=allow_missing_barcodes
    )

    _check_memory_budget(needed_mb, limit_mb, label=mode, n_features=n_features, n_cells=n_cells, nnz=nnz)

    is_int = bool(np.issubdtype(data_ds.dtype, np.integer))
    return {
        "pre_peak_mb": pre_peak_mb,
        "data_ds": data_ds,
        "indices_ds": indices_ds,
        "indptr": indptr,
        "n_features": n_features,
        "n_cells": n_cells,
        "nnz": nnz,
        "is_int": is_int,
        "raw_dtype": data_ds.dtype,
        "feat_keep": feat_keep,
        "kept_features": kept_features,
        "dropped_features": dropped_features,
        "dropped_types": dropped_types,
        "bc_keep": bc_keep,
        "kept_barcodes": kept_barcodes,
        "unmatched": unmatched,
        "est": est,
    }


def _validate_h5_chunk(
    idx_chunk: np.ndarray,
    raw_val_chunk: np.ndarray,
    n_features: int,
    is_int: bool,
    raw_dtype: np.dtype,
    filename: str,
) -> None:
    if idx_chunk.size == 0:
        return
    if bool((idx_chunk < 0).any()) or bool((idx_chunk >= n_features).any()):
        raise ValueError(f"HDF5 CSC row index out of range [0, {n_features}) in {filename}")
    if not is_int and not bool(np.all(np.isfinite(raw_val_chunk))):
        raise ValueError(f"Non-finite count values detected in {filename}")
    if bool((raw_val_chunk < 0).any()):
        raise ValueError(f"Negative count values detected in {filename}")
    if is_int and raw_dtype == np.dtype("uint64") and int(raw_val_chunk.max()) > _INT64_MAX:
        raise OverflowError(f"Unsigned integer count in {filename} exceeds int64 maximum")


def read_10x_h5_pseudobulk(
    input_dir: str,
    filename: str,
    *,
    genome: str | None = None,
    feature_type: str | None = "Gene Expression",
    feature_id_field: str = "id",
    cell_barcodes: Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
    chunk_size: int = 500_000,
    return_report: bool = False,
    require_integer: bool = False,
) -> pd.Series | tuple[pd.Series, dict[str, Any]]:
    """Read a 10x CellRanger v3 (/matrix) or v2 (/<genome>) HDF5 matrix in bounded-memory chunks into a
    pseudobulk count Series indexed by feature ID.

    Pass `return_report=True` to receive `(series, report)` with explicit exclusions.
    """
    h5py = _import_h5py()
    limit_mb = _resolve_memory_limit_mb(max_memory_mb)
    csize = _validate_chunk_size(chunk_size)
    path = _safe_resolve(input_dir, filename)
    _check_raw_file_budget([(filename, path)], limit_mb)

    with h5py.File(path, "r") as fh:
        meta = _inspect_10x_h5(
            fh,
            filename,
            genome=genome,
            feature_type=feature_type,
            feature_id_field=feature_id_field,
            cell_barcodes=cell_barcodes,
            allow_missing_barcodes=allow_missing_barcodes,
            limit_mb=limit_mb,
            mode="pseudobulk",
            chunk_size=csize,
        )
        data_ds = meta["data_ds"]
        indices_ds = meta["indices_ds"]
        indptr = meta["indptr"]
        n_features = meta["n_features"]
        n_cells = meta["n_cells"]
        nnz = meta["nnz"]
        is_int = meta["is_int"]
        raw_dtype = meta["raw_dtype"]
        if require_integer and not is_int:
            raise ValueError(
                f"Expected integer HDF5 count dtype in {filename} when require_integer=True, got {raw_dtype}"
            )
        feat_keep = meta["feat_keep"]
        kept_features = meta["kept_features"]
        bc_keep = meta["bc_keep"]
        kept_barcodes = meta["kept_barcodes"]

        pre_peak_mb = meta["pre_peak_mb"]
        acc_dtype = np.int64 if is_int else np.float64
        totals = np.zeros(n_features, dtype=acc_dtype)
        all_cells = bool(bc_keep.all())
        has_fractional = [False]

        def _add_chunk(idx_c: np.ndarray, raw_v: np.ndarray, mask: np.ndarray | None = None) -> None:
            _validate_h5_chunk(idx_c, raw_v, n_features, is_int, raw_dtype, filename)
            val_c = np.asarray(raw_v, dtype=acc_dtype)
            if mask is not None:
                if not bool(mask.any()):
                    return
                idx_c = idx_c[mask]
                val_c = val_c[mask]
            if is_int:
                _accumulate_int64_checked(totals, idx_c, val_c, filename)
            else:
                kept_vals = val_c[feat_keep[idx_c]]
                if kept_vals.size and not has_fractional[0] and bool((kept_vals != np.floor(kept_vals)).any()):
                    has_fractional[0] = True
                np.add.at(totals, idx_c, val_c)

        if all_cells:
            for start in range(0, nnz, csize):
                end = min(start + csize, nnz)
                idx_chunk = np.asarray(indices_ds[start:end], dtype=np.int64)
                raw_chunk = np.asarray(data_ds[start:end])
                _add_chunk(idx_chunk, raw_chunk)
                _check_post_load_rss(limit_mb, f"h5 pseudobulk chunk {start}:{end} of {filename}", pre_peak_mb=pre_peak_mb)
        else:
            c0 = 0
            while c0 < n_cells:
                p0 = int(indptr[c0])
                c1 = c0 + 1
                while c1 < n_cells and int(indptr[c1 + 1]) - p0 <= csize:
                    c1 += 1
                p1 = int(indptr[c1])
                if p1 - p0 > csize and c1 == c0 + 1:
                    keep_this = bool(bc_keep[c0])
                    for start in range(p0, p1, csize):
                        end = min(start + csize, p1)
                        idx_chunk = np.asarray(indices_ds[start:end], dtype=np.int64)
                        raw_chunk = np.asarray(data_ds[start:end])
                        _validate_h5_chunk(idx_chunk, raw_chunk, n_features, is_int, raw_dtype, filename)
                        if keep_this:
                            val_c = np.asarray(raw_chunk, dtype=acc_dtype)
                            if is_int:
                                _accumulate_int64_checked(totals, idx_chunk, val_c, filename)
                            else:
                                kept_vals = val_c[feat_keep[idx_chunk]]
                                if kept_vals.size and not has_fractional[0] and bool((kept_vals != np.floor(kept_vals)).any()):
                                    has_fractional[0] = True
                                np.add.at(totals, idx_chunk, val_c)
                elif p1 > p0:
                    idx_chunk = np.asarray(indices_ds[p0:p1], dtype=np.int64)
                    raw_chunk = np.asarray(data_ds[p0:p1])
                    entry_keep = np.repeat(bc_keep[c0:c1], np.diff(indptr[c0 : c1 + 1]))
                    _add_chunk(idx_chunk, raw_chunk, entry_keep)
                _check_post_load_rss(limit_mb, f"h5 pseudobulk cells {c0}:{c1} of {filename}", pre_peak_mb=pre_peak_mb)
                c0 = c1

    _check_post_load_rss(limit_mb, f"loading {filename}", pre_peak_mb=pre_peak_mb)
    report = _build_report(
        fmt="10x_h5",
        source_file=filename,
        matrix_field="integer" if is_int else "real",
        data_dtype=str(raw_dtype),
        has_fractional_values=has_fractional[0],
        n_features_total=n_features,
        kept_features=kept_features,
        dropped_features=meta["dropped_features"],
        dropped_feature_types=meta["dropped_types"],
        n_cells_total=n_cells,
        kept_barcodes=kept_barcodes,
        unmatched_barcodes=meta["unmatched"],
        nnz=nnz,
        est=meta["est"],
    )
    series = pd.Series(totals[feat_keep], index=kept_features, name="counts")
    series.attrs.update(report)
    _record_reader_report(report)
    if return_report:
        return series, report
    return series


def read_10x_h5_sparse(
    input_dir: str,
    filename: str,
    *,
    genome: str | None = None,
    feature_type: str | None = "Gene Expression",
    feature_id_field: str = "id",
    cell_barcodes: Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
    chunk_size: int = 500_000,
) -> dict[str, Any]:
    """Read a 10x CellRanger v3 or v2 HDF5 matrix into a canonical `scipy.sparse.csc_matrix`
    (features x kept cells, `sum_duplicates()` + `sort_indices()`) in bounded chunks under `max_memory_mb`."""
    h5py = _import_h5py()
    limit_mb = _resolve_memory_limit_mb(max_memory_mb)
    csize = _validate_chunk_size(chunk_size)
    path = _safe_resolve(input_dir, filename)
    _check_raw_file_budget([(filename, path)], limit_mb)

    with h5py.File(path, "r") as fh:
        meta = _inspect_10x_h5(
            fh,
            filename,
            genome=genome,
            feature_type=feature_type,
            feature_id_field=feature_id_field,
            cell_barcodes=cell_barcodes,
            allow_missing_barcodes=allow_missing_barcodes,
            limit_mb=limit_mb,
            mode="sparse",
            chunk_size=csize,
        )
        data_ds = meta["data_ds"]
        indices_ds = meta["indices_ds"]
        indptr = meta["indptr"]
        n_features = meta["n_features"]
        n_cells = meta["n_cells"]
        nnz = meta["nnz"]
        is_int = meta["is_int"]
        raw_dtype = meta["raw_dtype"]
        feat_keep = meta["feat_keep"]
        kept_features = meta["kept_features"]
        bc_keep = meta["bc_keep"]
        kept_barcodes = meta["kept_barcodes"]

        pre_peak_mb = meta["pre_peak_mb"]
        idx_dtype = np.int32 if max(n_features, n_cells) < 2**31 else np.int64
        val_dtype = np.int64 if is_int else np.float64
        row_map = np.full(n_features, -1, dtype=idx_dtype)
        row_map[feat_keep] = np.arange(len(kept_features), dtype=idx_dtype)

        new_indptr = np.zeros(len(kept_barcodes) + 1, dtype=np.int64)
        idx_parts: list[np.ndarray] = []
        val_parts: list[np.ndarray] = []
        has_fractional = [False]
        kept_col_pos = 0
        c0 = 0
        while c0 < n_cells:
            p0 = int(indptr[c0])
            c1 = c0 + 1
            while c1 < n_cells and int(indptr[c1 + 1]) - p0 <= csize:
                c1 += 1
            p1 = int(indptr[c1])
            if p1 - p0 > csize and c1 == c0 + 1:
                keep_this = bool(bc_keep[c0])
                col_kept_count = 0
                for start in range(p0, p1, csize):
                    end = min(start + csize, p1)
                    idx_chunk = np.asarray(indices_ds[start:end], dtype=np.int64)
                    raw_chunk = np.asarray(data_ds[start:end])
                    _validate_h5_chunk(idx_chunk, raw_chunk, n_features, is_int, raw_dtype, filename)
                    if keep_this:
                        val_chunk = np.asarray(raw_chunk, dtype=val_dtype)
                        mapped = row_map[idx_chunk]
                        mask = mapped >= 0
                        if bool(mask.any()):
                            kept_vals = val_chunk[mask]
                            if not is_int and not has_fractional[0] and bool((kept_vals != np.floor(kept_vals)).any()):
                                has_fractional[0] = True
                            idx_parts.append(mapped[mask])
                            val_parts.append(kept_vals)
                            col_kept_count += int(mask.sum())
                if keep_this:
                    new_indptr[kept_col_pos + 1] = new_indptr[kept_col_pos] + col_kept_count
                    kept_col_pos += 1
            else:
                if p1 > p0:
                    idx_chunk = np.asarray(indices_ds[p0:p1], dtype=np.int64)
                    raw_chunk = np.asarray(data_ds[p0:p1])
                    _validate_h5_chunk(idx_chunk, raw_chunk, n_features, is_int, raw_dtype, filename)
                    val_chunk = np.asarray(raw_chunk, dtype=val_dtype)
                else:
                    idx_chunk = np.empty(0, dtype=np.int64)
                    val_chunk = np.empty(0, dtype=val_dtype)
                for col in range(c0, c1):
                    if not bc_keep[col]:
                        continue
                    s = int(indptr[col]) - p0
                    e = int(indptr[col + 1]) - p0
                    if e > s:
                        mapped = row_map[idx_chunk[s:e]]
                        mask = mapped >= 0
                        if bool(mask.any()):
                            kept_vals = val_chunk[s:e][mask]
                            if not is_int and not has_fractional[0] and bool((kept_vals != np.floor(kept_vals)).any()):
                                has_fractional[0] = True
                            idx_parts.append(mapped[mask])
                            val_parts.append(kept_vals)
                            new_indptr[kept_col_pos + 1] = new_indptr[kept_col_pos] + int(mask.sum())
                        else:
                            new_indptr[kept_col_pos + 1] = new_indptr[kept_col_pos]
                    else:
                        new_indptr[kept_col_pos + 1] = new_indptr[kept_col_pos]
                    kept_col_pos += 1
            _check_post_load_rss(limit_mb, f"h5 sparse cells {c0}:{c1} of {filename}", pre_peak_mb=pre_peak_mb)
            c0 = c1

    out_indices = np.concatenate(idx_parts) if idx_parts else np.empty(0, dtype=idx_dtype)
    out_data = np.concatenate(val_parts) if val_parts else np.empty(0, dtype=val_dtype)
    del idx_parts, val_parts
    gc.collect()
    if is_int and out_data.size > 0:
        _check_array_int64_overflow(out_indices, out_data, filename)
    csc = sp.csc_matrix((out_data, out_indices, new_indptr), shape=(len(kept_features), len(kept_barcodes)))
    csc.sum_duplicates()
    csc.sort_indices()
    _check_post_load_rss(limit_mb, f"loading {filename}", pre_peak_mb=pre_peak_mb)

    out = _build_report(
        fmt="10x_h5",
        source_file=filename,
        matrix_field="integer" if is_int else "real",
        data_dtype=str(raw_dtype),
        has_fractional_values=has_fractional[0],
        n_features_total=n_features,
        kept_features=kept_features,
        dropped_features=meta["dropped_features"],
        dropped_feature_types=meta["dropped_types"],
        n_cells_total=n_cells,
        kept_barcodes=kept_barcodes,
        unmatched_barcodes=meta["unmatched"],
        nnz=nnz,
        est=meta["est"],
    )
    _record_reader_report(out)
    out["matrix"] = csc
    out["features"] = kept_features
    out["barcodes"] = kept_barcodes
    return out
