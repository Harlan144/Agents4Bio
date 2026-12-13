"""Sandboxed helper SDK (`a4b.sdk`) available inside contributor `parse.py` scripts.
Only explicitly exported functions in `__all__` may be imported by contributor adapters.
"""

from __future__ import annotations

import hashlib as _hashlib
import pathlib as _pathlib
import re as _re
from typing import Any as _Any, Iterable as _Iterable
import numpy as _np
import pandas as _pd

from a4b.registry import Registry as _Registry

def _init_tenx_baseline() -> None:
    from a4b import _tenx  # noqa: F401


_init_tenx_baseline()
del _init_tenx_baseline

__all__ = [
    "read_tsv",
    "read_csv",
    "read_excel",
    "read_10x_mtx_pseudobulk",
    "read_10x_h5_pseudobulk",
    "read_10x_mtx_sparse",
    "read_10x_h5_sparse",
    "estimate_10x_memory_mb",
    "coerce_numeric",
    "map_features",
    "pseudobulk",
    "expand_survival_event_table",
    "survival_matrix",
]

_CELL_RANGE = _re.compile(r"([A-Z]{1,3})([1-9][0-9]*):([A-Z]{1,3})([1-9][0-9]*)")
_NUMBER_TEXT = _re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_ENSEMBL_GENE_VERSION_RE = _re.compile(r"^(ENS[A-Z]*G[0-9]{6,})\.[0-9]+$", _re.IGNORECASE)


def _safe_resolve(base_dir: str | _pathlib.Path, filename: str) -> _pathlib.Path:
    if not isinstance(filename, str) or "://" in filename or filename.startswith("/"):
        raise PermissionError(f"Only relative filenames inside input_dir are permitted: {filename!r}")
    base = _pathlib.Path(base_dir).resolve()
    target = (base / filename).resolve()
    if base not in target.parents and target != base:
        raise PermissionError(f"Path traversal outside input directory blocked: {filename}")
    if not target.exists() or not target.is_file():
        raise FileNotFoundError(f"Input file not found: {filename}")
    return target


def read_tsv(input_dir: str, filename: str, encoding: str = "utf-8") -> _pd.DataFrame:
    """Read a tab-separated file (a `.gz` file is decompressed). A byte that is invalid in `encoding` raises."""
    path = _safe_resolve(input_dir, filename)
    return _pd.read_csv(path, sep="\t", encoding=encoding, encoding_errors="strict")


def read_csv(input_dir: str, filename: str, encoding: str = "utf-8") -> _pd.DataFrame:
    """Read a comma-separated file (a `.gz` file is decompressed). A byte that is invalid in `encoding` raises."""
    path = _safe_resolve(input_dir, filename)
    return _pd.read_csv(path, encoding=encoding, encoding_errors="strict")


def _worksheet_cells(path: _pathlib.Path, sheet: str, data_only: bool) -> dict[tuple[int, int], tuple[object, str]]:
    """Non-empty cells of one worksheet as {(row, column): (value, data_type)}, read without evaluating formulas.
    A formula whose stored result is empty text (data type "str", no value) is kept, with value None."""
    # Imported here so that adapters which never read Excel do not need openpyxl installed.
    import openpyxl as _openpyxl

    wb = _openpyxl.load_workbook(path, read_only=True, data_only=data_only, keep_links=False)
    try:
        worksheets = {ws.title: ws for ws in wb.worksheets}
        if sheet not in worksheets:
            raise KeyError(f"Sheet {sheet!r} not found in {path.name}; worksheets: {list(worksheets)}")
        ws = worksheets[sheet]
        ws.reset_dimensions()
        return {
            (c.row, c.column): (c.value, c.data_type)
            for row in ws.iter_rows()
            for c in row
            if c.value is not None or (data_only and c.data_type == "str")
        }
    finally:
        wb.close()


def read_excel(
    input_dir: str, filename: str, sheet: str, cell_range: str | None = None, header: bool = True
) -> _pd.DataFrame:
    """Read one block of a worksheet: `cell_range` such as "B3:H20", or from A1 to the end of the used area.
    With header=True the block's first row gives the column names; a blank one becomes "Unnamed: <position>".
    With header=False every cell of the block is returned as stored (object dtype, blank cells None), with
    the Excel column letters as columns and the Excel row numbers as index. A formula cell returns the value
    stored in the file and raises if none is stored; formulas are never evaluated."""
    from openpyxl.utils import column_index_from_string as _column_index, get_column_letter as _column_letter

    path = _safe_resolve(input_dir, filename)
    written = _worksheet_cells(path, sheet, data_only=False)
    stored = _worksheet_cells(path, sheet, data_only=True)
    if not written:
        raise ValueError(f"Sheet {sheet!r} in {filename} has no values")
    used_rows = max(r for r, _ in written)
    used_cols = max(c for _, c in written)
    used_area = f"A1:{_column_letter(used_cols)}{used_rows}"

    if cell_range is None:
        min_col, min_row, max_col, max_row = 1, 1, used_cols, used_rows
    else:
        m = _CELL_RANGE.fullmatch(cell_range) if isinstance(cell_range, str) else None
        if m is None:
            raise ValueError(f"cell_range must be two cells such as 'B3:H20', got {cell_range!r}")
        min_col = _column_index(m[1])
        max_col = _column_index(m[3])
        min_row, max_row = int(m[2]), int(m[4])
        if min_col > max_col or min_row > max_row:
            raise ValueError(f"cell_range {cell_range!r} must give the top-left cell first")
        if max_col > used_cols or max_row > used_rows:
            raise ValueError(f"cell_range {cell_range!r} extends beyond the used area {used_area} of sheet {sheet!r}")

    for (r, c), (_, data_type) in written.items():
        if data_type == "f" and min_row <= r <= max_row and min_col <= c <= max_col and (r, c) not in stored:
            cell = f"{_column_letter(c)}{r}"
            raise ValueError(f"Formula cell {cell} in sheet {sheet!r} has no stored value; formulas are not evaluated")

    block = [
        [stored[(r, c)][0] if (r, c) in stored else None for c in range(min_col, max_col + 1)]
        for r in range(min_row, max_row + 1)
    ]
    if all(v is None for row in block for v in row):
        raise ValueError(f"cell_range {cell_range!r} of sheet {sheet!r} holds no values")
    if not header:
        letters = [_column_letter(c) for c in range(min_col, max_col + 1)]
        return _pd.DataFrame(block, index=_pd.RangeIndex(min_row, max_row + 1), columns=letters, dtype=object)
    columns = [f"Unnamed: {i}" if v is None else str(v) for i, v in enumerate(block[0])]
    duplicated = sorted({c for c in columns if columns.count(c) > 1})
    if duplicated:
        raise ValueError(f"Duplicate column names {duplicated} in the first row of the block in sheet {sheet!r}")
    return _pd.DataFrame(block[1:], columns=columns)


def estimate_10x_memory_mb(n_features: int, n_cells: int, nnz: int, dtype_bytes: int = 8) -> dict[str, float]:
    """Estimate working memory (MiB) for streaming pseudobulk, per-cell sparse CSC, and dense 10x matrices."""
    from a4b import _tenx

    return _tenx.estimate_10x_memory_mb(n_features=n_features, n_cells=n_cells, nnz=nnz, dtype_bytes=dtype_bytes)


def read_10x_mtx_pseudobulk(
    input_dir: str,
    matrix_file: str,
    features_file: str,
    barcodes_file: str,
    *,
    feature_type: str | None = "Gene Expression",
    feature_col: int = 0,
    cell_barcodes: _Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
    return_report: bool = False,
    require_integer: bool = False,
) -> _pd.Series | tuple[_pd.Series, dict[str, _Any]]:
    """Stream a 10x MatrixMarket triplet into a pseudobulk count Series without densifying the cell matrix.
    Pass `return_report=True` to receive `(series, report)` with explicit exclusion counts and dropped feature IDs."""
    from a4b import _tenx

    return _tenx.read_10x_mtx_pseudobulk(
        input_dir,
        matrix_file,
        features_file,
        barcodes_file,
        feature_type=feature_type,
        feature_col=feature_col,
        cell_barcodes=cell_barcodes,
        allow_missing_barcodes=allow_missing_barcodes,
        max_memory_mb=max_memory_mb,
        return_report=return_report,
        require_integer=require_integer,
    )


def read_10x_mtx_sparse(
    input_dir: str,
    matrix_file: str,
    features_file: str,
    barcodes_file: str,
    *,
    feature_type: str | None = "Gene Expression",
    feature_col: int = 0,
    cell_barcodes: _Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
) -> dict[str, _Any]:
    """Read a 10x MatrixMarket triplet into a canonical `scipy.sparse.csc_matrix` (features x kept cells)
    for bounded-memory sparse inspection or custom replicate aggregation."""
    from a4b import _tenx

    return _tenx.read_10x_mtx_sparse(
        input_dir,
        matrix_file,
        features_file,
        barcodes_file,
        feature_type=feature_type,
        feature_col=feature_col,
        cell_barcodes=cell_barcodes,
        allow_missing_barcodes=allow_missing_barcodes,
        max_memory_mb=max_memory_mb,
    )


def read_10x_h5_pseudobulk(
    input_dir: str,
    filename: str,
    *,
    genome: str | None = None,
    feature_type: str | None = "Gene Expression",
    feature_id_field: str = "id",
    cell_barcodes: _Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
    chunk_size: int = 500_000,
    return_report: bool = False,
    require_integer: bool = False,
) -> _pd.Series | tuple[_pd.Series, dict[str, _Any]]:
    """Read a 10x CellRanger v3 or v2 HDF5 matrix in bounded chunks and aggregate to pseudobulk.
    Pass `return_report=True` to receive `(series, report)` with explicit exclusions."""
    from a4b import _tenx

    return _tenx.read_10x_h5_pseudobulk(
        input_dir,
        filename,
        genome=genome,
        feature_type=feature_type,
        feature_id_field=feature_id_field,
        cell_barcodes=cell_barcodes,
        allow_missing_barcodes=allow_missing_barcodes,
        max_memory_mb=max_memory_mb,
        chunk_size=chunk_size,
        return_report=return_report,
        require_integer=require_integer,
    )


def read_10x_h5_sparse(
    input_dir: str,
    filename: str,
    *,
    genome: str | None = None,
    feature_type: str | None = "Gene Expression",
    feature_id_field: str = "id",
    cell_barcodes: _Iterable[str] | None = None,
    allow_missing_barcodes: bool = False,
    max_memory_mb: float | None = None,
    chunk_size: int = 500_000,
) -> dict[str, _Any]:
    """Read a 10x CellRanger v3 or v2 HDF5 matrix into a canonical `scipy.sparse.csc_matrix`
    (features x kept cells) for bounded-memory sparse inspection or custom replicate aggregation."""
    from a4b import _tenx

    return _tenx.read_10x_h5_sparse(
        input_dir,
        filename,
        genome=genome,
        feature_type=feature_type,
        feature_id_field=feature_id_field,
        cell_barcodes=cell_barcodes,
        allow_missing_barcodes=allow_missing_barcodes,
        max_memory_mb=max_memory_mb,
        chunk_size=chunk_size,
    )


def coerce_numeric(values: _pd.Series) -> tuple[_pd.Series, _pd.DataFrame]:
    """Convert a column to floats. Returns (numbers, failures). `failures` has one row per cell that is present
    but not a number, with its row label, column name and original text; such cells are NaN in `numbers`.
    Missing cells (None, NaN) stay NaN and are not failures. Text counts as a number only in plain decimal or
    scientific notation with a dot ("-1.5", "3e-07"); dates, comma decimals, "NA" and "inf" are failures."""
    if not isinstance(values, _pd.Series):
        raise TypeError(f"coerce_numeric takes one column (a pandas Series), got {type(values).__name__}")
    numbers: list[float] = []
    failed: list[tuple[object, object, str]] = []
    for label, v in values.items():
        if isinstance(v, (bool, _np.bool_)):
            numbers.append(_np.nan)
            failed.append((label, values.name, str(v)))
        elif isinstance(v, (int, float, _np.integer, _np.floating)):
            numbers.append(float(v))
        elif isinstance(v, str) and _NUMBER_TEXT.fullmatch(v.strip()):
            numbers.append(float(v))
        elif v is None or v is _pd.NA or v is _pd.NaT:
            numbers.append(_np.nan)
        else:
            numbers.append(_np.nan)
            failed.append((label, values.name, str(v)))
    result = _pd.Series(numbers, index=values.index, name=values.name, dtype="float64")
    return result, _pd.DataFrame(failed, columns=["row", "column", "text"])


def _clean_raw_feature_id(val: object) -> str:
    if val is None or val is _pd.NA or val is _pd.NaT:
        return ""
    if isinstance(val, (float, _np.floating)) and _np.isnan(val):
        return ""
    return str(val).strip()


def map_features(
    raw_ids: _Iterable[str],
    taxon: str,
    repo_root: _pathlib.Path | None = None,
    *,
    keep_unmapped: bool = True,
) -> tuple[dict[str, str], float]:
    """Deterministically map gene/protein/metabolite symbols or IDs to canonical Registry IDs.

    Unmapped non-empty features stay in ``mapping`` as ``UNRESOLVED:<source_id>`` when
    ``keep_unmapped=True`` (the default) so measured features are never dropped silently.
    The returned mapping rate counts only features that resolved to a registry ID.
    """
    reg = _Registry.load(repo_root)
    raw_list = [_clean_raw_feature_id(x) for x in raw_ids]
    mapping: dict[str, str] = {}

    index: dict[str, str] = {}
    for tid, term in reg.terms.items():
        if term.get("taxon") and term["taxon"] != taxon:
            continue
        index[tid.lower()] = tid
        index[term["name"].lower()] = tid
        for syn in term.get("synonyms", []):
            index[syn.lower()] = tid

    n_mapped = 0
    for rid in raw_list:
        if not rid:
            continue
        if rid.startswith("UNRESOLVED:"):
            suffix = rid[len("UNRESOLVED:"):].strip()
            if suffix and keep_unmapped:
                mapping[rid] = f"UNRESOLVED:{suffix}"
            continue
        hit = index.get(rid.lower())
        if not hit:
            m_ens = _ENSEMBL_GENE_VERSION_RE.fullmatch(rid)
            if m_ens:
                hit = index.get(m_ens.group(1).lower())
        if hit:
            mapping[rid] = hit
            n_mapped += 1
        elif keep_unmapped:
            mapping[rid] = f"UNRESOLVED:{rid}"

    rate = (n_mapped / len(raw_list)) if raw_list else 0.0
    return mapping, rate


def pseudobulk(
    matrix_df: _pd.DataFrame,
    samples_df: _pd.DataFrame,
    sample_col: str = "sample_id",
    replicate_col: str = "replicate_unit_id",
    agg: str = "sum",
) -> tuple[_pd.DataFrame, _pd.DataFrame]:
    """Aggregate cell- or technical-replicate matrices (features x samples) to biological replicates."""
    s_df = samples_df.copy()
    ordered_samples = list(s_df[sample_col])
    mat = matrix_df[ordered_samples]
    groups = s_df.set_index(sample_col)[replicate_col]

    if agg == "sum":
        pb_mat = mat.T.groupby(groups, sort=False).sum().T
    elif agg == "mean":
        pb_mat = mat.T.groupby(groups, sort=False).mean().T
    else:
        raise ValueError(f"Unsupported aggregation '{agg}'")

    meta_cols = [c for c in s_df.columns if c != sample_col]
    pb_meta = s_df.groupby(replicate_col, sort=False)[meta_cols].first().reset_index(drop=True)
    if "depth" in meta_cols:
        depth_num = _pd.to_numeric(s_df["depth"], errors="raise")
        rep_groups = s_df[replicate_col]
        has_na = depth_num.isna().groupby(rep_groups, sort=False).any()
        pb_depth = (
            depth_num.groupby(rep_groups, sort=False).sum(min_count=1)
            if agg == "sum"
            else depth_num.groupby(rep_groups, sort=False).mean()
        )
        pb_depth[has_na] = float("nan")
        pb_meta["depth"] = pb_meta[replicate_col].map(pb_depth).to_numpy(dtype=float)
    pb_meta["sample_id"] = pb_meta[replicate_col]
    return pb_mat, pb_meta


_SURVIVAL_UNRECOVERABLE_WITHOUT_ANIMAL_IDS = (
    "individual_level_pairing_with_molecular_or_clinical_measurements",
    "cross_panel_per_animal_covariate_adjustment",
)


def _parse_survival_time(val: object, row_label: object, col_name: str) -> float:
    if isinstance(val, (bool, _np.bool_)):
        raise ValueError(f"Survival time in column {col_name!r} row {row_label!r} must be numeric, not bool")
    if isinstance(val, (int, float, _np.integer, _np.floating)):
        num = float(val)
    elif isinstance(val, str) and _NUMBER_TEXT.fullmatch(val.strip()):
        num = float(val.strip())
    else:
        raise ValueError(f"Survival time in column {col_name!r} row {row_label!r} is not numeric: {val!r}")
    if not _np.isfinite(num) or num < 0.0:
        raise ValueError(f"Survival time in column {col_name!r} row {row_label!r} must be finite and >= 0, got {val!r}")
    return num


def _parse_nonneg_int_count(val: object, row_label: object, col_name: str) -> int:
    if isinstance(val, (bool, _np.bool_)):
        raise ValueError(f"Event-table count in column {col_name!r} row {row_label!r} must be an integer, not bool")
    if isinstance(val, (int, _np.integer)):
        iv = int(val)
    elif isinstance(val, (float, _np.floating)):
        fv = float(val)
        if not _np.isfinite(fv) or fv != round(fv):
            raise ValueError(f"Event-table count in column {col_name!r} row {row_label!r} must be an integer, got {val!r}")
        iv = int(round(fv))
    elif isinstance(val, str) and _NUMBER_TEXT.fullmatch(val.strip()):
        fv = float(val.strip())
        if not _np.isfinite(fv) or fv != round(fv):
            raise ValueError(f"Event-table count in column {col_name!r} row {row_label!r} must be an integer, got {val!r}")
        iv = int(round(fv))
    else:
        raise ValueError(f"Event-table count in column {col_name!r} row {row_label!r} is malformed: {val!r}")
    if iv < 0:
        raise ValueError(f"Event-table count in column {col_name!r} row {row_label!r} must be >= 0, got {iv}")
    return iv


def expand_survival_event_table(
    event_table: _pd.DataFrame,
    *,
    time_col: str = "time",
    group_col: str = "group",
    events_col: str = "events",
    censored_col: str | None = "censored",
    group_columns: dict[str, str | tuple[str, str | None]] | None = None,
    group_totals: dict[str, int] | None = None,
    censor_time: float | None = None,
    out_time_col: str = "time",
    out_event_col: str = "event",
    id_prefix: str = "surv",
    strict_nonzero_arm_events: bool = False,
) -> _pd.DataFrame:
    """Expand an event-coded aggregate survival table (without animal IDs) into deterministic per-unit rows.

    Supports both:
    - Long aggregate tables (`time_col`, `group_col`, `events_col`, optional `censored_col`), and
    - Wide aggregate tables (`group_columns={group_label: events_col | (events_col, censored_col)}`).

    If `group_totals` is provided, any remaining `group_totals[g] - (events + censored)` units are
    added as censored at `censor_time` (defaulting to the maximum observed time in `event_table`).
    Sets `animal_ids_present = False` on every expanded row so downstream checks record what cannot
    be recovered without animal IDs.
    """
    if not isinstance(event_table, _pd.DataFrame) or event_table.empty:
        raise ValueError("Survival event_table must be a non-empty pandas DataFrame")
    if time_col not in event_table.columns:
        raise ValueError(f"Missing survival time column {time_col!r}; columns: {list(event_table.columns)}")
    if not isinstance(id_prefix, str) or not id_prefix.strip():
        raise ValueError(f"id_prefix must be a non-empty string, got {id_prefix!r}")
    if not isinstance(out_time_col, str) or not out_time_col or not isinstance(out_event_col, str) or not out_event_col:
        raise ValueError("out_time_col and out_event_col must be non-empty strings")

    times = [_parse_survival_time(v, idx, time_col) for idx, v in event_table[time_col].items()]
    max_time = max(times)
    if censor_time is not None:
        end_censor_time = _parse_survival_time(censor_time, "censor_time", "censor_time")
    else:
        end_censor_time = max_time

    records_by_group: dict[str, list[tuple[float, int]]] = {}
    if group_columns is not None:
        if not isinstance(group_columns, dict) or len(group_columns) < 2:
            raise ValueError("group_columns must map at least 2 group labels to event-count columns")
        col_specs: list[tuple[str, str, str | None]] = []
        for g_label, spec in group_columns.items():
            if not isinstance(g_label, str) or not g_label.strip():
                raise ValueError(f"Invalid group label in group_columns: {g_label!r}")
            if isinstance(spec, str):
                ev_c, cens_c = spec, None
            elif isinstance(spec, tuple) and len(spec) == 2:
                ev_c, cens_c = spec
            else:
                raise ValueError(f"group_columns[{g_label!r}] must be column name or (events_col, censored_col), got {spec!r}")
            if ev_c not in event_table.columns:
                raise ValueError(f"Missing events column {ev_c!r} for group {g_label!r}")
            if cens_c is not None and cens_c not in event_table.columns:
                raise ValueError(f"Missing censored column {cens_c!r} for group {g_label!r}")
            col_specs.append((g_label, ev_c, cens_c))
            records_by_group[g_label] = []

        for pos, (row_idx, row) in enumerate(event_table.iterrows()):
            t_val = times[pos]
            for g_label, ev_c, cens_c in col_specs:
                n_ev = _parse_nonneg_int_count(row[ev_c], row_idx, ev_c)
                n_cens = _parse_nonneg_int_count(row[cens_c], row_idx, cens_c) if cens_c is not None else 0
                records_by_group[g_label].extend([(t_val, 1)] * n_ev)
                records_by_group[g_label].extend([(t_val, 0)] * n_cens)
    else:
        for req_c in (group_col, events_col):
            if req_c not in event_table.columns:
                raise ValueError(f"Missing column {req_c!r} in survival event_table; columns: {list(event_table.columns)}")
        use_cens_col: str | None
        if censored_col is None:
            use_cens_col = None
        elif censored_col in event_table.columns:
            use_cens_col = censored_col
        else:
            raise ValueError(
                f"Missing censored column {censored_col!r} in survival event_table; "
                f"pass censored_col=None explicitly if there are no censored animals "
                f"(columns: {list(event_table.columns)})"
            )

        for pos, (row_idx, row) in enumerate(event_table.iterrows()):
            raw_g = row[group_col]
            if raw_g is None or _pd.isna(raw_g) or not str(raw_g).strip():
                raise ValueError(f"Missing or empty group value in row {row_idx!r}")
            g_label = str(raw_g)
            n_ev = _parse_nonneg_int_count(row[events_col], row_idx, events_col)
            n_cens = _parse_nonneg_int_count(row[use_cens_col], row_idx, use_cens_col) if use_cens_col is not None else 0
            bucket = records_by_group.setdefault(g_label, [])
            bucket.extend([(times[pos], 1)] * n_ev)
            bucket.extend([(times[pos], 0)] * n_cens)

    padded_counts: dict[str, int] = {}
    if group_totals is not None:
        if not isinstance(group_totals, dict) or not group_totals:
            raise ValueError("group_totals must be a non-empty dict mapping group labels to integer sample counts")
        parsed_totals = {
            str(g): _parse_nonneg_int_count(tot, g, "group_totals") for g, tot in group_totals.items()
        }
        if set(parsed_totals) != set(records_by_group):
            raise ValueError(
                f"group_totals keys {sorted(parsed_totals)} do not match event_table groups {sorted(records_by_group)}"
            )
        for g_label, tot in parsed_totals.items():
            observed_n = len(records_by_group[g_label])
            if observed_n > tot:
                raise ValueError(
                    f"Group {g_label!r} expanded count ({observed_n}) exceeds group_totals[{g_label!r}] ({tot})"
                )
            if observed_n < tot:
                if records_by_group[g_label]:
                    group_max_time = max(t for t, _ in records_by_group[g_label])
                    if end_censor_time < group_max_time:
                        raise ValueError(
                            f"censor_time ({end_censor_time}) cannot be earlier than maximum observed time "
                            f"({group_max_time}) in group {g_label!r}"
                        )
                padded_counts[g_label] = tot - observed_n
                records_by_group[g_label].extend([(end_censor_time, 0)] * (tot - observed_n))

    nonempty_groups = [g for g, items in records_by_group.items() if items]
    if len(nonempty_groups) < 2:
        raise ValueError(
            f"Survival event_table must contain at least 2 non-empty groups, found {len(nonempty_groups)}: {nonempty_groups}"
        )

    total_events = sum(ev for g in nonempty_groups for _, ev in records_by_group[g])
    if total_events == 0:
        raise ValueError("Survival event_table is all-censored (0 total events across all groups)")
    if strict_nonzero_arm_events:
        zero_arms = [g for g in nonempty_groups if sum(ev for _, ev in records_by_group[g]) == 0]
        if zero_arms:
            raise ValueError(f"Survival event_table has all-censored arm(s) with 0 events: {zero_arms}")

    raw_slugs = [_re.sub(r"[^A-Za-z0-9]+", "_", g).strip("_") or "group" for g in nonempty_groups]
    slug_counts = {s: raw_slugs.count(s) for s in raw_slugs}

    rows: list[dict[str, object]] = []
    group_summary: dict[str, dict[str, int]] = {}
    for g_idx, (g_label, slug) in enumerate(zip(nonempty_groups, raw_slugs)):
        sorted_items = sorted(records_by_group[g_label], key=lambda x: (x[0], -x[1]))
        g_slug = f"g{g_idx}_{slug}" if slug_counts[slug] > 1 else slug
        n_ev_g = sum(ev for _, ev in sorted_items)
        group_summary[g_label] = {
            "n": len(sorted_items),
            "events": n_ev_g,
            "censored": len(sorted_items) - n_ev_g,
        }
        for u_idx, (t_val, ev_val) in enumerate(sorted_items, start=1):
            uid = f"{id_prefix}_{g_slug}_u{u_idx:04d}"
            rows.append(
                {
                    "sample_id": uid,
                    "replicate_unit_id": uid,
                    group_col: g_label,
                    out_time_col: float(t_val),
                    out_event_col: int(ev_val),
                    "animal_ids_present": False,
                }
            )

    out_df = _pd.DataFrame(rows)
    out_df.attrs["survival_metadata"] = {
        "animal_ids_present": False,
        "source_format": "wide_event_table" if group_columns is not None else "long_event_table",
        "groups": group_summary,
        "padded_count": int(sum(padded_counts.values())),
        "padded_by_group": padded_counts,
        "censor_time": float(end_censor_time) if group_totals is not None else None,
        "unrecoverable_without_animal_ids": list(_SURVIVAL_UNRECOVERABLE_WITHOUT_ANIMAL_IDS),
    }
    return out_df


def survival_matrix(
    samples_df: _pd.DataFrame,
    *,
    time_col: str = "time",
    event_col: str = "event",
    sample_col: str = "sample_id",
) -> _pd.DataFrame:
    """Build the canonical 2-row features-by-samples matrix (rows `time`, `event`) from per-unit survival rows."""
    for req in (sample_col, time_col, event_col):
        if req not in samples_df.columns:
            raise ValueError(f"samples_df missing required column {req!r}")
    s_ids = list(samples_df[sample_col])
    mat = _pd.DataFrame(
        [
            samples_df[time_col].to_numpy(dtype=float),
            samples_df[event_col].to_numpy(dtype=float),
        ],
        index=_pd.Index([time_col, event_col], name="feature_id"),
        columns=s_ids,
    )
    return mat


def peek_local_file(filepath: str | _pathlib.Path, max_rows: int = 10) -> dict:
    """Trusted CLI helper (not importable in parse.py) to inspect a staged local file's headers & SHA-256."""
    p = _pathlib.Path(filepath).resolve()
    raw_bytes = p.read_bytes()
    sha256 = _hashlib.sha256(raw_bytes).hexdigest()
    sep = "\t" if p.suffix in {".tsv", ".txt"} else ","
    df = _pd.read_csv(p, sep=sep, nrows=max_rows)
    return {
        "filename": p.name,
        "bytes": len(raw_bytes),
        "sha256": sha256,
        "columns": list(df.columns),
        "preview_rows": df.to_dict(orient="records"),
    }
