"""Lightweight shared helpers (no optional dataset/stats dependencies)."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import stat
import tempfile
from types import ModuleType

# LAYERS is the display order (view files, CLI choices). STRICTNESS orders layers from least to most restrictive:
# a known-restricted input makes a row restricted, and unreviewed is never open_core or share_alike.
LAYERS = ("open_core", "share_alike", "restricted", "unreviewed")
STRICTNESS = ("open_core", "share_alike", "unreviewed", "restricted")

DATASETS_PACKAGES = frozenset({"numpy", "scipy", "pandas", "openpyxl", "pyarrow", "statsmodels"})
INSTALL_DATASETS_HINT = 'pip install -e ".[datasets]"'

INDEPENDENCE = {
    "different_datasets": (
        "two claims of different papers count as two when every experiment behind both names its "
        "datasets by ID and no ID is shared; when the data behind one of them are not all named, "
        "when no dataset ID named behind either is shared or appears anywhere in the other "
        "paper's entry"
    ),
    "different_paper_ids": "two claims of different papers count as two when neither names a dataset ID behind it",
}


class MissingDatasetsDependencyError(ImportError):
    """Raised when an optional `[datasets]` package is needed but not installed."""


def import_datasets_module(module_name: str, command: str) -> ModuleType:
    """Import an optional-dependency module, rewriting missing `[datasets]` package errors clearly."""
    try:
        return importlib.import_module(module_name)
    except MissingDatasetsDependencyError:
        raise
    except ModuleNotFoundError as exc:
        pkg = (exc.name or "").split(".")[0]
        if pkg in DATASETS_PACKAGES:
            raise MissingDatasetsDependencyError(
                f"{command} requires optional dataset dependency {pkg!r}. "
                f"Install dataset dependencies with: {INSTALL_DATASETS_HINT}"
            ) from exc
        raise


def strictest(layers) -> str:
    return max(layers, key=STRICTNESS.index)


def read_regular_file(path: str | Path, *, max_bytes: int | None = None) -> bytes:
    """Read a file, refusing a symlink, FIFO/device, or anything above max_bytes."""
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        with os.fdopen(fd, "rb", closefd=False) as f:
            if max_bytes is None:
                return f.read()
            data = f.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise ValueError(f"{path} exceeds maximum size of {max_bytes} bytes")
            return data
    finally:
        os.close(fd)


def prepare_out_dir(out_dir: str | Path, names: list[str]) -> Path:
    """Create out_dir if needed; refuse a symlinked folder or any existing output file."""
    out = Path(out_dir)
    if out.is_symlink():
        raise ValueError(f"{out} is a symlink; refused")
    out.mkdir(parents=True, exist_ok=True)
    existing = [n for n in names if (out / n).exists() or (out / n).is_symlink()]
    if existing:
        raise FileExistsError(f"{out} already holds {existing}; remove them first, results are never overwritten")
    return out


def write_bytes_new(path: Path, data: bytes) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, 0o644)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)
