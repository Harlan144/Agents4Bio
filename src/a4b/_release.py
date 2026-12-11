"""Shared GitHub release download, SHA-256 verification, and atomic file placement helpers."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import subprocess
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
SHORT_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
PROTECTED_REPO_SUBDIRS = (
    "src",
    "web",
    "docs",
    "tests",
    "papers",
    "registry",
    "schema",
    "imports",
    "examples",
    "scripts",
    ".github",
)


def validate_repo_and_tag(
    github_repo: str,
    release_tag: str,
    *,
    error_cls: type[Exception],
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
    error_cls: type[Exception],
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
        error_cls: type[Exception],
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
    error_cls: type[Exception],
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
    error_cls: type[Exception],
    extra_hosts: frozenset[str] = frozenset(),
    overflow_message: str | None = None,
) -> bytes:
    """Fetch ``url`` via ``urlopen_fn`` and fail if the payload exceeds ``max_bytes``."""
    open_kwargs: dict[str, object] = {"timeout": timeout}
    if extra_hosts:
        open_kwargs["extra_hosts"] = extra_hosts
    with urlopen_fn(url, **open_kwargs) as resp:  # type: ignore[attr-defined]
        data = resp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise error_cls(overflow_message or f"response from {url} exceeded {max_bytes} bytes")
    return data


def download_stream(
    urlopen_fn: Callable[..., object],
    url: str,
    dest_path: Path,
    *,
    max_bytes: int,
    expected_sha256: str,
    timeout: int,
    error_cls: type[Exception],
    extra_hosts: frozenset[str] = frozenset(),
    mismatch_label: str = "downloaded archive",
    total_timeout: float | None = None,
) -> int:
    """Stream ``url`` to ``dest_path`` while enforcing byte cap, optional total deadline, and SHA-256."""
    hasher = hashlib.sha256()
    total = 0
    deadline = time.monotonic() + total_timeout if (total_timeout is not None and total_timeout > 0) else None
    open_kwargs: dict[str, object] = {"timeout": timeout}
    if extra_hosts:
        open_kwargs["extra_hosts"] = extra_hosts
    with urlopen_fn(url, **open_kwargs) as resp, open(dest_path, "wb") as out:  # type: ignore[attr-defined]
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


def sha256_and_size(path: Path) -> tuple[str, int]:
    """Return ``(sha256_hex, byte_count)`` for ``path`` by streaming in chunks."""
    hasher = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while chunk := fh.read(CHUNK_BYTES):
            total += len(chunk)
            hasher.update(chunk)
    return hasher.hexdigest(), total


def sha256_file(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of ``path``."""
    digest, _ = sha256_and_size(path)
    return digest


def parse_sha256_file(
    raw: bytes,
    *,
    expected_filename: str,
    sha_filename: str,
    error_cls: type[Exception] = ValueError,
    require_single_line: bool = False,
) -> str:
    """Parse a ``<sha256>  <filename>`` sidecar and verify the expected filename."""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise error_cls(f"malformed {sha_filename}: {exc}") from exc
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        raise error_cls(f"malformed {sha_filename}: empty checksum file")
    if require_single_line and len(lines) != 1:
        raise error_cls(f"unexpected line count in {sha_filename}")
    line = lines[0]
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
    error_cls: type[Exception],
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
def temp_file_path(directory: Path, *, prefix: str = ".", suffix: str = "") -> Iterator[Path]:
    """Yield a temporary file path in ``directory`` and unlink it on exit if still present."""
    fd, tmp_str = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    os.close(fd)
    tmp = Path(tmp_str)
    try:
        yield tmp
    finally:
        if tmp.exists():
            tmp.unlink()


@contextmanager
def atomic_temp_path(
    dest: Path,
    *,
    prefix: str | None = None,
    suffix: str = "",
    mode: int = 0o644,
) -> Iterator[Path]:
    """Yield a temp path beside ``dest``, atomically replacing ``dest`` on normal exit."""
    with temp_file_path(dest.parent, prefix=prefix or f".{dest.name}.", suffix=suffix) as tmp:
        yield tmp
        os.chmod(tmp, mode)
        os.replace(tmp, dest)


def atomic_write_text(dest: Path, content: str) -> None:
    """Atomically write UTF-8 text to ``dest`` with ``0644`` permissions."""
    with atomic_temp_path(dest) as tmp:
        tmp.write_text(content, encoding="utf-8")


def write_sha256_file(dest: Path, sha256_hex: str, asset_name: str) -> None:
    """Atomically write a ``<sha256>  <asset_name>`` sidecar file."""
    atomic_write_text(dest, f"{sha256_hex}  {asset_name}\n")


def check_safe_target_file(
    path: Path,
    *,
    error_cls: type[Exception],
    reject_dir: bool = False,
) -> None:
    """Refuse symlinked (and optionally directory) output target paths."""
    if path.is_symlink():
        raise error_cls(f"{path} is a symlink; refusing to overwrite it")
    if reject_dir and path.is_dir():
        raise error_cls(f"{path} is a directory; expected a file")


def ensure_safe_output_dir(
    out_dir: Path,
    *,
    targets: tuple[str, ...] = (),
    error_cls: type[Exception],
    create: bool = True,
    reject_dir_targets: bool = False,
    mode: int | None = None,
) -> Path:
    """Verify ``out_dir`` and ``targets`` are not symlinks, creating ``out_dir`` when requested."""
    if out_dir.is_symlink():
        raise error_cls(f"{out_dir} is a symlink; refusing to write there")
    if out_dir.exists() and not out_dir.is_dir():
        raise error_cls(f"{out_dir} is not a directory")
    if create and not out_dir.exists():
        out_dir.mkdir(parents=True, exist_ok=True)
        if mode is not None:
            os.chmod(out_dir, mode)
    for name in targets:
        check_safe_target_file(out_dir / name, error_cls=error_cls, reject_dir=reject_dir_targets)
    return out_dir


def check_safe_release_dir(
    out_dir: Path,
    repo_root: Path | None,
    *,
    error_cls: type[Exception],
    not_in_git_repo: Callable[[Path], None] | None = None,
) -> None:
    """Refuse symlinked output dirs, git working trees, and protected repository directories."""
    if out_dir.is_symlink():
        raise error_cls(f"refusing to write release bundle into symlink {out_dir}")
    if not_in_git_repo is not None:
        not_in_git_repo(out_dir)
    resolved = out_dir.resolve()
    if repo_root is None:
        return
    root_resolved = Path("/").resolve()
    repo_resolved = repo_root.resolve()
    forbidden = {
        root_resolved,
        repo_resolved,
        *((repo_resolved / sub).resolve() for sub in PROTECTED_REPO_SUBDIRS),
    }
    if resolved in forbidden:
        raise error_cls(f"refusing to write release bundle into protected directory {resolved}")
    for protected in forbidden:
        if protected != root_resolved and protected != repo_resolved and protected in resolved.parents:
            raise error_cls(f"refusing to write release bundle inside protected directory {protected}")


def resolve_build_commit(
    repo_root: Path | None,
    explicit: str | None,
    *,
    error_cls: type[Exception],
) -> str:
    """Resolve a 7-char lowercase commit SHA from ``explicit``, git HEAD, ``GITHUB_SHA``, or ``unknown``."""
    if explicit is not None:
        clean = explicit.strip()
        if clean == "unknown":
            return "unknown"
        if SHORT_SHA_RE.fullmatch(clean):
            return clean[:7].lower()
        raise error_cls(f"invalid build_commit {explicit!r}; expected 7-40 hex chars or 'unknown'")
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
            if SHORT_SHA_RE.fullmatch(sha):
                return sha[:7].lower()
    env_sha = (os.environ.get("GITHUB_SHA") or "").strip()
    if SHORT_SHA_RE.fullmatch(env_sha):
        return env_sha[:7].lower()
    return "unknown"
