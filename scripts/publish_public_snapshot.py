#!/usr/bin/env python3
"""Checksum-verified publisher for Agents for Biology public snapshots.

Supports Hugging Face Hub, Zenodo (production and sandbox), and S3-compatible
object stores (including Cloudflare R2). Uses only the Python standard library
for local verification, dry-run planning, and Zenodo/remote-manifest HTTP calls;
``huggingface_hub`` and ``boto3`` are imported lazily only when uploading to
those targets directly.
"""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Callable, Iterator
import urllib.error
import urllib.parse
import urllib.request

USER_AGENT = "Python-urllib/3"
MANIFEST_FILENAME = "snapshot_manifest.json"
CHECKSUMS_FILENAME = "SHA256SUMS"
REQUIRED_DOCS = ("LICENSE-DATA.md", "README.md")
SPECIAL_UNLISTED = frozenset({MANIFEST_FILENAME, CHECKSUMS_FILENAME})

HF_DEFAULT_ENDPOINT = "https://huggingface.co"
HF_ALLOWED_HOSTS = frozenset({"huggingface.co"})
ZENODO_PROD_ENDPOINT = "https://zenodo.org"
ZENODO_SANDBOX_ENDPOINT = "https://sandbox.zenodo.org"
ZENODO_PROD_HOSTS = frozenset({"zenodo.org"})
ZENODO_SANDBOX_HOSTS = frozenset({"sandbox.zenodo.org"})

CHUNK_BYTES = 1024 * 1024
HTTP_TIMEOUT_S = 60
S3_MAX_SINGLE_PUT_BYTES = 5 * 1024**3

_HEX_COMMIT_RE = re.compile(r"^[0-9a-f]{7,40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX32_RE = re.compile(r"^[0-9a-f]{32}$")
_SUMS_LINE_RE = re.compile(r"^([0-9a-f]{64}) [ *](.+)$")
_HF_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_HF_REV_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")
_S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class PublishError(RuntimeError):
    """Raised when snapshot verification, configuration, or publishing fails."""


@dataclass(frozen=True)
class VerifiedFile:
    path: str
    abs_path: Path
    size_bytes: int
    sha256: str
    md5: str


@dataclass(frozen=True)
class VerifiedSnapshot:
    snapshot_dir: Path
    schema_version: int
    build_commit: str
    built_at: str | None
    counts: dict[str, Any] | None
    files: tuple[VerifiedFile, ...]
    manifest_file: VerifiedFile
    checksums_file: VerifiedFile
    total_bytes: int

    @property
    def commit_short(self) -> str:
        return self.build_commit[:12]

    @property
    def manifest_sha256(self) -> str:
        return self.manifest_file.sha256

    def all_upload_files(self) -> tuple[VerifiedFile, ...]:
        """Return verified data/doc files followed by SHA256SUMS and manifest last."""
        return (*self.files, self.checksums_file, self.manifest_file)


def _validate_rel_path(raw: str, label: str) -> str:
    if not isinstance(raw, str) or not raw:
        raise PublishError(f"invalid empty path in {label}")
    if "\x00" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise PublishError(f"control character in path {raw!r} ({label})")
    if "\\" in raw:
        raise PublishError(f"backslash not allowed in path {raw!r} ({label})")
    if raw.startswith("/") or _WIN_DRIVE_RE.match(raw):
        raise PublishError(f"absolute path not allowed: {raw!r} ({label})")
    parts = raw.split("/")
    if any(seg in ("", ".", "..") for seg in parts):
        raise PublishError(f"unsafe path segment in {raw!r} ({label})")
    return raw


def _hash_regular_file(path: Path) -> tuple[int, str, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PublishError(f"refusing or unable to open {path}: {exc}") from exc

    sha = hashlib.sha256()
    md5 = hashlib.md5()
    size = 0
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PublishError(f"not a regular file: {path}")
        while True:
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            sha.update(chunk)
            md5.update(chunk)
    return size, sha.hexdigest(), md5.hexdigest()


def _parse_checksums(path: Path) -> dict[str, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PublishError(f"unable to open {CHECKSUMS_FILENAME}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PublishError(f"{CHECKSUMS_FILENAME} is not a regular file")
        raw = handle.read()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PublishError(f"{CHECKSUMS_FILENAME} is not valid UTF-8: {exc}") from exc

    entries: dict[str, str] = {}
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line:
            continue
        match = _SUMS_LINE_RE.match(line)
        if not match:
            raise PublishError(f"malformed line {lineno} in {CHECKSUMS_FILENAME}: {line!r}")
        digest, raw_rel = match.groups()
        rel = _validate_rel_path(raw_rel, f"{CHECKSUMS_FILENAME}:{lineno}")
        if rel in SPECIAL_UNLISTED:
            raise PublishError(
                f"{CHECKSUMS_FILENAME} must not list {rel!r} (line {lineno})"
            )
        if rel in entries:
            raise PublishError(f"duplicate path {rel!r} in {CHECKSUMS_FILENAME}")
        entries[rel] = digest
    if not entries:
        raise PublishError(f"{CHECKSUMS_FILENAME} contains no entries")
    return entries


def _parse_manifest(path: Path) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise PublishError(f"unable to open {MANIFEST_FILENAME}: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PublishError(f"{MANIFEST_FILENAME} is not a regular file")
        raw = handle.read()
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PublishError(f"invalid JSON in {MANIFEST_FILENAME}: {exc}") from exc
    if not isinstance(data, dict):
        raise PublishError(f"{MANIFEST_FILENAME} must contain a JSON object")
    return data


def _scan_snapshot_tree(snapshot_dir: Path) -> set[str]:
    """Walk snapshot_dir rejecting any symlink or non-regular file."""
    discovered: set[str] = set()
    stack: list[Path] = [snapshot_dir]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    entry_path = Path(entry.path)
                    try:
                        st = os.lstat(entry_path)
                    except OSError as exc:
                        raise PublishError(f"unable to stat {entry_path}: {exc}") from exc
                    if stat.S_ISLNK(st.st_mode):
                        rel = entry_path.relative_to(snapshot_dir).as_posix()
                        raise PublishError(f"symlink not allowed inside snapshot: {rel}")
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry_path)
                    elif stat.S_ISREG(st.st_mode):
                        rel = entry_path.relative_to(snapshot_dir).as_posix()
                        discovered.add(_validate_rel_path(rel, "snapshot filesystem"))
                    else:
                        rel = entry_path.relative_to(snapshot_dir).as_posix()
                        raise PublishError(f"non-regular file not allowed inside snapshot: {rel}")
        except OSError as exc:
            raise PublishError(f"unable to scan directory {current}: {exc}") from exc
    return discovered


class _HashingFileObj(io.BufferedIOBase):
    """Read-only BufferedIOBase wrapper enforcing exact byte count and SHA-256."""

    def __init__(
        self,
        handle: Any,
        *,
        expected_size: int,
        expected_sha256: str,
        label: str,
    ) -> None:
        super().__init__()
        self._handle = handle
        self._expected_size = expected_size
        self._expected_sha256 = expected_sha256
        self._label = label
        self._hasher = hashlib.sha256()
        self._bytes_read = 0
        self._from_start = True
        self._verified = False

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def writable(self) -> bool:
        return False

    def tell(self) -> int:
        return self._handle.tell()

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        pos = self._handle.seek(offset, whence)
        if pos == 0:
            self._hasher = hashlib.sha256()
            self._bytes_read = 0
            self._from_start = True
            self._verified = False
        else:
            self._from_start = False
        return pos

    def read(self, size: int | None = -1) -> bytes:
        chunk = self._handle.read(-1 if size is None else size)
        if chunk:
            if self._from_start:
                self._bytes_read += len(chunk)
                self._hasher.update(chunk)
                if self._bytes_read >= self._expected_size and not self._verified:
                    self._verify_digest()
        elif self._from_start and not self._verified:
            self._verify_digest()
        return chunk

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)

    def readinto(self, b: Any) -> int:
        mv = memoryview(b).cast("B")
        data = self.read(len(mv))
        n = len(data)
        mv[:n] = data
        return n

    def _verify_digest(self) -> None:
        if self._bytes_read != self._expected_size:
            raise PublishError(
                f"file size changed during upload for {self._label}: "
                f"expected {self._expected_size}, got {self._bytes_read}"
            )
        digest = self._hasher.hexdigest()
        if not hmac.compare_digest(digest, self._expected_sha256):
            raise PublishError(
                f"file content changed during upload for {self._label}: "
                f"expected sha256 {self._expected_sha256}, got {digest}"
            )
        self._verified = True

    def close(self) -> None:
        if not self._handle.closed:
            self._handle.close()

    @property
    def closed(self) -> bool:
        return self._handle.closed


def _open_verified_file(vf: VerifiedFile) -> _HashingFileObj:
    """Open regular file with O_NOFOLLOW, verify full SHA-256/size, and rewind."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(vf.abs_path, flags)
    except OSError as exc:
        raise PublishError(f"refusing or unable to open {vf.path}: {exc}") from exc
    handle = os.fdopen(fd, "rb")
    try:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise PublishError(f"not a regular file: {vf.path}")
        sha = hashlib.sha256()
        size = 0
        while True:
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            sha.update(chunk)
        if size != vf.size_bytes:
            raise PublishError(
                f"file size changed since verification for {vf.path}: "
                f"expected {vf.size_bytes}, got {size}"
            )
        digest = sha.hexdigest()
        if not hmac.compare_digest(digest, vf.sha256):
            raise PublishError(
                f"file content changed since verification for {vf.path}: "
                f"expected sha256 {vf.sha256}, got {digest}"
            )
        handle.seek(0)
        return _HashingFileObj(
            handle,
            expected_size=vf.size_bytes,
            expected_sha256=vf.sha256,
            label=vf.path,
        )
    except BaseException:
        handle.close()
        raise


@contextmanager
def _acquire_snapshot_lock(lock_path: Path | None, snapshot_dir: Path) -> Iterator[Path | None]:
    """Acquire a shared flock on an explicit lock file or existing sibling .snapshot.lock."""
    resolved_lock: Path | None
    if lock_path is not None:
        resolved_lock = lock_path
        flags = os.O_RDONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    else:
        candidate = snapshot_dir.parent / ".snapshot.lock"
        if not (candidate.exists() or os.path.islink(candidate)):
            yield None
            return
        resolved_lock = candidate
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)

    try:
        fd = os.open(resolved_lock, flags, 0o600)
    except OSError as exc:
        raise PublishError(f"unable to open snapshot lock file {resolved_lock}: {exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PublishError(f"snapshot lock path is not a regular file: {resolved_lock}")
        fcntl.flock(fd, fcntl.LOCK_SH)
    except OSError as exc:
        os.close(fd)
        raise PublishError(f"unable to acquire shared lock on {resolved_lock}: {exc}") from exc
    except BaseException:
        os.close(fd)
        raise
    try:
        yield resolved_lock
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def resolve_snapshot_root(snapshot_dir: Path, *, resolve_root_symlink: bool = False) -> Path:
    """Optionally resolve a symlinked snapshot root (e.g. current) once to a concrete directory."""
    if not resolve_root_symlink:
        return snapshot_dir
    try:
        return Path(os.path.realpath(snapshot_dir, strict=True))
    except OSError as exc:
        raise PublishError(f"unable to resolve snapshot directory {snapshot_dir}: {exc}") from exc


def verify_snapshot(
    snapshot_dir: Path,
    *,
    resolve_root_symlink: bool = False,
) -> VerifiedSnapshot:
    """Strictly verify local snapshot integrity before any dry-run plan or upload."""
    snapshot_dir = resolve_snapshot_root(snapshot_dir, resolve_root_symlink=resolve_root_symlink)
    if os.path.islink(snapshot_dir):
        raise PublishError(f"snapshot directory must not be a symlink: {snapshot_dir}")
    if not snapshot_dir.exists():
        raise PublishError(f"snapshot directory does not exist: {snapshot_dir}")
    try:
        root_st = os.lstat(snapshot_dir)
    except OSError as exc:
        raise PublishError(f"unable to stat snapshot directory {snapshot_dir}: {exc}") from exc
    if not stat.S_ISDIR(root_st.st_mode):
        raise PublishError(f"snapshot path is not a directory: {snapshot_dir}")

    discovered = _scan_snapshot_tree(snapshot_dir)

    for required in (MANIFEST_FILENAME, CHECKSUMS_FILENAME, *REQUIRED_DOCS):
        if required not in discovered:
            raise PublishError(f"missing required snapshot file: {required}")

    manifest_path = snapshot_dir / MANIFEST_FILENAME
    sums_path = snapshot_dir / CHECKSUMS_FILENAME
    manifest = _parse_manifest(manifest_path)
    sums_map = _parse_checksums(sums_path)

    schema_version = manifest.get("schema_version")
    if type(schema_version) is not int or schema_version != 1:
        raise PublishError(
            f"{MANIFEST_FILENAME} schema_version must be integer 1, got {schema_version!r}"
        )

    build_commit = manifest.get("build_commit")
    if not isinstance(build_commit, str) or not _HEX_COMMIT_RE.fullmatch(build_commit):
        raise PublishError(
            f"{MANIFEST_FILENAME} build_commit must be a 7-40 char lowercase hex SHA, got {build_commit!r}"
        )

    built_at = manifest.get("built_at")
    if built_at is not None and (not isinstance(built_at, str) or not built_at.strip()):
        raise PublishError(f"{MANIFEST_FILENAME} built_at must be a non-empty string")

    counts = manifest.get("counts")
    if counts is not None and not isinstance(counts, dict):
        raise PublishError(f"{MANIFEST_FILENAME} counts must be a JSON object")

    raw_files = manifest.get("files")
    if not isinstance(raw_files, list) or not raw_files:
        raise PublishError(f"{MANIFEST_FILENAME} files must be a non-empty list")

    manifest_map: dict[str, tuple[int, str]] = {}
    for idx, item in enumerate(raw_files):
        if not isinstance(item, dict):
            raise PublishError(f"{MANIFEST_FILENAME} files[{idx}] must be an object")
        rel = _validate_rel_path(item.get("path"), f"{MANIFEST_FILENAME}:files[{idx}]")
        if rel in SPECIAL_UNLISTED:
            raise PublishError(f"{MANIFEST_FILENAME} must not list {rel!r}")
        if rel in manifest_map:
            raise PublishError(f"duplicate path {rel!r} in {MANIFEST_FILENAME}")
        size_bytes = item.get("size_bytes")
        if type(size_bytes) is not int or size_bytes < 0:
            raise PublishError(
                f"{MANIFEST_FILENAME} files[{idx}] ({rel}) has invalid size_bytes: {size_bytes!r}"
            )
        digest = item.get("sha256")
        if not isinstance(digest, str) or not _HEX64_RE.fullmatch(digest):
            raise PublishError(
                f"{MANIFEST_FILENAME} files[{idx}] ({rel}) has invalid sha256: {digest!r}"
            )
        manifest_map[rel] = (size_bytes, digest)

    manifest_paths = set(manifest_map)
    sums_paths = set(sums_map)
    if manifest_paths != sums_paths:
        only_manifest = sorted(manifest_paths - sums_paths)
        only_sums = sorted(sums_paths - manifest_paths)
        raise PublishError(
            f"{MANIFEST_FILENAME} and {CHECKSUMS_FILENAME} disagree on file set "
            f"(only_in_manifest={only_manifest}, only_in_checksums={only_sums})"
        )

    actual_data_paths = discovered - SPECIAL_UNLISTED
    if actual_data_paths != manifest_paths:
        missing = sorted(manifest_paths - actual_data_paths)
        extra = sorted(actual_data_paths - manifest_paths)
        raise PublishError(
            f"snapshot directory contents do not match {MANIFEST_FILENAME} "
            f"(missing={missing}, extra={extra})"
        )

    for doc in REQUIRED_DOCS:
        if doc not in manifest_map:
            raise PublishError(f"required file {doc!r} must be listed in {MANIFEST_FILENAME}")

    verified_files: list[VerifiedFile] = []
    total_bytes = 0
    for rel in sorted(manifest_map):
        expected_size, expected_sha = manifest_map[rel]
        sums_sha = sums_map[rel]
        if not hmac.compare_digest(expected_sha, sums_sha):
            raise PublishError(
                f"checksum mismatch between {MANIFEST_FILENAME} and {CHECKSUMS_FILENAME} for {rel}"
            )
        file_path = snapshot_dir / rel
        actual_size, actual_sha, actual_md5 = _hash_regular_file(file_path)
        if actual_size != expected_size:
            raise PublishError(
                f"size mismatch for {rel}: expected {expected_size} bytes, got {actual_size}"
            )
        if not hmac.compare_digest(actual_sha, expected_sha):
            raise PublishError(
                f"sha256 mismatch for {rel}: expected {expected_sha}, got {actual_sha}"
            )
        verified_files.append(
            VerifiedFile(
                path=rel,
                abs_path=file_path,
                size_bytes=actual_size,
                sha256=actual_sha,
                md5=actual_md5,
            )
        )
        total_bytes += actual_size

    sums_size, sums_sha, sums_md5 = _hash_regular_file(sums_path)
    manifest_size, manifest_sha, manifest_md5 = _hash_regular_file(manifest_path)
    total_bytes += sums_size + manifest_size

    return VerifiedSnapshot(
        snapshot_dir=snapshot_dir,
        schema_version=schema_version,
        build_commit=build_commit,
        built_at=built_at,
        counts=counts,
        files=tuple(verified_files),
        manifest_file=VerifiedFile(
            path=MANIFEST_FILENAME,
            abs_path=manifest_path,
            size_bytes=manifest_size,
            sha256=manifest_sha,
            md5=manifest_md5,
        ),
        checksums_file=VerifiedFile(
            path=CHECKSUMS_FILENAME,
            abs_path=sums_path,
            size_bytes=sums_size,
            sha256=sums_sha,
            md5=sums_md5,
        ),
        total_bytes=total_bytes,
    )


def validate_https_url(
    url: str,
    *,
    label: str,
    allowed_hosts: frozenset[str] | None = None,
    forbid_query_fragment: bool = True,
) -> urllib.parse.SplitResult:
    """Validate an HTTPS URL with no embedded credentials and optional host allowlist."""
    if not isinstance(url, str) or not url.strip():
        raise PublishError(f"{label} must be a non-empty HTTPS URL")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise PublishError(f"{label} contains whitespace or control characters: {url!r}")
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme.lower() != "https":
        raise PublishError(f"{label} must use https:// scheme, got {url!r}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise PublishError(f"{label} must not contain embedded credentials: {url!r}")
    host = parsed.hostname
    if not host:
        raise PublishError(f"{label} is missing hostname: {url!r}")
    if forbid_query_fragment and (parsed.query or parsed.fragment):
        raise PublishError(f"{label} must not contain query or fragment components: {url!r}")
    host_l = host.lower()
    if allowed_hosts is not None and host_l not in allowed_hosts:
        raise PublishError(
            f"{label} host {host_l!r} is not in allowlist {sorted(allowed_hosts)}"
        )
    return parsed


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise PublishError(f"missing required environment variable {name}")
    return value


def _validate_hf_repo(repo: str | None) -> str:
    if not repo or not _HF_REPO_RE.fullmatch(repo):
        raise PublishError(f"--hf-repo must have format '<org>/<name>', got {repo!r}")
    org, name = repo.split("/", 1)
    if ".." in (org, name):
        raise PublishError(f"invalid --hf-repo segment: {repo!r}")
    return repo


def _validate_hf_revision(revision: str) -> str:
    if not revision or not _HF_REV_RE.fullmatch(revision):
        raise PublishError(f"invalid --hf-revision: {revision!r}")
    if any(seg in ("", ".", "..") for seg in revision.split("/")):
        raise PublishError(f"invalid --hf-revision segment: {revision!r}")
    return revision


def _validate_s3_bucket(bucket: str | None) -> str:
    if not bucket or not _S3_BUCKET_RE.fullmatch(bucket) or ".." in bucket:
        raise PublishError(f"invalid --s3-bucket name: {bucket!r}")
    return bucket


def _validate_s3_prefix(prefix: str) -> str:
    cleaned = prefix.strip("/")
    if not cleaned:
        return ""
    return _validate_rel_path(cleaned, "--s3-prefix")


def _validate_digits_id(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    if not _DIGITS_RE.fullmatch(value):
        raise PublishError(f"{label} must contain only digits, got {value!r}")
    return value


def _join_key(*parts: str) -> str:
    return "/".join(p for p in parts if p)


def _zenodo_remote_name(rel_path: str) -> str:
    return rel_path.replace("/", "__")


def _build_zenodo_name_map(snapshot: VerifiedSnapshot) -> list[tuple[VerifiedFile, str]]:
    seen: dict[str, str] = {}
    items: list[tuple[VerifiedFile, str]] = []
    for vf in snapshot.all_upload_files():
        remote_name = _zenodo_remote_name(vf.path)
        prev = seen.get(remote_name)
        if prev is not None and prev != vf.path:
            raise PublishError(
                f"Zenodo flat filename collision between {prev!r} and {vf.path!r} -> {remote_name!r}"
            )
        seen[remote_name] = vf.path
        items.append((vf, remote_name))
    return items


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Require HTTPS on redirects and strip Authorization across host changes."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        new_parsed = validate_https_url(
            resolved,
            label="redirect URL",
            forbid_query_fragment=False,
        )
        old_parsed = urllib.parse.urlsplit(req.full_url)
        new_req = super().redirect_request(req, fp, code, msg, headers, resolved)
        if new_req is None:
            return None
        old_host = (old_parsed.hostname or "").lower()
        new_host = (new_parsed.hostname or "").lower()
        if old_host != new_host:
            for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_dict):
                    if key.lower() == "authorization":
                        del hdr_dict[key]
        return new_req


def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_SafeRedirectHandler())


def _default_hf_manifest_fetcher(
    endpoint: str,
    repo: str,
    revision: str,
    token: str,
) -> bytes | None:
    quoted_rev = urllib.parse.quote(revision, safe="")
    url = f"{endpoint.rstrip('/')}/datasets/{repo}/resolve/{quoted_rev}/{MANIFEST_FILENAME}"
    validate_https_url(url, label="Hugging Face manifest URL", allowed_hosts=HF_ALLOWED_HOSTS)
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    opener = _build_opener()
    try:
        with opener.open(req, timeout=HTTP_TIMEOUT_S) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        body = exc.read().decode("utf-8", errors="replace")[:300]
        raise PublishError(
            f"failed to fetch remote Hugging Face manifest (HTTP {exc.code}): {body}"
        ) from exc
    except urllib.error.URLError as exc:
        raise PublishError(f"failed to reach Hugging Face manifest URL: {exc.reason}") from exc


def _default_hf_uploader(
    *,
    endpoint: str,
    repo: str,
    revision: str,
    snapshot: VerifiedSnapshot,
    token: str,
    commit_message: str,
) -> dict[str, Any]:
    try:
        from huggingface_hub import CommitOperationAdd, HfApi  # type: ignore[import-not-found]
    except ImportError as exc:
        raise PublishError(
            "huggingface_hub is required for live --target huggingface uploads"
        ) from exc

    streams: list[_HashingFileObj] = []
    operations: list[Any] = []
    try:
        for vf in snapshot.all_upload_files():
            stream = _open_verified_file(vf)
            streams.append(stream)
            operations.append(CommitOperationAdd(path_in_repo=vf.path, path_or_fileobj=stream))
        api = HfApi(endpoint=endpoint.rstrip("/"), token=token)
        result = api.create_commit(
            repo_id=repo,
            repo_type="dataset",
            operations=operations,
            revision=revision,
            commit_message=commit_message,
        )
    finally:
        for stream in streams:
            stream.close()
    return {
        "repo_id": repo,
        "revision": revision,
        "files_committed": [vf.path for vf in snapshot.all_upload_files()],
        "commit_info": str(result),
    }


def _check_zenodo_checksum(
    *,
    remote_name: str,
    local_file: VerifiedFile,
    response: dict[str, Any],
) -> None:
    raw_checksum = response.get("checksum")
    if not isinstance(raw_checksum, str) or not raw_checksum:
        raise PublishError(f"Zenodo upload for {remote_name} returned no checksum")
    cleaned = raw_checksum.strip().lower()
    if cleaned.startswith("md5:"):
        remote_md5 = cleaned[4:]
    else:
        remote_md5 = cleaned
    if not _HEX32_RE.fullmatch(remote_md5):
        raise PublishError(
            f"Zenodo upload for {remote_name} returned invalid MD5 checksum: {raw_checksum!r}"
        )
    if not hmac.compare_digest(remote_md5, local_file.md5):
        raise PublishError(
            f"Zenodo MD5 mismatch for {remote_name}: expected {local_file.md5}, got {remote_md5}"
        )
    remote_size = response.get("size")
    if remote_size is not None and remote_size != local_file.size_bytes:
        raise PublishError(
            f"Zenodo size mismatch for {remote_name}: expected {local_file.size_bytes}, got {remote_size}"
        )


class ZenodoClient:
    """Minimal stdlib REST client for Zenodo depositions."""

    def __init__(self, base_url: str, token: str, *, allowed_hosts: frozenset[str]) -> None:
        validate_https_url(base_url, label="Zenodo endpoint", allowed_hosts=allowed_hosts)
        if not token:
            raise PublishError("missing Zenodo API token")
        self.base_url = base_url.rstrip("/")
        self.allowed_hosts = allowed_hosts
        self._token = token
        self._opener = _build_opener()

    def _json_request(
        self,
        method: str,
        path_or_url: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = (
            path_or_url
            if path_or_url.startswith("https://")
            else f"{self.base_url}{path_or_url}"
        )
        validate_https_url(
            url,
            label="Zenodo API URL",
            allowed_hosts=self.allowed_hosts,
            forbid_query_fragment=False,
        )
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=HTTP_TIMEOUT_S) as resp:
                raw = resp.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")[:400]
            raise PublishError(f"Zenodo {method} {url} failed with HTTP {exc.code}: {err}") from exc
        except urllib.error.URLError as exc:
            raise PublishError(f"Zenodo {method} {url} failed: {exc.reason}") from exc
        if not isinstance(parsed, dict):
            raise PublishError(f"Zenodo {method} {url} returned non-object JSON")
        return parsed

    def get_deposition(self, deposition_id: str) -> dict[str, Any]:
        return self._json_request("GET", f"/api/deposit/depositions/{deposition_id}")

    def create_deposition(self, metadata: dict[str, Any]) -> dict[str, Any]:
        return self._json_request("POST", "/api/deposit/depositions", {"metadata": metadata})

    def create_new_version(self, concept_id: str) -> dict[str, Any]:
        resp = self._json_request("POST", f"/api/deposit/depositions/{concept_id}/actions/newversion")
        latest_draft = (resp.get("links") or {}).get("latest_draft")
        if not isinstance(latest_draft, str) or not latest_draft:
            raise PublishError("Zenodo newversion response missing links.latest_draft")
        return self._json_request("GET", latest_draft)

    def upload_file(self, bucket_url: str, remote_name: str, local_file: VerifiedFile) -> dict[str, Any]:
        validate_https_url(
            bucket_url,
            label="Zenodo bucket URL",
            allowed_hosts=self.allowed_hosts,
            forbid_query_fragment=False,
        )
        encoded_name = urllib.parse.quote(remote_name, safe=".-_")
        url = f"{bucket_url.rstrip('/')}/{encoded_name}"
        with _open_verified_file(local_file) as handle:
            headers = {
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/octet-stream",
                "Content-Length": str(local_file.size_bytes),
                "User-Agent": USER_AGENT,
            }
            req = urllib.request.Request(url, data=handle, headers=headers, method="PUT")
            try:
                with self._opener.open(req, timeout=HTTP_TIMEOUT_S) as resp:
                    raw = resp.read()
                    parsed = json.loads(raw.decode("utf-8")) if raw else {}
            except urllib.error.HTTPError as exc:
                err = exc.read().decode("utf-8", errors="replace")[:400]
                raise PublishError(
                    f"Zenodo upload {remote_name} failed with HTTP {exc.code}: {err}"
                ) from exc
            except urllib.error.URLError as exc:
                raise PublishError(f"Zenodo upload {remote_name} failed: {exc.reason}") from exc
        if not isinstance(parsed, dict):
            raise PublishError(f"Zenodo upload {remote_name} returned non-object JSON")
        return parsed

    def publish_deposition(self, deposition_id: str) -> dict[str, Any]:
        return self._json_request("POST", f"/api/deposit/depositions/{deposition_id}/actions/publish")


class _BotoS3Uploader:
    """Lazy boto3 wrapper for S3-compatible object stores and Cloudflare R2."""

    def __init__(self, endpoint_url: str, region_name: str) -> None:
        try:
            import boto3  # type: ignore[import-not-found]
        except ImportError as exc:
            raise PublishError("boto3 is required for live --target s3 uploads") from exc
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region_name,
        )

    def upload_object(self, bucket: str, key: str, local_file: VerifiedFile) -> dict[str, Any]:
        if local_file.size_bytes > S3_MAX_SINGLE_PUT_BYTES:
            raise PublishError(
                f"S3 single-part SHA-256 upload limit ({S3_MAX_SINGLE_PUT_BYTES} bytes) exceeded "
                f"for {local_file.path} ({local_file.size_bytes} bytes)"
            )
        expected_b64 = base64.b64encode(bytes.fromhex(local_file.sha256)).decode("ascii")
        # Single-part PutObject keeps ChecksumSHA256 un-suffixed (s3transfer >8 MiB multipart
        # requests FULL_OBJECT SHA256, which S3 rejects or returns as a composite checksum).
        with _open_verified_file(local_file) as stream:
            self._client.put_object(
                Bucket=bucket,
                Key=key,
                Body=stream,
                ContentLength=local_file.size_bytes,
                ChecksumAlgorithm="SHA256",
                ChecksumSHA256=expected_b64,
            )
        head = self._client.head_object(Bucket=bucket, Key=key, ChecksumMode="ENABLED")
        remote_b64 = head.get("ChecksumSHA256")
        if not isinstance(remote_b64, str) or not remote_b64:
            raise PublishError(
                f"S3 head_object returned no ChecksumSHA256 for s3://{bucket}/{key}"
            )
        if not hmac.compare_digest(remote_b64, expected_b64):
            raise PublishError(
                f"S3 ChecksumSHA256 mismatch for s3://{bucket}/{key}: "
                f"expected {expected_b64}, got {remote_b64}"
            )
        return {
            "bucket": bucket,
            "key": key,
            "size_bytes": head.get("ContentLength"),
            "sha256_b64": remote_b64,
        }


def _resolve_zenodo_endpoint(sandbox: bool, override: str | None) -> tuple[str, frozenset[str]]:
    allowed = ZENODO_SANDBOX_HOSTS if sandbox else ZENODO_PROD_HOSTS
    default = ZENODO_SANDBOX_ENDPOINT if sandbox else ZENODO_PROD_ENDPOINT
    endpoint = (override or default).rstrip("/")
    validate_https_url(endpoint, label="Zenodo endpoint", allowed_hosts=allowed)
    return endpoint, allowed


def _build_plan(
    snapshot: VerifiedSnapshot,
    *,
    target: str,
    hf_repo: str | None = None,
    hf_endpoint: str = HF_DEFAULT_ENDPOINT,
    hf_revision: str = "main",
    zenodo_sandbox: bool = False,
    zenodo_base_url: str | None = None,
    zenodo_deposition_id: str | None = None,
    zenodo_concept_id: str | None = None,
    zenodo_publish: bool = False,
    s3_bucket: str | None = None,
    s3_prefix: str = "",
    s3_endpoint: str | None = None,
    s3_region: str = "auto",
) -> dict[str, Any]:
    plan: dict[str, Any] = {
        "target": target,
        "dry_run": True,
        "schema_version": snapshot.schema_version,
        "build_commit": snapshot.build_commit,
        "manifest_sha256": snapshot.manifest_sha256,
        "total_bytes": snapshot.total_bytes,
        "file_count": len(snapshot.files) + 2,
    }

    if target == "huggingface":
        repo = _validate_hf_repo(hf_repo)
        revision = _validate_hf_revision(hf_revision)
        endpoint = hf_endpoint.rstrip("/")
        validate_https_url(endpoint, label="Hugging Face endpoint", allowed_hosts=HF_ALLOWED_HOSTS)
        plan.update(
            {
                "endpoint": endpoint,
                "repo": repo,
                "revision": revision,
                "uploads": [
                    {
                        "local_path": vf.path,
                        "target_path": vf.path,
                        "size_bytes": vf.size_bytes,
                        "sha256": vf.sha256,
                        "role": "manifest_pointer" if vf.path in SPECIAL_UNLISTED else "payload",
                    }
                    for vf in snapshot.all_upload_files()
                ],
            }
        )
    elif target == "zenodo":
        if zenodo_deposition_id and zenodo_concept_id:
            raise PublishError("cannot specify both --zenodo-deposition-id and --zenodo-concept-id")
        dep_id = _validate_digits_id(zenodo_deposition_id, "--zenodo-deposition-id")
        concept_id = _validate_digits_id(zenodo_concept_id, "--zenodo-concept-id")
        endpoint, _ = _resolve_zenodo_endpoint(zenodo_sandbox, zenodo_base_url)
        name_map = _build_zenodo_name_map(snapshot)
        plan.update(
            {
                "endpoint": endpoint,
                "sandbox": zenodo_sandbox,
                "deposition_id": dep_id,
                "concept_id": concept_id,
                "publish": zenodo_publish,
                "uploads": [
                    {
                        "local_path": vf.path,
                        "target_path": remote_name,
                        "size_bytes": vf.size_bytes,
                        "sha256": vf.sha256,
                        "md5": vf.md5,
                        "role": "manifest_pointer" if vf.path in SPECIAL_UNLISTED else "payload",
                    }
                    for vf, remote_name in name_map
                ],
            }
        )
    elif target == "s3":
        bucket = _validate_s3_bucket(s3_bucket)
        prefix = _validate_s3_prefix(s3_prefix)
        if not s3_endpoint:
            raise PublishError("--s3-endpoint is required for --target s3")
        endpoint = s3_endpoint.rstrip("/")
        validate_https_url(endpoint, label="--s3-endpoint")
        version_prefix = _join_key(prefix, snapshot.commit_short)
        latest_prefix = _join_key(prefix, "latest")
        uploads = [
            {
                "local_path": vf.path,
                "target_path": _join_key(version_prefix, vf.path),
                "size_bytes": vf.size_bytes,
                "sha256": vf.sha256,
                "role": "versioned",
            }
            for vf in snapshot.all_upload_files()
        ]
        # Pointer flip objects written strictly last for atomic latest updates.
        for vf in (snapshot.checksums_file, snapshot.manifest_file):
            uploads.append(
                {
                    "local_path": vf.path,
                    "target_path": _join_key(latest_prefix, vf.path),
                    "size_bytes": vf.size_bytes,
                    "sha256": vf.sha256,
                    "role": "manifest_pointer",
                }
            )
        plan.update(
            {
                "endpoint": endpoint,
                "bucket": bucket,
                "prefix": prefix,
                "region": s3_region,
                "version_prefix": version_prefix,
                "latest_prefix": latest_prefix,
                "uploads": uploads,
            }
        )
    else:
        raise PublishError(f"unsupported target: {target!r}")

    return plan


def publish_huggingface(
    snapshot: VerifiedSnapshot,
    *,
    hf_repo: str | None,
    hf_endpoint: str = HF_DEFAULT_ENDPOINT,
    hf_revision: str = "main",
    force: bool = False,
    token: str | None = None,
    remote_manifest_fetcher: Callable[[str, str, str, str], bytes | None] | None = None,
    uploader: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    repo = _validate_hf_repo(hf_repo)
    revision = _validate_hf_revision(hf_revision)
    endpoint = hf_endpoint.rstrip("/")
    validate_https_url(endpoint, label="Hugging Face endpoint", allowed_hosts=HF_ALLOWED_HOSTS)
    resolved_token = token if token is not None else _require_env("HF_TOKEN")
    if not resolved_token:
        raise PublishError("missing required environment variable HF_TOKEN")

    fetcher = remote_manifest_fetcher or _default_hf_manifest_fetcher
    remote_raw = fetcher(endpoint, repo, revision, resolved_token)
    if remote_raw is not None and not force:
        remote_sha = hashlib.sha256(remote_raw).hexdigest()
        try:
            remote_obj = json.loads(remote_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PublishError(f"invalid remote Hugging Face {MANIFEST_FILENAME}: {exc}") from exc
        if (
            isinstance(remote_obj, dict)
            and remote_obj.get("build_commit") == snapshot.build_commit
            and hmac.compare_digest(remote_sha, snapshot.manifest_sha256)
        ):
            return {
                "target": "huggingface",
                "status": "skipped",
                "reason": "remote manifest matches build_commit and sha256",
                "repo": repo,
                "revision": revision,
                "build_commit": snapshot.build_commit,
                "manifest_sha256": snapshot.manifest_sha256,
            }

    commit_message = f"Publish verified snapshot {snapshot.commit_short}"
    upload_fn = uploader or _default_hf_uploader
    detail = upload_fn(
        endpoint=endpoint,
        repo=repo,
        revision=revision,
        snapshot=snapshot,
        token=resolved_token,
        commit_message=commit_message,
    )
    return {
        "target": "huggingface",
        "status": "published",
        "repo": repo,
        "revision": revision,
        "build_commit": snapshot.build_commit,
        "manifest_sha256": snapshot.manifest_sha256,
        "total_bytes": snapshot.total_bytes,
        "detail": detail,
    }


def publish_zenodo(
    snapshot: VerifiedSnapshot,
    *,
    sandbox: bool = False,
    base_url: str | None = None,
    deposition_id: str | None = None,
    concept_id: str | None = None,
    publish: bool = False,
    token: str | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    if deposition_id and concept_id:
        raise PublishError("cannot specify both --zenodo-deposition-id and --zenodo-concept-id")
    dep_id = _validate_digits_id(deposition_id, "--zenodo-deposition-id")
    concept = _validate_digits_id(concept_id, "--zenodo-concept-id")
    endpoint, allowed_hosts = _resolve_zenodo_endpoint(sandbox, base_url)
    name_map = _build_zenodo_name_map(snapshot)

    if client is None:
        resolved_token = token if token is not None else _require_env("ZENODO_TOKEN")
        if not resolved_token:
            raise PublishError("missing required environment variable ZENODO_TOKEN")
        client = ZenodoClient(endpoint, resolved_token, allowed_hosts=allowed_hosts)

    if dep_id is not None:
        deposition = client.get_deposition(dep_id)
        if deposition.get("submitted"):
            raise PublishError(f"Zenodo deposition {dep_id} is already published/submitted")
    elif concept is not None:
        deposition = client.create_new_version(concept)
    else:
        metadata = {
            "title": f"Agents for Biology public snapshot ({snapshot.commit_short})",
            "upload_type": "dataset",
            "description": (
                "Checksum-verified public data snapshot for Agents for Biology "
                f"(build commit {snapshot.build_commit})."
            ),
            "version": snapshot.commit_short,
        }
        deposition = client.create_deposition(metadata)

    resolved_dep_id = str(deposition.get("id", "")).strip()
    if not _DIGITS_RE.fullmatch(resolved_dep_id):
        raise PublishError(f"Zenodo deposition response missing valid numeric id: {resolved_dep_id!r}")
    bucket_url = (deposition.get("links") or {}).get("bucket")
    if not isinstance(bucket_url, str):
        raise PublishError("Zenodo deposition response missing links.bucket URL")
    validate_https_url(
        bucket_url,
        label="Zenodo bucket URL",
        allowed_hosts=allowed_hosts,
        forbid_query_fragment=False,
    )

    uploaded: list[dict[str, Any]] = []
    for vf, remote_name in name_map:
        resp = client.upload_file(bucket_url, remote_name, vf)
        _check_zenodo_checksum(remote_name=remote_name, local_file=vf, response=resp)
        uploaded.append(
            {
                "local_path": vf.path,
                "remote_name": remote_name,
                "size_bytes": vf.size_bytes,
                "md5": vf.md5,
                "sha256": vf.sha256,
            }
        )

    status = "draft"
    publish_resp: dict[str, Any] | None = None
    if publish:
        publish_resp = client.publish_deposition(resolved_dep_id)
        status = "published"

    return {
        "target": "zenodo",
        "status": status,
        "endpoint": endpoint,
        "sandbox": sandbox,
        "deposition_id": resolved_dep_id,
        "build_commit": snapshot.build_commit,
        "manifest_sha256": snapshot.manifest_sha256,
        "total_bytes": snapshot.total_bytes,
        "uploaded": uploaded,
        "doi": publish_resp.get("doi") if isinstance(publish_resp, dict) else None,
    }


def publish_s3(
    snapshot: VerifiedSnapshot,
    *,
    bucket: str | None,
    prefix: str = "",
    endpoint: str | None,
    region: str = "auto",
    uploader: Callable[[str, str, VerifiedFile], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    validated_bucket = _validate_s3_bucket(bucket)
    validated_prefix = _validate_s3_prefix(prefix)
    if not endpoint:
        raise PublishError("--s3-endpoint is required for --target s3")
    validated_endpoint = endpoint.rstrip("/")
    validate_https_url(validated_endpoint, label="--s3-endpoint")

    require_remote_sha = uploader is None
    if uploader is None:
        wrapper = _BotoS3Uploader(validated_endpoint, region)
        upload_fn: Callable[[str, str, VerifiedFile], dict[str, Any]] = wrapper.upload_object
    else:
        upload_fn = uploader

    version_prefix = _join_key(validated_prefix, snapshot.commit_short)
    latest_prefix = _join_key(validated_prefix, "latest")

    uploaded: list[dict[str, Any]] = []

    def _put_and_verify(key: str, vf: VerifiedFile, role: str) -> None:
        resp = upload_fn(validated_bucket, key, vf)
        remote_size = resp.get("size_bytes") if isinstance(resp, dict) else None
        if remote_size != vf.size_bytes:
            raise PublishError(
                f"S3 size verification failed for s3://{validated_bucket}/{key}: "
                f"expected {vf.size_bytes}, got {remote_size!r}"
            )
        expected_b64 = base64.b64encode(bytes.fromhex(vf.sha256)).decode("ascii")
        remote_b64 = resp.get("sha256_b64") if isinstance(resp, dict) else None
        remote_hex = resp.get("sha256") if isinstance(resp, dict) else None
        if remote_b64 is not None:
            if not isinstance(remote_b64, str) or not hmac.compare_digest(remote_b64, expected_b64):
                raise PublishError(
                    f"S3 ChecksumSHA256 verification failed for s3://{validated_bucket}/{key}: "
                    f"expected {expected_b64}, got {remote_b64!r}"
                )
        elif remote_hex is not None:
            if not isinstance(remote_hex, str) or not hmac.compare_digest(remote_hex, vf.sha256):
                raise PublishError(
                    f"S3 SHA-256 verification failed for s3://{validated_bucket}/{key}: "
                    f"expected {vf.sha256}, got {remote_hex!r}"
                )
        elif require_remote_sha:
            raise PublishError(
                f"S3 upload returned no SHA-256 checksum for s3://{validated_bucket}/{key}"
            )
        uploaded.append(
            {
                "key": key,
                "local_path": vf.path,
                "size_bytes": vf.size_bytes,
                "sha256": vf.sha256,
                "role": role,
            }
        )

    for vf in snapshot.all_upload_files():
        _put_and_verify(_join_key(version_prefix, vf.path), vf, "versioned")

    # Atomic pointer flip: write latest/SHA256SUMS then latest/snapshot_manifest.json strictly last.
    _put_and_verify(_join_key(latest_prefix, CHECKSUMS_FILENAME), snapshot.checksums_file, "manifest_pointer")
    _put_and_verify(_join_key(latest_prefix, MANIFEST_FILENAME), snapshot.manifest_file, "manifest_pointer")

    return {
        "target": "s3",
        "status": "published",
        "endpoint": validated_endpoint,
        "bucket": validated_bucket,
        "prefix": validated_prefix,
        "version_prefix": version_prefix,
        "latest_prefix": latest_prefix,
        "build_commit": snapshot.build_commit,
        "manifest_sha256": snapshot.manifest_sha256,
        "total_bytes": snapshot.total_bytes,
        "uploaded": uploaded,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify and publish an Agents for Biology public snapshot."
    )
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        required=True,
        help="Path to the local snapshot directory.",
    )
    parser.add_argument(
        "--target",
        choices=("huggingface", "zenodo", "s3"),
        required=True,
        help="Destination target for publishing.",
    )
    parser.add_argument(
        "--resolve-root-symlink",
        action="store_true",
        help="Resolve a symlinked --snapshot-dir once (e.g. atomic current pointer); symlinks inside remain forbidden.",
    )
    parser.add_argument(
        "--lock-file",
        type=Path,
        default=None,
        help="Path to a shared lock file to hold with flock(LOCK_SH) across verification and upload.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run full verification and print deterministic JSON plan without network calls.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Force upload even if remote manifest matches (Hugging Face).",
    )
    parser.add_argument("--hf-repo", help="Hugging Face dataset repo (<org>/<name>).")
    parser.add_argument(
        "--hf-endpoint",
        default=HF_DEFAULT_ENDPOINT,
        help="Hugging Face endpoint URL (must be https://huggingface.co).",
    )
    parser.add_argument(
        "--hf-revision",
        default="main",
        help="Hugging Face target branch/revision (default: main).",
    )
    parser.add_argument(
        "--zenodo-sandbox",
        action="store_true",
        help="Target sandbox.zenodo.org instead of zenodo.org.",
    )
    parser.add_argument(
        "--zenodo-base-url",
        default=None,
        help="Optional explicit Zenodo HTTPS base URL (must match selected host allowlist).",
    )
    parser.add_argument(
        "--zenodo-deposition-id",
        default=None,
        help="Existing draft Zenodo deposition ID to upload into.",
    )
    parser.add_argument(
        "--zenodo-concept-id",
        default=None,
        help="Zenodo concept ID to create a new version draft from.",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Call Zenodo /actions/publish after verified upload (defaults to draft).",
    )
    parser.add_argument("--s3-bucket", help="Target S3/R2 bucket name.")
    parser.add_argument("--s3-prefix", default="", help="Object key prefix inside the bucket.")
    parser.add_argument("--s3-endpoint", help="Explicit HTTPS S3/R2 endpoint URL.")
    parser.add_argument("--s3-region", default="auto", help="S3 region name (default: auto).")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        resolved_dir = resolve_snapshot_root(
            args.snapshot_dir,
            resolve_root_symlink=args.resolve_root_symlink,
        )
        with _acquire_snapshot_lock(args.lock_file, resolved_dir):
            snapshot = verify_snapshot(resolved_dir)
            if args.dry_run:
                result = _build_plan(
                    snapshot,
                    target=args.target,
                    hf_repo=args.hf_repo,
                    hf_endpoint=args.hf_endpoint,
                    hf_revision=args.hf_revision,
                    zenodo_sandbox=args.zenodo_sandbox,
                    zenodo_base_url=args.zenodo_base_url,
                    zenodo_deposition_id=args.zenodo_deposition_id,
                    zenodo_concept_id=args.zenodo_concept_id,
                    zenodo_publish=args.publish,
                    s3_bucket=args.s3_bucket,
                    s3_prefix=args.s3_prefix,
                    s3_endpoint=args.s3_endpoint,
                    s3_region=args.s3_region,
                )
            elif args.target == "huggingface":
                result = publish_huggingface(
                    snapshot,
                    hf_repo=args.hf_repo,
                    hf_endpoint=args.hf_endpoint,
                    hf_revision=args.hf_revision,
                    force=args.force,
                )
            elif args.target == "zenodo":
                result = publish_zenodo(
                    snapshot,
                    sandbox=args.zenodo_sandbox,
                    base_url=args.zenodo_base_url,
                    deposition_id=args.zenodo_deposition_id,
                    concept_id=args.zenodo_concept_id,
                    publish=args.publish,
                )
            elif args.target == "s3":
                result = publish_s3(
                    snapshot,
                    bucket=args.s3_bucket,
                    prefix=args.s3_prefix,
                    endpoint=args.s3_endpoint,
                    region=args.s3_region,
                )
            else:
                raise PublishError(f"unsupported target: {args.target!r}")
    except PublishError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
