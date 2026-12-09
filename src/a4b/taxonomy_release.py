"""KAN-181: external NCBI Taxonomy release packaging, verified local cache, and opt-in online lookup."""

from __future__ import annotations

from datetime import datetime, timezone
import gzip
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import yaml
import zlib

from a4b._sqlite import sqlite3
from a4b.registry import (
    _check_path_trust,
    _inside_git_tree,
    _load_taxa,
    _sha256,
    find_repo_root,
    pinned_taxonomy_sha256,
)

TAXONOMY_RELEASE_TAG = "taxonomy-latest"
TAXONOMY_ASSET_NAME = "registry_v1_taxonomy.jsonl.gz"
TAXONOMY_SHA_ASSET_NAME = "registry_v1_taxonomy.jsonl.gz.sha256"
TAXONOMY_META_ASSET_NAME = "taxonomy_release_meta.json"
TAXONOMY_SQLITE_NAME = "taxonomy_v1.sqlite"
TAXONOMY_INDEX_FORMAT = "1"
TAXONOMY_DIR_ENV = "A4B_TAXONOMY_DIR"

DEFAULT_GITHUB_REPO = "Harlan144/Agents4Bio"
ALLOWED_RELEASE_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
ALLOWED_NCBI_HOSTS = frozenset({"eutils.ncbi.nlm.nih.gov"})
NCBI_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
NCBI_ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"

MAX_SHA_BYTES = 4096
MAX_TAXONOMY_GZ_BYTES = 128 * 1024 * 1024
MAX_TAXONOMY_DECOMPRESSED_BYTES = 1024 * 1024 * 1024
MAX_TAXONOMY_LINE_BYTES = 1024 * 1024
MAX_ONLINE_BYTES = 2 * 1024 * 1024
_CHUNK_BYTES = 1 << 20

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def _validate_repo_and_tag(github_repo: str, release_tag: str) -> None:
    if not _REPO_RE.fullmatch(github_repo) or any(
        seg in (".", "..") or ".." in seg for seg in github_repo.split("/")
    ):
        raise TaxonomyReleaseError(f"invalid GitHub repository {github_repo!r}")
    if not _TAG_RE.fullmatch(release_tag) or release_tag in (".", "..") or ".." in release_tag:
        raise TaxonomyReleaseError(f"invalid release tag {release_tag!r}")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TAXON_ID_RE = re.compile(r"^NCBITaxon:[0-9]+$")
_SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_DIGITS_RE = re.compile(r"^[1-9][0-9]*$")


class TaxonomyReleaseError(RuntimeError):
    """Raised when building, fetching, or verifying the external taxonomy archive fails."""


class TaxonomyOnlineError(TaxonomyReleaseError):
    """Raised when an explicit --online NCBI E-utilities taxonomy lookup fails."""


def _pinned_taxonomy_sha(repo_root: Path | None = None) -> str:
    try:
        return pinned_taxonomy_sha256(repo_root)
    except (FileNotFoundError, RuntimeError, yaml.YAMLError) as exc:
        raise TaxonomyReleaseError(str(exc)) from exc


def _check_trust(path: Path, *, follow_symlinks: bool) -> None:
    try:
        _check_path_trust(path, follow_symlinks=follow_symlinks)
    except (OSError, RuntimeError) as exc:
        raise TaxonomyReleaseError(str(exc)) from exc


def _cleanup_stale_temps(directory: Path, prefixes: tuple[str, ...], max_age_seconds: int = 3600) -> None:
    if not directory.is_dir():
        return
    cutoff = time.time() - max_age_seconds
    for entry in directory.iterdir():
        if entry.is_file() and not entry.is_symlink() and entry.name.startswith(prefixes):
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                pass


def default_taxonomy_cache_dir() -> Path:
    """Return the default external folder for the cached taxonomy dump."""
    env_dir = os.environ.get(TAXONOMY_DIR_ENV, "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "a4b" / "taxonomy"
    return Path.home() / ".cache" / "a4b" / "taxonomy"


def _validate_not_in_git_repo(target_dir: Path) -> None:
    anchor = target_dir.resolve() if target_dir.exists() else target_dir.parent.resolve()
    tree = _inside_git_tree(anchor)
    if tree is not None:
        raise TaxonomyReleaseError(
            f"refusing to write taxonomy cache inside a git working tree ({tree}); "
            "use a folder outside any repository"
        )


def _validate_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    error_cls: type[RuntimeError],
    label: str,
) -> str:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or host not in allowed_hosts:
        raise error_cls(f"refusing untrusted {label} URL {url!r}")
    return url


class _AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Permit redirects only to HTTPS URLs on explicitly allowlisted hosts."""

    def __init__(
        self,
        allowed_hosts: frozenset[str],
        error_cls: type[RuntimeError],
        label: str,
    ) -> None:
        self._allowed_hosts = allowed_hosts
        self._error_cls = error_cls
        self._label = label

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_https_url(
            resolved,
            allowed_hosts=self._allowed_hosts,
            error_cls=self._error_cls,
            label=self._label,
        )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _urlopen_release(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()):
    allowed = ALLOWED_RELEASE_HOSTS | extra_hosts
    _validate_https_url(url, allowed_hosts=allowed, error_cls=TaxonomyReleaseError, label="release")
    req = urllib.request.Request(url, headers={"User-Agent": "a4b-taxonomy-fetch"})
    opener = urllib.request.build_opener(
        _AllowlistedRedirectHandler(allowed, TaxonomyReleaseError, "release")
    )
    return opener.open(req, timeout=timeout)


def _urlopen_ncbi(url: str, *, timeout: int):
    _validate_https_url(url, allowed_hosts=ALLOWED_NCBI_HOSTS, error_cls=TaxonomyOnlineError, label="NCBI")
    req = urllib.request.Request(url, headers={"User-Agent": "a4b-taxonomy-lookup"})
    opener = urllib.request.build_opener(
        _AllowlistedRedirectHandler(ALLOWED_NCBI_HOSTS, TaxonomyOnlineError, "NCBI")
    )
    return opener.open(req, timeout=timeout)


def _read_bounded(
    url: str,
    *,
    max_bytes: int,
    timeout: int,
    extra_hosts: frozenset[str] = frozenset(),
) -> bytes:
    with _urlopen_release(url, timeout=timeout, extra_hosts=extra_hosts) as resp:
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise TaxonomyReleaseError(f"response from {url} exceeded {max_bytes} bytes")
    return data


def _read_ncbi_json(url: str, *, timeout: int) -> dict[str, Any]:
    try:
        with _urlopen_ncbi(url, timeout=timeout) as resp:
            raw = resp.read(MAX_ONLINE_BYTES + 1)
    except TaxonomyOnlineError:
        raise
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise TaxonomyOnlineError(f"NCBI E-utilities request failed: {exc}") from exc
    if len(raw) > MAX_ONLINE_BYTES:
        raise TaxonomyOnlineError(f"NCBI E-utilities response exceeded {MAX_ONLINE_BYTES} bytes")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise TaxonomyOnlineError(f"malformed JSON from NCBI E-utilities: {exc}") from exc
    if not isinstance(doc, dict):
        raise TaxonomyOnlineError("unexpected non-object JSON payload from NCBI E-utilities")
    return doc


def _parse_sha256_file(raw: bytes) -> str:
    try:
        line = raw.decode("utf-8").strip().splitlines()[0]
    except (UnicodeDecodeError, IndexError) as exc:
        raise TaxonomyReleaseError(f"malformed {TAXONOMY_SHA_ASSET_NAME}: {exc}") from exc
    parts = line.split()
    if len(parts) < 2 or not _SHA256_RE.fullmatch(parts[0]) or parts[1].lstrip("*") != TAXONOMY_ASSET_NAME:
        raise TaxonomyReleaseError(f"unexpected contents in {TAXONOMY_SHA_ASSET_NAME}: {line!r}")
    return parts[0]


def _release_urls(
    github_repo: str,
    release_tag: str,
    base_url: str | None,
) -> tuple[dict[str, str], frozenset[str]]:
    if base_url is not None:
        parsed = urllib.parse.urlparse(base_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not host:
            raise TaxonomyReleaseError(f"base_url must be https:// with a host, got {base_url!r}")
        base = base_url.rstrip("/")
        extra = frozenset({host})
    else:
        _validate_repo_and_tag(github_repo, release_tag)
        base = f"https://github.com/{github_repo}/releases/download/{release_tag}"
        extra = frozenset()
    return (
        {
            "sha": f"{base}/{TAXONOMY_SHA_ASSET_NAME}",
            "archive": f"{base}/{TAXONOMY_ASSET_NAME}",
        },
        extra,
    )


def _verify_taxonomy_gz_stream(gz_path: Path, *, full_json_check: bool = False) -> tuple[int, str | None]:
    """Stream-verify a gzipped taxonomy JSONL file; returns (record_count, source_name)."""
    decompressed = 0
    count = 0
    source_name: str | None = None
    try:
        with open(gz_path, "rb") as raw_f, gzip.GzipFile(fileobj=raw_f, mode="rb") as gz:
            while True:
                remaining = MAX_TAXONOMY_DECOMPRESSED_BYTES - decompressed
                read_cap = min(MAX_TAXONOMY_LINE_BYTES, remaining + 1)
                raw_line = gz.readline(read_cap)
                if not raw_line:
                    break
                decompressed += len(raw_line)
                if decompressed > MAX_TAXONOMY_DECOMPRESSED_BYTES:
                    raise TaxonomyReleaseError(
                        f"decompressed taxonomy archive exceeded {MAX_TAXONOMY_DECOMPRESSED_BYTES} bytes"
                    )
                if len(raw_line) >= MAX_TAXONOMY_LINE_BYTES and not raw_line.endswith(b"\n"):
                    raise TaxonomyReleaseError(
                        f"taxonomy JSONL line exceeded {MAX_TAXONOMY_LINE_BYTES} bytes"
                    )
                line = raw_line.decode("utf-8").strip()
                if not line:
                    continue
                if full_json_check or count == 0:
                    rec = json.loads(line)
                    if not isinstance(rec, dict):
                        raise TaxonomyReleaseError("taxonomy JSONL line is not a JSON object")
                    tid = rec.get("id")
                    name = rec.get("name")
                    syns = rec.get("synonyms")
                    if not isinstance(tid, str) or not _TAXON_ID_RE.fullmatch(tid):
                        raise TaxonomyReleaseError(f"invalid taxon id in taxonomy JSONL: {tid!r}")
                    if rec.get("type") != "taxon" or not isinstance(name, str) or not name.strip():
                        raise TaxonomyReleaseError(f"invalid taxon record for {tid}")
                    if not isinstance(syns, list) or not all(isinstance(s, str) for s in syns):
                        raise TaxonomyReleaseError(f"invalid synonyms list for {tid}")
                    if "rank" in rec and not isinstance(rec["rank"], str):
                        raise TaxonomyReleaseError(f"invalid rank for {tid}")
                    if source_name is None and isinstance(rec.get("source"), str):
                        source_name = rec["source"]
                count += 1
    except TaxonomyReleaseError:
        raise
    except (OSError, EOFError, zlib.error, gzip.BadGzipFile, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TaxonomyReleaseError(f"corrupt taxonomy gzip archive {gz_path.name}: {exc}") from exc
    if count == 0:
        raise TaxonomyReleaseError(f"taxonomy archive {gz_path.name} contains no records")
    return count, source_name


def _download_stream(
    url: str,
    dest_path: Path,
    *,
    max_bytes: int,
    expected_sha256: str,
    timeout: int,
    extra_hosts: frozenset[str] = frozenset(),
) -> int:
    hasher = hashlib.sha256()
    total = 0
    deadline = time.monotonic() + timeout if timeout > 0 else None
    with _urlopen_release(url, timeout=timeout, extra_hosts=extra_hosts) as resp, open(dest_path, "wb") as out:
        while chunk := resp.read(_CHUNK_BYTES):
            if deadline is not None and time.monotonic() > deadline:
                raise TaxonomyReleaseError(f"download timed out after {timeout}s")
            total += len(chunk)
            if total > max_bytes:
                raise TaxonomyReleaseError(f"downloaded archive exceeded {max_bytes} bytes")
            hasher.update(chunk)
            out.write(chunk)
    actual_sha = hasher.hexdigest()
    if actual_sha != expected_sha256:
        raise TaxonomyReleaseError(
            f"taxonomy archive SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}"
        )
    return total


def _atomic_write_text(dest: Path, content: str) -> None:
    fd, tmp_str = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        tmp.write_text(content, encoding="utf-8")
        os.chmod(tmp, 0o644)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def download_taxonomy(
    out_dir: str | Path | None = None,
    *,
    repo_root: Path | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
    release_tag: str = TAXONOMY_RELEASE_TAG,
    base_url: str | None = None,
    force: bool = False,
    timeout: int = 120,
) -> dict[str, Any]:
    """Download and SHA-256-verify ``registry_v1_taxonomy.jsonl.gz`` into an external cache folder."""
    target_dir = Path(out_dir).expanduser() if out_dir is not None else default_taxonomy_cache_dir()
    if target_dir.is_symlink():
        raise TaxonomyReleaseError(f"{target_dir} is a symlink; refusing to write there")
    if target_dir.exists() and not target_dir.is_dir():
        raise TaxonomyReleaseError(f"{target_dir} is not a directory")
    _validate_not_in_git_repo(target_dir)

    dest_gz = target_dir / TAXONOMY_ASSET_NAME
    dest_sha = target_dir / TAXONOMY_SHA_ASSET_NAME
    for p in (dest_gz, dest_sha):
        if p.is_symlink():
            raise TaxonomyReleaseError(f"{p} is a symlink; refusing to overwrite it")
        if p.is_dir():
            raise TaxonomyReleaseError(f"{p} is a directory; expected a file")

    pinned_sha = _pinned_taxonomy_sha(repo_root)
    urls, extra_hosts = _release_urls(github_repo, release_tag, base_url)
    try:
        sha_raw = _read_bounded(urls["sha"], max_bytes=MAX_SHA_BYTES, timeout=timeout, extra_hosts=extra_hosts)
        release_sha = _parse_sha256_file(sha_raw)
    except TaxonomyReleaseError:
        raise
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise TaxonomyReleaseError(f"failed to fetch {TAXONOMY_SHA_ASSET_NAME}: {exc}") from exc

    if release_sha != pinned_sha:
        raise TaxonomyReleaseError(
            f"release {TAXONOMY_SHA_ASSET_NAME} sha256 {release_sha} does not match pinned {pinned_sha}"
        )

    if not force and dest_gz.is_file() and _sha256(dest_gz) == pinned_sha:
        if not target_dir.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(dest_sha, f"{pinned_sha}  {TAXONOMY_ASSET_NAME}\n")
        return {
            "status": "cached",
            "taxonomy_dir": str(target_dir),
            "taxonomy_path": str(dest_gz),
            "sha256_path": str(dest_sha),
            "sha256": pinned_sha,
            "bytes": dest_gz.stat().st_size,
            "release_tag": release_tag,
        }

    if not target_dir.exists():
        target_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(target_dir, 0o755)
    _check_trust(target_dir, follow_symlinks=True)
    _cleanup_stale_temps(target_dir, (".taxonomy_dl.", f".{TAXONOMY_SHA_ASSET_NAME}."))

    fd_gz, tmp_gz_str = tempfile.mkstemp(dir=target_dir, prefix=".taxonomy_dl.")
    os.close(fd_gz)
    tmp_gz = Path(tmp_gz_str)
    try:
        total_bytes = _download_stream(
            urls["archive"],
            tmp_gz,
            max_bytes=MAX_TAXONOMY_GZ_BYTES,
            expected_sha256=pinned_sha,
            timeout=timeout,
            extra_hosts=extra_hosts,
        )
        _verify_taxonomy_gz_stream(tmp_gz, full_json_check=True)
        os.chmod(tmp_gz, 0o644)
        os.replace(tmp_gz, dest_gz)
        _atomic_write_text(dest_sha, f"{pinned_sha}  {TAXONOMY_ASSET_NAME}\n")
    except TaxonomyReleaseError:
        raise
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise TaxonomyReleaseError(f"failed to download {TAXONOMY_ASSET_NAME}: {exc}") from exc
    finally:
        if tmp_gz.exists():
            tmp_gz.unlink()

    return {
        "status": "downloaded",
        "taxonomy_dir": str(target_dir),
        "taxonomy_path": str(dest_gz),
        "sha256_path": str(dest_sha),
        "sha256": pinned_sha,
        "bytes": total_bytes,
        "release_tag": release_tag,
    }


def _check_safe_release_dir(out_dir: Path, repo_root: Path | None) -> None:
    if out_dir.is_symlink():
        raise TaxonomyReleaseError(f"refusing to write release bundle into symlink {out_dir}")
    _validate_not_in_git_repo(out_dir)
    resolved = out_dir.resolve()
    if repo_root is None:
        return
    repo_resolved = repo_root.resolve()
    forbidden = {
        Path("/").resolve(),
        repo_resolved,
        *(
            (repo_resolved / sub).resolve()
            for sub in ("src", "web", "docs", "tests", "papers", "registry", "schema", "imports", "examples", "scripts", ".github")
        ),
    }
    if resolved in forbidden:
        raise TaxonomyReleaseError(f"refusing to write release bundle into protected directory {resolved}")
    for protected in forbidden:
        if protected != Path("/").resolve() and protected != repo_resolved and protected in resolved.parents:
            raise TaxonomyReleaseError(f"refusing to write release bundle inside protected directory {protected}")


def _resolve_build_commit(repo_root: Path | None, explicit: str | None) -> str:
    if explicit is not None:
        clean = explicit.strip()
        if clean == "unknown":
            return "unknown"
        if _SHORT_SHA_RE.fullmatch(clean):
            return clean[:7].lower()
        raise TaxonomyReleaseError(f"invalid build_commit {explicit!r}; expected 7-40 hex chars or 'unknown'")
    if repo_root is not None and (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "rev-parse", "--short=7", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            sha = proc.stdout.strip()
            if _SHORT_SHA_RE.fullmatch(sha):
                return sha[:7].lower()
    env_sha = (os.environ.get("GITHUB_SHA") or "").strip()
    if _SHORT_SHA_RE.fullmatch(env_sha):
        return env_sha[:7].lower()
    return "unknown"


def build_taxonomy_release_bundle(
    source_gz: str | Path,
    out_dir: str | Path,
    *,
    repo_root: Path | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
    release_tag: str = TAXONOMY_RELEASE_TAG,
    built_at: str | None = None,
    build_commit: str | None = None,
    check_manifest: bool = True,
) -> dict[str, Any]:
    """Package ``registry_v1_taxonomy.jsonl.gz``, ``.sha256``, and metadata in ``out_dir``."""
    src = Path(source_gz)
    if src.is_symlink() or not src.is_file():
        raise TaxonomyReleaseError(f"taxonomy source missing or is a symlink: {src}")
    _validate_repo_and_tag(github_repo, release_tag)

    root: Path | None = None
    if repo_root is not None:
        root = find_repo_root(repo_root)
    else:
        try:
            root = find_repo_root()
        except FileNotFoundError:
            root = None

    out = Path(out_dir)
    _check_safe_release_dir(out, root)
    out.mkdir(parents=True, exist_ok=True)
    for asset in (TAXONOMY_ASSET_NAME, TAXONOMY_SHA_ASSET_NAME, TAXONOMY_META_ASSET_NAME):
        target = out / asset
        if target.is_symlink():
            raise TaxonomyReleaseError(f"{target} is a symlink; refused")

    count, source_name = _verify_taxonomy_gz_stream(src, full_json_check=True)
    sha_hex = _sha256(src)
    size_bytes = src.stat().st_size

    if check_manifest and root is not None:
        manifest_path = root / "registry" / "registry_v1_sources.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        pinned_sha = (manifest.get("taxonomy") or {}).get("sha256")
        if pinned_sha and sha_hex != pinned_sha:
            raise TaxonomyReleaseError(
                f"{src.name} sha256 {sha_hex} does not match pinned {pinned_sha} in {manifest_path.name}"
            )

    dest_gz = out / TAXONOMY_ASSET_NAME
    if src.resolve() != dest_gz.resolve():
        fd_tmp, tmp_str = tempfile.mkstemp(dir=out, prefix=".taxonomy_pkg.")
        os.close(fd_tmp)
        tmp = Path(tmp_str)
        try:
            shutil.copyfile(src, tmp)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest_gz)
        finally:
            if tmp.exists():
                tmp.unlink()

    dest_sha = out / TAXONOMY_SHA_ASSET_NAME
    _atomic_write_text(dest_sha, f"{sha_hex}  {TAXONOMY_ASSET_NAME}\n")

    stamp = built_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    commit = _resolve_build_commit(root, build_commit)
    meta = {
        "schema_version": 1,
        "filename": TAXONOMY_ASSET_NAME,
        "sha256_filename": TAXONOMY_SHA_ASSET_NAME,
        "sha256": sha_hex,
        "bytes": size_bytes,
        "terms": count,
        "source": source_name or "",
        "release_tag": release_tag,
        "download_url": f"https://github.com/{github_repo}/releases/download/{release_tag}/{TAXONOMY_ASSET_NAME}",
        "sha256_url": f"https://github.com/{github_repo}/releases/download/{release_tag}/{TAXONOMY_SHA_ASSET_NAME}",
        "built_at": stamp,
        "build_commit": commit,
    }
    dest_meta = out / TAXONOMY_META_ASSET_NAME
    _atomic_write_text(dest_meta, json.dumps(meta, indent=2, sort_keys=True) + "\n")

    return {
        **meta,
        "archive_path": str(dest_gz),
        "sha256_path": str(dest_sha),
        "meta_path": str(dest_meta),
    }


def _verify_taxonomy_sqlite(db_path: Path, expected_digest: str) -> bool:
    if db_path.is_symlink() or not db_path.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)
        qc = conn.execute("PRAGMA quick_check").fetchone()
        if not qc or qc[0] != "ok":
            return False
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not {"meta", "taxa", "taxon_keys"}.issubset(tables):
            return False
        row = conn.execute("SELECT v FROM meta WHERE k='taxonomy_sha256_format'").fetchone()
        return bool(row and row[0] == expected_digest)
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()


def _build_taxonomy_sqlite(gz_path: Path, db_path: Path, expected_digest: str) -> None:
    _cleanup_stale_temps(db_path.parent, (".taxonomy_db.",))
    fd, tmp_str = tempfile.mkstemp(dir=db_path.parent, prefix=".taxonomy_db.")
    os.close(fd)
    tmp = Path(tmp_str)
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(tmp)
        conn.executescript(
            """
            PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
            CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
            CREATE TABLE taxa(id TEXT PRIMARY KEY, record TEXT);
            CREATE TABLE taxon_keys(key TEXT, id TEXT, rank INTEGER, tier INTEGER);
            """
        )
        _load_taxa(conn, gz_path, set(), listed=False)
        conn.execute("CREATE INDEX taxon_keys_key ON taxon_keys(key)")
        conn.execute("CREATE INDEX taxon_keys_tier ON taxon_keys(tier)")
        conn.execute("INSERT INTO meta VALUES ('taxonomy_sha256_format', ?)", (expected_digest,))
        conn.commit()
        conn.close()
        conn = None
        os.chmod(tmp, 0o644)
        os.replace(tmp, db_path)
    except TaxonomyReleaseError:
        raise
    except (
        OSError,
        RuntimeError,
        KeyError,
        TypeError,
        ValueError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        gzip.BadGzipFile,
        EOFError,
        zlib.error,
        sqlite3.Error,
    ) as exc:
        raise TaxonomyReleaseError(f"failed to index cached taxonomy {gz_path.name}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
        if tmp.exists():
            tmp.unlink()


def open_cached_taxonomy_db(
    cache_dir: str | Path | None = None,
    *,
    repo_root: Path | None = None,
) -> sqlite3.Connection | None:
    """Open (lazily indexing if needed) the isolated taxonomy-only SQLite in ``cache_dir``.

    Returns ``None`` if no cached ``registry_v1_taxonomy.jsonl.gz`` exists in ``cache_dir``.
    """
    d = Path(cache_dir).expanduser() if cache_dir is not None else default_taxonomy_cache_dir()
    if not d.exists():
        return None
    if not d.is_dir():
        raise TaxonomyReleaseError(f"{d} is not a directory")
    gz_path = d / TAXONOMY_ASSET_NAME
    if gz_path.is_symlink():
        raise TaxonomyReleaseError(f"{gz_path} is a symlink; refusing to read it")
    if not gz_path.exists():
        return None
    if not gz_path.is_file():
        raise TaxonomyReleaseError(f"{gz_path} is not a regular file")

    _validate_not_in_git_repo(d)
    _check_trust(d, follow_symlinks=True)
    _check_trust(gz_path, follow_symlinks=False)

    pinned_sha = _pinned_taxonomy_sha(repo_root)
    gz_sha = _sha256(gz_path)
    if gz_sha != pinned_sha:
        raise TaxonomyReleaseError(
            f"cached {TAXONOMY_ASSET_NAME} SHA-256 {gz_sha} does not match pinned {pinned_sha}"
        )

    sha_path = d / TAXONOMY_SHA_ASSET_NAME
    if sha_path.is_symlink():
        raise TaxonomyReleaseError(f"{sha_path} is a symlink; refusing to read it")
    if sha_path.is_file():
        _check_trust(sha_path, follow_symlinks=False)
        sidecar_sha = _parse_sha256_file(sha_path.read_bytes())
        if sidecar_sha != pinned_sha:
            raise TaxonomyReleaseError(
                f"cached {TAXONOMY_SHA_ASSET_NAME} SHA-256 {sidecar_sha} does not match pinned {pinned_sha}"
            )

    db_path = d / TAXONOMY_SQLITE_NAME
    if db_path.is_symlink():
        raise TaxonomyReleaseError(f"{db_path} is a symlink; refusing to read it")
    if db_path.is_dir():
        raise TaxonomyReleaseError(f"{db_path} is a directory; expected a SQLite file")
    if db_path.exists():
        _check_trust(db_path, follow_symlinks=False)

    expected_digest = f"{pinned_sha}:format{TAXONOMY_INDEX_FORMAT}"
    if not _verify_taxonomy_sqlite(db_path, expected_digest):
        print(f"Indexing cached taxonomy into {db_path} (once per taxonomy update)...", file=sys.stderr)
        _build_taxonomy_sqlite(gz_path, db_path, expected_digest)
        _check_trust(db_path, follow_symlinks=False)
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, check_same_thread=False)


def _normalize_esummary_record(uid: str, entry: Any) -> dict[str, Any] | None:
    if not isinstance(entry, dict) or "error" in entry:
        return None
    raw_id = entry.get("taxid")
    if raw_id is None:
        raw_id = entry.get("uid", uid)
    id_str = str(raw_id).strip()
    if not _DIGITS_RE.fullmatch(id_str):
        return None
    sci_name = str(entry.get("scientificname") or "").strip()
    if not sci_name:
        return None
    rank = str(entry.get("rank") or "").strip() or "no rank"
    synonyms: list[str] = []
    seen = {sci_name.lower()}
    for field in ("commonname", "genbankcommonname"):
        val = str(entry.get(field) or "").strip()
        if val and val.lower() not in seen:
            seen.add(val.lower())
            synonyms.append(val)
    return {
        "id": f"NCBITaxon:{id_str}",
        "type": "taxon",
        "name": sci_name,
        "rank": rank,
        "source": "NCBI Taxonomy (E-utilities)",
        "synonyms": synonyms,
    }


def lookup_taxon_online(query: str, *, limit: int = 10, timeout: int = 15) -> list[dict[str, Any]]:
    """Query NCBI E-utilities (``esearch`` + ``esummary``) over HTTPS and return normalized taxon records."""
    q = query.strip()
    if not q:
        return []
    bounded_limit = max(1, min(int(limit), 50))

    id_match = re.fullmatch(r"(?:ncbitaxon:)?([0-9]+)", q, flags=re.IGNORECASE)
    if id_match:
        raw_uid = id_match.group(1)
        if not _DIGITS_RE.fullmatch(raw_uid):
            return []
        taxids = [raw_uid]
    else:
        esearch_qs = urllib.parse.urlencode({
            "db": "taxonomy",
            "term": q,
            "retmode": "json",
            "retmax": str(bounded_limit),
        })
        search_doc = _read_ncbi_json(f"{NCBI_ESEARCH_URL}?{esearch_qs}", timeout=timeout)
        esearch_res = search_doc.get("esearchresult")
        if not isinstance(esearch_res, dict):
            raise TaxonomyOnlineError("NCBI esearch response missing 'esearchresult'")
        raw_ids = esearch_res.get("idlist")
        if raw_ids is None:
            return []
        if not isinstance(raw_ids, list):
            raise TaxonomyOnlineError("NCBI esearch 'idlist' must be a list")
        taxids = []
        for item in raw_ids:
            s = str(item).strip()
            if _DIGITS_RE.fullmatch(s) and s not in taxids:
                taxids.append(s)
        taxids = taxids[:bounded_limit]
        if not taxids:
            return []

    esummary_qs = urllib.parse.urlencode({
        "db": "taxonomy",
        "id": ",".join(taxids),
        "retmode": "json",
    })
    summary_doc = _read_ncbi_json(f"{NCBI_ESUMMARY_URL}?{esummary_qs}", timeout=timeout)
    result = summary_doc.get("result")
    if not isinstance(result, dict):
        raise TaxonomyOnlineError("NCBI esummary response missing 'result'")

    records: list[dict[str, Any]] = []
    for uid in taxids:
        rec = _normalize_esummary_record(uid, result.get(uid))
        if rec is not None:
            records.append(rec)
    return records[:bounded_limit]
