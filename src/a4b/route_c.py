"""Route C: deterministic, provenance-tracked pre-quantified RNA-seq connector.

Supports uniformly quantified human/mouse expression matrices from:
- ``recount3`` (bulk RNA-seq gene counts TSV/TSV.GZ)
- ``archs4`` (bulk RNA-seq HDF5 via optional ``h5py`` or pre-sliced TSV/TSV.GZ)
- ``cellxgene_census`` (single-cell pseudobulk from Anndata-free HDF5/Parquet/TSV or optional ``cellxgene_census``)

Zero untrusted contributor ``parse.py`` code is ever imported or executed.
"""

from __future__ import annotations

from collections.abc import Mapping
import csv
import functools
import gzip
import hashlib
import importlib
import io
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from typing import Any
import urllib.error
from urllib.parse import urljoin, urlparse
import urllib.request

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

from a4b._common import (
    USER_AGENT,
    _is_valid_release_token,
    assert_no_symlink_components,
    check_regular_file,
    read_regular_file,
    sanitize_csv_cell,
)
from a4b.data_fetch import (
    DEFAULT_MAX_REDIRECTS,
    MAX_COMMITTED_SAMPLE_SHEET_BYTES,
    MAX_STAGED_FILE_BYTES,
    ChecksumMismatchError,
    DataFetchError,
    InsecureSourceError,
    UnsafeZipMemberError,
    _PinnedHTTPHandler,
    _PinnedHTTPSHandler,
    _is_canonical_loopback_host,
    _resolve_and_validate_host,
    _sha256_regular_file,
    _write_verified_file,
    validate_remote_url,
    validate_safe_relative_name,
)
from a4b.registry import find_repo_root
from a4b.sdk import map_features

ROUTE_C_PROVIDERS = frozenset({"recount3", "archs4", "cellxgene_census"})
MIN_REPLICATES_PER_LEVEL = 3
EXCLUSIONS_CSV_FILE = "exclusions.csv"
EXCLUSIONS_CSV_COLUMNS = (
    "dataset_id",
    "sample_id",
    "lookup_id",
    "replicate_unit_id",
    "provider",
    "reason",
)
MISSING_SAMPLE_REASON = "missing_from_shared_resource"
MAX_EXCLUSIONS_CSV_ROWS = 100_000
MAX_EXCLUSIONS_CSV_BYTES = 16 * 1024 * 1024
_CHUNK_BYTES = 65536
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_LOCAL_ABS_PATH_RE = re.compile(
    r"(?:^|[\s\"'=])(?:~/|/(?:home|Users|tmp|var|n|scratch)/|[A-Za-z]:[/\\])"
)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

ROUTE_C_SPECIES_MAP: dict[str, str] = {
    "ncbitaxon:9606": "NCBITaxon:9606",
    "human": "NCBITaxon:9606",
    "homo_sapiens": "NCBITaxon:9606",
    "homo sapiens": "NCBITaxon:9606",
    "ncbitaxon:10090": "NCBITaxon:10090",
    "mouse": "NCBITaxon:10090",
    "mus_musculus": "NCBITaxon:10090",
    "mus musculus": "NCBITaxon:10090",
}

ROUTE_C_ALLOWED_HOSTS: dict[str, frozenset[str]] = {
    "recount3": frozenset({
        "recount-opendata.s3.amazonaws.com",
        "duffel.rail.bio",
        "snaptron.cs.jhu.edu",
    }),
    "archs4": frozenset({
        "s3.dev.maayanlab.cloud",
        "s3.k8s.maayanlab.cloud",
        "maayanlab.cloud",
        "archs4.org",
        "mssm-seq-matrix.s3.amazonaws.com",
    }),
    "cellxgene_census": frozenset({
        "cellxgene.cziscience.com",
        "api.cellxgene.cziscience.com",
        "corpora-data-prod.s3.amazonaws.com",
        "cellxgene-census-public-us-west-2.s3.us-west-2.amazonaws.com",
        "cellxgene-census-public-us-west-2.s3.amazonaws.com",
    }),
}

_APPROVED_LICENCE_ALIASES: dict[str, str] = {
    "cc by 4.0": "CC BY 4.0",
    "cc-by-4.0": "CC BY 4.0",
    "cc-by 4.0": "CC BY 4.0",
    "ccby4.0": "CC BY 4.0",
    "cc-by-4": "CC BY 4.0",
    "cc by 3.0": "CC BY 3.0",
    "cc-by-3.0": "CC BY 3.0",
    "cc0 1.0": "CC0 1.0",
    "cc0-1.0": "CC0 1.0",
    "cc0": "CC0 1.0",
    "mit": "MIT",
    "bsd-3-clause": "BSD-3-Clause",
    "bsd-2-clause": "BSD-2-Clause",
    "apache-2.0": "Apache-2.0",
}

_FORBIDDEN_LICENCE_TOKENS = (
    "nc",
    "non-commercial",
    "noncommercial",
    "sa",
    "share-alike",
    "sharealike",
    "nd",
    "no-derivatives",
    "restricted",
    "proprietary",
    "dbgap",
    "controlled",
    "unreviewed",
    "unknown",
)

_FLOATING_RELEASE_TOKENS = frozenset({
    "latest",
    "current",
    "head",
    "main",
    "master",
    "dev",
    "nightly",
    "stable",
    "unknown",
    "placeholder",
    "auto",
})

_LOOKUP_PRIORITY: dict[str, tuple[str, ...]] = {
    "recount3": (
        "srs",
        "srs_id",
        "srs_accession",
        "gsm",
        "gsm_id",
        "gsm_accession",
        "srr",
        "run_accession",
        "external_id",
        "donor_id",
        "sample_id",
    ),
    "archs4": (
        "gsm",
        "gsm_id",
        "gsm_accession",
        "srs",
        "srs_id",
        "srs_accession",
        "donor_id",
        "sample_id",
    ),
    "cellxgene_census": (
        "donor_id",
        "donor",
        "sample_id",
        "srs",
        "gsm",
    ),
}


class RouteCError(ValueError):
    """Base error for Route C connector validation, fetch, and extraction."""


class RouteCLicenseError(RouteCError):
    """Raised when Route C licence metadata is missing or incompatible with open-core."""


class RouteCReleaseError(RouteCError):
    """Raised when Route C release/version is missing, unpinned, or mismatched."""


class RouteCLowReplicatesError(RouteCError):
    """Raised when remaining replicates in any contrast arm drop below MIN_REPLICATES_PER_LEVEL."""


class RouteCDependencyError(ImportError):
    """Raised when an optional Route C reader dependency is missing."""


def normalize_route_c_species(species: Any, *, expected_taxon: str | None = None) -> str:
    """Normalize human/mouse species label to NCBITaxon:9606 or NCBITaxon:10090."""
    if not isinstance(species, str) or not species.strip():
        raise RouteCError("route_c.species must be a non-empty human/mouse taxon string")
    key = species.strip().lower()
    canonical = ROUTE_C_SPECIES_MAP.get(key)
    if canonical is None:
        raise RouteCError(
            f"route_c supports only human (NCBITaxon:9606) and mouse (NCBITaxon:10090), got {species!r}"
        )
    if expected_taxon is not None and canonical != expected_taxon:
        raise RouteCError(
            f"route_c.species {species!r} ({canonical}) disagrees with manifest.taxon {expected_taxon!r}"
        )
    return canonical


def validate_route_c_licence(licence: Any, *, label: str = "route_c.licence") -> str:
    """Validate that a Route C licence is explicit and open-core compatible (e.g. CC BY 4.0)."""
    if not isinstance(licence, str) or not licence.strip():
        raise RouteCLicenseError(f"{label}: explicit open-core licence (e.g. 'CC BY 4.0') is required")
    cleaned = " ".join(licence.strip().split())
    low = cleaned.lower()
    for tok in _FORBIDDEN_LICENCE_TOKENS:
        if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", low) or f"-{tok}" in low:
            raise RouteCLicenseError(
                f"{label}: unapproved or non-open-core licence {licence!r} (matched forbidden term {tok!r})"
            )
    canonical = _APPROVED_LICENCE_ALIASES.get(low)
    if canonical is None:
        raise RouteCLicenseError(
            f"{label}: unapproved licence {licence!r}; expected one of {sorted(set(_APPROVED_LICENCE_ALIASES.values()))}"
        )
    return canonical


def _split_release_token(release: str, provider: str) -> str:
    if "@" in release:
        prefix, _, token = release.partition("@")
        if prefix.strip().lower() != provider:
            raise RouteCReleaseError(
                f"route_c.release prefix {prefix!r} does not match provider {provider!r}"
            )
        return token.strip()
    return release


def validate_route_c_release(
    release: Any,
    *,
    provider: str,
    label: str = "route_c.release",
) -> str:
    """Validate that a Route C release/version is explicitly pinned and non-floating."""
    if not isinstance(release, str) or not release.strip():
        raise RouteCReleaseError(f"{label}: explicit pinned release/version is required")
    cleaned = release.strip()
    if any(ch.isspace() for ch in cleaned):
        raise RouteCReleaseError(f"{label}: release {cleaned!r} must not contain whitespace")
    token = _split_release_token(cleaned, provider)
    if not token or token.lower() in _FLOATING_RELEASE_TOKENS:
        raise RouteCReleaseError(f"{label}: unpinned or floating release {cleaned!r} is refused")
    if not _is_valid_release_token(token):
        raise RouteCReleaseError(
            f"{label}: release {cleaned!r} must be a pinned date (YYYY-MM[-DD]) or dotted version"
        )
    return cleaned


def _releases_match(declared: str, observed: str, provider: str) -> bool:
    d_tok = _split_release_token(declared.strip(), provider).lower()
    o_raw = observed.strip()
    o_tok = _split_release_token(o_raw, provider).lower() if "@" in o_raw else o_raw.lower()
    return d_tok == o_tok


def validate_route_c_url(
    url: str,
    *,
    provider: str,
    allow_loopback_http: bool = False,
) -> str:
    """Enforce HTTPS, no SSRF/IP literals, and per-provider host allowlisting."""
    if provider not in ROUTE_C_ALLOWED_HOSTS:
        raise RouteCError(f"Unsupported Route C provider {provider!r}")
    validate_remote_url(url, allow_loopback_http=allow_loopback_http)
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if allow_loopback_http and _is_canonical_loopback_host(host):
        return url
    allowed = ROUTE_C_ALLOWED_HOSTS[provider]
    if host not in allowed:
        raise InsecureSourceError(
            f"Route C URL host {host!r} is not allowlisted for provider {provider!r}; allowed: {sorted(allowed)}"
        )
    return url


def _validate_relative_spec_path(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RouteCError(f"{label} must be a non-empty relative path")
    if _LOCAL_ABS_PATH_RE.search(value):
        raise RouteCError(f"{label} must not contain local/home absolute paths: {value!r}")
    return validate_safe_relative_name(value, label)


def format_route_c_provenance_label(spec: Mapping[str, Any]) -> str:
    """Return the explicit Owner-48(b) provenance label for contributor-supplied Route C slices."""
    provider = str(spec.get("provider") or "route_c").strip()
    release_raw = str(spec.get("release") or "unknown").strip()
    token = _split_release_token(release_raw, provider) if "@" in release_raw else release_raw
    return f"contributor-supplied, derived from {provider}@{token}"


def validate_route_c_spec(
    spec: Any,
    *,
    taxon: str | None = None,
    dataset_sources: list[dict[str, Any]] | None = None,
    allow_loopback_http: bool = False,
    allow_live_census: bool = False,
) -> dict[str, Any]:
    """Validate and normalize a manifest `route_c` mapping."""
    if not isinstance(spec, dict):
        raise RouteCError("manifest.route_c must be a YAML mapping")
    provider = spec.get("provider")
    if provider not in ROUTE_C_PROVIDERS:
        raise RouteCError(
            f"route_c.provider must be one of {sorted(ROUTE_C_PROVIDERS)}, got {provider!r}"
        )

    if provider in {"recount3", "archs4"}:
        acc = spec.get("study_accession")
        if not isinstance(acc, str) or not acc.strip() or any(c.isspace() for c in acc):
            raise RouteCError(f"route_c.study_accession is required for provider {provider!r}")
    else:
        ids = [spec.get(k) for k in ("collection_id", "dataset_id", "study_accession")]
        if not any(isinstance(x, str) and x.strip() for x in ids):
            raise RouteCError(
                "route_c for 'cellxgene_census' requires collection_id, dataset_id, or study_accession"
            )

    release = validate_route_c_release(spec.get("release"), provider=provider)
    species = normalize_route_c_species(spec.get("species"), expected_taxon=taxon)
    licence = validate_route_c_licence(spec.get("licence"))

    samples_file = spec.get("samples_file", "samples.tsv")
    _validate_relative_spec_path(samples_file, "route_c.samples_file")

    local_cache_path = spec.get("local_cache_path")
    if local_cache_path is not None:
        _validate_relative_spec_path(local_cache_path, "route_c.local_cache_path")

    source_url = spec.get("source_url")
    if source_url is not None:
        validate_route_c_url(source_url, provider=provider, allow_loopback_http=allow_loopback_http)

    if local_cache_path is None and source_url is None and not (provider == "cellxgene_census" and allow_live_census):
        raise RouteCError(
            "route_c requires 'local_cache_path' or 'source_url' (pinned pre-quantified slice)"
        )

    expected_sha256 = spec.get("sha256")
    if not isinstance(expected_sha256, str) or not _SHA256_HEX_RE.fullmatch(expected_sha256):
        raise RouteCError(f"route_c.sha256 is required (64 lowercase hex characters), got {expected_sha256!r}")

    expected_bytes = spec.get("bytes")
    if isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes < 1:
        raise RouteCError(f"route_c.bytes is required (positive integer), got {expected_bytes!r}")
    if expected_bytes > MAX_STAGED_FILE_BYTES:
        raise UnsafeZipMemberError(
            f"route_c.bytes={expected_bytes} exceeds staged file cap ({MAX_STAGED_FILE_BYTES})"
        )

    pb_agg = spec.get("pseudobulk_agg", "sum")
    if pb_agg not in {"sum", "mean"}:
        raise RouteCError(f"route_c.pseudobulk_agg must be 'sum' or 'mean', got {pb_agg!r}")

    if dataset_sources is not None:
        by_name = {s.get("local_name"): s for s in dataset_sources if isinstance(s, dict)}
        if samples_file in by_name:
            src_kind = by_name[samples_file].get("kind")
            if src_kind not in (None, "contributor_sample_sheet"):
                raise RouteCError(
                    f"manifest.sources[{samples_file!r}] must use kind='contributor_sample_sheet', got {src_kind!r}"
                )

    return {
        **spec,
        "provider": provider,
        "release": release,
        "species": species,
        "licence": licence,
        "samples_file": samples_file,
        "pseudobulk_agg": pb_agg,
    }


def fetch_route_c_resource(
    url: str,
    dest_path: str | Path,
    *,
    provider: str,
    expected_sha256: str | None = None,
    expected_bytes: int | None = None,
    max_bytes: int = MAX_STAGED_FILE_BYTES,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    timeout: float = 60.0,
    allow_loopback_http: bool = False,
) -> dict[str, Any]:
    """Fetch a remote Route C resource with host allowlist, pinned DNS, redirect guard, byte cap, and SHA-256."""
    validate_route_c_url(url, provider=provider, allow_loopback_http=allow_loopback_http)
    if expected_sha256 is not None and not _SHA256_HEX_RE.fullmatch(expected_sha256):
        raise RouteCError(f"expected_sha256 must be 64 lowercase hex characters, got {expected_sha256!r}")
    if expected_bytes is not None and (isinstance(expected_bytes, bool) or expected_bytes < 1):
        raise RouteCError(f"expected_bytes must be >= 1, got {expected_bytes!r}")
    if max_bytes <= 0 or max_bytes > MAX_STAGED_FILE_BYTES:
        raise RouteCError(f"max_bytes must be between 1 and {MAX_STAGED_FILE_BYTES}")
    if expected_bytes is not None and expected_bytes > max_bytes:
        raise UnsafeZipMemberError(
            f"Declared bytes ({expected_bytes}) exceeds hard cap of {max_bytes} bytes"
        )

    dest = Path(dest_path)
    assert_no_symlink_components(dest)
    if dest.exists():
        actual_sha, actual_size = _sha256_regular_file(dest)
        if actual_size > max_bytes:
            raise UnsafeZipMemberError(
                f"Existing staged file {dest} ({actual_size} bytes) exceeds cap of {max_bytes} bytes"
            )
        if expected_bytes is not None and actual_size != expected_bytes:
            raise ChecksumMismatchError(
                f"Existing staged file {dest} size mismatch: expected {expected_bytes}, got {actual_size}"
            )
        if expected_sha256 is not None and actual_sha != expected_sha256:
            raise ChecksumMismatchError(
                f"Existing staged file {dest} SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}"
            )
        return {
            "status": "already_staged",
            "url": url,
            "dest_path": str(dest),
            "sha256": actual_sha,
            "bytes": actual_size,
        }

    pinned_addrs: dict[tuple[str, int], list[Any]] = {}

    def _pin(target_url: str) -> None:
        validate_route_c_url(target_url, provider=provider, allow_loopback_http=allow_loopback_http)
        host, port, infos = _resolve_and_validate_host(target_url, allow_loopback_http=allow_loopback_http)
        pinned_addrs[(host, port)] = infos

    class _RouteCRedirectGuard(urllib.request.HTTPRedirectHandler):
        max_redirections = max(max_redirects, 10) + 1

        def __init__(self) -> None:
            super().__init__()
            self._count = 0

        def http_error_302(self, req, fp, code, msg, headers):
            loc = headers.get("location") or headers.get("uri")
            if loc is not None:
                target = urljoin(req.full_url, loc.strip())
                try:
                    validate_route_c_url(target, provider=provider, allow_loopback_http=allow_loopback_http)
                except BaseException:
                    fp.close()
                    raise
            return super().http_error_302(req, fp, code, msg, headers)

        http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            self._count += 1
            if self._count > max_redirects:
                raise DataFetchError(f"Exceeded max redirects ({max_redirects}) fetching {req.full_url}")
            _pin(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise RouteCError(f"timeout must be a finite positive number, got {timeout!r}")

    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPHandler(pinned_addrs),
        _PinnedHTTPSHandler(pinned_addrs),
        _RouteCRedirectGuard(),
    )
    _pin(url)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"},
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".a4b_fetch_", dir=str(dest.parent))
    hasher = hashlib.sha256()
    total_bytes = 0
    try:
        with os.fdopen(fd, "wb") as fh, opener.open(req, timeout=timeout) as resp:
            clen = resp.headers.get("Content-Length")
            if clen is not None and clen.strip().isdigit() and int(clen.strip()) > max_bytes:
                raise UnsafeZipMemberError(
                    f"Remote Content-Length ({int(clen.strip())} bytes) exceeds cap of {max_bytes} bytes"
                )
            while True:
                chunk = resp.read(_CHUNK_BYTES)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > max_bytes:
                    raise UnsafeZipMemberError(
                        f"Remote response exceeded hard cap of {max_bytes} bytes"
                    )
                hasher.update(chunk)
                fh.write(chunk)
    except urllib.error.HTTPError as exc:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise DataFetchError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        if isinstance(exc.reason, DataFetchError):
            raise exc.reason from exc
        raise DataFetchError(f"Network error fetching {url}: {exc.reason}") from exc
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    actual_sha = hasher.hexdigest()
    try:
        if expected_bytes is not None and total_bytes != expected_bytes:
            raise ChecksumMismatchError(
                f"Remote byte size mismatch for {url}: expected {expected_bytes}, got {total_bytes}"
            )
        if expected_sha256 is not None and actual_sha != expected_sha256:
            raise ChecksumMismatchError(
                f"Remote SHA-256 mismatch for {url}: expected {expected_sha256}, got {actual_sha}"
            )
        os.chmod(tmp_name, 0o644)
        if dest.is_symlink() or (dest.exists() and not stat.S_ISREG(dest.lstat().st_mode)):
            raise UnsafeZipMemberError(f"Refusing non-regular destination file: {dest}")
        os.replace(tmp_name, dest)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return {
        "status": "fetched",
        "url": url,
        "dest_path": str(dest),
        "sha256": actual_sha,
        "bytes": total_bytes,
    }


def _resolve_safe_subpath(base_dir: Path, rel_path: str, label: str) -> Path:
    validate_safe_relative_name(rel_path, label)
    cur = base_dir
    for part in rel_path.split("/"):
        cur = cur / part
        if cur.is_symlink():
            raise RouteCError(f"Refusing symlink in {label}: {cur}")
    base_resolved = base_dir.resolve()
    target_resolved = cur.resolve()
    if base_resolved not in target_resolved.parents and target_resolved != base_resolved:
        raise RouteCError(f"Path traversal blocked for {label}: {rel_path!r}")
    return target_resolved


def _resolve_resource_path(
    ddir: Path,
    in_dir: Path,
    spec: dict[str, Any],
    resource_path: str | Path | None,
    *,
    max_bytes: int,
    timeout: float,
    allow_loopback_http: bool,
    input_dir_explicit: bool = True,
) -> tuple[Path | None, dict[str, Any] | None]:
    """Resolve and verify local/remote Route C resource file path."""
    if resource_path is not None:
        cand = Path(resource_path)
        assert_no_symlink_components(cand)
        resolved = cand.resolve()
        st = check_regular_file(resolved, label="route_c resource_path")
        if st.st_size > max_bytes:
            raise UnsafeZipMemberError(
                f"Resource file {resolved} ({st.st_size} bytes) exceeds cap of {max_bytes} bytes"
            )
        actual_sha, actual_size = _sha256_regular_file(resolved)
        if spec.get("bytes") is not None and actual_size != spec["bytes"]:
            raise ChecksumMismatchError(
                f"Resource size mismatch: expected {spec['bytes']}, got {actual_size}"
            )
        if spec.get("sha256") is not None and actual_sha != spec["sha256"]:
            raise ChecksumMismatchError(
                f"Resource SHA-256 mismatch: expected {spec['sha256']}, got {actual_sha}"
            )
        return resolved, {"sha256": actual_sha, "bytes": actual_size, "path": str(resolved)}

    local_rel = spec.get("local_cache_path")
    if local_rel is not None:
        assert_no_symlink_components(in_dir)
        in_dir_res = in_dir.resolve() if in_dir.exists() else in_dir
        cand_in = _resolve_safe_subpath(in_dir_res, local_rel, "route_c.local_cache_path")
        cand_ds = _resolve_safe_subpath(ddir, local_rel, "route_c.local_cache_path")
        chosen = cand_in if cand_in.exists() else (cand_ds if cand_ds.exists() else None)
        if chosen is not None:
            st = check_regular_file(chosen, label="route_c.local_cache_path")
            if st.st_size > max_bytes:
                raise UnsafeZipMemberError(
                    f"Resource file {chosen} ({st.st_size} bytes) exceeds cap of {max_bytes} bytes"
                )
            actual_sha, actual_size = _sha256_regular_file(chosen)
            if spec.get("bytes") is not None and actual_size != spec["bytes"]:
                raise ChecksumMismatchError(
                    f"Resource size mismatch for {local_rel}: expected {spec['bytes']}, got {actual_size}"
                )
            if spec.get("sha256") is not None and actual_sha != spec["sha256"]:
                raise ChecksumMismatchError(
                    f"Resource SHA-256 mismatch for {local_rel}: expected {spec['sha256']}, got {actual_sha}"
                )
            return chosen, {"sha256": actual_sha, "bytes": actual_size, "path": str(chosen)}

    source_url = spec.get("source_url")
    if source_url is not None:
        if not input_dir_explicit:
            raise RouteCError(
                "Fetching remote route_c.source_url requires an explicit --input-dir staging directory "
                "(refusing to write downloaded files into dataset fixtures/)"
            )
        assert_no_symlink_components(in_dir)
        in_dir.mkdir(parents=True, exist_ok=True)
        dest_rel = local_rel or Path(urlparse(source_url).path).name or f"{spec['provider']}_resource"
        dest = _resolve_safe_subpath(in_dir.resolve(), dest_rel, "route_c staged resource")
        fetch_meta = fetch_route_c_resource(
            source_url,
            dest,
            provider=spec["provider"],
            expected_sha256=spec.get("sha256"),
            expected_bytes=spec.get("bytes"),
            max_bytes=max_bytes,
            timeout=timeout,
            allow_loopback_http=allow_loopback_http,
        )
        return Path(fetch_meta["dest_path"]), fetch_meta

    if local_rel is not None:
        raise FileNotFoundError(
            f"Route C local_cache_path {local_rel!r} not found in {in_dir} or {ddir}"
        )
    return None, None


def _load_samples_tsv(
    ddir: Path,
    samples_file: str,
    *,
    provider: str,
    sample_id_column: str | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Read and validate samples.tsv, returning (samples_df, lookup_keys)."""
    sample_path = _resolve_safe_subpath(ddir, samples_file, "route_c.samples_file")
    assert_no_symlink_components(sample_path)
    raw = read_regular_file(
        sample_path,
        max_bytes=MAX_COMMITTED_SAMPLE_SHEET_BYTES,
        label=samples_file,
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RouteCError(f"{samples_file} is not valid UTF-8: {exc}") from exc
    if not text.strip():
        raise RouteCError(f"{samples_file} is empty")
    df = pd.read_csv(io.StringIO(text), sep="\t", dtype=str)
    for col in ("sample_id", "replicate_unit_id"):
        if col not in df.columns:
            raise RouteCError(f"{samples_file} missing required column {col!r}")
        if df[col].isna().any():
            raise RouteCError(f"{samples_file} contains empty {col} values")
    df["sample_id"] = df["sample_id"].astype(str).str.strip()
    df["replicate_unit_id"] = df["replicate_unit_id"].astype(str).str.strip()
    if (df["sample_id"] == "").any():
        raise RouteCError(f"{samples_file} contains empty sample_id values")
    if (df["replicate_unit_id"] == "").any():
        raise RouteCError(f"{samples_file} contains empty replicate_unit_id values")
    if df["sample_id"].duplicated().any():
        dups = sorted(df.loc[df["sample_id"].duplicated(), "sample_id"].unique())
        raise RouteCError(f"{samples_file} contains duplicate sample_id values: {dups[:5]}")

    def _clean_cell(val: Any) -> str:
        if val is None or pd.isna(val):
            return ""
        return str(val).strip()

    if sample_id_column is not None:
        if sample_id_column not in df.columns:
            raise RouteCError(
                f"{samples_file} missing declared sample_id_column {sample_id_column!r}"
            )
        keys = [_clean_cell(v) for v in df[sample_id_column].tolist()]
        if any(not k for k in keys):
            raise RouteCError(
                f"{samples_file} has empty values in sample_id_column {sample_id_column!r}"
            )
    else:
        col_lookup = {c.lower(): c for c in df.columns}
        candidates = [col_lookup[c] for c in _LOOKUP_PRIORITY[provider] if c in col_lookup]
        if not candidates:
            candidates = ["sample_id"]
        keys = []
        for idx in range(len(df)):
            found = ""
            for col in candidates:
                val = _clean_cell(df.iloc[idx][col])
                if val:
                    found = val
                    break
            if not found:
                raise RouteCError(
                    f"{samples_file} row {idx} (sample_id={df.iloc[idx]['sample_id']!r}) has no lookup ID"
                )
            keys.append(found)

    seen_keys: dict[str, str] = {}
    dup_details: list[str] = []
    for idx, lkey in enumerate(keys):
        sid = str(df.iloc[idx]["sample_id"])
        if lkey in seen_keys:
            dup_details.append(f"{lkey!r} (samples {seen_keys[lkey]!r}, {sid!r})")
        else:
            seen_keys[lkey] = sid
    if dup_details:
        raise RouteCError(
            f"{samples_file} contains duplicate lookup ID(s): {'; '.join(dup_details[:5])}"
        )
    return df, keys


def _read_bounded_stream_bytes(path: Path, *, max_bytes: int) -> bytes:
    """Read plain or gzipped regular file with strict decompressed byte ceiling."""
    raw = read_regular_file(path, max_bytes=max_bytes, label=path.name)
    if raw[:2] != b"\x1f\x8b" and not path.name.endswith(".gz"):
        return raw
    out = bytearray()
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as gz:
        while True:
            chunk = gz.read(_CHUNK_BYTES)
            if not chunk:
                break
            out.extend(chunk)
            if len(out) > max_bytes:
                raise UnsafeZipMemberError(
                    f"Decompressed {path.name} exceeds hard cap of {max_bytes} bytes"
                )
    return bytes(out)


def _check_embedded_metadata(
    spec: dict[str, Any],
    *,
    embedded_licence: str | None = None,
    embedded_release: str | None = None,
    embedded_species: str | None = None,
    embedded_accession: str | None = None,
    source_label: str = "shared resource",
) -> None:
    if embedded_licence is not None:
        norm_lic = validate_route_c_licence(
            embedded_licence, label=f"{source_label} licence"
        )
        if norm_lic != spec["licence"]:
            raise RouteCLicenseError(
                f"{source_label} licence {norm_lic!r} disagrees with manifest route_c.licence {spec['licence']!r}"
            )
    if embedded_release is not None:
        if not _releases_match(spec["release"], embedded_release, spec["provider"]):
            raise RouteCReleaseError(
                f"{source_label} release {embedded_release!r} disagrees with pinned route_c.release {spec['release']!r}"
            )
    if embedded_species is not None:
        norm_sp = normalize_route_c_species(embedded_species, expected_taxon=spec["species"])
        if norm_sp != spec["species"]:
            raise RouteCError(
                f"{source_label} species {embedded_species!r} disagrees with route_c.species {spec['species']!r}"
            )
    if embedded_accession is not None and spec.get("study_accession"):
        if embedded_accession.strip() != spec["study_accession"]:
            raise RouteCError(
                f"{source_label} study_accession {embedded_accession!r} disagrees with manifest {spec['study_accession']!r}"
            )


def _decode_str_array(arr: Any, *, max_bytes: int | None = None, label: str = "HDF5 string array") -> list[str]:
    out: list[str] = []
    total = 0
    for item in arr:
        if isinstance(item, (bytes, np.bytes_)):
            total += len(item)
            if max_bytes is not None and total > max_bytes:
                raise UnsafeZipMemberError(f"{label} decoded size exceeds hard cap of {max_bytes} bytes")
            out.append(item.decode("utf-8"))
        else:
            s = str(item)
            total += len(s.encode("utf-8"))
            if max_bytes is not None and total > max_bytes:
                raise UnsafeZipMemberError(f"{label} decoded size exceeds hard cap of {max_bytes} bytes")
            out.append(s)
    return out


def _validate_hdf5_file_safety(fh: Any, h5py: Any, label: str, *, max_bytes: int) -> None:
    """Refuse HDF5 SoftLink, ExternalLink, external dataset storage, virtual datasets, and decompression bombs."""
    link_violations: list[str] = []

    def _visit_link(name: str, link: Any) -> None:
        if isinstance(link, h5py.SoftLink):
            link_violations.append(f"SoftLink at {name!r} -> {link.path!r}")
        elif isinstance(link, h5py.ExternalLink):
            link_violations.append(f"ExternalLink at {name!r} -> {link.filename!r}:{link.path!r}")

    fh.visititems_links(_visit_link)
    if link_violations:
        raise RouteCError(f"Refusing unsafe HDF5 link(s) in {label}: {'; '.join(link_violations[:5])}")

    storage_violations: list[str] = []
    total_logical_bytes = 0

    def _visit_obj(name: str, obj: Any) -> None:
        nonlocal total_logical_bytes
        if isinstance(obj, h5py.Dataset):
            if getattr(obj, "external", None):
                storage_violations.append(f"external storage on dataset {name!r}")
            if getattr(obj, "is_virtual", False):
                storage_violations.append(f"virtual dataset at {name!r}")
            itemsize = int(getattr(obj.dtype, "itemsize", 0) or 0)
            total_logical_bytes += int(obj.size) * itemsize

    fh.visititems(_visit_obj)
    if storage_violations:
        raise RouteCError(f"Refusing unsafe HDF5 dataset(s) in {label}: {'; '.join(storage_violations[:5])}")
    if total_logical_bytes > max_bytes:
        raise UnsafeZipMemberError(
            f"HDF5 {label} uncompressed dataset size ({total_logical_bytes} bytes) exceeds cap of {max_bytes} bytes"
        )


def _extract_recount3(
    resource_path: Path,
    spec: dict[str, Any],
    lookup_keys: list[str],
    *,
    max_bytes: int,
) -> tuple[list[str], dict[str, np.ndarray], dict[str, Any]]:
    """Extract matched sample columns from a recount3 TSV / TSV.GZ counts matrix."""
    payload = _read_bounded_stream_bytes(resource_path, max_bytes=max_bytes)
    text = payload.decode("utf-8")
    lines = text.splitlines()
    meta: dict[str, str] = {}
    data_start = 0
    for idx, line in enumerate(lines):
        if line.startswith("#"):
            hdr = line.lstrip("#").strip()
            if ":" in hdr:
                k, _, v = hdr.partition(":")
                meta[k.strip().lower()] = v.strip()
            elif "=" in hdr:
                k, _, v = hdr.partition("=")
                meta[k.strip().lower()] = v.strip()
            data_start = idx + 1
        elif line.strip():
            data_start = idx
            break
    else:
        raise RouteCError(f"recount3 matrix {resource_path.name} contains no tabular rows")

    _check_embedded_metadata(
        spec,
        embedded_licence=meta.get("licence") or meta.get("license"),
        embedded_release=meta.get("release") or meta.get("version"),
        embedded_species=meta.get("species") or meta.get("taxon"),
        embedded_accession=meta.get("study_accession") or meta.get("study"),
        source_label=f"recount3 ({resource_path.name})",
    )

    body = "\n".join(lines[data_start:])
    sep = "," if resource_path.name.endswith((".csv", ".csv.gz")) else "\t"
    reader = csv.reader(io.StringIO(body), delimiter=sep)
    header = next(reader, None)
    if not header or len(header) < 2:
        raise RouteCError(f"recount3 matrix {resource_path.name} missing header columns")

    col_idx: dict[str, int] = {}
    for pos, cname in enumerate(header[1:], start=1):
        key = cname.strip()
        if key not in col_idx:
            col_idx[key] = pos

    wanted_unique = [k for k in dict.fromkeys(lookup_keys) if k in col_idx]
    if not wanted_unique:
        return [], {}, meta

    use_positions = [col_idx[k] for k in wanted_unique]
    gene_ids: list[str] = []
    cols: list[list[float]] = [[] for _ in wanted_unique]
    for row in reader:
        if not row or not row[0].strip():
            continue
        gene_ids.append(row[0].strip())
        for slot, pos in enumerate(use_positions):
            if pos >= len(row):
                raise RouteCError(f"recount3 matrix {resource_path.name} has truncated row for {row[0]!r}")
            cols[slot].append(float(row[pos]))

    extracted = {
        k: np.asarray(vals, dtype=float) for k, vals in zip(wanted_unique, cols)
    }
    return gene_ids, extracted, meta


def _import_h5py():
    try:
        return importlib.import_module("h5py")
    except ModuleNotFoundError as exc:
        raise RouteCDependencyError(
            "h5py is required to read HDF5 (.h5) Route C resources; install with 'pip install h5py'"
        ) from exc


def _decode_attr(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, (bytes, np.bytes_)):
        return val.decode("utf-8")
    if isinstance(val, np.ndarray) and val.size == 1:
        return _decode_attr(val.flat[0])
    return str(val)


def _extract_archs4(
    resource_path: Path,
    spec: dict[str, Any],
    lookup_keys: list[str],
    *,
    max_bytes: int,
) -> tuple[list[str], dict[str, np.ndarray], dict[str, Any]]:
    """Extract matched samples from an ARCHS4 HDF5 (or pre-sliced TSV/TSV.GZ) resource."""
    if resource_path.name.endswith((".tsv", ".tsv.gz", ".csv", ".csv.gz")):
        return _extract_recount3(resource_path, spec, lookup_keys, max_bytes=max_bytes)

    h5py = _import_h5py()
    assert_no_symlink_components(resource_path)
    st = check_regular_file(resource_path, label=resource_path.name)
    if st.st_size > max_bytes:
        raise UnsafeZipMemberError(
            f"ARCHS4 file {resource_path.name} ({st.st_size} bytes) exceeds cap of {max_bytes} bytes"
        )

    with h5py.File(resource_path, "r") as fh:
        _validate_hdf5_file_safety(fh, h5py, resource_path.name, max_bytes=max_bytes)
        attrs = dict(fh.attrs)
        info_grp = fh.get("meta/info")
        info_attrs = {k: _decode_attr(info_grp[k][()]) for k in info_grp.keys()} if isinstance(info_grp, h5py.Group) else {}

        emb_lic = _decode_attr(attrs.get("licence") or attrs.get("license")) or info_attrs.get("licence") or info_attrs.get("license")
        emb_rel = (
            _decode_attr(attrs.get("release") or attrs.get("version"))
            or info_attrs.get("version")
            or info_attrs.get("release")
            or info_attrs.get("creation-date")
        )
        emb_sp = _decode_attr(attrs.get("species") or attrs.get("organism")) or info_attrs.get("species")
        _check_embedded_metadata(
            spec,
            embedded_licence=emb_lic,
            embedded_release=emb_rel,
            embedded_species=emb_sp,
            source_label=f"archs4 ({resource_path.name})",
        )

        if "data/expression" not in fh:
            raise RouteCError(f"ARCHS4 HDF5 {resource_path.name} missing '/data/expression'")
        expr_ds = fh["data/expression"]

        sample_grp = fh.get("meta/samples")
        if not isinstance(sample_grp, h5py.Group):
            raise RouteCError(f"ARCHS4 HDF5 {resource_path.name} missing '/meta/samples'")
        sample_ds_name = next(
            (k for k in ("geo_accession", "sample_id", "srs", "accession") if k in sample_grp),
            None,
        )
        if sample_ds_name is None:
            raise RouteCError(
                f"ARCHS4 HDF5 {resource_path.name} '/meta/samples' missing geo_accession/sample_id"
            )
        sample_ids_all = _decode_str_array(
            sample_grp[sample_ds_name][:], max_bytes=max_bytes, label=f"{resource_path.name}:/meta/samples/{sample_ds_name}"
        )
        sample_pos = {sid: idx for idx, sid in enumerate(sample_ids_all)}

        gene_grp = fh.get("meta/genes")
        if not isinstance(gene_grp, h5py.Group):
            raise RouteCError(f"ARCHS4 HDF5 {resource_path.name} missing '/meta/genes'")
        gene_type_pref = spec.get("gene_id_type")
        gene_candidates = (
            (gene_type_pref,) if gene_type_pref else ("ensembl_gene_id", "ensembl", "symbol", "genes")
        )
        gene_ds_name = next((k for k in gene_candidates if k in gene_grp), None)
        if gene_ds_name is None:
            raise RouteCError(
                f"ARCHS4 HDF5 {resource_path.name} '/meta/genes' missing {list(gene_candidates)}"
            )
        gene_ids = _decode_str_array(
            gene_grp[gene_ds_name][:], max_bytes=max_bytes, label=f"{resource_path.name}:/meta/genes/{gene_ds_name}"
        )

        wanted = [k for k in dict.fromkeys(lookup_keys) if k in sample_pos]
        if not wanted:
            return [], {}, {"n_total_samples": len(sample_ids_all)}

        if "series_id" in sample_grp and spec.get("study_accession"):
            series_all = _decode_str_array(
                sample_grp["series_id"][:], max_bytes=max_bytes, label=f"{resource_path.name}:/meta/samples/series_id"
            )
            expected_gse = spec["study_accession"]
            for k in wanted:
                tokens = {tok.strip() for tok in series_all[sample_pos[k]].split(",") if tok.strip()}
                if expected_gse not in tokens:
                    raise RouteCError(
                        f"ARCHS4 sample {k!r} belongs to series {sorted(tokens)}, expected {expected_gse!r}"
                    )

        idx_pairs = sorted((sample_pos[k], k) for k in wanted)
        sorted_indices = [p[0] for p in idx_pairs]
        sorted_keys = [p[1] for p in idx_pairs]

        shape = expr_ds.shape
        n_genes = len(gene_ids)
        n_samples_all = len(sample_ids_all)
        orientation = _decode_attr(expr_ds.attrs.get("orientation") or attrs.get("orientation"))
        if orientation == "samples_by_genes" or (shape == (n_samples_all, n_genes) and n_genes != n_samples_all):
            sub_arr = np.asarray(expr_ds[sorted_indices, :], dtype=float).T
        elif orientation == "genes_by_samples" or shape == (n_genes, n_samples_all):
            sub_arr = np.asarray(expr_ds[:, sorted_indices], dtype=float)
        else:
            raise RouteCError(
                f"ARCHS4 expression shape {shape} incompatible with ({n_genes} genes, {n_samples_all} samples)"
            )

        extracted = {k: sub_arr[:, i] for i, k in enumerate(sorted_keys)}
        return gene_ids, extracted, {"n_total_samples": n_samples_all, "gene_field": gene_ds_name}


def _read_h5_obs_column(obs_grp: Any, col_name: str, h5py: Any, *, max_bytes: int | None = None) -> list[str | None]:
    obj = obs_grp[col_name]
    if isinstance(obj, h5py.Group) and "categories" in obj and "codes" in obj:
        cats = _decode_str_array(obj["categories"][:], max_bytes=max_bytes, label=f"obs/{col_name}/categories")
        codes = np.asarray(obj["codes"][:], dtype=np.int64)
        return [cats[c] if 0 <= c < len(cats) else None for c in codes]
    return [s if s != "" else None for s in _decode_str_array(obj[:], max_bytes=max_bytes, label=f"obs/{col_name}")]


def _extract_cellxgene_h5(
    resource_path: Path,
    spec: dict[str, Any],
    lookup_keys: list[str],
    *,
    max_bytes: int,
) -> tuple[list[str], dict[str, np.ndarray], dict[str, Any]]:
    """Extract pseudobulk sums/means from an Anndata-free CellxGene HDF5 slice."""
    h5py = _import_h5py()
    assert_no_symlink_components(resource_path)
    st = check_regular_file(resource_path, label=resource_path.name)
    if st.st_size > max_bytes:
        raise UnsafeZipMemberError(
            f"CELLxGENE HDF5 {resource_path.name} ({st.st_size} bytes) exceeds cap of {max_bytes} bytes"
        )

    agg_mode = spec.get("pseudobulk_agg", "sum")
    with h5py.File(resource_path, "r") as fh:
        _validate_hdf5_file_safety(fh, h5py, resource_path.name, max_bytes=max_bytes)
        attrs = dict(fh.attrs)
        uns = fh.get("uns")
        uns_meta = (
            {k: _decode_attr(uns[k][()]) for k in uns.keys() if isinstance(uns[k], h5py.Dataset)}
            if isinstance(uns, h5py.Group)
            else {}
        )
        _check_embedded_metadata(
            spec,
            embedded_licence=_decode_attr(attrs.get("licence") or attrs.get("license"))
            or uns_meta.get("licence")
            or uns_meta.get("license"),
            embedded_release=_decode_attr(attrs.get("census_version") or attrs.get("release"))
            or uns_meta.get("census_version")
            or uns_meta.get("release"),
            embedded_species=_decode_attr(attrs.get("species") or attrs.get("organism"))
            or uns_meta.get("species"),
            source_label=f"cellxgene_census ({resource_path.name})",
        )

        if "obs" not in fh or "var" not in fh or "X" not in fh:
            raise RouteCError(
                f"CELLxGENE HDF5 {resource_path.name} must contain '/X', '/obs', and '/var'"
            )
        obs_grp = fh["obs"]
        var_grp = fh["var"]

        gene_pref = spec.get("gene_id_type")
        var_candidates = (gene_pref,) if gene_pref else ("feature_id", "ensembl_id", "gene_id", "feature_name", "_index")
        var_col = next((c for c in var_candidates if c in var_grp), None)
        if var_col is None:
            raise RouteCError(f"CELLxGENE HDF5 '/var' missing feature ID column {list(var_candidates)}")
        gene_ids = [s or "" for s in _read_h5_obs_column(var_grp, var_col, h5py, max_bytes=max_bytes)]
        n_genes = len(gene_ids)

        obs_col_pref = spec.get("sample_id_column")
        obs_candidates = (obs_col_pref,) if obs_col_pref else ("donor_id", "sample_id", "donor", "_index")
        obs_col = next((c for c in obs_candidates if c in obs_grp), None)
        if obs_col is None:
            raise RouteCError(f"CELLxGENE HDF5 '/obs' missing donor/sample column {list(obs_candidates)}")
        cell_keys = _read_h5_obs_column(obs_grp, obs_col, h5py, max_bytes=max_bytes)
        n_cells = len(cell_keys)

        keep_mask = np.ones(n_cells, dtype=bool)
        for filter_key in ("collection_id", "dataset_id", "study_accession"):
            expected_val = spec.get(filter_key)
            if not expected_val:
                continue
            if filter_key not in obs_grp:
                raise RouteCError(
                    f"CELLxGENE HDF5 {resource_path.name} '/obs' missing declared filter column {filter_key!r}"
                )
            obs_vals = _read_h5_obs_column(obs_grp, filter_key, h5py, max_bytes=max_bytes)
            col_mask = np.array([v == expected_val for v in obs_vals], dtype=bool)
            if not col_mask.any():
                raise RouteCError(
                    f"CELLxGENE HDF5 {resource_path.name} has 0 cells matching {filter_key}={expected_val!r}"
                )
            keep_mask &= col_mask

        wanted_set = set(lookup_keys)
        key_to_cells: dict[str, list[int]] = {}
        for idx, (ok, ckey) in enumerate(zip(keep_mask, cell_keys)):
            if ok and ckey in wanted_set:
                key_to_cells.setdefault(ckey, []).append(idx)

        if not key_to_cells:
            return [], {}, {"n_cells": n_cells}

        x_obj = fh["X"]
        extracted_sums: dict[str, np.ndarray] = {
            k: np.zeros(n_genes, dtype=float) for k in key_to_cells
        }
        cell_to_key: dict[int, str] = {
            cell_idx: k for k, cell_list in key_to_cells.items() for cell_idx in cell_list
        }

        if isinstance(x_obj, h5py.Dataset):
            if x_obj.shape != (n_cells, n_genes):
                raise RouteCError(
                    f"CELLxGENE dense /X shape {x_obj.shape} != expected ({n_cells}, {n_genes})"
                )
            for k, cell_list in key_to_cells.items():
                sorted_cells = sorted(cell_list)
                block = np.asarray(x_obj[sorted_cells, :], dtype=float)
                extracted_sums[k] = block.sum(axis=0)
        elif isinstance(x_obj, h5py.Group):
            for req in ("data", "indices", "indptr"):
                if req not in x_obj:
                    raise RouteCError(f"CELLxGENE sparse /X group missing {req!r}")
            enc = _decode_attr(x_obj.attrs.get("encoding-type"))
            indptr = np.asarray(x_obj["indptr"][:], dtype=np.int64)
            is_csr = enc == "csr_matrix" or (enc is None and len(indptr) == n_cells + 1)
            is_csc = enc == "csc_matrix" or (enc is None and len(indptr) == n_genes + 1)
            data_ds = x_obj["data"]
            indices_ds = x_obj["indices"]
            if is_csr:
                for cell_idx in sorted(cell_to_key):
                    start, end = int(indptr[cell_idx]), int(indptr[cell_idx + 1])
                    if end > start:
                        g_idx = np.asarray(indices_ds[start:end], dtype=np.int64)
                        vals = np.asarray(data_ds[start:end], dtype=float)
                        np.add.at(extracted_sums[cell_to_key[cell_idx]], g_idx, vals)
            elif is_csc:
                for g_idx in range(n_genes):
                    start, end = int(indptr[g_idx]), int(indptr[g_idx + 1])
                    if end <= start:
                        continue
                    c_idx = np.asarray(indices_ds[start:end], dtype=np.int64)
                    vals = np.asarray(data_ds[start:end], dtype=float)
                    for ci, val in zip(c_idx.tolist(), vals.tolist()):
                        owner = cell_to_key.get(ci)
                        if owner is not None:
                            extracted_sums[owner][g_idx] += val
            else:
                raise RouteCError(f"Unsupported CELLxGENE sparse /X encoding {enc!r}")
        else:
            raise RouteCError("Unsupported CELLxGENE /X HDF5 node type")

        if agg_mode == "mean":
            extracted = {k: arr / len(key_to_cells[k]) for k, arr in extracted_sums.items()}
        else:
            extracted = extracted_sums
        cell_counts = {k: len(v) for k, v in key_to_cells.items()}
        return gene_ids, extracted, {"n_cells": n_cells, "cell_counts": cell_counts}


def _extract_cellxgene_tabular(
    resource_path: Path,
    spec: dict[str, Any],
    lookup_keys: list[str],
    *,
    max_bytes: int,
) -> tuple[list[str], dict[str, np.ndarray], dict[str, Any]]:
    """Extract pseudobulk counts from a Parquet or TSV/CSV cellxgene slice."""
    assert_no_symlink_components(resource_path)
    st = check_regular_file(resource_path, label=resource_path.name)
    if st.st_size > max_bytes:
        raise UnsafeZipMemberError(
            f"CELLxGENE file {resource_path.name} ({st.st_size} bytes) exceeds cap of {max_bytes} bytes"
        )
    if resource_path.name.endswith(".parquet"):
        try:
            fd = os.open(resource_path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError as exc:
            raise RouteCError(f"Cannot safely open Parquet file {resource_path.name}: {exc}") from exc
        with os.fdopen(fd, "rb") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                raise RouteCError(f"Refusing non-regular Parquet file: {resource_path.name}")
            pf = pq.ParquetFile(fh)
            meta_bytes = sum(
                pf.metadata.row_group(idx).total_byte_size
                for idx in range(pf.metadata.num_row_groups)
            )
            if meta_bytes > max_bytes:
                raise UnsafeZipMemberError(
                    f"Parquet {resource_path.name} uncompressed size ({meta_bytes} bytes) exceeds cap of {max_bytes} bytes"
                )
            tables = []
            decompressed_bytes = 0
            for idx in range(pf.metadata.num_row_groups):
                tbl = pf.read_row_group(idx)
                decompressed_bytes += int(tbl.nbytes)
                if decompressed_bytes > max_bytes:
                    raise UnsafeZipMemberError(
                        f"Parquet {resource_path.name} decompressed size ({decompressed_bytes} bytes) exceeds cap of {max_bytes} bytes"
                    )
                tables.append(tbl)
            df = pa.concat_tables(tables).to_pandas() if tables else pf.schema_arrow.empty_table().to_pandas()
        if int(df.memory_usage(deep=True).sum()) > max_bytes:
            raise UnsafeZipMemberError(
                f"Parquet {resource_path.name} DataFrame memory exceeds cap of {max_bytes} bytes"
            )
    else:
        text = _read_bounded_stream_bytes(resource_path, max_bytes=max_bytes).decode("utf-8")
        sep = "," if resource_path.name.endswith((".csv", ".csv.gz")) else "\t"
        df = pd.read_csv(io.StringIO(text), sep=sep)

    obs_col_pref = spec.get("sample_id_column")
    if obs_col_pref is not None and obs_col_pref not in df.columns:
        raise RouteCError(f"CELLxGENE table {resource_path.name} missing declared sample_id_column {obs_col_pref!r}")
    donor_col = obs_col_pref or next((c for c in ("donor_id", "donor") if c in df.columns), None)
    if donor_col is None:
        return _extract_recount3(resource_path, spec, lookup_keys, max_bytes=max_bytes)

    for filter_key in ("collection_id", "dataset_id", "study_accession"):
        expected_val = spec.get(filter_key)
        if not expected_val:
            continue
        if filter_key not in df.columns:
            raise RouteCError(
                f"CELLxGENE table {resource_path.name} missing declared filter column {filter_key!r}"
            )
        df = df[df[filter_key].astype(str) == expected_val]
        if df.empty:
            raise RouteCError(
                f"CELLxGENE table {resource_path.name} has 0 rows matching {filter_key}={expected_val!r}"
            )

    if "licence" in df.columns:
        for lic_val in df["licence"].dropna().astype(str).unique():
            _check_embedded_metadata(spec, embedded_licence=lic_val, source_label=resource_path.name)
    if "license" in df.columns:
        for lic_val in df["license"].dropna().astype(str).unique():
            _check_embedded_metadata(spec, embedded_licence=lic_val, source_label=resource_path.name)

    meta_cols = {donor_col, "cell_id", "barcode", "collection_id", "dataset_id", "study_accession", "licence", "license", "release"}
    gene_cols = [c for c in df.columns if c not in meta_cols]
    if not gene_cols:
        raise RouteCError(f"CELLxGENE cell table {resource_path.name} has no gene columns")

    wanted_set = set(lookup_keys)
    sub = df[df[donor_col].astype(str).isin(wanted_set)]
    if sub.empty:
        return [], {}, {"n_cells": len(df)}

    agg_mode = spec.get("pseudobulk_agg", "sum")
    grouped = (
        sub.groupby(sub[donor_col].astype(str), sort=False)[gene_cols].sum()
        if agg_mode == "sum"
        else sub.groupby(sub[donor_col].astype(str), sort=False)[gene_cols].mean()
    )
    cell_counts = sub.groupby(sub[donor_col].astype(str), sort=False).size().to_dict()
    extracted = {
        str(k): grouped.loc[k].to_numpy(dtype=float) for k in grouped.index
    }
    return list(gene_cols), extracted, {"n_cells": len(df), "cell_counts": cell_counts}


def _extract_cellxgene_census(
    resource_path: Path | None,
    spec: dict[str, Any],
    lookup_keys: list[str],
    *,
    max_bytes: int,
    allow_live_census: bool = False,
) -> tuple[list[str], dict[str, np.ndarray], dict[str, Any]]:
    if resource_path is not None:
        if resource_path.name.endswith((".h5", ".h5ad")):
            return _extract_cellxgene_h5(resource_path, spec, lookup_keys, max_bytes=max_bytes)
        return _extract_cellxgene_tabular(resource_path, spec, lookup_keys, max_bytes=max_bytes)

    if not allow_live_census:
        raise RouteCError(
            "Live cellxgene_census queries are disabled by default (no host allowlist/DNS pinning/SHA-256); "
            "stage a SHA-256-pinned local slice or pass allow_live_census=True explicitly"
        )

    try:
        census_mod = importlib.import_module("cellxgene_census")
    except ModuleNotFoundError as exc:
        raise RouteCDependencyError(
            "No local_cache_path or source_url was staged for cellxgene_census, and optional "
            "package 'cellxgene_census' is not installed. Stage a local Census slice (.h5/.parquet/.tsv.gz) "
            "or install cellxgene-census."
        ) from exc

    species_name = "Homo sapiens" if spec["species"] == "NCBITaxon:9606" else "Mus musculus"
    donor_col = spec.get("sample_id_column") or "donor_id"
    filters = [f"{donor_col} in {list(dict.fromkeys(lookup_keys))!r}"]
    for filter_key in ("dataset_id", "collection_id"):
        if spec.get(filter_key):
            filters.append(f"{filter_key} == {spec[filter_key]!r}")
    if spec.get("study_accession") and not (spec.get("dataset_id") or spec.get("collection_id")):
        raise RouteCError(
            "Live cellxgene_census requires dataset_id or collection_id (study_accession alone cannot filter Census obs)"
        )
    value_filter = " and ".join(filters)
    census_ver = _split_release_token(spec["release"], "cellxgene_census")
    with census_mod.open_soma(census_version=census_ver) as census:
        adata = census_mod.get_anndata(
            census,
            organism=species_name,
            obs_value_filter=value_filter,
        )
    gene_ids = [str(g) for g in (adata.var["feature_id"] if "feature_id" in adata.var else adata.var_names)]
    donors = adata.obs[donor_col].astype(str).tolist()
    mat = adata.X.toarray() if hasattr(adata.X, "toarray") else np.asarray(adata.X, dtype=float)
    extracted: dict[str, np.ndarray] = {}
    cell_counts: dict[str, int] = {}
    for k in dict.fromkeys(lookup_keys):
        idx = [i for i, d in enumerate(donors) if d == k]
        if idx:
            cell_counts[k] = len(idx)
            arr = np.asarray(mat[idx, :], dtype=float)
            extracted[k] = arr.mean(axis=0) if spec.get("pseudobulk_agg") == "mean" else arr.sum(axis=0)
    return gene_ids, extracted, {"source": "live_cellxgene_census", "cell_counts": cell_counts}


def _check_regular_target_dir(out_dir: str | Path) -> Path:
    out_path = Path(out_dir)
    if out_path.is_symlink():
        raise RouteCError(f"Refusing output directory that is a symlink: {out_path}")
    if out_path.exists() and not out_path.is_dir():
        raise RouteCError(f"Output path is not a directory: {out_path}")
    return out_path


def write_exclusions_csv(
    out_dir: str | Path,
    exclusions: list[dict[str, str]],
    *,
    max_rows: int = MAX_EXCLUSIONS_CSV_ROWS,
    max_bytes: int = MAX_EXCLUSIONS_CSV_BYTES,
) -> Path:
    """Atomically write exclusions.csv listing every sample missing from the shared resource."""
    if len(exclusions) > max_rows:
        raise RouteCError(f"exclusions has {len(exclusions)} rows, exceeding cap of {max_rows}")
    out_path = _check_regular_target_dir(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    target = out_path / EXCLUSIONS_CSV_FILE
    if target.is_symlink():
        raise RouteCError(f"Refusing symlink {target}")
    if target.exists() and not stat.S_ISREG(target.lstat().st_mode):
        raise RouteCError(f"Refusing non-regular {target}")

    fd, tmp_name = tempfile.mkstemp(dir=out_path, prefix=f".{EXCLUSIONS_CSV_FILE}.")
    total_bytes = 0
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=list(EXCLUSIONS_CSV_COLUMNS), lineterminator="\n")

            def _flush() -> None:
                nonlocal total_bytes
                chunk = buf.getvalue()
                buf.seek(0)
                buf.truncate(0)
                total_bytes += len(chunk.encode("utf-8"))
                if total_bytes > max_bytes:
                    raise RouteCError(f"{EXCLUSIONS_CSV_FILE} exceeds byte cap of {max_bytes}")
                fh.write(chunk)

            writer.writeheader()
            _flush()
            for row in exclusions:
                writer.writerow(
                    {
                        col: sanitize_csv_cell(_CONTROL_CHARS_RE.sub(" ", str(row.get(col, ""))))
                        for col in EXCLUSIONS_CSV_COLUMNS
                    }
                )
                _flush()
        os.chmod(tmp_name, 0o644)
        if target.is_symlink():
            raise RouteCError(f"Refusing symlink {target}")
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return target


def remove_exclusions_csv(out_dir: str | Path) -> None:
    """Remove a stale regular exclusions.csv if present."""
    out_path = _check_regular_target_dir(out_dir)
    if not out_path.exists():
        return
    target = out_path / EXCLUSIONS_CSV_FILE
    if target.is_symlink():
        raise RouteCError(f"Refusing symlink {target}")
    if target.exists():
        if not stat.S_ISREG(target.lstat().st_mode):
            raise RouteCError(f"Refusing non-regular {target}")
        target.unlink()


def _check_contrast_replicate_minimums(
    ddir: Path,
    kept_samples_df: pd.DataFrame,
    exclusions: list[dict[str, str]],
) -> None:
    contrasts_dir = ddir / "contrasts"
    if not contrasts_dir.is_dir():
        return
    for cf in sorted(contrasts_dir.glob("*.yaml")):
        cdoc = yaml.safe_load(cf.read_text(encoding="utf-8"))
        cid = str(cdoc.get("contrast_id", cf.stem))
        vtype = str(cdoc.get("variable_type") or "two_group")
        gcol = cdoc.get("group_column")
        if vtype in ("two_group", "survival"):
            if not gcol or gcol not in kept_samples_df.columns:
                continue
            case_str = str(cdoc.get("case_value"))
            ref_str = str(cdoc.get("reference_value"))
            col_vals = kept_samples_df[gcol].astype(str)
            n_case = int(kept_samples_df.loc[col_vals == case_str, "replicate_unit_id"].nunique())
            n_ref = int(kept_samples_df.loc[col_vals == ref_str, "replicate_unit_id"].nunique())
            if n_case < MIN_REPLICATES_PER_LEVEL or n_ref < MIN_REPLICATES_PER_LEVEL:
                raise RouteCLowReplicatesError(
                    f"Contrast '{cid}' dropped below MIN_REPLICATES_PER_LEVEL={MIN_REPLICATES_PER_LEVEL} "
                    f"after excluding {len(exclusions)} sample(s) missing from shared resource "
                    f"(remaining replicate units: case={n_case}, reference={n_ref})"
                )
        elif vtype == "multi_level":
            levels = cdoc.get("levels") or []
            if not gcol or gcol not in kept_samples_df.columns or not levels:
                continue
            col_vals = kept_samples_df[gcol].astype(str)
            for lvl in levels:
                n_lvl = int(kept_samples_df.loc[col_vals == str(lvl), "replicate_unit_id"].nunique())
                if n_lvl < MIN_REPLICATES_PER_LEVEL:
                    raise RouteCLowReplicatesError(
                        f"Contrast '{cid}' level {lvl!r} dropped below MIN_REPLICATES_PER_LEVEL={MIN_REPLICATES_PER_LEVEL} "
                        f"after excluding {len(exclusions)} sample(s) (remaining={n_lvl})"
                    )
        else:
            n_rep = int(kept_samples_df["replicate_unit_id"].nunique())
            if n_rep < MIN_REPLICATES_PER_LEVEL:
                raise RouteCLowReplicatesError(
                    f"Contrast '{cid}' dropped below MIN_REPLICATES_PER_LEVEL={MIN_REPLICATES_PER_LEVEL} "
                    f"after excluding {len(exclusions)} sample(s) (remaining={n_rep})"
                )


def _build_matrix_dataframe(
    gene_ids: list[str],
    kept_samples_df: pd.DataFrame,
    kept_keys: list[str],
    extracted_by_key: dict[str, np.ndarray],
    *,
    taxon: str,
    declared_scale: str,
    repo_root: Path,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    if not gene_ids:
        raise RouteCError("Shared resource returned 0 features")
    raw_clean = [str(g).strip() for g in gene_ids]
    if any(not g for g in raw_clean):
        raise RouteCError("Shared resource contains empty feature identifier")

    mapping, mapping_rate = map_features(raw_clean, taxon, repo_root=repo_root, keep_unmapped=True)
    mapped_index = [mapping[g] for g in raw_clean]
    sample_cols = list(kept_samples_df["sample_id"])
    data = np.column_stack([extracted_by_key[k] for k in kept_keys])
    mat_df = pd.DataFrame(data, index=pd.Index(mapped_index, name="feature_id"), columns=sample_cols)
    if mat_df.index.duplicated().any():
        mat_df = (
            mat_df.groupby(level=0, sort=False).sum()
            if declared_scale == "raw_counts"
            else mat_df.groupby(level=0, sort=False).mean()
        )
    return mat_df, {
        "n_raw_features": len(raw_clean),
        "n_features": len(mat_df),
        "feature_mapping_rate": round(mapping_rate, 4),
    }


def compute_route_c_exclusions(
    dataset_dir: str | Path,
    manifest: Mapping[str, Any],
    kept_samples_df: pd.DataFrame,
) -> tuple[list[dict[str, str]], int]:
    """Compute missing-sample exclusions strictly from committed samples.tsv minus kept_samples_df."""
    ddir = Path(dataset_dir)
    spec = manifest["route_c"]
    provider = str(spec["provider"])
    samples_df_all, lookup_keys = _load_samples_tsv(
        ddir,
        spec.get("samples_file", "samples.tsv"),
        provider=provider,
        sample_id_column=spec.get("sample_id_column"),
    )
    kept_ids = {str(sid) for sid in kept_samples_df["sample_id"]}
    dataset_id = str(manifest["dataset_id"])
    exclusions: list[dict[str, str]] = []
    for pos, lkey in enumerate(lookup_keys):
        row = samples_df_all.iloc[pos]
        sid = str(row["sample_id"])
        if sid not in kept_ids:
            exclusions.append(
                {
                    "dataset_id": dataset_id,
                    "sample_id": sid,
                    "lookup_id": lkey,
                    "replicate_unit_id": str(row["replicate_unit_id"]),
                    "provider": provider,
                    "reason": MISSING_SAMPLE_REASON,
                }
            )
    return exclusions, len(samples_df_all)


def extract_route_c_dataset(
    dataset_dir: str | Path,
    *,
    input_dir: str | Path | None = None,
    resource_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    repo_root: Path | None = None,
    max_bytes: int = MAX_STAGED_FILE_BYTES,
    timeout: float = 60.0,
    allow_loopback_http: bool = False,
    allow_live_census: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """Extract a Route C dataset into (samples_df, matrix_df, provenance_record) without running parse.py."""
    raw_ddir = Path(dataset_dir)
    assert_no_symlink_components(raw_ddir)
    ddir = raw_ddir.resolve()
    if (ddir / "parse.py").exists() or (ddir / "parse.py").is_symlink():
        raise RouteCError("Route C dataset must not contain parse.py (untrusted contributor code is forbidden)")

    manifest_path = ddir / "manifest.yaml"
    manifest_raw = read_regular_file(manifest_path, max_bytes=MAX_COMMITTED_SAMPLE_SHEET_BYTES, label="manifest.yaml")
    manifest = yaml.safe_load(manifest_raw.decode("utf-8"))
    if not isinstance(manifest, dict) or "route_c" not in manifest:
        raise RouteCError(f"manifest.yaml in {ddir} does not declare 'route_c'")
    if "parser" in manifest:
        raise RouteCError("manifest.yaml must not declare 'parser' alongside 'route_c'")

    root = find_repo_root(repo_root or ddir)
    spec = validate_route_c_spec(
        manifest["route_c"],
        taxon=manifest.get("taxon"),
        dataset_sources=manifest.get("sources"),
        allow_loopback_http=allow_loopback_http,
        allow_live_census=allow_live_census,
    )
    raw_in_dir = Path(input_dir) if input_dir is not None else (ddir / "fixtures")
    assert_no_symlink_components(raw_in_dir)
    in_dir = raw_in_dir.resolve() if raw_in_dir.exists() else raw_in_dir

    resolved_resource, resource_meta = _resolve_resource_path(
        ddir,
        in_dir,
        spec,
        resource_path,
        max_bytes=max_bytes,
        timeout=timeout,
        allow_loopback_http=allow_loopback_http,
        input_dir_explicit=(input_dir is not None),
    )
    samples_df_all, lookup_keys = _load_samples_tsv(
        ddir,
        spec["samples_file"],
        provider=spec["provider"],
        sample_id_column=spec.get("sample_id_column"),
    )

    provider = spec["provider"]
    if provider == "recount3":
        if resolved_resource is None:
            raise RouteCError("recount3 requires a staged local_cache_path, resource_path, or source_url")
        gene_ids, extracted_by_key, provider_meta = _extract_recount3(
            resolved_resource, spec, lookup_keys, max_bytes=max_bytes
        )
    elif provider == "archs4":
        if resolved_resource is None:
            raise RouteCError("archs4 requires a staged local_cache_path, resource_path, or source_url")
        gene_ids, extracted_by_key, provider_meta = _extract_archs4(
            resolved_resource, spec, lookup_keys, max_bytes=max_bytes
        )
    else:
        gene_ids, extracted_by_key, provider_meta = _extract_cellxgene_census(
            resolved_resource,
            spec,
            lookup_keys,
            max_bytes=max_bytes,
            allow_live_census=allow_live_census,
        )

    dataset_id = str(manifest["dataset_id"])
    kept_positions: list[int] = []
    kept_keys: list[str] = []
    exclusions: list[dict[str, str]] = []
    for pos, lkey in enumerate(lookup_keys):
        row = samples_df_all.iloc[pos]
        if lkey in extracted_by_key:
            kept_positions.append(pos)
            kept_keys.append(lkey)
        else:
            exclusions.append(
                {
                    "dataset_id": dataset_id,
                    "sample_id": str(row["sample_id"]),
                    "lookup_id": lkey,
                    "replicate_unit_id": str(row["replicate_unit_id"]),
                    "provider": provider,
                    "reason": MISSING_SAMPLE_REASON,
                }
            )

    exclusions_path: str | None = None
    if out_dir is not None:
        if exclusions:
            exclusions_path = str(write_exclusions_csv(out_dir, exclusions))
        else:
            remove_exclusions_csv(out_dir)

    if not kept_positions:
        raise RouteCError(
            f"All {len(samples_df_all)} sample(s) in {spec['samples_file']} are missing from {provider} shared resource"
        )

    kept_samples_df = samples_df_all.iloc[kept_positions].copy().reset_index(drop=True)
    _check_contrast_replicate_minimums(ddir, kept_samples_df, exclusions)

    matrix_df, feat_meta = _build_matrix_dataframe(
        gene_ids,
        kept_samples_df,
        kept_keys,
        extracted_by_key,
        taxon=spec["species"],
        declared_scale=str(manifest["declared_scale"]),
        repo_root=root,
    )

    source_provenance = format_route_c_provenance_label(spec)
    prequantified_source: dict[str, Any] = {
        "provider": provider,
        "release": spec["release"],
        "species": spec["species"],
        "licence": spec["licence"],
        "declared_scale": str(manifest["declared_scale"]),
        "source_provenance": source_provenance,
        "study_accession": spec.get("study_accession"),
        "collection_id": spec.get("collection_id"),
        "dataset_id": spec.get("dataset_id"),
        "n_requested_samples": len(samples_df_all),
        "n_kept_samples": len(kept_samples_df),
        "n_excluded_samples": len(exclusions),
        "resource_sha256": (resource_meta or {}).get("sha256"),
        "resource_bytes": (resource_meta or {}).get("bytes"),
        **feat_meta,
    }
    if "cell_counts" in provider_meta:
        prequantified_source["cell_counts"] = provider_meta["cell_counts"]

    provenance = {
        "route": "route_c",
        "source_provenance": source_provenance,
        "prequantified_source": prequantified_source,
        "exclusions": exclusions,
        "exclusions_file": EXCLUSIONS_CSV_FILE if exclusions_path else None,
        "exclusions_path": exclusions_path,
    }
    return kept_samples_df, matrix_df, provenance
