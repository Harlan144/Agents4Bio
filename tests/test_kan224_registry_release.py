"""KAN-224: Verified prebuilt registry v1 SQLite release bundle, download, and workflow integration."""

from __future__ import annotations

import gzip
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import socket
import sqlite3
import sys
import urllib.error
import urllib.request

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import _release, cli, registry_release  # noqa: E402
from a4b.registry import INDEX_ENV, INDEX_FORMAT, Registry, compute_v1_index_plan, verify_index_file  # noqa: E402
from a4b.registry_release import (  # noqa: E402
    DEFAULT_GITHUB_REPO,
    MAX_COMPRESSED_BYTES,
    REGISTRY_ASSET_NAME,
    REGISTRY_META_ASSET_NAME,
    REGISTRY_RELEASE_TAG,
    REGISTRY_SHA_ASSET_NAME,
    RegistryReleaseError,
    build_registry_release_bundle,
    download_registry_index,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _write_gz(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as raw_f, gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0) as f:
        f.write(text.encode("utf-8"))
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_synth_repo(root: Path) -> tuple[Path, Path]:
    reg_dir = root / "registry"
    reg_dir.mkdir(parents=True, exist_ok=True)
    seed = reg_dir / "seed_terms.yaml"
    seed.write_text(
        yaml.safe_dump({"registry_version": "2026.12.ensembl-verified-v0.2", "terms": [], "relations": []}),
        encoding="utf-8",
    )
    terms = [
        {"id": "ENSG00000165699", "type": "gene", "name": "TSC1", "taxon": "NCBITaxon:9606", "synonyms": ["LAM"]},
        {"id": "MONDO:0001734", "type": "disease", "name": "tuberous sclerosis", "synonyms": ["TSC"]},
    ]
    terms_sha = _write_gz(reg_dir / "registry_v1_terms.jsonl.gz", "\n".join(json.dumps(t) for t in terms) + "\n")
    taxa = [{"id": "NCBITaxon:9606", "name": "Homo sapiens", "synonyms": ["human"], "rank": "species", "type": "taxon"}]
    taxa_sha = _write_gz(reg_dir / "registry_v1_species_taxa.jsonl.gz", json.dumps(taxa[0]) + "\n")
    orth_header = (
        "mouse_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\t"
        "is_high_confidence\tgoc_score\twga_coverage\n"
    )
    orth_sha = _write_gz(reg_dir / "registry_v1_orthologs.tsv.gz", orth_header)
    manifest = {
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": terms_sha},
        "orthologs": {
            "file": "registry_v1_orthologs.tsv.gz",
            "sha256": orth_sha,
            "taxon": "NCBITaxon:10090",
            "source": "Ensembl Compara",
            "release": "116",
            "relations": 0,
        },
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": taxa_sha},
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return root, reg_dir


class _FakeResponse(io.BytesIO):
    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _install_fake_release(monkeypatch: pytest.MonkeyPatch, files_by_name: dict[str, bytes]) -> list[str]:
    fetched: list[str] = []

    def fake_urlopen(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> _FakeResponse:
        registry_release._validate_https_release_url(url, allow_custom_hosts=extra_hosts)
        fetched.append(url)
        name = url.rsplit("/", 1)[-1]
        if name not in files_by_name:
            raise urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=None)  # type: ignore[arg-type]
        return _FakeResponse(files_by_name[name])

    monkeypatch.setattr(registry_release, "_urlopen_release", fake_urlopen)
    return fetched


def test_build_download_verify_and_cached_fast_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(INDEX_ENV, raising=False)
    src_repo, _ = _make_synth_repo(tmp_path / "src_repo")
    bundle_dir = tmp_path / "bundle"
    built = build_registry_release_bundle(
        bundle_dir, repo_root=src_repo, built_at="2026-12-07T23:00:00Z", build_commit="abc1234"
    )
    assert Path(built["archive_path"]).is_file()
    assert Path(built["sha256_path"]).is_file()
    assert Path(built["meta_path"]).is_file()
    assert built["index_format"] == str(INDEX_FORMAT)

    files_by_name = {
        REGISTRY_META_ASSET_NAME: Path(built["meta_path"]).read_bytes(),
        REGISTRY_SHA_ASSET_NAME: Path(built["sha256_path"]).read_bytes(),
        REGISTRY_ASSET_NAME: Path(built["archive_path"]).read_bytes(),
    }

    dst_repo, dst_reg = _make_synth_repo(tmp_path / "dst_repo")
    expected_sqlite = dst_reg / "build" / "registry_v1.sqlite"
    assert not expected_sqlite.exists()

    fetched = _install_fake_release(monkeypatch, files_by_name)
    res1 = download_registry_index(repo_root=dst_repo, fallback_build=False)
    assert res1["status"] == "downloaded"
    assert expected_sqlite.is_file()
    assert len(fetched) == 3

    # Downloaded index is immediately usable by Registry.load without triggering rebuild
    reg = Registry.load(repo_root=dst_repo)
    assert reg.lookup("TSC1")[0]["id"] == "ENSG00000165699"
    reg.close()

    # Second call uses cached fast path with zero network requests
    res2 = download_registry_index(repo_root=dst_repo, fallback_build=False)
    assert res2["status"] == "cached"
    assert len(fetched) == 3


def test_stale_remote_digest_and_corrupt_assets_fail_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(INDEX_ENV, raising=False)
    src_repo, _ = _make_synth_repo(tmp_path / "src_repo")
    bundle_dir = tmp_path / "bundle"
    built = build_registry_release_bundle(bundle_dir, repo_root=src_repo)
    meta_obj = json.loads(Path(built["meta_path"]).read_text(encoding="utf-8"))
    sha_bytes = Path(built["sha256_path"]).read_bytes()
    gz_bytes = Path(built["archive_path"]).read_bytes()

    # 1. Stale digest skips archive download and falls back to local build when fallback_build=True
    stale_meta = dict(meta_obj, snapshot_sha256_format="0" * 64 + ":format6")
    dst_stale, dst_stale_reg = _make_synth_repo(tmp_path / "dst_stale")
    fetched = _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(stale_meta).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: sha_bytes,
        REGISTRY_ASSET_NAME: gz_bytes,
    })
    res_stale = download_registry_index(repo_root=dst_stale, fallback_build=True)
    assert res_stale["status"] == "rebuilt"
    assert "does not match" in res_stale["reason"]
    assert all(not u.endswith(REGISTRY_ASSET_NAME) for u in fetched)
    assert (dst_stale_reg / "build" / "registry_v1.sqlite").is_file()

    # With fallback_build=False, stale digest raises loudly without writing index
    dst_strict, dst_strict_reg = _make_synth_repo(tmp_path / "dst_strict")
    with pytest.raises(RegistryReleaseError, match="does not match"):
        download_registry_index(repo_root=dst_strict, fallback_build=False)
    assert not (dst_strict_reg / "build" / "registry_v1.sqlite").exists()

    # 2. Compressed SHA-256 mismatch refuses archive
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(meta_obj).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: sha_bytes,
        REGISTRY_ASSET_NAME: gz_bytes[:-1] + (b"A" if gz_bytes[-1:] != b"A" else b"B"),
    })
    with pytest.raises(RegistryReleaseError, match="SHA-256 mismatch"):
        download_registry_index(repo_root=dst_strict, fallback_build=False)
    assert not (dst_strict_reg / "build" / "registry_v1.sqlite").exists()

    # 3. Valid gz wrapper around non-SQLite bytes (even if meta matches) fails verification
    bogus_db = b"not an sqlite database at all"
    bogus_gz = gzip.compress(bogus_db)
    bogus_gz_sha = hashlib.sha256(bogus_gz).hexdigest()
    bogus_meta = dict(
        meta_obj,
        sqlite_sha256=hashlib.sha256(bogus_db).hexdigest(),
        sqlite_size_bytes=len(bogus_db),
        gz_sha256=bogus_gz_sha,
        gz_size_bytes=len(bogus_gz),
    )
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(bogus_meta).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: f"{bogus_gz_sha}  {REGISTRY_ASSET_NAME}\n".encode("utf-8"),
        REGISTRY_ASSET_NAME: bogus_gz,
    })
    with pytest.raises(RegistryReleaseError, match="verification"):
        download_registry_index(repo_root=dst_strict, fallback_build=False)
    assert not (dst_strict_reg / "build" / "registry_v1.sqlite").exists()
    assert not list((dst_strict_reg / "build").glob(".*"))

    # 4. Tampered SQLite meta digest inside an otherwise valid SQLite DB fails verification
    tampered_db_path = tmp_path / "tampered.sqlite"
    with gzip.open(io.BytesIO(gz_bytes), "rb") as f:
        tampered_db_path.write_bytes(f.read())
    with sqlite3.connect(tampered_db_path) as conn:
        conn.execute("UPDATE meta SET v='tampered' WHERE k='snapshot_sha256_format'")
        conn.commit()
    tampered_bytes = tampered_db_path.read_bytes()
    tampered_gz = gzip.compress(tampered_bytes)
    t_gz_sha = hashlib.sha256(tampered_gz).hexdigest()
    t_meta = dict(
        meta_obj,
        sqlite_sha256=hashlib.sha256(tampered_bytes).hexdigest(),
        sqlite_size_bytes=len(tampered_bytes),
        gz_sha256=t_gz_sha,
        gz_size_bytes=len(tampered_gz),
    )
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(t_meta).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: f"{t_gz_sha}  {REGISTRY_ASSET_NAME}\n".encode("utf-8"),
        REGISTRY_ASSET_NAME: tampered_gz,
    })
    with pytest.raises(RegistryReleaseError, match="verification"):
        download_registry_index(repo_root=dst_strict, fallback_build=False)
    assert not (dst_strict_reg / "build" / "registry_v1.sqlite").exists()

    # 5. Gzip bomb / decompressed size exceeding limit is stopped mid-stream
    monkeypatch.setattr(registry_release, "MAX_DECOMPRESSED_BYTES", 2048)
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(meta_obj).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: sha_bytes,
        REGISTRY_ASSET_NAME: gz_bytes,
    })
    with pytest.raises(RegistryReleaseError, match="invalid sqlite_size_bytes"):
        download_registry_index(repo_root=dst_strict, fallback_build=False)

    # Bypass meta check with tiny matching gz bomb to test mid-stream decompression cap
    bomb_bytes = b"\x00" * 5000
    bomb_gz = gzip.compress(bomb_bytes)
    b_gz_sha = hashlib.sha256(bomb_gz).hexdigest()
    bomb_meta = dict(
        meta_obj,
        sqlite_sha256=hashlib.sha256(bomb_bytes).hexdigest(),
        sqlite_size_bytes=1024,  # lies about real uncompressed size
        gz_sha256=b_gz_sha,
        gz_size_bytes=len(bomb_gz),
    )
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(bomb_meta).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: f"{b_gz_sha}  {REGISTRY_ASSET_NAME}\n".encode("utf-8"),
        REGISTRY_ASSET_NAME: bomb_gz,
    })
    with pytest.raises(RegistryReleaseError, match="decompressed SQLite index exceeded"):
        download_registry_index(repo_root=dst_strict, fallback_build=False)


def test_url_host_symlink_and_cli_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(INDEX_ENV, raising=False)
    repo, reg_dir = _make_synth_repo(tmp_path / "repo")
    build_dir = reg_dir / "build"
    build_dir.mkdir(parents=True, exist_ok=True)

    # Symlink target refused
    dummy = tmp_path / "outside.sqlite"
    dummy.write_bytes(b"")
    (build_dir / "registry_v1.sqlite").symlink_to(dummy)
    with pytest.raises(RegistryReleaseError, match="symlink"):
        download_registry_index(repo_root=repo, fallback_build=False)
    (build_dir / "registry_v1.sqlite").unlink()

    # Invalid repo, tag, URL scheme, or untrusted host refused loudly
    with pytest.raises(RegistryReleaseError, match="invalid GitHub repository"):
        download_registry_index(repo_root=repo, github_repo="bad repo", fallback_build=False)
    with pytest.raises(RegistryReleaseError, match="invalid release tag"):
        download_registry_index(repo_root=repo, release_tag="tag/with/slash", fallback_build=False)
    with pytest.raises(RegistryReleaseError, match="https://"):
        download_registry_index(repo_root=repo, base_url="http://github.com/Harlan144/Agents4Bio", fallback_build=False)
    with pytest.raises(RegistryReleaseError, match="untrusted release URL"):
        registry_release._validate_https_release_url("https://evil.example.com/registry_v1.sqlite.gz")

    # verify_index_file passes on valid index and fails on missing table
    plan = compute_v1_index_plan(reg_dir, reg_dir / "seed_terms.yaml")
    reg = Registry.load(repo_root=repo)
    reg.close()
    assert verify_index_file(plan["index_path"], plan["digest"]) is True
    missing_tbl = tmp_path / "missing_tbl.sqlite"
    with sqlite3.connect(missing_tbl) as conn:
        conn.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
        conn.execute("INSERT INTO meta VALUES ('snapshot_sha256_format', ?)", (plan["digest"],))
    assert verify_index_file(missing_tbl, plan["digest"]) is False

    # CLI round-trip for build-registry-release and fetch-registry-index
    out_bundle = tmp_path / "cli_bundle"
    monkeypatch.chdir(repo)
    rc = cli.main(["build-registry-release", "--out-dir", str(out_bundle), "--json"])
    assert rc == 0
    built_json = json.loads(capsys.readouterr().out)
    assert built_json["snapshot_sha256_format"] == plan["digest"]

    # Remove built sqlite and download back via CLI
    plan["index_path"].unlink()
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: Path(built_json["meta_path"]).read_bytes(),
        REGISTRY_SHA_ASSET_NAME: Path(built_json["sha256_path"]).read_bytes(),
        REGISTRY_ASSET_NAME: Path(built_json["archive_path"]).read_bytes(),
    })
    rc_dl = cli.main(["fetch-registry-index", "--no-fallback", "--json"])
    assert rc_dl == 0
    dl_json = json.loads(capsys.readouterr().out)
    assert dl_json["status"] == "downloaded"
    assert plan["index_path"].is_file()


def test_registry_release_and_consumer_workflows_are_wired_safely() -> None:
    rel_raw = (REPO_ROOT / ".github" / "workflows" / "registry_index.yml").read_text(encoding="utf-8")
    rel_wf = yaml.safe_load(rel_raw)
    on_cfg = rel_wf.get("on", rel_wf.get(True))
    assert isinstance(on_cfg, dict)
    assert set(on_cfg.keys()) == {"push", "workflow_dispatch"}
    assert "registry/species/*.gz" in on_cfg["push"]["paths"]
    assert "src/a4b/_release.py" in on_cfg["push"]["paths"]
    assert rel_wf["permissions"] == {}
    assert rel_wf["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert rel_wf["jobs"]["publish"]["permissions"] == {"contents": "write"}
    expected_guard = "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert rel_wf["jobs"]["build"]["if"] == expected_guard
    assert rel_wf["jobs"]["publish"]["if"] == expected_guard
    publish_runs = "\n".join(str(s.get("run", "")) for s in rel_wf["jobs"]["publish"]["steps"])
    assert "sha256sum -c registry_v1.sqlite.gz.sha256" in publish_runs
    for job in rel_wf["jobs"].values():
        for step in job["steps"]:
            if "run" in step:
                assert "${{" not in step["run"]

    # Gate, Pages, and Health Check stay strictly isolated from prebuilt registry downloads
    for wf_name in ("paper_gate.yml", "pages.yml", "health_check.yml"):
        raw = (REPO_ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
        assert "fetch-registry-index" not in raw

    # CI uses its own cache namespace (never overwriting the paper gate's key) and skips fetch on registry PRs
    ci_raw = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_wf = yaml.safe_load(ci_raw)
    assert 'a4b fetch-registry-index --repo "$GH_REPO"' in ci_raw
    assert "registry/species/*.gz" in ci_raw
    for job_name in ("tests", "check-stored-papers"):
        cache_keys = [
            (s.get("with") or {}).get("key", "")
            for s in ci_wf["jobs"][job_name]["steps"]
            if str(s.get("uses", "")).startswith("actions/cache")
        ]
        assert any(k.startswith("a4b-registry-ci-") for k in cache_keys)
        assert not any(k.startswith("a4b-registry-${") for k in cache_keys)
        steps_runs = "\n".join(str(s.get("run", "")) for s in ci_wf["jobs"][job_name]["steps"])
        assert "src/a4b/registry" in steps_runs
        assert "${{" not in steps_runs


def test_release_security_fallbacks_and_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(INDEX_ENV, raising=False)
    assert DEFAULT_GITHUB_REPO == "Harlan144/Agents4Bio"
    assert REGISTRY_RELEASE_TAG == "registry-index-latest"
    urls, _ = registry_release._release_urls("owner/repo", "v2-test", None)
    assert urls["archive"] == "https://github.com/owner/repo/releases/download/v2-test/registry_v1.sqlite.gz"

    # First URL and redirect validation reject non-HTTPS and untrusted hosts before opening sockets
    opener_calls: list[object] = []

    def fail_opener(*args: object, **kwargs: object) -> object:
        opener_calls.append(args)
        raise AssertionError("build_opener must not run on an untrusted URL")

    with monkeypatch.context() as mp:
        mp.setattr(urllib.request, "build_opener", fail_opener)
        with pytest.raises(RegistryReleaseError, match="untrusted release URL"):
            registry_release._urlopen_release("http://github.com/Harlan144/Agents4Bio/releases/download/x/y", timeout=5)
        assert not opener_calls
    redir = registry_release._ReleaseRedirectHandler()
    req = urllib.request.Request("https://github.com/Harlan144/Agents4Bio/releases/download/x/y")
    with pytest.raises(RegistryReleaseError, match="untrusted release URL"):
        redir.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/z")  # type: ignore[arg-type]
    with pytest.raises(RegistryReleaseError, match="untrusted release URL"):
        redir.redirect_request(req, None, 302, "Found", {}, "http://github.com/Harlan144/Agents4Bio/x")  # type: ignore[arg-type]
    custom_redir = registry_release._ReleaseRedirectHandler(frozenset({"mirror.example.com"}))
    assert custom_redir.redirect_request(req, None, 302, "Found", {}, "https://mirror.example.com/x") is not None  # type: ignore[arg-type]
    with pytest.raises(RegistryReleaseError, match="untrusted release URL"):
        custom_redir.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/z")  # type: ignore[arg-type]

    # Setup genuine bundle on synthetic repo
    src_repo, _ = _make_synth_repo(tmp_path / "src_repo")
    built = build_registry_release_bundle(tmp_path / "bundle", repo_root=src_repo)
    meta_bytes = Path(built["meta_path"]).read_bytes()
    meta_obj = json.loads(meta_bytes)
    sha_bytes = Path(built["sha256_path"]).read_bytes()
    gz_bytes = Path(built["archive_path"]).read_bytes()

    # Metadata/checksum validation edge cases
    assert len(meta_obj["registry_code_sha256"]) == 64
    with pytest.raises(RegistryReleaseError, match="unexpected contents"):
        registry_release._parse_sha256_file(f"{meta_obj['gz_sha256']}  other_file.sqlite.gz\n".encode("utf-8"))
    bad_gz_size_meta = json.dumps(dict(meta_obj, gz_size_bytes=MAX_COMPRESSED_BYTES + 1)).encode("utf-8")
    with pytest.raises(RegistryReleaseError, match="invalid gz_size_bytes"):
        registry_release._validate_remote_meta(bad_gz_size_meta, sha_bytes)

    # CLI defaults and --no-fallback behavior
    cli_repo, cli_reg = _make_synth_repo(tmp_path / "cli_defaults")
    seen_urls = _install_fake_release(monkeypatch, {})
    monkeypatch.chdir(cli_repo)
    rc_nf = cli.main(["fetch-registry-index", "--no-fallback"])
    assert rc_nf == 2
    assert "fetch-registry-index failed:" in capsys.readouterr().err
    assert seen_urls == [
        f"https://github.com/{DEFAULT_GITHUB_REPO}/releases/download/{REGISTRY_RELEASE_TAG}/{REGISTRY_META_ASSET_NAME}"
    ]
    assert not (cli_reg / "build" / "registry_v1.sqlite").exists()

    # F1: http.client.IncompleteRead triggers fallback and prints fallback notice
    f1_repo, f1_reg = _make_synth_repo(tmp_path / "f1_repo")

    class _TruncatedStream:
        def __enter__(self) -> "_TruncatedStream":
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def read(self, *args: object) -> bytes:
            raise http.client.IncompleteRead(b"partial", 512)

    def open_truncated(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> object:
        registry_release._validate_https_release_url(url, allow_custom_hosts=extra_hosts)
        name = url.rsplit("/", 1)[-1]
        if name == REGISTRY_META_ASSET_NAME:
            return _FakeResponse(meta_bytes)
        if name == REGISTRY_SHA_ASSET_NAME:
            return _FakeResponse(sha_bytes)
        return _TruncatedStream()

    monkeypatch.setattr(registry_release, "_urlopen_release", open_truncated)
    f1_res = download_registry_index(repo_root=f1_repo, fallback_build=True)
    assert f1_res["status"] == "rebuilt"
    assert "building locally..." in capsys.readouterr().err
    assert (f1_reg / "build" / "registry_v1.sqlite").is_file()

    # F2: Existing corrupted index is unlinked and cleanly rebuilt rather than treated as cached or kept broken
    plan_f1 = compute_v1_index_plan(f1_reg, f1_reg / "seed_terms.yaml")
    with sqlite3.connect(plan_f1["index_path"]) as conn:
        conn.execute("DROP TABLE orthologs")
    assert verify_index_file(plan_f1["index_path"], plan_f1["digest"]) is False
    _install_fake_release(monkeypatch, {})
    f2_res = download_registry_index(repo_root=f1_repo, fallback_build=True)
    assert f2_res["status"] == "rebuilt"
    assert verify_index_file(plan_f1["index_path"], plan_f1["digest"]) is True

    # quick_check catches DB corruption even when tables/meta row remain intact
    corrupt_db = tmp_path / "corrupt_qc.sqlite"
    corrupt_db.write_bytes(plan_f1["index_path"].read_bytes())
    with sqlite3.connect(corrupt_db) as conn:
        # Add an indexed B-tree on terms and insert rows so page corruption hits an interior index page
        for i in range(100):
            conn.execute(
                "INSERT INTO keys VALUES (?, ?, 0)",
                (f"synthetic_term_{i:04d}_" + ("x" * 60), 1),
            )
        conn.commit()
    raw = bytearray(corrupt_db.read_bytes())
    assert len(raw) >= 16384
    raw[-2048:] = b"\xff" * 2048
    corrupt_db.write_bytes(bytes(raw))
    assert verify_index_file(corrupt_db, plan_f1["digest"]) is False

    # F4: Decompression stops promptly when exceeding declared sqlite_size_bytes (without waiting for 2 GiB cap)
    bomb4 = b"\x00" * (4 * 1024 * 1024)
    bomb4_gz = gzip.compress(bomb4)
    bomb4_gz_sha = hashlib.sha256(bomb4_gz).hexdigest()
    bomb4_meta = dict(
        meta_obj,
        sqlite_sha256=hashlib.sha256(bomb4).hexdigest(),
        sqlite_size_bytes=1024,
        gz_sha256=bomb4_gz_sha,
        gz_size_bytes=len(bomb4_gz),
    )
    f4_repo, _ = _make_synth_repo(tmp_path / "f4_repo")
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(bomb4_meta).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: f"{bomb4_gz_sha}  {REGISTRY_ASSET_NAME}\n".encode("utf-8"),
        REGISTRY_ASSET_NAME: bomb4_gz,
    })
    with pytest.raises(RegistryReleaseError, match="exceeded limit \\(1024 bytes\\)"):
        download_registry_index(repo_root=f4_repo, fallback_build=False)

    # F5: registry_code_sha256 mismatch refuses download and falls back when allowed
    stale_code_meta = dict(meta_obj, registry_code_sha256="f" * 64)
    _install_fake_release(monkeypatch, {
        REGISTRY_META_ASSET_NAME: json.dumps(stale_code_meta).encode("utf-8"),
        REGISTRY_SHA_ASSET_NAME: sha_bytes,
        REGISTRY_ASSET_NAME: gz_bytes,
    })
    with pytest.raises(RegistryReleaseError, match="registry_code_sha256"):
        download_registry_index(repo_root=f4_repo, fallback_build=False)
    f5_res = download_registry_index(repo_root=f4_repo, fallback_build=True)
    assert f5_res["status"] == "rebuilt"
    assert "registry_code_sha256" in f5_res["reason"]


def test_registry_download_allows_slow_multi_chunk_stream_beyond_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(INDEX_ENV, raising=False)
    src_repo, _ = _make_synth_repo(tmp_path / "src_repo")
    built = build_registry_release_bundle(tmp_path / "bundle", repo_root=src_repo)
    meta_bytes = Path(built["meta_path"]).read_bytes()
    sha_bytes = Path(built["sha256_path"]).read_bytes()
    gz_bytes = Path(built["archive_path"]).read_bytes()
    assert len(gz_bytes) >= 3

    split1 = len(gz_bytes) // 3
    split2 = (2 * len(gz_bytes)) // 3
    chunks = [gz_bytes[:split1], gz_bytes[split1:split2], gz_bytes[split2:]]

    class _ChunkedStream:
        def __init__(self, parts: list[bytes]) -> None:
            self._parts = list(parts)

        def read(self, _n: int = -1) -> bytes:
            return self._parts.pop(0) if self._parts else b""

        def __enter__(self) -> "_ChunkedStream":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    clock = [0.0]

    def advancing_monotonic() -> float:
        clock[0] += 50.0
        return clock[0]

    def fake_urlopen(url: str, *, timeout: int, extra_hosts: frozenset[str] = frozenset()) -> object:
        name = url.rsplit("/", 1)[-1]
        if name == REGISTRY_META_ASSET_NAME:
            return _FakeResponse(meta_bytes)
        if name == REGISTRY_SHA_ASSET_NAME:
            return _FakeResponse(sha_bytes)
        return _ChunkedStream(chunks)

    dl_repo, _ = _make_synth_repo(tmp_path / "dl_repo")
    monkeypatch.setattr(registry_release, "_urlopen_release", fake_urlopen)
    monkeypatch.setattr(_release.time, "monotonic", advancing_monotonic)

    res = download_registry_index(repo_root=dl_repo, fallback_build=False, timeout=10)
    assert res["status"] == "downloaded"
    assert Path(res["index_path"]).is_file()
