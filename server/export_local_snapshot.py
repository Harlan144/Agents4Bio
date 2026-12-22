#!/usr/bin/env python3
"""Export deterministic local public snapshots with locking, fingerprinting, and atomic swap.

Coordinates with `scripts/publish_public_snapshot.py` via the shared
`<snapshot_root>/.snapshot.lock` flock: this exporter acquires an exclusive
non-blocking lock (`LOCK_EX | LOCK_NB`), while the publisher holds a shared
lock (`LOCK_SH`).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from typing import Any, Iterator

STATE_SCHEMA_VERSION = 1
STATE_FILENAME = "export_state.json"
LOCK_FILENAME = ".snapshot.lock"
RELEASES_DIRNAME = "releases"
CURRENT_LINKNAME = "current"
DEFAULT_KEEP = 2
DEFAULT_EXPORT_TIMEOUT = 1800
IO_CHUNK_BYTES = 1 << 20

_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_REQUIRED_RELEASE_FILES = (
    "snapshot_manifest.json",
    "SHA256SUMS",
    "LICENSE-DATA.md",
    "README.md",
)


class SnapshotExportError(RuntimeError):
    """Raised when snapshot export validation, locking, execution, or activation fails."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _loads_strict_json(raw: str, label: str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise SnapshotExportError(f"invalid JSON in {label}: {exc}") from exc


def _check_not_symlink_dir(path: Path, label: str, *, create: bool = False) -> Path:
    if path.is_symlink():
        raise SnapshotExportError(f"refusing symlink {label}: {path}")
    if path.exists():
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise SnapshotExportError(f"refusing symlink {label}: {path}")
        if not stat.S_ISDIR(st.st_mode):
            raise SnapshotExportError(f"{label} must be a directory: {path}")
    elif create:
        path.mkdir(parents=True, exist_ok=True)
    else:
        raise SnapshotExportError(f"required {label} does not exist: {path}")
    return path


def _resolve_input_file(
    raw_path: Path,
    label: str,
    *,
    allow_current_symlink: bool,
) -> Path:
    """Validate an input file path, optionally traversing one `current` directory symlink."""
    abs_str = os.path.abspath(os.fspath(raw_path))
    parts = Path(abs_str).parts
    if not parts:
        raise SnapshotExportError(f"invalid empty {label} path")

    cur = Path(parts[0])
    seen_current_symlink = False

    for idx, part in enumerate(parts[1:], start=1):
        is_last = idx == len(parts) - 1
        candidate = cur / part
        try:
            st = os.lstat(candidate)
        except FileNotFoundError as exc:
            raise SnapshotExportError(f"required {label} not found: {raw_path}") from exc
        except OSError as exc:
            raise SnapshotExportError(f"unable to stat {label} ({candidate}): {exc}") from exc

        if stat.S_ISLNK(st.st_mode):
            if is_last:
                raise SnapshotExportError(f"refusing symlink {label}: {candidate}")
            if not allow_current_symlink:
                raise SnapshotExportError(f"refusing symlink component in {label}: {candidate}")
            if seen_current_symlink:
                raise SnapshotExportError(f"refusing multiple symlink components in {label}: {raw_path}")
            if part != CURRENT_LINKNAME:
                raise SnapshotExportError(f"refusing non-current symlink component in {label}: {candidate}")

            target_raw = os.readlink(candidate)
            target_joined = (
                target_raw
                if os.path.isabs(target_raw)
                else os.path.join(os.fspath(cur), target_raw)
            )
            target_norm = os.path.normpath(target_joined)
            target_path = Path(target_norm)
            try:
                tst = os.lstat(target_path)
            except OSError as exc:
                raise SnapshotExportError(
                    f"unable to stat {label} symlink target {target_path}: {exc}"
                ) from exc
            if stat.S_ISLNK(tst.st_mode):
                raise SnapshotExportError(f"refusing chained symlink in {label}: {candidate} -> {target_path}")
            if not stat.S_ISDIR(tst.st_mode):
                raise SnapshotExportError(
                    f"{label} symlink target must be a directory: {candidate} -> {target_path}"
                )
            resolved_target = os.path.realpath(target_path)
            if resolved_target != os.path.normpath(os.fspath(target_path)):
                raise SnapshotExportError(
                    f"refusing chained symlink in {label} target: {candidate} -> {target_path}"
                )
            seen_current_symlink = True
            cur = target_path
            continue

        if is_last:
            if not stat.S_ISREG(st.st_mode):
                raise SnapshotExportError(f"{label} must be a regular file: {candidate}")
            cur = candidate
        else:
            if not stat.S_ISDIR(st.st_mode):
                raise SnapshotExportError(f"{label} parent is not a directory: {candidate}")
            cur = candidate

    return cur


def _sha256_regular_file(path: Path, label: str) -> tuple[str, int]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SnapshotExportError(f"refusing or unable to open {label} ({path}): {exc}") from exc
    h = hashlib.sha256()
    total = 0
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SnapshotExportError(f"{label} must be a regular file: {path}")
        for chunk in iter(lambda: fh.read(IO_CHUNK_BYTES), b""):
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


def _compute_papers_tree_sha(papers_root: Path) -> str:
    """Compute a deterministic SHA-256 over all non-hidden regular files in papers_root."""
    _check_not_symlink_dir(papers_root, "papers_root", create=False)
    entries: list[tuple[str, int, str]] = []

    def _walk(cur_dir: Path, rel_parts: tuple[str, ...]) -> None:
        for entry in sorted(os.scandir(cur_dir), key=lambda e: e.name):
            name = entry.name
            if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
                raise SnapshotExportError(f"unsafe entry name inside papers_root: {name!r}")
            full_path = cur_dir / name
            rel_posix = PurePosixPath(*rel_parts, name)
            st = os.lstat(full_path)
            if stat.S_ISLNK(st.st_mode):
                raise SnapshotExportError(f"refusing symlink inside papers_root: {rel_posix}")
            if name.startswith("."):
                if stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode):
                    continue
                raise SnapshotExportError(f"refusing special file inside papers_root: {rel_posix}")
            if stat.S_ISDIR(st.st_mode):
                _walk(full_path, (*rel_parts, name))
            elif stat.S_ISREG(st.st_mode):
                digest, size_bytes = _sha256_regular_file(full_path, f"papers_root/{rel_posix}")
                entries.append((rel_posix.as_posix(), size_bytes, digest))
            else:
                raise SnapshotExportError(f"refusing special file inside papers_root: {rel_posix}")

    _walk(papers_root, ())
    entries.sort(key=lambda item: item[0])
    outer = hashlib.sha256()
    for rel_posix, size_bytes, digest in entries:
        outer.update(f"{rel_posix}\0{size_bytes}\0{digest}\n".encode("utf-8"))
    return outer.hexdigest()


def _read_bundle_meta_commit(bundle_meta_path: Path) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(bundle_meta_path, flags)
    except OSError as exc:
        raise SnapshotExportError(f"unable to open bundle_meta ({bundle_meta_path}): {exc}") from exc
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SnapshotExportError(f"bundle_meta must be a regular file: {bundle_meta_path}")
        raw = fh.read().decode("utf-8")
    data = _loads_strict_json(raw, f"bundle_meta ({bundle_meta_path})")
    if not isinstance(data, dict):
        raise SnapshotExportError(f"bundle_meta must be a JSON object: {bundle_meta_path}")
    value = data.get("build_commit")
    if value is None:
        return None
    if not isinstance(value, str) or not _HEX40_RE.fullmatch(value):
        raise SnapshotExportError(
            f"bundle_meta build_commit must be a 40-char lowercase hex SHA, got {value!r}"
        )
    return value


def _read_sqlite_build_commit(sqlite_path: Path) -> str:
    uri = f"{sqlite_path.resolve().as_uri()}?mode=ro&immutable=1"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute("SELECT build_commit FROM meta").fetchall()
    except sqlite3.Error as exc:
        raise SnapshotExportError(f"unable to read meta.build_commit from {sqlite_path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    if len(rows) != 1:
        raise SnapshotExportError(f"expected exactly 1 row in meta table, got {len(rows)}")
    commit = str(rows[0][0] or "").strip()
    if not commit:
        raise SnapshotExportError("meta.build_commit must not be blank")
    return commit


def _compute_fingerprint(
    *,
    sqlite_sha256: str,
    papers_tree_sha: str | None,
    build_commit: str,
    include_sqlite_gz: bool,
    shard_size: int | None,
) -> str:
    payload = json.dumps(
        {
            "build_commit": build_commit,
            "include_sqlite_gz": include_sqlite_gz,
            "papers_tree_sha": papers_tree_sha,
            "shard_size": shard_size,
            "sqlite_sha256": sqlite_sha256,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@contextmanager
def _acquire_exclusive_lock(lock_path: Path) -> Iterator[None]:
    """Acquire non-blocking exclusive flock matching publish_public_snapshot.py's LOCK_SH."""
    if lock_path.is_symlink():
        raise SnapshotExportError(f"refusing symlink lock file: {lock_path}")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise SnapshotExportError(f"unable to open lock file {lock_path}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SnapshotExportError(f"lock path is not a regular file: {lock_path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise SnapshotExportError(f"snapshot lock is already held: {lock_path}") from exc
            raise SnapshotExportError(f"unable to acquire exclusive lock on {lock_path}: {exc}") from exc
    except BaseException:
        os.close(fd)
        raise
    try:
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _atomic_write_json(dest: Path, payload: dict[str, Any], mode: int = 0o644) -> None:
    if dest.is_symlink():
        raise SnapshotExportError(f"refusing symlink state file: {dest}")
    if dest.exists() and not dest.is_file():
        raise SnapshotExportError(f"state path exists and is not a regular file: {dest}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.tmp_", dir=dest.parent)
    tmp_path = Path(tmp_name)
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        if dest.is_symlink():
            raise SnapshotExportError(f"refusing symlink state file: {dest}")
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path.exists() or tmp_path.is_symlink():
            tmp_path.unlink(missing_ok=True)
        raise


def _read_state(state_path: Path) -> dict[str, Any] | None:
    if state_path.is_symlink():
        raise SnapshotExportError(f"refusing symlink state file: {state_path}")
    if not state_path.exists():
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(state_path, flags)
    except OSError as exc:
        raise SnapshotExportError(f"unable to open state file {state_path}: {exc}") from exc
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SnapshotExportError(f"state file must be a regular file: {state_path}")
        raw = fh.read().decode("utf-8")
    data = _loads_strict_json(raw, f"state file ({state_path})")
    if not isinstance(data, dict):
        raise SnapshotExportError(f"state file must contain a JSON object: {state_path}")
    return data


def _active_release_dir(snapshot_root: Path, releases_dir: Path) -> Path | None:
    current_link = snapshot_root / CURRENT_LINKNAME
    if not current_link.exists() and not current_link.is_symlink():
        return None
    if not current_link.is_symlink():
        raise SnapshotExportError(f"current path exists and is not a symlink: {current_link}")
    target_raw = os.readlink(current_link)
    target_path = (
        Path(target_raw)
        if os.path.isabs(target_raw)
        else snapshot_root / target_raw
    )
    normalized = Path(os.path.normpath(os.fspath(target_path)))
    releases_norm = Path(os.path.normpath(os.fspath(releases_dir)))
    if normalized.parent != releases_norm:
        return None
    if normalized.is_symlink() or not normalized.is_dir():
        return None
    return normalized


def _validate_release_dir(release_dir: Path) -> None:
    if release_dir.is_symlink() or not release_dir.is_dir():
        raise SnapshotExportError(f"release directory is missing or invalid: {release_dir}")
    for fname in _REQUIRED_RELEASE_FILES:
        fpath = release_dir / fname
        if fpath.is_symlink() or not fpath.is_file():
            raise SnapshotExportError(f"release missing required regular file {fname}: {release_dir}")
    data_dir = release_dir / "data"
    if data_dir.is_symlink() or not data_dir.is_dir():
        raise SnapshotExportError(f"release missing required data directory: {release_dir}")
    manifest_text = (release_dir / "snapshot_manifest.json").read_text(encoding="utf-8")
    manifest = _loads_strict_json(manifest_text, str(release_dir / "snapshot_manifest.json"))
    if not isinstance(manifest, dict):
        raise SnapshotExportError(f"release snapshot_manifest.json must be a JSON object: {release_dir}")


def _is_release_intact(release_dir: Path) -> bool:
    try:
        _validate_release_dir(release_dir)
    except SnapshotExportError:
        return False
    return True


def _swap_current_symlink(snapshot_root: Path, release_name: str) -> None:
    current_link = snapshot_root / CURRENT_LINKNAME
    if (current_link.exists() or current_link.is_symlink()) and not current_link.is_symlink():
        raise SnapshotExportError(f"refusing to replace non-symlink current path: {current_link}")
    tmp_link = snapshot_root / f".{CURRENT_LINKNAME}.tmp.{os.getpid()}.{os.urandom(4).hex()}"
    relative_target = f"{RELEASES_DIRNAME}/{release_name}"
    try:
        os.symlink(relative_target, tmp_link)
        os.replace(tmp_link, current_link)
    except BaseException:
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink(missing_ok=True)
        raise


def _choose_release_name(releases_dir: Path, fingerprint_sha256: str) -> str:
    base = f"{_utc_stamp()}_{fingerprint_sha256[:12]}"
    candidate = base
    suffix = 2
    while (releases_dir / candidate).exists() or (releases_dir / candidate).is_symlink():
        candidate = f"{base}_{suffix}"
        suffix += 1
    return candidate


def _prune_releases(releases_dir: Path, active_name: str, keep: int) -> list[str]:
    release_names: list[str] = []
    for entry in os.scandir(releases_dir):
        if entry.name.startswith("."):
            continue
        st = os.lstat(entry.path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        release_names.append(entry.name)

    release_names.sort(reverse=True)
    keep_set: set[str] = {active_name}
    for name in release_names:
        if len(keep_set) >= keep:
            break
        keep_set.add(name)

    pruned: list[str] = []
    for name in sorted(release_names):
        if name in keep_set:
            continue
        shutil.rmtree(releases_dir / name)
        pruned.append(name)
    return pruned


def export_local_snapshot(
    *,
    sqlite_path: Path,
    license_file: Path,
    snapshot_root: Path,
    papers_root: Path | None = None,
    bundle_meta_path: Path | None = None,
    export_script: Path | None = None,
    keep: int = DEFAULT_KEEP,
    include_sqlite_gz: bool = False,
    shard_size: int | None = None,
    force: bool = False,
    resolve_input_symlinks: bool = False,
    timeout: int = DEFAULT_EXPORT_TIMEOUT,
) -> dict[str, Any]:
    if isinstance(keep, bool) or keep < 1:
        raise SnapshotExportError(f"--keep must be >= 1, got {keep!r}")
    if shard_size is not None and (isinstance(shard_size, bool) or shard_size < 1):
        raise SnapshotExportError(f"--shard-size must be >= 1, got {shard_size!r}")
    if isinstance(timeout, bool) or timeout < 1:
        raise SnapshotExportError(f"timeout must be >= 1, got {timeout!r}")

    resolved_export_script = (
        Path(__file__).resolve().parent.parent / "scripts" / "export_public_snapshot.py"
        if export_script is None
        else export_script
    )
    resolved_export_script = _resolve_input_file(
        resolved_export_script,
        "export script",
        allow_current_symlink=False,
    )
    resolved_sqlite = _resolve_input_file(
        sqlite_path,
        "sqlite input",
        allow_current_symlink=resolve_input_symlinks,
    )
    resolved_license = _resolve_input_file(
        license_file,
        "license file",
        allow_current_symlink=resolve_input_symlinks,
    )
    resolved_bundle_meta: Path | None = None
    if bundle_meta_path is not None:
        resolved_bundle_meta = _resolve_input_file(
            bundle_meta_path,
            "bundle_meta",
            allow_current_symlink=resolve_input_symlinks,
        )

    papers_tree_sha: str | None = None
    if papers_root is not None:
        _check_not_symlink_dir(papers_root, "papers_root", create=False)
        papers_tree_sha = _compute_papers_tree_sha(papers_root)

    _check_not_symlink_dir(snapshot_root, "snapshot_root", create=True)
    releases_dir = _check_not_symlink_dir(snapshot_root / RELEASES_DIRNAME, "releases dir", create=True)
    lock_path = snapshot_root / LOCK_FILENAME
    state_path = snapshot_root / STATE_FILENAME

    with _acquire_exclusive_lock(lock_path):
        # Re-validate after acquiring the lock so state and inputs cannot race.
        _check_not_symlink_dir(snapshot_root, "snapshot_root", create=False)
        _check_not_symlink_dir(releases_dir, "releases dir", create=False)
        state = _read_state(state_path)
        active_dir = _active_release_dir(snapshot_root, releases_dir)

        sqlite_sha256, _ = _sha256_regular_file(resolved_sqlite, "sqlite input")
        meta_build_commit = (
            _read_bundle_meta_commit(resolved_bundle_meta)
            if resolved_bundle_meta is not None
            else None
        )
        sqlite_build_commit = _read_sqlite_build_commit(resolved_sqlite)
        resolved_build_commit = (
            meta_build_commit if meta_build_commit is not None else sqlite_build_commit
        )
        fingerprint = _compute_fingerprint(
            sqlite_sha256=sqlite_sha256,
            papers_tree_sha=papers_tree_sha,
            build_commit=resolved_build_commit,
            include_sqlite_gz=include_sqlite_gz,
            shard_size=shard_size,
        )

        if (
            not force
            and state is not None
            and active_dir is not None
            and state.get("schema_version") == STATE_SCHEMA_VERSION
            and state.get("release_name") == active_dir.name
            and state.get("sqlite_sha256") == sqlite_sha256
            and state.get("papers_tree_sha") == papers_tree_sha
            and state.get("build_commit") == resolved_build_commit
            and state.get("include_sqlite_gz") == include_sqlite_gz
            and state.get("shard_size") == shard_size
            and _is_release_intact(active_dir)
        ):
            return {
                "status": "noop",
                "release": active_dir.name,
                "build_commit": resolved_build_commit,
                "fingerprint_sha256": fingerprint,
            }

        staging_dir = Path(tempfile.mkdtemp(prefix=".staging_", dir=releases_dir))
        release_name = _choose_release_name(releases_dir, fingerprint)
        final_dir = releases_dir / release_name
        moved_to_final = False
        swapped = False

        cmd = [
            sys.executable,
            "-I",
            str(resolved_export_script),
            "--sqlite",
            str(resolved_sqlite),
            "--license-file",
            str(resolved_license),
            "--out-dir",
            str(staging_dir),
        ]
        if papers_root is not None:
            cmd.extend(["--papers-root", str(papers_root)])
        if shard_size is not None:
            cmd.extend(["--shard-size", str(shard_size)])
        if include_sqlite_gz:
            cmd.append("--include-sqlite-gz")
        if meta_build_commit is not None:
            cmd.extend(["--build-commit", meta_build_commit])

        try:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise SnapshotExportError(
                    f"exporter timed out after {timeout}s"
                ) from exc
            if proc.returncode != 0:
                detail = (proc.stderr.strip() or proc.stdout.strip() or f"rc={proc.returncode}")[:800]
                raise SnapshotExportError(f"exporter failed (exit {proc.returncode}): {detail}")

            exporter_summary: dict[str, Any] | None = None
            stdout_text = proc.stdout.strip()
            if stdout_text:
                parsed = _loads_strict_json(stdout_text, "exporter stdout")
                if not isinstance(parsed, dict):
                    raise SnapshotExportError("exporter stdout must be a JSON object")
                exporter_summary = parsed

            _validate_release_dir(staging_dir)
            os.rename(staging_dir, final_dir)
            moved_to_final = True

            _swap_current_symlink(snapshot_root, release_name)
            swapped = True

            new_state: dict[str, Any] = {
                "schema_version": STATE_SCHEMA_VERSION,
                "release_name": release_name,
                "exported_at": _utc_now_iso(),
                "sqlite_sha256": sqlite_sha256,
                "papers_tree_sha": papers_tree_sha,
                "build_commit": resolved_build_commit,
                "include_sqlite_gz": include_sqlite_gz,
                "shard_size": shard_size,
                "fingerprint_sha256": fingerprint,
            }
            if exporter_summary is not None:
                new_state["exporter_summary"] = exporter_summary
            _atomic_write_json(state_path, new_state)

            pruned = _prune_releases(releases_dir, release_name, keep)
        except BaseException:
            if not moved_to_final and staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            elif moved_to_final and not swapped and final_dir.exists():
                shutil.rmtree(final_dir, ignore_errors=True)
            raise

        return {
            "status": "exported",
            "release": release_name,
            "build_commit": resolved_build_commit,
            "fingerprint_sha256": fingerprint,
            "pruned": pruned,
            "exporter_summary": exporter_summary,
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Export a deterministic local public snapshot with locking, fingerprinting, and atomic swap."
    )
    parser.add_argument("--sqlite", required=True, help="Path to input a4b_map.sqlite.")
    parser.add_argument("--license-file", required=True, help="Path to LICENSE-DATA.md.")
    parser.add_argument("--papers-root", default=None, help="Optional papers/ root directory.")
    parser.add_argument(
        "--snapshot-root",
        required=True,
        help="Root directory holding releases/, current, .snapshot.lock, and export_state.json.",
    )
    parser.add_argument(
        "--bundle-meta",
        default=None,
        help="Optional JSON file from which to read a 40-char lowercase hex build_commit.",
    )
    parser.add_argument(
        "--export-script",
        default=None,
        help="Path to export_public_snapshot.py (default: sibling scripts/export_public_snapshot.py).",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=DEFAULT_KEEP,
        help="Number of releases to retain including active current (default: 2).",
    )
    parser.add_argument(
        "--include-sqlite-gz",
        action="store_true",
        help="Forward --include-sqlite-gz to the exporter.",
    )
    parser.add_argument(
        "--shard-size",
        type=int,
        default=None,
        help="Optional --shard-size forwarded to the exporter.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Export even when the input fingerprint matches export_state.json.",
    )
    parser.add_argument(
        "--resolve-input-symlinks",
        action="store_true",
        help="Allow --sqlite, --license-file, and --bundle-meta to traverse a single current directory symlink.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = export_local_snapshot(
            sqlite_path=Path(args.sqlite),
            license_file=Path(args.license_file),
            papers_root=Path(args.papers_root) if args.papers_root is not None else None,
            snapshot_root=Path(args.snapshot_root),
            bundle_meta_path=Path(args.bundle_meta) if args.bundle_meta is not None else None,
            export_script=Path(args.export_script) if args.export_script is not None else None,
            keep=args.keep,
            include_sqlite_gz=bool(args.include_sqlite_gz),
            shard_size=args.shard_size,
            force=bool(args.force),
            resolve_input_symlinks=bool(args.resolve_input_symlinks),
        )
    except SnapshotExportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
