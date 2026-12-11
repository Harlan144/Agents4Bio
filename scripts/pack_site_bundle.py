#!/usr/bin/env python3
"""Pack static site, open-core map SQLite, and offline wheelhouse (a4b + locked server deps).

Per design ruling 3, the 5-minute server deploy timer installs both site/map content and the
built a4b wheelhouse from each verified main-branch bundle.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import gzip
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import stat
import sys
import tarfile
import tempfile
from typing import Any

BUNDLE_ARCHIVE_NAME = "site-bundle.tar.gz"
BUNDLE_MANIFEST_NAME = "site-bundle.json"
BUNDLE_META_MEMBER = "meta/bundle_meta.json"
WHEELS_LOCK_MEMBER = "wheels/requirements-lock.txt"
SCHEMA_VERSION = 1
MAX_BUNDLE_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB GitHub release asset cap
MAX_ARCHIVE_MEMBERS = 100_000
MAX_PAX_HEADER_CHARS = 16_384
_CHUNK_BYTES = 1 << 20

_COMMIT_40_RE = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_PREFIX_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_WHEEL_PART_RE = re.compile(r"^[A-Za-z0-9_.+!]+$")
_REQ_PIN_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?:\[[A-Za-z0-9_.,-]+\])?==([A-Za-z0-9_.+!]+)$")
_HASH_OPT_RE = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_wheel_filename(filename: str) -> tuple[str, str]:
    if not filename.endswith(".whl") or "/" in filename or "\\" in filename:
        raise ValueError(f"invalid wheel filename: {filename!r}")
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6) or any(not p or not _WHEEL_PART_RE.fullmatch(p) for p in parts):
        raise ValueError(f"invalid PEP 427 wheel filename: {filename!r}")
    return _normalize_dist_name(parts[0]), parts[1]


def _parse_requirements_lock(lock_path: Path) -> dict[str, tuple[str, set[str]]]:
    try:
        raw_text = lock_path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError(f"requirements lockfile must be valid UTF-8: {lock_path.name}") from exc
    for idx, ch in enumerate(raw_text):
        if ch != "\n" and not (0x20 <= ord(ch) <= 0x7E):
            raise ValueError(
                f"unsupported control or non-ASCII character {ch!r} at offset {idx} in {lock_path.name}"
            )
    raw_lines = raw_text.split("\n")
    logical_lines: list[str] = []
    buf = ""
    for raw_ln in raw_lines:
        if raw_ln.rstrip(" \t").endswith("\\") and not raw_ln.endswith("\\"):
            raise ValueError(f"trailing whitespace after line continuation in {lock_path.name}: {raw_ln!r}")
        if buf:
            if not raw_ln.strip() or raw_ln.lstrip().startswith("#") or "#" in raw_ln:
                raise ValueError(f"comment or blank line inside continuation in {lock_path.name}: {raw_ln!r}")
        else:
            stripped = raw_ln.strip()
            if not stripped or stripped.startswith("#"):
                if raw_ln.endswith("\\"):
                    raise ValueError(f"line continuation on comment/blank line in {lock_path.name}: {raw_ln!r}")
                continue
        if raw_ln.endswith("\\"):
            if "#" in raw_ln:
                raise ValueError(f"comment not allowed on continued line in {lock_path.name}: {raw_ln!r}")
            buf = f"{buf} {raw_ln[:-1].strip()}".strip()
        else:
            combined = f"{buf} {raw_ln.strip()}".strip()
            buf = ""
            if combined:
                logical_lines.append(combined)
    if buf:
        raise ValueError(f"dangling line continuation in {lock_path.name}")
    if not logical_lines:
        raise ValueError(f"requirements lockfile is empty: {lock_path}")

    entries: dict[str, tuple[str, set[str]]] = {}
    for line in logical_lines:
        if "#" in line:
            raise ValueError(f"inline comment not allowed in {lock_path.name}: {line!r}")
        tokens = line.split()
        if len(tokens) < 2:
            raise ValueError(f"lockfile line missing --hash=sha256:... pin: {line!r}")
        pin_match = _REQ_PIN_RE.fullmatch(tokens[0])
        if pin_match is None:
            raise ValueError(f"lockfile entry must be pinned with ==: {tokens[0]!r}")
        dist_norm = _normalize_dist_name(pin_match.group(1))
        if dist_norm == "pip":
            raise ValueError(f"lockfile must not pin pip itself: {line!r}")
        version = pin_match.group(2)
        hashes: set[str] = set()
        for tok in tokens[1:]:
            hm = _HASH_OPT_RE.fullmatch(tok)
            if hm is None:
                raise ValueError(f"unsupported option in lockfile for {dist_norm}: {tok!r}")
            hashes.add(hm.group(1))
        if not hashes:
            raise ValueError(f"lockfile entry missing sha256 hash: {dist_norm}")
        if dist_norm in entries:
            raise ValueError(f"duplicate package in lockfile: {dist_norm}")
        entries[dist_norm] = (version, hashes)
    return entries


def _validate_iso8601_utc(value: str, label: str) -> str:
    clean = value.strip()
    if not clean:
        raise ValueError(f"{label} must not be empty")
    parsed_in = f"{clean[:-1]}+00:00" if clean.endswith("Z") else clean
    try:
        dt = datetime.fromisoformat(parsed_in)
    except ValueError as exc:
        raise ValueError(f"{label} must be ISO-8601: {value!r}") from exc
    if dt.tzinfo is None:
        raise ValueError(f"{label} must include a timezone offset or 'Z': {value!r}")
    return clean


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


def _check_regular_file(path: Path, label: str) -> os.stat_result:
    if path.is_symlink():
        raise ValueError(f"refusing symlink for {label}: {path}")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise FileNotFoundError(f"missing {label}: {path}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing symlink for {label}: {path}")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"refusing non-regular file for {label}: {path}")
    if st.st_nlink != 1:
        raise ValueError(f"refusing hardlinked file for {label}: {path}")
    return st


def _collect_tree_files(
    root_dir: Path,
    *,
    arc_prefix: str,
    label: str,
    existing_count: int = 0,
) -> list[tuple[str, Path, int]]:
    if root_dir.is_symlink():
        raise ValueError(f"refusing symlink {label}: {root_dir}")
    if not root_dir.is_dir():
        raise FileNotFoundError(f"{label} is not a directory: {root_dir}")

    collected: list[tuple[str, Path, int]] = []

    def _walk(cur_dir: Path, rel_parts: tuple[str, ...]) -> None:
        entries = sorted(os.scandir(cur_dir), key=lambda e: e.name)
        for entry in entries:
            name = entry.name
            if not name or name in {".", ".."} or "/" in name or "\\" in name or "\x00" in name:
                raise ValueError(f"unsafe entry name in {label}: {name!r}")
            full_path = cur_dir / name
            st = os.lstat(full_path)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError(f"refusing symlink in {label}: {PurePosixPath(*rel_parts, name)}")
            if stat.S_ISDIR(st.st_mode):
                _walk(full_path, (*rel_parts, name))
            elif stat.S_ISREG(st.st_mode):
                if st.st_nlink != 1:
                    raise ValueError(f"refusing hardlink in {label}: {PurePosixPath(*rel_parts, name)}")
                if st.st_size > MAX_BUNDLE_BYTES:
                    raise ValueError(f"file exceeds size cap in {label}: {PurePosixPath(*rel_parts, name)}")
                rel_posix = PurePosixPath(arc_prefix, *rel_parts, name).as_posix()
                if existing_count + len(collected) >= MAX_ARCHIVE_MEMBERS:
                    raise ValueError(f"archive member count exceeds {MAX_ARCHIVE_MEMBERS} member cap")
                collected.append((rel_posix, full_path, st.st_size))
            else:
                raise ValueError(f"refusing special file in {label}: {PurePosixPath(*rel_parts, name)}")

    _walk(root_dir, ())
    collected.sort(key=lambda item: item[0])
    return collected


def _collect_site_files(site_dir: Path) -> list[tuple[str, Path, int]]:
    if site_dir.is_symlink():
        raise ValueError(f"refusing symlink site_dir: {site_dir}")
    if not site_dir.is_dir():
        raise FileNotFoundError(f"site_dir is not a directory: {site_dir}")
    index_stat = _check_regular_file(site_dir / "index.html", "site/index.html")
    if index_stat.st_size <= 0:
        raise ValueError("site/index.html must not be empty")
    return _collect_tree_files(site_dir, arc_prefix="site", label="site_dir")


def _collect_wheels_files(wheels_dir: Path, *, existing_count: int = 0) -> list[tuple[str, Path, int]]:
    files = _collect_tree_files(wheels_dir, arc_prefix="wheels", label="wheels_dir", existing_count=existing_count)
    if not files:
        raise ValueError(f"wheels_dir contains no wheel files: {wheels_dir}")
    non_wheels = [arc for arc, _, _ in files if not arc.endswith(".whl")]
    if non_wheels:
        raise ValueError(f"wheels_dir must contain only .whl files, found {non_wheels[0]!r}")
    seen_dists: set[str] = set()
    for arc, _, _ in files:
        if "/" in arc[len("wheels/"):]:
            raise ValueError(f"wheels_dir must not contain subdirectories: {arc!r}")
        dist_norm, _ = _parse_wheel_filename(Path(arc).name)
        if dist_norm in seen_dists:
            raise ValueError(f"duplicate wheel distribution in wheels_dir: {dist_norm}")
        seen_dists.add(dist_norm)
    if "a4b" not in seen_dists:
        raise ValueError(f"wheels_dir missing a4b-*.whl package: {wheels_dir}")
    return files


def _verify_map_sqlite(db_path: Path, build_commit: str) -> str:
    uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
    conn = sqlite3.connect(uri, uri=True)
    try:
        meta_rows = conn.execute("SELECT build_commit, built_at FROM meta").fetchall()
        if len(meta_rows) != 1:
            raise ValueError(f"expected 1 row in meta table, got {len(meta_rows)}")
        db_commit = str(meta_rows[0][0] or "").strip().lower()
        db_built_at = str(meta_rows[0][1] or "").strip()
        if not _COMMIT_PREFIX_RE.fullmatch(db_commit) or not build_commit.startswith(db_commit):
            raise ValueError(
                f"a4b_map.sqlite meta.build_commit {db_commit!r} does not match build_commit {build_commit!r}"
            )
        if not db_built_at:
            raise ValueError("a4b_map.sqlite meta.built_at must not be blank")
        _validate_iso8601_utc(db_built_at, "meta.built_at")
        tables = [
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0]
        ]
        if "claims" not in tables:
            raise ValueError("a4b_map.sqlite missing claims table")
        for tbl in tables:
            escaped_tbl = tbl.replace('"', '""')
            cols = conn.execute(f'PRAGMA table_info("{escaped_tbl}")').fetchall()
            col_names = {str(row[1]).lower() for row in cols}
            if "quote" in col_names:
                raise ValueError(f"a4b_map.sqlite {tbl} table must not contain a quote column")
            if tbl == "claims" and "evidence_summary" in col_names:
                non_empty = conn.execute(
                    "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
                ).fetchone()
                if non_empty is not None:
                    raise ValueError("a4b_map.sqlite claims.evidence_summary must be empty/null")
        return db_built_at
    finally:
        conn.close()


def _parse_sha256_file(sha_path: Path, expected_filename: str) -> str:
    raw = sha_path.read_text(encoding="utf-8").strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if len(lines) != 1:
        raise ValueError(f"unexpected line count in {sha_path.name}")
    parts = lines[0].split()
    if len(parts) < 2 or not _SHA256_HEX_RE.fullmatch(parts[0]) or parts[1].lstrip("*") != expected_filename:
        raise ValueError(f"malformed checksum file {sha_path.name}")
    return parts[0]


def _check_pax_limits(ti: tarfile.TarInfo) -> None:
    pax_total = sum(len(str(k)) + len(str(v)) for k, v in (getattr(ti, "pax_headers", None) or {}).items())
    if len(ti.name.encode("utf-8")) > 100 or not ti.name.isascii():
        pax_total += len("path") + len(ti.name)
    if pax_total > MAX_PAX_HEADER_CHARS:
        raise ValueError(f"archive member {ti.name!r} pax_headers exceed {MAX_PAX_HEADER_CHARS} chars")


def _add_regular_bytes(tf: tarfile.TarFile, arcname: str, data: bytes) -> None:
    ti = tarfile.TarInfo(name=arcname)
    ti.type = tarfile.REGTYPE
    ti.size = len(data)
    ti.mode = 0o644
    ti.uid = 0
    ti.gid = 0
    ti.uname = ""
    ti.gname = ""
    ti.mtime = 0
    _check_pax_limits(ti)
    tf.addfile(ti, io.BytesIO(data))


def _add_regular_file(tf: tarfile.TarFile, arcname: str, src_path: Path, size: int) -> None:
    ti = tarfile.TarInfo(name=arcname)
    ti.type = tarfile.REGTYPE
    ti.size = size
    ti.mode = 0o644
    ti.uid = 0
    ti.gid = 0
    ti.uname = ""
    ti.gname = ""
    ti.mtime = 0
    _check_pax_limits(ti)
    with src_path.open("rb") as fh:
        tf.addfile(ti, fh)


def pack_site_bundle(
    site_dir: str | Path,
    release_dir: str | Path,
    wheels_dir: str | Path,
    out_dir: str | Path,
    *,
    build_commit: str,
    built_at: str | None = None,
    requirements_lock: str | Path | None = None,
) -> dict[str, Any]:
    """Build `<out_dir>/site-bundle.tar.gz` and `<out_dir>/site-bundle.json`."""
    commit = build_commit.strip()
    if not _COMMIT_40_RE.fullmatch(commit):
        raise ValueError(f"build_commit must be a 40-char lowercase hex SHA, got {build_commit!r}")

    site_path = Path(site_dir)
    rel_path = Path(release_dir)
    wheels_path = Path(wheels_dir)
    out_path = Path(out_dir)

    if out_path.is_symlink():
        raise ValueError(f"refusing symlink out_dir: {out_path}")
    if rel_path.is_symlink():
        raise ValueError(f"refusing symlink release_dir: {rel_path}")
    if not rel_path.is_dir():
        raise FileNotFoundError(f"release_dir is not a directory: {rel_path}")

    site_res = site_path.resolve()
    rel_res = rel_path.resolve()
    wheels_res = wheels_path.resolve()
    out_res = out_path.resolve()
    for label, src_res in (("site_dir", site_res), ("release_dir", rel_res), ("wheels_dir", wheels_res)):
        if out_res == src_res or src_res in out_res.parents or out_res in src_res.parents:
            raise ValueError(f"out_dir and {label} must be separate directories")

    site_files = _collect_site_files(site_path)
    wheels_files = _collect_wheels_files(wheels_path, existing_count=5 + len(site_files))

    total_members = 5 + len(site_files) + len(wheels_files)
    if total_members > MAX_ARCHIVE_MEMBERS:
        raise ValueError(f"archive member count {total_members} exceeds {MAX_ARCHIVE_MEMBERS}")
    for member_name in (
        "map/LICENSE-DATA.md",
        "map/a4b_map.sqlite",
        "map/a4b_map.sqlite.sha256",
        BUNDLE_META_MEMBER,
        WHEELS_LOCK_MEMBER,
    ):
        if len(member_name) > MAX_PAX_HEADER_CHARS:
            raise ValueError(f"archive member name exceeds {MAX_PAX_HEADER_CHARS} chars")
    for arcname, _, _ in [*site_files, *wheels_files]:
        if len(arcname.encode("utf-8")) > 100 or not arcname.isascii():
            if len("path") + len(arcname) > MAX_PAX_HEADER_CHARS:
                raise ValueError(f"archive member {arcname!r} pax_headers exceed {MAX_PAX_HEADER_CHARS} chars")

    lock_entries: dict[str, tuple[str, set[str]]] | None = None
    if requirements_lock is not None:
        lock_path = Path(requirements_lock)
        _check_regular_file(lock_path, "requirements_lock")
        lock_entries = _parse_requirements_lock(lock_path)
        if "a4b" in lock_entries:
            raise ValueError(f"{lock_path.name} must not pin a4b")

    wheels_sha256: dict[str, str] = {}
    lock_lines: list[tuple[str, str]] = []
    seen_non_a4b_dists: set[str] = set()
    for arcname, src_path, _ in wheels_files:
        whl_name = Path(arcname).name
        dist_norm, whl_ver = _parse_wheel_filename(whl_name)
        whl_sha = _sha256_file(src_path)
        wheels_sha256[whl_name] = whl_sha
        if lock_entries is not None and dist_norm != "a4b":
            if dist_norm not in lock_entries:
                raise ValueError(f"wheel {whl_name!r} is not pinned in requirements lockfile")
            pinned_ver, pinned_hashes = lock_entries[dist_norm]
            if whl_ver != pinned_ver:
                raise ValueError(
                    f"wheel {whl_name!r} version {whl_ver!r} does not match locked version {pinned_ver!r}"
                )
            if whl_sha not in pinned_hashes:
                raise ValueError(
                    f"wheel {whl_name!r} SHA-256 {whl_sha} does not match requirements lockfile"
                )
            seen_non_a4b_dists.add(dist_norm)
        spec = f"{dist_norm}[server]=={whl_ver}" if dist_norm == "a4b" else f"{dist_norm}=={whl_ver}"
        lock_lines.append((dist_norm, f"{spec} --hash=sha256:{whl_sha}"))

    if lock_entries is not None:
        missing_locked = sorted(set(lock_entries.keys()) - seen_non_a4b_dists)
        if missing_locked:
            raise ValueError(f"wheels_dir missing locked package(s): {', '.join(missing_locked)}")

    lock_lines.sort(key=lambda item: item[0])
    wheels_lock_bytes = ("\n".join(line for _, line in lock_lines) + "\n").encode("utf-8")

    db_path = rel_path / "a4b_map.sqlite"
    sha_path = rel_path / "a4b_map.sqlite.sha256"
    lic_path = rel_path / "LICENSE-DATA.md"

    db_stat = _check_regular_file(db_path, "a4b_map.sqlite")
    sha_stat = _check_regular_file(sha_path, "a4b_map.sqlite.sha256")
    lic_stat = _check_regular_file(lic_path, "LICENSE-DATA.md")

    expected_map_sha = _parse_sha256_file(sha_path, "a4b_map.sqlite")
    actual_map_sha = _sha256_file(db_path)
    if actual_map_sha != expected_map_sha:
        raise ValueError(f"a4b_map.sqlite SHA-256 mismatch: expected {expected_map_sha}, got {actual_map_sha}")

    db_built_at = _verify_map_sqlite(db_path, commit)
    resolved_built_at = _validate_iso8601_utc(built_at, "--built-at") if built_at is not None else db_built_at

    bundle_meta = {
        "schema_version": SCHEMA_VERSION,
        "build_commit": commit,
        "built_at": resolved_built_at,
        "map_sqlite_sha256": actual_map_sha,
        "wheels_sha256": wheels_sha256,
    }
    bundle_meta_bytes = (json.dumps(bundle_meta, indent=2, sort_keys=True) + "\n").encode("utf-8")

    total_unpacked = (
        sum(sz for _, _, sz in site_files)
        + sum(sz for _, _, sz in wheels_files)
        + len(wheels_lock_bytes)
        + db_stat.st_size
        + sha_stat.st_size
        + lic_stat.st_size
        + len(bundle_meta_bytes)
    )
    if total_unpacked > MAX_BUNDLE_BYTES:
        raise ValueError(f"unpacked bundle size {total_unpacked} exceeds {MAX_BUNDLE_BYTES} bytes")

    out_path.mkdir(parents=True, exist_ok=True)
    archive_dest = out_path / BUNDLE_ARCHIVE_NAME
    manifest_dest = out_path / BUNDLE_MANIFEST_NAME
    if archive_dest.is_symlink() or manifest_dest.is_symlink():
        raise ValueError("refusing to overwrite symlink output file")

    fd_tar, tmp_tar_str = tempfile.mkstemp(dir=out_path, prefix=".site-bundle.", suffix=".tar.gz")
    os.close(fd_tar)
    tmp_tar = Path(tmp_tar_str)
    fd_json, tmp_json_str = tempfile.mkstemp(dir=out_path, prefix=".site-bundle.", suffix=".json")
    os.close(fd_json)
    tmp_json = Path(tmp_json_str)

    try:
        with tmp_tar.open("wb") as raw_out:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, compresslevel=6, mtime=0) as gz:
                with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
                    _add_regular_file(tf, "map/LICENSE-DATA.md", lic_path, lic_stat.st_size)
                    _add_regular_file(tf, "map/a4b_map.sqlite", db_path, db_stat.st_size)
                    _add_regular_file(tf, "map/a4b_map.sqlite.sha256", sha_path, sha_stat.st_size)
                    _add_regular_bytes(tf, BUNDLE_META_MEMBER, bundle_meta_bytes)
                    for arcname, src_path, sz in site_files:
                        _add_regular_file(tf, arcname, src_path, sz)
                    for arcname, src_path, sz in wheels_files:
                        _add_regular_file(tf, arcname, src_path, sz)
                    _add_regular_bytes(tf, WHEELS_LOCK_MEMBER, wheels_lock_bytes)

        bundle_size_bytes = tmp_tar.stat().st_size
        if bundle_size_bytes <= 0 or bundle_size_bytes > MAX_BUNDLE_BYTES:
            raise ValueError(f"compressed bundle size {bundle_size_bytes} outside (0, {MAX_BUNDLE_BYTES}]")
        bundle_sha256 = _sha256_file(tmp_tar)

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "build_commit": commit,
            "built_at": resolved_built_at,
            "bundle_sha256": bundle_sha256,
            "bundle_size_bytes": bundle_size_bytes,
            "map_sqlite_sha256": actual_map_sha,
        }
        tmp_json.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        os.chmod(tmp_tar, 0o644)
        os.chmod(tmp_json, 0o644)
        os.replace(tmp_tar, archive_dest)
        os.replace(tmp_json, manifest_dest)
    finally:
        for leftover in (tmp_tar, tmp_json):
            if leftover.exists():
                leftover.unlink()

    return {
        **manifest,
        "archive_path": str(archive_dest),
        "manifest_path": str(manifest_dest),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pack static site, map SQLite, and wheels into site-bundle.tar.gz.")
    parser.add_argument("--site-dir", required=True, help="Directory holding built static site")
    parser.add_argument("--release-dir", required=True, help="Directory holding a4b_map.sqlite release files")
    parser.add_argument("--wheels-dir", required=True, help="Directory holding offline wheelhouse (.whl files)")
    parser.add_argument(
        "--requirements-lock",
        default=None,
        help="Optional hashed requirements lockfile verifying every non-a4b wheel in --wheels-dir",
    )
    parser.add_argument("--out-dir", required=True, help="Output directory for site-bundle.tar.gz and site-bundle.json")
    parser.add_argument("--build-commit", required=True, help="40-character lowercase hex git commit SHA")
    parser.add_argument("--built-at", default=None, help="Optional ISO-8601 UTC timestamp")
    args = parser.parse_args(argv)

    try:
        summary = pack_site_bundle(
            args.site_dir,
            args.release_dir,
            args.wheels_dir,
            args.out_dir,
            build_commit=args.build_commit,
            built_at=args.built_at,
            requirements_lock=args.requirements_lock,
        )
    except Exception as exc:
        print(f"pack_site_bundle failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
