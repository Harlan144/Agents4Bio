#!/usr/bin/env python3
"""Build open_core and phylogenetic_iba Parquet tables from a local GOA GAF 2.2 file (goa_human.gaf.gz)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request

import yaml

from a4b._common import BACKBONE_PINS_FILE, USER_AGENT, read_regular_file
from a4b.backbone_goa import GOA_UPSTREAM_URL, UniProtGeneResolver, build_goa_tables

MAX_GOA_DOWNLOAD_BYTES = 256 * 1024 * 1024
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _validate_sha256_hex(value: str, label: str = "sha256") -> str:
    cleaned = value.strip().lower()
    if not _SHA256_RE.match(cleaned):
        raise ValueError(f"Invalid {label} (expected 64 hex chars): {value!r}")
    return cleaned


def load_goa_pin(pins_file: Path | None = None) -> tuple[str, str | None]:
    """Load GOA source URL and optional pinned sha256 from `backbone_sources_pins.yaml`."""
    path = pins_file or BACKBONE_PINS_FILE
    data = yaml.safe_load(read_regular_file(path).decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        raise ValueError(f"Malformed pins file: {path}")
    entry = data["sources"].get("goa_human")
    if not isinstance(entry, dict):
        raise ValueError(f"Missing sources.goa_human entry in pins file: {path}")
    url = str(entry.get("url") or GOA_UPSTREAM_URL).strip()
    raw_sha = entry.get("sha256")
    if raw_sha is None or str(raw_sha).strip() == "":
        return url, None
    return url, _validate_sha256_hex(str(raw_sha), "pins sha256")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Fail closed on any HTTP redirect to prevent HTTPS-to-HTTP downgrades or off-host hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"HTTP redirect ({code}) refused for {req.full_url} -> {newurl}")


def download_goa_gaf(
    dest: Path,
    url: str = GOA_UPSTREAM_URL,
    *,
    expected_sha256: str,
    max_bytes: int = MAX_GOA_DOWNLOAD_BYTES,
    deadline_s: float = 300.0,
) -> Path:
    """Download goa_human.gaf.gz over HTTPS without redirects and verify a pinned SHA-256."""
    expected_hex = _validate_sha256_hex(expected_sha256, "expected_sha256")
    if not url.startswith("https://"):
        raise ValueError(f"GOA download URL must use https://, got {url!r}")
    if dest.is_symlink() or dest.parent.is_symlink():
        raise ValueError(f"{dest} or its parent is a symlink; refused")
    if dest.exists():
        raise FileExistsError(f"{dest} already exists; refusing to overwrite")
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    opener = urllib.request.build_opener(_RefuseRedirect())
    fd, tmp_str = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.")
    tmp_path = Path(tmp_str)
    total = 0
    hasher = hashlib.sha256()
    started = time.monotonic()
    try:
        expected_len: int | None = None
        with os.fdopen(fd, "wb") as out:
            with opener.open(req, timeout=120) as resp:
                raw_cl = resp.headers.get("Content-Length") if resp.headers else None
                if raw_cl is not None and str(raw_cl).strip():
                    try:
                        expected_len = int(str(raw_cl).strip())
                    except ValueError as exc:
                        raise ValueError(f"Invalid Content-Length header for {url}: {raw_cl!r}") from exc
                    if expected_len < 0 or expected_len > max_bytes:
                        raise ValueError(
                            f"GOA download Content-Length {expected_len} exceeds maximum size of {max_bytes} bytes"
                        )
                while chunk := resp.read(1 << 20):
                    if time.monotonic() - started > deadline_s:
                        raise TimeoutError(f"GOA download exceeded deadline ({deadline_s}s)")
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"download exceeds maximum size of {max_bytes} bytes")
                    hasher.update(chunk)
                    out.write(chunk)
        if expected_len is not None and total != expected_len:
            raise ValueError(f"Truncated GOA download from {url}: expected {expected_len} bytes, got {total}")
        digest = hasher.hexdigest().lower()
        if digest != expected_hex:
            raise ValueError(
                f"SHA-256 pin mismatch for GOA download from {url}: expected {expected_hex}, got {digest}"
            )
        os.chmod(tmp_path, 0o644)
        os.link(tmp_path, dest)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    return dest


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--gaf", type=Path, required=True, help="Path to goa_human.gaf.gz (or .gaf)")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output folder (must not already hold outputs)")
    ap.add_argument("--registry-db", type=Path, required=True, help="Path to registry_v1.sqlite")
    ap.add_argument("--go-terms-json", type=Path, help="Optional JSON mapping GO:XXXXXXX -> term name")
    ap.add_argument("--upstream-release", help="Override upstream release token (e.g. goa_human@2026-05-21;go:2026-04-27)")
    ap.add_argument("--download", action="store_true", help="Download goa_human.gaf.gz to --gaf first if absent")
    ap.add_argument("--expected-sha256", help="Pinned 64-hex SHA-256 checksum for goa_human.gaf.gz")
    ap.add_argument("--pins-file", type=Path, help="Optional pins YAML overriding backbone_sources_pins.yaml")
    args = ap.parse_args(argv)

    try:
        pin_url, pin_sha = load_goa_pin(args.pins_file)
        expected_sha = _validate_sha256_hex(args.expected_sha256, "--expected-sha256") if args.expected_sha256 else pin_sha
        if not expected_sha:
            raise ValueError(
                "GOA build requires a pinned SHA-256 hash (--expected-sha256 or pins file)"
            )
        if args.download and not args.gaf.exists():
            download_goa_gaf(args.gaf, url=pin_url, expected_sha256=expected_sha)

        go_terms = None
        if args.go_terms_json is not None:
            go_terms = json.loads(read_regular_file(args.go_terms_json).decode("utf-8"))

        resolver = UniProtGeneResolver.from_sqlite(args.registry_db, go_terms=go_terms)
        summary = build_goa_tables(
            args.gaf,
            args.out_dir,
            resolver=resolver,
            upstream_release=args.upstream_release,
            expected_sha256=expected_sha,
        )
    except (ValueError, TimeoutError, FileNotFoundError, FileExistsError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
