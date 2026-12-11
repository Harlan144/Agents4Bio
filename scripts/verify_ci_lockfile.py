#!/usr/bin/env python3
"""Fail-closed verifier for hash-pinned CI Python dependency lockfiles and wheelhouses.

Zero-dependency stdlib script verifying that a lockfile contains only exact
``pkg==version --hash=sha256:...`` pins (no unhashed lines, flags, editable
installs, extra indexes, comments, markers, or line continuations) and
satisfies the matching ``pyproject.toml`` dependency scope.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tomllib
from typing import Any

MAX_FILE_BYTES = 1024 * 1024
MAX_WHEEL_BYTES = 512 * 1024 * 1024

_FINAL_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?$")
_SHA256_HASH_RE = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")
_LOCK_LINE_RE = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)==([^\s]+)((?: --hash=sha256:[0-9a-f]{64})+)$"
)
_PEP508_RE = re.compile(
    r"^\s*([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*(?:\[([^\]]*)\])?\s*([^;]*?)\s*(?:;.*)?$"
)
_SPEC_CLAUSE_RE = re.compile(r"^(==|~=|!=|<=|>=|<|>)\s*([0-9]+(?:\.[0-9]+)*(?:\.post[0-9]+)?(?:\.\*)?)$")


class LockfileError(ValueError):
    """Raised when a lockfile, pyproject, or wheelhouse check fails validation."""


def normalize_name(name: str) -> str:
    """Normalize a Python package name per PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_version_parts(ver: str) -> tuple[tuple[int, ...], int | None, list[int]]:
    """Parse final PEP 440 version into (trimmed_release, post_or_none, raw_release)."""
    if not _FINAL_VERSION_RE.fullmatch(ver):
        raise LockfileError(f"unsupported or non-final version {ver!r}")
    main, _, post = ver.partition(".post")
    raw_nums = [int(p) for p in main.split(".")]
    trimmed = list(raw_nums)
    while len(trimmed) > 1 and trimmed[-1] == 0:
        trimmed.pop()
    return tuple(trimmed), (int(post) if post else None), raw_nums


def _version_sort_key(release: tuple[int, ...], post: int | None) -> tuple[tuple[int, ...], int]:
    return (release, -1 if post is None else post)


def _check_no_symlink_components(path: Path, label: str) -> None:
    """Refuse symlinked parent directories or leaf files before opening."""
    parts = path.parts
    if not parts:
        raise LockfileError(f"empty {label} path")
    cur = Path(parts[0])
    if parts[0] not in ("/", "\\") and cur.is_symlink():
        raise LockfileError(f"refusing symlink in {label}: {cur}")
    for part in parts[1:]:
        cur = cur / part
        if cur.is_symlink():
            raise LockfileError(f"refusing symlink in {label}: {cur}")


def _read_regular_bytes(path: Path, label: str, *, max_bytes: int, check_nlink: bool = False) -> bytes:
    """Safely open and read a regular non-symlink file bounded by max_bytes."""
    _check_no_symlink_components(path, label)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise LockfileError(f"cannot open {label}: {path} ({exc})") from exc

    chunks: list[bytes] = []
    total = 0
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise LockfileError(f"{label} must be a regular file: {path}")
        if check_nlink and st.st_nlink != 1:
            raise LockfileError(f"refusing hardlinked {label}: {path}")
        if st.st_size > max_bytes:
            raise LockfileError(f"{label} exceeds {max_bytes} bytes: {path}")
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise LockfileError(f"{label} exceeds {max_bytes} bytes: {path}")
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def _read_regular_utf8(path: Path, label: str) -> str:
    """Safely open and read a regular non-symlink UTF-8 file under MAX_FILE_BYTES without CR or NUL."""
    raw = _read_regular_bytes(path, label, max_bytes=MAX_FILE_BYTES)
    if b"\x00" in raw or b"\r" in raw:
        raise LockfileError(f"{label} contains NUL or CR bytes: {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise LockfileError(f"{label} is not valid UTF-8: {path}") from exc


def parse_lockfile_text(text: str, label: str = "lockfile") -> dict[str, tuple[str, tuple[str, ...]]]:
    """Parse and strictly validate lockfile contents; return normalized_name -> (version, hashes)."""
    if not text:
        raise LockfileError(f"{label} is empty")
    for idx, ch in enumerate(text):
        code = ord(ch)
        if ch != "\n" and not (0x20 <= code <= 0x7E):
            raise LockfileError(f"{label}: disallowed character U+{code:04X} at offset {idx}")
    if not text.endswith("\n"):
        raise LockfileError(f"{label} must end with a newline")

    entries: dict[str, tuple[str, tuple[str, ...]]] = {}
    for lineno, line in enumerate(text.split("\n")[:-1], start=1):
        if not line:
            raise LockfileError(f"{label}:{lineno}: blank lines are not allowed")
        if line != line.strip():
            raise LockfileError(f"{label}:{lineno}: leading or trailing whitespace is not allowed")
        if "#" in line:
            raise LockfileError(f"{label}:{lineno}: comments are not allowed")
        if "\\" in line:
            raise LockfileError(f"{label}:{lineno}: line continuations are not allowed")
        if ";" in line:
            raise LockfileError(f"{label}:{lineno}: environment markers are not allowed")
        if line.startswith("-"):
            raise LockfileError(f"{label}:{lineno}: pip option flags are not allowed")
        if "://" in line or "@" in line or "/" in line or "[" in line or "]" in line:
            raise LockfileError(f"{label}:{lineno}: URL, path, VCS, or extra syntax is not allowed")

        match = _LOCK_LINE_RE.fullmatch(line)
        if not match:
            raise LockfileError(f"{label}:{lineno}: invalid lockfile entry {line!r}")

        raw_name, version, hashes_str = match.groups()
        _parse_version_parts(version)
        norm = normalize_name(raw_name)
        if norm in entries:
            raise LockfileError(f"{label}:{lineno}: duplicate package {raw_name!r}")

        hash_tokens = hashes_str.strip().split(" ")
        seen_hashes: list[str] = []
        for tok in hash_tokens:
            hm = _SHA256_HASH_RE.fullmatch(tok)
            if not hm:
                raise LockfileError(f"{label}:{lineno}: invalid hash token {tok!r}")
            digest = hm.group(1)
            if digest in seen_hashes:
                raise LockfileError(f"{label}:{lineno}: duplicate sha256 hash {digest}")
            seen_hashes.append(digest)

        entries[norm] = (version, tuple(seen_hashes))

    if not entries:
        raise LockfileError(f"{label} contains no pinned packages")
    return entries


def _version_satisfies_clause(ver: str, clause: str) -> bool:
    """Check whether final version ``ver`` satisfies a single PEP 440 specifier clause."""
    cm = _SPEC_CLAUSE_RE.fullmatch(clause.strip())
    if not cm:
        raise LockfileError(f"unsupported version specifier clause {clause!r}")
    op, target = cm.groups()
    v_rel, v_post, v_raw = _parse_version_parts(ver)

    if target.endswith(".*"):
        prefix = target[:-2]
        if ".post" in prefix:
            raise LockfileError(f"wildcard cannot follow .post in {clause!r}")
        t_nums = [int(p) for p in prefix.split(".")]
        v_nums = list(v_raw)
        while len(v_nums) < len(t_nums):
            v_nums.append(0)
        matched = v_nums[: len(t_nums)] == t_nums
        if op == "==":
            return matched
        if op == "!=":
            return not matched
        raise LockfileError(f"wildcard not allowed with operator {op!r}: {clause!r}")

    t_rel, t_post, t_raw = _parse_version_parts(target)
    v_key = _version_sort_key(v_rel, v_post)
    t_key = _version_sort_key(t_rel, t_post)

    if op == "==":
        return v_key == t_key
    if op == "!=":
        return v_key != t_key
    if op == ">=":
        return v_key >= t_key
    if op == "<=":
        return v_key <= t_key
    if op == ">":
        if v_rel == t_rel and t_post is None and v_post is not None:
            return False
        return v_key > t_key
    if op == "<":
        return v_key < t_key
    if op == "~=":
        if len(t_raw) < 2:
            raise LockfileError(f"~= requires at least major.minor in {clause!r}")
        prefix_len = len(t_raw) - 1
        v_padded = list(v_raw)
        while len(v_padded) < prefix_len:
            v_padded.append(0)
        return v_key >= t_key and v_padded[:prefix_len] == t_raw[:prefix_len]
    raise LockfileError(f"unsupported operator {op!r}")


def _version_satisfies_spec(ver: str, spec: str) -> bool:
    """Check whether ``ver`` satisfies a comma-separated PEP 440 version specifier."""
    cleaned = spec.strip()
    if not cleaned:
        return True
    return all(_version_satisfies_clause(ver, part) for part in cleaned.split(",") if part.strip())


def collect_pyproject_requirements(
    pyproject_data: dict[str, Any],
    *,
    extras: tuple[str, ...] = (),
    include_build_system: bool = False,
) -> dict[str, list[str]]:
    """Expand required direct dependencies and version specifiers from pyproject.toml."""
    project = pyproject_data.get("project")
    if not isinstance(project, dict):
        raise LockfileError("pyproject.toml missing [project] table")
    proj_name = normalize_name(str(project.get("name") or ""))
    if not proj_name:
        raise LockfileError("pyproject.toml missing [project].name")

    raw_deps = project.get("dependencies") or []
    opt_deps = project.get("optional-dependencies") or {}
    if not isinstance(raw_deps, list) or not isinstance(opt_deps, dict):
        raise LockfileError("pyproject.toml malformed dependencies or optional-dependencies")

    reqs: dict[str, list[str]] = {}
    visited_extras: set[str] = set()
    active_extras: set[str] = set()

    def _add_req_list(items: list[str]) -> None:
        for item in items:
            if not isinstance(item, str):
                raise LockfileError(f"non-string requirement in pyproject.toml: {item!r}")
            m = _PEP508_RE.fullmatch(item)
            if not m:
                raise LockfileError(f"cannot parse requirement in pyproject.toml: {item!r}")
            dep_name = normalize_name(m.group(1))
            dep_extras = m.group(2) or ""
            dep_spec = (m.group(3) or "").strip()
            if dep_name == proj_name:
                if dep_spec:
                    raise LockfileError(f"self-package requirement must not specify version/URL: {item!r}")
                for sub_extra in [e.strip() for e in dep_extras.split(",") if e.strip()]:
                    _expand_extra(sub_extra)
            else:
                reqs.setdefault(dep_name, [])
                if dep_spec:
                    reqs[dep_name].append(dep_spec)

    def _expand_extra(extra_name: str) -> None:
        if extra_name in active_extras:
            raise LockfileError(f"cyclic optional-dependencies reference: {extra_name!r}")
        if extra_name in visited_extras:
            return
        if extra_name not in opt_deps:
            raise LockfileError(f"unknown optional-dependencies extra {extra_name!r} in pyproject.toml")
        active_extras.add(extra_name)
        _add_req_list(opt_deps[extra_name])
        active_extras.remove(extra_name)
        visited_extras.add(extra_name)

    _add_req_list(raw_deps)
    for extra in extras:
        if extra:
            _expand_extra(extra)

    if include_build_system:
        build_system = pyproject_data.get("build-system")
        if build_system is not None and not isinstance(build_system, dict):
            raise LockfileError("pyproject.toml [build-system] must be a table")
        bs_reqs = (build_system or {}).get("requires") or []
        if not isinstance(bs_reqs, list):
            raise LockfileError("pyproject.toml malformed [build-system].requires")
        _add_req_list(bs_reqs)

    return reqs


def verify_lockfile(
    lockfile_path: Path,
    pyproject_path: Path,
    *,
    extras: tuple[str, ...] = (),
    include_build_system: bool = False,
) -> dict[str, Any]:
    """Verify a lockfile against strict formatting rules and pyproject.toml requirements."""
    lock_text = _read_regular_utf8(lockfile_path, "lockfile")
    pinned = parse_lockfile_text(lock_text, label=str(lockfile_path))

    py_text = _read_regular_utf8(pyproject_path, "pyproject.toml")
    try:
        py_data = tomllib.loads(py_text)
    except tomllib.TOMLDecodeError as exc:
        raise LockfileError(f"invalid TOML in {pyproject_path}: {exc}") from exc

    required = collect_pyproject_requirements(
        py_data,
        extras=extras,
        include_build_system=include_build_system,
    )
    proj_name = normalize_name(str(py_data["project"]["name"]))
    if proj_name in pinned:
        raise LockfileError(f"{lockfile_path} must not pin self-package {proj_name!r}")

    missing: list[str] = []
    mismatched: list[str] = []
    for dep_name, specs in sorted(required.items()):
        if dep_name not in pinned:
            missing.append(dep_name)
            continue
        pinned_ver = pinned[dep_name][0]
        for spec in specs:
            if not _version_satisfies_spec(pinned_ver, spec):
                mismatched.append(f"{dep_name}=={pinned_ver} does not satisfy {spec!r}")

    if missing:
        raise LockfileError(f"{lockfile_path} missing required pyproject.toml dependencies: {', '.join(missing)}")
    if mismatched:
        raise LockfileError(f"{lockfile_path} version mismatch: {'; '.join(mismatched)}")

    return {
        "lockfile": str(lockfile_path),
        "pyproject": str(pyproject_path),
        "extras": list(extras),
        "include_build_system": include_build_system,
        "pinned_count": len(pinned),
        "required_count": len(required),
        "_pinned": pinned,
        "_project_name": proj_name,
    }


def verify_wheelhouse(
    wheels_dir: Path,
    lockfile_path: Path,
    pyproject_path: Path,
    *,
    extras: tuple[str, ...] = (),
    include_build_system: bool = False,
) -> dict[str, Any]:
    """Verify a wheelhouse directory holds exactly one self-wheel plus all locked wheels."""
    summary = verify_lockfile(
        lockfile_path,
        pyproject_path,
        extras=extras,
        include_build_system=include_build_system,
    )
    pinned: dict[str, tuple[str, tuple[str, ...]]] = summary["_pinned"]
    proj_name: str = summary["_project_name"]

    _check_no_symlink_components(wheels_dir, "wheels_dir")
    if not wheels_dir.is_dir():
        raise LockfileError(f"wheels_dir is not a directory: {wheels_dir}")

    self_wheels: list[str] = []
    seen_locked: dict[str, str] = {}

    for entry in sorted(os.scandir(wheels_dir), key=lambda e: e.name):
        entry_path = wheels_dir / entry.name
        if entry.is_symlink():
            raise LockfileError(f"refusing symlink in wheels_dir: {entry.name}")
        if not entry.is_file(follow_symlinks=False):
            raise LockfileError(f"refusing non-regular entry in wheels_dir: {entry.name}")
        if not entry.name.endswith(".whl"):
            raise LockfileError(f"refusing non-wheel file in wheels_dir: {entry.name}")

        stem = entry.name[:-4]
        parts = stem.split("-")
        if len(parts) not in (5, 6) or any(not p for p in parts):
            raise LockfileError(f"malformed wheel filename in wheels_dir: {entry.name}")
        dist_norm = normalize_name(parts[0])
        wheel_ver = parts[1]

        wheel_bytes = _read_regular_bytes(entry_path, f"wheel {entry.name}", max_bytes=MAX_WHEEL_BYTES, check_nlink=True)
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()

        if dist_norm == proj_name:
            self_wheels.append(entry.name)
            continue

        if dist_norm not in pinned:
            raise LockfileError(f"unexpected wheel {entry.name!r} not listed in {lockfile_path}")
        if dist_norm in seen_locked:
            raise LockfileError(f"duplicate wheel for {dist_norm!r} in wheels_dir: {entry.name}")
        expected_ver, expected_hashes = pinned[dist_norm]
        if wheel_ver != expected_ver:
            raise LockfileError(
                f"wheel {entry.name!r} version {wheel_ver!r} does not match lockfile {expected_ver!r}"
            )
        if wheel_sha not in expected_hashes:
            raise LockfileError(f"wheel {entry.name!r} sha256 {wheel_sha} does not match {lockfile_path}")
        seen_locked[dist_norm] = wheel_sha

    if len(self_wheels) != 1:
        raise LockfileError(f"wheels_dir must contain exactly 1 {proj_name} wheel, found {len(self_wheels)}")
    missing_wheels = sorted(set(pinned) - set(seen_locked))
    if missing_wheels:
        raise LockfileError(f"wheels_dir missing locked wheel(s): {', '.join(missing_wheels)}")

    return {
        **{k: v for k, v in summary.items() if not k.startswith("_")},
        "wheels_dir": str(wheels_dir),
        "self_wheel": self_wheels[0],
        "verified_wheels": len(seen_locked),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lockfile", required=True, help="Path to hash-pinned lockfile")
    parser.add_argument("--pyproject", default="pyproject.toml", help="Path to pyproject.toml")
    parser.add_argument(
        "--extras",
        action="append",
        default=[],
        help="Optional dependency extra(s) required (repeatable or comma-separated)",
    )
    parser.add_argument(
        "--include-build-system",
        action="store_true",
        help="Also require [build-system].requires (needed for --no-build-isolation installs)",
    )
    parser.add_argument(
        "--verify-wheels-dir",
        default=None,
        help="Verify that a wheelhouse directory contains exactly the self wheel plus all locked wheels",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON summary on success")
    args = parser.parse_args(argv)

    parsed_extras = tuple(
        part.strip()
        for raw in args.extras
        for part in raw.split(",")
        if part.strip()
    )
    try:
        if args.verify_wheels_dir is not None:
            summary = verify_wheelhouse(
                Path(args.verify_wheels_dir),
                Path(args.lockfile),
                Path(args.pyproject),
                extras=parsed_extras,
                include_build_system=args.include_build_system,
            )
        else:
            raw_summary = verify_lockfile(
                Path(args.lockfile),
                Path(args.pyproject),
                extras=parsed_extras,
                include_build_system=args.include_build_system,
            )
            summary = {k: v for k, v in raw_summary.items() if not k.startswith("_")}
    except LockfileError as exc:
        print(f"Lockfile verification failed: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(summary, sort_keys=True))
    elif "verified_wheels" in summary:
        print(
            f"Verified wheelhouse {summary['wheels_dir']} against {summary['lockfile']} "
            f"({summary['self_wheel']} + {summary['verified_wheels']} locked wheels)"
        )
    else:
        print(
            f"Verified {summary['lockfile']} "
            f"({summary['pinned_count']} pinned packages; {summary['required_count']} pyproject requirements matched)"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
