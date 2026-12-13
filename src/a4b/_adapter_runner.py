"""Isolated subprocess entrypoint for executing untrusted dataset adapters (`parse.py`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import traceback
import types
from typing import Any


def _write_meta(ipc_dir: Path, payload: dict[str, Any]) -> None:
    tmp_path = ipc_dir / "meta.json.tmp"
    final_path = ipc_dir / "meta.json"
    tmp_path.write_text(json.dumps(payload), encoding="utf-8")
    os.replace(tmp_path, final_path)


def _read_regular_utf8(path: Path) -> str:
    from a4b._common import read_regular_file

    return read_regular_file(path).decode("utf-8")


def _serialize_frame(df: Any, out_path: Path, index_prefix: str, pq: Any, pa: Any, pd: Any) -> dict[str, Any]:
    default_range = (
        isinstance(df.index, pd.RangeIndex)
        and df.index.start == 0
        and df.index.step == 1
        and df.index.name is None
    )
    if default_range:
        pq.write_table(pa.Table.from_pandas(df, preserve_index=False), out_path, compression="zstd")
        return {"preserve_index": False, "index_col": None, "index_name": None}

    idx_col = index_prefix
    cols = set(df.columns)
    while idx_col in cols:
        idx_col = f"_{idx_col}"
    out_df = df.copy()
    out_df.insert(0, idx_col, df.index.to_numpy())
    pq.write_table(pa.Table.from_pandas(out_df, preserve_index=False), out_path, compression="zstd")
    idx_name = df.index.name
    if idx_name is not None and not isinstance(idx_name, (str, int, float)):
        idx_name = str(idx_name)
    return {"preserve_index": True, "index_col": idx_col, "index_name": idx_name}


def main(argv: list[str]) -> int:
    if len(argv) != 5:
        print("usage: _adapter_runner.py <src_dir> <parse_py> <input_dir> <ipc_dir>", file=sys.stderr)
        return 2

    src_dir, parse_py_str, input_dir_str, ipc_dir_str = argv[1:5]
    # Clear runner paths from sys.argv before executing contributor code.
    sys.argv = [parse_py_str]
    if src_dir and src_dir not in sys.path:
        sys.path.insert(0, src_dir)

    ipc_dir = Path(ipc_dir_str)
    try:
        ipc_st = os.lstat(ipc_dir)
    except OSError as exc:
        print(f"Invalid IPC directory {ipc_dir}: {exc}", file=sys.stderr)
        return 2
    if stat.S_ISLNK(ipc_st.st_mode) or not stat.S_ISDIR(ipc_st.st_mode):
        print(f"Invalid IPC directory: {ipc_dir}", file=sys.stderr)
        return 2

    parse_py = Path(parse_py_str)
    input_dir = Path(input_dir_str)
    try:
        in_st = os.lstat(input_dir)
    except OSError as exc:
        _write_meta(ipc_dir, {"ok": False, "error_type": "startup_error", "error": f"Invalid input_dir {input_dir}: {exc}"})
        return 1
    if stat.S_ISLNK(in_st.st_mode) or not stat.S_ISDIR(in_st.st_mode):
        _write_meta(ipc_dir, {"ok": False, "error_type": "symlink", "error": f"Invalid input_dir: {input_dir}"})
        return 1

    try:
        import pandas as pd
        import pyarrow as pa
        import pyarrow.parquet as pq
    except (MemoryError, ImportError) as exc:
        import importlib.util

        tb = traceback.format_exc()
        is_oom = (
            isinstance(exc, MemoryError)
            or any(m in tb for m in ("MemoryError", "Cannot allocate memory", "failed to map segment", "bad_alloc"))
            or (
                importlib.util.find_spec("pandas") is not None
                and importlib.util.find_spec("pyarrow") is not None
            )
        )
        err_type = "oom" if is_oom else "startup_error"
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": err_type, "error": f"{type(exc).__name__}: {exc}"})
        except (OSError, MemoryError):
            pass
        print(tb, file=sys.stderr, end="")
        return 1

    try:
        source = _read_regular_utf8(parse_py)
    except (ValueError, OSError, UnicodeDecodeError) as exc:
        err_type = "symlink" if "symlink" in str(exc).lower() else "startup_error"
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": err_type, "error": f"{type(exc).__name__}: {exc}"})
        except OSError:
            pass
        return 1

    try:
        code = compile(source, str(parse_py), "exec")
        mod = types.ModuleType("a4b_user_adapter")
        mod.__file__ = str(parse_py)
        sys.modules["a4b_user_adapter"] = mod
        import contextlib

        if os.environ.get("A4B_MAX_MEMORY_MB", "").strip() or "a4b" in source:
            from a4b import _tenx

            outer_guard: Any = _tenx._adapter_execution_guard()
        else:
            outer_guard = contextlib.nullcontext()
        reader_reports: list[dict[str, Any]] = []
        with outer_guard:
            exec(code, mod.__dict__)
            load_fn = getattr(mod, "load_dataset", None)
            if not callable(load_fn):
                _write_meta(
                    ipc_dir,
                    {"ok": False, "error_type": "invalid_output", "error": "parse.py must define callable load_dataset(input_dir)"},
                )
                return 1
            tenx_mod = sys.modules.get("a4b._tenx")
            inner_guard = (
                tenx_mod._adapter_execution_guard()
                if tenx_mod is not None and isinstance(outer_guard, contextlib.nullcontext)
                else contextlib.nullcontext()
            )
            with inner_guard:
                result = load_fn(str(input_dir))
                tenx_after = sys.modules.get("a4b._tenx")
                if tenx_after is not None:
                    reader_reports = tenx_after._get_recorded_reader_reports()
        if not isinstance(result, tuple) or len(result) != 2:
            _write_meta(
                ipc_dir,
                {
                    "ok": False,
                    "error_type": "invalid_output",
                    "error": "Adapter must return (samples_df, matrix_df) as two pandas DataFrames",
                },
            )
            return 1
        samples_df, matrix_df = result
        if not isinstance(samples_df, pd.DataFrame) or not isinstance(matrix_df, pd.DataFrame):
            _write_meta(
                ipc_dir,
                {
                    "ok": False,
                    "error_type": "invalid_output",
                    "error": "Adapter must return (samples_df, matrix_df) as two pandas DataFrames",
                },
            )
            return 1

        samples_info = _serialize_frame(samples_df, ipc_dir / "samples.parquet", "__a4b_samples_idx__", pq, pa, pd)
        surv_meta = samples_df.attrs.get("survival_metadata")
        if isinstance(surv_meta, dict):
            samples_info["survival_metadata"] = surv_meta
        matrix_info = _serialize_frame(matrix_df, ipc_dir / "matrix.parquet", "__a4b_matrix_idx__", pq, pa, pd)
        meta_payload: dict[str, Any] = {"ok": True, "samples": samples_info, "matrix": matrix_info}
        if reader_reports:
            (ipc_dir / "reader_reports.json").write_text(json.dumps(reader_reports), encoding="utf-8")
            meta_payload["reader_reports_file"] = "reader_reports.json"
        _write_meta(ipc_dir, meta_payload)
        return 0
    except MemoryError as exc:
        try:
            _write_meta(ipc_dir, {"ok": False, "error_type": "oom", "error": f"MemoryError: {exc}"})
        except (OSError, MemoryError):
            pass
        traceback.print_exc()
        return 1
    except Exception as exc:
        try:
            _write_meta(
                ipc_dir,
                {"ok": False, "error_type": "exception", "error": f"{type(exc).__name__}: {exc}"},
            )
        except OSError:
            pass
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
