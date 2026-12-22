"""Offline tests for scripts/publish_public_snapshot.py and snapshot systemd units."""

from __future__ import annotations

import base64
import email.message
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import types
import urllib.error
import urllib.request
import urllib.response

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "publish_public_snapshot.py"
SERVICE_PATH = REPO_ROOT / "server" / "systemd" / "a4b-snapshot-publish.service"
TIMER_PATH = REPO_ROOT / "server" / "systemd" / "a4b-snapshot-publish.timer"

COMMIT_A = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
COMMIT_B = "9876543210fedcba9876543210fedcba98765432"


def _load_module():
    spec = importlib.util.spec_from_file_location("publish_public_snapshot", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


pps = _load_module()


def _write_snapshot(
    root: Path,
    *,
    build_commit: str = COMMIT_A,
    schema_version: object = 1,
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    payloads: dict[str, bytes] = {
        "LICENSE-DATA.md": b"CC0-1.0 public data license\n",
        "README.md": b"# Agents for Biology Public Snapshot\n",
        "data/claims.parquet": b"PAR1fake-claims-bytes\n",
        "data/papers.parquet": b"PAR1fake-papers-bytes\n",
        "archives/bundle.tar.gz": b"\x1f\x8bfake-archive\n",
        "a4b_map.sqlite.gz": b"\x1f\x8bfake-sqlite\n",
    }
    if extra_files:
        payloads.update(extra_files)

    manifest_files = []
    sums_lines = []
    for rel in sorted(payloads):
        raw = payloads[rel]
        dest = root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)
        digest = hashlib.sha256(raw).hexdigest()
        manifest_files.append(
            {
                "path": rel,
                "size_bytes": len(raw),
                "sha256": digest,
            }
        )
        sums_lines.append(f"{digest}  {rel}")

    manifest = {
        "schema_version": schema_version,
        "build_commit": build_commit,
        "built_at": "2026-12-20T00:00:00Z",
        "counts": {"papers": 2, "claims": 4},
        "files": manifest_files,
    }
    (root / "snapshot_manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (root / "SHA256SUMS").write_text("\n".join(sums_lines) + "\n", encoding="utf-8")
    return root


@pytest.fixture(autouse=True)
def _block_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(*_args, **_kwargs):
        raise AssertionError("network call attempted during offline test")

    monkeypatch.setattr(urllib.request, "urlopen", _deny)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _deny)
    for var in ("HF_TOKEN", "ZENODO_TOKEN", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(var, raising=False)


def test_verify_valid_snapshot_and_digests(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    snap = pps.verify_snapshot(snap_dir)

    assert snap.schema_version == 1
    assert snap.build_commit == COMMIT_A
    assert snap.commit_short == COMMIT_A[:12]
    assert [f.path for f in snap.files] == [
        "LICENSE-DATA.md",
        "README.md",
        "a4b_map.sqlite.gz",
        "archives/bundle.tar.gz",
        "data/claims.parquet",
        "data/papers.parquet",
    ]
    assert snap.all_upload_files()[-2].path == "SHA256SUMS"
    assert snap.all_upload_files()[-1].path == "snapshot_manifest.json"
    expected_manifest_sha = hashlib.sha256((snap_dir / "snapshot_manifest.json").read_bytes()).hexdigest()
    assert snap.manifest_sha256 == expected_manifest_sha


@pytest.mark.parametrize(
    "extra_args,expected_target",
    [
        (["--target", "huggingface", "--hf-repo", "example-org/a4b-snapshot"], "huggingface"),
        (["--target", "zenodo", "--zenodo-sandbox"], "zenodo"),
        (
            [
                "--target",
                "s3",
                "--s3-bucket",
                "a4b-public-snapshots",
                "--s3-prefix",
                "snapshots/v1",
                "--s3-endpoint",
                "https://r2.example.org",
            ],
            "s3",
        ),
    ],
)
def test_dry_run_deterministic_all_targets_offline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
    expected_target: str,
) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    argv = ["--snapshot-dir", str(snap_dir), "--dry-run", *extra_args]

    assert pps.main(argv) == 0
    out1 = capsys.readouterr().out
    assert pps.main(argv) == 0
    out2 = capsys.readouterr().out

    assert out1 == out2
    plan = json.loads(out1)
    assert plan["dry_run"] is True
    assert plan["target"] == expected_target
    assert plan["build_commit"] == COMMIT_A
    assert plan["uploads"][-1]["local_path"] == "snapshot_manifest.json"
    assert plan["uploads"][-1]["role"] == "manifest_pointer"
    if expected_target == "s3":
        assert plan["uploads"][-2]["target_path"] == "snapshots/v1/latest/SHA256SUMS"
        assert plan["uploads"][-1]["target_path"] == "snapshots/v1/latest/snapshot_manifest.json"
    elif expected_target == "zenodo":
        assert plan["endpoint"] == "https://sandbox.zenodo.org"
        assert plan["publish"] is False


def test_sha256_mismatch_fails_before_upload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    target = snap_dir / "data/claims.parquet"
    target.write_bytes(b"PAR1TAMPERED-claims!!\n")  # same byte length

    rc = pps.main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--target",
            "huggingface",
            "--hf-repo",
            "example-org/a4b",
        ]
    )
    assert rc == 2
    assert "sha256 mismatch" in capsys.readouterr().err


def test_checksums_disagree_with_manifest_fails(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    sums = (snap_dir / "SHA256SUMS").read_text(encoding="utf-8")
    tampered = sums.replace(
        hashlib.sha256(b"PAR1fake-claims-bytes\n").hexdigest(),
        "0" * 64,
    )
    (snap_dir / "SHA256SUMS").write_text(tampered, encoding="utf-8")

    with pytest.raises(pps.PublishError, match="checksum mismatch"):
        pps.verify_snapshot(snap_dir)


def test_size_mismatch_fails(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    manifest = json.loads((snap_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["size_bytes"] += 1
    (snap_dir / "snapshot_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(pps.PublishError, match="size mismatch"):
        pps.verify_snapshot(snap_dir)


def test_missing_listed_file_fails(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    (snap_dir / "data/papers.parquet").unlink()

    with pytest.raises(pps.PublishError, match="missing="):
        pps.verify_snapshot(snap_dir)


@pytest.mark.parametrize("doc", ["README.md", "LICENSE-DATA.md"])
def test_missing_required_doc_fails(tmp_path: Path, doc: str) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    (snap_dir / doc).unlink()

    with pytest.raises(pps.PublishError, match="missing required snapshot file"):
        pps.verify_snapshot(snap_dir)


def test_extra_unlisted_file_fails(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    (snap_dir / "data/unexpected.tmp").write_bytes(b"sneaky")

    with pytest.raises(pps.PublishError, match="extra="):
        pps.verify_snapshot(snap_dir)


@pytest.mark.parametrize(
    "bad_path",
    [
        "../evil.parquet",
        "data/../../evil.parquet",
        "/etc/passwd",
        "data\\evil.parquet",
        "data/./claims.parquet",
        "data//claims.parquet",
    ],
)
def test_path_traversal_rejected_in_manifest_and_sums(tmp_path: Path, bad_path: str) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap_manifest")
    manifest = json.loads((snap_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
    manifest["files"][0]["path"] = bad_path
    (snap_dir / "snapshot_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(pps.PublishError):
        pps.verify_snapshot(snap_dir)

    snap_dir2 = _write_snapshot(tmp_path / "snap_sums")
    sums = (snap_dir2 / "SHA256SUMS").read_text(encoding="utf-8")
    (snap_dir2 / "SHA256SUMS").write_text(sums + f"{'a' * 64}  {bad_path}\n", encoding="utf-8")
    with pytest.raises(pps.PublishError):
        pps.verify_snapshot(snap_dir2)


def test_symlinked_snapshot_dir_rejected(tmp_path: Path) -> None:
    real_dir = _write_snapshot(tmp_path / "real")
    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)

    with pytest.raises(pps.PublishError, match="must not be a symlink"):
        pps.verify_snapshot(link_dir)


def test_symlink_file_and_dir_inside_snapshot_rejected(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("external", encoding="utf-8")

    snap_file = _write_snapshot(tmp_path / "snap_file")
    (snap_file / "data/link.txt").symlink_to(outside)
    with pytest.raises(pps.PublishError, match="symlink not allowed"):
        pps.verify_snapshot(snap_file)

    snap_dir = _write_snapshot(tmp_path / "snap_dir")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (snap_dir / "linked_dir").symlink_to(outside_dir)
    with pytest.raises(pps.PublishError, match="symlink not allowed"):
        pps.verify_snapshot(snap_dir)


@pytest.mark.parametrize("bad_schema", [0, 2, True, "1"])
def test_bad_schema_version_rejected(tmp_path: Path, bad_schema: object) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap", schema_version=bad_schema)
    with pytest.raises(pps.PublishError, match="schema_version"):
        pps.verify_snapshot(snap_dir)


@pytest.mark.parametrize("bad_commit", ["", "abc123", "abcdefg", "a" * 41, COMMIT_A.upper(), "z" * 40])
def test_bad_build_commit_rejected(tmp_path: Path, bad_commit: str) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap", build_commit=bad_commit)
    with pytest.raises(pps.PublishError, match="build_commit"):
        pps.verify_snapshot(snap_dir)


@pytest.mark.parametrize("good_commit", ["1a46cda", "1a46cda09876", COMMIT_A])
def test_short_to_full_build_commit_accepted(tmp_path: Path, good_commit: str) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap", build_commit=good_commit)
    snap = pps.verify_snapshot(snap_dir)
    assert snap.build_commit == good_commit
    assert snap.commit_short == good_commit[:12]


def test_self_listing_rejected(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    manifest = json.loads((snap_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
    manifest["files"].append(
        {"path": "SHA256SUMS", "size_bytes": 1, "sha256": "0" * 64}
    )
    (snap_dir / "snapshot_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(pps.PublishError, match="must not list"):
        pps.verify_snapshot(snap_dir)

    snap_dir2 = _write_snapshot(tmp_path / "snap_sums_manifest")
    sums = (snap_dir2 / "SHA256SUMS").read_text(encoding="utf-8")
    manifest_sha = hashlib.sha256((snap_dir2 / "snapshot_manifest.json").read_bytes()).hexdigest()
    (snap_dir2 / "SHA256SUMS").write_text(
        sums + f"{manifest_sha}  snapshot_manifest.json\n",
        encoding="utf-8",
    )
    with pytest.raises(pps.PublishError, match="must not list"):
        pps.verify_snapshot(snap_dir2)


def test_cli_verify_failure_never_invokes_upload(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    (snap_dir / "data/extra.parquet").write_bytes(b"extra")

    rc = pps.main(
        [
            "--snapshot-dir",
            str(snap_dir),
            "--target",
            "huggingface",
            "--hf-repo",
            "example-org/a4b",
        ]
    )
    assert rc == 2
    assert "extra=" in capsys.readouterr().err


def test_huggingface_idempotent_skip_and_force(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    snap = pps.verify_snapshot(snap_dir)
    remote_manifest = (snap_dir / "snapshot_manifest.json").read_bytes()

    uploads: list[dict[str, object]] = []

    def _uploader(**kwargs):
        uploads.append(kwargs)
        return {"ok": True}

    res_skip = pps.publish_huggingface(
        snap,
        hf_repo="example-org/a4b-snapshot",
        token="hf_test_token",
        remote_manifest_fetcher=lambda *_: remote_manifest,
        uploader=_uploader,
    )
    assert res_skip["status"] == "skipped"
    assert uploads == []

    res_force = pps.publish_huggingface(
        snap,
        hf_repo="example-org/a4b-snapshot",
        token="hf_test_token",
        force=True,
        remote_manifest_fetcher=lambda *_: remote_manifest,
        uploader=_uploader,
    )
    assert res_force["status"] == "published"
    assert len(uploads) == 1

    # Different build commit triggers upload without --force.
    snap_b = pps.verify_snapshot(_write_snapshot(tmp_path / "snap_b", build_commit=COMMIT_B))
    res_new = pps.publish_huggingface(
        snap_b,
        hf_repo="example-org/a4b-snapshot",
        token="hf_test_token",
        remote_manifest_fetcher=lambda *_: remote_manifest,
        uploader=_uploader,
    )
    assert res_new["status"] == "published"
    assert len(uploads) == 2

    # Missing remote manifest (None) triggers upload.
    res_first = pps.publish_huggingface(
        snap,
        hf_repo="example-org/a4b-snapshot",
        token="hf_test_token",
        remote_manifest_fetcher=lambda *_: None,
        uploader=_uploader,
    )
    assert res_first["status"] == "published"
    assert len(uploads) == 3


def test_safe_redirect_handler_strips_auth_cross_host() -> None:
    handler = pps._SafeRedirectHandler()
    req = urllib.request.Request(
        "https://huggingface.co/datasets/org/repo/resolve/main/snapshot_manifest.json",
        headers={"Authorization": "Bearer secret"},
    )
    redirected = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://cdn.example.org/file",
    )
    assert redirected is not None
    assert "Authorization" not in redirected.headers
    assert "Authorization" not in redirected.unredirected_hdrs

    with pytest.raises(pps.PublishError, match="https://"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://cdn.example.org/file")


class _FakeZenodoClient:
    def __init__(
        self,
        *,
        bucket_url: str = "https://sandbox.zenodo.org/api/files/bucket-1",
        bad_md5_for: str | None = None,
        bad_size_for: str | None = None,
        submitted: bool = False,
    ) -> None:
        self.bucket_url = bucket_url
        self.bad_md5_for = bad_md5_for
        self.bad_size_for = bad_size_for
        self.submitted = submitted
        self.calls: list[tuple[str, str]] = []

    def get_deposition(self, dep_id: str) -> dict[str, object]:
        self.calls.append(("get", dep_id))
        return {
            "id": int(dep_id),
            "submitted": self.submitted,
            "links": {"bucket": self.bucket_url},
        }

    def create_deposition(self, _metadata: dict[str, object]) -> dict[str, object]:
        self.calls.append(("create", ""))
        return {"id": 42, "links": {"bucket": self.bucket_url}}

    def create_new_version(self, concept_id: str) -> dict[str, object]:
        self.calls.append(("newversion", concept_id))
        return {"id": 99, "links": {"bucket": self.bucket_url}}

    def upload_file(self, bucket_url: str, remote_name: str, local_file) -> dict[str, object]:
        assert bucket_url == self.bucket_url
        self.calls.append(("upload", remote_name))
        md5 = "0" * 32 if remote_name == self.bad_md5_for else f"md5:{local_file.md5}"
        size = local_file.size_bytes + 1 if remote_name == self.bad_size_for else local_file.size_bytes
        return {"checksum": md5, "size": size}

    def publish_deposition(self, dep_id: str) -> dict[str, object]:
        self.calls.append(("publish", dep_id))
        return {"id": int(dep_id), "doi": "10.5072/zenodo.42"}


def test_zenodo_draft_vs_publish_and_sandbox(tmp_path: Path) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))

    draft_client = _FakeZenodoClient()
    res_draft = pps.publish_zenodo(snap, sandbox=True, publish=False, client=draft_client)
    assert res_draft["status"] == "draft"
    assert res_draft["endpoint"] == "https://sandbox.zenodo.org"
    assert not any(op == "publish" for op, _ in draft_client.calls)
    upload_names = [arg for op, arg in draft_client.calls if op == "upload"]
    assert upload_names[-2:] == ["SHA256SUMS", "snapshot_manifest.json"]

    pub_client = _FakeZenodoClient()
    res_pub = pps.publish_zenodo(snap, sandbox=True, publish=True, client=pub_client)
    assert res_pub["status"] == "published"
    assert res_pub["doi"] == "10.5072/zenodo.42"
    assert pub_client.calls[-1] == ("publish", "42")

    nv_client = _FakeZenodoClient()
    res_nv = pps.publish_zenodo(snap, sandbox=True, concept_id="100", client=nv_client)
    assert res_nv["deposition_id"] == "99"
    assert nv_client.calls[0] == ("newversion", "100")

    dep_client = _FakeZenodoClient()
    pps.publish_zenodo(snap, sandbox=True, deposition_id="77", client=dep_client)
    assert dep_client.calls[0] == ("get", "77")

    with pytest.raises(pps.PublishError, match="already published"):
        pps.publish_zenodo(
            snap,
            sandbox=True,
            deposition_id="77",
            client=_FakeZenodoClient(submitted=True),
        )


def test_zenodo_md5_and_size_mismatch_abort_before_publish(tmp_path: Path) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))

    bad_md5_client = _FakeZenodoClient(bad_md5_for="data__claims.parquet")
    with pytest.raises(pps.PublishError, match="MD5 mismatch"):
        pps.publish_zenodo(snap, sandbox=True, publish=True, client=bad_md5_client)
    assert not any(op == "publish" for op, _ in bad_md5_client.calls)

    bad_size_client = _FakeZenodoClient(bad_size_for="data__claims.parquet")
    with pytest.raises(pps.PublishError, match="size mismatch"):
        pps.publish_zenodo(snap, sandbox=True, publish=True, client=bad_size_client)
    assert not any(op == "publish" for op, _ in bad_size_client.calls)


def test_zenodo_flat_filename_collision_rejected(tmp_path: Path) -> None:
    snap = pps.verify_snapshot(
        _write_snapshot(
            tmp_path / "snap",
            extra_files={"a/b.txt": b"one", "a__b.txt": b"two"},
        )
    )
    with pytest.raises(pps.PublishError, match="collision"):
        pps.publish_zenodo(snap, sandbox=True, client=_FakeZenodoClient())


def test_s3_upload_ordering_flips_latest_pointer_strictly_last(tmp_path: Path) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))
    uploaded_keys: list[str] = []

    def _fake_s3(bucket: str, key: str, local_file) -> dict[str, object]:
        assert bucket == "a4b-public-snapshots"
        uploaded_keys.append(key)
        return {"bucket": bucket, "key": key, "size_bytes": local_file.size_bytes}

    res = pps.publish_s3(
        snap,
        bucket="a4b-public-snapshots",
        prefix="snapshots/v1",
        endpoint="https://r2.example.org",
        uploader=_fake_s3,
    )
    assert res["status"] == "published"
    short = COMMIT_A[:12]
    assert uploaded_keys[-2:] == [
        "snapshots/v1/latest/SHA256SUMS",
        "snapshots/v1/latest/snapshot_manifest.json",
    ]
    assert all(k.startswith(f"snapshots/v1/{short}/") for k in uploaded_keys[:-2])
    assert uploaded_keys[-3] == f"snapshots/v1/{short}/snapshot_manifest.json"
    assert uploaded_keys[-4] == f"snapshots/v1/{short}/SHA256SUMS"


def test_s3_size_mismatch_aborts_before_pointer_flip(tmp_path: Path) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))
    uploaded_keys: list[str] = []

    def _bad_s3(bucket: str, key: str, local_file) -> dict[str, object]:
        uploaded_keys.append(key)
        if key.endswith("data/claims.parquet"):
            return {"bucket": bucket, "key": key, "size_bytes": local_file.size_bytes + 5}
        return {"bucket": bucket, "key": key, "size_bytes": local_file.size_bytes}

    with pytest.raises(pps.PublishError, match="S3 size verification failed"):
        pps.publish_s3(
            snap,
            bucket="a4b-public-snapshots",
            prefix="snap",
            endpoint="https://r2.example.org",
            uploader=_bad_s3,
        )
    assert not any("/latest/" in k for k in uploaded_keys)


@pytest.mark.parametrize(
    "bad_url,allowed",
    [
        ("http://huggingface.co", pps.HF_ALLOWED_HOSTS),
        ("@".join(("https://user:pass", "huggingface.co")), pps.HF_ALLOWED_HOSTS),
        ("https://evil.example.org", pps.HF_ALLOWED_HOSTS),
        ("http://zenodo.org", pps.ZENODO_PROD_HOSTS),
        ("@".join(("https://token", "zenodo.org")), pps.ZENODO_PROD_HOSTS),
        ("https://sandbox.zenodo.org", pps.ZENODO_PROD_HOSTS),
        ("https://zenodo.org", pps.ZENODO_SANDBOX_HOSTS),
        ("https://evil.example.org", pps.ZENODO_PROD_HOSTS),
        ("http://r2.example.org", None),
        ("@".join(("https://key:secret", "r2.example.org")), None),
        ("https://r2.example.org?token=abc", None),
    ],
)
def test_https_and_host_allowlist_refusals(
    bad_url: str,
    allowed: frozenset[str] | None,
) -> None:
    with pytest.raises(pps.PublishError):
        pps.validate_https_url(bad_url, label="endpoint", allowed_hosts=allowed)


def test_zenodo_rejects_non_allowlisted_bucket_url(tmp_path: Path) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))
    client = _FakeZenodoClient(bucket_url="https://evil.example.org/bucket")
    with pytest.raises(pps.PublishError, match="not in allowlist"):
        pps.publish_zenodo(snap, sandbox=True, client=client)


def test_systemd_units_hardening_and_schedule() -> None:
    service = SERVICE_PATH.read_text(encoding="utf-8")
    timer = TIMER_PATH.read_text(encoding="utf-8")

    assert "Type=oneshot" in service
    assert "UMask=0077" in service
    assert "NoNewPrivileges=yes" in service
    assert "PrivateTmp=yes" in service
    assert "ProtectHome=read-only" in service
    assert "InaccessiblePaths=" in service
    inaccessible_line = next(line for line in service.splitlines() if line.startswith("InaccessiblePaths="))
    for protected in ("submit-flush.env", ".ssh", ".git-credentials"):
        assert protected in inaccessible_line
    assert "EnvironmentFile=-%h/.config/a4b/snapshot-publish.env" in service
    assert "deploy.env" in inaccessible_line
    assert "A4B_SNAPSHOT_PYTHON=/usr/bin/python3" in service
    assert 'Environment="A4B_SNAPSHOT_ARGS=--dry-run --resolve-root-symlink"' in service
    assert "set -f;" in service
    assert "--dry-run" in service
    assert "--resolve-root-symlink" in service
    assert " -I " in service
    assert "MemoryMax=1G" in service
    for forbidden in ("HF_TOKEN=", "ZENODO_TOKEN=", "AWS_SECRET_ACCESS_KEY="):
        assert forbidden not in service

    assert "OnCalendar=daily" in timer
    assert "RandomizedDelaySec=15min" in timer
    assert "Persistent=true" in timer
    assert "Unit=a4b-snapshot-publish.service" in timer
    assert os.path.isfile(SCRIPT_PATH)


def test_user_agent_is_generic_constant() -> None:
    assert pps.USER_AGENT == "Python-urllib/3"
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "a4b-snapshot-publisher" not in source


def test_hf_manifest_fetcher_generic_ua_and_non_404_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_ua: list[str | None] = []

    def _ok_open(_self, req, timeout=None):
        seen_ua.append(req.get_header("User-agent"))
        return urllib.response.addinfourl(
            io.BytesIO(b"{}"),
            email.message.Message(),
            req.full_url,
            200,
        )

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _ok_open)
    assert (
        pps._default_hf_manifest_fetcher(
            "https://huggingface.co",
            "example-org/a4b-snapshot",
            "main",
            "tok",
        )
        == b"{}"
    )
    assert seen_ua == ["Python-urllib/3"]

    def _fail_500(_self, req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 500, "err", email.message.Message(), io.BytesIO(b"boom"))

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _fail_500)
    with pytest.raises(pps.PublishError, match="HTTP 500"):
        pps._default_hf_manifest_fetcher(
            "https://huggingface.co",
            "example-org/a4b-snapshot",
            "main",
            "tok",
        )

    def _fail_404(_self, req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 404, "missing", email.message.Message(), io.BytesIO(b""))

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _fail_404)
    assert (
        pps._default_hf_manifest_fetcher(
            "https://huggingface.co",
            "example-org/a4b-snapshot",
            "main",
            "tok",
        )
        is None
    )


def test_zenodo_client_sends_generic_ua_and_auth(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))
    captured: list[tuple[str, str | None, str | None]] = []

    def _fake_open(_self, req, timeout=None):
        captured.append((req.get_method(), req.get_header("User-agent"), req.get_header("Authorization")))
        body = b'{"id": 1, "checksum": "md5:' + snap.files[0].md5.encode() + b'"}'
        return urllib.response.addinfourl(io.BytesIO(body), email.message.Message(), req.full_url, 200)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _fake_open)
    client = pps.ZenodoClient(
        "https://sandbox.zenodo.org",
        "secret-tok",
        allowed_hosts=pps.ZENODO_SANDBOX_HOSTS,
    )
    client.create_deposition({"title": "t"})
    client.upload_file("https://sandbox.zenodo.org/api/files/b1", snap.files[0].path, snap.files[0])
    assert captured == [
        ("POST", "Python-urllib/3", "Bearer secret-tok"),
        ("PUT", "Python-urllib/3", "Bearer secret-tok"),
    ]


def test_huggingface_same_commit_different_manifest_sha_uploads(tmp_path: Path) -> None:
    snap_a = pps.verify_snapshot(_write_snapshot(tmp_path / "snap_a", build_commit=COMMIT_A))
    snap_b = pps.verify_snapshot(
        _write_snapshot(
            tmp_path / "snap_b",
            build_commit=COMMIT_A,
            extra_files={"data/claims.parquet": b"PAR1different-bytes!!\n"},
        )
    )
    assert snap_a.manifest_sha256 != snap_b.manifest_sha256
    remote_raw = (snap_a.snapshot_dir / "snapshot_manifest.json").read_bytes()
    uploads: list[str] = []

    res = pps.publish_huggingface(
        snap_b,
        hf_repo="example-org/a4b-snapshot",
        token="hf_test_token",
        remote_manifest_fetcher=lambda *_: remote_raw,
        uploader=lambda **kw: (uploads.append(kw["snapshot"].manifest_sha256) or {"ok": True}),
    )
    assert res["status"] == "published"
    assert uploads == [snap_b.manifest_sha256]


def test_hf_default_uploader_commits_only_verified_files_and_blocks_tamper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    committed: dict[str, bytes] = {}

    class _CommitOperationAdd:
        def __init__(self, path_in_repo: str, path_or_fileobj) -> None:
            self.path_in_repo = path_in_repo
            self.path_or_fileobj = path_or_fileobj

    class _HfApi:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def upload_folder(self, **kwargs):
            raise AssertionError("upload_folder must not be called")

        def create_commit(self, *, operations, **kwargs):
            for op in operations:
                committed[op.path_in_repo] = op.path_or_fileobj.read()
            return "commit-sha"

    fake_hf = types.ModuleType("huggingface_hub")
    fake_hf.HfApi = _HfApi
    fake_hf.CommitOperationAdd = _CommitOperationAdd
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hf)

    snap_dir = _write_snapshot(tmp_path / "snap_clean")
    snap = pps.verify_snapshot(snap_dir)
    # Unlisted file added after verify must never be uploaded.
    (snap_dir / "private.env").write_bytes(b"NOT_PUBLIC=1\n")
    res = pps.publish_huggingface(
        snap,
        hf_repo="example-org/a4b-snapshot",
        token="t",
        remote_manifest_fetcher=lambda *_: None,
    )
    assert res["status"] == "published"
    assert "private.env" not in committed
    assert set(committed) == {vf.path for vf in snap.all_upload_files()}

    # Same-size tampering after verify must abort before create_commit.
    committed.clear()
    snap_dir2 = _write_snapshot(tmp_path / "snap_tamper")
    snap2 = pps.verify_snapshot(snap_dir2)
    (snap_dir2 / "data/claims.parquet").write_bytes(b"PAR1TAMPERED-claims!!\n")
    (snap_dir2 / "private.env").write_bytes(b"NOT_PUBLIC=1\n")
    with pytest.raises(pps.PublishError, match="changed since verification"):
        pps.publish_huggingface(
            snap2,
            hf_repo="example-org/a4b-snapshot",
            token="t",
            remote_manifest_fetcher=lambda *_: None,
        )
    assert committed == {}


def test_s3_default_uploader_verifies_sha256_and_blocks_same_size_tamper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store: dict[str, bytes] = {}
    sent_extra: dict[str, dict[str, object]] = {}

    class _FakeS3Client:
        def __init__(self, *, omit_checksum: bool = False, corrupt_remote: bool = False) -> None:
            self.omit_checksum = omit_checksum
            self.corrupt_remote = corrupt_remote

        def put_object(self, Bucket, Key, Body, ContentLength=None, ChecksumAlgorithm=None, ChecksumSHA256=None, **kwargs):
            raw = Body.read()
            if self.corrupt_remote and Key.endswith("data/claims.parquet"):
                raw = b"CORRUPTED" + raw[9:]
            store[Key] = raw
            sent_extra[Key] = {
                "ContentLength": ContentLength,
                "ChecksumAlgorithm": ChecksumAlgorithm,
                "ChecksumSHA256": ChecksumSHA256,
            }

        def head_object(self, Bucket, Key, ChecksumMode=None, **kwargs):
            assert ChecksumMode == "ENABLED"
            raw = store[Key]
            out: dict[str, object] = {"ContentLength": len(raw)}
            if not self.omit_checksum:
                out["ChecksumSHA256"] = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
            return out

    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda *a, **kw: _FakeS3Client()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    snap_dir = _write_snapshot(tmp_path / "snap_ok")
    snap = pps.verify_snapshot(snap_dir)
    res = pps.publish_s3(
        snap,
        bucket="a4b-public-snapshots",
        prefix="snap",
        endpoint="https://r2.example.org",
    )
    assert res["status"] == "published"
    claim_key = f"snap/{COMMIT_A[:12]}/data/claims.parquet"
    claim_vf = next(vf for vf in snap.files if vf.path == "data/claims.parquet")
    expected_b64 = base64.b64encode(bytes.fromhex(claim_vf.sha256)).decode("ascii")
    assert sent_extra[claim_key]["ChecksumAlgorithm"] == "SHA256"
    assert sent_extra[claim_key]["ChecksumSHA256"] == expected_b64
    assert sent_extra[claim_key]["ContentLength"] == claim_vf.size_bytes

    # Same-size local tamper after verify fails before upload.
    store.clear()
    snap_dir2 = _write_snapshot(tmp_path / "snap_tamper")
    snap2 = pps.verify_snapshot(snap_dir2)
    (snap_dir2 / "data/claims.parquet").write_bytes(b"PAR1TAMPERED-claims!!\n")
    with pytest.raises(pps.PublishError, match="changed since verification"):
        pps.publish_s3(
            snap2,
            bucket="a4b-public-snapshots",
            prefix="snap",
            endpoint="https://r2.example.org",
        )
    assert f"snap/{COMMIT_A[:12]}/data/claims.parquet" not in store
    assert not any("/latest/" in k for k in store)

    # Remote corruption with same size fails ChecksumSHA256 before flipping latest/.
    store.clear()
    fake_boto3.client = lambda *a, **kw: _FakeS3Client(corrupt_remote=True)
    with pytest.raises(pps.PublishError, match="ChecksumSHA256 mismatch"):
        pps.publish_s3(
            snap,
            bucket="a4b-public-snapshots",
            prefix="snap",
            endpoint="https://r2.example.org",
        )
    assert not any("/latest/" in k for k in store)

    # Missing ChecksumSHA256 in head_object fails loudly.
    store.clear()
    fake_boto3.client = lambda *a, **kw: _FakeS3Client(omit_checksum=True)
    with pytest.raises(pps.PublishError, match="no ChecksumSHA256"):
        pps.publish_s3(
            snap,
            bucket="a4b-public-snapshots",
            prefix="snap",
            endpoint="https://r2.example.org",
        )
    assert not any("/latest/" in k for k in store)


@pytest.mark.parametrize("bad_prefix", ["../escape", "snap/../escape", "a\\b"])
def test_s3_prefix_traversal_rejected(tmp_path: Path, bad_prefix: str) -> None:
    snap = pps.verify_snapshot(_write_snapshot(tmp_path / "snap"))
    with pytest.raises(pps.PublishError, match="unsafe path segment|backslash"):
        pps.publish_s3(
            snap,
            bucket="a4b-public-snapshots",
            prefix=bad_prefix,
            endpoint="https://r2.example.org",
            uploader=lambda _b, _k, vf: {"size_bytes": vf.size_bytes},
        )


def test_manifest_vs_checksums_set_mismatch_rejected(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap_extra_sum")
    sums = (snap_dir / "SHA256SUMS").read_text(encoding="utf-8")
    (snap_dir / "SHA256SUMS").write_text(sums + f"{'0' * 64}  ghost.parquet\n", encoding="utf-8")
    with pytest.raises(pps.PublishError, match="disagree on file set"):
        pps.verify_snapshot(snap_dir)

    snap_dir2 = _write_snapshot(tmp_path / "snap_missing_sum")
    lines = (snap_dir2 / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    (snap_dir2 / "SHA256SUMS").write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
    with pytest.raises(pps.PublishError, match="disagree on file set"):
        pps.verify_snapshot(snap_dir2)


def test_resolve_root_symlink_allows_atomic_current_but_rejects_inner_symlink(tmp_path: Path) -> None:
    real_dir = _write_snapshot(tmp_path / "releases" / "v1")
    current = tmp_path / "current"
    current.symlink_to(real_dir)

    with pytest.raises(pps.PublishError, match="must not be a symlink"):
        pps.verify_snapshot(current)

    snap = pps.verify_snapshot(current, resolve_root_symlink=True)
    assert snap.snapshot_dir == real_dir.resolve()

    outside = tmp_path / "secret.txt"
    outside.write_text("nope", encoding="utf-8")
    (real_dir / "data/link.txt").symlink_to(outside)
    with pytest.raises(pps.PublishError, match="symlink not allowed"):
        pps.verify_snapshot(current, resolve_root_symlink=True)


def test_snapshot_lock_shared_flock_and_symlink_rejected(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap")
    lock_file = tmp_path / "publisher.lock"
    with pps._acquire_snapshot_lock(lock_file, snap_dir) as held:
        assert held == lock_file
        # While shared lock is held, non-blocking exclusive lock must fail.
        fd = os.open(lock_file, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)

    # Symlinked lock file is refused loudly.
    real_target = tmp_path / "real.lock"
    real_target.write_text("", encoding="utf-8")
    link_lock = tmp_path / "link.lock"
    link_lock.symlink_to(real_target)
    with pytest.raises(pps.PublishError, match="unable to open snapshot lock"):
        with pps._acquire_snapshot_lock(link_lock, snap_dir):
            pass


def test_hashing_fileobj_is_buffered_io_base_and_catches_inplace_tamper(tmp_path: Path) -> None:
    snap_dir = _write_snapshot(tmp_path / "snap", extra_files={"data/blob.bin": b"P" * 4096})
    snap = pps.verify_snapshot(snap_dir)
    vf = next(f for f in snap.files if f.path == "data/blob.bin")

    with pps._open_verified_file(vf) as stream:
        assert isinstance(stream, io.BufferedIOBase)
        buf = bytearray(4096)
        assert stream.readinto(buf) == 4096
        assert bytes(buf) == b"P" * 4096
        stream.seek(0)
        assert stream.read1(2048) == b"P" * 2048
        assert stream.read(2048) == b"P" * 2048

    # Same-inode tamper after open caught on single read() and fixed-size reads.
    for consume in (lambda s: s.read(), lambda s: s.read(2048) + s.read(2048)):
        vf.abs_path.write_bytes(b"P" * 4096)
        stream = pps._open_verified_file(vf)
        try:
            with open(vf.abs_path, "r+b") as fh:
                fh.write(b"Q")
            with pytest.raises(pps.PublishError, match="changed during upload"):
                consume(stream)
        finally:
            stream.close()


def test_lock_does_not_relabel_body_oserror(tmp_path: Path) -> None:
    with pytest.raises(ConnectionResetError, match="reset during upload"):
        with pps._acquire_snapshot_lock(tmp_path / "x.lock", tmp_path / "snap"):
            raise ConnectionResetError("reset during upload")


def test_s3_single_put_limit_enforced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_boto3 = types.ModuleType("boto3")
    fake_boto3.client = lambda *a, **kw: object()
    monkeypatch.setitem(sys.modules, "boto3", fake_boto3)

    uploader = pps._BotoS3Uploader("https://r2.example.org", "auto")
    oversized = pps.VerifiedFile(
        path="data/huge.parquet",
        abs_path=tmp_path / "huge.parquet",
        size_bytes=pps.S3_MAX_SINGLE_PUT_BYTES + 1,
        sha256="0" * 64,
        md5="0" * 32,
    )
    with pytest.raises(pps.PublishError, match="single-part SHA-256 upload limit"):
        uploader.upload_object("a4b-public-snapshots", "snap/huge.parquet", oversized)


def _load_test_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    "build_commit_override,expected_commit",
    [
        (None, "abcdef1"),
        (COMMIT_A, COMMIT_A),
    ],
)
def test_end_to_end_export_verify_and_publish_dry_run(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    build_commit_override: str | None,
    expected_commit: str,
) -> None:
    exporter = _load_test_module(
        "export_public_snapshot",
        REPO_ROOT / "scripts" / "export_public_snapshot.py",
    )
    export_tests = _load_test_module(
        "test_kan383_snapshot_export_helpers",
        REPO_ROOT / "tests" / "test_kan383_snapshot_export.py",
    )

    db_path = tmp_path / "a4b_map.sqlite"
    lic_path = tmp_path / "LICENSE-DATA.md"
    papers_root = tmp_path / "papers"
    out_dir = tmp_path / "snapshot_out"
    export_tests._create_fixture_db(db_path)
    export_tests._create_license(lic_path)
    export_tests._create_fixture_papers(papers_root, count=2)

    summary = exporter.export_public_snapshot(
        sqlite_path=db_path,
        license_file=lic_path,
        out_dir=out_dir,
        papers_root=papers_root,
        shard_size=1,
        include_sqlite_gz=True,
        build_commit=build_commit_override,
    )
    assert summary["build_commit"] == expected_commit

    verified = pps.verify_snapshot(out_dir)
    assert verified.build_commit == expected_commit
    assert verified.commit_short == expected_commit[:12]
    assert len(verified.files) == summary["file_count"]

    target_arg_sets = [
        (["--target", "huggingface", "--hf-repo", "example-org/a4b-snapshot"], "huggingface"),
        (["--target", "zenodo", "--zenodo-sandbox"], "zenodo"),
        (
            [
                "--target",
                "s3",
                "--s3-bucket",
                "a4b-public-snapshots",
                "--s3-prefix",
                "snapshots/v1",
                "--s3-endpoint",
                "https://r2.example.org",
            ],
            "s3",
        ),
    ]
    for extra_args, expected_target in target_arg_sets:
        rc = pps.main(["--snapshot-dir", str(out_dir), "--dry-run", *extra_args])
        assert rc == 0
        plan = json.loads(capsys.readouterr().out)
        assert plan["dry_run"] is True
        assert plan["target"] == expected_target
        assert plan["build_commit"] == expected_commit
        assert plan["manifest_sha256"] == verified.manifest_sha256
        if expected_target == "s3":
            assert plan["version_prefix"] == f"snapshots/v1/{expected_commit[:12]}"
