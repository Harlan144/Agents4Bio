#!/usr/bin/env python3
"""Fetch, verify, unpack, install, smoke-test, and atomically activate site-latest bundles.

Per design ruling 3, each site-latest bundle contains static site assets, map SQLite, and the
a4b[server] wheelhouse, so the 5-minute deploy timer rolls out both content and a4b server code
from main. Third-party wheels are anchored against the host-pinned server-lock.txt installed by
install.sh (--pinned-lock), while deploy_site.py and systemd units update only via install.sh.
"""

from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import errno
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import zlib

DEFAULT_REPO = "Harlan144/Agents4Bio"
DEFAULT_TAG = "site-latest"
BUNDLE_ARCHIVE_NAME = "site-bundle.tar.gz"
BUNDLE_MANIFEST_NAME = "site-bundle.json"
ALLOWED_RELEASE_HOSTS = frozenset(
    {
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
MAX_MANIFEST_BYTES = 1 * 1024 * 1024
MAX_BUNDLE_BYTES = 2 * 1024 * 1024 * 1024
MAX_UNPACKED_BYTES = 16 * 1024 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 500_000
MAX_PAX_HEADER_CHARS = 16_384
KEEP_RELEASES = 5
MAX_CONSECUTIVE_MISMATCHES = 3
DEPLOY_TIMER_INTERVAL_SECS = 300
MAX_FAILURE_BACKOFF_CYCLES = 12
MAX_FAILURE_BACKOFF_SECS = MAX_FAILURE_BACKOFF_CYCLES * DEPLOY_TIMER_INTERVAL_SECS
FAILED_ENTRY_TTL_SECS = 24 * 3600
DEFAULT_SMOKE_PORT = 8091
DEFAULT_SERVE_PORT = 8090
DEFAULT_HEALTH_TIMEOUT = 30
DEFAULT_FTS_TIMEOUT = 600
DEFAULT_PYTHON_BIN = "/usr/bin/python3"
DEFAULT_PINNED_LOCK = Path(__file__).resolve().parent / "server-lock.txt"
_CHUNK_BYTES = 1 << 20

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TAG_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_COMMIT_40_RE = re.compile(r"^[0-9a-f]{40}$")
_COMMIT_PREFIX_RE = re.compile(r"^[0-9a-f]{7,40}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_FAILURE_KEY_RE = re.compile(r"^(?:commit:[0-9a-f]{40}|sha:[0-9a-f]{64})$")
_WHEEL_PART_RE = re.compile(r"^[A-Za-z0-9_.+!]+$")
_REQ_PIN_RE = re.compile(r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)(?:\[[A-Za-z0-9_.,-]+\])?==([A-Za-z0-9_.+!]+)$")
_HASH_OPT_RE = re.compile(r"^--hash=sha256:([0-9a-f]{64})$")


class DeployError(RuntimeError):
    """Raised on fatal deployment validation or unpacking errors."""


class SmokeCheckError(DeployError):
    """Raised when unpacked or live-smoke verification fails."""


class BundleMismatchError(RuntimeError):
    """Raised on checksum/size mismatch or missing bundle archive (transient upload race)."""


class ForeignResponderError(DeployError):
    """Raised when a non-a4b listener responds on the target serve port."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant {token!r}")


def _loads_strict_json(raw: str, label: str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, ValueError) as exc:
        raise DeployError(f"invalid JSON in {label}: {exc}") from exc


def _validate_iso8601(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DeployError(f"{label} must be a non-empty ISO-8601 string")
    clean = value.strip()
    parsed_in = f"{clean[:-1]}+00:00" if clean.endswith("Z") else clean
    try:
        dt = datetime.fromisoformat(parsed_in)
    except ValueError as exc:
        raise DeployError(f"{label} must be ISO-8601: {value!r}") from exc
    if dt.tzinfo is None:
        raise DeployError(f"{label} must include timezone offset or 'Z': {value!r}")
    return clean


def _validate_manifest(doc: Any) -> dict[str, Any]:
    if not isinstance(doc, dict):
        raise DeployError("site-bundle.json must be a JSON object")
    schema_ver = doc.get("schema_version")
    if isinstance(schema_ver, bool) or schema_ver != 1:
        raise DeployError(f"unsupported schema_version in site-bundle.json: {schema_ver!r}")

    commit = doc.get("build_commit")
    if not isinstance(commit, str) or not _COMMIT_40_RE.fullmatch(commit):
        raise DeployError(f"invalid build_commit in site-bundle.json: {commit!r}")

    bundle_sha = doc.get("bundle_sha256")
    if not isinstance(bundle_sha, str) or not _SHA256_HEX_RE.fullmatch(bundle_sha):
        raise DeployError(f"invalid bundle_sha256 in site-bundle.json: {bundle_sha!r}")

    map_sha = doc.get("map_sqlite_sha256")
    if not isinstance(map_sha, str) or not _SHA256_HEX_RE.fullmatch(map_sha):
        raise DeployError(f"invalid map_sqlite_sha256 in site-bundle.json: {map_sha!r}")

    bundle_size = doc.get("bundle_size_bytes")
    if isinstance(bundle_size, bool) or not isinstance(bundle_size, int) or not (0 < bundle_size <= MAX_BUNDLE_BYTES):
        raise DeployError(f"invalid bundle_size_bytes in site-bundle.json: {bundle_size!r}")

    built_at = _validate_iso8601(doc.get("built_at"), "built_at")

    return {
        "schema_version": 1,
        "build_commit": commit,
        "built_at": built_at,
        "bundle_sha256": bundle_sha,
        "bundle_size_bytes": bundle_size,
        "map_sqlite_sha256": map_sha,
    }


def _release_asset_url(repo: str, tag: str, filename: str) -> str:
    return f"https://github.com/{repo}/releases/download/{tag}/{filename}"


def _validate_https_release_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError as exc:
        raise DeployError(f"refusing untrusted release URL {url!r}") from exc
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
        or not host
        or host not in ALLOWED_RELEASE_HOSTS
    ):
        raise DeployError(f"refusing untrusted release URL {url!r}")
    return url


class _ReleaseRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_release_url(resolved)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _urlopen_release(url: str, *, timeout: int):
    _validate_https_release_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "Python-urllib/3"})
    opener = urllib.request.build_opener(_ReleaseRedirectHandler())
    return opener.open(req, timeout=timeout)


def _atomic_write_text(dest: Path, text: str, mode: int = 0o644) -> None:
    if dest.is_symlink():
        raise DeployError(f"refusing to overwrite symlink {dest}")
    fd, tmp_str = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        tmp_path.write_text(text, encoding="utf-8")
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dest)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def _write_status(
    root_path: Path,
    *,
    last_deploy_result: str,
    detail: str,
    build_commit: str = "",
    bundle_sha256: str = "",
    deployed_at: str | None = None,
    consecutive_mismatches: int = 0,
) -> None:
    now = _utc_now_iso()
    clean_detail = " ".join(detail.split())
    payload = {
        "schema_version": 1,
        "build_commit": build_commit,
        "bundle_sha256": bundle_sha256,
        "deployed_at": deployed_at,
        "last_deploy_result": last_deploy_result,
        "last_deploy_at": now,
        "consecutive_mismatches": consecutive_mismatches,
        "detail": clean_detail,
    }
    _atomic_write_text(root_path / "status.json", json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _validate_python_bin(python_bin: str) -> str:
    if not python_bin or not isinstance(python_bin, str):
        raise DeployError("missing --python executable path")
    py_path = Path(python_bin)
    if not py_path.is_file() or not os.access(py_path, os.X_OK):
        raise DeployError(f"python executable not found or not executable: {python_bin}")
    return python_bin


def _parse_iso8601_utc(value: str) -> datetime:
    parsed_in = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    return datetime.fromisoformat(parsed_in).astimezone(timezone.utc)


def _prune_expired_failures(state: dict[str, Any]) -> None:
    records = state.get("failure_records")
    if not isinstance(records, dict) or not records:
        return
    now_dt = datetime.now(timezone.utc)
    expired_keys: list[str] = []
    for key, rec in records.items():
        last_at = rec.get("last_failed_at")
        if not isinstance(last_at, str):
            expired_keys.append(key)
            continue
        try:
            age_secs = (now_dt - _parse_iso8601_utc(last_at)).total_seconds()
        except ValueError:
            expired_keys.append(key)
            continue
        if age_secs >= FAILED_ENTRY_TTL_SECS:
            expired_keys.append(key)
    for key in expired_keys:
        records.pop(key, None)
        if key.startswith("commit:"):
            c_val = key[7:]
            state["failed_commits"] = [c for c in state.get("failed_commits", []) if c != c_val]
        elif key.startswith("sha:"):
            s_val = key[4:]
            state["failed_shas"] = [s for s in state.get("failed_shas", []) if s != s_val]


def _append_failed_commit_and_sha(target_state: dict[str, Any], commit: str, sha: str) -> None:
    failed_shas = [s for s in target_state.get("failed_shas", []) if s != sha]
    failed_shas.append(sha)
    target_state["failed_shas"] = failed_shas[-50:]
    failed_commits = [c for c in target_state.get("failed_commits", []) if c != commit]
    failed_commits.append(commit)
    target_state["failed_commits"] = failed_commits[-50:]


def _update_failure_record(
    records: dict[str, dict[str, Any]],
    key: str,
    *,
    immediate_skip: bool,
    now_iso: str,
) -> int:
    prev = records.get(key)
    new_count = (int(prev["count"]) + 1) if isinstance(prev, dict) else 1
    if immediate_skip:
        skip_rem = 1 if new_count == 1 else min(MAX_FAILURE_BACKOFF_CYCLES, 2 ** (new_count - 1))
    else:
        skip_rem = 0 if new_count < 2 else min(MAX_FAILURE_BACKOFF_CYCLES, 2 ** (new_count - 1))
    records[key] = {
        "count": new_count,
        "skip_remaining": skip_rem,
        "last_failed_at": now_iso,
    }
    if len(records) > 100:
        oldest = sorted(records.items(), key=lambda kv: str(kv[1].get("last_failed_at", "")))
        for drop_key, _ in oldest[: len(records) - 100]:
            records.pop(drop_key, None)
    return new_count


def _consume_skip_cooldown(state: dict[str, Any], *, commit: str, sha: str) -> None:
    records = state.setdefault("failure_records", {})
    for key, list_name, val in (
        (f"commit:{commit}", "failed_commits", commit),
        (f"sha:{sha}", "failed_shas", sha),
    ):
        if val not in state.get(list_name, []):
            continue
        rec = records.get(key)
        if not isinstance(rec, dict):
            state[list_name] = [item for item in state[list_name] if item != val]
            continue
        rem = max(0, int(rec.get("skip_remaining", 0)) - 1)
        rec["skip_remaining"] = rem
        if rem == 0:
            state[list_name] = [item for item in state[list_name] if item != val]


def _load_state(state_path: Path) -> dict[str, Any]:
    if state_path.is_symlink():
        raise DeployError(f"state file must not be a symlink: {state_path}")
    if not state_path.exists():
        return {
            "consecutive_mismatches": 0,
            "releases": [],
            "good_releases": [],
            "failed_shas": [],
            "failed_commits": [],
            "failure_records": {},
            "last_ok": None,
        }
    if not state_path.is_file():
        raise DeployError(f"state path is not a regular file: {state_path}")
    raw = state_path.read_text(encoding="utf-8")
    doc = _loads_strict_json(raw, state_path.name)
    if not isinstance(doc, dict):
        raise DeployError(f"{state_path.name} must be a JSON object")
    mismatches = doc.get("consecutive_mismatches", 0)
    if isinstance(mismatches, bool) or not isinstance(mismatches, int) or mismatches < 0:
        raise DeployError(f"invalid consecutive_mismatches in {state_path.name}")
    releases = doc.get("releases", [])
    if not isinstance(releases, list) or not all(isinstance(r, str) for r in releases):
        raise DeployError(f"invalid releases in {state_path.name}")
    good_releases = doc.get("good_releases", [])
    if not isinstance(good_releases, list) or not all(isinstance(r, str) for r in good_releases):
        raise DeployError(f"invalid good_releases in {state_path.name}")
    failed_shas = doc.get("failed_shas", [])
    if not isinstance(failed_shas, list) or not all(
        isinstance(s, str) and _SHA256_HEX_RE.fullmatch(s) for s in failed_shas
    ):
        raise DeployError(f"invalid failed_shas in {state_path.name}")
    failed_commits = doc.get("failed_commits", [])
    if not isinstance(failed_commits, list) or not all(
        isinstance(c, str) and _COMMIT_40_RE.fullmatch(c) for c in failed_commits
    ):
        raise DeployError(f"invalid failed_commits in {state_path.name}")
    raw_records = doc.get("failure_records", {})
    if not isinstance(raw_records, dict):
        raise DeployError(f"invalid failure_records in {state_path.name}")
    failure_records: dict[str, dict[str, Any]] = {}
    for key, rec in raw_records.items():
        if not isinstance(key, str) or not _FAILURE_KEY_RE.fullmatch(key) or not isinstance(rec, dict):
            raise DeployError(f"invalid failure_records entry in {state_path.name}")
        cnt = rec.get("count")
        skip_rem = rec.get("skip_remaining")
        if (
            isinstance(cnt, bool)
            or not isinstance(cnt, int)
            or cnt < 1
            or isinstance(skip_rem, bool)
            or not isinstance(skip_rem, int)
            or skip_rem < 0
        ):
            raise DeployError(f"invalid failure_records counts in {state_path.name}")
        clean_at = _validate_iso8601(rec.get("last_failed_at"), f"failure_records[{key!r}].last_failed_at")
        failure_records[key] = {
            "count": cnt,
            "skip_remaining": skip_rem,
            "last_failed_at": clean_at,
        }
    last_ok_raw = doc.get("last_ok")
    last_ok: dict[str, Any] | None = None
    if last_ok_raw is not None:
        if not isinstance(last_ok_raw, dict):
            raise DeployError(f"invalid last_ok in {state_path.name}")
        ok_commit = last_ok_raw.get("build_commit")
        ok_rel = last_ok_raw.get("release_dir")
        if (
            not isinstance(ok_commit, str)
            or not _COMMIT_40_RE.fullmatch(ok_commit)
            or not isinstance(ok_rel, str)
            or not ok_rel
        ):
            raise DeployError(f"invalid last_ok fields in {state_path.name}")
        last_ok = dict(last_ok_raw)
    last_deploy_result = doc.get("last_deploy_result")
    if last_deploy_result is not None and not isinstance(last_deploy_result, str):
        raise DeployError(f"invalid last_deploy_result in {state_path.name}")
    return {
        **doc,
        "consecutive_mismatches": mismatches,
        "releases": releases,
        "good_releases": good_releases,
        "failed_shas": failed_shas,
        "failed_commits": failed_commits,
        "failure_records": failure_records,
        "last_ok": last_ok,
    }


def _save_state(state_path: Path, state: dict[str, Any]) -> None:
    _atomic_write_text(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def _active_release_matches(
    root_path: Path,
    releases_dir: Path,
    state: dict[str, Any],
    manifest: dict[str, Any],
) -> bool:
    current_link = root_path / "current"
    if not current_link.is_symlink():
        return False
    try:
        target = current_link.resolve(strict=True)
    except OSError:
        return False
    rel_res = releases_dir.resolve()
    if target == rel_res or not target.is_relative_to(rel_res) or not target.is_dir():
        return False
    index_file = target / "site" / "index.html"
    meta_file = target / "meta" / "bundle_meta.json"
    venv_python = target / "venv" / "bin" / "python"
    if index_file.is_symlink() or not index_file.is_file() or index_file.stat().st_size <= 0:
        return False
    if meta_file.is_symlink() or not meta_file.is_file():
        return False
    if not venv_python.exists():
        return False
    try:
        meta = _loads_strict_json(meta_file.read_text(encoding="utf-8"), "bundle_meta.json")
    except DeployError:
        return False
    if not isinstance(meta, dict):
        return False
    if meta.get("build_commit") != manifest["build_commit"]:
        return False
    if state.get("last_deploy_result") != "ok":
        return False
    return (
        state.get("build_commit") == manifest["build_commit"]
    )


def _read_manifest_bytes(
    *,
    repo: str,
    tag: str,
    source_dir: Path | None,
    timeout: int,
) -> bytes:
    if source_dir is not None:
        if source_dir.is_symlink() or not source_dir.is_dir():
            raise DeployError(f"source_dir missing or is a symlink: {source_dir}")
        m_path = source_dir / BUNDLE_MANIFEST_NAME
        if m_path.is_symlink() or not m_path.is_file():
            raise DeployError(f"missing {BUNDLE_MANIFEST_NAME} in {source_dir}")
        if m_path.stat().st_size > MAX_MANIFEST_BYTES:
            raise DeployError(f"{BUNDLE_MANIFEST_NAME} exceeds {MAX_MANIFEST_BYTES} bytes")
        return m_path.read_bytes()

    url = _release_asset_url(repo, tag, BUNDLE_MANIFEST_NAME)
    try:
        with _urlopen_release(url, timeout=timeout) as resp:
            raw = resp.read(MAX_MANIFEST_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
        raise DeployError(f"failed to fetch {BUNDLE_MANIFEST_NAME}: {exc}") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise DeployError(f"{BUNDLE_MANIFEST_NAME} response exceeded {MAX_MANIFEST_BYTES} bytes")
    return raw


def _stream_bundle_archive(
    dest_path: Path,
    *,
    repo: str,
    tag: str,
    source_dir: Path | None,
    expected_sha256: str,
    expected_size: int,
    timeout: int,
) -> None:
    hasher = hashlib.sha256()
    total = 0

    if source_dir is not None:
        src_tar = source_dir / BUNDLE_ARCHIVE_NAME
        if src_tar.is_symlink():
            raise DeployError(f"refusing symlink {src_tar}")
        if not src_tar.exists():
            raise BundleMismatchError(f"missing {BUNDLE_ARCHIVE_NAME} in {source_dir}")
        if not src_tar.is_file():
            raise DeployError(f"{src_tar} is not a regular file")
        st_size = src_tar.stat().st_size
        if st_size > MAX_BUNDLE_BYTES:
            raise DeployError(f"bundle size {st_size} exceeds {MAX_BUNDLE_BYTES} byte cap")
        with src_tar.open("rb") as in_fh, dest_path.open("wb") as out_fh:
            while chunk := in_fh.read(_CHUNK_BYTES):
                total += len(chunk)
                if total > MAX_BUNDLE_BYTES:
                    raise DeployError(f"bundle stream exceeded {MAX_BUNDLE_BYTES} byte cap")
                if total > expected_size:
                    raise BundleMismatchError(f"bundle stream exceeded expected size {expected_size}")
                hasher.update(chunk)
                out_fh.write(chunk)
    else:
        url = _release_asset_url(repo, tag, BUNDLE_ARCHIVE_NAME)
        try:
            with _urlopen_release(url, timeout=timeout) as resp, dest_path.open("wb") as out_fh:
                content_len = resp.headers.get("Content-Length")
                if content_len is not None and content_len.strip().isdigit():
                    cl_val = int(content_len.strip())
                    if cl_val > MAX_BUNDLE_BYTES:
                        raise DeployError(f"Content-Length {content_len} exceeds {MAX_BUNDLE_BYTES} byte cap")
                    if cl_val != expected_size:
                        raise BundleMismatchError(
                            f"Content-Length {cl_val} does not match expected size {expected_size}"
                        )
                while chunk := resp.read(_CHUNK_BYTES):
                    total += len(chunk)
                    if total > MAX_BUNDLE_BYTES:
                        raise DeployError(f"downloaded bundle exceeded {MAX_BUNDLE_BYTES} byte cap")
                    if total > expected_size:
                        raise BundleMismatchError(f"downloaded bundle exceeded expected size {expected_size}")
                    hasher.update(chunk)
                    out_fh.write(chunk)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise BundleMismatchError(f"{BUNDLE_ARCHIVE_NAME} not found (HTTP 404)") from exc
            raise DeployError(f"failed to download {BUNDLE_ARCHIVE_NAME}: HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, http.client.HTTPException, OSError) as exc:
            raise BundleMismatchError(f"failed to download {BUNDLE_ARCHIVE_NAME}: {exc}") from exc

    actual_sha = hasher.hexdigest()
    if total != expected_size or actual_sha != expected_sha256:
        raise BundleMismatchError(
            f"bundle verification mismatch: size {total} vs {expected_size}, sha256 {actual_sha} vs {expected_sha256}"
        )


def _validate_archive_member_name(raw_name: str, is_dir: bool) -> str:
    if not raw_name or "\x00" in raw_name or "\\" in raw_name:
        raise DeployError(f"unsafe archive member path {raw_name!r}")
    if raw_name.startswith("/"):
        raise DeployError(f"refusing absolute archive member path {raw_name!r}")
    trimmed = raw_name[:-1] if (is_dir and raw_name.endswith("/")) else raw_name
    if trimmed.endswith("/"):
        raise DeployError(f"invalid trailing slash on non-directory member {raw_name!r}")
    parts = trimmed.split("/")
    if any(p in {"", ".", ".."} for p in parts):
        raise DeployError(f"refusing traversal or empty segment in archive member {raw_name!r}")
    if ":" in parts[0]:
        raise DeployError(f"refusing drive-qualified archive member {raw_name!r}")
    if parts[0] not in {"site", "map", "wheels", "meta"}:
        raise DeployError(f"refusing archive member outside site/, map/, wheels/, meta/: {raw_name!r}")
    if not is_dir and len(parts) < 2:
        raise DeployError(f"archive file must reside inside site/, map/, wheels/, or meta/: {raw_name!r}")
    return trimmed


def _ensure_staging_dir(staging_dir: Path, rel_parts: list[str]) -> Path:
    cur = staging_dir
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            raise DeployError(f"refusing symlink parent in staging dir: {cur.name!r}")
        if cur.exists() and not cur.is_dir():
            raise DeployError(f"parent path is not a directory: {cur.name!r}")
        cur.mkdir(exist_ok=True)
        os.chmod(cur, 0o755)
    return cur


def _check_pax_headers_size(headers: dict[Any, Any] | None, label: str) -> None:
    if not headers:
        return
    total_chars = sum(len(str(k)) + len(str(v)) for k, v in headers.items())
    if total_chars > MAX_PAX_HEADER_CHARS:
        raise DeployError(f"{label} pax_headers exceed {MAX_PAX_HEADER_CHARS} chars")


def _unpack_bundle_safely(tar_path: Path, staging_dir: Path) -> None:
    staging_res = staging_dir.resolve()
    seen_members: set[str] = set()
    created_dirs: set[str] = set()
    created_files: set[str] = set()
    member_count = 0
    total_unpacked = 0

    try:
        tf = tarfile.open(tar_path, "r:gz")
    except (tarfile.TarError, OSError) as exc:
        raise DeployError(f"cannot open tar.gz archive: {exc}") from exc

    with tf:
        try:
            for member in tf:
                member_count += 1
                if member_count > MAX_ARCHIVE_MEMBERS:
                    raise DeployError(f"archive member count exceeds {MAX_ARCHIVE_MEMBERS}")
                _check_pax_headers_size(getattr(tf, "pax_headers", None), "global")
                _check_pax_headers_size(getattr(member, "pax_headers", None), f"member {member.name!r}")

                if member.issym() or member.islnk():
                    raise DeployError(f"refusing link in archive: {member.name!r}")
                if not (member.isreg() or member.isdir()):
                    raise DeployError(f"refusing non-regular archive member {member.name!r} (type={member.type!r})")
                if (member.mode & 0o7002) != 0:
                    raise DeployError(f"refusing unsafe mode {oct(member.mode)} on archive member {member.name!r}")

                clean_name = _validate_archive_member_name(member.name, member.isdir())
                if clean_name in seen_members:
                    raise DeployError(f"duplicate archive member: {clean_name!r}")
                seen_members.add(clean_name)

                dest = (staging_dir / clean_name).resolve()
                if dest == staging_res or not dest.is_relative_to(staging_res):
                    raise DeployError(f"archive member escapes staging directory: {member.name!r}")

                if member.isdir():
                    if clean_name in created_files:
                        raise DeployError(f"archive directory collides with file: {clean_name!r}")
                    _ensure_staging_dir(staging_dir, clean_name.split("/"))
                    created_dirs.add(clean_name)
                    continue

                if clean_name in created_dirs:
                    raise DeployError(f"archive file collides with directory: {clean_name!r}")
                if member.size < 0:
                    raise DeployError(f"negative member size for {clean_name!r}")
                if total_unpacked + member.size > MAX_UNPACKED_BYTES:
                    raise DeployError(f"unpacked size exceeds {MAX_UNPACKED_BYTES} byte cap")

                _ensure_staging_dir(staging_dir, clean_name.split("/")[:-1])

                extracted = tf.extractfile(member)
                if extracted is None:
                    raise DeployError(f"unable to extract regular file {clean_name!r}")

                written = 0
                fd_out = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                with extracted, os.fdopen(fd_out, "wb") as out_fh:
                    while chunk := extracted.read(_CHUNK_BYTES):
                        written += len(chunk)
                        total_unpacked += len(chunk)
                        if written > member.size:
                            raise DeployError(f"archive member {clean_name!r} exceeded declared size")
                        if total_unpacked > MAX_UNPACKED_BYTES:
                            raise DeployError(f"unpacked archive exceeded {MAX_UNPACKED_BYTES} byte cap")
                        out_fh.write(chunk)
                if written != member.size:
                    raise DeployError(f"truncated archive member {clean_name!r}: {written} vs {member.size}")
                os.chmod(dest, 0o644)
                created_files.add(clean_name)
        except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
            raise DeployError(f"failed to unpack archive: {exc}") from exc


_CAPTURE_PIP_VER_CODE = (
    "import importlib.metadata\n"
    "print(importlib.metadata.version('pip'))\n"
)

_VERIFY_INSTALLED_CODE = (
    "import importlib.metadata, json, re, sys\n"
    "expected = json.loads(sys.argv[1])\n"
    "expected_pip = sys.argv[2]\n"
    "norm = lambda n: re.sub(r'[-_.]+', '-', n).lower()\n"
    "installed = {}\n"
    "for d in importlib.metadata.distributions():\n"
    "    name = d.metadata.get('Name')\n"
    "    if name:\n"
    "        key = norm(name)\n"
    "        if key in installed:\n"
    "            raise SystemExit(f'duplicate installed distribution: {key}')\n"
    "        installed[key] = str(d.version)\n"
    "if installed.get('pip') != expected_pip:\n"
    "    raise SystemExit(f'pip version mismatch: {installed.get(\"pip\")!r} != {expected_pip!r}')\n"
    "extra = sorted(k for k in installed if k not in expected and k != 'pip')\n"
    "if extra:\n"
    "    raise SystemExit(f'unpinned packages installed: {extra}')\n"
    "for k, ver in sorted(expected.items()):\n"
    "    if installed.get(k) != ver:\n"
    "        raise SystemExit(f'installed version mismatch for {k}: {installed.get(k)!r} != {ver!r}')\n"
)


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _parse_wheel_filename(filename: str) -> tuple[str, str]:
    if not filename.endswith(".whl") or "/" in filename or "\\" in filename:
        raise DeployError(f"invalid wheel filename: {filename!r}")
    parts = filename[:-4].split("-")
    if len(parts) not in (5, 6) or any(not p or not _WHEEL_PART_RE.fullmatch(p) for p in parts):
        raise DeployError(f"invalid PEP 427 wheel filename: {filename!r}")
    return _normalize_dist_name(parts[0]), parts[1]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
    return h.hexdigest()


def _parse_requirements_lock(lock_path: Path) -> dict[str, tuple[str, set[str]]]:
    try:
        raw_text = lock_path.read_bytes().decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise DeployError(f"{lock_path.name} must be valid UTF-8") from exc
    for idx, ch in enumerate(raw_text):
        if ch != "\n" and not (0x20 <= ord(ch) <= 0x7E):
            raise DeployError(
                f"unsupported control or non-ASCII character {ch!r} at offset {idx} in {lock_path.name}"
            )
    raw_lines = raw_text.split("\n")
    logical_lines: list[str] = []
    for raw_ln in raw_lines:
        if "#" in raw_ln or "\\" in raw_ln:
            raise DeployError(f"comments and line continuations are forbidden in {lock_path.name}: {raw_ln!r}")
        if raw_ln == "":
            continue
        if raw_ln != raw_ln.strip() or not raw_ln:
            raise DeployError(f"invalid whitespace in {lock_path.name}: {raw_ln!r}")
        logical_lines.append(raw_ln)
    if not logical_lines:
        raise DeployError(f"wheelhouse lockfile is empty: {lock_path.name}")

    entries: dict[str, tuple[str, set[str]]] = {}
    for line in logical_lines:
        tokens = line.split()
        if len(tokens) != 2:
            raise DeployError(f"unhashed or malformed entry in {lock_path.name}: {line!r}")
        pin_match = _REQ_PIN_RE.fullmatch(tokens[0])
        if pin_match is None:
            raise DeployError(f"wheelhouse lockfile entry must use == version pin: {tokens[0]!r}")
        dist_norm = _normalize_dist_name(pin_match.group(1))
        if dist_norm == "pip":
            raise DeployError(f"{lock_path.name} must not include pip")
        version = pin_match.group(2)
        hm = _HASH_OPT_RE.fullmatch(tokens[1])
        if hm is None:
            raise DeployError(f"unsupported option in {lock_path.name} for {dist_norm}: {tokens[1]!r}")
        if dist_norm in entries:
            raise DeployError(f"duplicate package in {lock_path.name}: {dist_norm}")
        entries[dist_norm] = (version, {hm.group(1)})
    return entries


def _load_pinned_lock(pinned_lock_path: Path) -> dict[str, tuple[str, set[str]]]:
    if pinned_lock_path.is_symlink():
        raise DeployError(f"pinned server lockfile must not be a symlink: {pinned_lock_path}")
    try:
        st = os.lstat(pinned_lock_path)
    except OSError as exc:
        raise DeployError(f"pinned server lockfile missing or unreadable: {pinned_lock_path}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise DeployError(f"pinned server lockfile must not be a symlink: {pinned_lock_path}")
    if not stat.S_ISREG(st.st_mode):
        raise DeployError(f"pinned server lockfile must be a regular file: {pinned_lock_path}")
    if st.st_size <= 0:
        raise DeployError(f"pinned server lockfile is empty: {pinned_lock_path}")
    entries = _parse_requirements_lock(pinned_lock_path)
    if "a4b" in entries:
        raise DeployError(f"{pinned_lock_path.name} must not pin a4b")
    return entries


def _verify_wheelhouse_lock(
    staging_dir: Path,
    *,
    pinned_lock: str | Path | None = None,
) -> tuple[dict[str, str], list[str]]:
    effective_pinned_lock = Path(pinned_lock) if pinned_lock is not None else DEFAULT_PINNED_LOCK
    pinned_entries = _load_pinned_lock(effective_pinned_lock)

    wheels_dir = staging_dir / "wheels"
    if wheels_dir.is_symlink() or not wheels_dir.is_dir():
        raise DeployError("wheels/ directory missing from unpacked bundle")

    wheel_files: list[Path] = []
    lock_path = wheels_dir / "requirements-lock.txt"
    for entry in sorted(wheels_dir.iterdir()):
        if entry.is_symlink():
            raise DeployError(f"refusing symlink in wheels/: {entry.name!r}")
        if entry.is_dir() or not entry.is_file():
            raise DeployError(f"refusing non-regular entry in wheels/: {entry.name!r}")
        if entry.name == "requirements-lock.txt":
            continue
        if not entry.name.endswith(".whl"):
            raise DeployError(f"unexpected file in wheels/: {entry.name!r}")
        wheel_files.append(entry)

    if not wheel_files or not any(p.name.startswith("a4b-") for p in wheel_files):
        raise DeployError("wheels/ missing a4b-*.whl or wheelhouse packages")
    if lock_path.is_symlink() or not lock_path.is_file() or lock_path.stat().st_size <= 0:
        raise DeployError("wheels/requirements-lock.txt missing from unpacked bundle")

    meta_path = staging_dir / "meta" / "bundle_meta.json"
    if meta_path.is_symlink() or not meta_path.is_file():
        raise DeployError("meta/bundle_meta.json missing for wheelhouse hash verification")
    bundle_meta = _loads_strict_json(meta_path.read_text(encoding="utf-8"), "meta/bundle_meta.json")
    if not isinstance(bundle_meta, dict):
        raise DeployError("meta/bundle_meta.json must be a JSON object")
    raw_wheels_sha = bundle_meta.get("wheels_sha256")
    if not isinstance(raw_wheels_sha, dict) or not raw_wheels_sha:
        raise DeployError("meta/bundle_meta.json missing wheels_sha256 map")

    manifest_hashes: dict[str, str] = {}
    for whl_name, sha_val in raw_wheels_sha.items():
        if (
            not isinstance(whl_name, str)
            or not whl_name.endswith(".whl")
            or "/" in whl_name
            or "\\" in whl_name
            or not isinstance(sha_val, str)
            or not _SHA256_HEX_RE.fullmatch(sha_val)
        ):
            raise DeployError(f"invalid wheels_sha256 entry in meta/bundle_meta.json: {whl_name!r}")
        manifest_hashes[whl_name] = sha_val

    actual_names = {p.name for p in wheel_files}
    if set(manifest_hashes.keys()) != actual_names:
        extra = sorted(actual_names - set(manifest_hashes.keys()))
        missing = sorted(set(manifest_hashes.keys()) - actual_names)
        raise DeployError(
            f"wheelhouse manifest mismatch (extra unpinned={extra}, missing={missing})"
        )

    lock_entries = _parse_requirements_lock(lock_path)
    expected_dists: dict[str, str] = {}
    canonical_lines: list[tuple[str, str]] = []
    for whl in wheel_files:
        dist_norm, whl_ver = _parse_wheel_filename(whl.name)
        if dist_norm == "pip":
            raise DeployError(f"wheels/ must not contain pip wheel: {whl.name!r}")
        if dist_norm in expected_dists:
            raise DeployError(f"duplicate wheel distribution in wheels/: {dist_norm}")
        actual_sha = _sha256_file(whl)
        if actual_sha != manifest_hashes[whl.name]:
            raise DeployError(
                f"wheel SHA-256 mismatch for {whl.name}: {actual_sha} != {manifest_hashes[whl.name]}"
            )
        if dist_norm not in lock_entries:
            raise DeployError(f"wheel {whl.name!r} missing from wheels/requirements-lock.txt")
        pinned_ver, locked_hashes = lock_entries[dist_norm]
        if whl_ver != pinned_ver:
            raise DeployError(
                f"wheel {whl.name!r} version {whl_ver!r} != locked {pinned_ver!r}"
            )
        if actual_sha not in locked_hashes:
            raise DeployError(f"wheel {whl.name!r} SHA-256 mismatch against wheels/requirements-lock.txt")
        if dist_norm != "a4b":
            if dist_norm not in pinned_entries:
                raise DeployError(
                    f"wheel {whl.name!r} is not pinned in host {effective_pinned_lock.name}"
                )
            host_ver, host_hashes = pinned_entries[dist_norm]
            if whl_ver != host_ver:
                raise DeployError(
                    f"wheel {whl.name!r} version {whl_ver!r} != host pinned {host_ver!r}"
                )
            if actual_sha not in host_hashes:
                raise DeployError(
                    f"wheel {whl.name!r} SHA-256 mismatch against host {effective_pinned_lock.name}"
                )
        expected_dists[dist_norm] = whl_ver
        spec = f"{dist_norm}[server]=={whl_ver}" if dist_norm == "a4b" else f"{dist_norm}=={whl_ver}"
        canonical_lines.append((dist_norm, f"{spec} --hash=sha256:{actual_sha}"))

    if set(lock_entries.keys()) != set(expected_dists.keys()):
        missing_locked = sorted(set(lock_entries.keys()) - set(expected_dists.keys()))
        raise DeployError(f"locked wheel missing from wheels/: {', '.join(missing_locked)}")
    if "a4b" not in expected_dists:
        raise DeployError("a4b package missing from wheels/requirements-lock.txt")

    canonical_lines.sort(key=lambda item: item[0])
    return expected_dists, [line for _, line in canonical_lines]


def _install_release_venv(
    staging_dir: Path,
    *,
    python_bin: str,
    pinned_lock: str | Path | None = None,
) -> Path:
    _validate_python_bin(python_bin)
    wheels_dir = staging_dir / "wheels"
    expected_dists, canonical_lock_lines = _verify_wheelhouse_lock(staging_dir, pinned_lock=pinned_lock)

    pip_env = {k: v for k, v in os.environ.items() if not k.startswith("PIP_")}
    pip_env["PIP_CONFIG_FILE"] = os.devnull

    venv_dir = staging_dir / "venv"
    venv_proc = subprocess.run(
        [python_bin, "-I", "-m", "venv", str(venv_dir)],
        cwd=str(staging_dir),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if venv_proc.returncode != 0:
        raise DeployError(f"failed to create release venv: {venv_proc.stderr.strip() or venv_proc.stdout.strip()}")

    venv_python = venv_dir / "bin" / "python"
    if not venv_python.exists():
        raise DeployError(f"venv python missing after creation: {venv_python}")

    pip_ver_proc = subprocess.run(
        [str(venv_python), "-I", "-c", _CAPTURE_PIP_VER_CODE],
        env=pip_env,
        cwd=str(staging_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    initial_pip_version = pip_ver_proc.stdout.strip()
    if pip_ver_proc.returncode != 0 or not initial_pip_version:
        detail = pip_ver_proc.stderr.strip() or pip_ver_proc.stdout.strip() or "empty pip version"
        raise DeployError(f"failed to inspect initial venv pip version: {detail}")

    with tempfile.TemporaryDirectory(prefix="a4b-lock-") as lock_tmp_dir:
        canonical_lock_path = Path(lock_tmp_dir) / "requirements-lock.txt"
        canonical_lock_path.write_text("\n".join(canonical_lock_lines) + "\n", encoding="utf-8")
        os.chmod(canonical_lock_path, 0o600)
        pip_proc = subprocess.run(
            [
                str(venv_python),
                "-I",
                "-m",
                "pip",
                "install",
                "--isolated",
                "--disable-pip-version-check",
                "--no-input",
                "--no-index",
                "--no-deps",
                "--only-binary=:all:",
                "--require-hashes",
                "--find-links",
                str(wheels_dir),
                "-r",
                str(canonical_lock_path),
            ],
            env=pip_env,
            cwd=str(staging_dir),
            capture_output=True,
            text=True,
            timeout=300,
        )
    if pip_proc.returncode != 0:
        err_msg = pip_proc.stderr.strip() or pip_proc.stdout.strip()
        raise DeployError(f"offline wheel install failed: {err_msg}")

    verify_proc = subprocess.run(
        [
            str(venv_python),
            "-I",
            "-c",
            _VERIFY_INSTALLED_CODE,
            json.dumps(expected_dists, sort_keys=True),
            initial_pip_version,
        ],
        env=pip_env,
        cwd=str(staging_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if verify_proc.returncode != 0:
        detail = verify_proc.stderr.strip() or verify_proc.stdout.strip()
        raise DeployError(f"installed wheel verification failed: {detail}")

    check_proc = subprocess.run(
        [str(venv_python), "-I", "-m", "pip", "check"],
        env=pip_env,
        cwd=str(staging_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if check_proc.returncode != 0:
        detail = check_proc.stderr.strip() or check_proc.stdout.strip()
        raise DeployError(f"installed wheel dependency check failed: {detail}")
    return venv_python


def _smoke_check_unpacked(staging_dir: Path, manifest: dict[str, Any], *, venv_python: Path | None = None) -> None:
    index_path = staging_dir / "site" / "index.html"
    if index_path.is_symlink() or not index_path.is_file():
        raise SmokeCheckError("smoke check failed: site/index.html missing or not a regular file")
    if index_path.stat().st_size <= 0:
        raise SmokeCheckError("smoke check failed: site/index.html is empty")

    meta_path = staging_dir / "meta" / "bundle_meta.json"
    if meta_path.is_symlink() or not meta_path.is_file():
        raise SmokeCheckError("smoke check failed: meta/bundle_meta.json missing")
    try:
        bundle_meta = _loads_strict_json(meta_path.read_text(encoding="utf-8"), "meta/bundle_meta.json")
    except DeployError as exc:
        raise SmokeCheckError(str(exc)) from exc
    if not isinstance(bundle_meta, dict):
        raise SmokeCheckError("smoke check failed: meta/bundle_meta.json must be a JSON object")
    if bundle_meta.get("build_commit") != manifest["build_commit"]:
        raise SmokeCheckError("smoke check failed: meta/bundle_meta.json build_commit mismatch")
    if bundle_meta.get("map_sqlite_sha256") != manifest["map_sqlite_sha256"]:
        raise SmokeCheckError("smoke check failed: meta/bundle_meta.json map_sqlite_sha256 mismatch")

    db_path = staging_dir / "map" / "a4b_map.sqlite"
    sha_path = staging_dir / "map" / "a4b_map.sqlite.sha256"
    if db_path.is_symlink() or not db_path.is_file():
        raise SmokeCheckError("smoke check failed: map/a4b_map.sqlite missing")
    if sha_path.is_symlink() or not sha_path.is_file():
        raise SmokeCheckError("smoke check failed: map/a4b_map.sqlite.sha256 missing")

    sha_tokens = sha_path.read_text(encoding="utf-8").strip().split()
    if len(sha_tokens) < 2 or not _SHA256_HEX_RE.fullmatch(sha_tokens[0]) or sha_tokens[1].lstrip("*") != "a4b_map.sqlite":
        raise SmokeCheckError("smoke check failed: malformed map/a4b_map.sqlite.sha256")
    h = hashlib.sha256()
    with db_path.open("rb") as fh:
        while chunk := fh.read(_CHUNK_BYTES):
            h.update(chunk)
    actual_db_sha = h.hexdigest()
    if actual_db_sha != sha_tokens[0] or actual_db_sha != manifest["map_sqlite_sha256"]:
        raise SmokeCheckError("smoke check failed: map/a4b_map.sqlite SHA-256 mismatch")

    uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SmokeCheckError(f"smoke check failed: cannot open map/a4b_map.sqlite read-only: {exc}") from exc
    try:
        rows = conn.execute(
            "SELECT build_commit, built_at, paper_count, claim_count, node_count, link_count FROM meta"
        ).fetchall()
        if len(rows) != 1:
            raise SmokeCheckError(f"smoke check failed: expected 1 row in SQLite meta table, got {len(rows)}")
        db_commit = str(rows[0][0] or "").strip().lower()
        db_built_at = str(rows[0][1] or "").strip()
        if not _COMMIT_PREFIX_RE.fullmatch(db_commit) or not manifest["build_commit"].startswith(db_commit):
            raise SmokeCheckError(
                f"smoke check failed: SQLite meta.build_commit {db_commit!r} != {manifest['build_commit']!r}"
            )
        try:
            _validate_iso8601(db_built_at, "SQLite meta.built_at")
        except DeployError as exc:
            raise SmokeCheckError(str(exc)) from exc
        for col_label, val in zip(("paper_count", "claim_count", "node_count", "link_count"), rows[0][2:]):
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                raise SmokeCheckError(f"smoke check failed: invalid SQLite meta.{col_label}: {val!r}")
        tables = [
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if r[0]
        ]
        if "claims" not in tables:
            raise SmokeCheckError("smoke check failed: SQLite claims table missing")
        for tbl in tables:
            escaped_tbl = tbl.replace('"', '""')
            tbl_cols = conn.execute(f'PRAGMA table_info("{escaped_tbl}")').fetchall()
            col_names = {str(r[1]).lower() for r in tbl_cols}
            if "quote" in col_names:
                raise SmokeCheckError(f"smoke check failed: SQLite {tbl} table must not have a quote column")
            if tbl == "claims" and "evidence_summary" in col_names:
                non_empty = conn.execute(
                    "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
                ).fetchone()
                if non_empty is not None:
                    raise SmokeCheckError("smoke check failed: SQLite claims.evidence_summary must be empty/null")
    except sqlite3.Error as exc:
        raise SmokeCheckError(f"smoke check failed: SQLite query error: {exc}") from exc
    finally:
        conn.close()

    # Verify FTS5 availability in Python's sqlite3 (using the release venv python when present).
    fts5_code = (
        "import sqlite3; c = sqlite3.connect(':memory:'); "
        "c.execute('CREATE VIRTUAL TABLE t USING fts5(x)'); c.close()"
    )
    if venv_python is not None:
        fts_proc = subprocess.run(
            [str(venv_python), "-I", "-c", fts5_code],
            cwd=str(staging_dir),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if fts_proc.returncode != 0:
            raise SmokeCheckError(f"smoke check failed: Python sqlite3 lacks FTS5: {fts_proc.stderr.strip()}")
    else:
        try:
            mem = sqlite3.connect(":memory:")
            mem.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
            mem.close()
        except sqlite3.Error as exc:
            raise SmokeCheckError(f"smoke check failed: Python sqlite3 lacks FTS5: {exc}") from exc


def _build_release_fts_index(
    staging_dir: Path,
    *,
    venv_python: Path,
    fts_timeout: int = DEFAULT_FTS_TIMEOUT,
) -> Path | None:
    """Build read-only FTS5 index `map/a4b_map_fts.sqlite` inside staging_dir when map tables exist."""
    _validate_positive_int(fts_timeout, "--fts-timeout")
    db_path = staging_dir / "map" / "a4b_map.sqlite"
    fts_path = staging_dir / "map" / "a4b_map_fts.sqlite"
    if fts_path.is_symlink():
        raise SmokeCheckError("smoke check failed: map/a4b_map_fts.sqlite must not be a symlink")

    uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        conn = sqlite3.connect(uri, uri=True)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if r[0]
            }
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise SmokeCheckError(f"smoke check failed: cannot inspect map/a4b_map.sqlite tables: {exc}") from exc

    if not {"meta", "papers", "nodes", "links", "claims"}.issubset(tables):
        return None

    try:
        proc = subprocess.run(
            [
                str(venv_python),
                "-P",
                "-c",
                "import sys; from a4b.server.fts import main; raise SystemExit(main(sys.argv[1:]))",
                "--map-db",
                str(db_path),
                "--out",
                str(fts_path),
            ],
            capture_output=True,
            text=True,
            timeout=fts_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise SmokeCheckError(f"smoke check failed: FTS5 index build timed out after {fts_timeout}s") from exc

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise SmokeCheckError(f"smoke check failed: failed to build FTS5 index: {detail}")

    if fts_path.is_symlink() or not fts_path.is_file():
        raise SmokeCheckError("smoke check failed: FTS5 build did not produce regular map/a4b_map_fts.sqlite")
    os.chmod(fts_path, 0o644)

    fts_uri = f"{fts_path.resolve().as_uri()}?mode=ro&immutable=1"
    try:
        fconn = sqlite3.connect(fts_uri, uri=True)
        try:
            meta_rows = fconn.execute("SELECT schema_version, build_commit FROM fts_meta").fetchall()
            if len(meta_rows) != 1 or str(meta_rows[0][0]) != "1":
                raise SmokeCheckError("smoke check failed: malformed fts_meta in map/a4b_map_fts.sqlite")
            fconn.execute("SELECT count(*) FROM search_docs").fetchone()
            fconn.execute("SELECT rowid FROM search_fts WHERE search_fts MATCH '\"a4b_smoke_probe\"' LIMIT 1").fetchall()
        finally:
            fconn.close()
    except sqlite3.Error as exc:
        raise SmokeCheckError(f"smoke check failed: FTS5 index query failed: {exc}") from exc
    return fts_path


def _poll_local_health(port: int, expected_commit: str, *, timeout: float, proc: subprocess.Popen[str] | None = None) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, float(timeout))
    last_err = "health endpoint did not respond"
    last_foreign = False
    while True:
        if proc is not None and proc.poll() is not None:
            stderr_txt = (proc.stderr.read() if proc.stderr else "").strip()
            raise DeployError(f"smoke server exited prematurely ({proc.returncode}): {stderr_txt}")
        conn: http.client.HTTPConnection | None = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            raw = resp.read(1 << 20)
            server_hdr = resp.getheader("X-A4B-Server")
            if resp.status == 200:
                doc = _loads_strict_json(raw.decode("utf-8"), "/health")
                if isinstance(doc, dict) and doc.get("status") == "ok":
                    reported = str(doc.get("build_commit") or "").strip().lower()
                    if _COMMIT_PREFIX_RE.fullmatch(reported):
                        last_foreign = False
                        if expected_commit.startswith(reported):
                            return doc
                        last_err = f"health build_commit {reported!r} does not match {expected_commit!r}"
                    else:
                        last_foreign = True
                        last_err = f"foreign /health responder missing valid build_commit: {doc!r}"
                else:
                    last_foreign = True
                    last_err = f"foreign responder on /health: {doc!r}"
            else:
                is_ours_500 = False
                if resp.status == 500:
                    if server_hdr == "1":
                        is_ours_500 = True
                    else:
                        try:
                            err_doc = _loads_strict_json(raw.decode("utf-8"), "/health")
                            is_ours_500 = isinstance(err_doc, dict) and err_doc == {"error": "health check failed"}
                        except (UnicodeDecodeError, DeployError):
                            is_ours_500 = False
                if is_ours_500:
                    last_foreign = False
                    last_err = "/health returned HTTP 500"
                else:
                    last_foreign = True
                    last_err = f"foreign responder on /health returned HTTP {resp.status}"
        except ConnectionRefusedError as exc:
            last_foreign = False
            last_err = str(exc)
        except (http.client.HTTPException, TimeoutError) as exc:
            last_foreign = True
            last_err = f"non-a4b or unresponsive listener: {exc}"
        except (OSError, ValueError, DeployError) as exc:
            last_foreign = isinstance(
                exc,
                (DeployError, UnicodeDecodeError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError),
            )
            last_err = str(exc)
        finally:
            if conn is not None:
                conn.close()

        if time.monotonic() >= deadline:
            if last_foreign:
                raise ForeignResponderError(
                    f"foreign responder on 127.0.0.1:{port}/health within {timeout}s: {last_err}"
                )
            raise DeployError(f"health check on 127.0.0.1:{port}/health failed within {timeout}s: {last_err}")
        time.sleep(0.15)


def _smoke_check_server(
    staging_dir: Path,
    manifest: dict[str, Any],
    *,
    venv_python: Path,
    smoke_port: int,
    timeout: int = 15,
    status_file: Path | None = None,
    limit_concurrency: int = 64,
) -> None:
    cmd = [
        str(venv_python),
        "-P",
        "-m",
        "a4b.server",
        "--bundle",
        str(staging_dir),
        "--host",
        "127.0.0.1",
        "--port",
        str(smoke_port),
        "--limit-concurrency",
        str(limit_concurrency),
    ]
    if status_file is not None:
        cmd.extend(["--status-file", str(status_file)])
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        _poll_local_health(smoke_port, manifest["build_commit"], timeout=timeout, proc=proc)
        if (staging_dir / "map" / "a4b_map_fts.sqlite").is_file():
            conn: http.client.HTTPConnection | None = None
            try:
                conn = http.client.HTTPConnection("127.0.0.1", smoke_port, timeout=2)
                conn.request("GET", "/api/health")
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status != 200:
                    raise SmokeCheckError(f"smoke check failed: /api/health returned HTTP {resp.status}")
                api_doc = _loads_strict_json(raw.decode("utf-8"), "/api/health")
                if not isinstance(api_doc, dict) or api_doc.get("api_version") != "1" or not api_doc.get("ok"):
                    raise SmokeCheckError(f"smoke check failed: unexpected /api/health payload: {api_doc!r}")
                reported = str(api_doc.get("build_commit") or "").strip().lower()
                if not _COMMIT_PREFIX_RE.fullmatch(reported) or not manifest["build_commit"].startswith(reported):
                    raise SmokeCheckError(
                        f"smoke check failed: /api/health build_commit {reported!r} != {manifest['build_commit']!r}"
                    )
            except (OSError, http.client.HTTPException, ValueError) as exc:
                raise SmokeCheckError(f"smoke check failed: /api/health probe error: {exc}") from exc
            finally:
                if conn is not None:
                    conn.close()
    except DeployError as exc:
        raise SmokeCheckError(str(exc)) from exc
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def _run_service_command(cmd: list[str], action: str) -> None:
    env = os.environ.copy()
    if cmd and Path(cmd[0]).name == "systemctl" and not env.get("XDG_RUNTIME_DIR"):
        env["XDG_RUNTIME_DIR"] = f"/run/user/{os.getuid()}"
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit code {proc.returncode}"
        raise DeployError(f"server {action} command failed: {detail}")


def _run_restart_command(restart_cmd: list[str]) -> None:
    _run_service_command(restart_cmd, "restart")


def _derive_stop_command(restart_cmd: list[str]) -> list[str] | None:
    if restart_cmd and Path(restart_cmd[0]).name == "systemctl" and "restart" in restart_cmd:
        return ["stop" if tok == "restart" else tok for tok in restart_cmd]
    return None


def _run_stop_command(stop_cmd: list[str]) -> None:
    _run_service_command(stop_cmd, "stop")


def _prune_old_releases(
    releases_dir: Path,
    *,
    active_target: Path,
    release_order: list[str],
    keep: int = KEEP_RELEASES,
    protected_targets: list[Path] | None = None,
    good_releases: list[str] | None = None,
) -> list[str]:
    active_res = active_target.resolve()
    protected_res = {p.resolve() for p in (protected_targets or []) if p.exists()}
    good_set = set(good_releases) if good_releases is not None else None
    order_map = {name: idx for idx, name in enumerate(release_order)}
    candidates: list[Path] = []
    for entry in releases_dir.iterdir():
        if entry.name.startswith("."):
            if entry.is_dir() and not entry.is_symlink():
                shutil.rmtree(entry)
            continue
        if entry.is_dir() and not entry.is_symlink():
            candidates.append(entry)

    candidates.sort(
        key=lambda p: (
            1 if (good_set is None or p.name in good_set) else 0,
            p.stat().st_mtime_ns,
            order_map.get(p.name, -1),
            p.name,
        ),
        reverse=True,
    )
    kept: list[Path] = candidates[:keep]
    kept_res = {p.resolve() for p in kept}
    removed: list[str] = []
    for cand in candidates[keep:]:
        if cand.resolve() == active_res or cand.resolve() in kept_res:
            continue
        if cand.resolve() in protected_res:
            continue
        shutil.rmtree(cand)
        removed.append(cand.name)
    return removed


def _unique_fallback_release_dir(releases_dir: Path, rel_name: str) -> Path:
    suffix = 1
    while True:
        candidate = releases_dir / f"{rel_name}-{os.getpid()}-{suffix}"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        suffix += 1


def _switch_current_symlink(root_path: Path, current_link: Path, rel_target: str | None) -> None:
    if rel_target is None:
        if current_link.exists() or current_link.is_symlink():
            current_link.unlink()
        return
    tmp_link = root_path / f".current.tmp.{os.getpid()}"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    os.symlink(rel_target, tmp_link)
    os.replace(tmp_link, current_link)


def _sigterm_handler(_signum: int, _frame: Any) -> None:
    raise SystemExit(143)


def _current_link_matches(current_link: Path, expected_target: str | None) -> bool:
    if expected_target is None:
        return not current_link.exists() and not current_link.is_symlink()
    if not current_link.is_symlink():
        return False
    try:
        return os.readlink(current_link) == expected_target
    except OSError:
        return False


def _read_release_meta(release_dir: Path) -> dict[str, Any] | None:
    meta_file = release_dir / "meta" / "bundle_meta.json"
    if meta_file.is_symlink() or not meta_file.is_file():
        return None
    try:
        meta = _loads_strict_json(meta_file.read_text(encoding="utf-8"), "bundle_meta.json")
    except DeployError:
        return None
    if not isinstance(meta, dict):
        return None
    commit = meta.get("build_commit")
    if not isinstance(commit, str) or not _COMMIT_40_RE.fullmatch(commit):
        return None
    return meta


def _apply_ok_release_to_state(
    target_state: dict[str, Any],
    *,
    release_dir_name: str,
    release_path: Path,
    last_ok_src: dict[str, Any] | None,
) -> None:
    if isinstance(last_ok_src, dict) and last_ok_src.get("release_dir") == release_dir_name:
        target_state["build_commit"] = last_ok_src["build_commit"]
        target_state["bundle_sha256"] = last_ok_src.get("bundle_sha256", "")
        target_state["built_at"] = last_ok_src.get("built_at", "")
        target_state["deployed_at"] = last_ok_src.get("deployed_at")
    else:
        meta = _read_release_meta(release_path) or {}
        target_state["build_commit"] = meta.get("build_commit", "")
        target_state["bundle_sha256"] = ""
        target_state["built_at"] = meta.get("built_at", "")
    target_state["release_dir"] = release_dir_name
    target_state["last_deploy_result"] = "ok"


def _reconcile_pending_state(state: dict[str, Any], current_link: Path, releases_dir: Path) -> None:
    if state.get("last_deploy_result") != "pending" or not current_link.is_symlink():
        return
    try:
        cur_target = current_link.resolve(strict=True)
        rel_res = releases_dir.resolve()
    except OSError:
        return
    if cur_target == rel_res or not cur_target.is_relative_to(rel_res) or not cur_target.is_dir():
        return
    cur_name = cur_target.name
    stale_rel = state.get("release_dir")
    if cur_name == stale_rel:
        return
    last_ok = state.get("last_ok")
    is_known_good = (
        (isinstance(last_ok, dict) and last_ok.get("release_dir") == cur_name)
        or cur_name in state.get("good_releases", [])
    )
    if not is_known_good:
        return
    _apply_ok_release_to_state(state, release_dir_name=cur_name, release_path=cur_target, last_ok_src=last_ok)
    if isinstance(stale_rel, str) and stale_rel and not (releases_dir / stale_rel).exists():
        state["releases"] = [r for r in state.get("releases", []) if r != stale_rel]


def _validate_port(port: int, label: str) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise DeployError(f"invalid {label}: {port!r}")
    return port


def _validate_positive_int(value: int, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise DeployError(f"invalid {label}: {value!r}")
    return value


def deploy_site(
    root: str | Path,
    *,
    repo: str = DEFAULT_REPO,
    tag: str = DEFAULT_TAG,
    source_dir: str | Path | None = None,
    timeout: int = 60,
    python_bin: str = DEFAULT_PYTHON_BIN,
    smoke_port: int = DEFAULT_SMOKE_PORT,
    serve_port: int = DEFAULT_SERVE_PORT,
    health_timeout: int = DEFAULT_HEALTH_TIMEOUT,
    fts_timeout: int = DEFAULT_FTS_TIMEOUT,
    restart_cmd: list[str] | None = None,
    skip_restart: bool = False,
    pinned_lock: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run one deployment cycle. Returns `(exit_code, result_dict)`."""
    if not _REPO_RE.fullmatch(repo) or ".." in repo or any(p in {".", ".."} for p in repo.split("/")):
        raise DeployError(f"invalid --repo {repo!r}")
    if not _TAG_RE.fullmatch(tag) or ".." in tag or tag in {".", ".."}:
        raise DeployError(f"invalid --tag {tag!r}")
    _validate_python_bin(python_bin)
    if pinned_lock is not None:
        _load_pinned_lock(Path(pinned_lock))
    _validate_port(smoke_port, "--smoke-port")
    _validate_port(serve_port, "--serve-port")
    _validate_positive_int(fts_timeout, "--fts-timeout")
    if smoke_port == serve_port:
        raise DeployError(f"--smoke-port and --serve-port must differ (got {smoke_port})")

    root_path = Path(root)
    if root_path.is_symlink():
        raise DeployError(f"deploy root must not be a symlink: {root_path}")
    if root_path.exists() and not root_path.is_dir():
        raise DeployError(f"deploy root is not a directory: {root_path}")
    root_path.mkdir(parents=True, exist_ok=True)

    releases_dir = root_path / "releases"
    if releases_dir.is_symlink():
        raise DeployError(f"releases directory must not be a symlink: {releases_dir}")
    if releases_dir.exists() and not releases_dir.is_dir():
        raise DeployError(f"releases path is not a directory: {releases_dir}")
    releases_dir.mkdir(exist_ok=True)

    current_link = root_path / "current"
    if (current_link.exists() or current_link.is_symlink()) and not current_link.is_symlink():
        raise DeployError(f"refusing to replace non-symlink {current_link}")

    lock_path = root_path / ".deploy.lock"
    if lock_path.is_symlink():
        raise DeployError(f"deploy lock must not be a symlink: {lock_path}")
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o644)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise DeployError("another deployment is already in progress") from exc
            raise

        state_path = root_path / "state.json"
        src_path = Path(source_dir) if source_dir is not None else None
        manifest_commit = ""
        manifest_sha = ""
        state: dict[str, Any] = {
            "consecutive_mismatches": 0,
            "releases": [],
            "good_releases": [],
            "failed_shas": [],
            "failed_commits": [],
            "failure_records": {},
            "last_ok": None,
        }
        staging_dir: Path | None = None
        tmp_tar: Path | None = None
        bundle_stage_started = False
        effective_restart_cmd = restart_cmd if restart_cmd is not None else ["systemctl", "--user", "restart", "a4b-server.service"]
        prev_sigterm_handler: Any = None
        installed_sigterm = False
        if threading.current_thread() is threading.main_thread():
            prev_sigterm_handler = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _sigterm_handler)
            installed_sigterm = True

        try:
            state = _load_state(state_path)
            _reconcile_pending_state(state, current_link, releases_dir)
            _prune_expired_failures(state)
            manifest_raw = _read_manifest_bytes(repo=repo, tag=tag, source_dir=src_path, timeout=timeout)
            manifest = _validate_manifest(_loads_strict_json(manifest_raw.decode("utf-8"), BUNDLE_MANIFEST_NAME))
            manifest_commit = manifest["build_commit"]
            manifest_sha = manifest["bundle_sha256"]

            if _active_release_matches(root_path, releases_dir, state, manifest):
                served_commit = str(state.get("build_commit") or manifest_commit)
                served_sha = str(state.get("bundle_sha256") or "")
                state["consecutive_mismatches"] = 0
                _save_state(state_path, state)
                _write_status(
                    root_path,
                    last_deploy_result="noop",
                    detail="no-op: current already matches site-bundle.json",
                    build_commit=served_commit,
                    bundle_sha256=served_sha,
                    deployed_at=state.get("deployed_at"),
                    consecutive_mismatches=0,
                )
                return 0, {"status": "noop", "build_commit": served_commit, "bundle_sha256": served_sha}

            if manifest_sha in state.get("failed_shas", []) or manifest_commit in state.get("failed_commits", []):
                _consume_skip_cooldown(state, commit=manifest_commit, sha=manifest_sha)
                state["consecutive_mismatches"] = 0
                _save_state(state_path, state)
                served_commit = str(state.get("build_commit") or "")
                served_sha = str(state.get("bundle_sha256") or "")
                detail = f"skipping previously rolled-back bundle {manifest_commit[:12]}-{manifest_sha[:8]}"
                _write_status(
                    root_path,
                    last_deploy_result="failed",
                    detail=detail,
                    build_commit=served_commit,
                    bundle_sha256=served_sha,
                    deployed_at=state.get("deployed_at"),
                    consecutive_mismatches=0,
                )
                return 1, {
                    "status": "failed",
                    "skipped_failed": True,
                    "build_commit": manifest_commit,
                    "bundle_sha256": manifest_sha,
                    "error": detail,
                }

            fd_tar, tmp_tar_str = tempfile.mkstemp(dir=root_path, prefix=".download-", suffix=".tar.gz")
            os.close(fd_tar)
            tmp_tar = Path(tmp_tar_str)

            _stream_bundle_archive(
                tmp_tar,
                repo=repo,
                tag=tag,
                source_dir=src_path,
                expected_sha256=manifest_sha,
                expected_size=manifest["bundle_size_bytes"],
                timeout=timeout,
            )

            staging_dir = Path(tempfile.mkdtemp(prefix=f".staging-{manifest_commit[:12]}-", dir=releases_dir))
            os.chmod(staging_dir, 0o755)
            bundle_stage_started = True
            _unpack_bundle_safely(tmp_tar, staging_dir)
            if pinned_lock is not None:
                venv_python = _install_release_venv(staging_dir, python_bin=python_bin, pinned_lock=pinned_lock)
            else:
                venv_python = _install_release_venv(staging_dir, python_bin=python_bin)
            _smoke_check_unpacked(staging_dir, manifest, venv_python=venv_python)
            _build_release_fts_index(staging_dir, venv_python=venv_python, fts_timeout=fts_timeout)
            _smoke_check_server(
                staging_dir,
                manifest,
                venv_python=venv_python,
                smoke_port=smoke_port,
                status_file=root_path / "status.json",
            )

            rel_name = f"{manifest_commit[:12]}-{manifest_sha[:8]}"
            final_dir = releases_dir / rel_name
            active_res = current_link.resolve() if current_link.is_symlink() and current_link.exists() else None
            if final_dir.is_symlink():
                if active_res is not None and final_dir.resolve() == active_res:
                    final_dir = _unique_fallback_release_dir(releases_dir, rel_name)
                else:
                    final_dir.unlink()
            elif final_dir.exists():
                if final_dir.is_dir() and active_res is not None and final_dir.resolve() == active_res:
                    final_dir = _unique_fallback_release_dir(releases_dir, rel_name)
                elif final_dir.is_dir():
                    shutil.rmtree(final_dir)
                else:
                    final_dir.unlink()

            prev_link_target = os.readlink(current_link) if current_link.is_symlink() else None
            prev_resolved = current_link.resolve() if current_link.is_symlink() and current_link.exists() else None
            prev_state = copy.deepcopy(state)

            deployed_now = _utc_now_iso()
            order = [name for name in state.get("releases", []) if name != final_dir.name]
            order.append(final_dir.name)
            verified_good = [name for name in state.get("good_releases", []) if name != final_dir.name]
            prev_release_dir = prev_state.get("release_dir")
            if (
                prev_state.get("last_deploy_result") == "ok"
                and isinstance(prev_release_dir, str)
                and prev_release_dir
                and prev_release_dir != final_dir.name
                and prev_release_dir not in verified_good
            ):
                verified_good.append(prev_release_dir)
            good_order = [*verified_good, final_dir.name]
            prev_good_name = good_order[-2] if len(good_order) >= 2 else None
            protected_targets = [releases_dir / prev_good_name] if prev_good_name else []

            if prev_link_target is not None and prev_state.get("last_deploy_result") != "ok":
                fallback_dir: Path | None = None
                for cand_name in reversed(verified_good):
                    cand_path = releases_dir / cand_name
                    if (
                        cand_path.is_dir()
                        and not cand_path.is_symlink()
                        and (cand_path / "site" / "index.html").is_file()
                        and _read_release_meta(cand_path) is not None
                    ):
                        fallback_dir = cand_path
                        break
                if fallback_dir is not None:
                    prev_link_target = f"releases/{fallback_dir.name}"
                    prev_resolved = fallback_dir.resolve()
                    _apply_ok_release_to_state(
                        prev_state,
                        release_dir_name=fallback_dir.name,
                        release_path=fallback_dir,
                        last_ok_src=prev_state.get("last_ok"),
                    )
                else:
                    prev_link_target = None
                    prev_resolved = None
                    for stale_key in (
                        "build_commit",
                        "bundle_sha256",
                        "built_at",
                        "deployed_at",
                        "release_dir",
                        "last_deploy_result",
                    ):
                        prev_state.pop(stale_key, None)

            new_state = {
                "build_commit": manifest_commit,
                "bundle_sha256": manifest_sha,
                "built_at": manifest["built_at"],
                "deployed_at": deployed_now,
                "release_dir": final_dir.name,
                "last_deploy_result": "pending",
                "consecutive_mismatches": 0,
                "updated_at": deployed_now,
                "releases": order,
                "good_releases": list(verified_good),
                "failed_shas": list(state.get("failed_shas", [])),
                "failed_commits": list(state.get("failed_commits", [])),
                "failure_records": copy.deepcopy(state.get("failure_records", {})),
                "last_ok": copy.deepcopy(prev_state.get("last_ok")),
            }

            os.replace(staging_dir, final_dir)
            staging_dir = None

            live_poll_failed_ours = False
            try:
                _switch_current_symlink(root_path, current_link, f"releases/{final_dir.name}")
                _save_state(state_path, new_state)
                if not skip_restart:
                    _run_restart_command(effective_restart_cmd)
                    try:
                        health_doc = _poll_local_health(serve_port, manifest_commit, timeout=health_timeout)
                    except ForeignResponderError:
                        raise
                    except DeployError:
                        live_poll_failed_ours = True
                        raise
                    if (
                        isinstance(health_doc, dict)
                        and "built_at" in health_doc
                        and health_doc.get("built_at") != manifest["built_at"]
                    ):
                        live_poll_failed_ours = True
                        raise DeployError(
                            f"live /health built_at {health_doc.get('built_at')!r} does not match {manifest['built_at']!r}"
                        )
                _write_status(
                    root_path,
                    last_deploy_result="ok",
                    detail=f"deployed {final_dir.name}",
                    build_commit=manifest_commit,
                    bundle_sha256=manifest_sha,
                    deployed_at=deployed_now,
                    consecutive_mismatches=0,
                )
                new_state["last_deploy_result"] = "ok"
                new_state["good_releases"] = good_order
                new_state["last_ok"] = {
                    "build_commit": manifest_commit,
                    "bundle_sha256": manifest_sha,
                    "built_at": manifest["built_at"],
                    "deployed_at": deployed_now,
                    "release_dir": final_dir.name,
                }
                new_state["failed_shas"] = []
                new_state["failed_commits"] = []
                new_state["failure_records"] = {}
                _save_state(state_path, new_state)
            except BaseException as live_exc:
                if installed_sigterm:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                rollback_notes: list[str] = []
                link_restored = False
                try:
                    _switch_current_symlink(root_path, current_link, prev_link_target)
                    link_restored = True
                except Exception as rb_link_exc:
                    if _current_link_matches(current_link, prev_link_target):
                        link_restored = True
                    else:
                        rollback_notes.append(f"rollback symlink restore failed: {rb_link_exc}")

                if link_restored and prev_link_target is None and not skip_restart:
                    stop_cmd = _derive_stop_command(effective_restart_cmd)
                    if stop_cmd is not None:
                        try:
                            _run_stop_command(stop_cmd)
                        except Exception as rb_stop_exc:
                            rollback_notes.append(f"rollback stop failed: {rb_stop_exc}")

                if link_restored and (prev_resolved is None or final_dir.resolve() != prev_resolved):
                    try:
                        if final_dir.is_symlink():
                            final_dir.unlink()
                        elif final_dir.exists():
                            shutil.rmtree(final_dir)
                    except Exception as rb_rm_exc:
                        rollback_notes.append(f"failed release cleanup failed: {rb_rm_exc}")

                record_failure = live_poll_failed_ours and not isinstance(
                    live_exc, (KeyboardInterrupt, SystemExit, ForeignResponderError)
                )
                record_transient = isinstance(live_exc, ForeignResponderError) or (
                    isinstance(live_exc, SystemExit) and live_exc.code == 143
                )
                if link_restored:
                    if record_failure:
                        records = copy.deepcopy(prev_state.get("failure_records", {}))
                        fail_now = _utc_now_iso()
                        _update_failure_record(records, f"sha:{manifest_sha}", immediate_skip=True, now_iso=fail_now)
                        _update_failure_record(records, f"commit:{manifest_commit}", immediate_skip=True, now_iso=fail_now)
                        prev_state["failure_records"] = records
                        failed_shas = [s for s in prev_state.get("failed_shas", []) if s != manifest_sha]
                        failed_shas.append(manifest_sha)
                        prev_state["failed_shas"] = failed_shas[-50:]
                        failed_commits = [c for c in prev_state.get("failed_commits", []) if c != manifest_commit]
                        failed_commits.append(manifest_commit)
                        prev_state["failed_commits"] = failed_commits[-50:]
                    elif record_transient:
                        records = copy.deepcopy(prev_state.get("failure_records", {}))
                        fail_now = _utc_now_iso()
                        sha_cnt = _update_failure_record(
                            records, f"sha:{manifest_sha}", immediate_skip=False, now_iso=fail_now
                        )
                        commit_cnt = _update_failure_record(
                            records, f"commit:{manifest_commit}", immediate_skip=False, now_iso=fail_now
                        )
                        prev_state["failure_records"] = records
                        if sha_cnt >= 2 or commit_cnt >= 2:
                            _append_failed_commit_and_sha(prev_state, manifest_commit, manifest_sha)
                    prev_state["good_releases"] = list(verified_good)
                    prev_state["releases"] = [r for r in prev_state.get("releases", []) if r != final_dir.name]
                    try:
                        _save_state(state_path, prev_state)
                    except Exception as rb_state_exc:
                        rollback_notes.append(f"rollback state restore failed: {rb_state_exc}")

                    if not skip_restart and prev_link_target is not None:
                        try:
                            _run_restart_command(effective_restart_cmd)
                            prev_commit = str(prev_state.get("build_commit") or "")
                            if prev_commit:
                                _poll_local_health(serve_port, prev_commit, timeout=health_timeout)
                        except Exception as rb_exc:
                            rollback_notes.append(f"rollback restart also failed: {rb_exc}")

                    rollback_note = f"; {'; '.join(rollback_notes)}" if rollback_notes else ""
                    try:
                        _write_status(
                            root_path,
                            last_deploy_result="failed",
                            detail=f"rolled back {final_dir.name}: {live_exc}{rollback_note}",
                            build_commit=str(prev_state.get("build_commit") or ""),
                            bundle_sha256=str(prev_state.get("bundle_sha256") or ""),
                            deployed_at=prev_state.get("deployed_at"),
                            consecutive_mismatches=int(prev_state.get("consecutive_mismatches", 0)),
                        )
                    except Exception as rb_status_exc:
                        rollback_notes.append(f"rollback status write failed: {rb_status_exc}")
                        rollback_note = f"; {'; '.join(rollback_notes)}"
                else:
                    new_state["last_deploy_result"] = "failed"
                    try:
                        _save_state(state_path, new_state)
                    except Exception as rb_state_exc:
                        rollback_notes.append(f"failed state save error: {rb_state_exc}")
                    rollback_note = f"; {'; '.join(rollback_notes)}" if rollback_notes else ""
                    try:
                        _write_status(
                            root_path,
                            last_deploy_result="failed",
                            detail=f"failed: link not restored for {final_dir.name}: {live_exc}{rollback_note}",
                            build_commit=manifest_commit,
                            bundle_sha256=manifest_sha,
                            deployed_at=prev_state.get("deployed_at"),
                            consecutive_mismatches=int(prev_state.get("consecutive_mismatches", 0)),
                        )
                    except Exception as rb_status_exc:
                        rollback_notes.append(f"rollback status write failed: {rb_status_exc}")
                        rollback_note = f"; {'; '.join(rollback_notes)}"
                if isinstance(live_exc, (KeyboardInterrupt, SystemExit)):
                    raise live_exc
                err_msg = (
                    f"failed: link not restored: {live_exc}{rollback_note}"
                    if not link_restored
                    else f"{live_exc}{rollback_note}"
                )
                return 1, {
                    "status": "failed",
                    "rolled_back": link_restored,
                    "error": err_msg,
                }

            removed: list[str] = []
            prune_warning: str | None = None
            try:
                removed = _prune_old_releases(
                    releases_dir,
                    active_target=final_dir,
                    release_order=order,
                    keep=KEEP_RELEASES,
                    protected_targets=protected_targets,
                    good_releases=good_order,
                )
                if removed:
                    removed_set = set(removed)
                    new_state["releases"] = [name for name in order if name not in removed_set]
                    new_state["good_releases"] = [name for name in good_order if name not in removed_set]
                    _save_state(state_path, new_state)
            except Exception as prune_exc:
                prune_warning = str(prune_exc)
                print(f"deploy_site warning: release prune failed after deploy: {prune_exc}", file=sys.stderr)

            res_payload: dict[str, Any] = {
                "status": "deployed",
                "build_commit": manifest_commit,
                "bundle_sha256": manifest_sha,
                "release_dir": str(final_dir),
                "pruned": removed,
            }
            if prune_warning is not None:
                res_payload["prune_warning"] = prune_warning
            return 0, res_payload

        except BundleMismatchError as exc:
            mismatches = int(state.get("consecutive_mismatches", 0)) + 1
            state["consecutive_mismatches"] = mismatches
            state["updated_at"] = _utc_now_iso()
            _save_state(state_path, state)
            served_commit = str(state.get("build_commit") or "") or manifest_commit
            served_sha = str(state.get("bundle_sha256") or "") or manifest_sha
            if mismatches < MAX_CONSECUTIVE_MISMATCHES:
                _write_status(
                    root_path,
                    last_deploy_result="warning",
                    detail=f"mismatch {mismatches}/{MAX_CONSECUTIVE_MISMATCHES}: {exc}",
                    build_commit=served_commit,
                    bundle_sha256=served_sha,
                    deployed_at=state.get("deployed_at"),
                    consecutive_mismatches=mismatches,
                )
                return 0, {
                    "status": "warning",
                    "consecutive_mismatches": mismatches,
                    "error": str(exc),
                }
            _write_status(
                root_path,
                last_deploy_result="failed",
                detail=f"mismatch {mismatches}/{MAX_CONSECUTIVE_MISMATCHES}: {exc}",
                build_commit=served_commit,
                bundle_sha256=served_sha,
                deployed_at=state.get("deployed_at"),
                consecutive_mismatches=mismatches,
            )
            return 1, {
                "status": "failed",
                "consecutive_mismatches": mismatches,
                "error": str(exc),
            }

        except Exception as exc:
            detail_msg = str(exc)
            if (isinstance(exc, SmokeCheckError) or (bundle_stage_started and isinstance(exc, DeployError))) and manifest_sha:
                records = copy.deepcopy(state.get("failure_records", {}))
                _update_failure_record(records, f"sha:{manifest_sha}", immediate_skip=True, now_iso=_utc_now_iso())
                failed_shas = [s for s in state.get("failed_shas", []) if s != manifest_sha]
                failed_shas.append(manifest_sha)
                state["failed_shas"] = failed_shas[-50:]
                state["failure_records"] = records
                try:
                    _save_state(state_path, state)
                except Exception as save_exc:
                    detail_msg = f"{detail_msg}; failed state save error: {save_exc}"
            served_commit = str(state.get("build_commit") or "") or manifest_commit
            served_sha = str(state.get("bundle_sha256") or "") or manifest_sha
            _write_status(
                root_path,
                last_deploy_result="failed",
                detail=detail_msg,
                build_commit=served_commit,
                bundle_sha256=served_sha,
                deployed_at=state.get("deployed_at"),
                consecutive_mismatches=int(state.get("consecutive_mismatches", 0)),
            )
            return 1, {"status": "failed", "error": detail_msg}

        finally:
            if installed_sigterm and prev_sigterm_handler is not None:
                signal.signal(signal.SIGTERM, prev_sigterm_handler)
            if staging_dir is not None and staging_dir.exists():
                shutil.rmtree(staging_dir)
            if tmp_tar is not None and tmp_tar.exists():
                tmp_tar.unlink(missing_ok=True)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Deploy verified site-latest bundle into a release directory.")
    parser.add_argument("--repo", default=DEFAULT_REPO, help="GitHub repository owner/name (default: Harlan144/Agents4Bio)")
    parser.add_argument("--tag", default=DEFAULT_TAG, help="GitHub release tag (default: site-latest)")
    parser.add_argument("--root", required=True, help="Deployment root directory (holds releases/, current, status.json)")
    parser.add_argument("--source-dir", default=None, help="Local directory holding site-bundle.json and site-bundle.tar.gz")
    parser.add_argument("--timeout", type=int, default=60, help="HTTP request timeout in seconds")
    parser.add_argument(
        "--python",
        default=DEFAULT_PYTHON_BIN,
        help="Python executable used to create release venvs (default: /usr/bin/python3 if present)",
    )
    parser.add_argument("--smoke-port", type=int, default=DEFAULT_SMOKE_PORT, help="Smoke-check port (default: 8091)")
    parser.add_argument("--serve-port", type=int, default=DEFAULT_SERVE_PORT, help="Live server port (default: 8090)")
    parser.add_argument("--health-timeout", type=int, default=DEFAULT_HEALTH_TIMEOUT, help="Live /health timeout in seconds (default: 30)")
    parser.add_argument(
        "--fts-timeout",
        type=int,
        default=DEFAULT_FTS_TIMEOUT,
        help=f"FTS5 index build timeout in seconds (default: {DEFAULT_FTS_TIMEOUT})",
    )
    parser.add_argument("--restart-cmd", default=None, help="Optional shell-quoted restart command replacing systemctl --user restart")
    parser.add_argument("--skip-restart", action="store_true", help="Skip restarting the live server and polling --serve-port")
    parser.add_argument(
        "--pinned-lock",
        default=str(DEFAULT_PINNED_LOCK),
        help="Host-pinned third-party requirements lockfile (default: <script_dir>/server-lock.txt)",
    )
    args = parser.parse_args(argv)

    restart_cmd = shlex.split(args.restart_cmd) if args.restart_cmd else None
    try:
        rc, result = deploy_site(
            args.root,
            repo=args.repo,
            tag=args.tag,
            source_dir=args.source_dir,
            timeout=args.timeout,
            python_bin=args.python,
            smoke_port=args.smoke_port,
            serve_port=args.serve_port,
            health_timeout=args.health_timeout,
            fts_timeout=args.fts_timeout,
            restart_cmd=restart_cmd,
            skip_restart=args.skip_restart,
            pinned_lock=args.pinned_lock,
        )
    except Exception as exc:
        print(f"deploy_site error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(result, indent=2, sort_keys=True))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
