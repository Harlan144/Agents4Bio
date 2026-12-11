"""Sandboxed helper SDK (`a4b.sdk`) available inside contributor `parse.py` scripts.
Only explicitly exported functions in `__all__` may be imported by contributor adapters.
"""

from __future__ import annotations

import hashlib as _hashlib
import pathlib as _pathlib
import re as _re
from typing import Iterable as _Iterable
import numpy as _np
import pandas as _pd

from a4b.registry import Registry as _Registry

__all__ = ["read_tsv", "read_csv", "read_excel", "coerce_numeric", "map_features", "pseudobulk"]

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
