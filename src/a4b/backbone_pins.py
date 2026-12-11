"""Fail-closed SHA-256 pin loader and HTTPS no-redirect downloader for backbone source archives."""

from __future__ import annotations

import hashlib
import ipaddress
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urlsplit
import urllib.request

import yaml

from a4b._common import BACKBONE_PINS_FILE, USER_AGENT, assert_no_symlink_components, read_regular_file

DEFAULT_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
ALLOWED_BACKBONE_DOWNLOAD_HOSTS = frozenset({
    "current.geneontology.org",
    "purl.obolibrary.org",
    "download.jensenlab.org",
    "www.ebi.ac.uk",
    "gtexportal.org",
})
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def validate_sha256_hex(value: str, label: str = "sha256") -> str:
    cleaned = value.strip().lower()
    if not _SHA256_RE.match(cleaned):
        raise ValueError(f"Invalid {label} (expected 64 hex chars): {value!r}")
    return cleaned


def load_source_pin(
    source_key: str,
    pins_file: Path | None = None,
    *,
    default_url: str | None = None,
) -> tuple[str, str | None]:
    """Load source URL and optional pinned sha256 from `backbone_sources_pins.yaml`."""
    path = pins_file or BACKBONE_PINS_FILE
    data = yaml.safe_load(read_regular_file(path).decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("sources"), dict):
        raise ValueError(f"Malformed pins file: {path}")
    entry = data["sources"].get(source_key)
    if not isinstance(entry, dict):
        raise ValueError(f"Missing sources.{source_key} entry in pins file: {path}")
    url = str(entry.get("url") or default_url or "").strip()
    if not url:
        raise ValueError(f"Missing URL for sources.{source_key} in pins file: {path}")
    raw_sha = entry.get("sha256")
    if raw_sha is None or str(raw_sha).strip() == "":
        return url, None
    return url, validate_sha256_hex(str(raw_sha), f"pins sha256 ({source_key})")


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """Fail closed on any HTTP redirect to prevent HTTPS-to-HTTP downgrades or off-host hops."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError(f"HTTP redirect ({code}) refused for {req.full_url} -> {newurl}")


def validate_backbone_download_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_BACKBONE_DOWNLOAD_HOSTS,
) -> str:
    """Validate an HTTPS download URL: reject credentials, control chars, IP literals, non-443 ports, and unlisted hosts."""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("Download URL must be a non-empty https:// URL")
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in url):
        raise ValueError("Download URL must not contain whitespace or control characters")
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise ValueError(f"Download URL must use https://, got {url!r}")
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise ValueError("Download URL must not contain embedded credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in download URL: {exc}") from exc
    if port is not None and port != 443:
        raise ValueError(f"Non-443 port {port} is refused in download URL")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError(f"Download URL has no hostname: {url!r}")
    try:
        ip = ipaddress.ip_address(host)
        raise ValueError(f"IP-literal hosts are refused ({ip})")
    except ValueError as exc:
        if "IP-literal" in str(exc):
            raise
    if host not in allowed_hosts:
        raise ValueError(f"Host {host!r} is not allowlisted for backbone downloads; allowed: {sorted(allowed_hosts)}")
    return url


def download_pinned_https(
    dest: Path,
    url: str,
    *,
    expected_sha256: str,
    max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    deadline_s: float = 300.0,
    allowed_hosts: frozenset[str] = ALLOWED_BACKBONE_DOWNLOAD_HOSTS,
) -> Path:
    """Download a source archive over HTTPS without redirects and verify a pinned SHA-256."""
    expected_hex = validate_sha256_hex(expected_sha256, "expected_sha256")
    validate_backbone_download_url(url, allowed_hosts=allowed_hosts)
    dest = assert_no_symlink_components(dest)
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
                            f"Download Content-Length {expected_len} exceeds maximum size of {max_bytes} bytes"
                        )
                while chunk := resp.read(1 << 20):
                    if time.monotonic() - started > deadline_s:
                        raise TimeoutError(f"Download exceeded deadline ({deadline_s}s)")
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError(f"download exceeds maximum size of {max_bytes} bytes")
                    hasher.update(chunk)
                    out.write(chunk)
        if expected_len is not None and total != expected_len:
            raise ValueError(f"Truncated download from {url}: expected {expected_len} bytes, got {total}")
        digest = hasher.hexdigest().lower()
        if digest != expected_hex:
            raise ValueError(
                f"SHA-256 pin mismatch for download from {url}: expected {expected_hex}, got {digest}"
            )
        os.chmod(tmp_path, 0o644)
        os.link(tmp_path, dest)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    return dest
