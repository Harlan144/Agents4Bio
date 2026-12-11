"""Shared GitHub release download, SHA-256 verification, and atomic file placement helpers."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Callable, Iterator
import urllib.parse
import urllib.request

DEFAULT_GITHUB_REPO = "Harlan144/Agents4Bio"
ALLOWED_RELEASE_HOSTS = frozenset({
    "github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
})
USER_AGENT = "Python-urllib/3"
CHUNK_BYTES = 1 << 20

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
TAG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_repo_and_tag(
    github_repo: str,
    release_tag: str,
    *,
    error_cls: type[RuntimeError],
) -> None:
    """Validate GitHub owner/repo and release tag identifiers without path traversal."""
    if not REPO_RE.fullmatch(github_repo) or any(
        seg in (".", "..") or ".." in seg for seg in github_repo.split("/")
    ):
        raise error_cls(f"invalid GitHub repository {github_repo!r}")
    if not TAG_RE.fullmatch(release_tag) or release_tag in (".", "..") or ".." in release_tag:
        raise error_cls(f"invalid release tag {release_tag!r}")


def validate_https_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    error_cls: type[RuntimeError],
    label: str = "release",
) -> str:
    """Require an HTTPS URL whose lowercase host belongs to ``allowed_hosts``."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not host or host not in allowed_hosts:
        raise error_cls(f"refusing untrusted {label} URL {url!r}")
    return url


class AllowlistedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Permit redirects only to HTTPS URLs on explicitly allowlisted hosts."""

    def __init__(
        self,
        allowed_hosts: frozenset[str],
        error_cls: type[RuntimeError],
        label: str = "release",
    ) -> None:
        self._allowed_hosts = allowed_hosts
        self._error_cls = error_cls
        self._label = label

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        validate_https_url(
            resolved,
            allowed_hosts=self._allowed_hosts,
            error_cls=self._error_cls,
            label=self._label,
        )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def urlopen_allowlisted(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    error_cls: type[RuntimeError],
    timeout: int,
    label: str = "release",
    user_agent: str = USER_AGENT,
    redirect_handler: urllib.request.HTTPRedirectHandler | None = None,
):
    """Open an allowlisted HTTPS URL with redirect host validation and generic User-Agent."""
    validate_https_url(url, allowed_hosts=allowed_hosts, error_cls=error_cls, label=label)
    req = urllib.request.Request(url, headers={"User-Agent": user_agent})
    handler = redirect_handler if redirect_handler is not None else AllowlistedRedirectHandler(
        allowed_hosts, error_cls, label
    )
    opener = urllib.request.build_opener(handler)
    return opener.open(req, timeout=timeout)


def read_bounded(
    urlopen_fn: Callable[..., object],
    url: str,
    *,
    max_bytes: int,
    timeout: int,
    error_cls: type[RuntimeError],
    extra_hosts: frozenset[str] = frozenset(),
) -> bytes:
    """Fetch ``url`` via ``urlopen_fn`` and fail if the payload exceeds ``max_bytes``."""
    with urlopen_fn(url, timeout=timeout, extra_hosts=extra_hosts) as resp:  # type: ignore[attr-defined]
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise error_cls(f"response from {url} exceeded {max_bytes} bytes")
    return data


def download_stream(
    urlopen_fn: Callable[..., object],
    url: str,
    dest_path: Path,
    *,
    max_bytes: int,
    expected_sha256: str,
    timeout: int,
    error_cls: type[RuntimeError],
    extra_hosts: frozenset[str] = frozenset(),
    mismatch_label: str = "downloaded archive",
    total_timeout: float | None = None,
) -> int:
    """Stream ``url`` to ``dest_path`` while enforcing byte cap, optional total deadline, and SHA-256."""
    hasher = hashlib.sha256()
    total = 0
    deadline = time.monotonic() + total_timeout if (total_timeout is not None and total_timeout > 0) else None
    with urlopen_fn(url, timeout=timeout, extra_hosts=extra_hosts) as resp, open(dest_path, "wb") as out:  # type: ignore[attr-defined]
        while chunk := resp.read(CHUNK_BYTES):
            if deadline is not None and time.monotonic() > deadline:
                raise error_cls(f"download timed out after {total_timeout}s")
            total += len(chunk)
            if total > max_bytes:
                raise error_cls(f"downloaded archive exceeded {max_bytes} bytes")
            hasher.update(chunk)
            out.write(chunk)
    actual_sha = hasher.hexdigest()
    if actual_sha != expected_sha256:
        raise error_cls(f"{mismatch_label} SHA-256 mismatch: expected {expected_sha256}, got {actual_sha}")
    return total


def parse_sha256_file(
    raw: bytes,
    *,
    expected_filename: str,
    sha_filename: str,
    error_cls: type[RuntimeError],
) -> str:
    """Parse a ``<sha256>  <filename>`` sidecar and verify the expected filename."""
    try:
        line = raw.decode("utf-8").strip().splitlines()[0]
    except (UnicodeDecodeError, IndexError) as exc:
        raise error_cls(f"malformed {sha_filename}: {exc}") from exc
    parts = line.split()
    if len(parts) < 2 or not SHA256_RE.fullmatch(parts[0]) or parts[1].lstrip("*") != expected_filename:
        raise error_cls(f"unexpected contents in {sha_filename}: {line!r}")
    return parts[0]


def release_urls(
    github_repo: str,
    release_tag: str,
    base_url: str | None,
    *,
    assets: dict[str, str],
    error_cls: type[RuntimeError],
) -> tuple[dict[str, str], frozenset[str]]:
    """Build release asset URLs and any custom HTTPS host allowlist from ``base_url``."""
    if base_url is not None:
        parsed = urllib.parse.urlparse(base_url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or not host:
            raise error_cls(f"base_url must be https:// with a host, got {base_url!r}")
        base = base_url.rstrip("/")
        extra = frozenset({host})
    else:
        validate_repo_and_tag(github_repo, release_tag, error_cls=error_cls)
        base = f"https://github.com/{github_repo}/releases/download/{release_tag}"
        extra = frozenset()
    return {key: f"{base}/{name}" for key, name in assets.items()}, extra


@contextmanager
def atomic_temp_path(dest: Path, *, prefix: str | None = None, mode: int = 0o644) -> Iterator[Path]:
    """Yield a temp path beside ``dest``, atomically replacing ``dest`` on normal exit."""
    fd, tmp_str = tempfile.mkstemp(dir=dest.parent, prefix=prefix or f".{dest.name}.")
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        yield tmp
        os.chmod(tmp, mode)
        os.replace(tmp, dest)
    finally:
        if tmp.exists():
            tmp.unlink()


def atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``dest`` with ``0644`` permissions."""
    with atomic_temp_path(dest) as tmp:
        tmp.write_text(content, encoding="utf-8")
