"""Layers 0-6 deterministic checker for Stage 3b datasets and Dataset adapters."""

from __future__ import annotations

import ast
from contextlib import contextmanager
import csv
import ctypes
from dataclasses import dataclass, field
import fcntl
import functools
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Iterator
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import yaml

from a4b._adapter_supervisor import (
    _count_uid_tasks,
    _direct_children_fast,
    _is_live_proc,
    _scan_proc_descendants,
)
from a4b._common import assert_no_symlink_components, read_regular_file
from a4b._contrast_models import (
    EXTENDED_VARIABLE_TYPES,
    _filter_numeric_levels_mask,
    collect_extended_missing_samples,
    primary_design_columns,
    resolve_predictor_column,
    select_contrast_subset,
    validate_extended_contrast,
)
from a4b.ast_guard import lint_adapter_ast
from a4b.data_fetch import (
    DataFetchError,
    MAX_COMMITTED_SAMPLE_SHEET_BYTES,
    MAX_REMOTE_ARCHIVE_MEMBER_BYTES,
    MAX_STAGED_FILE_BYTES,
    validate_remote_url,
    validate_safe_relative_name,
)
from a4b.registry import Registry, find_repo_root
from a4b.schema_validator import load_and_validate


TECH_SUFFIX_RE = re.compile(r"([_.-](?:l|lane|rep|tech|run|lib)[0-9]+)$", re.IGNORECASE)
PERTURBATION_DIRECTIONS = {"knockout": "decrease", "knockdown": "decrease", "crispri": "decrease", "overexpression": "increase"}
SDK_READER_PARAMS = {
    "read_tsv": ("input_dir", "filename", "encoding"),
    "read_csv": ("input_dir", "filename", "encoding"),
    "read_excel": ("input_dir", "filename", "sheet", "cell_range", "header"),
    "read_10x_mtx_pseudobulk": ("input_dir", "matrix_file", "features_file", "barcodes_file"),
    "read_10x_mtx_sparse": ("input_dir", "matrix_file", "features_file", "barcodes_file"),
    "read_10x_h5_pseudobulk": ("input_dir", "filename"),
    "read_10x_h5_sparse": ("input_dir", "filename"),
}
SDK_READER_FILE_KEYS = {
    "read_10x_mtx_pseudobulk": ("matrix_file", "features_file", "barcodes_file"),
    "read_10x_mtx_sparse": ("matrix_file", "features_file", "barcodes_file"),
}
DEFAULT_ADAPTER_MEMORY_GB = 6.0
DEFAULT_ADAPTER_WALLTIME_MINUTES = 20.0
MAX_ADAPTER_MEMORY_GB = 1024.0
MAX_ADAPTER_WALLTIME_MINUTES = 10080.0
MAX_ADAPTER_TIMEOUT_SECONDS = MAX_ADAPTER_WALLTIME_MINUTES * 60.0
MAX_ADAPTER_STDERR_BYTES = 65536
MAX_ADAPTER_META_BYTES = 65536
_PR_SET_CHILD_SUBREAPER = 36
_PR_GET_CHILD_SUBREAPER = 37
DISALLOWED_DATASET_ENTRIES = ("registry", "schema", "hpc")
ADAPTER_CONFIG_RELPATH = Path("hpc") / "config.yaml"
_OOM_STDERR_MARKERS = (
    "MemoryError",
    "std::bad_alloc",
    "Cannot allocate memory",
    "Out of memory",
    "Unable to allocate",
    "failed to map segment from shared object",
)


class AdapterConfigError(ValueError):
    """Raised when hpc/config.yaml or caller-supplied adapter resource limits are invalid."""


class AdapterExecutionError(ValueError):
    """Structured error raised when an isolated adapter subprocess times out, OOMs, or fails."""

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        timeout_seconds: float | None = None,
        max_memory_bytes: int | None = None,
        returncode: int | None = None,
        signal_num: int | None = None,
        stderr: str = "",
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.timeout_seconds = timeout_seconds
        self.max_memory_bytes = max_memory_bytes
        self.returncode = returncode
        self.signal_num = signal_num
        self.stderr = stderr

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "message": str(self),
            "timeout_seconds": self.timeout_seconds,
            "max_memory_bytes": self.max_memory_bytes,
            "returncode": self.returncode,
            "signal": self.signal_num,
            "stderr_tail": self.stderr[-2000:] if self.stderr else "",
        }


@dataclass(frozen=True)
class AdapterLimits:
    """Resolved wall-clock and memory limits for isolated adapter execution."""

    timeout_seconds: float
    max_memory_bytes: int
    max_memory_gb: float
    max_walltime_minutes: float
    source: str


@dataclass
class CheckResult:
    """A check passed (no entry), failed (an entry in hard_errors or soft_flags) or was not run (an entry in
    not_run, copied to hard_errors when it blocks and to soft_flags when it is a flag)."""

    passed: bool
    hard_errors: list[str] = field(default_factory=list)
    soft_flags: list[str] = field(default_factory=list)
    info: dict[str, Any] = field(default_factory=dict)
    not_run: list[str] = field(default_factory=list)


SEX_VALUES = ("female", "male", "ambiguous", "unknown")
SEX_KNOWN = ("female", "male", "ambiguous")
HOUSE_COVARIATES = ("batch", "sex", "depth")
ALLOWED_DROP_REASONS = ("collinear_with_group", "not_measured", "constant", "incomplete")
DROP_REASON_RE = re.compile(
    r"^(collinear_with_group|not_measured|constant|incomplete)(?::\s*(\S.*))?$"
)


def _parse_numeric_covariate(
    series: pd.Series,
    col_name: str,
    sample_ids: pd.Series | None = None,
) -> pd.Series:
    """Parse a continuous covariate column into floats, keeping empty/NA cells as NaN and failing loudly on text or bool."""
    out = np.full(len(series), np.nan, dtype=float)
    for pos, val in enumerate(series.tolist()):
        if isinstance(val, (bool, np.bool_)):
            sid = f" for sample '{sample_ids.iloc[pos]}'" if sample_ids is not None else ""
            raise ValueError(f"samples_df column '{col_name}' must be numeric, got boolean {val!r}{sid}")
        if val is None or val is pd.NA or val is pd.NaT:
            continue
        if isinstance(val, (float, np.floating)) and np.isnan(val):
            continue
        if isinstance(val, str):
            stripped = val.strip()
            if stripped == "":
                continue
            try:
                num = float(stripped)
            except ValueError as exc:
                sid = f" for sample '{sample_ids.iloc[pos]}'" if sample_ids is not None else ""
                raise ValueError(f"samples_df column '{col_name}' has non-numeric value {val!r}{sid}") from exc
        else:
            try:
                num = float(val)
            except (TypeError, ValueError) as exc:
                sid = f" for sample '{sample_ids.iloc[pos]}'" if sample_ids is not None else ""
                raise ValueError(f"samples_df column '{col_name}' has non-numeric value {val!r}{sid}") from exc
        if not np.isfinite(num):
            sid = f" for sample '{sample_ids.iloc[pos]}'" if sample_ids is not None else ""
            raise ValueError(f"samples_df column '{col_name}' has non-finite value {val!r}{sid}")
        if col_name == "depth" and num < 0:
            sid = f" for sample '{sample_ids.iloc[pos]}'" if sample_ids is not None else ""
            raise ValueError(f"samples_df column '{col_name}' must be non-negative, got {val!r}{sid}")
        out[pos] = num
    return pd.Series(out, index=series.index, dtype=float)


def _parse_drop_reason(reason: Any, cid: str, cov: str) -> tuple[str, str]:
    """Validate a declared drop reason against the closed enum (`reason` or `reason: detail`)."""
    stripped = reason.strip()
    m = DROP_REASON_RE.match(stripped)
    if not m:
        raise ValueError(
            f"Contrast '{cid}': dropped_covariates['{cov}'] reason {stripped!r} must start with one of "
            f"{list(ALLOWED_DROP_REASONS)} (optionally followed by ': <detail>')"
        )
    return m.group(1), stripped


def _validate_dropped_covariates(cdoc: dict[str, Any]) -> dict[str, str]:
    """Validate contrast covariate declarations: forbid free `covariates` list and validate `dropped_covariates`."""
    if "covariates" in cdoc:
        raise ValueError(
            f"Contrast '{cdoc.get('contrast_id', '?')}' uses deprecated 'covariates' list; "
            "covariates are set by house rule (batch, sex, depth) and only 'dropped_covariates' may be declared"
        )
    raw = cdoc.get("dropped_covariates")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Contrast '{cdoc.get('contrast_id', '?')}': dropped_covariates must be a mapping")
    invalid = sorted(set(raw) - set(HOUSE_COVARIATES))
    if invalid:
        raise ValueError(
            f"Contrast '{cdoc.get('contrast_id', '?')}': invalid dropped_covariates {invalid}; "
            f"only {list(HOUSE_COVARIATES)} may be dropped"
        )
    cid = str(cdoc.get("contrast_id", "?"))
    cleaned: dict[str, str] = {}
    for cov, reason in raw.items():
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] must be a non-empty reason string"
            )
        _, normalized = _parse_drop_reason(reason, cid, cov)
        cleaned[cov] = normalized
    return cleaned


def _covariate_is_collinear_with_group(
    sub: pd.DataFrame,
    sub_g: pd.Series,
    case_str: str,
    cov: str,
    valid: pd.Series | None = None,
    *,
    base_cols: list[np.ndarray] | None = None,
) -> bool:
    if base_cols is not None:
        sub_v = sub if valid is None else sub.loc[valid]
        v_mask = None if valid is None else valid.to_numpy(dtype=bool)
        b_cols = [bc if v_mask is None else bc[v_mask] for bc in base_cols]
        mat = np.column_stack(b_cols + _design_cols_for_covariate(sub_v, cov))
        return bool(np.linalg.matrix_rank(mat) < mat.shape[1])
    if cov in ("batch", "sex"):
        s_g = sub_g if valid is None else sub_g.loc[valid]
        s_c = (sub[cov] if valid is None else sub.loc[valid, cov]).astype(str).str.strip()
        ct = pd.crosstab(s_g, s_c)
        return bool(ct.shape[0] >= 2 and ct.shape[1] >= 2 and (ct > 0).sum(axis=0).max() == 1)
    sub_v = sub if valid is None else sub.loc[valid]
    sg_v = sub_g if valid is None else sub_g.loc[valid]
    cols = [np.ones(len(sub_v), dtype=float), (sg_v == case_str).to_numpy(dtype=float)] + _design_cols_for_covariate(
        sub_v, cov
    )
    mat = np.column_stack(cols)
    return bool(np.linalg.matrix_rank(mat) < mat.shape[1])


def _verify_declared_drop(
    cid: str,
    gcol: str,
    cov: str,
    code: str,
    sub: pd.DataFrame,
    sub_g: pd.Series,
    case_str: str,
    *,
    col_present: bool,
    n_valid: int = 0,
    n_missing: int = 0,
    n_distinct: int = 0,
    valid: pd.Series | None = None,
    pcol: str | None = None,
    base_cols: list[np.ndarray] | None = None,
) -> None:
    if not col_present:
        if code != "not_measured":
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares '{code}', "
                f"but column '{cov}' is absent from samples_df (use 'not_measured')"
            )
        return
    if cov == gcol or (pcol is not None and cov == pcol):
        if code != "collinear_with_group":
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares '{code}', "
                f"but '{cov}' is the contrast group/predictor column (use 'collinear_with_group')"
            )
        return
    if code == "not_measured":
        if n_valid > 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'not_measured', "
                f"but {n_valid} of {len(sub)} contrast samples have valid '{cov}' values"
            )
    elif code == "incomplete":
        if n_valid == 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'incomplete', "
                f"but all values of '{cov}' are missing in contrast (use 'not_measured')"
            )
        if n_missing == 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'incomplete', "
                f"but '{cov}' is complete across all {len(sub)} contrast samples"
            )
    elif code == "constant":
        if n_valid == 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'constant', "
                f"but all values of '{cov}' are missing in contrast (use 'not_measured')"
            )
        if n_missing > 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'constant', "
                f"but '{cov}' is partly missing ({n_missing} of {len(sub)} missing; use 'incomplete')"
            )
        if n_distinct > 1:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'constant', "
                f"but '{cov}' has {n_distinct} distinct values in contrast"
            )
    elif code == "collinear_with_group":
        if n_valid == 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'collinear_with_group', "
                f"but all values of '{cov}' are missing in contrast (use 'not_measured')"
            )
        if n_missing > 0:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'collinear_with_group', "
                f"but '{cov}' is partly missing ({n_missing} of {len(sub)} missing; use 'incomplete')"
            )
        if n_distinct <= 1:
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'collinear_with_group', "
                f"but '{cov}' is constant in contrast (use 'constant')"
            )
        if not _covariate_is_collinear_with_group(sub, sub_g, case_str, cov, valid, base_cols=base_cols):
            raise ValueError(
                f"Contrast '{cid}': dropped_covariates['{cov}'] declares 'collinear_with_group', "
                f"but '{cov}' is estimable and not collinear with '{gcol}'"
            )


def resolve_contrast_covariates(
    meta: pd.DataFrame,
    cdoc: dict[str, Any],
    *,
    verify_declared: bool = True,
) -> tuple[list[str], dict[str, str], list[str]]:
    """Derive m1/m2 covariates (batch, sex, depth) by house rule on contrast samples.

    Returns ``(included, dropped, notes)`` where ``included`` preserves canonical house order,
    ``dropped`` maps excluded covariate names to their reason (declared or automatic), and
    ``notes`` holds ``design_note`` entries for declared drops and all-missing non-sex covariates.
    """
    cid = str(cdoc.get("contrast_id", "?"))
    gcol = cdoc["group_column"]
    declared_drops = _validate_dropped_covariates(cdoc)
    if cdoc.get("variable_type") in EXTENDED_VARIABLE_TYPES:
        sub, sub_g, case_str = select_contrast_subset(meta, cdoc)
        pcol: str | None = resolve_predictor_column(cdoc)
        base_cols: list[np.ndarray] | None = (
            primary_design_columns(sub, cdoc, scale_for_rank=True)[0] if not sub.empty else None
        )
    else:
        case_str, ref_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
        sub = meta[meta[gcol].astype(str).isin([case_str, ref_str])]
        sub_g = sub[gcol].astype(str)
        pcol = None
        base_cols = None
    n_total = len(sub)

    included: list[str] = []
    dropped: dict[str, str] = {}
    notes: list[str] = []

    for cov in HOUSE_COVARIATES:
        col_present = cov in sub.columns
        valid: pd.Series | None = None
        n_valid = 0
        n_missing = n_total
        n_distinct = 0
        if col_present and cov != gcol and (pcol is None or cov != pcol):
            if cov == "sex":
                valid = sub["sex"].isin(SEX_KNOWN)
                n_distinct = int(sub.loc[valid, "sex"].astype(str).nunique())
            elif cov == "batch":
                s = sub["batch"]
                valid = s.notna() & (s.astype(str).str.strip() != "")
                n_distinct = int(s.loc[valid].astype(str).str.strip().nunique())
            else:
                sids = sub["sample_id"] if "sample_id" in sub.columns else None
                vals = _parse_numeric_covariate(sub["depth"], "depth", sids)
                valid = vals.notna() & np.isfinite(vals)
                n_distinct = int(vals.loc[valid].nunique())
            n_valid = int(valid.sum())
            n_missing = n_total - n_valid

        if cov in declared_drops:
            code, reason = _parse_drop_reason(declared_drops[cov], cid, cov)
            if verify_declared:
                _verify_declared_drop(
                    cid,
                    gcol,
                    cov,
                    code,
                    sub,
                    sub_g,
                    case_str,
                    col_present=col_present,
                    n_valid=n_valid,
                    n_missing=n_missing,
                    n_distinct=n_distinct,
                    valid=valid,
                    pcol=pcol,
                    base_cols=base_cols,
                )
            dropped[cov] = reason
            notes.append(f"design_note[{cid}]: dropped_covariate ({cov}: {reason})")
            continue
        if not col_present:
            dropped[cov] = "not_measured: no column in sample table"
            continue
        if cov == gcol:
            dropped[cov] = f"collinear_with_group: is contrast group_column '{gcol}'"
            continue
        if pcol is not None and cov == pcol:
            dropped[cov] = f"collinear_with_group: is contrast predictor column '{pcol}'"
            continue

        if n_valid == 0:
            dropped[cov] = "not_measured: all values missing in contrast"
            if cov != "sex":
                notes.append(
                    f"design_note[{cid}]: {cov}_incomplete ({n_missing} of {n_total} case and reference samples "
                    f"have no valid {cov}; {cov} excluded from m1/m2)"
                )
        elif n_missing > 0:
            raise ValueError(
                f"Contrast '{cid}': house covariate '{cov}' is partly missing "
                f"({n_missing} of {n_total} case and reference samples have no valid {cov}); "
                f"complete the values or declare dropped_covariates['{cov}']: 'incomplete: <detail>'"
            )
        elif n_distinct <= 1:
            dropped[cov] = "constant: single unique value in contrast"
        else:
            included.append(cov)

    return included, dropped, notes


def _design_cols_for_covariate(sub: pd.DataFrame, cov: str) -> list[np.ndarray]:
    if cov == "depth":
        vals = _parse_numeric_covariate(sub["depth"], "depth").to_numpy(dtype=float)
        std = float(np.std(vals))
        return [(vals - float(np.mean(vals))) / std] if std > 0 else []
    levels = sorted(sub[cov].astype(str).str.strip().unique())
    return [(sub[cov].astype(str).str.strip() == lvl).to_numpy(dtype=float) for lvl in levels[1:]]


def _check_covariate_collinearity(
    sub: pd.DataFrame,
    sub_g: pd.Series,
    case_str: str,
    cid: str,
    gcol: str,
    included: list[str],
    *,
    base_cols: list[np.ndarray] | None = None,
) -> list[str]:
    """Check whether active house covariates are individually or jointly collinear with the contrast group."""
    flags: list[str] = []
    use_crosstab = base_cols is None
    if base_cols is None:
        base_cols = [np.ones(len(sub), dtype=float), (sub_g == case_str).to_numpy(dtype=float)]
    flagged_individual = False
    for cov in included:
        if use_crosstab and cov in ("batch", "sex"):
            ct = pd.crosstab(sub_g, sub[cov].astype(str).str.strip())
            if ct.shape[1] >= 2 and (ct > 0).sum(axis=0).max() == 1:
                flags.append(
                    f"design_flag[{cid}]: batch_collinear ({cov} is 100% confounded with {gcol}; m1/m2 covariates not_estimable)"
                )
                flagged_individual = True
        else:
            cols = base_cols + _design_cols_for_covariate(sub, cov)
            mat = np.column_stack(cols)
            if np.linalg.matrix_rank(mat) < mat.shape[1]:
                flags.append(
                    f"design_flag[{cid}]: batch_collinear ({cov} is 100% confounded with {gcol}; m1/m2 covariates not_estimable)"
                )
                flagged_individual = True
    if not flagged_individual and len(included) >= 2:
        all_cols = list(base_cols)
        for cov in included:
            all_cols.extend(_design_cols_for_covariate(sub, cov))
        mat = np.column_stack(all_cols)
        if np.linalg.matrix_rank(mat) < mat.shape[1]:
            flags.append(
                f"design_flag[{cid}]: batch_collinear ({', '.join(included)} are collinear with {gcol}; m1/m2 covariates not_estimable)"
            )
    return flags


def _not_run(not_run: list[str], sink: list[str], check: str, reason: str) -> None:
    """Record a check that did not run; `sink` is the errors list (blocks) or the flags list (flag only)."""
    entry = f"not_run: {check}: {reason}"
    not_run.append(entry)
    sink.append(entry)


def _read_yaml(path: Path, label: str) -> tuple[Any, str | None]:
    """(document, None), or (None, error) when the file is not a regular UTF-8 YAML file."""
    try:
        raw = read_regular_file(path)
        return yaml.safe_load(raw.decode("utf-8")), None
    except (ValueError, OSError, yaml.YAMLError, UnicodeDecodeError) as exc:
        return None, f"{label} is not readable YAML: {exc}"


def _report_unresolved(unresolved: list[str], not_run: list[str], flags: list[str]) -> None:
    if unresolved:
        _not_run(
            not_run, flags, "registry_id_check",
            f"{len(unresolved)} UNRESOLVED terms were not checked against the registry: {', '.join(unresolved)}",
        )


def _check_id_or_unresolved(
    reg: Registry,
    val: Any,
    field_label: str,
    errors: list[str],
    unresolved: list[str],
    expected_types: set[str] | None = None,
) -> None:
    if not isinstance(val, str):
        errors.append(f"{field_label} must be a registry ID string, got {val!r}")
        return
    if val.startswith("UNRESOLVED:"):
        unresolved.append(f"{field_label}={val}")
        return
    if not reg.exists(val, expected_types=expected_types):
        errors.append(f"Unknown or wrong-type Registry ID '{val}' in {field_label}")


def _validate_positive_number(val: Any, label: str, *, max_value: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise AdapterConfigError(f"{label} must be a positive number, got {val!r}")
    num = float(val)
    if not math.isfinite(num) or num <= 0:
        raise AdapterConfigError(f"{label} must be a positive finite number, got {val!r}")
    if max_value is not None and num > max_value:
        raise AdapterConfigError(f"{label} must be <= {max_value:g}, got {val!r}")
    return num


def _check_dataset_root_hijack(ddir: Path) -> str | None:
    for name in DISALLOWED_DATASET_ENTRIES:
        entry = ddir / name
        if entry.exists() or entry.is_symlink():
            return (
                f"Disallowed '{name}' entry inside dataset directory '{ddir.name}' "
                "(dataset folders cannot carry registry/, schema/, or hpc/)"
            )
    return None


def _find_enclosing_repo_root(start: Path) -> Path | None:
    cur = start.resolve()
    for candidate in dict.fromkeys([cur, *cur.parents]):
        if (candidate / "registry" / "seed_terms.yaml").exists() and (candidate / "schema").is_dir():
            return candidate
    return None


def _check_dataset_checkout_mismatch(ddir: Path, resolved_root: Path | None) -> str | None:
    """Refuse checking a dataset inside checkout A using limits/registry from another root when repo_root is omitted."""
    ds_root = _find_enclosing_repo_root(ddir.parent)
    if ds_root is None:
        return None
    if resolved_root is not None and (resolved_root == ds_root or resolved_root in ds_root.parents):
        return None
    cwd_root = _find_enclosing_repo_root(Path.cwd())
    has_ds_cfg = False
    try:
        os.lstat(ds_root / ADAPTER_CONFIG_RELPATH)
        has_ds_cfg = True
    except OSError:
        pass
    if cwd_root is not None and not has_ds_cfg:
        return None
    return (
        f"Refusing to check dataset '{ddir}' inside repository checkout '{ds_root}' "
        f"against root '{resolved_root}' (run from '{ds_root}' or pass repo_root explicitly "
        "so its hpc/config.yaml limits apply)"
    )


def _read_bounded_tail(path: Path, max_bytes: int = MAX_ADAPTER_STDERR_BYTES) -> str:
    """Read up to the last `max_bytes` bytes of a regular non-symlink log file, decoding safely."""
    try:
        st = os.lstat(path)
    except OSError:
        return ""
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return ""
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return ""
    with os.fdopen(fd, "rb") as fh:
        fstat = os.fstat(fh.fileno())
        if not stat.S_ISREG(fstat.st_mode):
            return ""
        if fstat.st_size > max_bytes:
            fh.seek(-max_bytes, os.SEEK_END)
        raw = fh.read(max_bytes)
    return raw.decode("utf-8", errors="replace")


def load_adapter_limits(
    repo_root: Path | None = None,
    *,
    timeout_seconds: float | None = None,
    max_memory_gb: float | None = None,
) -> AdapterLimits:
    """Read adapter resource limits from `hpc/config.yaml` with safe documented defaults only when absent.
    Unreadable, corrupt, symlinked, non-regular, or out-of-range config files and overrides fail loudly."""
    mem_gb = DEFAULT_ADAPTER_MEMORY_GB
    wall_min = DEFAULT_ADAPTER_WALLTIME_MINUTES
    source = "defaults"

    root: Path | None
    if repo_root is not None:
        root = Path(repo_root).resolve()
    else:
        try:
            root = find_repo_root()
        except FileNotFoundError:
            root = None

    if root is not None:
        hpc_dir = root / "hpc"
        cfg_path = root / ADAPTER_CONFIG_RELPATH
        try:
            hpc_st = os.lstat(hpc_dir)
        except FileNotFoundError:
            hpc_st = None
        if hpc_st is not None:
            if stat.S_ISLNK(hpc_st.st_mode):
                raise AdapterConfigError(f"Refusing {cfg_path}: symlink is not permitted")
            if not stat.S_ISDIR(hpc_st.st_mode):
                raise AdapterConfigError(f"Invalid {hpc_dir}: expected directory")

        try:
            cfg_st = os.lstat(cfg_path)
        except FileNotFoundError:
            cfg_st = None
        if cfg_st is not None:
            if stat.S_ISLNK(cfg_st.st_mode):
                raise AdapterConfigError(f"Refusing {cfg_path}: symlink is not permitted")
            if not stat.S_ISREG(cfg_st.st_mode):
                raise AdapterConfigError(f"Invalid {cfg_path}: not a regular file")
            raw_bytes: bytes | None = None
            try:
                raw_bytes = read_regular_file(cfg_path)
            except FileNotFoundError:
                source = "defaults"
            except (ValueError, OSError) as exc:
                raise AdapterConfigError(f"Unreadable or invalid {cfg_path}: {exc}") from exc
            if raw_bytes is not None:
                try:
                    doc = yaml.safe_load(raw_bytes.decode("utf-8"))
                except (UnicodeDecodeError, yaml.YAMLError) as exc:
                    raise AdapterConfigError(f"Corrupt {cfg_path}: {exc}") from exc
                if not isinstance(doc, dict):
                    raise AdapterConfigError(f"Invalid {cfg_path}: top-level YAML document must be a mapping")
                if "limits" in doc:
                    limits = doc["limits"]
                    if not isinstance(limits, dict):
                        raise AdapterConfigError(f"Invalid {cfg_path}: 'limits' must be a mapping")
                    if "max_memory_gb" in limits:
                        mem_gb = _validate_positive_number(
                            limits["max_memory_gb"],
                            "hpc/config.yaml limits.max_memory_gb",
                            max_value=MAX_ADAPTER_MEMORY_GB,
                        )
                    if "max_walltime_minutes" in limits:
                        wall_min = _validate_positive_number(
                            limits["max_walltime_minutes"],
                            "hpc/config.yaml limits.max_walltime_minutes",
                            max_value=MAX_ADAPTER_WALLTIME_MINUTES,
                        )
                    source = str(cfg_path)
                else:
                    source = f"{cfg_path} (defaults)"

    if timeout_seconds is not None:
        eff_timeout = _validate_positive_number(
            timeout_seconds, "timeout_seconds", max_value=MAX_ADAPTER_TIMEOUT_SECONDS
        )
        eff_wall_min = eff_timeout / 60.0
    else:
        eff_wall_min = wall_min
        eff_timeout = wall_min * 60.0

    if max_memory_gb is not None:
        eff_mem_gb = _validate_positive_number(max_memory_gb, "max_memory_gb", max_value=MAX_ADAPTER_MEMORY_GB)
    else:
        eff_mem_gb = mem_gb

    max_memory_bytes = int(eff_mem_gb * (1024 ** 3))
    if max_memory_bytes <= 0:
        raise AdapterConfigError(f"Effective memory limit {eff_mem_gb} GB is too small (< 1 byte)")

    return AdapterLimits(
        timeout_seconds=eff_timeout,
        max_memory_bytes=max_memory_bytes,
        max_memory_gb=eff_mem_gb,
        max_walltime_minutes=eff_wall_min,
        source=source,
    )


def _kill_process_group(pgid: int) -> None:
    if hasattr(os, "killpg"):
        try:
            os.killpg(pgid, signal.SIGKILL)
            return
        except ProcessLookupError:
            return
        except OSError:
            pass
    try:
        os.kill(pgid, signal.SIGKILL)
    except OSError:
        pass


def _get_child_subreaper() -> int | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        val = ctypes.c_int(0)
        if libc.prctl(_PR_GET_CHILD_SUBREAPER, ctypes.byref(val), 0, 0, 0) == 0:
            return int(val.value)
    except OSError:
        pass
    return None


def _set_child_subreaper(enable: bool) -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        return libc.prctl(_PR_SET_CHILD_SUBREAPER, 1 if enable else 0, 0, 0, 0) == 0
    except OSError:
        return False


@functools.lru_cache(maxsize=2)
def _probe_user_mount_namespace_cached(
    unshare_bin: str | None, true_bin: str | None, py_exe: str
) -> tuple[str, ...]:
    if not unshare_bin:
        return ()
    prefix = (unshare_bin, "-r", "--mount", "--")
    probe_cmd = [*prefix, true_bin] if true_bin else [*prefix, py_exe, "-I", "-c", "pass"]
    try:
        res = subprocess.run(
            probe_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    return prefix if res.returncode == 0 else ()


def _probe_user_mount_namespace() -> list[str] | None:
    """Return an unprivileged `unshare -r --mount --` prefix when supported, else None."""
    if not sys.platform.startswith("linux"):
        return None
    prefix = _probe_user_mount_namespace_cached(shutil.which("unshare"), shutil.which("true"), sys.executable)
    return list(prefix) if prefix else None


def _direct_children(root_pid: int) -> set[int]:
    """Return direct child PIDs (all states) of `root_pid` from Linux `/proc`."""
    if not sys.platform.startswith("linux") or not Path("/proc").is_dir():
        return set()
    fast = _direct_children_fast(root_pid)
    if fast is not None:
        return set(fast)
    out: set[int] = set()
    try:
        entries = list(os.scandir("/proc"))
    except OSError:
        return set()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                line = fh.read()
        except OSError:
            continue
        rparen = line.rfind(")")
        if rparen < 0:
            continue
        parts = line[rparen + 2 :].split()
        if len(parts) < 2:
            continue
        try:
            ppid = int(parts[1])
        except ValueError:
            continue
        if ppid == root_pid:
            out.add(pid)
    return out


def _cleanup_checker_descendants(sup_pid: int, pre_children: set[int]) -> list[int]:
    """Kill all surviving descendants under `sup_pid` or newly reparented to this checker; return live leftovers."""
    if not sys.platform.startswith("linux") or not Path("/proc").is_dir():
        return []
    checker_pid = os.getpid()

    def _fast_subtree(roots: list[int]) -> list[int] | None:
        queue = list(roots)
        seen: set[int] = set()
        found: list[int] = []
        used_fast = False
        while queue:
            cur = queue.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if cur != sup_pid:
                try:
                    with open(f"/proc/{cur}/stat", "r", encoding="utf-8", errors="replace") as fh:
                        line = fh.read()
                    rparen = line.rfind(")")
                    if rparen >= 0:
                        state = line[rparen + 2 :].split()[0]
                        if _is_live_proc(cur, state):
                            found.append(cur)
                except OSError:
                    pass
            children = _direct_children_fast(cur)
            if children is not None:
                used_fast = True
                for child in children:
                    if child not in seen:
                        try:
                            os.kill(child, signal.SIGSTOP)
                        except OSError:
                            pass
                        queue.append(child)
        return found if used_fast else None

    def _collect_targets() -> tuple[list[int], list[int]]:
        new_direct = sorted(_direct_children(checker_pid) - pre_children)
        fast_targets = _fast_subtree([sup_pid, *new_direct])
        if fast_targets is not None:
            return list(dict.fromkeys(fast_targets)), new_direct
        targets: list[int] = []
        for pid in [sup_pid, *new_direct]:
            targets.extend(_scan_proc_descendants(pid))
            if pid != sup_pid:
                try:
                    with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as fh:
                        line = fh.read()
                    rparen = line.rfind(")")
                    if rparen >= 0:
                        state = line[rparen + 2 :].split()[0]
                        if _is_live_proc(pid, state):
                            targets.append(pid)
                except OSError:
                    pass
        return list(dict.fromkeys(targets)), new_direct

    for _ in range(100):
        pids, new_direct = _collect_targets()
        if not pids:
            for p in new_direct:
                if p != sup_pid:
                    try:
                        os.waitpid(p, os.WNOHANG)
                    except ChildProcessError:
                        pass
            if not _scan_proc_descendants(sup_pid):
                break
        for pid in pids:
            try:
                os.kill(pid, signal.SIGSTOP)
            except OSError:
                pass
        pids_after, _ = _collect_targets()
        for pid in dict.fromkeys([*pids, *pids_after]):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for p in new_direct:
            if p != sup_pid:
                try:
                    os.waitpid(p, os.WNOHANG)
                except ChildProcessError:
                    pass
        remaining, _ = _collect_targets()
        if not remaining:
            break
        time.sleep(0.01)
    remaining, new_direct = _collect_targets()
    for p in new_direct:
        if p != sup_pid:
            try:
                os.waitpid(p, os.WNOHANG)
            except ChildProcessError:
                pass
    return remaining


def _read_pipe_capped(fd: int, max_bytes: int, timeout_seconds: float = 2.0) -> tuple[bytes, bool]:
    """Read up to `max_bytes` from `fd` with a wall deadline, closing `fd` if the deadline expires."""
    chunks: list[bytes] = []
    total = 0
    if hasattr(os, "set_blocking"):
        try:
            os.set_blocking(fd, False)
        except OSError:
            pass
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    with selectors.DefaultSelector() as sel:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return b"".join(chunks)[:max_bytes], total > max_bytes
            events = sel.select(timeout=remaining)
            if not events:
                try:
                    os.close(fd)
                except OSError:
                    pass
                return b"".join(chunks)[:max_bytes], total > max_bytes
            while True:
                try:
                    chunk = os.read(fd, min(16384, max_bytes + 1 - total))
                except BlockingIOError:
                    break
                except InterruptedError:
                    continue
                if not chunk:
                    return b"".join(chunks), False
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    return b"".join(chunks)[:max_bytes], True


def _build_adapter_env(work_dir: Path, tmp_dir: Path) -> dict[str, str]:
    clean_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(work_dir),
        "TMPDIR": str(tmp_dir),
        "TEMP": str(tmp_dir),
        "TMP": str(tmp_dir),
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "VECLIB_MAXIMUM_THREADS": "1",
        "NUMEXPR_NUM_THREADS": "1",
    }
    reg_idx = os.environ.get("A4B_REGISTRY_INDEX", "").strip()
    if reg_idx:
        clean_env["A4B_REGISTRY_INDEX"] = reg_idx
    max_mem_mb = os.environ.get("A4B_MAX_MEMORY_MB", "").strip()
    if max_mem_mb:
        clean_env["A4B_MAX_MEMORY_MB"] = max_mem_mb
    return clean_env


_PARQUET_PHYS_MIN_BYTES = {
    "BOOLEAN": 1,
    "INT32": 4,
    "FLOAT": 4,
    "INT64": 8,
    "DOUBLE": 8,
    "INT96": 12,
    "BYTE_ARRAY": 4,
    "FIXED_LEN_BYTE_ARRAY": 1,
}


def _arrow_array_decoded_bytes(arr: pa.Array) -> int:
    """Estimate materialized Arrow/pandas bytes for `arr` without expanding dictionary columns."""
    t = arr.type
    if pa.types.is_dictionary(t):
        d = arr.dictionary
        idx = arr.indices
        if (
            pa.types.is_string(d.type)
            or pa.types.is_large_string(d.type)
            or pa.types.is_binary(d.type)
            or pa.types.is_large_binary(d.type)
        ):
            lengths = pc.binary_length(d)
            data_bytes = int(pc.sum(pc.take(lengths, idx)).as_py() or 0)
            return data_bytes + len(idx) * 8
        bit_width = getattr(d.type, "bit_width", None)
        if isinstance(bit_width, int) and bit_width > 0:
            return len(idx) * max(1, bit_width // 8)
        return len(idx) * max(8, int(d.nbytes))
    if pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t):
        offsets_bytes = arr.offsets.nbytes if hasattr(arr, "offsets") else 0
        return offsets_bytes + _arrow_array_decoded_bytes(arr.flatten())
    if pa.types.is_map(t):
        offsets_bytes = arr.offsets.nbytes if hasattr(arr, "offsets") else 0
        return offsets_bytes + _arrow_array_decoded_bytes(arr.keys) + _arrow_array_decoded_bytes(arr.items)
    if pa.types.is_struct(t):
        return sum(_arrow_array_decoded_bytes(arr.field(i)) for i in range(t.num_fields))
    return int(arr.nbytes)


def _arrow_batch_decoded_bytes(batch: pa.RecordBatch) -> int:
    return sum(_arrow_array_decoded_bytes(col) for col in batch.columns)


def _undict_arrow_type(t: pa.DataType) -> pa.DataType:
    if pa.types.is_dictionary(t):
        return _undict_arrow_type(t.value_type)
    if pa.types.is_list(t):
        return pa.list_(_undict_arrow_type(t.value_type))
    if pa.types.is_large_list(t):
        return pa.large_list(_undict_arrow_type(t.value_type))
    if pa.types.is_fixed_size_list(t):
        return pa.list_(_undict_arrow_type(t.value_type), t.list_size)
    if pa.types.is_map(t):
        return pa.map_(_undict_arrow_type(t.key_type), _undict_arrow_type(t.item_type), keys_sorted=t.keys_sorted)
    if pa.types.is_struct(t):
        return pa.struct([(f.name, _undict_arrow_type(f.type)) for f in t])
    return t


def _decode_dictionary_columns(batch: pa.RecordBatch) -> pa.RecordBatch:
    arrays: list[pa.Array] = []
    fields: list[pa.Field] = []
    changed = False
    for field_meta, col in zip(batch.schema, batch.columns):
        target = _undict_arrow_type(col.type)
        if target != col.type:
            arrays.append(col.cast(target))
            fields.append(pa.field(field_meta.name, target, nullable=field_meta.nullable))
            changed = True
        else:
            arrays.append(col)
            fields.append(field_meta)
    return pa.RecordBatch.from_arrays(arrays, schema=pa.schema(fields)) if changed else batch


def _read_parquet_batches(pf: pq.ParquetFile, filename: str, *, max_ipc_bytes: int) -> pd.DataFrame:
    """Decode Parquet batches incrementally while capping decoded memory before and after `to_pandas`."""
    running_bytes = 0
    batches: list[pa.RecordBatch] = []
    single_df: pd.DataFrame | None = None
    if pf.num_row_groups > 0:
        for batch in pf.iter_batches(batch_size=256, use_threads=False):
            pre_bytes = _arrow_batch_decoded_bytes(batch)
            running_bytes += pre_bytes
            decoded_batch = None
            df_chunk = None
            for stage in (0, 1):
                if running_bytes > max_ipc_bytes:
                    if df_chunk is not None:
                        del df_chunk
                    raise AdapterExecutionError(
                        f"Adapter output {filename} decoded memory ({running_bytes} bytes) exceeds cap of {max_ipc_bytes} bytes",
                        kind="invalid_output",
                    )
                if stage == 0:
                    decoded_batch = _decode_dictionary_columns(batch)
                    df_chunk = decoded_batch.to_pandas(ignore_metadata=True)
                    actual_bytes = max(pre_bytes, int(df_chunk.memory_usage(index=False, deep=True).sum()))
                    if actual_bytes > pre_bytes:
                        running_bytes += actual_bytes - pre_bytes
            assert decoded_batch is not None and df_chunk is not None
            batches.append(decoded_batch)
            if len(batches) == 1:
                single_df = df_chunk
            else:
                single_df = None
                del df_chunk
    if single_df is not None:
        return single_df
    if not batches:
        empty_schema = pa.schema(
            [pa.field(f.name, _undict_arrow_type(f.type), nullable=f.nullable) for f in pf.schema_arrow]
        )
        return empty_schema.empty_table().to_pandas(ignore_metadata=True)
    return pa.Table.from_batches(batches).to_pandas(ignore_metadata=True)


def _read_ipc_frame(ipc_dir: Path, filename: str, info: dict[str, Any], *, max_ipc_bytes: int) -> pd.DataFrame:
    try:
        data = _read_untrusted_file(ipc_dir / filename, f"adapter output {filename}", max_bytes=max_ipc_bytes)
    except ValueError as exc:
        if "exceeds size cap" in str(exc):
            raise AdapterExecutionError(
                f"Adapter output {filename} is oversized, exceeding cap of {max_ipc_bytes} bytes",
                kind="invalid_output",
            ) from exc
        raise
    try:
        pf_meta = pq.ParquetFile(pa.BufferReader(data))
        pq_meta = pf_meta.metadata
        if pq_meta is None:
            raise AdapterExecutionError(f"Adapter output {filename} has no Parquet metadata", kind="invalid_output")
        for field in pf_meta.schema_arrow:
            ftype = field.type.value_type if pa.types.is_dictionary(field.type) else field.type
            if pa.types.is_nested(ftype):
                raise AdapterExecutionError(
                    f"Adapter output {filename} contains unsupported nested column {field.name!r} ({field.type})",
                    kind="invalid_output",
                )
        for col_idx in range(pq_meta.num_columns):
            col_schema = pq_meta.schema.column(col_idx)
            if col_schema.max_repetition_level > 0 or col_schema.max_definition_level > 1:
                raise AdapterExecutionError(
                    f"Adapter output {filename} contains unsupported nested Parquet column {col_schema.path!r}",
                    kind="invalid_output",
                )
        total_uncompressed = 0
        leaf_min_bytes = 0
        max_flba_len = 0
        total_rg_rows = 0
        for rg_idx in range(pq_meta.num_row_groups):
            rg = pq_meta.row_group(rg_idx)
            if rg.num_columns != pq_meta.num_columns:
                raise AdapterExecutionError(
                    f"Adapter output {filename} has mismatched row-group column count",
                    kind="invalid_output",
                )
            total_rg_rows += int(rg.num_rows)
            total_uncompressed += rg.total_byte_size
            for col_idx in range(rg.num_columns):
                col = rg.column(col_idx)
                total_uncompressed = max(total_uncompressed, col.total_uncompressed_size)
                phys_min = _PARQUET_PHYS_MIN_BYTES.get(col.physical_type, 1)
                if col.physical_type == "FIXED_LEN_BYTE_ARRAY":
                    col_len = max(1, int(pq_meta.schema.column(col_idx).length))
                    phys_min = max(phys_min, col_len)
                    max_flba_len = max(max_flba_len, col_len)
                leaf_min_bytes += int(col.num_values) * phys_min
        n_rows = int(pq_meta.num_rows)
        if total_rg_rows != n_rows:
            raise AdapterExecutionError(
                f"Adapter output {filename} has inconsistent row count ({n_rows} vs row groups {total_rg_rows})",
                kind="invalid_output",
            )
        n_cols = int(pq_meta.num_columns)
        est_dense_bytes = max(n_rows * max(n_cols, 1) * 8, leaf_min_bytes)
        if total_uncompressed > max_ipc_bytes or est_dense_bytes > max_ipc_bytes:
            raise AdapterExecutionError(
                f"Adapter output {filename} expands to {max(total_uncompressed, est_dense_bytes)} bytes "
                f"({n_rows}x{n_cols}), exceeding cap of {max_ipc_bytes} bytes",
                kind="invalid_output",
            )
        if max_flba_len > 4096 and max_flba_len * 256 > max_ipc_bytes:
            raise AdapterExecutionError(
                f"Adapter output {filename} fixed-width column ({max_flba_len} bytes/value) exceeds single-batch cap of {max_ipc_bytes} bytes",
                kind="invalid_output",
            )
        if n_rows == 0 and pq_meta.num_row_groups == 0:
            df = pf_meta.read().to_pandas(ignore_metadata=True)
        else:
            leaf_paths = [pq_meta.schema.column(k).path for k in range(pq_meta.num_columns)]
            pf = pq.ParquetFile(pa.BufferReader(data), read_dictionary=leaf_paths)
            df = _read_parquet_batches(pf, filename, max_ipc_bytes=max_ipc_bytes)
    except AdapterExecutionError:
        raise
    except (pa.ArrowException, OSError) as exc:
        raise AdapterExecutionError(
            f"Adapter output {filename} is not readable Parquet: {exc}",
            kind="invalid_output",
        ) from exc
    if info.get("preserve_index"):
        idx_col = info.get("index_col")
        if not isinstance(idx_col, str) or idx_col not in df.columns:
            raise AdapterExecutionError(
                f"Adapter output {filename} is missing serialized index column {idx_col!r}",
                kind="invalid_output",
            )
        df = df.set_index(idx_col)
        df.index.name = info.get("index_name")
    return df


def _execute_adapter(
    parse_py: Path,
    input_dir: Path,
    *,
    repo_root: Path | None = None,
    timeout_seconds: float | None = None,
    max_memory_gb: float | None = None,
    containment_info: dict[str, Any] | None = None,
    reader_reports: list[dict[str, Any]] | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Execute `parse.py` inside a supervised `python -I` subprocess with full process-tree and memory bounds."""
    ds_dir_raw = parse_py.parent
    hijack_err = _check_dataset_root_hijack(ds_dir_raw)
    if hijack_err:
        raise AdapterExecutionError(hijack_err, kind="startup_error")

    if repo_root is not None:
        root: Path | None = Path(repo_root).resolve()
    else:
        try:
            root = find_repo_root(None)
        except FileNotFoundError:
            root = None
    ds_resolved = ds_dir_raw.resolve()
    if root is not None and (root == ds_resolved or ds_resolved in root.parents):
        raise AdapterExecutionError(
            f"Dataset directory '{ds_resolved}' cannot act as repository root '{root}'",
            kind="startup_error",
        )
    if repo_root is None:
        mismatch_err = _check_dataset_checkout_mismatch(ds_resolved, root)
        if mismatch_err:
            raise AdapterExecutionError(mismatch_err, kind="startup_error")
    limits = load_adapter_limits(root, timeout_seconds=timeout_seconds, max_memory_gb=max_memory_gb)

    try:
        read_regular_file(parse_py)
    except FileNotFoundError as exc:
        raise AdapterExecutionError(f"Missing adapter file: {parse_py}", kind="startup_error") from exc
    except ValueError as exc:
        if parse_py.is_symlink() or "is a symlink" in str(exc):
            raise AdapterExecutionError(f"Refusing parse.py that is a symlink: {parse_py}", kind="symlink") from exc
        raise AdapterExecutionError(f"Refusing non-regular adapter file: {parse_py}", kind="startup_error") from exc
    except OSError as exc:
        raise AdapterExecutionError(f"Cannot open adapter file {parse_py}: {exc}", kind="startup_error") from exc

    try:
        in_st = os.lstat(input_dir)
    except FileNotFoundError as exc:
        raise AdapterExecutionError(f"Missing input_dir: {input_dir}", kind="startup_error") from exc
    except OSError as exc:
        raise AdapterExecutionError(f"Cannot stat input_dir {input_dir}: {exc}", kind="startup_error") from exc
    if stat.S_ISLNK(in_st.st_mode):
        raise AdapterExecutionError(f"Refusing input_dir that is a symlink: {input_dir}", kind="symlink")
    if not stat.S_ISDIR(in_st.st_mode):
        raise AdapterExecutionError(f"Invalid input_dir (not a directory): {input_dir}", kind="startup_error")

    supervisor_path = Path(__file__).resolve().with_name("_adapter_supervisor.py")
    runner_path = Path(__file__).resolve().with_name("_adapter_runner.py")
    src_dir = Path(__file__).resolve().parents[1]
    max_fsize_bytes = max(512 * 1024 * 1024, min(limits.max_memory_bytes, 2 * 1024 ** 3))
    max_ipc_bytes = max(64 * 1024 * 1024, min(limits.max_memory_bytes // 2, 1024 ** 3))

    with tempfile.TemporaryDirectory(prefix="a4b_adapter_") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        os.chmod(tmp_root, 0o700)
        sup_dir = tmp_root / "sup"
        ipc_dir = tmp_root / "ipc"
        work_dir = tmp_root / "work"
        sub_tmp = tmp_root / "tmp"
        for d in (sup_dir, ipc_dir, work_dir, sub_tmp):
            d.mkdir(mode=0o700)

        runner_cwd = work_dir
        if not (src_dir.parent / "registry" / "seed_terms.yaml").exists() and root is not None:
            runner_cwd = Path(root).resolve()

        sup_err_path = sup_dir / "sup_stderr.log"
        stderr_log_path = sup_dir / "stderr.log"
        clean_env = _build_adapter_env(work_dir, sub_tmp)
        user_mount_prefix = _probe_user_mount_namespace()
        if user_mount_prefix is not None:
            clean_env["A4B_SUP_USERNS"] = "1"
            cur_tasks = _count_uid_tasks()
            if cur_tasks is not None:
                clean_env["A4B_SUP_MAX_NPROC"] = str(max(cur_tasks + 256, 256))
        if containment_info is not None:
            containment_info.update(
                {
                    "user_mount_ns": user_mount_prefix is not None,
                    "private_devshm": False,
                    "subreaper_active": False,
                }
            )
        runner_cmd = [
            sys.executable,
            "-I",
            str(runner_path),
            str(src_dir),
            str(parse_py),
            str(input_dir),
            str(ipc_dir),
        ]

        prev_subreaper = _get_child_subreaper()
        subreaper_set = _set_child_subreaper(True)
        if sys.platform.startswith("linux") and not subreaper_set:
            raise AdapterExecutionError(
                "Process-tree containment unavailable: PR_SET_CHILD_SUBREAPER failed on checker",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
            )
        if containment_info is not None:
            containment_info["subreaper_active"] = bool(subreaper_set)
        pre_children = _direct_children(os.getpid())
        r_fd, w_fd = os.pipe()
        if hasattr(fcntl, "F_SETPIPE_SZ"):
            try:
                fcntl.fcntl(r_fd, fcntl.F_SETPIPE_SZ, 262144)
            except OSError:
                pass
        sup_proc: subprocess.Popen[bytes] | None = None
        sup_pgid: int | None = None
        leftover_pids: list[int] = []
        timed_out_by_backstop = False
        sup_meta_bytes = b""
        sup_meta_too_large = False
        sup_cmd = [
            *(user_mount_prefix or []),
            sys.executable,
            "-I",
            str(supervisor_path),
            str(w_fd),
            str(limits.timeout_seconds),
            str(limits.max_memory_bytes),
            str(max_fsize_bytes),
            str(stderr_log_path),
            str(runner_cwd),
            *runner_cmd,
        ]
        try:
            try:
                try:
                    with open(sup_err_path, "wb") as sup_err_fh:
                        sup_proc = subprocess.Popen(
                            sup_cmd,
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL,
                            stderr=sup_err_fh,
                            cwd=str(sup_dir),
                            env=clean_env,
                            pass_fds=(w_fd,),
                            start_new_session=True,
                        )
                    sup_pgid = sup_proc.pid
                finally:
                    os.close(w_fd)

                try:
                    sup_proc.wait(timeout=limits.timeout_seconds + 15.0)
                except subprocess.TimeoutExpired:
                    timed_out_by_backstop = True
                    if sup_pgid is not None:
                        _kill_process_group(sup_pgid)
                    sup_proc.wait()
            finally:
                if sup_proc is not None:
                    if sup_proc.poll() is None and sup_pgid is not None:
                        _kill_process_group(sup_pgid)
                        try:
                            sup_proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            try:
                                sup_proc.kill()
                            except OSError:
                                pass
                            sup_proc.wait()
                    leftover_pids = _cleanup_checker_descendants(sup_proc.pid, pre_children)
                if subreaper_set and prev_subreaper is not None:
                    _set_child_subreaper(bool(prev_subreaper))

            if not timed_out_by_backstop:
                sup_meta_bytes, sup_meta_too_large = _read_pipe_capped(r_fd, MAX_ADAPTER_META_BYTES)
        finally:
            try:
                os.close(r_fd)
            except OSError:
                pass

        stderr_tail = _read_bounded_tail(stderr_log_path)
        if timed_out_by_backstop:
            raise AdapterExecutionError(
                f"Adapter exceeded wall-clock timeout of {limits.timeout_seconds:g}s",
                kind="timeout",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )

        assert sup_proc is not None
        if sup_proc.returncode != 0:
            sup_err_tail = _read_bounded_tail(sup_err_path)
            raise AdapterExecutionError(
                f"Adapter supervisor failed (exit code {sup_proc.returncode}): {sup_err_tail or 'non-zero supervisor exit'}",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                returncode=sup_proc.returncode,
                stderr=stderr_tail or sup_err_tail,
            )

        if leftover_pids:
            raise AdapterExecutionError(
                f"Adapter descendant processes remained alive after cleanup: {leftover_pids}",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )

        if sup_meta_too_large:
            raise AdapterExecutionError(
                f"Adapter supervisor telemetry exceeded cap of {MAX_ADAPTER_META_BYTES} bytes",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )
        if not sup_meta_bytes:
            sup_err_tail = _read_bounded_tail(sup_err_path)
            raise AdapterExecutionError(
                f"Adapter supervisor exited without telemetry: {sup_err_tail or 'empty supervisor pipe'}",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                returncode=sup_proc.returncode,
                stderr=stderr_tail or sup_err_tail,
            )
        try:
            sup_meta = json.loads(sup_meta_bytes.decode("utf-8"), parse_constant=_reject_nonfinite_json_constant)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            raise AdapterExecutionError(
                f"Malformed adapter supervisor metadata: {exc}",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            ) from exc

        if not isinstance(sup_meta, dict):
            raise AdapterExecutionError(
                "Malformed adapter supervisor metadata: expected JSON object",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )

        if containment_info is not None:
            if isinstance(sup_meta.get("user_mount_ns"), bool):
                containment_info["user_mount_ns"] = sup_meta["user_mount_ns"]
            if isinstance(sup_meta.get("private_devshm"), bool):
                containment_info["private_devshm"] = sup_meta["private_devshm"]

        timed_out_val = sup_meta.get("timed_out")
        tree_oom_val = sup_meta.get("tree_oom")
        tree_rss_val = sup_meta.get("tree_rss_bytes")
        runner_rc = sup_meta.get("returncode")
        containment_err = sup_meta.get("containment_error")
        if (
            not isinstance(timed_out_val, bool)
            or not isinstance(tree_oom_val, bool)
            or isinstance(tree_rss_val, bool)
            or not isinstance(tree_rss_val, int)
            or tree_rss_val < 0
            or (runner_rc is not None and (isinstance(runner_rc, bool) or not isinstance(runner_rc, int)))
            or (containment_err is not None and (not isinstance(containment_err, str) or not containment_err))
        ):
            raise AdapterExecutionError(
                "Malformed adapter supervisor metadata: invalid field types",
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )

        if containment_err is not None:
            raise AdapterExecutionError(
                containment_err,
                kind="startup_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                returncode=runner_rc,
                stderr=stderr_tail,
            )

        if timed_out_val:
            raise AdapterExecutionError(
                f"Adapter exceeded wall-clock timeout of {limits.timeout_seconds:g}s",
                kind="timeout",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )
        if tree_oom_val:
            rss_mb = tree_rss_val / (1024 * 1024)
            raise AdapterExecutionError(
                f"Adapter process tree exceeded memory limit ({limits.max_memory_gb:g} GB; observed {rss_mb:.1f} MiB)",
                kind="oom",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                stderr=stderr_tail,
            )

        _require_real_dir(ipc_dir)
        meta: dict[str, Any] = {}
        meta_path = ipc_dir / "meta.json"
        if meta_path.exists() or meta_path.is_symlink():
            try:
                meta_bytes = _read_untrusted_file(
                    meta_path, "adapter metadata meta.json", max_bytes=MAX_ADAPTER_META_BYTES
                )
            except ValueError as exc:
                raise AdapterExecutionError(
                    str(exc),
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                ) from exc
            try:
                loaded_meta = json.loads(meta_bytes.decode("utf-8"), parse_constant=_reject_nonfinite_json_constant)
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                raise AdapterExecutionError(
                    f"Malformed adapter metadata meta.json: {exc}",
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                ) from exc
            if not isinstance(loaded_meta, dict):
                raise AdapterExecutionError(
                    "Malformed adapter metadata meta.json: expected object",
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                )
            meta = loaded_meta

        if runner_rc != 0 or not meta.get("ok"):
            sig_num = -runner_rc if isinstance(runner_rc, int) and runner_rc < 0 else None
            err_detail = str(meta.get("error") or "").strip()
            if not err_detail and stderr_tail.strip():
                err_detail = stderr_tail.strip().splitlines()[-1]
            combined_err = f"{err_detail}\n{stderr_tail}"
            err_type = meta.get("error_type")
            is_oom = (
                err_type == "oom"
                or sig_num in (signal.SIGKILL, signal.SIGABRT)
                or any(marker in combined_err for marker in _OOM_STDERR_MARKERS)
            )
            if is_oom:
                raise AdapterExecutionError(
                    f"Adapter exceeded memory limit ({limits.max_memory_gb:g} GB) or ran out of memory "
                    f"(exit code {runner_rc}): {err_detail or 'memory allocation failed'}",
                    kind="oom",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    signal_num=sig_num,
                    stderr=stderr_tail,
                )
            if err_type == "invalid_output":
                raise AdapterExecutionError(
                    err_detail or "Adapter produced invalid output",
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    signal_num=sig_num,
                    stderr=stderr_tail,
                )
            if err_type == "symlink":
                raise AdapterExecutionError(
                    err_detail or "Adapter symlink check failed",
                    kind="symlink",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    signal_num=sig_num,
                    stderr=stderr_tail,
                )
            raise AdapterExecutionError(
                f"Adapter exited with code {runner_rc}: {err_detail or 'non-zero exit'}",
                kind="exit_error",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                returncode=runner_rc,
                signal_num=sig_num,
                stderr=stderr_tail,
            )

        samples_info = meta.get("samples")
        matrix_info = meta.get("matrix")
        if not isinstance(samples_info, dict) or not isinstance(matrix_info, dict):
            raise AdapterExecutionError(
                "Adapter metadata missing samples/matrix descriptors",
                kind="invalid_output",
                timeout_seconds=limits.timeout_seconds,
                max_memory_bytes=limits.max_memory_bytes,
                returncode=runner_rc,
                stderr=stderr_tail,
            )
        samples_df = _read_ipc_frame(ipc_dir, "samples.parquet", samples_info, max_ipc_bytes=max_ipc_bytes)
        if "survival_metadata" in samples_info:
            surv_meta = samples_info["survival_metadata"]
            if not isinstance(surv_meta, dict):
                raise AdapterExecutionError(
                    "Malformed adapter metadata meta.json: samples.survival_metadata must be an object",
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                )
            samples_df.attrs["survival_metadata"] = surv_meta
        matrix_df = _read_ipc_frame(ipc_dir, "matrix.parquet", matrix_info, max_ipc_bytes=max_ipc_bytes)
        reports_file = meta.get("reader_reports_file")
        if reports_file is not None:
            if reports_file != "reader_reports.json":
                raise AdapterExecutionError(
                    "Malformed adapter metadata meta.json: invalid reader_reports_file",
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                )
            try:
                reports_bytes = _read_untrusted_file(
                    ipc_dir / "reader_reports.json", "adapter reader reports", max_bytes=max_ipc_bytes
                )
            except ValueError as exc:
                raise AdapterExecutionError(
                    str(exc),
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                ) from exc
            try:
                loaded_reports = _validate_reader_reports(
                    json.loads(reports_bytes.decode("utf-8"), parse_constant=_reject_nonfinite_json_constant)
                )
            except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
                raise AdapterExecutionError(
                    f"Malformed adapter reader_reports.json: {exc}",
                    kind="invalid_output",
                    timeout_seconds=limits.timeout_seconds,
                    max_memory_bytes=limits.max_memory_bytes,
                    returncode=runner_rc,
                    stderr=stderr_tail,
                ) from exc
            if reader_reports is not None:
                reader_reports.extend(loaded_reports)
        return samples_df, matrix_df


def _detect_undeclared_technical_replicates(
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    declared_scale: str,
    group_col: str,
) -> tuple[list[str], str | None]:
    """Catch technical sub-libraries falsely declared as independent biological replicates (e.g. N=20 instead of 10).
    Returns (errors, reason the dispersion clone detector did not run, or None when it ran)."""
    errs: list[str] = []

    # 1. Sample-ID stem check (e.g. M01_L1 and M01_L2 given distinct replicate_unit_id values)
    stems = samples_df["sample_id"].astype(str).map(lambda s: TECH_SUFFIX_RE.sub("", s))
    if (stems != samples_df["sample_id"].astype(str)).any():
        tmp = samples_df.assign(_stem=stems)
        for stem, grp in tmp.groupby("_stem"):
            if len(grp) > 1 and grp["replicate_unit_id"].nunique() > 1:
                errs.append(
                    f"Undeclared technical replicates: samples {list(grp['sample_id'])} share technical stem '{stem}' "
                    f"but claim distinct replicate_unit_ids {list(grp['replicate_unit_id'])}"
                )
                return errs, None

    # 2. Expression dispersion clone detector (catches disguised/renamed technical duplicates on count data)
    if declared_scale != "raw_counts":
        return errs, f"declared_scale is '{declared_scale}'; the dispersion test runs only on raw_counts"
    if samples_df["replicate_unit_id"].nunique() != len(samples_df):
        return errs, "some samples share a replicate_unit_id; the dispersion test runs only when every sample is its own unit"
    if len(samples_df) < 6:
        return errs, f"{len(samples_df)} samples; the dispersion test needs at least 6"
    s_ids = list(samples_df["sample_id"])
    mat = matrix_df[s_ids].to_numpy(dtype=float)
    # Normalize by column totals to compare Poisson vs biological dispersion
    totals = mat.sum(axis=0)
    mean_tot = np.mean(totals)
    if not (np.isfinite(mean_tot) and mean_tot > 0 and np.isfinite(totals).all() and (totals > 0).all()):
        return errs, "a sample has a zero or missing total count"
    norm_mat = mat * (mean_tot / totals[None, :])
    well_expr = norm_mat.mean(axis=1) >= 25.0
    if well_expr.sum() < 15:
        return errs, f"{int(well_expr.sum())} features with mean normalised count >= 25; the dispersion test needs at least 15"
    sub_mat = norm_mat[well_expr]
    rep_map = dict(zip(samples_df["sample_id"], samples_df["replicate_unit_id"]))
    grp_map = dict(zip(samples_df["sample_id"], samples_df[group_col])) if group_col in samples_df.columns else {}

    within_group_fano: list[tuple[float, str, str]] = []
    for i in range(len(s_ids)):
        for j in range(i + 1, len(s_ids)):
            si, sj = s_ids[i], s_ids[j]
            if rep_map[si] == rep_map[sj]:
                continue
            if grp_map and grp_map[si] != grp_map[sj]:
                continue
            denom = sub_mat[:, i] + sub_mat[:, j]
            valid = denom > 10.0
            if valid.sum() >= 10:
                # Under Poisson technical re-sequencing of one sample, (x_i - x_j)^2 / (x_i + x_j) ~ chi2_1 (median ~ 0.45)
                fano_ij = float(np.median(((sub_mat[valid, i] - sub_mat[valid, j]) ** 2) / denom[valid]))
                within_group_fano.append((fano_ij, si, sj))

    if len(within_group_fano) < 6:
        return errs, f"{len(within_group_fano)} within-group sample pairs with at least 10 usable features; the dispersion test needs at least 6"
    all_fanos = [x[0] for x in within_group_fano]
    median_bio_fano = float(np.median(all_fanos))
    if median_bio_fano <= 2.5:
        return errs, f"cohort median pairwise dispersion is {median_bio_fano:.2f}; clones are called only when it exceeds 2.5"
    clone_pairs = [(si, sj, f) for f, si, sj in within_group_fano if f < 1.15]
    if clone_pairs:
        ex_i, ex_j, ex_f = clone_pairs[0]
        errs.append(
            f"Suspected undeclared technical replicates / duplicate libraries: {len(clone_pairs)} sample pairs "
            f"(e.g., {ex_i} & {ex_j}, pairwise Poisson dispersion={ex_f:.2f} vs cohort median={median_bio_fano:.2f}) "
            "are declared as independent biological replicates"
        )
    return errs, None


def _is_rebound(fn: ast.FunctionDef, name: str) -> bool:
    """True when `name` is assigned, deleted, imported, defined or taken as another parameter anywhere in `fn`."""
    first = (fn.args.posonlyargs + fn.args.args)[0]
    for n in ast.walk(fn):
        if (
            (isinstance(n, ast.Name) and n.id == name and isinstance(n.ctx, (ast.Store, ast.Del)))
            or (isinstance(n, ast.arg) and n.arg == name and n is not first)
            or (isinstance(n, (ast.ExceptHandler, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name)
            or (isinstance(n, ast.alias) and (n.asname or n.name.split(".")[0]) == name)
            or (isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name == name)
            or (isinstance(n, ast.MatchMapping) and n.rest == name)
        ):
            return True
    return False


def _undeclared_reads(parse_py: Path, manifest: dict[str, Any], *, source: str | None = None) -> list[str]:
    """Every sdk reader (read_tsv, read_csv, read_excel, read_10x_*) call in parse.py is direct, without * or **, passes
    load_dataset's own first parameter unchanged as the folder, and names as a string literal every file listed in
    manifest sources, so each file the adapter reads through the sdk is pinned by sha256 and checked to exist without
    running parse.py. A read_excel call also gives its sheet and cell range literally, matching a `sheets` entry of that
    source, and `header`, when given, as the literal True or False. Other ways of reading a file are the AST lint's job,
    not this check's."""
    sources = {src["local_name"]: src for src in manifest.get("sources", [])}
    text = source if source is not None else read_regular_file(parse_py).decode("utf-8")
    tree = ast.parse(text)
    top_level_ids = {id(stmt) for stmt in tree.body}
    alias_targets: dict[str, set[str]] = {}
    alias_lines: dict[str, list[int]] = {}
    other_bindings: dict[str, int] = {}
    errors: list[str] = []

    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                local = a.asname or a.name
                if a.name in SDK_READER_PARAMS:
                    alias_targets.setdefault(local, set()).add(a.name)
                    alias_lines.setdefault(local, []).append(n.lineno)
                    if id(n) not in top_level_ids:
                        errors.append(
                            f"Line {n.lineno}: import of a4b.sdk reader '{a.name}' must be at module top level"
                        )
                else:
                    other_bindings.setdefault(local, n.lineno)
        elif isinstance(n, ast.Import):
            for a in n.names:
                local = a.asname or a.name.split(".")[0]
                other_bindings.setdefault(local, n.lineno)

    rebound_names: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            rebound_names.add(n.id)
        elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)) and n.name:
            rebound_names.add(n.name)
        elif isinstance(n, ast.arg):
            rebound_names.add(n.arg)

    aliases: dict[str, str] = {}
    for local, targets in sorted(alias_targets.items()):
        lines = alias_lines[local]
        if len(targets) > 1 or len(lines) > 1 or local in other_bindings:
            errors.append(
                f"Line {lines[-1]}: conflicting or duplicate alias '{local}' for a4b.sdk reader ({sorted(targets)})"
            )
            continue
        if local in rebound_names:
            errors.append(f"Line {lines[0]}: a4b.sdk reader alias '{local}' must not be reassigned or shadowed")
            continue
        target = next(iter(targets))
        if local != target:
            aliases[local] = target

    calls = {id(n.func): n for n in ast.walk(tree) if isinstance(n, ast.Call)}
    load_fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_dataset"), None)
    folder = None
    in_load_fn: set[int] = set()
    if load_fn is None or not (load_fn.args.posonlyargs + load_fn.args.args):
        errors.append("parse.py must define a module-level load_dataset(input_dir), whose folder parameter the reads must use")
    else:
        folder = (load_fn.args.posonlyargs + load_fn.args.args)[0].arg
        in_load_fn = {id(n) for n in ast.walk(load_fn)}
        if load_fn.decorator_list or any(isinstance(n, ast.Name) and n.id == "load_dataset" for n in ast.walk(tree)):
            errors.append("parse.py must not decorate, call, reference or reassign load_dataset, so its folder argument stays the one given")
        if _is_rebound(load_fn, folder):
            errors.append(f"load_dataset's parameter '{folder}' must not be reassigned, so the reads cannot leave the input folder")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in SDK_READER_PARAMS:
            reader = node.attr
        elif isinstance(node, ast.Name) and (node.id in SDK_READER_PARAMS or node.id in aliases):
            reader = aliases.get(node.id, node.id)
        else:
            continue
        call = calls.get(id(node))
        if call is None:
            errors.append(f"Line {node.lineno}: {reader} may only be called directly, not assigned or passed")
            continue
        params = SDK_READER_PARAMS[reader]
        if len(call.args) > len(params) or any(isinstance(a, ast.Starred) for a in call.args) or any(kw.arg is None for kw in call.keywords):
            errors.append(f"Line {node.lineno}: {reader} takes ({', '.join(params)}) without * or **")
            continue
        args: dict[str, ast.expr] = dict(zip(params, call.args))
        seen_kw: set[str] = set()
        dup_kw: list[str] = []
        for kw in call.keywords:
            if kw.arg in args or kw.arg in seen_kw:
                dup_kw.append(kw.arg)
            elif kw.arg is not None:
                seen_kw.add(kw.arg)
        if dup_kw:
            errors.append(f"Line {node.lineno}: {reader} received duplicate argument(s) {dup_kw}")
            continue
        args.update({kw.arg: kw.value for kw in call.keywords})
        folder_arg = args.get("input_dir")
        if folder is not None and not (isinstance(folder_arg, ast.Name) and folder_arg.id == folder and id(call) in in_load_fn):
            errors.append(
                f"Line {node.lineno}: {reader} input_dir must be load_dataset's own first parameter '{folder}', passed "
                "unchanged, so the file read is the one pinned in manifest.yaml"
            )
        literal: dict[str, str | None] = {}
        file_keys = SDK_READER_FILE_KEYS.get(reader, ("filename",))
        literal_keys = (*file_keys, "sheet", "cell_range") if reader == "read_excel" else file_keys
        for key in literal_keys:
            val = args.get(key)
            if key == "cell_range" and (val is None or (isinstance(val, ast.Constant) and val.value is None)):
                literal[key] = None
            elif isinstance(val, ast.Constant) and isinstance(val.value, str):
                literal[key] = val.value
            else:
                errors.append(f"Line {node.lineno}: {reader} {key} must be a string literal so it can be checked against manifest.yaml")
        if "header" in args and not (isinstance(args["header"], ast.Constant) and isinstance(args["header"].value, bool)):
            errors.append(f"Line {node.lineno}: {reader} header must be the literal True or False")
        for key in file_keys:
            if key not in literal:
                continue
            src = sources.get(literal[key])
            if src is None:
                errors.append(
                    f"Line {node.lineno}: parse.py reads '{literal[key]}', which is not listed in manifest.yaml sources, "
                    "so it is neither pinned by sha256 nor checked to exist"
                )
            elif reader == "read_excel" and len(literal) == 3:
                declared = {(s["sheet"], s.get("cell_range")) for s in src.get("sheets", [])}
                if (literal["sheet"], literal["cell_range"]) not in declared:
                    errors.append(
                        f"Line {node.lineno}: read_excel of file {literal['filename']!r}, sheet {literal['sheet']!r}, "
                        f"cell_range {literal['cell_range']!r} is not declared under that source's 'sheets' in manifest.yaml"
                    )
    return errors


_LOCAL_ABS_PATH_RE = re.compile(
    r"(?:^|[\s\"'=])(?:~/|/(?:home|Users|tmp|var|n|scratch)/|[A-Za-z]:[/\\])"
)
_DERIVED_KEYS = ("derived_from", "derived_script", "derived_script_sha256", "derived_command")
_ARCHIVE_KEYS = ("archive_member", "archive_sha256", "archive_bytes")


def _validate_legacy_source_url(url: Any) -> None:
    """Allow informational ftp:// links in legacy manifests omitting `kind` while still checking URL/host hygiene."""
    if isinstance(url, str) and url[:6].lower() == "ftp://":
        validate_remote_url("https://" + url[6:])
        return
    validate_remote_url(url)


def _validate_manifest_sources(manifest: dict[str, Any]) -> list[str]:
    """Validate source kinds, size policy tiers, remote URLs, and deterministic derived-file provenance."""
    errors: list[str] = []
    sources = manifest.get("sources", [])
    by_name: dict[str, dict[str, Any]] = {}
    for idx, src in enumerate(sources):
        lname = src.get("local_name", "")
        try:
            validate_safe_relative_name(lname, f"sources[{idx}].local_name")
        except DataFetchError as exc:
            errors.append(f"manifest.sources[{idx}]: {exc}")
            continue
        if lname in by_name:
            errors.append(f"manifest.sources[{idx}]: duplicate local_name {lname!r}")
            continue
        by_name[lname] = src

    if errors:
        return errors

    derived_deps: dict[str, list[str]] = {}
    for idx, src in enumerate(sources):
        lname = src["local_name"]
        kind = src.get("kind")
        url = src.get("url")
        nbytes = src.get("bytes")
        has_archive = any(k in src for k in _ARCHIVE_KEYS)
        has_derived = any(k in src for k in _DERIVED_KEYS)

        if kind is None:
            if url is not None:
                try:
                    _validate_legacy_source_url(url)
                except DataFetchError as exc:
                    errors.append(f"manifest.sources[{lname}]: {exc}")
            if has_archive:
                errors.append(f"manifest.sources[{lname}]: kind='remote_archive_member' is required with archive_* fields")
            if has_derived:
                errors.append(f"manifest.sources[{lname}]: kind='derived' is required with derived_* fields")
            if isinstance(nbytes, int) and nbytes > MAX_STAGED_FILE_BYTES:
                errors.append(
                    f"manifest.sources[{lname}]: declared bytes={nbytes} exceeds staged file cap ({MAX_STAGED_FILE_BYTES})"
                )
            continue

        if kind == "remote_file":
            if not isinstance(url, str) or not url:
                errors.append(f"manifest.sources[{lname}]: kind='remote_file' requires a non-empty https:// url")
            else:
                try:
                    validate_remote_url(url)
                except DataFetchError as exc:
                    errors.append(f"manifest.sources[{lname}]: {exc}")
            if has_archive or has_derived:
                errors.append(f"manifest.sources[{lname}]: kind='remote_file' must not set archive_* or derived_* fields")
            if isinstance(nbytes, int) and nbytes > MAX_STAGED_FILE_BYTES:
                errors.append(
                    f"manifest.sources[{lname}]: declared bytes={nbytes} exceeds staged file cap ({MAX_STAGED_FILE_BYTES})"
                )

        elif kind == "remote_archive_member":
            if not isinstance(url, str) or not url:
                errors.append(f"manifest.sources[{lname}]: kind='remote_archive_member' requires a non-empty https:// url")
            else:
                try:
                    validate_remote_url(url)
                except DataFetchError as exc:
                    errors.append(f"manifest.sources[{lname}]: {exc}")
            archive_member = src.get("archive_member")
            try:
                validate_safe_relative_name(archive_member, f"sources[{lname}].archive_member")
            except DataFetchError as exc:
                errors.append(f"manifest.sources[{lname}]: {exc}")
            if has_derived:
                errors.append(f"manifest.sources[{lname}]: kind='remote_archive_member' must not set derived_* fields")
            if isinstance(nbytes, int) and nbytes > MAX_REMOTE_ARCHIVE_MEMBER_BYTES:
                errors.append(
                    f"manifest.sources[{lname}]: declared bytes={nbytes} exceeds remote archive member cap "
                    f"({MAX_REMOTE_ARCHIVE_MEMBER_BYTES})"
                )

        elif kind == "contributor_sample_sheet":
            if url is not None:
                errors.append(f"manifest.sources[{lname}]: kind='contributor_sample_sheet' must omit url or set url: null")
            if has_archive or has_derived:
                errors.append(
                    f"manifest.sources[{lname}]: kind='contributor_sample_sheet' must not set archive_* or derived_* fields"
                )
            if isinstance(nbytes, int) and nbytes > MAX_COMMITTED_SAMPLE_SHEET_BYTES:
                errors.append(
                    f"manifest.sources[{lname}]: contributor sample sheet bytes={nbytes} exceeds committed cap "
                    f"({MAX_COMMITTED_SAMPLE_SHEET_BYTES})"
                )

        elif kind == "derived":
            if url is not None:
                errors.append(f"manifest.sources[{lname}]: kind='derived' must omit url or set url: null")
            if has_archive:
                errors.append(f"manifest.sources[{lname}]: kind='derived' must not set archive_* fields")
            for req_key in _DERIVED_KEYS:
                if req_key not in src:
                    errors.append(f"manifest.sources[{lname}]: kind='derived' requires '{req_key}'")
            d_script = src.get("derived_script")
            if isinstance(d_script, str):
                try:
                    validate_safe_relative_name(d_script, f"sources[{lname}].derived_script")
                except DataFetchError as exc:
                    errors.append(f"manifest.sources[{lname}]: {exc}")
                    d_script = None
            d_cmd = src.get("derived_command")
            if isinstance(d_cmd, str):
                if not d_cmd.strip():
                    errors.append(f"manifest.sources[{lname}]: derived_command must be non-empty")
                elif _LOCAL_ABS_PATH_RE.search(d_cmd):
                    errors.append(f"manifest.sources[{lname}]: derived_command must not contain local/home absolute paths")
                elif d_script and d_script not in d_cmd and Path(d_script).name not in d_cmd:
                    errors.append(
                        f"manifest.sources[{lname}]: derived_command must invoke committed derived_script {d_script!r}"
                    )
            deps = src.get("derived_from")
            dep_names: list[str] = []
            if isinstance(deps, list):
                for dep in deps:
                    dep_name = dep.get("local_name")
                    dep_sha = dep.get("sha256")
                    if dep_name == lname:
                        errors.append(f"manifest.sources[{lname}]: derived_from cannot reference itself")
                        continue
                    upstream = by_name.get(dep_name)
                    if upstream is None:
                        errors.append(
                            f"manifest.sources[{lname}]: derived_from references undeclared source {dep_name!r}"
                        )
                    elif upstream["sha256"] != dep_sha:
                        errors.append(
                            f"manifest.sources[{lname}]: derived_from[{dep_name!r}].sha256 {dep_sha} != pinned "
                            f"source sha256 {upstream['sha256']}"
                        )
                    else:
                        dep_names.append(dep_name)
            derived_deps[lname] = dep_names
            if isinstance(nbytes, int) and nbytes > MAX_STAGED_FILE_BYTES:
                errors.append(
                    f"manifest.sources[{lname}]: declared bytes={nbytes} exceeds staged file cap ({MAX_STAGED_FILE_BYTES})"
                )

    visiting: set[str] = set()
    visited: set[str] = set()

    def _has_cycle(node: str) -> bool:
        if node in visiting:
            return True
        if node in visited:
            return False
        visiting.add(node)
        for dep in derived_deps.get(node, []):
            if _has_cycle(dep):
                return True
        visiting.remove(node)
        visited.add(node)
        return False

    for node in derived_deps:
        if _has_cycle(node):
            errors.append(f"manifest.sources[{node}]: cyclic derived_from dependency chain")
            break

    return errors


def _size_tier_cap(kind: str | None) -> int:
    if kind == "contributor_sample_sheet":
        return MAX_COMMITTED_SAMPLE_SHEET_BYTES
    if kind == "remote_archive_member":
        return MAX_REMOTE_ARCHIVE_MEMBER_BYTES
    return MAX_STAGED_FILE_BYTES


def _verify_regular_source_file(
    base_dir: Path,
    rel_path: str,
    *,
    expected_sha256: str,
    expected_bytes: int | None,
    max_bytes: int,
    label: str,
    errors: list[str],
) -> bool:
    """Verify a regular non-symlink file inside `base_dir` matches its byte cap, size, and SHA-256."""
    cur = base_dir
    for part in rel_path.split("/"):
        cur = cur / part
        if cur.is_symlink():
            errors.append(f"Refusing symlink for {label}: {rel_path}")
            return False
    base_resolved = base_dir.resolve()
    target_resolved = cur.resolve()
    if base_resolved not in target_resolved.parents and target_resolved != base_resolved:
        errors.append(f"Path traversal blocked for {label}: {rel_path}")
        return False
    try:
        fd = os.open(cur, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return False
    except OSError as exc:
        if cur.is_symlink():
            errors.append(f"Refusing symlink for {label}: {rel_path}")
        else:
            errors.append(f"Cannot read {label} ({rel_path}): {exc}")
        return False
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            errors.append(f"Refusing non-regular file for {label}: {rel_path}")
            return False
        if st.st_size > max_bytes:
            errors.append(f"Size policy exceeded on {label}: {st.st_size} bytes > {max_bytes} byte cap")
            return False
        h = hashlib.sha256()
        total = 0
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            total += len(chunk)
            if total > max_bytes:
                errors.append(f"Size policy exceeded on {label}: exceeds {max_bytes} byte cap")
                return False
            h.update(chunk)
    actual_sha = h.hexdigest()
    if expected_bytes is not None and total != expected_bytes:
        errors.append(f"Byte size mismatch on {label}: expected {expected_bytes}, got {total}")
        return False
    if actual_sha != expected_sha256:
        errors.append(f"SHA256 mismatch on {label}: expected {expected_sha256}, got {actual_sha}")
        return False
    return True


def _link_or_copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


@contextmanager
def _prepared_execution_input_dir(ddir: Path, in_dir: Path, manifest: dict[str, Any]) -> Iterator[Path]:
    """Ensure committed `contributor_sample_sheet` files are visible in the adapter's `input_dir` without mutating `--input-dir`."""
    sources = manifest.get("sources", [])
    sheets = [s for s in sources if s.get("kind") == "contributor_sample_sheet"]
    if not sheets or all((in_dir / s["local_name"]).is_file() for s in sheets):
        yield in_dir
        return
    with tempfile.TemporaryDirectory(prefix="a4b_exec_input_") as tmp:
        staged = Path(tmp)
        for s in sources:
            lname = s["local_name"]
            if s.get("kind") == "contributor_sample_sheet":
                _link_or_copy_file(ddir / lname, staged / lname)
            elif (in_dir / lname).is_file():
                _link_or_copy_file(in_dir / lname, staged / lname)
        yield staged


def load_dataset_docs(ddir: Path, root: Path) -> tuple[dict[str, Any], list[dict[str, Any]], list[str]]:
    """Load and schema-validate manifest.yaml and contrasts/*.yaml, and check that each contrast's dataset_id is the
    manifest's and its contrast_id is '<dataset_id>.<file name>' (the paper link check finds a contrast by splitting
    its ID on the first dot). Returns (manifest, contrasts, errors)."""
    errors: list[str] = []
    hijack_err = _check_dataset_root_hijack(ddir)
    if hijack_err:
        errors.append(hijack_err)
    manifest, yaml_error = _read_yaml(ddir / "manifest.yaml", "manifest.yaml")
    if yaml_error:
        errors.append(yaml_error)
    else:
        for serr in load_and_validate(manifest, "dataset_manifest.schema.json", root):
            errors.append(f"SCHEMA[manifest.yaml]: {serr}")
        if not errors:
            has_route_c = "route_c" in manifest
            has_parser = "parser" in manifest
            if has_route_c and has_parser:
                errors.append("SCHEMA[manifest.yaml]: manifest must not declare 'parser' when 'route_c' is present")
            elif not has_route_c and not has_parser:
                errors.append("SCHEMA[manifest.yaml]: missing required property 'parser'")
            if not has_route_c and (not isinstance(manifest.get("sources"), list) or not manifest["sources"]):
                errors.append("SCHEMA[manifest.yaml]: missing required property 'sources'")
            if has_route_c:
                from a4b.route_c import RouteCError, validate_route_c_spec

                try:
                    validate_route_c_spec(
                        manifest["route_c"],
                        taxon=manifest.get("taxon"),
                        dataset_sources=manifest.get("sources"),
                    )
                except (RouteCError, DataFetchError) as exc:
                    errors.append(f"ROUTE_C[manifest.yaml]: {exc}")
            if manifest.get("sources"):
                errors.extend(_validate_manifest_sources(manifest))
    manifest_ok = not errors

    contrasts_dir = ddir / "contrasts"
    contrast_files = sorted(contrasts_dir.glob("*.yaml")) if contrasts_dir.exists() else []
    if not contrast_files:
        errors.append("Dataset must define at least one named comparison in contrasts/*.yaml")

    contrast_docs: list[dict[str, Any]] = []
    for cf in contrast_files:
        cdoc, yaml_error = _read_yaml(cf, cf.name)
        if yaml_error:
            errors.append(yaml_error)
            continue
        contrast_errors = [f"SCHEMA[{cf.name}]: {serr}" for serr in load_and_validate(cdoc, "contrast.schema.json", root)]
        if manifest_ok and not contrast_errors:
            ds_id = manifest["dataset_id"]
            if cdoc["dataset_id"] != ds_id:
                contrast_errors.append(f"{cf.name}: dataset_id '{cdoc['dataset_id']}' differs from manifest.yaml dataset_id '{ds_id}'")
            if cdoc["contrast_id"] != f"{ds_id}.{cf.stem}":
                contrast_errors.append(f"{cf.name}: contrast_id '{cdoc['contrast_id']}' must be '{ds_id}.{cf.stem}' (dataset_id, a dot, the file name)")
        errors.extend(contrast_errors)
        contrast_docs.append(cdoc)
    return manifest, contrast_docs, errors


def check_dataset_dir(
    dataset_dir: str | Path,
    input_dir: str | Path | None = None,
    repo_root: Path | None = None,
    execute_untrusted: bool = False,
    static_only: bool = False,
    timeout_seconds: float | None = None,
    max_memory_gb: float | None = None,
    out_dir: str | Path | None = None,
    resource_path: str | Path | None = None,
    *,
    extract_route_c: bool = True,
) -> tuple[CheckResult, tuple[pd.DataFrame, pd.DataFrame] | None]:
    """Run Layer-0 Schema + AST lint + Layer-3 SHA256 checks, and (only when `execute_untrusted=True`
    inside a container or explicit author opt-in, or on trusted Route C connectors when `extract_route_c=True`)
    run Layers 4-6 checks.
    """
    def _fail_early(result: CheckResult) -> tuple[CheckResult, None]:
        if out_dir is not None and execute_untrusted:
            remove_reader_exclusions_csv(out_dir)
        return result, None

    raw_ddir = Path(dataset_dir)
    raw_in_dir = Path(input_dir) if input_dir is not None else (raw_ddir / "fixtures")
    if raw_ddir.is_symlink():
        return _fail_early(CheckResult(False, [f"Refusing dataset_dir that is a symlink: {raw_ddir}"]))
    hijack_err = _check_dataset_root_hijack(raw_ddir)
    if hijack_err:
        return _fail_early(CheckResult(False, [hijack_err]))
    if raw_in_dir.is_symlink():
        return _fail_early(CheckResult(False, [f"Refusing input_dir that is a symlink: {raw_in_dir}"]))
    if (raw_ddir / "parse.py").is_symlink():
        return _fail_early(CheckResult(False, [f"Refusing parse.py that is a symlink: {raw_ddir / 'parse.py'}"]))
    if input_dir is not None and raw_in_dir.exists() and not raw_in_dir.is_dir():
        return _fail_early(CheckResult(False, [f"input_dir is not a directory: {raw_in_dir}"]))

    ddir = raw_ddir.resolve()
    in_dir = raw_in_dir.resolve()
    root = find_repo_root(repo_root) if repo_root is not None else find_repo_root(None)
    if root == ddir or ddir in root.parents:
        return _fail_early(CheckResult(False, [f"Dataset directory '{ddir}' cannot act as repository root '{root}'"]))
    if repo_root is None:
        mismatch_err = _check_dataset_checkout_mismatch(ddir, root)
        if mismatch_err:
            return _fail_early(CheckResult(False, [mismatch_err]))
    limits = load_adapter_limits(root, timeout_seconds=timeout_seconds, max_memory_gb=max_memory_gb)
    reg = Registry.load(root)

    flags: list[str] = []
    not_run: list[str] = []
    unresolved: list[str] = []

    manifest_path = ddir / "manifest.yaml"
    parse_py = ddir / "parse.py"
    if not manifest_path.exists() or manifest_path.is_symlink():
        return _fail_early(CheckResult(False, ["Missing manifest.yaml or parse.py"]))

    manifest, contrast_docs, errors = load_dataset_docs(ddir, root)
    is_route_c = isinstance(manifest, dict) and "route_c" in manifest
    if not is_route_c and not parse_py.exists():
        return _fail_early(CheckResult(False, ["Missing manifest.yaml or parse.py"]))

    # Inside a repository's datasets/ folder the folder name is the ID that links use to find the dataset
    if ddir.parent.name != "datasets":
        _not_run(
            not_run, flags, "dataset_id_folder_check",
            f"manifest.yaml dataset_id was not compared with the folder name because '{ddir.name}' is not inside a folder named 'datasets'",
        )
    elif not errors and manifest["dataset_id"] != ddir.name:
        errors.append(f"manifest.yaml dataset_id '{manifest['dataset_id']}' differs from its folder name '{ddir.name}'")

    if is_route_c:
        for path_label, raw_p in (("dataset_dir", raw_ddir), ("input_dir", raw_in_dir)):
            try:
                assert_no_symlink_components(raw_p)
            except ValueError as exc:
                errors.append(f"ROUTE_C[{path_label}]: {exc}")
        if parse_py.exists() or parse_py.is_symlink():
            errors.append("ROUTE_C: Route C dataset must not contain parse.py (untrusted contributor code is forbidden)")
        if not errors:
            from a4b.route_c import RouteCError, _load_samples_tsv

            rc_spec = manifest["route_c"]
            try:
                _load_samples_tsv(
                    ddir,
                    rc_spec.get("samples_file", "samples.tsv"),
                    provider=rc_spec["provider"],
                    sample_id_column=rc_spec.get("sample_id_column"),
                )
            except (RouteCError, OSError, ValueError) as exc:
                errors.append(f"ROUTE_C[samples]: {exc}")
    else:
        # Stage 1: AST hygiene check
        try:
            parse_source = read_regular_file(parse_py).decode("utf-8")
        except FileNotFoundError:
            return _fail_early(CheckResult(False, ["Missing manifest.yaml or parse.py"]))
        except UnicodeDecodeError as exc:
            errors.append(f"ADAPTER_INPUT: parse.py is not UTF-8 text: {exc}")
        except (ValueError, OSError) as exc:
            errors.append(f"ADAPTER_INPUT: cannot read parse.py: {exc}")
        else:
            for ae in lint_adapter_ast(parse_source):
                errors.append(f"AST_HYGIENE: {ae}")
            if not errors:
                for re_err in _undeclared_reads(parse_py, manifest, source=parse_source):
                    errors.append(f"ADAPTER_INPUT: {re_err}")

    if errors:
        return _fail_early(CheckResult(False, errors, flags, not_run=not_run))

    _check_id_or_unresolved(reg, manifest["taxon"], "manifest.taxon", errors, unresolved, {"taxon"})
    _check_id_or_unresolved(reg, manifest["modality"], "manifest.modality", errors, unresolved, {"assay"})

    # Layer 3: Pinned file SHA-256 checksums and staging tiers
    for src in manifest.get("sources", []):
        lname = src["local_name"]
        kind = src.get("kind")

        if kind == "contributor_sample_sheet":
            errs_before = len(errors)
            ok = _verify_regular_source_file(
                ddir,
                lname,
                expected_sha256=src["sha256"],
                expected_bytes=src["bytes"],
                max_bytes=MAX_COMMITTED_SAMPLE_SHEET_BYTES,
                label=lname,
                errors=errors,
            )
            if not ok and len(errors) == errs_before:
                errors.append(f"Missing committed contributor_sample_sheet: {lname}")
            if in_dir != ddir and ((in_dir / lname).exists() or (in_dir / lname).is_symlink()):
                _verify_regular_source_file(
                    in_dir,
                    lname,
                    expected_sha256=src["sha256"],
                    expected_bytes=src["bytes"],
                    max_bytes=MAX_COMMITTED_SAMPLE_SHEET_BYTES,
                    label=f"staged {lname}",
                    errors=errors,
                )
            continue

        if kind == "derived":
            d_script = src["derived_script"]
            errs_before = len(errors)
            ok_script = _verify_regular_source_file(
                ddir,
                d_script,
                expected_sha256=src["derived_script_sha256"],
                expected_bytes=None,
                max_bytes=MAX_COMMITTED_SAMPLE_SHEET_BYTES,
                label=f"derived_script {d_script}",
                errors=errors,
            )
            if not ok_script and len(errors) == errs_before:
                errors.append(f"Missing committed derived_script: {d_script}")

        fpath = in_dir / lname
        if not fpath.exists():
            if kind is None and static_only and not execute_untrusted and input_dir is None:
                _not_run(
                    not_run,
                    flags,
                    f"source_sha256[{lname}]",
                    "file not present or not readable, checksum not verified",
                )
            elif fpath.is_symlink():
                errors.append(f"Refusing symlink for source '{lname}': {fpath}")
            elif static_only and not execute_untrusted and input_dir is None:
                _not_run(
                    not_run,
                    flags,
                    f"source_sha256[{lname}]",
                    "file not present or not readable, checksum not verified",
                )
            else:
                errors.append(f"Missing source input file: {fpath.name}")
            continue

        _verify_regular_source_file(
            in_dir,
            lname,
            expected_sha256=src["sha256"],
            expected_bytes=src["bytes"] if kind is not None else None,
            max_bytes=_size_tier_cap(kind),
            label=lname,
            errors=errors,
        )

    if is_route_c:
        if not errors and (static_only or not extract_route_c):
            rc_spec = manifest["route_c"]
            local_rel = rc_spec.get("local_cache_path")
            if local_rel is not None:
                errs_before = len(errors)
                cand_in = in_dir / local_rel
                cand_ds = ddir / local_rel
                if cand_in.exists() or cand_in.is_symlink():
                    _verify_regular_source_file(
                        in_dir,
                        local_rel,
                        expected_sha256=rc_spec["sha256"],
                        expected_bytes=rc_spec["bytes"],
                        max_bytes=MAX_STAGED_FILE_BYTES,
                        label=local_rel,
                        errors=errors,
                    )
                elif cand_ds.exists() or cand_ds.is_symlink():
                    _verify_regular_source_file(
                        ddir,
                        local_rel,
                        expected_sha256=rc_spec["sha256"],
                        expected_bytes=rc_spec["bytes"],
                        max_bytes=MAX_STAGED_FILE_BYTES,
                        label=local_rel,
                        errors=errors,
                    )
                elif len(errors) == errs_before:
                    if (static_only and input_dir is None) or rc_spec.get("source_url") or resource_path is not None:
                        _not_run(
                            not_run,
                            flags,
                            f"route_c_sha256[{local_rel}]",
                            "resource not present locally, checksum not verified",
                        )
                    else:
                        errors.append(f"Missing Route C resource file: {local_rel}")
        if errors or static_only or not extract_route_c:
            mode = "route_c_static" if (static_only or not extract_route_c) else "failed_pre_exec"
            _report_unresolved(unresolved, not_run, flags)
            if static_only or not extract_route_c:
                _not_run(
                    not_run,
                    flags,
                    "route_c_extraction",
                    "static check only: Route C shared resource was not extracted, so Layer 4-6 checks did not run",
                )
            return CheckResult(len(errors) == 0, errors, flags, {"mode": mode, "route": "route_c"}, not_run), None

        from a4b.route_c import extract_route_c_dataset

        try:
            samples_df, matrix_df, provenance = extract_route_c_dataset(
                raw_ddir,
                input_dir=input_dir,
                resource_path=resource_path,
                out_dir=out_dir,
                repo_root=root,
            )
        except Exception as exc:
            return CheckResult(False, [f"Route C extraction failed: {exc}"], flags, {"route": "route_c"}, not_run), None

        res, tables = check_dataset_tables(manifest, contrast_docs, samples_df, matrix_df, reg, dataset_dir=ddir)
        res.not_run[:0] = not_run
        res.soft_flags[:0] = flags
        res.info["route"] = "route_c"
        res.info["source_provenance"] = provenance["source_provenance"]
        res.info["prequantified_source"] = provenance["prequantified_source"]
        res.info["n_excluded_samples"] = len(provenance["exclusions"])
        if provenance.get("exclusions_file"):
            res.info["exclusions_file"] = provenance["exclusions_file"]
        if out_dir is not None:
            out_path = _check_regular_target_dir(out_dir)
            if res.passed and res.info.get("n_unmapped_features", 0) > 0:
                write_unmapped_features_csv(out_path, manifest["dataset_id"], res.info["unmapped_features"])
                res.info["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
            else:
                remove_unmapped_features_csv(out_path)
        return res, tables

    if errors or not execute_untrusted:
        mode = "static_only" if not execute_untrusted else "failed_pre_exec"
        if out_dir is not None and execute_untrusted:
            remove_reader_exclusions_csv(out_dir)
        _report_unresolved(unresolved, not_run, flags)
        if not execute_untrusted:
            _not_run(
                not_run, flags, "adapter_execution",
                "parse.py was not executed (static check only), so the Layer 4-6 checks did not run: scale, species, "
                "sex markers, perturbation targets, positive controls, technical replicates and design",
            )
        return (
            CheckResult(
                len(errors) == 0,
                errors,
                flags,
                {"mode": mode, "root": str(root), "limits_source": limits.source},
                not_run,
            ),
            None,
        )

    # Stage 2: Sandboxed / explicitly authorized execution of parse.py
    reader_reports: list[dict[str, Any]] = []
    containment_info: dict[str, Any] = {}
    try:
        with _prepared_execution_input_dir(ddir, in_dir, manifest) as exec_in_dir:
            samples_df, matrix_df = _execute_adapter(
                parse_py,
                exec_in_dir,
                repo_root=root,
                timeout_seconds=limits.timeout_seconds,
                max_memory_gb=limits.max_memory_gb,
                containment_info=containment_info,
                reader_reports=reader_reports,
            )
    except AdapterExecutionError as exc:
        if out_dir is not None:
            remove_reader_exclusions_csv(out_dir)
        msg = str(exc) if exc.kind == "invalid_output" else f"Adapter execution failed: {exc}"
        return (
            CheckResult(
                False,
                [msg],
                flags,
                {
                    "mode": "failed_exec",
                    "root": str(root),
                    "limits_source": limits.source,
                    "adapter_error": exc.to_dict(),
                    "containment": containment_info,
                },
                not_run,
            ),
            None,
        )
    except Exception as exc:
        if out_dir is not None:
            remove_reader_exclusions_csv(out_dir)
        return (
            CheckResult(
                False,
                [f"Adapter execution failed: {exc}"],
                flags,
                {
                    "mode": "failed_exec",
                    "root": str(root),
                    "limits_source": limits.source,
                    "containment": containment_info,
                },
                not_run,
            ),
            None,
        )
    if not isinstance(samples_df, pd.DataFrame) or not isinstance(matrix_df, pd.DataFrame):
        if out_dir is not None:
            remove_reader_exclusions_csv(out_dir)
        return (
            CheckResult(
                False,
                ["Adapter must return (samples_df, matrix_df) as two pandas DataFrames"],
                flags,
                {
                    "mode": "failed_exec",
                    "root": str(root),
                    "limits_source": limits.source,
                    "containment": containment_info,
                },
                not_run,
            ),
            None,
        )

    res, tables = check_dataset_tables(
        manifest,
        contrast_docs,
        samples_df,
        matrix_df,
        reg,
        reader_reports=reader_reports,
    )
    res.info["root"] = str(root)
    res.info["limits_source"] = limits.source
    res.info["containment"] = containment_info
    res.not_run[:0] = not_run
    res.soft_flags[:0] = flags
    if out_dir is not None:
        out_path = _check_regular_target_dir(out_dir)
        if res.passed and res.info.get("n_unmapped_features", 0) > 0:
            write_unmapped_features_csv(out_path, manifest["dataset_id"], res.info["unmapped_features"])
            res.info["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
        else:
            remove_unmapped_features_csv(out_path)
        if res.passed and res.info.get("reader_exclusions"):
            write_reader_exclusions_csv(out_path, manifest["dataset_id"], res.info["reader_exclusions"])
            res.info["exclusions_file"] = READER_EXCLUSIONS_FILE
        else:
            remove_reader_exclusions_csv(out_path)
    return res, tables


def _group_means(matrix_df: pd.DataFrame, feature: str, groups: list[list[str]]) -> list[float] | None:
    """Mean of `feature` in each group of samples, ignoring NaN; None when any group has no values."""
    rows = [matrix_df.loc[feature, ids].to_numpy(dtype=float) for ids in groups]
    if any(np.isnan(row).all() for row in rows):
        return None
    return [float(np.nanmean(row)) for row in rows]


def _panel_marker_survives_checker(
    gid: str,
    sub: pd.DataFrame,
    rep_sub: pd.DataFrame,
    matrix_df: pd.DataFrame,
    scale: str,
    lib_sf: np.ndarray | None,
) -> bool:
    if not gid or gid not in matrix_df.index:
        return False
    rep_ids = list(rep_sub["sample_id"])
    if "replicate_unit_id" in sub.columns and len(sub) > len(rep_sub):
        if scale == "raw_counts":
            rvals = np.array(
                [
                    pd.to_numeric(
                        matrix_df.loc[gid, list(sub.loc[sub["replicate_unit_id"] == uid, "sample_id"])],
                        errors="coerce",
                    ).sum(min_count=1)
                    for uid in rep_ids
                ],
                dtype=float,
            )
        else:
            rvals = np.array(
                [
                    pd.to_numeric(
                        matrix_df.loc[gid, list(sub.loc[sub["replicate_unit_id"] == uid, "sample_id"])],
                        errors="coerce",
                    ).mean()
                    for uid in rep_ids
                ],
                dtype=float,
            )
    else:
        rvals = pd.to_numeric(matrix_df.loc[gid, rep_ids], errors="coerce").to_numpy(dtype=float)
    if not np.all(np.isfinite(rvals)):
        return False
    if scale in ("raw_counts", "normalized_counts", "tpm", "cpm") and not np.any(rvals > 0):
        return False
    if scale == "raw_counts":
        vals = np.log2(rvals / lib_sf + 1.0) if lib_sf is not None else rvals
    elif scale in ("normalized_counts", "tpm", "cpm"):
        vals = np.log2(rvals + 1.0)
    else:
        vals = rvals
    return float(np.std(vals)) > 1e-12


def _contrast_unit_lib_sf(sub: pd.DataFrame, rep_sub: pd.DataFrame, matrix_df: pd.DataFrame) -> np.ndarray | None:
    rep_ids = list(rep_sub["sample_id"])
    if "replicate_unit_id" in sub.columns and len(sub) > len(rep_sub):
        totals = np.array(
            [
                pd.to_numeric(
                    matrix_df[list(sub.loc[sub["replicate_unit_id"] == uid, "sample_id"])].stack(),
                    errors="coerce",
                ).sum()
                for uid in rep_ids
            ],
            dtype=float,
        )
    else:
        totals = np.array([pd.to_numeric(matrix_df[sid], errors="coerce").sum() for sid in rep_ids], dtype=float)
    if not np.all(np.isfinite(totals)) or np.any(totals <= 0):
        return None
    return totals / float(np.exp(np.mean(np.log(totals))))


def check_dataset_tables(
    manifest: dict[str, Any],
    contrast_docs: list[dict[str, Any]],
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    reg: Registry,
    *,
    reader_reports: list[dict[str, Any]] | None = None,
    reader_exclusions: list[dict[str, Any]] | None = None,
    dataset_dir: Path | None = None,
) -> tuple[CheckResult, tuple[pd.DataFrame, pd.DataFrame] | None]:
    """Layers 4-6 on already-loaded tables. Imports and executes no contributor code. `manifest` and `contrast_docs`
    must be the schema-valid documents returned by load_dataset_docs."""
    errors: list[str] = []
    flags: list[str] = []
    not_run: list[str] = []
    unresolved: list[str] = []

    _check_id_or_unresolved(reg, manifest["taxon"], "manifest.taxon", errors, unresolved, {"taxon"})
    _check_id_or_unresolved(reg, manifest["modality"], "manifest.modality", errors, unresolved, {"assay"})
    _report_unresolved(unresolved, not_run, flags)
    if errors:
        return CheckResult(False, errors, flags, not_run=not_run), None

    # Layer 4: Structural & Scale Integrity
    for req_col in ("sample_id", "replicate_unit_id"):
        if req_col not in samples_df.columns:
            errors.append(f"samples_df missing mandatory column '{req_col}'")
    if errors:
        return CheckResult(False, errors, flags, not_run=not_run), None

    if samples_df["sample_id"].duplicated().any():
        errors.append("Duplicate sample_id values in samples_df")
    if matrix_df.empty:
        errors.append("matrix_df has no features (0 rows)")
        return CheckResult(False, errors, flags, not_run=not_run), None
    if matrix_df.index.duplicated().any():
        errors.append("Duplicate feature_id index entries in matrix_df")

    expected_n = manifest.get("expected_sample_count")
    manifest_exclusions = manifest.get("exclusions", [])
    manifest_excluded_ids = {
        str(ex["sample_id"]) for ex in manifest_exclusions if isinstance(ex, dict) and ex.get("sample_id")
    }
    extra_route_c_ids: set[str] = set()
    if isinstance(manifest.get("route_c"), dict) and dataset_dir is not None:
        from a4b.route_c import RouteCError, _load_samples_tsv

        rc_spec = manifest["route_c"]
        try:
            committed_samples_df, _ = _load_samples_tsv(
                Path(dataset_dir),
                rc_spec.get("samples_file", "samples.tsv"),
                provider=rc_spec["provider"],
                sample_id_column=rc_spec.get("sample_id_column"),
            )
        except (RouteCError, OSError, ValueError) as exc:
            errors.append(f"ROUTE_C[samples]: {exc}")
        else:
            committed_ids = {str(s) for s in committed_samples_df["sample_id"]}
            kept_ids = {str(s) for s in samples_df["sample_id"]}
            unexpected_ids = kept_ids - committed_ids
            if unexpected_ids:
                errors.append(
                    f"Route C samples table contains sample_id(s) not in committed {rc_spec.get('samples_file', 'samples.tsv')}: "
                    f"{sorted(unexpected_ids)[:5]}"
                )
            extra_route_c_ids = (committed_ids - kept_ids) - manifest_excluded_ids
    excluded_n = len(manifest_exclusions) + len(extra_route_c_ids)
    if expected_n is None:
        _not_run(not_run, flags, "sample_count_check", "manifest.yaml has no expected_sample_count")
    elif len(samples_df) + excluded_n != expected_n:
        errors.append(
            f"Sample count mismatch: len(samples_df)={len(samples_df)} + exclusions={excluded_n} != expected_sample_count={expected_n}"
        )

    missing_cols = set(samples_df["sample_id"]) - set(matrix_df.columns)
    if missing_cols:
        errors.append(f"matrix_df missing sample columns: {sorted(missing_cols)}")
        return CheckResult(False, errors, flags, not_run=not_run), None

    if matrix_df.columns.duplicated().any():
        errors.append(f"matrix_df has duplicate sample columns: {sorted(set(matrix_df.columns[matrix_df.columns.duplicated()].astype(str)))}")
        return CheckResult(False, errors, flags, not_run=not_run), None
    sample_block = matrix_df[list(samples_df["sample_id"])]
    try:
        mat_vals = sample_block.to_numpy(dtype=float)
    except (TypeError, ValueError) as exc:
        text_cells = sample_block.apply(pd.to_numeric, errors="coerce").isna().to_numpy() & sample_block.notna().to_numpy()
        if not text_cells.any():
            errors.append(f"matrix_df cannot be read as numbers: {exc}")
        else:
            i, j = np.argwhere(text_cells)[0]
            errors.append(
                f"matrix_df holds text, not numbers, in {int(text_cells.sum())} cells (first: feature '{sample_block.index[i]}', "
                f"sample '{sample_block.columns[j]}', value {sample_block.iat[i, j]!r})"
            )
        return CheckResult(False, errors, flags, not_run=not_run), None
    scale = manifest["declared_scale"]
    finite_vals = mat_vals[np.isfinite(mat_vals)]
    empty_samples = [sid for sid, col in zip(samples_df["sample_id"], mat_vals.T) if not np.isfinite(col).any()]
    zero_samples = [
        sid
        for sid, col in zip(samples_df["sample_id"], mat_vals.T)
        if np.isfinite(col).any() and (col[np.isfinite(col)] == 0).all()
    ]
    if np.isinf(mat_vals).any():
        errors.append(f"Scale check failed: {scale} contains infinite values")

    if scale == "raw_counts":
        _check_reader_reports_scale(reader_reports or [], scale, errors, flags)
        if np.isnan(mat_vals).any():
            errors.append("Scale check failed: raw_counts contains missing (NaN) values")
        if (finite_vals < 0).any():
            errors.append("Scale check failed: raw_counts contains negative values")
        if empty_samples:
            errors.append(f"Scale check failed: raw_counts samples with no finite values: {empty_samples}")
        if finite_vals.size and not np.allclose(finite_vals, np.round(finite_vals), rtol=0.0, atol=1e-6):
            errors.append("Scale check failed: declared raw_counts contains non-integer floats (likely log/TPM mix-up)")
        if len(matrix_df) < 25:
            flags.append(
                f"small_feature_panel: only {len(matrix_df)} features in raw_counts; median-of-ratios assumes most features are invariant"
            )
    elif scale in {"normalized_counts", "tpm", "cpm"}:
        if (finite_vals < 0).any():
            errors.append(f"Scale check failed: {scale} contains negative values")
        if empty_samples:
            errors.append(f"Scale check failed: {scale} samples with no finite values: {empty_samples}")
        if zero_samples:
            errors.append(f"Scale check failed: {scale} samples with all values zero: {zero_samples}")
        nonzero = finite_vals[finite_vals != 0]
        if nonzero.size and np.allclose(nonzero, np.round(nonzero), rtol=0.0, atol=1e-6):
            errors.append(
                "Scale check failed: every non-zero value is an integer, so this looks like raw counts; declare raw_counts. "
                "If the depositor rounded a normalised table, say so in the manifest comment and ask the maintainers, "
                "because this check cannot tell that case from raw counts"
            )
        if len(matrix_df) >= 1000 and finite_vals.size and float(np.max(finite_vals)) < 30.0:
            flags.append(
                f"suspected_log_scale: {scale} has max finite value {float(np.max(finite_vals)):.2f} (< 30) across "
                f"{len(matrix_df)} features (likely already log-transformed; models.py takes log2(x+1))"
            )
    elif scale == "log2_intensity":
        if empty_samples:
            errors.append(f"Scale check failed: log2_intensity samples with no finite values: {empty_samples}")
        if finite_vals.size and (finite_vals > 64.0).any():
            errors.append(
                f"Scale check failed: log2_intensity contains values > 64 (max {float(np.max(finite_vals)):.2f}; "
                "looks like linear intensities rather than log2-transformed values)"
            )
        if finite_vals.size:
            zero_frac = float(np.mean(finite_vals == 0.0))
            if zero_frac > 0.05:
                flags.append(
                    f"suspected_zero_for_missing: {zero_frac:.1%} of finite log2_intensity values are exact 0.0 "
                    "(keep undetected intensities as NaN, not 0)"
                )
    elif scale in {"phenotype_measurements", "summary_statistics", "time_to_event"}:
        if empty_samples:
            errors.append(f"Scale check failed: {scale} samples with no finite values: {empty_samples}")
    else:
        errors.append(f"Scale check failed: unsupported declared_scale {scale!r}")

    taxon = manifest["taxon"]
    mapped_features: list[str] = []
    unmapped_pairs: list[tuple[str, str]] = []
    no_taxon: list[str] = []
    for raw_fid in matrix_df.index:
        if not isinstance(raw_fid, str) or not raw_fid.strip():
            errors.append(f"Empty or non-string feature identifier {raw_fid!r} in matrix_df")
            continue
        if _CONTROL_CHARS_RE.search(raw_fid):
            errors.append(f"Feature identifier {raw_fid!r} contains forbidden control or newline characters")
            continue
        fid = raw_fid.strip()
        if fid.startswith("UNRESOLVED:"):
            source_id = fid[len("UNRESOLVED:"):].strip()
            if not source_id:
                errors.append("Empty 'UNRESOLVED:' feature identifier in matrix_df (must preserve source identifier)")
                continue
            unmapped_pairs.append((fid, source_id))
            no_taxon.append(fid)
            continue
        term = reg.get(fid)
        if term is None:
            unmapped_pairs.append((fid, fid))
            no_taxon.append(fid)
        else:
            mapped_features.append(fid)
            if not term.get("taxon"):
                no_taxon.append(fid)
            elif term["taxon"] != taxon:
                errors.append(f"Species mismatch: feature '{fid}' belongs to {term['taxon']}, manifest taxon is {taxon}")

    unmapped_features = [fid for fid, _ in unmapped_pairs]
    if unmapped_pairs:
        source_ids = [src for _, src in unmapped_pairs]
        cross = reg.cross_taxon_hits(source_ids, taxon)
        id_hits = cross["id_hits"]
        other_names = cross["other_taxon_names"]
        if id_hits:
            other_taxa = ", ".join(sorted({tx for _, _, tx in id_hits})[:5])
            examples = ", ".join(f"{src} ({tx})" for src, _, tx in id_hits[:5])
            errors.append(
                f"Species mismatch: {len(id_hits)} unresolved feature(s) match registry IDs from other species "
                f"({other_taxa}; e.g. {examples}), manifest taxon is {taxon}"
            )
        elif other_names and (
            len(mapped_features) == 0
            or (len(other_names) >= 3 and len(other_names) >= 0.20 * len(matrix_df))
            or (len(other_names) >= 2 and len(other_names) > len(mapped_features))
        ):
            other_taxa = ", ".join(sorted({tx for _, taxa in other_names for tx in taxa})[:5])
            examples = ", ".join(f"{src} ({'/'.join(taxa[:2])})" for src, taxa in other_names[:5])
            errors.append(
                f"Species mismatch: {len(other_names)} of {len(matrix_df)} features ({len(unmapped_pairs)} unmapped) "
                f"match symbols in other species ({other_taxa}; e.g. {examples}) and not {taxon}"
            )
        else:
            own_ensembl_prefix = ENSEMBL_GENE_PREFIX_BY_TAXON.get(taxon)
            other_ensembl = [
                src
                for src in source_ids
                if (m := OTHER_ENSEMBL_GENE_RE.fullmatch(src))
                and (own_ensembl_prefix is None or m.group(1).upper() != own_ensembl_prefix)
            ]
            if other_ensembl and (len(mapped_features) == 0 or len(other_ensembl) >= 0.50 * len(matrix_df)):
                errors.append(
                    f"Species mismatch / unmapped Ensembl gene IDs: {len(other_ensembl)} of {len(matrix_df)} features "
                    f"do not match {taxon} (e.g. {', '.join(other_ensembl[:5])})"
                )

        wrong_id_hits = [src for src in source_ids if WRONG_FEATURE_ID_RE.fullmatch(src)]
        if wrong_id_hits and len(wrong_id_hits) >= 0.50 * len(matrix_df):
            errors.append(
                f"Wrong feature ID type: {len(wrong_id_hits)} of {len(matrix_df)} features use unsupported/non-gene IDs "
                f"(e.g. {', '.join(wrong_id_hits[:5])}); map features to canonical registry gene IDs or gene symbols"
            )

        preview = ", ".join(unmapped_features[:50]) + (
            f" (+{len(unmapped_features) - 50} more)" if len(unmapped_features) > 50 else ""
        )
        flags.append(
            f"unmapped_features: {len(unmapped_features)} of {len(matrix_df)} features have no registry ID "
            f"(kept as unresolved): {preview}"
        )

    if no_taxon:
        _not_run(
            not_run, flags, "species_check",
            f"{len(no_taxon)} of {len(matrix_df)} features have no taxon in the registry (first {min(len(no_taxon), 10)}: "
            f"{', '.join(no_taxon[:10])})",
        )

    # Layer 5: HARNESS-MANDATORY Biological Positive Controls (cannot be bypassed by omitting from manifest!)
    sex_defaults = reg.sex_marker_defaults.get(taxon)
    if "sex" not in samples_df.columns:
        _not_run(not_run, flags, "sex_marker_check", "samples_df has no 'sex' column")
    elif not sex_defaults:
        _not_run(not_run, flags, "sex_marker_check", f"the registry has no sex markers for taxon {taxon}")
    else:
        fem_ids = list(samples_df.loc[samples_df["sex"] == "female", "sample_id"])
        male_ids = list(samples_df.loc[samples_df["sex"] == "male", "sample_id"])
        f_gene = sex_defaults["female_marker"]
        m_gene = sex_defaults["male_marker"]
        absent = [g for g in (f_gene, m_gene) if g not in matrix_df.index]
        if not fem_ids or not male_ids:
            labels = sorted(samples_df["sex"].astype(str).unique())
            _not_run(
                not_run, flags, "sex_marker_check",
                f"needs samples with sex 'female' and with sex 'male'; the sex column holds {labels}",
            )
        elif absent:
            _not_run(not_run, flags, "sex_marker_check", f"sex marker(s) {absent} not in matrix_df")
        elif (f_means := _group_means(matrix_df, f_gene, [fem_ids, male_ids])) is None or (
            m_means := _group_means(matrix_df, m_gene, [fem_ids, male_ids])
        ) is None:
            _not_run(not_run, flags, "sex_marker_check", f"sex markers {f_gene}, {m_gene} have no values in one sex")
        else:
            (f_in_fem, f_in_male), (m_in_fem, m_in_male) = f_means, m_means
            if f_in_fem < f_in_male and m_in_fem > m_in_male:
                errors.append(
                    f"Mandatory sex-label check failed (swapped labels): female marker {f_gene} higher in males "
                    f"({f_in_male:.1f} vs {f_in_fem:.1f}) AND male marker {m_gene} higher in females ({m_in_fem:.1f} vs {m_in_male:.1f})"
                )
            elif f_in_fem <= f_in_male * 1.2:
                flags.append(f"biological_anomaly_review: weak female marker separation on {f_gene}")

    # Target checks: every manifest positive control (a control that cannot run blocks) and an automatic check for each
    # genetic-perturbation contrast (one that cannot run is flagged)
    target_checks: list[tuple[str, list[str], dict[str, Any]]] = [
        (f"positive_control[{i}]", errors, ctrl) for i, ctrl in enumerate(manifest.get("positive_controls", []))
    ]
    for cdoc in contrast_docs:
        var = cdoc["variable"]
        vkind = var.get("kind") if isinstance(var.get("kind"), str) else None
        direction = PERTURBATION_DIRECTIONS.get(vkind)
        if direction is None:
            if isinstance(var.get("target"), str) and var["target"] in matrix_df.index:
                found = f"variable.kind is {var['kind']!r}" if "kind" in var else "variable has no kind"
                _not_run(
                    not_run, flags, f"perturbation_target[{cdoc['contrast_id']}]",
                    f"{found}, not one of {', '.join(PERTURBATION_DIRECTIONS)}, so target {var['target']} was not checked for a change in direction",
                )
            continue
        if cdoc.get("case_value") is None or cdoc.get("reference_value") is None:
            if isinstance(var.get("target"), str) and var["target"] in matrix_df.index:
                _not_run(
                    not_run, flags, f"perturbation_target[{cdoc['contrast_id']}]",
                    "contrast has no discrete case_value/reference_value arm pair for target direction check",
                )
            continue
        target_checks.append(
            (
                f"perturbation_target[{cdoc['contrast_id']}]",
                flags,
                {
                    "target_feature": var.get("target"),
                    "group_column": (
                        resolve_predictor_column(cdoc)
                        if cdoc.get("variable_type") == "dose_response"
                        else cdoc["group_column"]
                    ),
                    "case_value": cdoc["case_value"],
                    "reference_value": cdoc["reference_value"],
                    "expected_direction": direction,
                    "is_dose_response": cdoc.get("variable_type") == "dose_response",
                },
            )
        )

    for check, sink, ctrl in target_checks:
        target_fid = ctrl["target_feature"]
        grp_col = ctrl["group_column"]
        case_val = ctrl["case_value"]
        ref_val = ctrl["reference_value"]
        expected_dir = ctrl["expected_direction"]
        if not isinstance(target_fid, str):
            _not_run(not_run, sink, check, "target is missing or not a string")
            continue
        if target_fid.startswith("UNRESOLVED:"):
            _not_run(not_run, sink, check, f"target {target_fid} is unresolved, so it cannot be found in matrix_df")
            continue
        if target_fid not in matrix_df.index:
            _not_run(not_run, sink, check, f"target {target_fid} is not in matrix_df")
            continue
        if grp_col not in samples_df.columns:
            _not_run(not_run, sink, check, f"group_column '{grp_col}' is not in samples_df")
            continue
        if ctrl.get("is_dose_response"):
            c_ids = list(samples_df.loc[_filter_numeric_levels_mask(samples_df[grp_col], [str(case_val)]), "sample_id"])
            r_ids = list(samples_df.loc[_filter_numeric_levels_mask(samples_df[grp_col], [str(ref_val)]), "sample_id"])
        else:
            c_ids = list(samples_df.loc[samples_df[grp_col].astype(str) == str(case_val), "sample_id"])
            r_ids = list(samples_df.loc[samples_df[grp_col].astype(str) == str(ref_val), "sample_id"])
        if not c_ids or not r_ids:
            _not_run(not_run, sink, check, f"no samples with {grp_col} == {case_val!r} or no samples with {grp_col} == {ref_val!r}")
            continue
        means = _group_means(matrix_df, target_fid, [c_ids, r_ids])
        if means is None:
            _not_run(not_run, sink, check, f"target {target_fid} has no values in {case_val!r} or {ref_val!r}")
            continue
        c_mean, r_mean = means
        anomaly = f"biological_anomaly_review: target {target_fid} did not {expected_dir} in {case_val} ({c_mean:.2f} vs {r_mean:.2f})"
        if ((expected_dir == "decrease" and c_mean >= r_mean) or (expected_dir == "increase" and c_mean <= r_mean)) and anomaly not in flags:
            flags.append(anomaly)

    for col in samples_df.columns:
        norm_col = str(col).strip().lower()
        if norm_col in HOUSE_COVARIATES and col != norm_col:
            errors.append(f"samples_df column '{col}' must be named exactly '{norm_col}'")
    if "sex" in samples_df.columns:
        if "sex_evidence" not in manifest:
            errors.append("samples_df has a 'sex' column but manifest.yaml has no sex_evidence")
        sex_col = samples_df["sex"]
        bad = samples_df[sex_col.notna() & (sex_col != "") & ~sex_col.isin(SEX_VALUES)]
        for value, grp in bad.groupby("sex"):
            ids = [str(i) for i in grp["sample_id"]]
            shown = ", ".join(ids[:5]) + (f" and {len(ids) - 5} more" if len(ids) > 5 else "")
            errors.append(f"sex value {value!r} is not one of {', '.join(SEX_VALUES)} (or missing); samples: {shown}")

    if "depth" in samples_df.columns:
        try:
            _parse_numeric_covariate(samples_df["depth"], "depth", samples_df["sample_id"])
        except ValueError as exc:
            errors.append(str(exc))

    # Layer 6: Experimental Design, Pseudoreplication, Undeclared Technical Replicates, & Batch Collinearity
    contrast_covariates: dict[str, dict[str, Any]] = {}
    extended_missing: dict[str, dict[str, Any]] = {}
    for cdoc in contrast_docs:
        cid = cdoc["contrast_id"]
        if cdoc.get("variable_type") in EXTENDED_VARIABLE_TYPES:
            n_err_before = len(errors)
            validate_extended_contrast(
                cid, cdoc, samples_df, matrix_df, scale, errors, flags, not_run, contrast_covariates
            )
            if len(errors) == n_err_before:
                missing_rec = collect_extended_missing_samples(cdoc, samples_df)
                if missing_rec is not None:
                    extended_missing[cid] = missing_rec
            continue
        gcol = cdoc["group_column"]
        if gcol not in samples_df.columns:
            errors.append(f"Contrast '{cid}' references missing group_column '{gcol}'")
            continue
        missing_arms = [
            arm for arm in ("case_value", "reference_value") if not isinstance(cdoc.get(arm), str) or not cdoc.get(arm)
        ]
        if missing_arms:
            errors.append(f"Contrast '{cid}' ({cdoc.get('variable_type', 'two_group')}) requires non-empty {missing_arms}")
            continue
        for arm in ("case_value", "reference_value"):
            if not (samples_df[gcol].astype(str) == str(cdoc[arm])).any():
                errors.append(f"Contrast '{cid}': {arm} '{cdoc[arm]}' matches no sample in column '{gcol}'")
        marker = cdoc.get("composition_marker_column")
        if marker is not None and marker not in samples_df.columns and marker not in matrix_df.index:
            errors.append(f"Contrast '{cid}': composition_marker_column '{marker}' is neither a samples_df column nor a matrix_df feature")

        case_str, ref_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
        sub = samples_df[samples_df[gcol].astype(str).isin([case_str, ref_str])]
        if len(sub) > sub["replicate_unit_id"].nunique():
            if cdoc["unit_of_replication"] in {"cell", "well"}:
                errors.append(
                    f"Pseudoreplication error in '{cid}': multiple rows share replicate_unit_id, "
                    f"so unit_of_replication cannot be '{cdoc['unit_of_replication']}'"
                )
            if "batch" in sub.columns:
                norm_vals = sub["batch"].where(sub["batch"].notna(), "").astype(str).str.strip()
                bad_units = [
                    str(uid)
                    for uid, grp in norm_vals.groupby(sub["replicate_unit_id"], sort=False)
                    if grp.nunique() > 1
                ]
                if bad_units:
                    errors.append(
                        f"Contrast '{cid}': column 'batch' varies across lanes of replicate_unit_id {bad_units[:5]}"
                    )

        errs_dup, clone_skip = _detect_undeclared_technical_replicates(sub, matrix_df, scale, gcol)
        errors.extend(errs_dup)
        if clone_skip:
            _not_run(not_run, flags, f"replicate_clone_check[{cid}]", clone_skip)

        sub_g = sub[gcol].astype(str)
        rep_counts = sub.groupby(sub_g)["replicate_unit_id"].nunique()
        n_case = int(rep_counts.get(case_str, 0))
        n_ref = int(rep_counts.get(ref_str, 0))
        if n_case < 3 or n_ref < 3:
            flags.append(f"design_flag[{cid}]: low_n (n_case={n_case}, n_ref={n_ref} replicate units)")

        is_survival = cdoc.get("variable_type") == "survival"
        surv_ids_present = True
        if is_survival:
            surv_attr_meta = (
                samples_df.attrs.get("survival_metadata")
                if isinstance(samples_df.attrs.get("survival_metadata"), dict)
                else {}
            )
            surv_ids_present = (
                cdoc.get("animal_ids_present") is not False
                and surv_attr_meta.get("animal_ids_present") is not False
                and not (
                    "animal_ids_present" in sub.columns
                    and any(isinstance(v, (bool, np.bool_)) and not bool(v) for v in sub["animal_ids_present"])
                )
            )
        try:
            included_covs, dropped_covs, cov_notes = resolve_contrast_covariates(samples_df, cdoc)
        except ValueError as exc:
            msg = str(exc)
            if msg not in errors:
                errors.append(msg)
        else:
            contrast_covariates[cid] = {"included": included_covs, "dropped": dropped_covs}
            flags.extend(cov_notes)
            if not is_survival or surv_ids_present:
                flags.extend(_check_covariate_collinearity(sub, sub_g, case_str, cid, gcol, included_covs))
                if n_case >= 3 and n_ref >= 3:
                    rep_sub = sub
                    if len(sub) > sub["replicate_unit_id"].nunique():
                        meta_cols = [c for c in sub.columns if c != "sample_id"]
                        rep_sub = sub.groupby("replicate_unit_id", sort=False)[meta_cols].first().reset_index(drop=True)
                        rep_sub["sample_id"] = rep_sub["replicate_unit_id"]
                        if "depth" in included_covs:
                            d_vals = _parse_numeric_covariate(sub["depth"], "depth")
                            has_na = d_vals.isna().groupby(sub["replicate_unit_id"], sort=False).any()
                            pb_d = (
                                d_vals.groupby(sub["replicate_unit_id"], sort=False).sum(min_count=1)
                                if scale == "raw_counts"
                                else d_vals.groupby(sub["replicate_unit_id"], sort=False).mean()
                            )
                            pb_d[has_na] = float("nan")
                            rep_sub["depth"] = rep_sub["replicate_unit_id"].map(pb_d).to_numpy(dtype=float)
                    base_p = 1 if is_survival else 2
                    p_m1 = base_p + sum(len(_design_cols_for_covariate(rep_sub, cov)) for cov in included_covs)
                    n_units = len(rep_sub)
                    ctx = cdoc.get("context") if isinstance(cdoc.get("context"), dict) else {}
                    canat = ctx.get("anatomy")
                    panel = (
                        reg.composition_panel_for(ctx.get("taxon") or taxon, canat)
                        if (isinstance(canat, str) and canat.strip() and not ctx.get("cell_type"))
                        else None
                    )
                    panel_gids = [str(m.get("gene_id", "")) for m in panel.get("markers", [])] if panel is not None else []
                    if panel is not None and any(gid and gid in matrix_df.index for gid in panel_gids):
                        lib_sf = _contrast_unit_lib_sf(sub, rep_sub, matrix_df) if (scale == "raw_counts" and n_units <= p_m1 + 2) else None
                        # Requires >= 2 surviving markers (indices 0, 1, ...) to trigger panel m2 df check.
                        has_comp_marker = any(
                            idx >= 1
                            for idx, _ in enumerate(
                                gid
                                for gid in panel_gids
                                if _panel_marker_survives_checker(gid, sub, rep_sub, matrix_df, scale, lib_sf)
                            )
                        )
                    else:
                        has_comp_marker = marker is not None
                    if n_units <= p_m1 + 1:
                        flags.append(
                            f"design_flag[{cid}]: insufficient_df (m1 requires {p_m1} parameters plus >=2 residual df for {n_units} replicate units; m1/m2 covariates not_estimable)"
                        )
                    elif has_comp_marker and n_units <= p_m1 + 2:
                        flags.append(
                            f"design_flag[{cid}]: insufficient_df (m2 requires {p_m1 + 1} parameters plus >=2 residual df for {n_units} replicate units; m2 covariates not_estimable)"
                        )

        if "sex" in samples_df.columns:
            sex_known = sub["sex"].isin(SEX_KNOWN)
            n_no_sex = int((~sex_known).sum())
            no_sex = f"{n_no_sex} of {len(sub)} case and reference samples have no known sex and were left out"
            sex_ct = pd.crosstab(sub_g.loc[sex_known], sub.loc[sex_known, "sex"])
            if sex_ct.shape[0] == 2 and sex_ct.shape[1] >= 2 and (sex_ct > 0).sum(axis=0).max() == 1:
                inferred = " (sex was inferred from expression)" if manifest.get("sex_evidence") == "inferred_from_expression" else ""
                missing = f"; {no_sex}" if n_no_sex else ""
                flags.append(
                    f"design_flag[{cid}]: confounded_with_contrast (sex is 100% confounded with {gcol}; the {gcol} effect "
                    f"cannot be separated from a sex effect; effects are reported unadjusted{missing}){inferred}"
                )
            elif n_no_sex:
                flags.append(f"design_note[{cid}]: sex_incomplete ({no_sex}; the sex comparison needs a known sex in both arms)")

    survival_contrasts = _validate_survival_contrasts(
        manifest, contrast_docs, samples_df, matrix_df, errors, flags, contrast_covariates
    )

    info: dict[str, Any] = {
        "mode": "executed",
        "n_samples": len(samples_df),
        "n_replicate_units": int(samples_df["replicate_unit_id"].nunique()),
        "n_features": len(matrix_df),
        "n_contrasts": len(contrast_docs),
        "sample_contrast_covariates": contrast_covariates,
    }
    if survival_contrasts:
        info["survival_contrasts"] = survival_contrasts
    if extended_missing:
        info["extended_missing_samples"] = extended_missing
    if unmapped_features:
        info.update(
            {
                "n_mapped_features": len(mapped_features),
                "n_unmapped_features": len(unmapped_features),
                "feature_mapping_rate": round(len(mapped_features) / len(matrix_df), 4) if len(matrix_df) else 0.0,
                "unmapped_features": unmapped_features,
            }
        )
    if reader_reports:
        extracted_exclusions, reader_summaries = _extract_reader_exclusions_and_summaries(reader_reports)
        info["reader_reports"] = reader_summaries
        effective_exclusions = reader_exclusions if reader_exclusions is not None else extracted_exclusions
        if effective_exclusions:
            info["reader_exclusions"] = effective_exclusions
            info["n_reader_exclusions"] = len(effective_exclusions)
    elif reader_exclusions:
        info["reader_exclusions"] = list(reader_exclusions)
        info["n_reader_exclusions"] = len(reader_exclusions)
    return CheckResult(len(errors) == 0, errors, flags, info, not_run), (samples_df, matrix_df)


def _extract_survival_column(
    sub: pd.DataFrame,
    matrix_df: pd.DataFrame,
    col_name: str,
    cid: str,
    errors: list[str],
) -> pd.Series | None:
    in_samples = col_name in sub.columns
    in_matrix = col_name in matrix_df.index
    if not in_samples and not in_matrix:
        errors.append(
            f"Survival contrast '{cid}' missing required survival column/feature '{col_name}' in samples_df or matrix_df"
        )
        return None
    if in_samples and in_matrix:
        s_vals = pd.to_numeric(sub[col_name], errors="coerce").to_numpy(dtype=float)
        m_vals = pd.to_numeric(sub["sample_id"].map(matrix_df.loc[col_name]), errors="coerce").to_numpy(dtype=float)
        if not np.allclose(s_vals, m_vals, rtol=0.0, atol=1e-12, equal_nan=True):
            errors.append(
                f"Survival contrast '{cid}': samples_df['{col_name}'] disagrees with matrix_df.loc['{col_name}']"
            )
            return None
    if in_samples:
        return sub[col_name]
    return sub["sample_id"].map(matrix_df.loc[col_name])


def _validate_survival_times(series: pd.Series, col_name: str, cid: str, errors: list[str]) -> np.ndarray | None:
    vals: list[float] = []
    bad: list[object] = []
    for v in series:
        if isinstance(v, (bool, np.bool_)):
            bad.append(v)
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            bad.append(v)
            continue
        if not math.isfinite(fv) or fv < 0.0:
            bad.append(v)
            continue
        vals.append(fv)
    if bad:
        errors.append(
            f"Survival contrast '{cid}': invalid or negative time values in '{col_name}' "
            f"({len(bad)} bad, first={bad[0]!r})"
        )
        return None
    return np.asarray(vals, dtype=float)


def _validate_survival_events(series: pd.Series, col_name: str, cid: str, errors: list[str]) -> np.ndarray | None:
    vals: list[int] = []
    bad: list[object] = []
    for v in series:
        if isinstance(v, (bool, np.bool_)):
            bad.append(v)
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            bad.append(v)
            continue
        if not math.isfinite(fv) or fv not in (0.0, 1.0):
            bad.append(v)
            continue
        vals.append(int(fv))
    if bad:
        errors.append(
            f"Survival contrast '{cid}': non-binary event values in '{col_name}' "
            f"(expected 0 or 1; {len(bad)} bad, first={bad[0]!r})"
        )
        return None
    return np.asarray(vals, dtype=int)


def _validate_survival_contrasts(
    manifest: dict[str, Any],
    contrast_docs: list[dict[str, Any]],
    samples_df: pd.DataFrame,
    matrix_df: pd.DataFrame,
    errors: list[str],
    flags: list[str],
    contrast_covariates: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate survival columns, binary events, non-negative times, and animal-ID absence notes."""
    if manifest.get("declared_scale") == "time_to_event" and not any(
        c.get("variable_type") == "survival" for c in contrast_docs
    ):
        errors.append("Manifest declared_scale is 'time_to_event' but no contrast has variable_type 'survival'")

    survival_feature_ids = {
        col
        for c in contrast_docs
        if c.get("variable_type") == "survival"
        for col in (c.get("time_column", "time"), c.get("event_column", "event"))
    }
    if survival_feature_ids and any(c.get("variable_type") != "survival" for c in contrast_docs):
        if matrix_df.index.difference(list(survival_feature_ids)).empty:
            errors.append(
                "Dataset defines non-survival contrast(s) alongside survival contrast(s), "
                f"but matrix_df contains only survival rows {sorted(survival_feature_ids)} and no non-survival features"
            )

    surv_attr_meta = (
        samples_df.attrs.get("survival_metadata")
        if isinstance(samples_df.attrs.get("survival_metadata"), dict)
        else {}
    )
    survival_contrasts: dict[str, Any] = {}
    for cdoc in contrast_docs:
        if cdoc.get("variable_type") != "survival":
            continue
        cid = cdoc["contrast_id"]
        requested_metric = (cdoc.get("author_model_spec") or {}).get("effect_metric")
        if requested_metric is not None:
            errors.append(
                f"Survival contrast '{cid}': author_model_spec.effect_metric={requested_metric!r} "
                "is not allowed for survival contrasts (survival contrasts always report 'log_HR')"
            )
        gcol = cdoc["group_column"]
        if gcol not in samples_df.columns:
            continue
        case_str, ref_str = str(cdoc["case_value"]), str(cdoc["reference_value"])
        sub = samples_df[samples_df[gcol].astype(str).isin([case_str, ref_str])].copy()
        if sub.empty or not (sub[gcol].astype(str) == case_str).any() or not (sub[gcol].astype(str) == ref_str).any():
            continue

        time_col = cdoc.get("time_column", "time")
        event_col = cdoc.get("event_column", "event")
        t_series = _extract_survival_column(sub, matrix_df, time_col, cid, errors)
        e_series = _extract_survival_column(sub, matrix_df, event_col, cid, errors)
        if t_series is None or e_series is None:
            continue
        t_arr = _validate_survival_times(t_series, time_col, cid, errors)
        e_arr = _validate_survival_events(e_series, event_col, cid, errors)
        if t_arr is None or e_arr is None:
            continue

        sub = sub.assign(_surv_time=t_arr, _surv_event=e_arr, _surv_group=sub[gcol].astype(str))
        # Ensure technical replicates of the same replicate_unit_id agree on group, time, and event.
        if sub["replicate_unit_id"].duplicated().any():
            for uid, grp in sub.groupby("replicate_unit_id", sort=False):
                if (
                    grp["_surv_group"].nunique() > 1
                    or grp["_surv_time"].nunique() > 1
                    or grp["_surv_event"].nunique() > 1
                ):
                    errors.append(
                        f"Survival contrast '{cid}': replicate_unit_id '{uid}' has conflicting group, time, or event across rows"
                    )
                    break

        unit_df = sub.groupby("replicate_unit_id", sort=False).first().reset_index()
        case_units = unit_df[unit_df["_surv_group"] == case_str]
        ref_units = unit_df[unit_df["_surv_group"] == ref_str]
        n_treated = len(case_units)
        n_control = len(ref_units)
        if n_treated == 0 or n_control == 0:
            errors.append(
                f"Survival contrast '{cid}' must have >= 1 replicate unit in both arms (got n_treated={n_treated}, n_control={n_control})"
            )
            continue

        events_treated = int(case_units["_surv_event"].sum())
        events_control = int(ref_units["_surv_event"].sum())
        if events_treated == 0 and events_control == 0:
            flags.append(
                f"design_flag[{cid}]: survival_no_events (events_treated=0, events_control=0; survival models not_estimable)"
            )
        elif events_treated == 0 or events_control == 0:
            flags.append(
                f"design_flag[{cid}]: survival_zero_events_arm "
                f"(events_treated={events_treated}, events_control={events_control}; Cox PH not_estimable)"
            )

        ids_present = cdoc.get("animal_ids_present") is not False
        if "animal_ids_present" in sub.columns:
            col_vals = list(sub["animal_ids_present"])
            if any(not isinstance(v, (bool, np.bool_)) for v in col_vals):
                errors.append(f"Survival contrast '{cid}': samples_df['animal_ids_present'] must contain booleans only")
                continue
            col_present = all(bool(v) for v in col_vals)
            if cdoc.get("animal_ids_present") is True and not col_present:
                errors.append(
                    f"Survival contrast '{cid}': contrast declares animal_ids_present=true but samples_df has false"
                )
                continue
            ids_present = ids_present and col_present
        if surv_attr_meta.get("animal_ids_present") is False:
            if cdoc.get("animal_ids_present") is True:
                errors.append(
                    f"Survival contrast '{cid}': contrast declares animal_ids_present=true but samples_df survival_metadata has animal_ids_present=false"
                )
                continue
            ids_present = False

        if contrast_covariates is not None:
            inc_covs = list(contrast_covariates.get(cid, {}).get("included", []))
        else:
            try:
                inc_covs, _, cov_notes = resolve_contrast_covariates(samples_df, cdoc)
                flags.extend(cov_notes)
            except ValueError as exc:
                if str(exc) not in errors:
                    errors.append(str(exc))
                inc_covs = []

        design_note: str | None = None
        if not ids_present:
            design_note = (
                "animal IDs absent (expanded from event-coded aggregate table); individual-level pairing/correlation "
                "with other molecular or clinical measurements and cross-panel per-animal covariate adjustment cannot be recovered"
            )
            flags.append(f"design_note[{cid}]: survival_no_animal_ids ({design_note})")
            if inc_covs:
                flags.append(
                    f"design_flag[{cid}]: survival_covariates_unavailable_without_animal_ids "
                    f"(covariates {inc_covs} cannot be adjusted without animal IDs)"
                )

        sc_entry: dict[str, Any] = {
            "time_column": time_col,
            "event_column": event_col,
            "time_unit": cdoc.get("time_unit"),
            "n_treated": n_treated,
            "n_control": n_control,
            "events_treated": events_treated,
            "events_control": events_control,
            "animal_ids_present": ids_present,
            "unrecoverable_without_animal_ids": (
                []
                if ids_present
                else [
                    "individual_level_pairing_with_molecular_or_clinical_measurements",
                    "cross_panel_per_animal_covariate_adjustment",
                ]
            ),
            "design_note": design_note,
        }
        if "padded_count" in surv_attr_meta:
            sc_entry["padded_count"] = int(surv_attr_meta["padded_count"])
            sc_entry["padded_by_group"] = dict(surv_attr_meta.get("padded_by_group") or {})
            sc_entry["censor_time"] = surv_attr_meta.get("censor_time")
        survival_contrasts[cid] = sc_entry
    return survival_contrasts


TABLES_RECORD_NAME = "tables_record.json"
SAMPLES_TABLE_NAME = "samples.parquet"
MATRIX_TABLE_NAME = "matrix.parquet"
MATRIX_INDEX_COLUMN = "feature_id"
TABLES_RECORD_VERSION = 1
UNMAPPED_FEATURES_FILE = "unmapped_features.csv"
UNMAPPED_FEATURES_COLUMNS = ("dataset_id", "feature_id", "source_id", "status", "reason")
MAX_UNMAPPED_FEATURES_ROWS = 1_000_000
MAX_UNMAPPED_FEATURES_BYTES = 100 * 1024 * 1024
READER_EXCLUSIONS_FILE = "exclusions.csv"
READER_EXCLUSIONS_COLUMNS = ("dataset_id", "source_file", "format", "kind", "item_id", "count", "reason")
MAX_READER_EXCLUSIONS_ROWS = 1_000_000
MAX_READER_EXCLUSIONS_BYTES = 100 * 1024 * 1024
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
WRONG_FEATURE_ID_RE = re.compile(
    r"^(?:"
    r"ENS[A-Z]*[TPE][0-9]{6,}(?:\.[0-9]+)?|"
    r"FB(?:tr|pp)[0-9]+|"
    r"(?:NM|NR|XM|XR|NP|XP|WP|YP)_[0-9]+(?:\.[0-9]+)?|"
    r"[0-9]+_(?:[sx]?_?at)|ILMN_[0-9]+|A_[0-9]+_P[0-9]+|"
    r"[0-9]+"
    r")$",
    re.IGNORECASE,
)
OTHER_ENSEMBL_GENE_RE = re.compile(r"^(ENS[A-Z]*G)[0-9]{6,}(?:\.[0-9]+)?$", re.IGNORECASE)
ENSEMBL_GENE_PREFIX_BY_TAXON = {
    "NCBITaxon:7955": "ENSDARG",
    "NCBITaxon:8364": "ENSXETG",
    "NCBITaxon:9031": "ENSGALG",
    "NCBITaxon:9544": "ENSMMUG",
    "NCBITaxon:9606": "ENSG",
    "NCBITaxon:9615": "ENSCAFG",
    "NCBITaxon:9823": "ENSSSCG",
    "NCBITaxon:9913": "ENSBTAG",
    "NCBITaxon:10090": "ENSMUSG",
    "NCBITaxon:10116": "ENSRNOG",
}


def _sanitize_csv_cell(value: str) -> str:
    """Strip control/newline characters and neutralize spreadsheet formula prefixes."""
    raw = str(value)
    has_formula_prefix = bool(raw) and (raw[0] in _CSV_FORMULA_PREFIXES or raw.lstrip()[:1] in _CSV_FORMULA_PREFIXES)
    cleaned = _CONTROL_CHARS_RE.sub(" ", raw)
    if not has_formula_prefix and cleaned:
        has_formula_prefix = cleaned[0] in _CSV_FORMULA_PREFIXES or cleaned.lstrip()[:1] in _CSV_FORMULA_PREFIXES
    return f"'{cleaned}" if has_formula_prefix else cleaned


def _check_regular_target_dir(out_dir: str | Path) -> Path:
    out_path = Path(out_dir)
    if out_path.is_symlink():
        raise ValueError(f"Refusing output directory that is a symlink: {out_path}")
    if out_path.exists() and not out_path.is_dir():
        raise ValueError(f"Output path is not a directory: {out_path}")
    return out_path


def _check_regular_or_missing_file(target: Path, label: str) -> os.stat_result | None:
    try:
        st = target.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Refusing {label} that is a symlink: {target}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing {label} that is not a regular file: {target}")
    return st


def _remove_regular_csv(out_dir: str | Path, filename: str) -> None:
    """Remove a stale regular CSV if present, refusing symlinks or non-regular files."""
    out_path = _check_regular_target_dir(out_dir)
    if not out_path.exists():
        return
    target = out_path / filename
    if _check_regular_or_missing_file(target, filename) is not None:
        target.unlink()


def _write_sanitized_csv(
    out_dir: str | Path,
    filename: str,
    columns: tuple[str, ...],
    rows: list[dict[str, str]],
    *,
    max_rows: int,
    max_bytes: int,
) -> Path:
    """Atomically write a formula-sanitized CSV artifact, refusing symlinks and exceeding caps."""
    if len(rows) > max_rows:
        raise ValueError(f"{filename} has {len(rows)} rows, exceeding cap of {max_rows}")
    out_path = _check_regular_target_dir(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    target = out_path / filename
    _check_regular_or_missing_file(target, filename)

    fd, tmp_name = tempfile.mkstemp(dir=out_path, prefix=f".{filename}.")
    total_bytes = 0
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            line_buf = io.StringIO()
            writer = csv.DictWriter(line_buf, fieldnames=list(columns), lineterminator="\n")

            def _flush_buf() -> None:
                nonlocal total_bytes
                chunk = line_buf.getvalue()
                line_buf.seek(0)
                line_buf.truncate(0)
                total_bytes += len(chunk.encode("utf-8"))
                if total_bytes > max_bytes:
                    raise ValueError(f"{filename} exceeds byte cap of {max_bytes}")
                fh.write(chunk)

            writer.writeheader()
            _flush_buf()
            for row in rows:
                writer.writerow({col: _sanitize_csv_cell(row.get(col, "")) for col in columns})
                _flush_buf()
        os.chmod(tmp_name, 0o644)
        _check_regular_or_missing_file(target, filename)
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def remove_unmapped_features_csv(out_dir: str | Path) -> None:
    """Remove a stale regular unmapped_features.csv if present, refusing symlinks or non-regular files."""
    _remove_regular_csv(out_dir, UNMAPPED_FEATURES_FILE)


def write_unmapped_features_csv(
    out_dir: str | Path,
    dataset_id: str,
    unmapped_features: list[str],
    *,
    max_rows: int = MAX_UNMAPPED_FEATURES_ROWS,
    max_bytes: int = MAX_UNMAPPED_FEATURES_BYTES,
) -> Path:
    """Write the per-dataset unmapped_features.csv artifact listing every feature kept as unresolved."""
    if len(unmapped_features) > max_rows:
        raise ValueError(f"unmapped_features has {len(unmapped_features)} rows, exceeding cap of {max_rows}")
    rows: list[dict[str, str]] = []
    for fid in unmapped_features:
        fid_str = str(fid)
        raw_source = fid_str[len("UNRESOLVED:"):].strip() if fid_str.startswith("UNRESOLVED:") else fid_str
        rows.append(
            {
                "dataset_id": str(dataset_id),
                "feature_id": fid_str,
                "source_id": raw_source,
                "status": "kept_unresolved",
                "reason": "unmapped_feature",
            }
        )
    return _write_sanitized_csv(
        out_dir,
        UNMAPPED_FEATURES_FILE,
        UNMAPPED_FEATURES_COLUMNS,
        rows,
        max_rows=max_rows,
        max_bytes=max_bytes,
    )


def remove_reader_exclusions_csv(out_dir: str | Path) -> None:
    """Remove a stale regular exclusions.csv if present, refusing symlinks or non-regular files."""
    _remove_regular_csv(out_dir, READER_EXCLUSIONS_FILE)


def write_reader_exclusions_csv(
    out_dir: str | Path,
    dataset_id: str,
    reader_exclusions: list[dict[str, Any]],
    *,
    max_rows: int = MAX_READER_EXCLUSIONS_ROWS,
    max_bytes: int = MAX_READER_EXCLUSIONS_BYTES,
) -> Path:
    """Write the per-dataset exclusions.csv artifact recording reader-dropped features, cells, and unmatched barcodes."""
    if len(reader_exclusions) > max_rows:
        raise ValueError(f"reader_exclusions has {len(reader_exclusions)} rows, exceeding cap of {max_rows}")
    rows = [
        {
            "dataset_id": str(dataset_id),
            "source_file": str(item.get("source_file", "")),
            "format": str(item.get("format", "")),
            "kind": str(item.get("kind", "")),
            "item_id": str(item.get("item_id", "")),
            "count": str(item.get("count", 1)),
            "reason": str(item.get("reason", "")),
        }
        for item in reader_exclusions
    ]
    return _write_sanitized_csv(
        out_dir,
        READER_EXCLUSIONS_FILE,
        READER_EXCLUSIONS_COLUMNS,
        rows,
        max_rows=max_rows,
        max_bytes=max_bytes,
    )


_READER_REPORT_INT_FIELDS = (
    "n_features_total",
    "n_features_kept",
    "n_features_dropped",
    "n_cells_total",
    "n_cells_kept",
    "n_cells_dropped",
    "n_requested_unmatched",
)
_READER_REPORT_STR_FIELDS = ("source_file", "format")
_READER_REPORT_OPT_STR_OR_NONE_FIELDS = ("matrix_field", "data_dtype")
_READER_REPORT_OPT_FLOAT_FIELDS = ("estimated_pseudobulk_mb", "estimated_sparse_mb", "estimated_dense_mb")


def _reject_nonfinite_json_constant(token: str) -> Any:
    raise ValueError(f"Non-finite JSON constant is not allowed: {token}")


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _validate_reader_reports(loaded_reports: Any) -> list[dict[str, Any]]:
    if not isinstance(loaded_reports, list) or not all(isinstance(r, dict) for r in loaded_reports):
        raise ValueError("expected list of objects")
    total_exclusions = 0
    for idx, rep in enumerate(loaded_reports):
        for field_name in _READER_REPORT_STR_FIELDS:
            if field_name not in rep or not isinstance(rep[field_name], str):
                raise ValueError(f"report[{idx}].{field_name} must be a string")
        for field_name in _READER_REPORT_OPT_STR_OR_NONE_FIELDS:
            if field_name in rep and rep[field_name] is not None and not isinstance(rep[field_name], str):
                raise ValueError(f"report[{idx}].{field_name} must be a string or null")
        if "has_fractional_values" not in rep or not isinstance(rep["has_fractional_values"], bool):
            raise ValueError(f"report[{idx}].has_fractional_values must be a boolean")
        for field_name in _READER_REPORT_INT_FIELDS:
            if field_name not in rep or not _is_nonneg_int(rep[field_name]):
                raise ValueError(f"report[{idx}].{field_name} must be a non-negative integer")
        if "nnz" in rep and not _is_nonneg_int(rep["nnz"]):
            raise ValueError(f"report[{idx}].nnz must be a non-negative integer")
        for field_name in _READER_REPORT_OPT_FLOAT_FIELDS:
            if field_name in rep:
                val = rep[field_name]
                if (
                    isinstance(val, bool)
                    or not isinstance(val, (int, float))
                    or not math.isfinite(float(val))
                    or float(val) < 0.0
                ):
                    raise ValueError(f"report[{idx}].{field_name} must be a finite non-negative number")
        for list_field in ("dropped_features", "unmatched_barcodes"):
            if list_field in rep:
                seq = rep[list_field]
                if not isinstance(seq, list) or not all(isinstance(x, str) for x in seq):
                    raise ValueError(f"report[{idx}].{list_field} must be a list of strings")
        if "dropped_feature_types" in rep:
            dft = rep["dropped_feature_types"]
            if not isinstance(dft, dict) or not all(isinstance(k, str) and _is_nonneg_int(v) for k, v in dft.items()):
                raise ValueError(f"report[{idx}].dropped_feature_types must map strings to non-negative integers")
        n_excl = 0
        if "exclusions" in rep:
            excl_list = rep["exclusions"]
            if not isinstance(excl_list, list):
                raise ValueError(f"report[{idx}].exclusions must be a list of objects")
            n_excl = len(excl_list)
            if total_exclusions + n_excl > MAX_READER_EXCLUSIONS_ROWS:
                raise ValueError(f"reader_reports exclusions exceed row cap of {MAX_READER_EXCLUSIONS_ROWS}")
            for ex_idx, item in enumerate(excl_list):
                if not isinstance(item, dict):
                    raise ValueError(f"report[{idx}].exclusions[{ex_idx}] must be an object")
                for key in ("kind", "id", "reason"):
                    if key not in item or not isinstance(item[key], str):
                        raise ValueError(f"report[{idx}].exclusions[{ex_idx}].{key} must be a string")
                if "count" in item and not _is_nonneg_int(item["count"]):
                    raise ValueError(f"report[{idx}].exclusions[{ex_idx}].count must be a non-negative integer")
                for key in ("source_file", "format"):
                    if key in item and not isinstance(item[key], str):
                        raise ValueError(f"report[{idx}].exclusions[{ex_idx}].{key} must be a string")
        total_exclusions += n_excl + (1 if rep["n_cells_dropped"] > 0 else 0)
        if total_exclusions > MAX_READER_EXCLUSIONS_ROWS:
            raise ValueError(f"reader_reports exclusions exceed row cap of {MAX_READER_EXCLUSIONS_ROWS}")
    return loaded_reports


def _validate_reader_exclusions(ex_list: Any) -> list[dict[str, Any]]:
    if not isinstance(ex_list, list) or len(ex_list) > MAX_READER_EXCLUSIONS_ROWS:
        raise ValueError(f"Malformed {TABLES_RECORD_NAME}: reader_exclusions must be a bounded list of JSON objects")
    for idx, item in enumerate(ex_list):
        if not isinstance(item, dict):
            raise ValueError(f"Malformed {TABLES_RECORD_NAME}: reader_exclusions[{idx}] must be a JSON object")
        for key in ("source_file", "format", "kind", "item_id", "reason"):
            if key not in item or not isinstance(item[key], str):
                raise ValueError(f"Malformed {TABLES_RECORD_NAME}: reader_exclusions[{idx}].{key} must be a string")
        if "count" not in item or not _is_nonneg_int(item["count"]):
            raise ValueError(f"Malformed {TABLES_RECORD_NAME}: reader_exclusions[{idx}].count must be a non-negative integer")
    return ex_list


def _extract_reader_exclusions_and_summaries(
    reader_reports: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    exclusions: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    for rep in reader_reports:
        source_file = str(rep.get("source_file", ""))
        fmt = str(rep.get("format", ""))
        summaries.append(
            {
                "source_file": source_file,
                "format": fmt,
                "matrix_field": rep.get("matrix_field"),
                "data_dtype": rep.get("data_dtype"),
                "has_fractional_values": bool(rep.get("has_fractional_values", False)),
                "n_features_total": int(rep.get("n_features_total", 0)),
                "n_features_kept": int(rep.get("n_features_kept", 0)),
                "n_features_dropped": int(rep.get("n_features_dropped", 0)),
                "n_cells_total": int(rep.get("n_cells_total", 0)),
                "n_cells_kept": int(rep.get("n_cells_kept", 0)),
                "n_cells_dropped": int(rep.get("n_cells_dropped", 0)),
                "n_requested_unmatched": int(rep.get("n_requested_unmatched", 0)),
            }
        )
        for item in rep.get("exclusions", ()):
            exclusions.append(
                {
                    "source_file": source_file,
                    "format": fmt,
                    "kind": str(item.get("kind", "")),
                    "item_id": str(item.get("id", "")),
                    "count": 1,
                    "reason": str(item.get("reason", "")),
                }
            )
        n_cells_dropped = int(rep.get("n_cells_dropped", 0))
        n_cells_total = int(rep.get("n_cells_total", 0))
        if n_cells_dropped > 0:
            exclusions.append(
                {
                    "source_file": source_file,
                    "format": fmt,
                    "kind": "cells",
                    "item_id": f"{source_file}:unrequested_cells" if source_file else "unrequested_cells",
                    "count": n_cells_dropped,
                    "reason": f"dropped_{n_cells_dropped}_of_{n_cells_total}_cells_not_in_cell_barcodes",
                }
            )
    return exclusions, summaries


def _check_reader_reports_scale(
    reader_reports: list[dict[str, Any]],
    scale: str,
    errors: list[str],
    flags: list[str],
) -> None:
    if scale != "raw_counts":
        return
    for rep in reader_reports:
        source_file = str(rep.get("source_file", "<10x_input>"))
        data_dtype = str(rep.get("data_dtype", ""))
        matrix_field = str(rep.get("matrix_field", ""))
        if rep.get("has_fractional_values"):
            errors.append(
                f"Scale check failed: declared raw_counts read a real-valued 10x matrix ({source_file}, dtype={data_dtype}) "
                "containing fractional values"
            )
        elif matrix_field == "real" or data_dtype.startswith("float"):
            flags.append(
                f"real_valued_10x_matrix[{source_file}]: declared raw_counts read a floating-point 10x matrix "
                f"(dtype={data_dtype}) with integer-valued entries"
            )


def _sha256_file(path: Path) -> str:
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing non-regular file for sha256: {path}")
    h = hashlib.sha256()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise ValueError(f"Refusing non-regular or unreadable file for sha256: {path} ({exc})") from exc
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ValueError(f"Refusing non-regular file for sha256: {path}")
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def parse_dataset_to_tables(
    dataset_dir: str | Path,
    tables_dir: str | Path,
    input_dir: str | Path | None = None,
    repo_root: Path | None = None,
    execute_untrusted: bool = False,
    timeout_seconds: float | None = None,
    max_memory_gb: float | None = None,
    resource_path: str | Path | None = None,
    max_bytes: int = MAX_STAGED_FILE_BYTES,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Step 1: extract Route C datasets directly via trusted connectors, or (only with `execute_untrusted=True`)
    run contributor `parse.py`, and write samples.parquet, matrix.parquet, and tables_record.json to `tables_dir`."""
    raw_ddir = Path(dataset_dir)
    raw_in_dir = Path(input_dir) if input_dir is not None else (raw_ddir / "fixtures")
    if raw_ddir.is_symlink():
        raise AdapterExecutionError(f"Refusing dataset_dir that is a symlink: {raw_ddir}", kind="symlink")
    hijack_err = _check_dataset_root_hijack(raw_ddir)
    if hijack_err:
        raise ValueError(hijack_err)
    if raw_in_dir.is_symlink():
        raise AdapterExecutionError(f"Refusing input_dir that is a symlink: {raw_in_dir}", kind="symlink")
    if (raw_ddir / "parse.py").is_symlink():
        raise AdapterExecutionError(f"Refusing parse.py that is a symlink: {raw_ddir / 'parse.py'}", kind="symlink")

    ddir = raw_ddir.resolve()
    in_dir = raw_in_dir.resolve()
    root = find_repo_root(repo_root) if repo_root is not None else find_repo_root(None)
    if root == ddir or ddir in root.parents:
        raise ValueError(f"Dataset directory '{ddir}' cannot act as repository root '{root}'")
    if repo_root is None:
        mismatch_err = _check_dataset_checkout_mismatch(ddir, root)
        if mismatch_err:
            raise ValueError(mismatch_err)

    def _cleanup_stale_tables_exclusions() -> None:
        tpath = Path(tables_dir)
        if not tpath.is_symlink() and tpath.is_dir():
            remove_reader_exclusions_csv(tpath)

    manifest_path = ddir / "manifest.yaml"
    manifest_pre: Any = None
    if manifest_path.exists() and not manifest_path.is_symlink():
        manifest_raw = read_regular_file(
            manifest_path, max_bytes=MAX_COMMITTED_SAMPLE_SHEET_BYTES, label="manifest.yaml"
        )
        manifest_pre = yaml.safe_load(manifest_raw.decode("utf-8"))
    is_route_c = isinstance(manifest_pre, dict) and "route_c" in manifest_pre

    if not is_route_c and not execute_untrusted:
        raise PermissionError(
            "Refusing to execute contributor parse.py directly on host. "
            "Run inside Apptainer (--inside-container / hpc/slurm_worker.sh) or pass execute_untrusted=True (--i-wrote-this-adapter)."
        )

    static_res, _ = check_dataset_dir(
        raw_ddir if is_route_c else ddir,
        input_dir=input_dir,
        repo_root=root,
        execute_untrusted=False,
        static_only=False,
        timeout_seconds=timeout_seconds,
        max_memory_gb=max_memory_gb,
        resource_path=resource_path,
        extract_route_c=False,
    )
    if not static_res.passed:
        _cleanup_stale_tables_exclusions()
        raise ValueError(f"Dataset failed static checks: {static_res.hard_errors}")

    if Path(tables_dir).is_symlink():
        raise ValueError(f"Refusing tables directory that is a symlink: {tables_dir}")
    out = Path(tables_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)

    reader_reports: list[dict[str, Any]] = []
    provenance: dict[str, Any] | None = None
    if is_route_c:
        from a4b.route_c import extract_route_c_dataset

        _cleanup_stale_tables_exclusions()
        samples_df, matrix_df, provenance = extract_route_c_dataset(
            raw_ddir,
            input_dir=input_dir,
            resource_path=resource_path,
            out_dir=out,
            repo_root=root,
            max_bytes=max_bytes,
            timeout=timeout,
        )
    else:
        manifest_pre = yaml.safe_load(read_regular_file(ddir / "manifest.yaml").decode("utf-8"))
        try:
            with _prepared_execution_input_dir(ddir, in_dir, manifest_pre) as exec_in_dir:
                samples_df, matrix_df = _execute_adapter(
                    ddir / "parse.py",
                    exec_in_dir,
                    repo_root=root,
                    timeout_seconds=timeout_seconds,
                    max_memory_gb=max_memory_gb,
                    reader_reports=reader_reports,
                )
        except (AdapterConfigError, AdapterExecutionError):
            _cleanup_stale_tables_exclusions()
            raise
        except Exception as exc:
            _cleanup_stale_tables_exclusions()
            raise ValueError(f"Adapter execution failed: {exc}") from exc
    if not isinstance(samples_df, pd.DataFrame) or not isinstance(matrix_df, pd.DataFrame):
        _cleanup_stale_tables_exclusions()
        raise ValueError("Adapter must return (samples_df, matrix_df) as two pandas DataFrames")
    if not all(isinstance(c, str) for c in [*samples_df.columns, *matrix_df.columns]):
        _cleanup_stale_tables_exclusions()
        raise ValueError("Adapter tables must have string column names")
    if MATRIX_INDEX_COLUMN in matrix_df.columns:
        _cleanup_stale_tables_exclusions()
        raise ValueError(f"matrix_df must not have a sample column named '{MATRIX_INDEX_COLUMN}'")

    pq.write_table(pa.Table.from_pandas(samples_df, preserve_index=False), out / SAMPLES_TABLE_NAME, compression="zstd")
    matrix_out = matrix_df.rename_axis(MATRIX_INDEX_COLUMN).reset_index()
    pq.write_table(pa.Table.from_pandas(matrix_out, preserve_index=False), out / MATRIX_TABLE_NAME, compression="zstd")

    manifest = yaml.safe_load(read_regular_file(ddir / "manifest.yaml").decode("utf-8"))
    reg = Registry.load(root)
    unmapped_features = [
        fid for raw_fid in matrix_df.index
        if isinstance(raw_fid, str)
        and (fid := raw_fid.strip())
        and (fid.startswith("UNRESOLVED:") or reg.get(fid) is None)
    ]
    record: dict[str, Any] = {
        "record_version": TABLES_RECORD_VERSION,
        "dataset_id": manifest["dataset_id"],
        "manifest_sha256": _sha256_file(ddir / "manifest.yaml"),
        "files": {
            SAMPLES_TABLE_NAME: {
                "sha256": _sha256_file(out / SAMPLES_TABLE_NAME),
                "n_rows": len(samples_df),
                "n_columns": len(samples_df.columns),
            },
            MATRIX_TABLE_NAME: {
                "sha256": _sha256_file(out / MATRIX_TABLE_NAME),
                "n_rows": len(matrix_df),
                "n_columns": len(matrix_df.columns),
            },
        },
    }
    if provenance is not None:
        record["route"] = "route_c"
        record["prequantified_source"] = provenance["prequantified_source"]
        record["route_c_exclusions"] = provenance["exclusions"]
        if provenance.get("exclusions_file"):
            record["exclusions_file"] = provenance["exclusions_file"]
    surv_meta = samples_df.attrs.get("survival_metadata")
    if isinstance(surv_meta, dict):
        record["survival_metadata"] = surv_meta
    if unmapped_features:
        write_unmapped_features_csv(out, manifest["dataset_id"], unmapped_features)
        record["n_unmapped_features"] = len(unmapped_features)
        record["unmapped_features_file"] = UNMAPPED_FEATURES_FILE
    else:
        remove_unmapped_features_csv(out)
    reader_exclusions, reader_summaries = _extract_reader_exclusions_and_summaries(reader_reports)
    if reader_summaries:
        record["reader_reports"] = reader_summaries
    if reader_exclusions:
        write_reader_exclusions_csv(out, manifest["dataset_id"], reader_exclusions)
        record["reader_exclusions"] = reader_exclusions
        record["n_reader_exclusions"] = len(reader_exclusions)
        record["exclusions_file"] = READER_EXCLUSIONS_FILE
    elif not is_route_c:
        remove_reader_exclusions_csv(out)
    (out / TABLES_RECORD_NAME).write_text(json.dumps(record, indent=2), encoding="utf-8")
    return record


def _read_untrusted_file(path: Path, what: str, *, max_bytes: int | None = None) -> bytes:
    """Read a regular file that step 1 may have tampered with. Symlinks, FIFOs, sockets, and directories are refused."""
    try:
        return read_regular_file(path, max_bytes=max_bytes)
    except FileNotFoundError as exc:
        raise ValueError(f"Missing {what}: {path}") from exc
    except ValueError as exc:
        if path.is_symlink():
            raise ValueError(f"Refusing {what} that is a symlink: {path}") from exc
        if "exceeds maximum size" in str(exc):
            raise ValueError(f"{what} exceeds size cap of {max_bytes} bytes: {path}") from exc
        raise ValueError(f"Refusing {what} that is not a regular file: {path}") from exc
    except OSError as exc:
        raise ValueError(f"Cannot open {what} {path}: {exc}") from exc


def _require_real_dir(tables_dir: Path) -> None:
    if tables_dir.is_symlink():
        raise ValueError(f"Refusing tables directory that is a symlink: {tables_dir}")
    if not tables_dir.is_dir():
        raise ValueError(f"Missing tables directory: {tables_dir}")


def hash_tables(tables_dir: str | Path) -> dict[str, str]:
    """sha256 of each step-1 table. Call from trusted code after step 1 returns; step 2 checks against these."""
    tdir = Path(tables_dir)
    _require_real_dir(tdir)
    return {
        name: hashlib.sha256(_read_untrusted_file(tdir / name, f"table {name}")).hexdigest()
        for name in (SAMPLES_TABLE_NAME, MATRIX_TABLE_NAME)
    }


def load_dataset_tables(
    tables_dir: str | Path, dataset_dir: str | Path, trusted_sha256: dict[str, str]
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Read the step-1 tables as untrusted data. Integrity comes only from `trusted_sha256` (computed by trusted
    code); each file is read once and parsed from the same bytes it was hashed on. tables_record.json is a
    description of step 1's output and is checked for consistency, never for integrity."""
    tdir = Path(tables_dir)
    ddir = Path(dataset_dir)
    if set(trusted_sha256) != {SAMPLES_TABLE_NAME, MATRIX_TABLE_NAME}:
        raise ValueError(f"trusted_sha256 must have exactly {SAMPLES_TABLE_NAME} and {MATRIX_TABLE_NAME}")
    _require_real_dir(tdir)
    record_bytes = _read_untrusted_file(tdir / TABLES_RECORD_NAME, f"{TABLES_RECORD_NAME} (run step 1, parse-dataset, first)")
    try:
        record = json.loads(record_bytes.decode("utf-8"), parse_constant=_reject_nonfinite_json_constant)
        version = record["record_version"]
        dataset_id = record["dataset_id"]
        files = record["files"]
        manifest_sha = record["manifest_sha256"]
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Malformed {TABLES_RECORD_NAME}: {exc!r}") from exc
    if version != TABLES_RECORD_VERSION:
        raise ValueError(f"Unsupported {TABLES_RECORD_NAME} record_version {version!r}")
    if not isinstance(dataset_id, str) or not dataset_id:
        raise ValueError(f"Malformed {TABLES_RECORD_NAME}: dataset_id must be a non-empty string, got {dataset_id!r}")
    if not isinstance(files, dict) or set(files) != {SAMPLES_TABLE_NAME, MATRIX_TABLE_NAME}:
        raise ValueError(f"{TABLES_RECORD_NAME} must list exactly {SAMPLES_TABLE_NAME} and {MATRIX_TABLE_NAME}")

    manifest_path = ddir / "manifest.yaml"
    if not manifest_path.is_file():
        raise ValueError(f"Missing manifest.yaml in {ddir}")
    if _sha256_file(manifest_path) != manifest_sha:
        raise ValueError("manifest.yaml has changed since step 1 wrote the tables (manifest_sha256 mismatch)")

    frames: dict[str, pd.DataFrame] = {}
    for name in (SAMPLES_TABLE_NAME, MATRIX_TABLE_NAME):
        try:
            n_rows, n_cols = files[name]["n_rows"], files[name]["n_columns"]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"Malformed {TABLES_RECORD_NAME} entry for {name}: {exc!r}") from exc
        data = _read_untrusted_file(tdir / name, f"table {name}")
        actual_sha = hashlib.sha256(data).hexdigest()
        if actual_sha != trusted_sha256[name]:
            raise ValueError(f"Table {name} changed since it was hashed by the trusted caller: sha256 {actual_sha} != {trusted_sha256[name]}")
        try:
            df = pq.read_table(pa.BufferReader(data)).to_pandas(ignore_metadata=True)
        except (pa.ArrowException, OSError) as exc:
            raise ValueError(f"Table {name} is not readable Parquet: {exc}") from exc
        if name == MATRIX_TABLE_NAME:
            if MATRIX_INDEX_COLUMN not in df.columns:
                raise ValueError(f"Table {name} has no '{MATRIX_INDEX_COLUMN}' column")
            df = df.set_index(MATRIX_INDEX_COLUMN)
        if (len(df), len(df.columns)) != (n_rows, n_cols):
            raise ValueError(f"Table {name} shape {(len(df), len(df.columns))} != recorded {(n_rows, n_cols)}")
        frames[name] = df

    if "survival_metadata" in record:
        if not isinstance(record["survival_metadata"], dict):
            raise ValueError(f"Malformed {TABLES_RECORD_NAME}: survival_metadata must be a JSON object")
        frames[SAMPLES_TABLE_NAME].attrs["survival_metadata"] = record["survival_metadata"]
    if "reader_reports" in record:
        try:
            _validate_reader_reports(record["reader_reports"])
        except ValueError as exc:
            raise ValueError(f"Malformed {TABLES_RECORD_NAME}: reader_reports invalid ({exc})") from exc
    if "reader_exclusions" in record:
        _validate_reader_exclusions(record["reader_exclusions"])
    if "n_reader_exclusions" in record:
        n_excl = record["n_reader_exclusions"]
        if not _is_nonneg_int(n_excl):
            raise ValueError(f"Malformed {TABLES_RECORD_NAME}: n_reader_exclusions must be a non-negative integer")
        if "reader_exclusions" in record and n_excl != len(record["reader_exclusions"]):
            raise ValueError(
                f"Malformed {TABLES_RECORD_NAME}: n_reader_exclusions ({n_excl}) != len(reader_exclusions) "
                f"({len(record['reader_exclusions'])})"
            )

    return frames[SAMPLES_TABLE_NAME], frames[MATRIX_TABLE_NAME], record
