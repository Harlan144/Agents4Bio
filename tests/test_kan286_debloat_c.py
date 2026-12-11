"""KAN-286 Batch C: shared release download, HTTPS validation, SHA-256, atomic write, and safe-dir helpers."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import stat
import subprocess
import sys
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from a4b import _release, registry_release, taxonomy_release  # noqa: E402
import pack_site_bundle  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")


class _FakeResp(io.BytesIO):
    def __enter__(self) -> "_FakeResp":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


class _CustomReleaseError(RuntimeError):
    pass


def test_read_bounded_and_download_stream_enforce_caps_sha_and_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = b"hello release stream"
    digest = hashlib.sha256(payload).hexdigest()

    # Callable without extra_hosts kwarg works when extra_hosts is empty
    seen: list[tuple[str, int]] = []

    def simple_open(url: str, *, timeout: int) -> _FakeResp:
        seen.append((url, timeout))
        return _FakeResp(payload)

    assert (
        _release.read_bounded(
            simple_open,
            "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.txt",
            max_bytes=len(payload),
            timeout=15,
            error_cls=_CustomReleaseError,
        )
        == payload
    )
    assert seen == [("https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.txt", 15)]

    with pytest.raises(_CustomReleaseError, match="custom overflow"):
        _release.read_bounded(
            simple_open,
            "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.txt",
            max_bytes=len(payload) - 1,
            timeout=15,
            error_cls=_CustomReleaseError,
            overflow_message="custom overflow",
        )

    # extra_hosts is forwarded when non-empty
    seen_extra: list[frozenset[str]] = []

    def mirror_open(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> _FakeResp:
        seen_extra.append(extra_hosts)
        return _FakeResp(payload)

    dest = tmp_path / "out.bin"
    nbytes = _release.download_stream(
        mirror_open,
        "https://mirror.example.org/a.bin",
        dest,
        max_bytes=len(payload),
        expected_sha256=digest,
        timeout=10,
        error_cls=_CustomReleaseError,
        extra_hosts=frozenset({"mirror.example.org"}),
    )
    assert nbytes == len(payload)
    assert dest.read_bytes() == payload
    assert seen_extra == [frozenset({"mirror.example.org"})]

    # Byte cap and SHA mismatch raise error_cls
    with pytest.raises(_CustomReleaseError, match="exceeded 5 bytes"):
        _release.download_stream(
            mirror_open,
            "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.bin",
            dest,
            max_bytes=5,
            expected_sha256=digest,
            timeout=10,
            error_cls=_CustomReleaseError,
        )

    with pytest.raises(_CustomReleaseError, match="artifact SHA-256 mismatch"):
        _release.download_stream(
            mirror_open,
            "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.bin",
            dest,
            max_bytes=64,
            expected_sha256="0" * 64,
            timeout=10,
            error_cls=_CustomReleaseError,
            mismatch_label="artifact",
        )

    # Total deadline triggers on slow chunked stream
    class _Chunked:
        def __init__(self) -> None:
            self._parts = [b"abc", b"def"]

        def read(self, _n: int = -1) -> bytes:
            return self._parts.pop(0) if self._parts else b""

        def __enter__(self) -> "_Chunked":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    ticks = iter([10.0, 11.0, 25.0])
    monkeypatch.setattr(_release.time, "monotonic", lambda: next(ticks))
    with pytest.raises(_CustomReleaseError, match="download timed out after 5s"):
        _release.download_stream(
            lambda _u, *, timeout: _Chunked(),
            "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.bin",
            dest,
            max_bytes=64,
            expected_sha256=digest,
            timeout=5,
            error_cls=_CustomReleaseError,
            total_timeout=5,
        )


def test_https_validation_redirects_and_release_urls() -> None:
    allowed = _release.ALLOWED_RELEASE_HOSTS
    url = "https://github.com/Harlan144/Agents4Bio/releases/download/v1/asset.gz"
    assert _release.validate_https_url(url, allowed_hosts=allowed, error_cls=_CustomReleaseError) == url

    for bad in (
        "http://github.com/Harlan144/Agents4Bio/releases/download/v1/asset.gz",
        "https://evil.example.com/asset.gz",
        "https:///missing-host",
    ):
        with pytest.raises(_CustomReleaseError, match="untrusted release URL"):
            _release.validate_https_url(bad, allowed_hosts=allowed, error_cls=_CustomReleaseError)

    handler = _release.AllowlistedRedirectHandler(allowed, _CustomReleaseError, "release")
    req = urllib.request.Request(url)
    redir_ok = handler.redirect_request(
        req, None, 302, "Found", {}, "https://objects.githubusercontent.com/blob/1"  # type: ignore[arg-type]
    )
    assert redir_ok is not None
    with pytest.raises(_CustomReleaseError, match="untrusted release URL"):
        handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/x")  # type: ignore[arg-type]

    urls, extra = _release.release_urls(
        "Harlan144/Agents4Bio",
        "v1",
        None,
        assets={"sha": "a.sha256", "bin": "a.bin"},
        error_cls=_CustomReleaseError,
    )
    assert extra == frozenset()
    assert urls == {
        "sha": "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.sha256",
        "bin": "https://github.com/Harlan144/Agents4Bio/releases/download/v1/a.bin",
    }

    mirror_urls, mirror_extra = _release.release_urls(
        "Harlan144/Agents4Bio",
        "v1",
        "https://mirror.example.org/releases/",
        assets={"bin": "a.bin"},
        error_cls=_CustomReleaseError,
    )
    assert mirror_extra == frozenset({"mirror.example.org"})
    assert mirror_urls == {"bin": "https://mirror.example.org/releases/a.bin"}

    with pytest.raises(_CustomReleaseError, match="invalid GitHub repository"):
        _release.validate_repo_and_tag("../bad", "v1", error_cls=_CustomReleaseError)
    with pytest.raises(_CustomReleaseError, match="invalid release tag"):
        _release.validate_repo_and_tag("owner/repo", "v1..2", error_cls=_CustomReleaseError)


def test_sha256_helpers_and_parse_sha256_file(tmp_path: Path) -> None:
    data = b"a" * (1 << 20) + b"tail"
    f = tmp_path / "payload.bin"
    f.write_bytes(data)
    expected_sha = hashlib.sha256(data).hexdigest()

    digest, size = _release.sha256_and_size(f)
    assert digest == expected_sha
    assert size == len(data)
    assert _release.sha256_file(f) == expected_sha

    sha_path = tmp_path / "payload.bin.sha256"
    _release.write_sha256_file(sha_path, expected_sha, "payload.bin")
    assert sha_path.read_text(encoding="utf-8") == f"{expected_sha}  payload.bin\n"
    assert (
        _release.parse_sha256_file(
            sha_path.read_bytes(),
            expected_filename="payload.bin",
            sha_filename=sha_path.name,
            error_cls=ValueError,
            require_single_line=True,
        )
        == expected_sha
    )
    assert (
        _release.parse_sha256_file(
            f"{expected_sha} *payload.bin\n".encode("utf-8"),
            expected_filename="payload.bin",
            sha_filename=sha_path.name,
            error_cls=ValueError,
            require_single_line=True,
        )
        == expected_sha
    )

    with pytest.raises(ValueError, match="empty checksum file"):
        _release.parse_sha256_file(b"  \n", expected_filename="payload.bin", sha_filename="x.sha256")
    with pytest.raises(ValueError, match="unexpected line count"):
        _release.parse_sha256_file(
            f"{expected_sha}  payload.bin\n{expected_sha}  other.bin\n".encode("utf-8"),
            expected_filename="payload.bin",
            sha_filename="x.sha256",
            require_single_line=True,
        )
    with pytest.raises(ValueError, match="unexpected contents"):
        _release.parse_sha256_file(
            f"{expected_sha}  wrong.bin\n".encode("utf-8"),
            expected_filename="payload.bin",
            sha_filename="x.sha256",
        )


def test_atomic_temp_writes_and_safe_dir_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # temp_file_path cleans up on both normal exit and exception
    with _release.temp_file_path(tmp_path, prefix=".scratch.", suffix=".tmp") as scratch:
        assert scratch.parent == tmp_path
        assert scratch.name.startswith(".scratch.") and scratch.name.endswith(".tmp")
        scratch.write_bytes(b"tmp")
    assert not scratch.exists()

    with pytest.raises(RuntimeError, match="boom"):
        with _release.temp_file_path(tmp_path, prefix=".fail.") as failing_tmp:
            failing_tmp.write_bytes(b"partial")
            raise RuntimeError("boom")
    assert not failing_tmp.exists()

    # atomic_temp_path replaces on success and leaves dest untouched on error
    dest = tmp_path / "target.txt"
    dest.write_text("original\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="abort"):
        with _release.atomic_temp_path(dest, suffix=".part") as tmp_part:
            assert tmp_part.name.endswith(".part")
            tmp_part.write_text("corrupt\n", encoding="utf-8")
            raise RuntimeError("abort")
    assert dest.read_text(encoding="utf-8") == "original\n"
    assert not list(tmp_path.glob(".*"))

    _release.atomic_write_text(dest, "updated\n")
    assert dest.read_text(encoding="utf-8") == "updated\n"
    assert stat.S_IMODE(dest.stat().st_mode) == 0o644

    # ensure_safe_output_dir respects create=False and refuses symlinks / dir targets
    absent = tmp_path / "not_created"
    _release.ensure_safe_output_dir(absent, error_cls=_CustomReleaseError, create=False)
    assert not absent.exists()

    real_dir = tmp_path / "real_out"
    sym_dir = tmp_path / "sym_out"
    real_dir.mkdir()
    sym_dir.symlink_to(real_dir)
    with pytest.raises(_CustomReleaseError, match="symlink"):
        _release.ensure_safe_output_dir(sym_dir, error_cls=_CustomReleaseError)

    (real_dir / "asset.gz").mkdir()
    with pytest.raises(_CustomReleaseError, match="is a directory"):
        _release.ensure_safe_output_dir(
            real_dir, targets=("asset.gz",), error_cls=_CustomReleaseError, reject_dir_targets=True
        )

    # check_safe_release_dir refuses protected repo subdirs
    fake_repo = tmp_path / "repo"
    (fake_repo / "registry").mkdir(parents=True)
    with pytest.raises(_CustomReleaseError, match="protected directory"):
        _release.check_safe_release_dir(fake_repo / "registry", fake_repo, error_cls=_CustomReleaseError)

    # resolve_build_commit handles explicit, git HEAD, GITHUB_SHA, and invalid values
    assert _release.resolve_build_commit(None, "ABCDEF1234", error_cls=_CustomReleaseError) == "abcdef1"
    assert _release.resolve_build_commit(None, "unknown", error_cls=_CustomReleaseError) == "unknown"
    with pytest.raises(_CustomReleaseError, match="invalid build_commit"):
        _release.resolve_build_commit(None, "not-a-sha", error_cls=_CustomReleaseError)

    git_repo = tmp_path / "git_proj"
    git_repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.email", "user@example.org"], cwd=git_repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=git_repo, check=True)
    (git_repo / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=git_repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=git_repo, check=True)
    head_short = subprocess.check_output(["git", "rev-parse", "--short=7", "HEAD"], cwd=git_repo, text=True).strip()
    assert _release.resolve_build_commit(git_repo, None, error_cls=_CustomReleaseError) == head_short

    monkeypatch.setenv("GITHUB_SHA", "0123456789abcdef")
    assert _release.resolve_build_commit(None, None, error_cls=_CustomReleaseError) == "0123456"
    monkeypatch.delenv("GITHUB_SHA", raising=False)
    assert _release.resolve_build_commit(None, None, error_cls=_CustomReleaseError) == "unknown"


def test_pack_site_bundle_and_release_modules_preserve_hooks_and_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # pack_site_bundle._parse_sha256_file delegates cleanly and rejects multi-line sidecars
    sha_file = tmp_path / "a4b_map.sqlite.sha256"
    digest = "a" * 64
    sha_file.write_text(f"{digest}  a4b_map.sqlite\n{digest}  extra\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected line count"):
        pack_site_bundle._parse_sha256_file(sha_file, "a4b_map.sqlite")

    sha_file.write_text(f"{digest}  a4b_map.sqlite\n", encoding="utf-8")
    assert pack_site_bundle._parse_sha256_file(sha_file, "a4b_map.sqlite") == digest

    # Monkeypatching _urlopen_release / _urlopen_ncbi on release modules stays functional
    seen_urls: list[str] = []
    monkeypatch.setattr(
        registry_release,
        "_urlopen_release",
        lambda url, *, timeout, extra_hosts=frozenset(): (seen_urls.append(url), _FakeResp(b"{}"))[1],
    )
    assert _release.read_bounded(
        registry_release._urlopen_release,
        "https://github.com/Harlan144/Agents4Bio/releases/download/v1/meta.json",
        max_bytes=16,
        timeout=5,
        error_cls=registry_release.RegistryReleaseError,
    ) == b"{}"
    assert len(seen_urls) == 1

    monkeypatch.setattr(
        taxonomy_release,
        "_urlopen_ncbi",
        lambda url, *, timeout: _FakeResp(b'{"esearchresult": {"idlist": []}}'),
    )
    assert taxonomy_release.lookup_taxon_online("axolotl") == []
