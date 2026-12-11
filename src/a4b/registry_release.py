"""KAN-224: build and fetch a verified prebuilt registry v1 SQLite release asset."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any
import urllib.error
import zlib

from a4b import registry as _registry_mod
from a4b._release import (
    ALLOWED_RELEASE_HOSTS,
    AllowlistedRedirectHandler,
    CHUNK_BYTES as _CHUNK_BYTES,
    DEFAULT_GITHUB_REPO,
    SHA256_RE as _SHA256_RE,
    atomic_temp_path,
    atomic_write_text,
    download_stream,
    parse_sha256_file,
    read_bounded,
    release_urls,
    urlopen_allowlisted,
    validate_https_url,
)
from a4b.registry import (
    INDEX_ENV,
    INDEX_FORMAT,
    Registry,
    _check_index_trust,
    compute_v1_index_plan,
    find_repo_root,
    verify_index_file,
)

REGISTRY_RELEASE_TAG = "registry-index-latest"
REGISTRY_ASSET_NAME = "registry_v1.sqlite.gz"
REGISTRY_SHA_ASSET_NAME = "registry_v1.sqlite.gz.sha256"
REGISTRY_META_ASSET_NAME = "registry_index_meta.json"
MAX_META_BYTES = 1 * 1024 * 1024
MAX_SHA_BYTES = 4096
MAX_COMPRESSED_BYTES = 512 * 1024 * 1024
MAX_DECOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024
_USER_AGENT = "Python-urllib/3"


class RegistryReleaseError(RuntimeError):
    """Raised when building or fetching the prebuilt registry index release fails."""


def _registry_code_sha256() -> str:
    return hashlib.sha256(Path(_registry_mod.__file__).read_bytes()).hexdigest()


def _validate_https_release_url(url: str, *, allow_custom_hosts: frozenset[str] = frozenset()) -> str:
    return validate_https_url(
        url,
        allowed_hosts=ALLOWED_RELEASE_HOSTS | allow_custom_hosts,
        error_cls=RegistryReleaseError,
        label="release",
    )


class _ReleaseRedirectHandler(AllowlistedRedirectHandler):
    """Allow GitHub release redirects only to HTTPS URLs on trusted GitHub release hosts."""

    def __init__(self, extra_hosts: frozenset[str] = frozenset()) -> None:
        super().__init__(ALLOWED_RELEASE_HOSTS | extra_hosts, RegistryReleaseError, "release")


def _urlopen_release(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()):
    return urlopen_allowlisted(
        url,
        allowed_hosts=ALLOWED_RELEASE_HOSTS | extra_hosts,
        error_cls=RegistryReleaseError,
        timeout=timeout,
        label="release",
        user_agent=_USER_AGENT,
        redirect_handler=_ReleaseRedirectHandler(extra_hosts),
    )


def _read_bounded(url: str, *, max_bytes: int, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> bytes:
    return read_bounded(
        _urlopen_release,
        url,
        max_bytes=max_bytes,
        timeout=timeout,
        error_cls=RegistryReleaseError,
        extra_hosts=extra_hosts,
    )


def _download_stream(
    url: str,
    dest_path: Path,
    *,
    max_bytes: int,
    expected_sha256: str,
    timeout: int,
    extra_hosts: frozenset[str] = frozenset(),
) -> int:
    return download_stream(
        _urlopen_release,
        url,
        dest_path,
        max_bytes=max_bytes,
        expected_sha256=expected_sha256,
        timeout=timeout,
        error_cls=RegistryReleaseError,
        extra_hosts=extra_hosts,
        mismatch_label="compressed archive",
    )


def _release_urls(
    github_repo: str,
    release_tag: str,
    base_url: str | None,
) -> tuple[dict[str, str], frozenset[str]]:
    return release_urls(
        github_repo,
        release_tag,
        base_url,
        assets={
            "meta": REGISTRY_META_ASSET_NAME,
            "sha": REGISTRY_SHA_ASSET_NAME,
            "archive": REGISTRY_ASSET_NAME,
        },
        error_cls=RegistryReleaseError,
    )


def build_registry_release_bundle(
    out_dir: str | Path,
    *,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
    built_at: str | None = None,
    build_commit: str | None = None,
) -> dict[str, Any]:
    """Build ``registry_v1.sqlite.gz``, ``.sha256``, and ``registry_index_meta.json`` in ``out_dir``."""
    root = find_repo_root(repo_root)
    reg_dir = Path(data_dir) if data_dir is not None else root / "registry"
    seed = root / "registry" / "seed_terms.yaml"
    out = Path(out_dir)
    if out.is_symlink():
        raise RegistryReleaseError(f"{out} is a symlink; refused")
    out.mkdir(parents=True, exist_ok=True)
    for asset in (REGISTRY_ASSET_NAME, REGISTRY_SHA_ASSET_NAME, REGISTRY_META_ASSET_NAME):
        target = out / asset
        if target.is_symlink():
            raise RegistryReleaseError(f"{target} is a symlink; refused")

    reg = Registry.load(repo_root=root, data_dir=reg_dir, taxonomy_dir=None)
    reg.close()
    plan = compute_v1_index_plan(reg_dir, seed, taxonomy_dir=None)
    if plan["external_taxonomy"]:
        raise RegistryReleaseError("release bundle must not include an external taxonomy file")
    index_path: Path = plan["index_path"]
    if not verify_index_file(index_path, plan["digest"]):
        raise RegistryReleaseError(f"built registry index {index_path} failed verification")

    archive_path = out / REGISTRY_ASSET_NAME
    with atomic_temp_path(archive_path, prefix=".registry_gz.") as tmp_gz:
        sqlite_hash = hashlib.sha256()
        sqlite_size = 0
        with open(index_path, "rb") as src_f, open(tmp_gz, "wb") as gz_raw:
            with gzip.GzipFile(filename="registry_v1.sqlite", mode="wb", fileobj=gz_raw, compresslevel=6, mtime=0) as gz:
                while block := src_f.read(_CHUNK_BYTES):
                    sqlite_size += len(block)
                    sqlite_hash.update(block)
                    gz.write(block)
        gz_hash = hashlib.sha256()
        gz_size = 0
        with open(tmp_gz, "rb") as gz_in:
            while block := gz_in.read(_CHUNK_BYTES):
                gz_size += len(block)
                gz_hash.update(block)
        sqlite_sha256 = sqlite_hash.hexdigest()
        gz_sha256 = gz_hash.hexdigest()

    sha_path = out / REGISTRY_SHA_ASSET_NAME
    atomic_write_text(sha_path, f"{gz_sha256}  {REGISTRY_ASSET_NAME}\n")

    stamp = built_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    meta = {
        "schema_version": 1,
        "registry_version": str(reg.version),
        "index_format": str(INDEX_FORMAT),
        "snapshot_sha256_format": str(plan["digest"]),
        "registry_code_sha256": _registry_code_sha256(),
        "sqlite_sha256": sqlite_sha256,
        "sqlite_size_bytes": sqlite_size,
        "gz_sha256": gz_sha256,
        "gz_size_bytes": gz_size,
        "built_at": stamp,
        "build_commit": build_commit or "",
    }
    meta_path = out / REGISTRY_META_ASSET_NAME
    atomic_write_text(meta_path, json.dumps(meta, indent=2, sort_keys=True) + "\n")
    return {
        **meta,
        "archive_path": str(archive_path),
        "sha256_path": str(sha_path),
        "meta_path": str(meta_path),
    }


def _parse_sha256_file(raw: bytes) -> str:
    return parse_sha256_file(
        raw,
        expected_filename=REGISTRY_ASSET_NAME,
        sha_filename=REGISTRY_SHA_ASSET_NAME,
        error_cls=RegistryReleaseError,
    )


def _validate_remote_meta(meta_raw: bytes, sha_raw: bytes) -> dict[str, Any]:
    try:
        meta = json.loads(meta_raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryReleaseError(f"malformed {REGISTRY_META_ASSET_NAME}: {exc}") from exc
    if not isinstance(meta, dict):
        raise RegistryReleaseError(f"{REGISTRY_META_ASSET_NAME} must be a JSON object")
    for field in ("gz_sha256", "sqlite_sha256", "registry_code_sha256"):
        val = meta.get(field)
        if not isinstance(val, str) or not _SHA256_RE.fullmatch(val):
            raise RegistryReleaseError(f"invalid {field} in {REGISTRY_META_ASSET_NAME}")
    expected_gz_sha = _parse_sha256_file(sha_raw)
    if meta["gz_sha256"] != expected_gz_sha:
        raise RegistryReleaseError(
            f"SHA-256 mismatch between {REGISTRY_META_ASSET_NAME} and {REGISTRY_SHA_ASSET_NAME}"
        )
    gz_size = meta.get("gz_size_bytes")
    sqlite_size = meta.get("sqlite_size_bytes")
    if isinstance(gz_size, bool) or not isinstance(gz_size, int) or not (0 < gz_size <= MAX_COMPRESSED_BYTES):
        raise RegistryReleaseError(f"invalid gz_size_bytes in {REGISTRY_META_ASSET_NAME}: {gz_size!r}")
    if isinstance(sqlite_size, bool) or not isinstance(sqlite_size, int) or not (0 < sqlite_size <= MAX_DECOMPRESSED_BYTES):
        raise RegistryReleaseError(f"invalid sqlite_size_bytes in {REGISTRY_META_ASSET_NAME}: {sqlite_size!r}")
    digest = meta.get("snapshot_sha256_format")
    if not isinstance(digest, str) or not digest:
        raise RegistryReleaseError(f"missing snapshot_sha256_format in {REGISTRY_META_ASSET_NAME}")
    return meta


def download_registry_index(
    *,
    repo_root: Path | None = None,
    data_dir: Path | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
    release_tag: str = REGISTRY_RELEASE_TAG,
    base_url: str | None = None,
    fallback_build: bool = True,
    timeout: int = 120,
) -> dict[str, Any]:
    """Ensure the verified registry SQLite index exists locally, downloading the prebuilt release when possible."""
    root = find_repo_root(repo_root)
    reg_dir = Path(data_dir) if data_dir is not None else root / "registry"
    seed = root / "registry" / "seed_terms.yaml"
    plan = compute_v1_index_plan(reg_dir, seed, taxonomy_dir=None)
    index_path: Path = plan["index_path"]
    if index_path.is_symlink():
        raise RegistryReleaseError(f"{index_path} is a symlink; refusing to overwrite it")
    if index_path.is_dir():
        raise RegistryReleaseError(f"{index_path} is a directory; expected a SQLite index file")
    if os.environ.get(INDEX_ENV, "").strip():
        _check_index_trust(index_path)

    if index_path.is_file() and verify_index_file(index_path, plan["digest"]):
        return {"status": "cached", "index_path": str(index_path), "digest": plan["digest"]}

    urls, extra_hosts = _release_urls(github_repo, release_tag, base_url)

    def _fallback(reason: str) -> dict[str, Any]:
        if not fallback_build:
            raise RegistryReleaseError(reason)
        if index_path.exists() and not index_path.is_symlink() and not verify_index_file(index_path, plan["digest"]):
            index_path.unlink()
            for suffix in ("-wal", "-shm"):
                sidecar = index_path.with_name(index_path.name + suffix)
                if sidecar.exists() and sidecar.is_file() and not sidecar.is_symlink():
                    sidecar.unlink()
        print(f"Prebuilt registry index unavailable ({reason}); building locally...", file=sys.stderr)
        reg = Registry.load(repo_root=root, data_dir=reg_dir, taxonomy_dir=None)
        reg.close()
        return {"status": "rebuilt", "reason": reason, "index_path": str(index_path), "digest": plan["digest"]}

    try:
        meta_raw = _read_bounded(urls["meta"], max_bytes=MAX_META_BYTES, timeout=timeout, extra_hosts=extra_hosts)
        sha_raw = _read_bounded(urls["sha"], max_bytes=MAX_SHA_BYTES, timeout=timeout, extra_hosts=extra_hosts)
        meta = _validate_remote_meta(meta_raw, sha_raw)
    except (OSError, http.client.HTTPException, urllib.error.URLError, RegistryReleaseError) as exc:
        return _fallback(str(exc))

    if meta["snapshot_sha256_format"] != plan["digest"]:
        return _fallback(
            f"remote digest {meta['snapshot_sha256_format']!r} does not match local {plan['digest']!r}"
        )
    local_code_sha = _registry_code_sha256()
    if meta["registry_code_sha256"] != local_code_sha:
        return _fallback(
            f"remote registry_code_sha256 {meta['registry_code_sha256']!r} does not match local {local_code_sha!r}"
        )

    if not index_path.parent.exists():
        index_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(index_path.parent, 0o755)
    if os.environ.get(INDEX_ENV, "").strip():
        _check_index_trust(index_path)

    fd_gz, tmp_gz_str = tempfile.mkstemp(dir=index_path.parent, prefix=".registry_dl_gz.")
    os.close(fd_gz)
    tmp_gz = Path(tmp_gz_str)
    try:
        with atomic_temp_path(index_path, prefix=".registry_dl_db.") as tmp_db:
            gz_bytes = _download_stream(
                urls["archive"],
                tmp_gz,
                max_bytes=MAX_COMPRESSED_BYTES,
                expected_sha256=meta["gz_sha256"],
                timeout=timeout,
                extra_hosts=extra_hosts,
            )
            if gz_bytes != meta["gz_size_bytes"]:
                raise RegistryReleaseError(
                    f"compressed size mismatch: expected {meta['gz_size_bytes']}, got {gz_bytes}"
                )
            db_hash = hashlib.sha256()
            db_bytes = 0
            max_decomp = min(MAX_DECOMPRESSED_BYTES, meta["sqlite_size_bytes"])
            with gzip.open(tmp_gz, "rb") as gz_in, open(tmp_db, "wb") as db_out:
                while chunk := gz_in.read(min(_CHUNK_BYTES, max_decomp - db_bytes + 1)):
                    db_bytes += len(chunk)
                    if db_bytes > max_decomp:
                        raise RegistryReleaseError(
                            f"decompressed SQLite index exceeded limit ({max_decomp} bytes)"
                        )
                    db_hash.update(chunk)
                    db_out.write(chunk)
            actual_sqlite_sha = db_hash.hexdigest()
            if db_bytes != meta["sqlite_size_bytes"]:
                raise RegistryReleaseError(
                    f"decompressed size mismatch: expected {meta['sqlite_size_bytes']}, got {db_bytes}"
                )
            if actual_sqlite_sha != meta["sqlite_sha256"]:
                raise RegistryReleaseError(
                    f"decompressed SQLite SHA-256 mismatch: expected {meta['sqlite_sha256']}, got {actual_sqlite_sha}"
                )
            if not verify_index_file(tmp_db, plan["digest"]):
                raise RegistryReleaseError("downloaded SQLite index failed integrity or digest verification")
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile, http.client.HTTPException, urllib.error.URLError, RegistryReleaseError) as exc:
        if fallback_build:
            return _fallback(str(exc))
        if isinstance(exc, RegistryReleaseError):
            raise
        raise RegistryReleaseError(str(exc)) from exc
    finally:
        if tmp_gz.exists():
            tmp_gz.unlink()

    return {
        "status": "downloaded",
        "index_path": str(index_path),
        "digest": plan["digest"],
        "gz_sha256": meta["gz_sha256"],
        "sqlite_sha256": meta["sqlite_sha256"],
    }
