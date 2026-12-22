"""Lab Server Phase 0 tests: bundle packing, deploy_site, FastAPI/uvicorn server, install.sh, nginx, and workflow."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from typing import Any, Iterator
import urllib.error
import urllib.request
import zipfile

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "server"))

import a4b.server as a4b_server  # noqa: E402
from a4b.server import create_app, validate_bundle_dir  # noqa: E402
import deploy_site  # noqa: E402
import pack_site_bundle  # noqa: E402

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
COMMIT_C = "c" * 40


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else None
        if host in {"127.0.0.1", "::1", "localhost"}:
            return orig_connect(self, address)
        raise RuntimeError(f"tests must not touch external network: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


def _free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    try:
        ports: list[int] = []
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            ports.append(int(sock.getsockname()[1]))
        return ports
    finally:
        for sock in sockets:
            sock.close()


def _free_port() -> int:
    return _free_ports(1)[0]


def _make_install_python_wrapper(
    dest_dir: Path,
    *,
    name: str = "install_py_wrap.sh",
    port_map: dict[int, int] | None = None,
) -> Path:
    """Wrap sys.executable so install.sh preflight probes ephemeral ports instead of shared 8090-8092."""
    fixed_json = json.dumps({str(k): int(v) for k, v in (port_map or {}).items()})
    wrapper = dest_dir / name
    wrapper.write_text(
        "#!/bin/bash\n"
        'if [[ "${1:-}" == "-I" && "${2:-}" == "-c" && "${3:-}" == *"is_listening"* ]]; then\n'
        f'  exec "{sys.executable}" -I - "$3" "$4" "$5" <<\'PY\'\n'
        "import json, socket, sys\n"
        f"fixed = json.loads({fixed_json!r})\n"
        "code = sys.argv[1]\n"
        "raw_ports = [int(sys.argv[2]), int(sys.argv[3])]\n"
        "held = []\n"
        "mapped = []\n"
        "try:\n"
        "    for p in raw_ports:\n"
        "        key = str(p)\n"
        "        if key in fixed:\n"
        "            mapped.append(fixed[key])\n"
        "        elif p in (8090, 8091, 8092):\n"
        "            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
        "            s.bind(('127.0.0.1', 0))\n"
        "            held.append(s)\n"
        "            mapped.append(int(s.getsockname()[1]))\n"
        "        else:\n"
        "            mapped.append(p)\n"
        "finally:\n"
        "    for s in held:\n"
        "        s.close()\n"
        "sys.argv = ['-c', str(mapped[0]), str(mapped[1])]\n"
        "exec(compile(code, '<preflight>', 'exec'), {'__name__': '__main__'})\n"
        "PY\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def _create_min_map_sqlite(
    db_path: Path,
    *,
    build_commit: str,
    built_at: str = "2026-12-08T12:00:00Z",
    with_quote_col: bool = False,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        quote_col = ", quote TEXT" if with_quote_col else ""
        conn.executescript(
            f"""
            CREATE TABLE meta (
                schema_version TEXT NOT NULL,
                built_at TEXT NOT NULL,
                build_commit TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                link_count INTEGER NOT NULL,
                edge_count INTEGER NOT NULL,
                single_claim_link_count INTEGER NOT NULL,
                method_performance_claim_count INTEGER NOT NULL,
                open_targets_row_count INTEGER NOT NULL,
                license TEXT NOT NULL
            );
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL
                {quote_col}
            );
            """
        )
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("0.1", built_at, build_commit, 3, 12, 8, 5, 2, 3, 1, 4, "CC BY 4.0"),
        )
        conn.commit()
    finally:
        conn.close()


def _make_site_release_and_wheels(
    root: Path,
    *,
    build_commit: str = COMMIT_A,
    db_commit: str | None = None,
    built_at: str = "2026-12-08T12:00:00Z",
    with_quote_col: bool = False,
    index_body: str = "<!doctype html><html><body><h1>Agents for Biology</h1></body></html>\n",
) -> tuple[Path, Path, Path]:
    site_dir = root / "site_src"
    rel_dir = root / "release_src"
    wheels_dir = root / "wheels_src"
    site_dir.mkdir(parents=True, exist_ok=True)
    rel_dir.mkdir(parents=True, exist_ok=True)
    wheels_dir.mkdir(parents=True, exist_ok=True)

    (site_dir / "index.html").write_text(index_body, encoding="utf-8")
    (site_dir / "map").mkdir(exist_ok=True)
    (site_dir / "map" / "index.html").write_text("<html><body>Map</body></html>\n", encoding="utf-8")
    (site_dir / "assets").mkdir(exist_ok=True)
    (site_dir / "assets" / "app.js").write_text("console.log('ok');\n", encoding="utf-8")

    db_path = rel_dir / "a4b_map.sqlite"
    _create_min_map_sqlite(
        db_path,
        build_commit=db_commit if db_commit is not None else build_commit[:7],
        built_at=built_at,
        with_quote_col=with_quote_col,
    )
    db_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    (rel_dir / "a4b_map.sqlite.sha256").write_text(f"{db_sha}  a4b_map.sqlite\n", encoding="utf-8")
    (rel_dir / "LICENSE-DATA.md").write_text("CC BY 4.0\n", encoding="utf-8")

    (wheels_dir / "a4b-0.1.0-py3-none-any.whl").write_bytes(b"wheel-a4b\n")
    (wheels_dir / "fastapi-0.165.2-py3-none-any.whl").write_bytes(b"wheel-fastapi\n")
    return site_dir, rel_dir, wheels_dir


def _build_custom_bundle(
    out_dir: Path,
    *,
    build_commit: str = COMMIT_A,
    built_at: str = "2026-12-08T12:00:00Z",
    members: list[tuple[tarfile.TarInfo, bytes | None]],
    map_sqlite_sha256: str = "0" * 64,
) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    tar_path = out_dir / "site-bundle.tar.gz"
    with tar_path.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for ti, data in members:
                    if data is None:
                        tf.addfile(ti)
                    else:
                        ti.size = len(data)
                        tf.addfile(ti, io.BytesIO(data))
    tar_bytes = tar_path.read_bytes()
    manifest = {
        "schema_version": 1,
        "build_commit": build_commit,
        "built_at": built_at,
        "bundle_sha256": hashlib.sha256(tar_bytes).hexdigest(),
        "bundle_size_bytes": len(tar_bytes),
        "map_sqlite_sha256": map_sqlite_sha256,
    }
    (out_dir / "site-bundle.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return out_dir


def _reg_ti(name: str, data: bytes) -> tuple[tarfile.TarInfo, bytes]:
    ti = tarfile.TarInfo(name=name)
    ti.type = tarfile.REGTYPE
    ti.size = len(data)
    ti.mode = 0o644
    return ti, data


# ---------------------------------------------------------------- 1. pack_site_bundle.py


def test_pack_site_bundle_deterministic_roundtrip_and_cli(tmp_path: Path) -> None:
    site_dir, rel_dir, wheels_dir = _make_site_release_and_wheels(tmp_path / "inputs", build_commit=COMMIT_A)
    out1 = tmp_path / "out1"
    out2 = tmp_path / "out2"

    res1 = pack_site_bundle.pack_site_bundle(
        site_dir,
        rel_dir,
        wheels_dir,
        out1,
        build_commit=COMMIT_A,
        built_at="2026-12-08T12:00:00Z",
    )
    time.sleep(0.02)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(REPO_ROOT / "scripts" / "pack_site_bundle.py"),
            "--site-dir",
            str(site_dir),
            "--release-dir",
            str(rel_dir),
            "--wheels-dir",
            str(wheels_dir),
            "--out-dir",
            str(out2),
            "--build-commit",
            COMMIT_A,
            "--built-at",
            "2026-12-08T12:00:00Z",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    res2 = json.loads(proc.stdout)

    assert res1["bundle_sha256"] == res2["bundle_sha256"]
    assert (out1 / "site-bundle.tar.gz").read_bytes() == (out2 / "site-bundle.tar.gz").read_bytes()

    manifest = json.loads((out1 / "site-bundle.json").read_text(encoding="utf-8"))
    assert manifest == {
        "schema_version": 1,
        "build_commit": COMMIT_A,
        "built_at": "2026-12-08T12:00:00Z",
        "bundle_sha256": res1["bundle_sha256"],
        "bundle_size_bytes": (out1 / "site-bundle.tar.gz").stat().st_size,
        "map_sqlite_sha256": res1["map_sqlite_sha256"],
    }

    with tarfile.open(out1 / "site-bundle.tar.gz", "r:gz") as tf:
        names = tf.getnames()
        assert names == [
            "map/LICENSE-DATA.md",
            "map/a4b_map.sqlite",
            "map/a4b_map.sqlite.sha256",
            "meta/bundle_meta.json",
            "site/assets/app.js",
            "site/index.html",
            "site/map/index.html",
            "wheels/a4b-0.1.0-py3-none-any.whl",
            "wheels/fastapi-0.165.2-py3-none-any.whl",
            "wheels/requirements-lock.txt",
        ]
        for member in tf.getmembers():
            assert member.isreg()
            assert member.mtime == 0
            assert member.uid == 0 and member.gid == 0
        meta_inside = json.loads(tf.extractfile("meta/bundle_meta.json").read().decode("utf-8"))
        assert meta_inside["build_commit"] == COMMIT_A
        assert "api_image_digest" not in meta_inside
        assert meta_inside["wheels_sha256"] == {
            "a4b-0.1.0-py3-none-any.whl": hashlib.sha256(b"wheel-a4b\n").hexdigest(),
            "fastapi-0.165.2-py3-none-any.whl": hashlib.sha256(b"wheel-fastapi\n").hexdigest(),
        }
        lock_inside = tf.extractfile("wheels/requirements-lock.txt").read().decode("utf-8")
        assert f"a4b[server]==0.1.0 --hash=sha256:{hashlib.sha256(b'wheel-a4b\n').hexdigest()}" in lock_inside
        assert f"fastapi==0.165.2 --hash=sha256:{hashlib.sha256(b'wheel-fastapi\n').hexdigest()}" in lock_inside


def test_pack_site_bundle_refuses_symlinks_hardlinks_bad_commits_wheels_and_oversize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_dir, rel_dir, wheels_dir = _make_site_release_and_wheels(tmp_path / "base", build_commit=COMMIT_A)

    for bad_commit in ("abc1234", "z" * 40, "a" * 39, "a" * 41, "A" * 40):
        with pytest.raises(ValueError, match="build_commit"):
            pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, tmp_path / "o1", build_commit=bad_commit)

    # Symlink in site_dir
    (site_dir / "leak.txt").symlink_to("/etc/passwd")
    with pytest.raises(ValueError, match="symlink"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, tmp_path / "o3", build_commit=COMMIT_A)
    (site_dir / "leak.txt").unlink()

    # Hardlink in site_dir
    outside = tmp_path / "outside.txt"
    outside.write_text("shared inode\n", encoding="utf-8")
    os.link(outside, site_dir / "hard.txt")
    with pytest.raises(ValueError, match="hardlink"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, tmp_path / "o4", build_commit=COMMIT_A)
    (site_dir / "hard.txt").unlink()

    # Special file (FIFO) in site_dir
    os.mkfifo(site_dir / "pipe.fifo")
    with pytest.raises(ValueError, match="special file"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, tmp_path / "o5", build_commit=COMMIT_A)
    (site_dir / "pipe.fifo").unlink()

    # Empty or invalid wheels_dir
    empty_wheels = tmp_path / "empty_wheels"
    empty_wheels.mkdir()
    with pytest.raises(ValueError, match="no wheel files"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_dir, empty_wheels, tmp_path / "ow1", build_commit=COMMIT_A)

    no_a4b_wheels = tmp_path / "no_a4b_wheels"
    no_a4b_wheels.mkdir()
    (no_a4b_wheels / "fastapi-0.165.2-py3-none-any.whl").write_bytes(b"x")
    with pytest.raises(ValueError, match="a4b-"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_dir, no_a4b_wheels, tmp_path / "ow2", build_commit=COMMIT_A)

    # SQLite containing quote column or mismatched build_commit
    _, rel_quote, _ = _make_site_release_and_wheels(tmp_path / "q", build_commit=COMMIT_A, with_quote_col=True)
    with pytest.raises(ValueError, match="quote"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_quote, wheels_dir, tmp_path / "o6", build_commit=COMMIT_A)

    _, rel_wrong_commit, _ = _make_site_release_and_wheels(tmp_path / "wc", build_commit=COMMIT_A, db_commit="fffffff")
    with pytest.raises(ValueError, match="build_commit"):
        pack_site_bundle.pack_site_bundle(
            site_dir, rel_wrong_commit, wheels_dir, tmp_path / "o7", build_commit=COMMIT_A
        )

    # Compressed and unpacked size caps enforced independently
    with monkeypatch.context() as mp:
        mp.setattr(pack_site_bundle, "MAX_UNPACKED_BYTES", 128)
        with pytest.raises(ValueError, match="size cap|exceeds"):
            pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, tmp_path / "o8u", build_commit=COMMIT_A)
    monkeypatch.setattr(pack_site_bundle, "MAX_BUNDLE_BYTES", 128)
    with pytest.raises(ValueError, match="compressed bundle size|outside"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, tmp_path / "o8", build_commit=COMMIT_A)


def test_pack_site_bundle_member_cap_pax_cap_blank_built_at_and_uri_special_chars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_dir, rel_dir, wheels_dir = _make_site_release_and_wheels(tmp_path / "base", build_commit=COMMIT_A)

    # Member count cap enforced before touching out_dir
    out_mem = tmp_path / "out_mem"
    with monkeypatch.context() as mp:
        mp.setattr(pack_site_bundle, "MAX_ARCHIVE_MEMBERS", 5)
        with pytest.raises(ValueError, match="member"):
            pack_site_bundle.pack_site_bundle(site_dir, rel_dir, wheels_dir, out_mem, build_commit=COMMIT_A)
    assert not out_mem.exists()

    # Oversized PAX path header refused
    with monkeypatch.context() as mp:
        mp.setattr(pack_site_bundle, "MAX_PAX_HEADER_CHARS", 120)
        long_dir = site_dir / ("a" * 130)
        long_dir.mkdir()
        (long_dir / "x.txt").write_text("hi\n", encoding="utf-8")
        with pytest.raises(ValueError, match="pax_headers"):
            pack_site_bundle.pack_site_bundle(
                site_dir, rel_dir, wheels_dir, tmp_path / "out_pax", build_commit=COMMIT_A
            )
        (long_dir / "x.txt").unlink()
        long_dir.rmdir()

    # Blank meta.built_at in SQLite must fail loudly (no wall-clock fallback)
    _, rel_blank_ts, _ = _make_site_release_and_wheels(tmp_path / "blank_ts", build_commit=COMMIT_A, built_at="")
    with pytest.raises(ValueError, match="meta.built_at"):
        pack_site_bundle.pack_site_bundle(site_dir, rel_blank_ts, wheels_dir, tmp_path / "out_blank", build_commit=COMMIT_A)

    # Special URI characters ('?' and '#') in path work across pack, deploy, and server
    special_root = tmp_path / "dir?with#chars"
    s_sp, r_sp, w_sp = _make_site_release_and_wheels(special_root / "in", build_commit=COMMIT_A)
    b_sp = special_root / "bundle"
    pack_site_bundle.pack_site_bundle(s_sp, r_sp, w_sp, b_sp, build_commit=COMMIT_A)
    d_sp = special_root / "deploy"
    with monkeypatch.context() as mp:
        mp.setattr(
            deploy_site,
            "_install_release_venv",
            lambda stg, *, python_bin: _fake_venv_dir(stg),
        )
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        rc_sp, res_sp = deploy_site.deploy_site(d_sp, source_dir=b_sp, skip_restart=True)
    assert rc_sp == 0 and res_sp["status"] == "deployed"
    site_resolved, db_resolved = validate_bundle_dir(d_sp / "current")
    assert site_resolved.is_dir()
    assert a4b_server.read_health_payload(db_resolved)["build_commit"] == COMMIT_A[:7]


def _fake_venv_dir(staging_dir: Path) -> Path:
    vpy = staging_dir / "venv" / "bin" / "python"
    vpy.parent.mkdir(parents=True, exist_ok=True)
    vpy.symlink_to(sys.executable)
    return vpy


# ---------------------------------------------------------------- 2. server/deploy_site.py


def test_deploy_site_roundtrip_noop_mismatches_bad_bundles_and_prune(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy_root = tmp_path / "deploy_root"
    monkeypatch.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
    monkeypatch.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)

    site_a, rel_a, wheels_a = _make_site_release_and_wheels(
        tmp_path / "src_a", build_commit=COMMIT_A, index_body="<h1>Release A</h1>\n"
    )
    bundle_a = tmp_path / "bundle_a"
    pack_site_bundle.pack_site_bundle(site_a, rel_a, wheels_a, bundle_a, build_commit=COMMIT_A)

    rc_a, res_a = deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)
    assert rc_a == 0 and res_a["status"] == "deployed"
    prev_target = (deploy_root / "current").resolve(strict=True)
    assert (prev_target / "site" / "index.html").read_text(encoding="utf-8") == "<h1>Release A</h1>\n"
    status_a = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status_a["last_deploy_result"] == "ok" and status_a["build_commit"] == COMMIT_A

    # Re-running with same bundle is a no-op
    rc_noop, res_noop = deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)
    assert rc_noop == 0 and res_noop["status"] == "noop"
    assert (deploy_root / "current").resolve(strict=True) == prev_target

    # Prepare bad bundle B with wrong sha256: 1st & 2nd mismatch warn (rc 0), 3rd fails (rc 1)
    site_b, rel_b, wheels_b = _make_site_release_and_wheels(
        tmp_path / "src_b", build_commit=COMMIT_B, index_body="<h1>Release B</h1>\n"
    )
    bundle_b = tmp_path / "bundle_b"
    pack_site_bundle.pack_site_bundle(site_b, rel_b, wheels_b, bundle_b, build_commit=COMMIT_B)

    bad_sha_dir = tmp_path / "bad_sha"
    bad_sha_dir.mkdir()
    (bad_sha_dir / "site-bundle.tar.gz").write_bytes((bundle_b / "site-bundle.tar.gz").read_bytes())
    b_manifest = json.loads((bundle_b / "site-bundle.json").read_text(encoding="utf-8"))
    (bad_sha_dir / "site-bundle.json").write_text(
        json.dumps({**b_manifest, "bundle_sha256": "0" * 64}), encoding="utf-8"
    )

    rc1, r1 = deploy_site.deploy_site(deploy_root, source_dir=bad_sha_dir, skip_restart=True)
    rc2, r2 = deploy_site.deploy_site(deploy_root, source_dir=bad_sha_dir, skip_restart=True)
    rc3, r3 = deploy_site.deploy_site(deploy_root, source_dir=bad_sha_dir, skip_restart=True)
    assert (rc1, r1["status"], r1["consecutive_mismatches"]) == (0, "warning", 1)
    assert (rc2, r2["status"], r2["consecutive_mismatches"]) == (0, "warning", 2)
    assert (rc3, r3["status"], r3["consecutive_mismatches"]) == (1, "failed", 3)
    assert (deploy_root / "current").resolve(strict=True) == prev_target

    # json without bundle (missing site-bundle.tar.gz): reset counter via no-op, then test 3 failures
    assert deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)[0] == 0
    json_only = tmp_path / "json_only"
    json_only.mkdir()
    (json_only / "site-bundle.json").write_text(json.dumps(b_manifest), encoding="utf-8")
    assert deploy_site.deploy_site(deploy_root, source_dir=json_only, skip_restart=True)[0] == 0
    assert deploy_site.deploy_site(deploy_root, source_dir=json_only, skip_restart=True)[0] == 0
    rc_j3, r_j3 = deploy_site.deploy_site(deploy_root, source_dir=json_only, skip_restart=True)
    assert rc_j3 == 1 and r_j3["status"] == "failed"
    assert (deploy_root / "current").resolve(strict=True) == prev_target

    # Planted bad tar archives: every single one must fail (rc != 0), leave current untouched, and leave no staging dir
    db_valid = rel_b / "a4b_map.sqlite"
    db_sha = hashlib.sha256(db_valid.read_bytes()).hexdigest()
    meta_bytes = json.dumps(
        {
            "schema_version": 1,
            "build_commit": COMMIT_B,
            "built_at": "2026-12-08T12:00:00Z",
            "map_sqlite_sha256": db_sha,
        }
    ).encode("utf-8")
    base_members = [
        _reg_ti("site/index.html", b"<h1>Valid</h1>"),
        _reg_ti("map/a4b_map.sqlite", db_valid.read_bytes()),
        _reg_ti("map/a4b_map.sqlite.sha256", f"{db_sha}  a4b_map.sqlite\n".encode("utf-8")),
        _reg_ti("wheels/a4b-0.1.0-py3-none-any.whl", b"wheel"),
        _reg_ti("meta/bundle_meta.json", meta_bytes),
    ]

    sym_ti = tarfile.TarInfo("site/sym")
    sym_ti.type = tarfile.SYMTYPE
    sym_ti.linkname = "/etc/passwd"

    lnk_ti = tarfile.TarInfo("site/hard")
    lnk_ti.type = tarfile.LNKTYPE
    lnk_ti.linkname = "site/index.html"

    fifo_ti = tarfile.TarInfo("site/fifo")
    fifo_ti.type = tarfile.FIFOTYPE

    bad_cases: list[tuple[str, list[tuple[tarfile.TarInfo, bytes | None]]]] = [
        ("dotdot", [*base_members, _reg_ti("site/../escape.txt", b"bad")]),
        ("abspath", [*base_members, _reg_ti("/etc/passwd", b"bad")]),
        ("symlink", [*base_members, (sym_ti, None)]),
        ("hardlink", [*base_members, (lnk_ti, None)]),
        ("fifo", [*base_members, (fifo_ti, None)]),
        ("duplicate", [*base_members, _reg_ti("site/index.html", b"dup")]),
        ("outside_prefix", [*base_members, _reg_ti("other/file.txt", b"bad")]),
        ("missing_index", base_members[1:]),
        ("empty_index", [_reg_ti("site/index.html", b""), *base_members[1:]]),
    ]
    for label, members in bad_cases:
        bad_dir = _build_custom_bundle(
            tmp_path / f"planted_{label}",
            build_commit=COMMIT_B,
            members=members,
            map_sqlite_sha256=db_sha,
        )
        rc, res = deploy_site.deploy_site(deploy_root, source_dir=bad_dir, skip_restart=True)
        assert rc == 1, f"{label} unexpectedly succeeded: {res}"
        assert res["status"] == "failed"
        assert (deploy_root / "current").resolve(strict=True) == prev_target
        status_doc = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
        assert status_doc["last_deploy_result"] == "failed"
        assert not [p for p in (deploy_root / "releases").iterdir() if p.name.startswith(".staging-")]

    # SQLite smoke failures: mismatched build_commit and forbidden quote column
    bad_db_commit = tmp_path / "bad_db_commit.sqlite"
    _create_min_map_sqlite(bad_db_commit, build_commit="1234567")
    bad_c_sha = hashlib.sha256(bad_db_commit.read_bytes()).hexdigest()
    bad_c_meta = json.dumps(
        {
            "schema_version": 1,
            "build_commit": COMMIT_B,
            "built_at": "2026-12-08T12:00:00Z",
            "map_sqlite_sha256": bad_c_sha,
        }
    ).encode("utf-8")
    bad_c_dir = _build_custom_bundle(
        tmp_path / "planted_db_commit",
        build_commit=COMMIT_B,
        members=[
            _reg_ti("site/index.html", b"<h1>OK</h1>"),
            _reg_ti("map/a4b_map.sqlite", bad_db_commit.read_bytes()),
            _reg_ti("map/a4b_map.sqlite.sha256", f"{bad_c_sha}  a4b_map.sqlite\n".encode("utf-8")),
            _reg_ti("wheels/a4b-0.1.0-py3-none-any.whl", b"wheel"),
            _reg_ti("meta/bundle_meta.json", bad_c_meta),
        ],
        map_sqlite_sha256=bad_c_sha,
    )
    assert deploy_site.deploy_site(deploy_root, source_dir=bad_c_dir, skip_restart=True)[0] == 1
    assert (deploy_root / "current").resolve(strict=True) == prev_target

    bad_db_quote = tmp_path / "bad_db_quote.sqlite"
    _create_min_map_sqlite(bad_db_quote, build_commit=COMMIT_B[:7], with_quote_col=True)
    bad_q_sha = hashlib.sha256(bad_db_quote.read_bytes()).hexdigest()
    bad_q_meta = json.dumps(
        {
            "schema_version": 1,
            "build_commit": COMMIT_B,
            "built_at": "2026-12-08T12:00:00Z",
            "map_sqlite_sha256": bad_q_sha,
        }
    ).encode("utf-8")
    bad_q_dir = _build_custom_bundle(
        tmp_path / "planted_db_quote",
        build_commit=COMMIT_B,
        members=[
            _reg_ti("site/index.html", b"<h1>OK</h1>"),
            _reg_ti("map/a4b_map.sqlite", bad_db_quote.read_bytes()),
            _reg_ti("map/a4b_map.sqlite.sha256", f"{bad_q_sha}  a4b_map.sqlite\n".encode("utf-8")),
            _reg_ti("wheels/a4b-0.1.0-py3-none-any.whl", b"wheel"),
            _reg_ti("meta/bundle_meta.json", bad_q_meta),
        ],
        map_sqlite_sha256=bad_q_sha,
    )
    assert deploy_site.deploy_site(deploy_root, source_dir=bad_q_dir, skip_restart=True)[0] == 1
    assert (deploy_root / "current").resolve(strict=True) == prev_target

    # Oversize archive refused
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "MAX_BUNDLE_BYTES", 64)
        rc_over, _ = deploy_site.deploy_site(deploy_root, source_dir=bundle_b, skip_restart=True)
        assert rc_over == 1
        assert (deploy_root / "current").resolve(strict=True) == prev_target

    # Keep-5 pruning across 7 successful deploys
    deployed_names: list[str] = []
    for idx in range(7):
        commit = f"{idx + 1:040x}"
        s_i, r_i, w_i = _make_site_release_and_wheels(
            tmp_path / f"prune_src_{idx}",
            build_commit=commit,
            index_body=f"<h1>Release {idx}</h1>\n",
        )
        b_i = tmp_path / f"prune_bundle_{idx}"
        pack_site_bundle.pack_site_bundle(s_i, r_i, w_i, b_i, build_commit=commit)
        rc_i, res_i = deploy_site.deploy_site(deploy_root, source_dir=b_i, skip_restart=True)
        assert rc_i == 0 and res_i["status"] == "deployed"
        deployed_names.append(Path(res_i["release_dir"]).name)

    remaining = sorted(p.name for p in (deploy_root / "releases").iterdir() if p.is_dir())
    assert len(remaining) == 5
    assert set(remaining) == set(deployed_names[-5:])
    assert (deploy_root / "current").resolve(strict=True).name == deployed_names[-1]


def test_deploy_site_https_allowlist_refuses_untrusted_hosts() -> None:
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        deploy_site._validate_https_release_url("http://github.com/Harlan144/Agents4Bio/releases/download/site-latest/x")
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        deploy_site._validate_https_release_url("https://evil.example.com/site-bundle.tar.gz")
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        deploy_site._validate_https_release_url(
            "https://user:pass" + "@github.com/Harlan144/Agents4Bio/releases/download/x/y"
        )
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        deploy_site._validate_https_release_url(
            "https://user" + "@github.com/Harlan144/Agents4Bio/releases/download/x/y"
        )
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        deploy_site._validate_https_release_url("https://github.com:8443/Harlan144/Agents4Bio/releases/download/x/y")
    assert (
        deploy_site._validate_https_release_url("https://github.com:443/Harlan144/Agents4Bio/releases/download/x/y")
        == "https://github.com:443/Harlan144/Agents4Bio/releases/download/x/y"
    )

    redir = deploy_site._ReleaseRedirectHandler()
    req = urllib.request.Request("https://github.com/Harlan144/Agents4Bio/releases/download/site-latest/x")
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        redir.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/x")  # type: ignore[arg-type]
    with pytest.raises(deploy_site.DeployError, match="untrusted release URL"):
        redir.redirect_request(req, None, 302, "Found", {}, "https://objects.githubusercontent.com:8443/x")  # type: ignore[arg-type]


def test_deploy_site_bombs_modes_schema_lock_and_prune_active_old_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy_root = tmp_path / "deploy_root"
    monkeypatch.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
    monkeypatch.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)

    site_a, rel_a, wheels_a = _make_site_release_and_wheels(tmp_path / "src_a", build_commit=COMMIT_A)
    bundle_a = tmp_path / "bundle_a"
    pack_site_bundle.pack_site_bundle(site_a, rel_a, wheels_a, bundle_a, build_commit=COMMIT_A)
    assert deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)[0] == 0
    prev_target = (deploy_root / "current").resolve(strict=True)

    _, rel_b, _ = _make_site_release_and_wheels(tmp_path / "src_b", build_commit=COMMIT_B)
    db_valid = rel_b / "a4b_map.sqlite"
    db_sha = hashlib.sha256(db_valid.read_bytes()).hexdigest()
    meta_bytes = json.dumps(
        {
            "schema_version": 1,
            "build_commit": COMMIT_B,
            "built_at": "2026-12-08T12:00:00Z",
            "map_sqlite_sha256": db_sha,
        }
    ).encode("utf-8")
    valid_members = [
        _reg_ti("site/index.html", b"<h1>Valid</h1>"),
        _reg_ti("map/a4b_map.sqlite", db_valid.read_bytes()),
        _reg_ti("map/a4b_map.sqlite.sha256", f"{db_sha}  a4b_map.sqlite\n".encode("utf-8")),
        _reg_ti("wheels/a4b-0.1.0-py3-none-any.whl", b"wheel"),
        _reg_ti("meta/bundle_meta.json", meta_bytes),
    ]

    # B1: Member-count bomb refused cleanly without touching current
    many_members = [*valid_members, *(_reg_ti(f"site/empty_{i}.txt", b"") for i in range(10))]
    bomb_count_dir = _build_custom_bundle(
        tmp_path / "bomb_count",
        build_commit=COMMIT_B,
        members=many_members,
        map_sqlite_sha256=db_sha,
    )
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "MAX_ARCHIVE_MEMBERS", 6)
        rc_cnt, res_cnt = deploy_site.deploy_site(deploy_root, source_dir=bomb_count_dir, skip_restart=True)
        assert rc_cnt == 1 and "member count" in res_cnt["error"]
        assert (deploy_root / "current").resolve(strict=True) == prev_target

    # B1: Oversized pax_headers refused cleanly
    pax_ti, pax_data = _reg_ti("site/pax.txt", b"ok")
    pax_ti.pax_headers = {"comment": "x" * 200}
    pax_dir = _build_custom_bundle(
        tmp_path / "bomb_pax",
        build_commit=COMMIT_B,
        members=[*valid_members, (pax_ti, pax_data)],
        map_sqlite_sha256=db_sha,
    )
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "MAX_PAX_HEADER_CHARS", 100)
        rc_pax, res_pax = deploy_site.deploy_site(deploy_root, source_dir=pax_dir, skip_restart=True)
        assert rc_pax == 1 and "pax_headers" in res_pax["error"]
        assert (deploy_root / "current").resolve(strict=True) == prev_target

    # F5: MAX_UNPACKED_BYTES bomb (distinct from MAX_BUNDLE_BYTES)
    zeros_ti, zeros_data = _reg_ti("site/zeros.bin", b"\x00" * (128 * 1024))
    bomb_unpacked_dir = _build_custom_bundle(
        tmp_path / "bomb_unpacked",
        build_commit=COMMIT_B,
        members=[*valid_members, (zeros_ti, zeros_data)],
        map_sqlite_sha256=db_sha,
    )
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "MAX_UNPACKED_BYTES", 64 * 1024)
        rc_unp, res_unp = deploy_site.deploy_site(deploy_root, source_dir=bomb_unpacked_dir, skip_restart=True)
        assert rc_unp == 1 and "unpacked" in res_unp["error"]
        assert (deploy_root / "current").resolve(strict=True) == prev_target

    # F1: Abnormal member.mode refused
    for bad_mode in (0o4755, 0o2755, 0o1755, 0o0666):
        m_ti, m_data = _reg_ti("site/badmode.txt", b"x")
        m_ti.mode = bad_mode
        m_dir = _build_custom_bundle(
            tmp_path / f"badmode_{oct(bad_mode)}",
            build_commit=COMMIT_B,
            members=[*valid_members, (m_ti, m_data)],
            map_sqlite_sha256=db_sha,
        )
        rc_m, res_m = deploy_site.deploy_site(deploy_root, source_dir=m_dir, skip_restart=True)
        assert rc_m == 1 and "unsafe mode" in res_m["error"]
        assert (deploy_root / "current").resolve(strict=True) == prev_target

    # F1: DIRTYPE intermediate dirs get chmod 0o755 even under restrictive umask
    dir_ti = tarfile.TarInfo("site/deep/nested/dir/")
    dir_ti.type = tarfile.DIRTYPE
    dir_ti.mode = 0o755
    dir_bundle = _build_custom_bundle(
        tmp_path / "dirtype_bundle",
        build_commit=COMMIT_B,
        members=[*valid_members, (dir_ti, None)],
        map_sqlite_sha256=db_sha,
    )
    old_umask = os.umask(0o077)
    try:
        rc_d, _ = deploy_site.deploy_site(deploy_root, source_dir=dir_bundle, skip_restart=True)
    finally:
        os.umask(old_umask)
    assert rc_d == 0
    cur_rel = (deploy_root / "current").resolve(strict=True)
    for p in (cur_rel / "site" / "deep", cur_rel / "site" / "deep" / "nested", cur_rel / "site" / "deep" / "nested" / "dir"):
        assert (p.stat().st_mode & 0o777) == 0o755

    # F5: Directory/file collisions, meta/bundle_meta.json mismatch, a4b_map.sqlite.sha256 mismatch
    _, rel_c, _ = _make_site_release_and_wheels(tmp_path / "src_c", build_commit=COMMIT_C)
    db_valid_c = rel_c / "a4b_map.sqlite"
    db_sha_c = hashlib.sha256(db_valid_c.read_bytes()).hexdigest()
    meta_bytes_c = json.dumps(
        {
            "schema_version": 1,
            "build_commit": COMMIT_C,
            "built_at": "2026-12-08T12:00:00Z",
            "map_sqlite_sha256": db_sha_c,
        }
    ).encode("utf-8")
    valid_members_c = [
        _reg_ti("site/index.html", b"<h1>Valid</h1>"),
        _reg_ti("map/a4b_map.sqlite", db_valid_c.read_bytes()),
        _reg_ti("map/a4b_map.sqlite.sha256", f"{db_sha_c}  a4b_map.sqlite\n".encode("utf-8")),
        _reg_ti("wheels/a4b-0.1.0-py3-none-any.whl", b"wheel"),
        _reg_ti("meta/bundle_meta.json", meta_bytes_c),
    ]
    dir_collide_ti = tarfile.TarInfo("site/index.html/")
    dir_collide_ti.type = tarfile.DIRTYPE
    dir_collide_ti.mode = 0o755
    file_collide_ti = tarfile.TarInfo("site/sub")
    file_collide_ti.type = tarfile.DIRTYPE
    file_collide_ti.mode = 0o755
    bad_meta_commit = json.dumps(
        {
            "schema_version": 1,
            "build_commit": COMMIT_A,
            "built_at": "2026-12-08T12:00:00Z",
            "map_sqlite_sha256": db_sha_c,
        }
    ).encode("utf-8")
    extra_bad = [
        ("dir_collides_file", [*valid_members_c, (dir_collide_ti, None)]),
        ("file_collides_dir", [*valid_members_c, (file_collide_ti, None), _reg_ti("site/sub", b"x")]),
        ("bundle_meta_commit_mismatch", [*valid_members_c[:4], _reg_ti("meta/bundle_meta.json", bad_meta_commit)]),
        (
            "map_sha_file_mismatch",
            [
                valid_members_c[0],
                valid_members_c[1],
                _reg_ti("map/a4b_map.sqlite.sha256", f"{'0' * 64}  a4b_map.sqlite\n".encode("utf-8")),
                valid_members_c[3],
                valid_members_c[4],
            ],
        ),
    ]
    cur_before_bad = (deploy_root / "current").resolve(strict=True)
    for label, members in extra_bad:
        bd = _build_custom_bundle(
            tmp_path / f"extra_bad_{label}",
            build_commit=COMMIT_C,
            members=members,
            map_sqlite_sha256=db_sha_c,
        )
        assert deploy_site.deploy_site(deploy_root, source_dir=bd, skip_restart=True)[0] == 1, label
        assert (deploy_root / "current").resolve(strict=True) == cur_before_bad

    # F5: SQLite meta.build_commit empty "" and <7-char prefix "abc"
    for short_commit in ("", "abc"):
        bad_db = tmp_path / f"db_{short_commit or 'empty'}.sqlite"
        _create_min_map_sqlite(bad_db, build_commit=short_commit)
        s_sha = hashlib.sha256(bad_db.read_bytes()).hexdigest()
        s_meta = json.dumps(
            {
                "schema_version": 1,
                "build_commit": COMMIT_C,
                "built_at": "2026-12-08T12:00:00Z",
                "map_sqlite_sha256": s_sha,
            }
        ).encode("utf-8")
        s_dir = _build_custom_bundle(
            tmp_path / f"short_{short_commit or 'empty'}",
            build_commit=COMMIT_C,
            members=[
                _reg_ti("site/index.html", b"<h1>OK</h1>"),
                _reg_ti("map/a4b_map.sqlite", bad_db.read_bytes()),
                _reg_ti("map/a4b_map.sqlite.sha256", f"{s_sha}  a4b_map.sqlite\n".encode("utf-8")),
                _reg_ti("wheels/a4b-0.1.0-py3-none-any.whl", b"wheel"),
                _reg_ti("meta/bundle_meta.json", s_meta),
            ],
            map_sqlite_sha256=s_sha,
        )
        assert deploy_site.deploy_site(deploy_root, source_dir=s_dir, skip_restart=True)[0] == 1

    # F5: site-bundle.json schema edge cases
    base_manifest = json.loads((bundle_a / "site-bundle.json").read_text(encoding="utf-8"))
    for bad_json_text in (
        json.dumps({**base_manifest, "bundle_size_bytes": float("nan")}),
        json.dumps({**base_manifest, "schema_version": True}),
        json.dumps({**base_manifest, "bundle_size_bytes": True}),
        json.dumps({**base_manifest, "built_at": "2026-12-08T12:00:00"}),
    ):
        with pytest.raises(deploy_site.DeployError):
            deploy_site._validate_manifest(deploy_site._loads_strict_json(bad_json_text, "site-bundle.json"))
    oversize_manifest_dir = tmp_path / "oversize_manifest"
    oversize_manifest_dir.mkdir()
    (oversize_manifest_dir / "site-bundle.json").write_text("{" + (" " * 1024) + "}", encoding="utf-8")
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "MAX_MANIFEST_BYTES", 128)
        assert deploy_site.deploy_site(deploy_root, source_dir=oversize_manifest_dir, skip_restart=True)[0] == 1

    # F3: '..' rejected in --repo and --tag
    with pytest.raises(deploy_site.DeployError, match="--repo"):
        deploy_site.deploy_site(deploy_root, repo="owner/..", source_dir=bundle_a, skip_restart=True)
    with pytest.raises(deploy_site.DeployError, match="--tag"):
        deploy_site.deploy_site(deploy_root, tag="../evil", source_dir=bundle_a, skip_restart=True)

    # F2: Corrupt state.json writes clean failure line to status.json
    (deploy_root / "state.json").write_text("{corrupt", encoding="utf-8")
    rc_corrupt, res_corrupt = deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)
    assert rc_corrupt == 1 and res_corrupt["status"] == "failed"
    assert json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))["last_deploy_result"] == "failed"

    # F2: Unique fallback when final_dir == active_res + colliding -pid-1
    (deploy_root / "state.json").unlink()
    active_name = (deploy_root / "current").resolve(strict=True).name
    (deploy_root / "releases" / f"{active_name}-{os.getpid()}-1").mkdir(exist_ok=True)
    rc_fb, res_fb = deploy_site.deploy_site(deploy_root, source_dir=dir_bundle, skip_restart=True)
    assert rc_fb == 0 and res_fb["status"] == "deployed"
    assert Path(res_fb["release_dir"]).name == f"{active_name}-{os.getpid()}-2"

    # F2: Broken symlink at final_dir for COMMIT_A
    rel_a_name = f"{COMMIT_A[:12]}-{base_manifest['bundle_sha256'][:8]}"
    broken_dest = deploy_root / "releases" / rel_a_name
    if broken_dest.exists():
        shutil.rmtree(broken_dest)
    broken_dest.symlink_to(tmp_path / "does_not_exist")
    assert broken_dest.is_symlink() and not broken_dest.exists()
    assert deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)[0] == 0

    # F2: flock prevents concurrent deploy_site runs
    lock_fd = os.open(deploy_root / ".deploy.lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(deploy_site.DeployError, match="already in progress"):
            deploy_site.deploy_site(deploy_root, source_dir=bundle_a, skip_restart=True)
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)

    # F5: Keep-5 pruning preserves an older active current release outside the 5 newest
    prune_root = tmp_path / "prune_old_active_root"
    rel_dir_prune = prune_root / "releases"
    rel_dir_prune.mkdir(parents=True)
    rel_dirs: list[Path] = []
    for idx in range(7):
        d = rel_dir_prune / f"rel_{idx}"
        d.mkdir()
        os.utime(d, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))
        rel_dirs.append(d)
    removed = deploy_site._prune_old_releases(
        rel_dir_prune,
        active_target=rel_dirs[0],
        release_order=[d.name for d in rel_dirs],
        keep=5,
    )
    assert removed == ["rel_1"]
    assert sorted(p.name for p in rel_dir_prune.iterdir()) == ["rel_0", "rel_2", "rel_3", "rel_4", "rel_5", "rel_6"]


@pytest.mark.slow
def test_deploy_site_real_venv_wheel_failure_8091_smoke_and_8090_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deploy_root = tmp_path / "live_root"
    site_a, rel_a, wheels_a = _make_site_release_and_wheels(tmp_path / "src_a", build_commit=COMMIT_A)
    bundle_a = tmp_path / "bundle_a"
    pack_site_bundle.pack_site_bundle(site_a, rel_a, wheels_a, bundle_a, build_commit=COMMIT_A)

    # 1. Real python -m venv + pip install --no-index fails loudly when wheels/ has corrupt/incomplete wheels
    if Path("/usr/bin/python3").exists():
        assert deploy_site.DEFAULT_PYTHON_BIN == "/usr/bin/python3"
    bad_whl_root = tmp_path / "bad_whl_root"
    bad_whl_lock = tmp_path / "bad_whl_server_lock.txt"
    fastapi_stub_sha = hashlib.sha256((wheels_a / "fastapi-0.165.2-py3-none-any.whl").read_bytes()).hexdigest()
    bad_whl_lock.write_text(f"fastapi==0.165.2 --hash=sha256:{fastapi_stub_sha}\n", encoding="utf-8")
    rc_bad_whl, res_bad_whl = deploy_site.deploy_site(
        bad_whl_root,
        source_dir=bundle_a,
        python_bin=sys.executable,
        skip_restart=True,
        pinned_lock=bad_whl_lock,
    )
    assert rc_bad_whl == 1
    assert "offline wheel install failed" in res_bad_whl["error"]
    assert not (bad_whl_root / "current").exists()

    # 2. Real 8091 smoke check (_smoke_check_server) against a real unpacked bundle using current python (has fastapi/uvicorn)
    smoke_port = _free_port()
    staging_ok = tmp_path / "staging_ok"
    shutil.copytree(site_a, staging_ok / "site")
    shutil.copytree(rel_a, staging_ok / "map")
    deploy_site._smoke_check_server(
        staging_ok,
        {"build_commit": COMMIT_A},
        venv_python=Path(sys.executable),
        smoke_port=smoke_port,
        timeout=15,
    )

    # Bad 8091 smoke check (missing site/index.html causes server startup exit 1)
    staging_bad = tmp_path / "staging_bad"
    shutil.copytree(staging_ok, staging_bad)
    (staging_bad / "site" / "index.html").unlink()
    with pytest.raises(deploy_site.DeployError, match="smoke server exited"):
        deploy_site._smoke_check_server(
            staging_bad,
            {"build_commit": COMMIT_A},
            venv_python=Path(sys.executable),
            smoke_port=_free_port(),
            timeout=10,
        )

    # 3. Real 8090 live server restart + 30s health poll + automatic rollback on mismatch/timeout
    monkeypatch.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))

    live_commit_holder = {"commit": COMMIT_A[:7]}
    restart_calls: list[str] = []

    class FakeLiveHealth(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                body = json.dumps({"status": "ok", "build_commit": live_commit_holder["commit"]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    live_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLiveHealth)
    serve_port = int(live_srv.server_address[1])
    live_thread = threading.Thread(target=live_srv.serve_forever, daemon=True)
    live_thread.start()
    try:
        # Deploy A successfully with live health check on serve_port
        marker_file = tmp_path / "restart_calls.log"
        restart_script = tmp_path / "fake_restart.py"
        restart_script.write_text(
            f"import pathlib; pathlib.Path({str(marker_file)!r}).open('a').write('restart\\n')\n",
            encoding="utf-8",
        )
        rc_a, res_a = deploy_site.deploy_site(
            deploy_root,
            source_dir=bundle_a,
            smoke_port=_free_port(),
            serve_port=serve_port,
            health_timeout=5,
            restart_cmd=[sys.executable, str(restart_script)],
        )
        assert rc_a == 0 and res_a["status"] == "deployed"
        rel_a_target = (deploy_root / "current").resolve(strict=True)
        assert marker_file.read_text(encoding="utf-8").splitlines() == ["restart"]

        # Deploy B while live server stays stuck on COMMIT_A -> health poll fails & triggers rollback!
        site_b, rel_b, wheels_b = _make_site_release_and_wheels(tmp_path / "src_b", build_commit=COMMIT_B)
        bundle_b = tmp_path / "bundle_b"
        pack_site_bundle.pack_site_bundle(site_b, rel_b, wheels_b, bundle_b, build_commit=COMMIT_B)

        rc_rb, res_rb = deploy_site.deploy_site(
            deploy_root,
            source_dir=bundle_b,
            smoke_port=_free_port(),
            serve_port=serve_port,
            health_timeout=1,
            restart_cmd=[sys.executable, str(restart_script)],
        )
        assert rc_rb == 1
        assert res_rb["status"] == "failed" and res_rb.get("rolled_back") is True
        # current link, state.json, and status.json must all be rolled back to A, and restart called twice (initial + rollback)
        assert (deploy_root / "current").resolve(strict=True) == rel_a_target
        assert json.loads((deploy_root / "state.json").read_text(encoding="utf-8"))["build_commit"] == COMMIT_A
        rb_status = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
        assert rb_status["last_deploy_result"] == "failed"
        assert rb_status["build_commit"] == COMMIT_A
        assert len(marker_file.read_text(encoding="utf-8").splitlines()) == 3
    finally:
        live_srv.shutdown()
        live_srv.server_close()
        live_thread.join(timeout=5)


def test_deploy_site_http_download_redirect_errors_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
    monkeypatch.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)

    site_a, rel_a, wheels_a = _make_site_release_and_wheels(tmp_path / "src_http", build_commit=COMMIT_A)
    bundle_dir = tmp_path / "bundle_http"
    pack_site_bundle.pack_site_bundle(site_a, rel_a, wheels_a, bundle_dir, build_commit=COMMIT_A)
    manifest_bytes = (bundle_dir / "site-bundle.json").read_bytes()
    tar_bytes = (bundle_dir / "site-bundle.tar.gz").read_bytes()
    manifest_obj = json.loads(manifest_bytes.decode("utf-8"))

    state: dict[str, str] = {"mode": "ok"}

    class FakeReleaseHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/site-bundle.json":
                self.send_response(200)
                self.send_header("Content-Length", str(len(manifest_bytes)))
                self.end_headers()
                self.wfile.write(manifest_bytes)
                return
            if self.path == "/site-bundle.tar.gz":
                mode = state["mode"]
                if mode == "ok":
                    self.send_response(302)
                    self.send_header("Location", "/cdn/site-bundle.tar.gz")
                    self.end_headers()
                    return
                if mode == "404":
                    self.send_response(404)
                    self.end_headers()
                    return
                if mode == "500":
                    self.send_response(500)
                    self.end_headers()
                    return
                if mode == "oversize_cl":
                    self.send_response(200)
                    self.send_header("Content-Length", str(deploy_site.MAX_BUNDLE_BYTES + 10))
                    self.end_headers()
                    return
                if mode == "oversize_stream":
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"x" * (manifest_obj["bundle_size_bytes"] + 64))
                    return
                if mode == "timeout":
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(tar_bytes)))
                    self.end_headers()
                    self.wfile.write(tar_bytes[:10])
                    self.wfile.flush()
                    time.sleep(1.5)
                    return
            if self.path == "/cdn/site-bundle.tar.gz":
                self.send_response(200)
                self.send_header("Content-Length", str(len(tar_bytes)))
                self.end_headers()
                self.wfile.write(tar_bytes)
                return
            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeReleaseHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    port = srv.server_address[1]
    try:
        monkeypatch.setattr(deploy_site, "_validate_https_release_url", lambda url: url)
        monkeypatch.setattr(
            deploy_site,
            "_release_asset_url",
            lambda repo, tag, filename: f"http://127.0.0.1:{port}/{filename}",
        )

        # 1. Successful manifest fetch + 302 redirect + archive download
        rc_ok, res_ok = deploy_site.deploy_site(tmp_path / "http_ok", skip_restart=True)
        assert rc_ok == 0 and res_ok["status"] == "deployed"

        # 2. HTTP 404 -> BundleMismatchError
        state["mode"] = "404"
        rc_404, res_404 = deploy_site.deploy_site(tmp_path / "http_404", skip_restart=True)
        assert rc_404 == 0 and res_404["status"] == "warning" and "404" in res_404["error"]

        # 3. HTTP 500 -> DeployError
        state["mode"] = "500"
        rc_500, res_500 = deploy_site.deploy_site(tmp_path / "http_500", skip_restart=True)
        assert rc_500 == 1 and res_500["status"] == "failed" and "500" in res_500["error"]

        # 4. Content-Length > MAX_BUNDLE_BYTES -> DeployError
        state["mode"] = "oversize_cl"
        rc_cl, res_cl = deploy_site.deploy_site(tmp_path / "http_cl", skip_restart=True)
        assert rc_cl == 1 and res_cl["status"] == "failed" and "Content-Length" in res_cl["error"]

        # 5. total > expected_size without Content-Length -> early BundleMismatchError
        state["mode"] = "oversize_stream"
        rc_os, res_os = deploy_site.deploy_site(tmp_path / "http_os", skip_restart=True)
        assert rc_os == 0 and res_os["status"] == "warning" and "expected size" in res_os["error"]

        # 6. Mid-stream timeout -> BundleMismatchError
        state["mode"] = "timeout"
        rc_to, res_to = deploy_site.deploy_site(tmp_path / "http_to", timeout=1, skip_restart=True)
        assert rc_to == 0 and res_to["status"] == "warning"
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)

    # 7. Unreachable local port -> URLError handled cleanly as BundleMismatchError
    with pytest.raises(deploy_site.BundleMismatchError):
        with monkeypatch.context() as mp:
            mp.setattr(deploy_site, "_validate_https_release_url", lambda url: url)
            mp.setattr(deploy_site, "_release_asset_url", lambda r, t, f: f"http://127.0.0.1:{port}/{f}")
            deploy_site._stream_bundle_archive(
                tmp_path / "unused.tar.gz",
                repo="Harlan144/Agents4Bio",
                tag="site-latest",
                source_dir=None,
                expected_sha256="0" * 64,
                expected_size=10,
                timeout=1,
            )


# ---------------------------------------------------------------- 3. FastAPI/uvicorn server (`python -m a4b.server`)


@contextmanager
def _running_uvicorn_subprocess(bundle_dir: Path, *, status_file: Path | None = None) -> Iterator[tuple[str, int]]:
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc: subprocess.Popen[str] | None = None
    port = 0
    last_err = ""
    for attempt in range(5):
        port = _free_port()
        cmd = [
            sys.executable,
            "-m",
            "a4b.server",
            "--bundle",
            str(bundle_dir),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ]
        if status_file is not None:
            cmd.extend(["--status-file", str(status_file)])
        proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        ready = False
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                last_err = proc.stderr.read() if proc.stderr else ""
                break
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                conn.request("GET", "/health")
                resp = conn.getresponse()
                resp.read()
                conn.close()
                if resp.status == 200:
                    ready = True
                    break
            except OSError:
                time.sleep(0.1)
        if ready:
            break
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            raise TimeoutError("uvicorn did not become ready in time")
        if "address already in use" in last_err.lower() and attempt < 4:
            continue
        raise RuntimeError(f"uvicorn exited prematurely: {last_err}")
    assert proc is not None
    try:
        yield "127.0.0.1", port
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def test_fastapi_server_serves_static_health_and_blocks_b2_edge_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_dir, rel_dir, _ = _make_site_release_and_wheels(tmp_path / "src", build_commit=COMMIT_A)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    site_dir.rename(bundle / "site")
    rel_dir.rename(bundle / "map")

    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET\n", encoding="utf-8")
    (bundle / "site" / "escape_link.txt").symlink_to(secret_file)

    # Symlinked --bundle (mirroring deploy_root/current)
    bundle_symlink = tmp_path / "current"
    bundle_symlink.symlink_to(bundle)

    status_path = tmp_path / "status.json"
    app = create_app(bundle_symlink, status_file=status_path)
    client = TestClient(app)

    # 1. Static files and canonical directory redirect
    r_root = client.get("/")
    assert r_root.status_code == 200 and "Agents for Biology" in r_root.text

    r_map = client.get("/map/")
    assert r_map.status_code == 200 and "Map" in r_map.text

    r_redir = client.get("/map", follow_redirects=False)
    assert r_redir.status_code in {301, 307}
    assert r_redir.headers["location"] == "/map/"

    r_js = client.get("/assets/app.js")
    assert r_js.status_code == 200 and "console.log" in r_js.text

    # Trailing slash on regular file returns 404
    assert client.get("/assets/app.js/").status_code == 404

    # Directory without index.html must not expose a listing
    assert client.get("/assets/").status_code == 404

    # P0 serves /health ONLY, NOT /api/health
    assert client.get("/api/health").status_code == 404

    # 2. /health when status.json absent (null fallback), present, and corrupt (generic 500)
    r_h1 = client.get("/health")
    assert r_h1.status_code == 200
    h1 = r_h1.json()
    assert h1["status"] == "ok"
    assert h1["build_commit"] == COMMIT_A[:7]
    assert h1["built_at"] == "2026-12-08T12:00:00Z"
    assert h1["counts"]["papers"] == 3
    assert h1["counts"]["claims"] == 12
    assert h1["deployed_at"] is None
    assert h1["last_deploy_result"] is None
    assert h1["last_deploy_at"] is None

    status_path.write_text(
        json.dumps(
            {
                "deployed_at": "2026-12-08T12:05:00Z",
                "last_deploy_result": "ok",
                "last_deploy_at": "2026-12-08T12:06:00Z",
            }
        ),
        encoding="utf-8",
    )
    h2 = client.get("/health").json()
    assert h2["deployed_at"] == "2026-12-08T12:05:00Z"
    assert h2["last_deploy_result"] == "ok"
    assert h2["last_deploy_at"] == "2026-12-08T12:06:00Z"

    status_path.write_text("{CORRUPT_SECRET_TOKEN", encoding="utf-8")
    r_h500 = client.get("/health")
    assert r_h500.status_code == 500
    assert "CORRUPT_SECRET_TOKEN" not in r_h500.text
    assert r_h500.json() == {"error": "health check failed"}
    status_path.unlink()

    # Raw exception leak protection on /health
    with monkeypatch.context() as mp:
        def boom(_db: Path) -> dict[str, Any]:
            raise RuntimeError("INTERNAL_SECRET_TRACEBACK_TOKEN")

        mp.setattr(a4b_server, "read_health_payload", boom)
        r_boom = client.get("/health")
        assert r_boom.status_code == 500
        assert "INTERNAL_SECRET_TRACEBACK_TOKEN" not in r_boom.text
        assert r_boom.json() == {"error": "health check failed"}

    # 3. HEAD returns headers with empty body
    for hp in ("/", "/health", "/assets/app.js"):
        rh = client.head(hp)
        assert rh.status_code == 200
        assert int(rh.headers["content-length"]) > 0
        assert rh.content == b""

    # 4. B2: /%2fmap, /%2f%2fmap, //, %00, %5c rejected with 400 JSON and NO Location header
    for bad_target in ("/%2fmap", "/%2f%2fmap", "/map//index.html", "/%00", "/%5c"):
        rb = client.get(bad_target, follow_redirects=False)
        assert rb.status_code == 400, f"{bad_target} returned {rb.status_code}"
        assert "location" not in rb.headers
        assert rb.json() == {"error": "bad request"}

    # Traversal and symlink escape blocked with 403
    for trav in ("/%2e%2e/map/a4b_map.sqlite", "/escape_link.txt"):
        rt = client.get(trav, follow_redirects=False)
        assert rt.status_code == 403, f"{trav} returned {rt.status_code}"

    # 5. Non-GET/HEAD methods refused with 405 JSON
    for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
        rm = client.request(method, "/health")
        assert rm.status_code == 405, f"{method} returned {rm.status_code}"
        assert rm.headers.get("allow") == "GET, HEAD"
        assert rm.json() == {"error": "method not allowed"}

    # 6. Wire-level uvicorn check for //evil.com/..., /../../secret.txt, and /%2fmap
    with _running_uvicorn_subprocess(bundle_symlink, status_file=status_path) as (host, port):
        for wire_bad in ("//evil.com/index.html", "//evil.com/health", "/%2fmap", "/%2f%2fmap", "http://evil.com/index.html"):
            conn = http.client.HTTPConnection(host, port, timeout=5)
            try:
                conn.request("GET", wire_bad)
                resp = conn.getresponse()
                body = resp.read()
                assert resp.status == 400, f"wire {wire_bad} returned {resp.status}"
                assert resp.getheader("location") is None
                assert json.loads(body.decode("utf-8")) == {"error": "bad request"}
            finally:
                conn.close()

        conn_trav = http.client.HTTPConnection(host, port, timeout=5)
        try:
            conn_trav.request("GET", "/../../secret.txt")
            resp_trav = conn_trav.getresponse()
            resp_trav.read()
            assert resp_trav.status == 403
        finally:
            conn_trav.close()

    # 7. Startup validation & clean main() exit 1 on missing/bad bundle
    assert a4b_server.main(["--bundle", str(tmp_path / "nonexistent_bundle"), "--port", "8090"]) == 1

    _, rel_quote, _ = _make_site_release_and_wheels(tmp_path / "q_srv", build_commit=COMMIT_A, with_quote_col=True)
    quote_bundle = tmp_path / "quote_bundle"
    (quote_bundle / "site").mkdir(parents=True)
    (quote_bundle / "site" / "index.html").write_text("<h1>OK</h1>\n", encoding="utf-8")
    rel_quote.rename(quote_bundle / "map")
    with pytest.raises(ValueError, match="quote"):
        validate_bundle_dir(quote_bundle)

    (bundle / "site" / "index.html").unlink()
    with pytest.raises(ValueError, match="index.html"):
        validate_bundle_dir(bundle)


# ---------------------------------------------------------------- 4. Workflow, systemd, install.sh, nginx


def test_pages_workflow_systemd_install_sh_and_nginx(tmp_path: Path) -> None:
    pages_raw = (REPO_ROOT / ".github" / "workflows" / "pages.yml").read_text(encoding="utf-8")
    wf = yaml.safe_load(pages_raw)
    wh_job = wf["jobs"]["build-wheelhouse"]
    assert wh_job["permissions"] == {"contents": "read"}
    assert wh_job["env"]["SERVER_PYTHON_VERSION"] == "3.13"
    wh_runs = "\n".join(s.get("run", "") for s in wh_job["steps"])
    wh_cmds = [
        " ".join(line.split())
        for line in wh_runs.replace("\\\n", " ").splitlines()
        if line.strip()
    ]
    wh_install_cmds = [c for c in wh_cmds if re.search(r"\bpip3? install\b", c)]
    wh_download_cmds = [c for c in wh_cmds if re.search(r"\bpip3? download\b", c)]
    assert len(wh_install_cmds) == 1
    assert "--require-hashes" in wh_install_cmds[0]
    assert "--only-binary=:all:" in wh_install_cmds[0]
    assert "-r requirements/ci-core-lock.txt" in wh_install_cmds[0]
    assert "pip wheel --no-deps --no-build-isolation . -w _site_work/wheels" in wh_runs
    assert len(wh_download_cmds) == 1
    assert "--require-hashes" in wh_download_cmds[0]
    assert "--only-binary=:all:" in wh_download_cmds[0]
    assert "--platform manylinux2014_x86_64" in wh_download_cmds[0]
    assert '--python-version "$SERVER_PYTHON_VERSION"' in wh_download_cmds[0]
    assert "-r requirements/server-lock.txt" in wh_download_cmds[0]
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact@") and (s.get("with") or {}).get("name") == "server-wheelhouse"
        for s in wh_job["steps"]
    )

    build_job = wf["jobs"]["build"]
    assert build_job["needs"] == "build-wheelhouse"
    build_runs = "\n".join(s.get("run", "") for s in build_job["steps"])
    assert "pip wheel" not in build_runs
    assert "pip download" not in build_runs
    assert "pack_site_bundle.py" not in build_runs
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact@") and (s.get("with") or {}).get("name") == "site-dist"
        for s in build_job["steps"]
    )

    pack_job = wf["jobs"]["pack-site-bundle"]
    assert pack_job["permissions"] == {"contents": "read"}
    assert pack_job["needs"] == "build"
    pack_runs = "\n".join(s.get("run", "") for s in pack_job["steps"])
    assert 'pip install -e ".[datasets]"' not in pack_runs
    assert "pip install" not in pack_runs
    assert "pip wheel" not in pack_runs
    assert "pip download" not in pack_runs
    assert any(
        s.get("uses", "").startswith("actions/download-artifact@") and (s.get("with") or {}).get("name") == "server-wheelhouse"
        for s in pack_job["steps"]
    )
    assert "--lockfile requirements/server-lock.txt --pyproject pyproject.toml --extras server --verify-wheels-dir _site_work/wheels" in pack_runs
    assert "python -I scripts/pack_site_bundle.py" in pack_runs
    assert "--wheels-dir _site_work/wheels" in pack_runs
    assert "--requirements-lock requirements/server-lock.txt" in pack_runs
    assert any(
        s.get("uses", "").startswith("actions/upload-artifact@") and (s.get("with") or {}).get("name") == "site-bundle"
        for s in pack_job["steps"]
    )

    # requirements/server-lock.txt pins every direct dependency from pyproject.toml with sha256 hashes (and never a4b)
    assert not (REPO_ROOT / "server" / "requirements-lock.txt").exists()
    lock_file = REPO_ROOT / "requirements" / "server-lock.txt"
    assert lock_file.is_file()
    lock_entries = pack_site_bundle._parse_requirements_lock(lock_file)
    assert "a4b" not in lock_entries
    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    for raw_dep in [*pyproj["project"]["dependencies"], *pyproj["project"]["optional-dependencies"]["server"]]:
        dep_name = re.split(r"[<>=!~\[\s]", raw_dep, maxsplit=1)[0]
        dep_norm = pack_site_bundle._normalize_dist_name(dep_name)
        assert dep_norm in lock_entries, f"missing {dep_norm} in requirements/server-lock.txt"

    # server/build-requirements-lock.txt pins every [build-system].requires package with sha256 hashes
    build_lock_file = REPO_ROOT / "server" / "build-requirements-lock.txt"
    assert build_lock_file.is_file()
    build_lock_entries = pack_site_bundle._parse_requirements_lock(build_lock_file)
    for raw_dep in pyproj["build-system"]["requires"]:
        dep_name = re.split(r"[<>=!~\[\s]", raw_dep, maxsplit=1)[0]
        dep_norm = pack_site_bundle._normalize_dist_name(dep_name)
        assert dep_norm in build_lock_entries, f"missing {dep_norm} in server/build-requirements-lock.txt"

    pub_site = wf["jobs"]["publish-site-bundle"]
    assert pub_site["permissions"] == {"contents": "write"}
    assert pub_site["needs"] == "pack-site-bundle"
    assert pub_site["if"] == (
        "github.repository == 'Harlan144/Agents4Bio' "
        "&& github.ref == 'refs/heads/main' "
        "&& github.event_name != 'pull_request'"
    )
    pub_steps = pub_site["steps"]
    pub_site_run = "\n".join(s.get("run", "") for s in pub_steps)
    pub_env = next(s["env"] for s in pub_steps if "RELEASE_TAG" in (s.get("env") or {}))
    assert pub_env["RELEASE_TAG"] == "site-latest"
    assert "map-latest" not in pub_site_run
    assert "${{" not in pub_site_run

    upload_cmds: list[str] = []
    cur_cmd: list[str] = []
    for raw_ln in pub_site_run.splitlines():
        s = raw_ln.strip()
        if cur_cmd:
            cur_cmd.append(s)
            if not s.endswith("\\"):
                upload_cmds.append(" ".join(cur_cmd))
                cur_cmd = []
        elif s.startswith(("gh release upload", "gh release create")):
            cur_cmd = [s]
            if not s.endswith("\\"):
                upload_cmds.append(s)
                cur_cmd = []
    assert len(upload_cmds) == 4
    assert "_site_bundle/site-bundle.tar.gz" in upload_cmds[0]
    assert "_site_bundle/site-bundle.json" not in upload_cmds[0]
    assert "_site_bundle/site-bundle.json" in upload_cmds[1]
    assert "gh release create" in upload_cmds[2] and "_site_bundle/site-bundle.tar.gz" in upload_cmds[2]
    assert "_site_bundle/site-bundle.json" not in upload_cmds[2]
    assert "gh release upload" in upload_cmds[3] and "_site_bundle/site-bundle.json" in upload_cmds[3]

    # Execute the embedded publish-site-bundle verification script on valid and tampered bundles
    m = re.search(r"python3 -I - <<'PYEOF'\n(.*?)\nPYEOF", pub_site_run, re.S)
    assert m is not None
    verify_code = m.group(1)
    assert "read_bytes()" not in verify_code
    assert "GITHUB_SHA_VAL" in verify_code

    with tempfile.TemporaryDirectory() as td:
        tmp_ws = Path(td)
        site_src, rel_src, wheels_src = _make_site_release_and_wheels(tmp_ws / "inputs", build_commit=COMMIT_A)
        ws_bundle = tmp_ws / "_site_bundle"
        pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_src, ws_bundle, build_commit=COMMIT_A)
        env_ok = {**os.environ, "GITHUB_SHA_VAL": COMMIT_A}

        ok_proc = subprocess.run(
            [sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, env=env_ok, capture_output=True, text=True
        )
        assert ok_proc.returncode == 0, ok_proc.stderr
        assert (ws_bundle / "release_notes.md").is_file()

        # Mismatched GITHUB_SHA_VAL must fail
        env_bad_sha = {**os.environ, "GITHUB_SHA_VAL": COMMIT_B}
        assert (
            subprocess.run(
                [sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, env=env_bad_sha, capture_output=True, text=True
            ).returncode
            != 0
        )

        # Tampered bundle_sha256, bundle_size_bytes, and map_sqlite_sha256 must fail
        orig_meta = json.loads((ws_bundle / "site-bundle.json").read_text(encoding="utf-8"))
        for bad_patch in (
            {"bundle_sha256": "0" * 64},
            {"bundle_size_bytes": orig_meta["bundle_size_bytes"] + 1},
            {"map_sqlite_sha256": "0" * 64},
        ):
            (ws_bundle / "site-bundle.json").write_text(json.dumps({**orig_meta, **bad_patch}), encoding="utf-8")
            assert (
                subprocess.run(
                    [sys.executable, "-I", "-c", verify_code], cwd=tmp_ws, env=env_ok, capture_output=True, text=True
                ).returncode
                != 0
            )

        # Missing wheels/requirements-lock.txt or incomplete wheels_sha256 inside tarball must fail verify_code
        for bad_mode in ("drop_lock", "incomplete_sha_map"):
            bad_ws = tmp_ws / f"ws_{bad_mode}"
            bad_bundle = bad_ws / "_site_bundle"
            bad_bundle.mkdir(parents=True)
            bad_tar = bad_bundle / "site-bundle.tar.gz"
            with tarfile.open(ws_bundle / "site-bundle.tar.gz", "r:gz") as src, bad_tar.open("wb") as raw_out:
                with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
                    with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst:
                        for m in src.getmembers():
                            if bad_mode == "drop_lock" and m.name == "wheels/requirements-lock.txt":
                                continue
                            data = src.extractfile(m).read()
                            if bad_mode == "incomplete_sha_map" and m.name == "meta/bundle_meta.json":
                                bmeta = json.loads(data)
                                bmeta["wheels_sha256"].pop(next(iter(bmeta["wheels_sha256"])))
                                data = (json.dumps(bmeta) + "\n").encode("utf-8")
                            m.size = len(data)
                            dst.addfile(m, io.BytesIO(data))
            raw_bad_tar = bad_tar.read_bytes()
            bad_json = {
                **orig_meta,
                "bundle_sha256": hashlib.sha256(raw_bad_tar).hexdigest(),
                "bundle_size_bytes": len(raw_bad_tar),
            }
            (bad_bundle / "site-bundle.json").write_text(json.dumps(bad_json), encoding="utf-8")
            assert (
                subprocess.run(
                    [sys.executable, "-I", "-c", verify_code], cwd=bad_ws, env=env_ok, capture_output=True, text=True
                ).returncode
                != 0
            )

    # Systemd units
    deploy_svc = (REPO_ROOT / "server" / "systemd" / "a4b-deploy.service").read_text(encoding="utf-8")
    deploy_tmr = (REPO_ROOT / "server" / "systemd" / "a4b-deploy.timer").read_text(encoding="utf-8")
    server_svc = (REPO_ROOT / "server" / "systemd" / "a4b-server.service").read_text(encoding="utf-8")

    assert "UMask=0077" in deploy_svc
    assert "NoNewPrivileges=yes" in deploy_svc
    assert "PrivateTmp=yes" in deploy_svc
    assert re.findall(r"^ProtectHome=(.*)$", deploy_svc, flags=re.M) == ["read-only"]
    assert re.findall(r"^ReadWritePaths=(.*)$", deploy_svc, flags=re.M) == ["%h/a4b-site"]
    assert re.findall(r"^TimeoutStartSec=(.+)$", deploy_svc, flags=re.M) == ["900"]
    assert re.findall(r"^TimeoutStopSec=(.+)$", deploy_svc, flags=re.M) == ["120"]
    assert "MemoryMax=4G" in deploy_svc
    assert "TasksMax=256" in deploy_svc
    assert "Environment=A4B_PORT=8090" in deploy_svc
    assert "Environment=A4B_PINNED_LOCK=%h/a4b-server/server-lock.txt" in deploy_svc
    assert 'ExecStart=/usr/bin/python3 -I "${A4B_DEPLOY_SCRIPT}"' in deploy_svc
    assert '"${A4B_DEPLOY_SCRIPT}"' in deploy_svc
    assert '"${A4B_DEPLOY_ROOT}"' in deploy_svc
    assert '--serve-port "${A4B_PORT}"' in deploy_svc
    assert "--smoke-port 8091" in deploy_svc
    assert '--pinned-lock "${A4B_PINNED_LOCK}"' in deploy_svc
    assert "After=network-online.target" not in deploy_svc
    assert "deploy_site.py" in deploy_svc
    assert deploy_site.DEFAULT_SERVE_PORT == 8090
    assert deploy_site.DEFAULT_SMOKE_PORT == 8091

    assert "OnBootSec=2min" in deploy_tmr
    assert "OnUnitActiveSec=5min" in deploy_tmr
    assert "Persistent=true" in deploy_tmr

    for directive in (
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectHome=read-only",
        "InaccessiblePaths=%t",
        "RestrictAddressFamilies=AF_INET AF_INET6",
        "PrivateUsers=yes",
        "RestrictNamespaces=yes",
        "SystemCallArchitectures=native",
        "LockPersonality=yes",
        "RestrictRealtime=yes",
        "RestrictSUIDSGID=yes",
        "SystemCallFilter=@system-service",
        "SystemCallErrorNumber=EPERM",
        "MemoryMax=1G",
        "TasksMax=256",
        "Restart=on-failure",
        "Environment=A4B_PORT=8090",
        "a4b.server",
        "--host 127.0.0.1",
        "-P -m a4b.server",
        "readlink -e",
        "--status-file",
        "--limit-concurrency",
    ):
        assert directive in server_svc
    assert "A4B_HOST" not in server_svc
    assert "0.0.0.0" not in server_svc
    assert "AF_UNIX" not in server_svc
    assert re.findall(r"^ProtectHome=(.+)$", server_svc, flags=re.M) == ["read-only"]
    inaccessible_lines = re.findall(r"^InaccessiblePaths=(.*)$", server_svc, flags=re.M)
    assert len(inaccessible_lines) == 1
    inaccessible_tokens = inaccessible_lines[0].split()
    assert inaccessible_tokens[0] == "%t"
    assert set(inaccessible_tokens[1:]) == {
        "-%h/.config/a4b/submit-flush.env",
        "-%h/a4b-submit/repo",
        "-%h/.git-credentials",
        "-%h/.netrc",
        "-%h/.ssh",
    }
    assert re.findall(r"^RestrictAddressFamilies=(.*)$", server_svc, flags=re.M) == ["AF_INET AF_INET6"]
    assert re.findall(r"^PrivateUsers=(.*)$", server_svc, flags=re.M) == ["yes"]
    assert re.findall(r"^RestrictNamespaces=(.*)$", server_svc, flags=re.M) == ["yes"]
    assert re.findall(r"^SystemCallArchitectures=(.*)$", server_svc, flags=re.M) == ["native"]
    assert re.findall(r"^LockPersonality=(.*)$", server_svc, flags=re.M) == ["yes"]
    assert re.findall(r"^RestrictRealtime=(.*)$", server_svc, flags=re.M) == ["yes"]
    assert re.findall(r"^RestrictSUIDSGID=(.*)$", server_svc, flags=re.M) == ["yes"]
    assert re.findall(r"^SystemCallFilter=(.*)$", server_svc, flags=re.M) == ["@system-service"]
    assert re.findall(r"^SystemCallErrorNumber=(.*)$", server_svc, flags=re.M) == ["EPERM"]
    assert re.findall(r"^StateDirectory=(.*)$", server_svc, flags=re.M) == ["a4b-submit"]
    assert re.findall(r"^ReadWritePaths=(.*)$", server_svc, flags=re.M) == ["-/var/lib/a4b-submit"]
    assert "Environment=A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite" in server_svc

    # install.sh syntax check and dry-run local install
    install_sh = REPO_ROOT / "server" / "install.sh"
    subprocess.run(["bash", "-n", str(install_sh)], check=True)
    fake_home = tmp_path / "svc_home"
    fake_home.mkdir()
    inst_root = fake_home / "site"
    inst_srv = fake_home / "srv"
    inst_py = _make_install_python_wrapper(tmp_path)
    subprocess.run(
        [
            "bash",
            str(install_sh),
            "--source-dir",
            str(REPO_ROOT),
            "--root",
            str(inst_root),
            "--server-dir",
            str(inst_srv),
            "--python",
            str(inst_py),
            "--skip-systemd",
        ],
        env={**os.environ, "HOME": str(fake_home), "XDG_CONFIG_HOME": str(fake_home / ".config")},
        check=True,
    )
    assert (inst_srv / "server" / "deploy_site.py").is_file()
    assert (inst_srv / "server-lock.txt").is_file()
    assert ((inst_srv / "server-lock.txt").stat().st_mode & 0o777) == 0o644
    assert (inst_srv / "server-lock.txt").read_bytes() == (REPO_ROOT / "requirements" / "server-lock.txt").read_bytes()
    assert (fake_home / ".config" / "systemd" / "user" / "a4b-server.service").is_file()
    assert (fake_home / ".config" / "systemd" / "user" / "a4b-deploy.service").is_file()
    assert (fake_home / ".config" / "systemd" / "user" / "a4b-deploy.timer").is_file()
    env_file = fake_home / ".config" / "a4b" / "deploy.env"
    assert env_file.is_file()
    assert (env_file.stat().st_mode & 0o777) == 0o600
    assert (inst_root.stat().st_mode & 0o077) == 0
    env_txt = env_file.read_text(encoding="utf-8")
    assert f"A4B_PINNED_LOCK={inst_srv / 'server-lock.txt'}\n" in env_txt
    assert "A4B_HOST=127.0.0.1\nA4B_PORT=8090\n" in env_txt
    assert "0.0.0.0" not in env_txt
    for unit_name in ("a4b-server.service", "a4b-deploy.service", "a4b-deploy.timer"):
        assert ((fake_home / ".config" / "systemd" / "user" / unit_name).stat().st_mode & 0o777) == 0o644

    # nginx template checks (split into staging and apex files)
    rate_limit_conf = (REPO_ROOT / "server" / "nginx" / "a4b-rate-limit.conf").read_text(encoding="utf-8")
    assert "limit_req_zone $binary_remote_addr zone=a4b_per_ip:10m rate=10r/s;" in rate_limit_conf
    assert not (REPO_ROOT / "server" / "nginx" / "agents4bio.conf").exists()

    staging_conf = (REPO_ROOT / "server" / "nginx" / "agents4bio-staging.conf").read_text(encoding="utf-8")
    apex_conf = (REPO_ROOT / "server" / "nginx" / "agents4bio-apex.conf").read_text(encoding="utf-8")
    assert "server_name staging.agents4bio.com;" in staging_conf
    assert "server_name agents4bio.com;" in apex_conf
    assert 'add_header X-Robots-Tag "noindex, nofollow"' in staging_conf
    assert "X-Robots-Tag" not in apex_conf and "noindex" not in apex_conf

    for conf_txt in (staging_conf, apex_conf):
        assert "limit_req_zone" not in conf_txt
        assert "listen [::]:80;" not in conf_txt
        assert "listen 80;" in conf_txt
        assert "proxy_pass http://127.0.0.1:8090;" in conf_txt
        assert "limit_req zone=a4b_per_ip burst=20 nodelay;" in conf_txt
        loc_blocks = re.findall(r"location\s+[^{]+\{([^{}]*)\}", conf_txt, flags=re.S)
        assert len(loc_blocks) >= 1
        assert all("limit_req zone=a4b_per_ip burst=20 nodelay;" in blk for blk in loc_blocks)
        assert "server_tokens off;" in conf_txt
        assert "client_max_body_size" in conf_txt
        assert len(re.findall(r"server\s*\{.*?\n\}", conf_txt, flags=re.S)) == 1


def test_lab_server_p0_hardening_and_mutant_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Manifest JSON format & constant caps (json_commit_any, json_sha_any, size_cap_constant_2tb)
    assert deploy_site.MAX_BUNDLE_BYTES == 2 * 1024 * 1024 * 1024
    assert deploy_site.MAX_UNPACKED_BYTES == 16 * 1024 * 1024 * 1024
    assert deploy_site.MAX_ARCHIVE_MEMBERS == 500_000
    assert pack_site_bundle.MAX_BUNDLE_BYTES == 2 * 1024 * 1024 * 1024
    assert pack_site_bundle.MAX_UNPACKED_BYTES == 16 * 1024 * 1024 * 1024
    assert pack_site_bundle.MAX_ARCHIVE_MEMBERS == 500_000
    valid_manifest = {
        "schema_version": 1,
        "build_commit": COMMIT_A,
        "built_at": "2026-12-08T12:00:00Z",
        "bundle_sha256": "0" * 64,
        "bundle_size_bytes": 128,
        "map_sqlite_sha256": "1" * 64,
    }
    for bad_commit in ("../../evil", "A" * 40, "abc1234", "z" * 40, "a" * 41):
        with pytest.raises(deploy_site.DeployError, match="build_commit"):
            deploy_site._validate_manifest({**valid_manifest, "build_commit": bad_commit})
    for sha_key in ("bundle_sha256", "map_sqlite_sha256"):
        for bad_sha in ("not-hex", "0" * 63, "A" * 64):
            with pytest.raises(deploy_site.DeployError, match=sha_key):
                deploy_site._validate_manifest({**valid_manifest, sha_key: bad_sha})
    with pytest.raises(deploy_site.DeployError, match="bundle_size_bytes"):
        deploy_site._validate_manifest({**valid_manifest, "bundle_size_bytes": (2 * 1024 * 1024 * 1024) + 1})

    # 2. Offline pip flags (F10: pip_index_allowed, pip_find_links_staging, --require-hashes) & Python validation (F16)
    stg_pip = tmp_path / "stg_pip"
    (stg_pip / "wheels").mkdir(parents=True)
    (stg_pip / "meta").mkdir(parents=True)
    whl_bytes = b"wheel"
    whl_sha = hashlib.sha256(whl_bytes).hexdigest()
    (stg_pip / "wheels" / "a4b-0.1.0-py3-none-any.whl").write_bytes(whl_bytes)
    (stg_pip / "wheels" / "requirements-lock.txt").write_text(
        f"a4b[server]==0.1.0 --hash=sha256:{whl_sha}\n", encoding="utf-8"
    )
    (stg_pip / "meta" / "bundle_meta.json").write_text(
        json.dumps({"schema_version": 1, "wheels_sha256": {"a4b-0.1.0-py3-none-any.whl": whl_sha}}),
        encoding="utf-8",
    )
    captured_cmds: list[list[str]] = []
    seen_req_contents: list[str] = []

    def fake_pip_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        if "venv" in cmd:
            vpy = stg_pip / "venv" / "bin" / "python"
            vpy.parent.mkdir(parents=True, exist_ok=True)
            vpy.write_text("", encoding="utf-8")
        if len(cmd) >= 3 and cmd[1:3] == ["-I", "-c"] and "importlib.metadata.version('pip')" in cmd[3]:
            return subprocess.CompletedProcess(cmd, 0, "25.0\n", "")
        if "install" in cmd and "-r" in cmd:
            req_arg = Path(cmd[cmd.index("-r") + 1])
            seen_req_contents.append(req_arg.read_text(encoding="utf-8"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site.subprocess, "run", fake_pip_run)
        deploy_site._install_release_venv(
            stg_pip, python_bin=sys.executable, pinned_lock=REPO_ROOT / "requirements" / "server-lock.txt"
        )
    pip_cmd = next(c for c in captured_cmds if "pip" in c and "install" in c)
    assert "--isolated" in pip_cmd
    assert "--no-index" in pip_cmd
    assert "--no-deps" in pip_cmd
    assert "--only-binary=:all:" in pip_cmd
    assert "--require-hashes" in pip_cmd
    req_passed = Path(pip_cmd[pip_cmd.index("-r") + 1])
    assert req_passed != stg_pip / "wheels" / "requirements-lock.txt"
    assert not req_passed.exists()
    assert seen_req_contents == [f"a4b[server]==0.1.0 --hash=sha256:{whl_sha}\n"]
    assert not any(arg.startswith("--index-url") for arg in pip_cmd)
    assert pip_cmd[pip_cmd.index("--find-links") + 1] == str(stg_pip / "wheels")

    assert deploy_site.DEFAULT_PYTHON_BIN == "/usr/bin/python3"
    with pytest.raises(deploy_site.DeployError, match="python executable"):
        deploy_site.deploy_site(tmp_path / "bad_py_root", python_bin=str(tmp_path / "missing_py"), skip_restart=True)

    # 3. Malformed state["releases"] fails loudly (F16), atomic status write (status_not_atomic), symlink skip in prune
    bad_state_path = tmp_path / "bad_state.json"
    for bad_releases in ("not-a-list", [123]):
        bad_state_path.write_text(json.dumps({"consecutive_mismatches": 0, "releases": bad_releases}), encoding="utf-8")
        with pytest.raises(deploy_site.DeployError, match="releases"):
            deploy_site._load_state(bad_state_path)

    replace_calls: list[Path] = []
    orig_replace = deploy_site.os.replace

    def spy_replace(src: Any, dst: Any) -> None:
        replace_calls.append(Path(dst))
        orig_replace(src, dst)

    status_root = tmp_path / "status_atomic_root"
    status_root.mkdir()
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site.os, "replace", spy_replace)
        deploy_site._write_status(status_root, last_deploy_result="ok", detail="atomic")
    assert status_root / "status.json" in replace_calls

    prune_sym_root = tmp_path / "prune_sym_root"
    prune_sym_rel = prune_sym_root / "releases"
    prune_sym_rel.mkdir(parents=True)
    ext_target = tmp_path / "external_keep"
    ext_target.mkdir()
    (ext_target / "marker.txt").write_text("keep", encoding="utf-8")
    sym_entry = prune_sym_rel / "000_old_symlink"
    sym_entry.symlink_to(ext_target)
    kept_list: list[Path] = []
    for idx in range(6):
        d = prune_sym_rel / f"rel_{idx}"
        d.mkdir()
        os.utime(d, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))
        kept_list.append(d)
    deploy_site._prune_old_releases(
        prune_sym_rel,
        active_target=kept_list[-1],
        release_order=[d.name for d in kept_list],
        keep=5,
    )
    assert sym_entry.is_symlink()
    assert (ext_target / "marker.txt").read_text(encoding="utf-8") == "keep"

    # 4. Smoke server must actually be called with -P, --status-file, --limit-concurrency (smoke_server_not_called, F2, F11)
    site_s, rel_s, wheels_s = _make_site_release_and_wheels(tmp_path / "src_smoke", build_commit=COMMIT_A)
    bundle_s = tmp_path / "bundle_smoke"
    pack_site_bundle.pack_site_bundle(site_s, rel_s, wheels_s, bundle_s, build_commit=COMMIT_A)
    smoke_root = tmp_path / "smoke_root"
    smoke_calls: list[list[str]] = []
    orig_popen = deploy_site.subprocess.Popen

    def spy_popen(cmd: list[str], **kw: Any) -> Any:
        smoke_calls.append(list(cmd))
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
        return orig_popen(cmd, env=env, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site.subprocess, "Popen", spy_popen)
        rc_sm, _ = deploy_site.deploy_site(
            smoke_root, source_dir=bundle_s, smoke_port=_free_port(), skip_restart=True
        )
    assert rc_sm == 0
    server_cmds = [c for c in smoke_calls if "a4b.server" in c]
    assert len(server_cmds) == 1
    assert "-P" in server_cmds[0]
    assert "--status-file" in server_cmds[0]
    assert str(smoke_root / "status.json") in server_cmds[0]
    assert "--limit-concurrency" in server_cmds[0]

    # Also prove deploy_site fails when the smoke server check actually fails (kills smoke_server_not_called)
    smoke_fail_root = tmp_path / "smoke_fail_root"
    bad_smoke_py = tmp_path / "bad_smoke_py.sh"
    bad_smoke_py.write_text(
        f'#!/bin/bash\nif [[ "$*" == *"a4b.server"* ]]; then exit 1; fi\nexec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    bad_smoke_py.chmod(0o755)
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: bad_smoke_py)
        rc_sm_fail, res_sm_fail = deploy_site.deploy_site(
            smoke_fail_root, source_dir=bundle_s, smoke_port=_free_port(), skip_restart=True
        )
    assert rc_sm_fail == 1 and "smoke server" in res_sm_fail["error"]
    assert not (smoke_fail_root / "current").exists()

    # 5. B3 + F12 + F1 + F2 + F3 end-to-end deploy_site behaviors
    b3_root = tmp_path / "b3_root"
    restart_log = tmp_path / "b3_restarts.log"
    restart_py = tmp_path / "b3_restart.py"
    restart_py.write_text(
        f"import pathlib; pathlib.Path({str(restart_log)!r}).open('a').write('restart\\n')\n",
        encoding="utf-8",
    )
    restart_cmd = [sys.executable, str(restart_py)]

    def restart_count() -> int:
        return restart_log.read_text(encoding="utf-8").count("restart") if restart_log.exists() else 0

    status_seen_before_poll: list[tuple[str, str]] = []
    state_seen_before_poll: list[str] = []
    orig_poll = deploy_site._poll_local_health

    def spy_poll(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
        st_path = b3_root / "status.json"
        if st_path.exists():
            doc = json.loads(st_path.read_text(encoding="utf-8"))
            status_seen_before_poll.append((doc["last_deploy_result"], doc["build_commit"]))
        state_file = b3_root / "state.json"
        if state_file.exists():
            sdoc = json.loads(state_file.read_text(encoding="utf-8"))
            state_seen_before_poll.append(str(sdoc.get("last_deploy_result")))
        return {}

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", spy_poll)

        s1, r1, w1 = _make_site_release_and_wheels(tmp_path / "f_a1", build_commit=COMMIT_A, index_body="<h1>t1</h1>")
        b1 = tmp_path / "b_a1"
        pack_site_bundle.pack_site_bundle(s1, r1, w1, b1, build_commit=COMMIT_A)
        assert deploy_site.deploy_site(b3_root, source_dir=b1, restart_cmd=restart_cmd)[0] == 0
        good_a_dir = (b3_root / "current").resolve(strict=True)

        # F1: same commit with different bundle_sha256 is a no-op with 0 restarts
        s2, r2, w2 = _make_site_release_and_wheels(tmp_path / "f_a2", build_commit=COMMIT_A, index_body="<h1>t2</h1>")
        b2 = tmp_path / "b_a2"
        pack_site_bundle.pack_site_bundle(s2, r2, w2, b2, build_commit=COMMIT_A)
        before_noop = restart_count()
        rc_f1, res_f1 = deploy_site.deploy_site(b3_root, source_dir=b2, restart_cmd=restart_cmd)
        assert rc_f1 == 0 and res_f1["status"] == "noop"
        assert restart_count() == before_noop

        # F12: deploy B, confirm status.json is NOT "ok" during live poll
        sb, rb, wb = _make_site_release_and_wheels(tmp_path / "f_b", build_commit=COMMIT_B, index_body="<h1>B</h1>")
        bb = tmp_path / "b_b"
        pack_site_bundle.pack_site_bundle(sb, rb, wb, bb, build_commit=COMMIT_B)
        status_seen_before_poll.clear()
        state_seen_before_poll.clear()
        assert deploy_site.deploy_site(b3_root, source_dir=bb, restart_cmd=restart_cmd)[0] == 0
        assert status_seen_before_poll == [("noop", COMMIT_A)]  # still A's status while B was being polled, NOT B's "ok"
        assert state_seen_before_poll == ["pending"]
        assert json.loads((b3_root / "status.json").read_text(encoding="utf-8"))["build_commit"] == COMMIT_B
        good_b_dir = (b3_root / "current").resolve(strict=True)

        # B3: failure in _save_state and separately in _write_status rolls back current, state.json, and deletes new dir
        sc, rc_d, wc = _make_site_release_and_wheels(tmp_path / "f_c", build_commit=COMMIT_C, index_body="<h1>C</h1>")
        bc = tmp_path / "b_c"
        pack_site_bundle.pack_site_bundle(sc, rc_d, wc, bc, build_commit=COMMIT_C)
        orig_save = deploy_site._save_state
        orig_wstatus = deploy_site._write_status

        def fail_save(path: Path, state: dict[str, Any]) -> None:
            if state.get("build_commit") == COMMIT_C:
                raise OSError(28, "No space left on device")
            orig_save(path, state)

        mp.setattr(deploy_site, "_save_state", fail_save)
        rc_b3_1, res_b3_1 = deploy_site.deploy_site(b3_root, source_dir=bc, restart_cmd=restart_cmd)
        mp.setattr(deploy_site, "_save_state", orig_save)
        assert rc_b3_1 == 1 and res_b3_1.get("rolled_back") is True
        assert (b3_root / "current").resolve(strict=True) == good_b_dir

        # Clear failed_shas for bc_2 with fresh sha to test _write_status("ok") failure
        sc2, rc_d2, wc2 = _make_site_release_and_wheels(tmp_path / "f_c2", build_commit=COMMIT_C, index_body="<h1>C2</h1>")
        bc2 = tmp_path / "b_c2"
        pack_site_bundle.pack_site_bundle(sc2, rc_d2, wc2, bc2, build_commit=COMMIT_C)

        def fail_status_ok(root_p: Path, **kw: Any) -> None:
            if kw.get("last_deploy_result") == "ok" and kw.get("build_commit") == COMMIT_C:
                raise OSError(28, "No space left on device")
            orig_wstatus(root_p, **kw)

        mp.setattr(deploy_site, "_write_status", fail_status_ok)
        rc_b3_2, res_b3_2 = deploy_site.deploy_site(b3_root, source_dir=bc2, restart_cmd=restart_cmd)
        mp.setattr(deploy_site, "_write_status", orig_wstatus)
        assert rc_b3_2 == 1 and res_b3_2.get("rolled_back") is True
        assert (b3_root / "current").resolve(strict=True) == good_b_dir
        assert json.loads((b3_root / "state.json").read_text(encoding="utf-8"))["build_commit"] == COMMIT_B

        # F2 + F3: 5 rolled-back deploys record failed_shas (never retried), clean failed dirs, and preserve good_b_dir
        poll_calls: list[str] = []

        def fail_live_bad(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            poll_calls.append(commit)
            if commit.startswith("d"):
                raise deploy_site.DeployError("live check failed")
            return {}

        mp.setattr(deploy_site, "_poll_local_health", fail_live_bad)
        bad_bundles: list[Path] = []
        for idx in range(5):
            c_bad = f"d{idx:039x}"
            sd, rd, wd = _make_site_release_and_wheels(tmp_path / f"f_bad_{idx}", build_commit=c_bad)
            bd_i = tmp_path / f"b_bad_{idx}"
            pack_site_bundle.pack_site_bundle(sd, rd, wd, bd_i, build_commit=c_bad)
            bad_bundles.append(bd_i)
            rc_bad, res_bad = deploy_site.deploy_site(b3_root, source_dir=bd_i, restart_cmd=restart_cmd)
            assert rc_bad == 1 and res_bad.get("rolled_back") is True
            # Verify rollback restart was health-checked with COMMIT_B
            assert poll_calls[-2:] == [c_bad, COMMIT_B]

        # Re-running a rolled-back bundle skips immediately without restarting live app (F2)
        before_retry = restart_count()
        rc_skip, res_skip = deploy_site.deploy_site(b3_root, source_dir=bad_bundles[0], restart_cmd=restart_cmd)
        assert rc_skip == 1 and res_skip.get("skipped_failed") is True
        assert restart_count() == before_retry

        # Deploying next good commit keeps good_b_dir (previous known-good release) alive (F3)
        c_ok = "e" * 40
        se, re_d, we = _make_site_release_and_wheels(tmp_path / "f_e", build_commit=c_ok)
        be = tmp_path / "b_e"
        pack_site_bundle.pack_site_bundle(se, re_d, we, be, build_commit=c_ok)
        assert deploy_site.deploy_site(b3_root, source_dir=be, restart_cmd=restart_cmd)[0] == 0
        assert good_b_dir.is_dir()
        assert (b3_root / "current").resolve(strict=True) != good_b_dir
        assert not [p for p in (b3_root / "releases").iterdir() if p.name.startswith("d0")]

    # 6. App checks (app_health_leaks_path, app_default_host_all, app_status_symlink, app_redirect_rewrite_off, F6)
    site_app, rel_app, _ = _make_site_release_and_wheels(tmp_path / "app_src", build_commit=COMMIT_A)
    app_bundle = tmp_path / "app_bundle"
    app_bundle.mkdir()
    site_app.rename(app_bundle / "site")
    rel_app.rename(app_bundle / "map")
    app = create_app(app_bundle)
    client = TestClient(app)
    health_doc = client.get("/health").json()
    assert set(health_doc.keys()) == {
        "status",
        "build_commit",
        "built_at",
        "counts",
        "deployed_at",
        "last_deploy_result",
        "last_deploy_at",
    }
    r_qs_redir = client.get("/map?q=test", follow_redirects=False)
    assert r_qs_redir.status_code == 307
    assert r_qs_redir.headers["location"] == "/map/?q=test"

    # app_status_symlink
    sym_status = tmp_path / "status_sym.json"
    real_status = tmp_path / "real_status.json"
    real_status.write_text('{"deployed_at": null}', encoding="utf-8")
    sym_status.symlink_to(real_status)
    with pytest.raises(ValueError, match="symlink"):
        a4b_server.read_deploy_status(sym_status)
    assert TestClient(create_app(app_bundle, status_file=sym_status)).get("/health").status_code == 500

    # app_redirect_rewrite_off
    async def evil_redirect_app(scope: Any, receive: Any, send: Any) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 307,
                "headers": [(b"location", b"https://evil.example.com//map")],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    guarded_redirect = a4b_server._PathAndMethodGuardMiddleware(evil_redirect_app, site_dir=app_bundle / "site")
    r_evil = TestClient(guarded_redirect).get("/anything", follow_redirects=False)
    assert r_evil.status_code == 307
    assert r_evil.headers["location"] == "/map"

    # app_default_host_all & F6 loopback enforcement
    bound_hosts: list[str] = []
    with monkeypatch.context() as mp:
        mp.setattr(a4b_server.uvicorn, "run", lambda _app, **kw: bound_hosts.append(str(kw.get("host"))))
        assert a4b_server.main(["--bundle", str(app_bundle), "--port", "18080"]) == 0
        assert a4b_server.main(["--bundle", str(app_bundle), "--host", "localhost", "--port", "18080"]) == 0
        assert a4b_server.main(["--bundle", str(app_bundle), "--host", "::1", "--port", "18080"]) == 0
        assert a4b_server.main(["--bundle", str(app_bundle), "--host", "0.0.0.0", "--port", "18080"]) == 1
        assert a4b_server.main(["--bundle", str(app_bundle), "--host", "192.168.1.10", "--port", "18080"]) == 1
    assert bound_hosts == ["127.0.0.1", "localhost", "::1"]

    # 7. install.sh B1, F8, F9, and mutant coverage
    inst_tmp = tmp_path / "inst_hardening"
    inst_tmp.mkdir()
    inst_copy = inst_tmp / "install.sh"
    shutil.copy(REPO_ROOT / "server" / "install.sh", inst_copy)
    stubs_dir = inst_tmp / "stubs"
    stubs_dir.mkdir()
    call_log = inst_tmp / "calls.log"
    (stubs_dir / "curl").write_text(
        f'#!/bin/bash\necho "curl $*" >> "{call_log}"\n'
        'out=""; prev=""; for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n'
        '[ -n "$out" ] && echo "stub-payload" > "$out"\nexit 0\n',
        encoding="utf-8",
    )
    (stubs_dir / "systemctl").write_text(
        f'#!/bin/bash\necho "systemctl $*" >> "{call_log}"\nexit 0\n', encoding="utf-8"
    )
    no_venv_py = stubs_dir / "no_venv_python"
    no_venv_py.write_text("#!/bin/bash\nexit 1\n", encoding="utf-8")
    for p in stubs_dir.iterdir():
        p.chmod(0o755)

    inst_py = _make_install_python_wrapper(inst_tmp)

    def run_inst(home_dir: Path, extra_env: dict[str, str], args: list[str]) -> subprocess.CompletedProcess[str]:
        home_dir.mkdir(exist_ok=True)
        env = {
            "PATH": f"{stubs_dir}:/usr/bin:/bin",
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(home_dir / ".config"),
            "XDG_RUNTIME_DIR": str(home_dir / "run"),
            **extra_env,
        }
        return subprocess.run(["bash", str(inst_copy), *args], env=env, capture_output=True, text=True, timeout=60)

    # B1: ambient A4B_REPO / A4B_COMMIT ignored; missing commit fails (install_commit_not_required)
    h_env = inst_tmp / "h_env"
    r_env = run_inst(
        h_env,
        {"A4B_REPO": "evil/repo", "A4B_COMMIT": COMMIT_A},
        ["--python", str(inst_py), "--skip-systemd"],
    )
    assert r_env.returncode != 0
    assert not (h_env / ".config" / "a4b" / "deploy.env").exists()

    # B1: remote install missing any of the 5 sha256 flags fails
    sha_flags = {
        "--deploy-sha256": hashlib.sha256(b"stub-payload\n").hexdigest(),
        "--server-service-sha256": hashlib.sha256(b"stub-payload\n").hexdigest(),
        "--deploy-service-sha256": hashlib.sha256(b"stub-payload\n").hexdigest(),
        "--deploy-timer-sha256": hashlib.sha256(b"stub-payload\n").hexdigest(),
        "--server-lock-sha256": hashlib.sha256(b"stub-payload\n").hexdigest(),
    }
    for omit_key in sha_flags:
        partial_flags = [item for k, v in sha_flags.items() if k != omit_key for item in (k, v)]
        r_missing = run_inst(
            inst_tmp / f"h_miss_{omit_key.strip('-')}",
            {},
            ["--commit", COMMIT_A, "--python", str(inst_py), "--skip-systemd", *partial_flags],
        )
        assert r_missing.returncode != 0
        assert "Remote install requires 64-hex SHA-256 flag" in r_missing.stderr

    # B1 + F8: wrong sha256 fails (install_sha_ignored) AND leaves zero .tmp.* files behind
    h_badsha = inst_tmp / "h_badsha"
    bad_flags = [
        item
        for k, v in {**sha_flags, "--deploy-sha256": "0" * 64}.items()
        for item in (k, v)
    ]
    r_badsha = run_inst(
        h_badsha,
        {},
        ["--commit", COMMIT_A, "--python", str(inst_py), "--skip-systemd", *bad_flags],
    )
    assert r_badsha.returncode != 0
    assert not list((h_badsha / "a4b-server").rglob("*.tmp.*"))

    # F9: python lacking venv/ensurepip fails loudly
    r_novenv = run_inst(
        inst_tmp / "h_novenv",
        {},
        ["--source-dir", str(REPO_ROOT), "--python", str(no_venv_py), "--skip-systemd"],
    )
    assert r_novenv.returncode != 0 and "venv" in r_novenv.stderr.lower()

    # B1 + install_proto_any: valid remote install with all 5 sha256 flags passes and uses --proto =https --tlsv1.2
    h_remote_ok = inst_tmp / "h_remote_ok"
    all_sha_args = [item for k, v in sha_flags.items() for item in (k, v)]
    r_rem_ok = run_inst(
        h_remote_ok,
        {"A4B_REPO": "evil/repo"},
        ["--commit", COMMIT_A, "--python", str(inst_py), "--skip-systemd", *all_sha_args],
    )
    assert r_rem_ok.returncode == 0, r_rem_ok.stderr
    assert (h_remote_ok / "a4b-server" / "server-lock.txt").is_file()
    assert ((h_remote_ok / "a4b-server" / "server-lock.txt").stat().st_mode & 0o777) == 0o644
    logged_calls = call_log.read_text(encoding="utf-8")
    assert "--proto =https --tlsv1.2" in logged_calls
    assert "evil/repo" not in (h_remote_ok / ".config" / "a4b" / "deploy.env").read_text(encoding="utf-8")

    # F8: re-running overwrites deploy.env AND inline deploy runs BEFORE timer enable --now
    call_log.write_text("", encoding="utf-8")
    h_order = inst_tmp / "h_order"
    (h_order / ".config" / "a4b").mkdir(parents=True)
    (h_order / ".config" / "a4b" / "deploy.env").write_text("A4B_DEPLOY_ROOT=/stale\n", encoding="utf-8")
    py_stub = stubs_dir / "py_order"
    py_stub.write_text(
        f'#!/bin/bash\necho "py $*" >> "{call_log}"\n'
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    py_stub.chmod(0o755)
    # Create a failing bundle_dir? Easier: pass --skip-initial-deploy=0 with source-dir and let deploy_site fail on network?
    # Better: install with a tiny fake deploy_site.py in a temp local checkout that logs and exits 0!
    fake_repo = inst_tmp / "fake_repo"
    (fake_repo / "server" / "systemd").mkdir(parents=True)
    (fake_repo / "requirements").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "requirements" / "server-lock.txt", fake_repo / "requirements" / "server-lock.txt")
    (fake_repo / "server" / "deploy_site.py").write_text(
        f'import pathlib; pathlib.Path({str(call_log)!r}).open("a").write("deploy_inline\\n")\n',
        encoding="utf-8",
    )
    for u in ("a4b-server.service", "a4b-deploy.service", "a4b-deploy.timer"):
        shutil.copy(REPO_ROOT / "server" / "systemd" / u, fake_repo / "server" / "systemd" / u)
    r_order = run_inst(
        h_order,
        {},
        ["--source-dir", str(fake_repo), "--root", str(h_order / "new_root"), "--python", str(inst_py)],
    )
    assert r_order.returncode == 0, r_order.stderr
    assert f"A4B_DEPLOY_ROOT={h_order / 'new_root'}" in (h_order / ".config" / "a4b" / "deploy.env").read_text(
        encoding="utf-8"
    )
    order_lines = call_log.read_text(encoding="utf-8").splitlines()
    idx_inline = order_lines.index("deploy_inline")
    idx_timer = next(i for i, ln in enumerate(order_lines) if "enable --now a4b-deploy.timer" in ln)
    assert idx_inline < idx_timer


def test_lab_server_p0_port_preflight_and_sigterm_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. a4b.server defaults --port to 8090 and rejects invalid ports
    site_app, rel_app, _ = _make_site_release_and_wheels(tmp_path / "srv_src", build_commit=COMMIT_A)
    app_bundle = tmp_path / "srv_bundle"
    app_bundle.mkdir()
    site_app.rename(app_bundle / "site")
    rel_app.rename(app_bundle / "map")
    bound_calls: list[tuple[str, int]] = []
    with monkeypatch.context() as mp:
        mp.setattr(
            a4b_server.uvicorn,
            "run",
            lambda _app, **kw: bound_calls.append((str(kw.get("host")), int(kw.get("port")))),
        )
        assert a4b_server.main(["--bundle", str(app_bundle)]) == 0
        assert a4b_server.main(["--bundle", str(app_bundle), "--port", "0"]) == 1
        assert a4b_server.main(["--bundle", str(app_bundle), "--port", "65536"]) == 1
    assert bound_calls == [("127.0.0.1", 8090)]

    # 2. install.sh --port validation, A4B_PORT env immunity, and busy-port preflight
    inst_dir = tmp_path / "inst_port"
    inst_dir.mkdir()
    inst_sh = inst_dir / "install.sh"
    shutil.copy(REPO_ROOT / "server" / "install.sh", inst_sh)

    stubs_dir = inst_dir / "stubs"
    stubs_dir.mkdir()
    call_log = inst_dir / "calls.log"
    is_active_flag = inst_dir / "is_active_ok"
    (stubs_dir / "systemctl").write_text(
        f'#!/bin/bash\necho "systemctl $*" >> "{call_log}"\n'
        f'if [ "$1" = "--user" ] && [ "$2" = "is-active" ]; then\n'
        f'  [ -f "{is_active_flag}" ] && exit 0 || exit 3\n'
        f'fi\nexit 0\n',
        encoding="utf-8",
    )
    (stubs_dir / "systemctl").chmod(0o755)

    fake_repo = inst_dir / "fake_repo"
    (fake_repo / "server" / "systemd").mkdir(parents=True)
    (fake_repo / "requirements").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "requirements" / "server-lock.txt", fake_repo / "requirements" / "server-lock.txt")
    (fake_repo / "server" / "deploy_site.py").write_text(
        f'import pathlib, sys; pathlib.Path({str(call_log)!r}).open("a").write("deploy_args:" + " ".join(sys.argv[1:]) + "\\n")\n',
        encoding="utf-8",
    )
    for u in ("a4b-server.service", "a4b-deploy.service", "a4b-deploy.timer"):
        shutil.copy(REPO_ROOT / "server" / "systemd" / u, fake_repo / "server" / "systemd" / u)

    inst_py = _make_install_python_wrapper(inst_dir)

    def run_inst(home_dir: Path, extra_env: dict[str, str], args: list[str]) -> subprocess.CompletedProcess[str]:
        home_dir.mkdir(exist_ok=True)
        env = {
            "PATH": f"{stubs_dir}:/usr/bin:/bin",
            "HOME": str(home_dir),
            "XDG_CONFIG_HOME": str(home_dir / ".config"),
            "XDG_RUNTIME_DIR": str(home_dir / "run"),
            **extra_env,
        }
        return subprocess.run(["bash", str(inst_sh), *args], env=env, capture_output=True, text=True, timeout=60)

    # 2a. Invalid --port values rejected loudly before touching deploy.env or systemctl
    for bad_port in ("abc", "80", "1023", "65536", "70000", "8091", "08092", "-1"):
        call_log.write_text("", encoding="utf-8")
        h_bad = inst_dir / f"h_bad_{bad_port}"
        r_bad = run_inst(
            h_bad,
            {},
            ["--source-dir", str(fake_repo), "--python", str(inst_py), "--port", bad_port],
        )
        assert r_bad.returncode != 0, f"--port {bad_port} unexpectedly succeeded"
        assert not (h_bad / ".config" / "a4b" / "deploy.env").exists()
        assert "enable" not in call_log.read_text(encoding="utf-8")

    # 2b. Ambient A4B_PORT=9999 ignored; defaults to 8090
    call_log.write_text("", encoding="utf-8")
    h_amb = inst_dir / "h_amb"
    r_amb = run_inst(
        h_amb,
        {"A4B_PORT": "9999"},
        ["--source-dir", str(fake_repo), "--python", str(inst_py), "--skip-systemd"],
    )
    assert r_amb.returncode == 0, r_amb.stderr
    assert "A4B_PORT=8090\n" in (h_amb / ".config" / "a4b" / "deploy.env").read_text(encoding="utf-8")

    # 2c. Explicit --port 8092 accepted, written to deploy.env, and passed to inline deploy_site.py
    call_log.write_text("", encoding="utf-8")
    h_8092 = inst_dir / "h_8092"
    r_8092 = run_inst(
        h_8092,
        {"A4B_PORT": "9999"},
        ["--source-dir", str(fake_repo), "--python", str(inst_py), "--port", "8092"],
    )
    assert r_8092.returncode == 0, r_8092.stderr
    assert "A4B_PORT=8092\n" in (h_8092 / ".config" / "a4b" / "deploy.env").read_text(encoding="utf-8")
    assert "nginx proxy_pass" in r_8092.stdout and "http://127.0.0.1:8092" in r_8092.stdout
    logged_8092 = call_log.read_text(encoding="utf-8")
    assert "--serve-port 8092 --smoke-port 8091" in logged_8092

    # 2d. Foreign plain TCP listener on serve port fails BEFORE systemctl enable / deploy.env
    tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    tcp_sock.bind(("127.0.0.1", 0))
    busy_port = int(tcp_sock.getsockname()[1])
    tcp_sock.listen(1)
    try:
        call_log.write_text("", encoding="utf-8")
        h_tcp = inst_dir / "h_tcp"
        r_tcp = run_inst(
            h_tcp,
            {},
            ["--source-dir", str(fake_repo), "--python", str(inst_py), "--port", str(busy_port)],
        )
        assert r_tcp.returncode != 0
        assert not (h_tcp / ".config" / "a4b" / "deploy.env").exists()
        assert "enable" not in call_log.read_text(encoding="utf-8")
        assert "deploy_args:" not in call_log.read_text(encoding="utf-8")
    finally:
        tcp_sock.close()

    # 2e. Foreign HTTP server returning partial /health JSON fails BEFORE systemctl enable
    class ForeignHealthHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"status": "ok", "build_commit": COMMIT_A}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    foreign_srv = ThreadingHTTPServer(("127.0.0.1", 0), ForeignHealthHandler)
    foreign_thread = threading.Thread(target=foreign_srv.serve_forever, daemon=True)
    foreign_thread.start()
    try:
        call_log.write_text("", encoding="utf-8")
        is_active_flag.write_text("1", encoding="utf-8")
        h_foreign = inst_dir / "h_foreign"
        r_foreign = run_inst(
            h_foreign,
            {},
            ["--source-dir", str(fake_repo), "--python", str(inst_py), "--port", str(foreign_srv.server_address[1])],
        )
        assert r_foreign.returncode != 0
        assert "enable" not in call_log.read_text(encoding="utf-8")
    finally:
        is_active_flag.unlink(missing_ok=True)
        foreign_srv.shutdown()
        foreign_srv.server_close()
        foreign_thread.join(timeout=5)

    # 2f. Foreign listener on smoke port fails BEFORE systemctl enable
    smoke_holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    smoke_holder.bind(("127.0.0.1", 0))
    smoke_holder.listen(1)
    busy_smoke_port = int(smoke_holder.getsockname()[1])
    smoke_busy_py = _make_install_python_wrapper(inst_dir, name="smoke_busy_py.sh", port_map={8091: busy_smoke_port})
    try:
        call_log.write_text("", encoding="utf-8")
        h_smoke_busy = inst_dir / "h_smoke_busy"
        r_smoke = run_inst(
            h_smoke_busy,
            {},
            ["--source-dir", str(fake_repo), "--python", str(smoke_busy_py), "--port", str(_free_port())],
        )
        assert r_smoke.returncode != 0
        assert "smoke_busy:" in r_smoke.stderr
        assert "enable" not in call_log.read_text(encoding="utf-8")
    finally:
        smoke_holder.close()

    # 2g. Running a4b.server on serve port: succeeds ONLY when systemctl is-active is 0, fails when inactive
    with _running_uvicorn_subprocess(app_bundle) as (_host, active_port):
        call_log.write_text("", encoding="utf-8")
        is_active_flag.unlink(missing_ok=True)
        h_inactive = inst_dir / "h_inactive"
        r_inact = run_inst(
            h_inactive,
            {},
            ["--source-dir", str(fake_repo), "--python", str(inst_py), "--port", str(active_port)],
        )
        assert r_inact.returncode != 0
        assert "enable" not in call_log.read_text(encoding="utf-8")

        call_log.write_text("", encoding="utf-8")
        is_active_flag.write_text("1", encoding="utf-8")
        h_active = inst_dir / "h_active"
        r_act = run_inst(
            h_active,
            {},
            ["--source-dir", str(fake_repo), "--python", str(inst_py), "--port", str(active_port)],
        )
        assert r_act.returncode == 0, r_act.stderr
        assert f"A4B_PORT={active_port}\n" in (h_active / ".config" / "a4b" / "deploy.env").read_text(encoding="utf-8")
        assert "systemctl --user enable a4b-server.service" in call_log.read_text(encoding="utf-8")
        is_active_flag.unlink(missing_ok=True)

    # 3. SIGTERM during switch/restart/live-poll triggers rollback cleanly
    sig_root = tmp_path / "sig_root"
    sa, ra, wa = _make_site_release_and_wheels(tmp_path / "sig_src_a", build_commit=COMMIT_A, index_body="<h1>A</h1>")
    ba = tmp_path / "sig_bundle_a"
    pack_site_bundle.pack_site_bundle(sa, ra, wa, ba, build_commit=COMMIT_A)
    sb, rb, wb = _make_site_release_and_wheels(tmp_path / "sig_src_b", build_commit=COMMIT_B, index_body="<h1>B</h1>")
    bb = tmp_path / "sig_bundle_b"
    pack_site_bundle.pack_site_bundle(sb, rb, wb, bb, build_commit=COMMIT_B)

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        rc_a, _ = deploy_site.deploy_site(sig_root, source_dir=ba, restart_cmd=[sys.executable, "-c", "pass"])
        assert rc_a == 0
    good_a_dir = (sig_root / "current").resolve(strict=True)

    sig_polls_log = tmp_path / "sig_polls.log"
    sig_runner = tmp_path / "sig_runner.py"
    sig_runner.write_text(
        "import pathlib, signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_DFL)\n"
        f"sys.path[:0] = [{str(REPO_ROOT / 'src')!r}, {str(REPO_ROOT / 'scripts')!r}, {str(REPO_ROOT / 'server')!r}]\n"
        "import deploy_site as D\n"
        "def fake_venv(staging_dir, *, python_bin, pinned_lock=None):\n"
        "    vpy = staging_dir / 'venv' / 'bin' / 'python'\n"
        "    vpy.parent.mkdir(parents=True, exist_ok=True)\n"
        "    vpy.symlink_to(sys.executable)\n"
        "    return vpy\n"
        "def spy_poll(port, commit, *, timeout, proc=None):\n"
        f"    pathlib.Path({str(sig_polls_log)!r}).open('a').write(commit + '\\n')\n"
        "    return {}\n"
        "D._install_release_venv = fake_venv\n"
        "D._smoke_check_server = lambda *a, **kw: None\n"
        "D._poll_local_health = spy_poll\n"
        "sys.exit(D.main(sys.argv[1:]))\n",
        encoding="utf-8",
    )
    sig_restarts = tmp_path / "sig_restarts.log"
    sig_killer = tmp_path / "sig_killer.py"
    sig_killer.write_text(
        "import os, pathlib, signal\n"
        f"pathlib.Path({str(sig_restarts)!r}).open('a').write('restart\\n')\n"
        "os.kill(os.getppid(), signal.SIGTERM)\n",
        encoding="utf-8",
    )
    sig_serve_port, sig_smoke_port = _free_ports(2)
    proc_sig = subprocess.run(
        [
            sys.executable,
            str(sig_runner),
            "--root",
            str(sig_root),
            "--source-dir",
            str(bb),
            "--python",
            sys.executable,
            "--restart-cmd",
            f"{sys.executable} {sig_killer}",
            "--serve-port",
            str(sig_serve_port),
            "--smoke-port",
            str(sig_smoke_port),
            "--pinned-lock",
            str(REPO_ROOT / "requirements" / "server-lock.txt"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc_sig.returncode == 143
    assert (sig_root / "current").resolve(strict=True) == good_a_dir
    b_manifest = json.loads((bb / "site-bundle.json").read_text(encoding="utf-8"))
    b_rel_dir = sig_root / "releases" / f"{COMMIT_B[:12]}-{b_manifest['bundle_sha256'][:8]}"
    assert not b_rel_dir.exists()
    sig_state = json.loads((sig_root / "state.json").read_text(encoding="utf-8"))
    assert sig_state["build_commit"] == COMMIT_A
    assert b_manifest["bundle_sha256"] not in sig_state["failed_shas"]
    assert COMMIT_B not in sig_state.get("failed_commits", [])
    sig_status = json.loads((sig_root / "status.json").read_text(encoding="utf-8"))
    assert sig_status["last_deploy_result"] == "failed"
    assert sig_status["build_commit"] == COMMIT_A
    assert sig_restarts.read_text(encoding="utf-8").splitlines() == ["restart", "restart"]
    assert sig_polls_log.read_text(encoding="utf-8").splitlines() == [COMMIT_A]

    # Next cycle deploys the SIGTERM-interrupted good bundle once live /health passes (N12)
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        rc_next, res_next = deploy_site.deploy_site(
            sig_root, source_dir=bb, restart_cmd=[sys.executable, "-c", "pass"]
        )
        assert rc_next == 0 and res_next["status"] == "deployed"
        assert (sig_root / "current").resolve(strict=True) != good_a_dir


def test_lab_server_p0_r5_fixes_and_mutant_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # N8 + N15: pip strips PIP_*, forces PIP_CONFIG_FILE=/dev/null, uses -I, and runs with cwd=staging_dir
    stg_iso = tmp_path / "stg_iso"
    (stg_iso / "wheels").mkdir(parents=True)
    (stg_iso / "meta").mkdir(parents=True)
    iso_whl_bytes = b"wheel"
    iso_whl_sha = hashlib.sha256(iso_whl_bytes).hexdigest()
    (stg_iso / "wheels" / "a4b-0.1.0-py3-none-any.whl").write_bytes(iso_whl_bytes)
    (stg_iso / "wheels" / "requirements-lock.txt").write_text(
        f"a4b[server]==0.1.0 --hash=sha256:{iso_whl_sha}\n", encoding="utf-8"
    )
    (stg_iso / "meta" / "bundle_meta.json").write_text(
        json.dumps({"schema_version": 1, "wheels_sha256": {"a4b-0.1.0-py3-none-any.whl": iso_whl_sha}}),
        encoding="utf-8",
    )
    captured: list[tuple[list[str], dict[str, str] | None, str | None]] = []

    def fake_subproc(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        captured.append((list(cmd), kw.get("env"), kw.get("cwd")))
        if "venv" in cmd:
            vpy = stg_iso / "venv" / "bin" / "python"
            vpy.parent.mkdir(parents=True, exist_ok=True)
            vpy.write_text("", encoding="utf-8")
        if len(cmd) >= 3 and cmd[1:3] == ["-I", "-c"] and "importlib.metadata.version('pip')" in cmd[3]:
            return subprocess.CompletedProcess(cmd, 0, "25.0\n", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with monkeypatch.context() as mp:
        mp.setenv("PIP_CONFIG_FILE", str(tmp_path / "evil-pip.conf"))
        mp.setenv("PIP_INDEX_URL", "https://evil.example/simple")
        mp.setattr(deploy_site.subprocess, "run", fake_subproc)
        vpy = deploy_site._install_release_venv(
            stg_iso, python_bin=sys.executable, pinned_lock=REPO_ROOT / "requirements" / "server-lock.txt"
        )
        s_f, r_f, w_f = _make_site_release_and_wheels(tmp_path / "fts_src", build_commit=COMMIT_A)
        b_f = tmp_path / "fts_b"
        pack_site_bundle.pack_site_bundle(s_f, r_f, w_f, b_f, build_commit=COMMIT_A)
        manifest_f = json.loads((b_f / "site-bundle.json").read_text(encoding="utf-8"))
        shutil.copytree(s_f, stg_iso / "site")
        shutil.copytree(r_f, stg_iso / "map")
        (stg_iso / "meta" / "bundle_meta.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "build_commit": COMMIT_A,
                    "built_at": manifest_f["built_at"],
                    "map_sqlite_sha256": manifest_f["map_sqlite_sha256"],
                    "wheels_sha256": {"a4b-0.1.0-py3-none-any.whl": iso_whl_sha},
                }
            ),
            encoding="utf-8",
        )
        deploy_site._smoke_check_unpacked(stg_iso, manifest_f, venv_python=vpy)

    venv_call = next(item for item in captured if "venv" in item[0])
    pip_call = next(item for item in captured if "pip" in item[0] and "install" in item[0])
    fts_call = next(item for item in captured if "fts5" in " ".join(item[0]))
    assert "-I" in venv_call[0] and venv_call[2] == str(stg_iso)
    assert "-I" in pip_call[0] and pip_call[2] == str(stg_iso)
    assert pip_call[1] is not None
    assert pip_call[1].get("PIP_CONFIG_FILE") == os.devnull
    assert not [k for k in pip_call[1] if k.startswith("PIP_") and k != "PIP_CONFIG_FILE"]
    assert "-I" in fts_call[0] and fts_call[2] == str(stg_iso)

    # N6 + N7 + install_env_shas_read + install_env_symlink_followed
    inst_dir = tmp_path / "inst_r5"
    inst_dir.mkdir()
    inst_sh = inst_dir / "install.sh"
    shutil.copy(REPO_ROOT / "server" / "install.sh", inst_sh)
    stubs = inst_dir / "stubs"
    stubs.mkdir()
    payload = "# stub\n"
    payload_sha = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    (stubs / "curl").write_text(
        '#!/bin/bash\nout=""; prev=""; for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n'
        f'[ -n "$out" ] && printf "%s" "{payload}" > "$out"\nexit 0\n',
        encoding="utf-8",
    )
    for name in ("systemctl", "loginctl", "sudo"):
        (stubs / name).write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    for p in stubs.iterdir():
        p.chmod(0o755)

    inst_py = _make_install_python_wrapper(inst_dir)

    def run_inst(home_dir: Path, extra_env: dict[str, str], args: list[str]) -> subprocess.CompletedProcess[str]:
        home_dir.mkdir(exist_ok=True)
        env = {
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(home_dir),
            "XDG_RUNTIME_DIR": str(home_dir / "run"),
            **extra_env,
        }
        return subprocess.run(["bash", str(inst_sh), *args], env=env, capture_output=True, text=True, timeout=60)

    # install_env_shas_read: ambient A4B_*_SHA256 env vars ignored when CLI sha256 flags omitted
    r_env_shas = run_inst(
        inst_dir / "h_env_shas",
        {
            "A4B_DEPLOY_SCRIPT_SHA256": payload_sha,
            "A4B_SERVER_SERVICE_SHA256": payload_sha,
            "A4B_DEPLOY_SERVICE_SHA256": payload_sha,
            "A4B_DEPLOY_TIMER_SHA256": payload_sha,
            "A4B_SERVER_LOCK_SHA256": payload_sha,
        },
        ["--commit", COMMIT_A, "--python", str(inst_py), "--skip-systemd"],
    )
    assert r_env_shas.returncode != 0

    # N7: --source-dir combined with --commit is refused loudly
    r_combo = run_inst(
        inst_dir / "h_combo",
        {},
        ["--source-dir", str(REPO_ROOT), "--commit", COMMIT_A, "--python", str(inst_py), "--skip-systemd"],
    )
    assert r_combo.returncode != 0 and "combine" in r_combo.stderr.lower()

    # N6: conflicting XDG_CONFIG_HOME is ignored so <home>/.config/a4b/deploy.env is rewritten
    h_xdg = inst_dir / "h_xdg"
    (h_xdg / ".config" / "a4b").mkdir(parents=True)
    (h_xdg / ".config" / "a4b" / "deploy.env").write_text("A4B_REPO=stale/repo\n", encoding="utf-8")
    r_xdg = run_inst(
        h_xdg,
        {"XDG_CONFIG_HOME": str(h_xdg / "alt_config")},
        ["--source-dir", str(REPO_ROOT), "--python", str(inst_py), "--skip-systemd"],
    )
    assert r_xdg.returncode == 0, r_xdg.stderr
    assert "Harlan144/Agents4Bio" in (h_xdg / ".config" / "a4b" / "deploy.env").read_text(encoding="utf-8")
    assert not (h_xdg / "alt_config").exists()

    # install_env_symlink_followed + N6: symlinked deploy.env refused BEFORE unit files are copied
    h_sym = inst_dir / "h_sym"
    (h_sym / ".config" / "a4b").mkdir(parents=True)
    sym_target = inst_dir / "protected_env.txt"
    sym_target.write_text("KEEP_ME\n", encoding="utf-8")
    (h_sym / ".config" / "a4b" / "deploy.env").symlink_to(sym_target)
    r_sym = run_inst(
        h_sym,
        {},
        ["--source-dir", str(REPO_ROOT), "--python", str(inst_py), "--skip-systemd"],
    )
    assert r_sym.returncode != 0 and "symlink" in r_sym.stderr.lower()
    assert sym_target.read_text(encoding="utf-8") == "KEEP_ME\n"
    assert not (h_sym / ".config" / "systemd" / "user" / "a4b-server.service").exists()

    # N2 + N9 + noop_ignores_release_meta
    noop_root = tmp_path / "noop_r5"
    sa1, ra1, wa1 = _make_site_release_and_wheels(tmp_path / "n_a1", build_commit=COMMIT_A, index_body="<h1>A1</h1>")
    ba1 = tmp_path / "b_n_a1"
    pack_site_bundle.pack_site_bundle(sa1, ra1, wa1, ba1, build_commit=COMMIT_A)
    sa2, ra2, wa2 = _make_site_release_and_wheels(tmp_path / "n_a2", build_commit=COMMIT_A, index_body="<h1>A2</h1>")
    ba2 = tmp_path / "b_n_a2"
    pack_site_bundle.pack_site_bundle(sa2, ra2, wa2, ba2, build_commit=COMMIT_A)
    sb1, rb1, wb1 = _make_site_release_and_wheels(tmp_path / "n_b1", build_commit=COMMIT_B, index_body="<h1>B1</h1>")
    bb1 = tmp_path / "b_n_b1"
    pack_site_bundle.pack_site_bundle(sb1, rb1, wb1, bb1, build_commit=COMMIT_B)

    sha_a1 = json.loads((ba1 / "site-bundle.json").read_text(encoding="utf-8"))["bundle_sha256"]
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        noop_restart = [sys.executable, "-c", "pass"]

        assert deploy_site.deploy_site(noop_root, source_dir=ba1, restart_cmd=noop_restart)[0] == 0
        # N9: same-commit rebuild no-op writes served sha (sha_a1), NOT manifest's new sha
        rc_n9, res_n9 = deploy_site.deploy_site(noop_root, source_dir=ba2, restart_cmd=noop_restart)
        assert rc_n9 == 0 and res_n9["status"] == "noop"
        assert json.loads((noop_root / "status.json").read_text(encoding="utf-8"))["bundle_sha256"] == sha_a1

        # N2: interrupted/pending state.json prevents false no-op
        st_doc = json.loads((noop_root / "state.json").read_text(encoding="utf-8"))
        (noop_root / "state.json").write_text(
            json.dumps({**st_doc, "last_deploy_result": "pending"}), encoding="utf-8"
        )
        rc_pend, res_pend = deploy_site.deploy_site(noop_root, source_dir=ba1, restart_cmd=noop_restart)
        assert rc_pend == 0 and res_pend["status"] == "deployed"

        # noop_ignores_release_meta: state.json says COMMIT_B/ok while current/meta still says COMMIT_A -> must deploy B
        st_doc2 = json.loads((noop_root / "state.json").read_text(encoding="utf-8"))
        (noop_root / "state.json").write_text(
            json.dumps({**st_doc2, "build_commit": COMMIT_B, "last_deploy_result": "ok"}), encoding="utf-8"
        )
        rc_meta, res_meta = deploy_site.deploy_site(noop_root, source_dir=bb1, restart_cmd=noop_restart)
        assert rc_meta == 0 and res_meta["status"] == "deployed"
        assert (noop_root / "current").resolve(strict=True).name.startswith(COMMIT_B[:12])

    # N3: failed link restore keeps final_dir, skips rollback restart, writes "failed: link not restored", and recovers
    n3_root = tmp_path / "n3_root"
    n3_restarts: list[str] = []
    n3_restart_py = tmp_path / "n3_restart.py"
    n3_log = tmp_path / "n3_restarts.log"
    n3_restart_py.write_text(
        f"import pathlib; pathlib.Path({str(n3_log)!r}).open('a').write('r\\n')\n", encoding="utf-8"
    )
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        assert deploy_site.deploy_site(n3_root, source_dir=ba1, restart_cmd=[sys.executable, str(n3_restart_py)])[0] == 0
        good_target = os.readlink(n3_root / "current")

        def fail_b_poll(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            if commit == COMMIT_B:
                raise deploy_site.DeployError("live check failed")
            return {}

        orig_switch = deploy_site._switch_current_symlink

        def fail_restore_switch(rp: Path, link: Path, target: str | None) -> None:
            if target == good_target:
                raise OSError(122, "Disk quota exceeded")
            orig_switch(rp, link, target)

        n3_log.write_text("", encoding="utf-8")
        mp.setattr(deploy_site, "_poll_local_health", fail_b_poll)
        mp.setattr(deploy_site, "_switch_current_symlink", fail_restore_switch)
        rc_n3, res_n3 = deploy_site.deploy_site(
            n3_root, source_dir=bb1, restart_cmd=[sys.executable, str(n3_restart_py)]
        )
        assert rc_n3 == 1 and res_n3.get("rolled_back") is False
        assert "link not restored" in res_n3["error"]
        assert (n3_root / "current").exists()
        assert (n3_root / "current").resolve(strict=True).name.startswith(COMMIT_B[:12])
        assert n3_log.read_text(encoding="utf-8").splitlines() == ["r"]  # rollback restart skipped
        n3_status = json.loads((n3_root / "status.json").read_text(encoding="utf-8"))
        assert n3_status["last_deploy_result"] == "failed"
        assert "failed: link not restored" in n3_status["detail"]

        # Next cycle repairs cleanly once symlink switching and live check succeed
        mp.setattr(deploy_site, "_switch_current_symlink", orig_switch)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        rc_n3_fix, res_n3_fix = deploy_site.deploy_site(
            n3_root, source_dir=bb1, restart_cmd=[sys.executable, str(n3_restart_py)]
        )
        assert rc_n3_fix == 0 and res_n3_fix["status"] == "deployed"

    # N4: foreign HTTP responder does not poison failed_shas/failed_commits; X-A4B-Server header present
    class Foreign404(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            body = b"<html>another service</html>"
            self.send_response(404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class OursOk(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps({"status": "ok", "build_commit": COMMIT_B}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    n4_root = tmp_path / "n4_root"
    f_srv = ThreadingHTTPServer(("127.0.0.1", 0), Foreign404)
    f_thr = threading.Thread(target=f_srv.serve_forever, daemon=True)
    f_thr.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
            mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
            rc_f404, res_f404 = deploy_site.deploy_site(
                n4_root,
                source_dir=bb1,
                serve_port=f_srv.server_address[1],
                health_timeout=1,
                restart_cmd=[sys.executable, "-c", "pass"],
            )
            assert rc_f404 == 1 and "foreign responder" in res_f404["error"]
    finally:
        f_srv.shutdown()
        f_srv.server_close()
        f_thr.join(timeout=5)

    n4_state = json.loads((n4_root / "state.json").read_text(encoding="utf-8"))
    assert n4_state["failed_shas"] == [] and n4_state["failed_commits"] == []

    o_srv = ThreadingHTTPServer(("127.0.0.1", 0), OursOk)
    o_thr = threading.Thread(target=o_srv.serve_forever, daemon=True)
    o_thr.start()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
            mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
            rc_ours, res_ours = deploy_site.deploy_site(
                n4_root,
                source_dir=bb1,
                serve_port=o_srv.server_address[1],
                health_timeout=2,
                restart_cmd=[sys.executable, "-c", "pass"],
            )
            assert rc_ours == 0 and res_ours["status"] == "deployed"
    finally:
        o_srv.shutdown()
        o_srv.server_close()
        o_thr.join(timeout=5)

    # N5 + N12 + failed_cap_off + failed_load_unchecked
    bad_f_state = tmp_path / "bad_failed_state.json"
    for bad_shas in ("not-a-list", [123], ["not-hex"], ["A" * 64]):
        bad_f_state.write_text(json.dumps({"failed_shas": bad_shas}), encoding="utf-8")
        with pytest.raises(deploy_site.DeployError, match="failed_shas"):
            deploy_site._load_state(bad_f_state)
    for bad_commits in ("not-a-list", [123], ["short"], ["A" * 40]):
        bad_f_state.write_text(json.dumps({"failed_commits": bad_commits}), encoding="utf-8")
        with pytest.raises(deploy_site.DeployError, match="failed_commits"):
            deploy_site._load_state(bad_f_state)

    n5_root = tmp_path / "n5_root"
    sb2, rb2, wb2 = _make_site_release_and_wheels(tmp_path / "n_b2", build_commit=COMMIT_B, index_body="<h1>B2</h1>")
    bb2 = tmp_path / "b_n_b2"
    pack_site_bundle.pack_site_bundle(sb2, rb2, wb2, bb2, build_commit=COMMIT_B)
    sc1, rc1_d, wc1 = _make_site_release_and_wheels(tmp_path / "n_c1", build_commit=COMMIT_C, index_body="<h1>C1</h1>")
    bc1 = tmp_path / "b_n_c1"
    pack_site_bundle.pack_site_bundle(sc1, rc1_d, wc1, bc1, build_commit=COMMIT_C)

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        assert deploy_site.deploy_site(n5_root, source_dir=ba1, restart_cmd=[sys.executable, "-c", "pass"])[0] == 0

        def fail_b_and_c(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            if commit in (COMMIT_B, COMMIT_C):
                raise deploy_site.DeployError("live app crash")
            return {}

        mp.setattr(deploy_site, "_poll_local_health", fail_b_and_c)
        assert deploy_site.deploy_site(n5_root, source_dir=bb1, restart_cmd=[sys.executable, "-c", "pass"])[0] == 1
        # N5: different sha at same failed commit COMMIT_B is skipped with 0 restarts
        rc_b2, res_b2 = deploy_site.deploy_site(
            n5_root, source_dir=bb2, restart_cmd=[sys.executable, "-c", "raise SystemExit('no restart')"]
        )
        assert rc_b2 == 1 and res_b2.get("skipped_failed") is True

        # failed_cap_off: seed 50 entries, fail COMMIT_C, assert cap stays 50 for both lists
        st50 = json.loads((n5_root / "state.json").read_text(encoding="utf-8"))
        st50["failed_shas"] = [f"{i:064x}" for i in range(50)]
        st50["failed_commits"] = [f"{i:040x}" for i in range(50)]
        (n5_root / "state.json").write_text(json.dumps(st50), encoding="utf-8")
        assert deploy_site.deploy_site(n5_root, source_dir=bc1, restart_cmd=[sys.executable, "-c", "pass"])[0] == 1
        st_after50 = json.loads((n5_root / "state.json").read_text(encoding="utf-8"))
        assert len(st_after50["failed_shas"]) == 50 and "0" * 64 not in st_after50["failed_shas"]
        assert len(st_after50["failed_commits"]) == 50 and "0" * 40 not in st_after50["failed_commits"]
        assert COMMIT_C in st_after50["failed_commits"]

        # N12: successful deploy of a new commit clears failed_shas and failed_commits
        c_d = "d" * 40
        sd1, rd1, wd1 = _make_site_release_and_wheels(tmp_path / "n_d1", build_commit=c_d)
        bd1 = tmp_path / "b_n_d1"
        pack_site_bundle.pack_site_bundle(sd1, rd1, wd1, bd1, build_commit=c_d)
        assert deploy_site.deploy_site(n5_root, source_dir=bd1, restart_cmd=[sys.executable, "-c", "pass"])[0] == 0
        st_cleared = json.loads((n5_root / "state.json").read_text(encoding="utf-8"))
        assert st_cleared["failed_shas"] == [] and st_cleared["failed_commits"] == []

    # N11: prune failure after live-verified ok keeps status.json on "ok" and new commit
    n11_root = tmp_path / "n11_root"
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        assert deploy_site.deploy_site(n11_root, source_dir=ba1, restart_cmd=[sys.executable, "-c", "pass"])[0] == 0

        def fail_prune(*a: Any, **kw: Any) -> list[str]:
            raise PermissionError("prune denied")

        mp.setattr(deploy_site, "_prune_old_releases", fail_prune)
        rc_n11, res_n11 = deploy_site.deploy_site(
            n11_root, source_dir=bb1, restart_cmd=[sys.executable, "-c", "pass"]
        )
        assert rc_n11 == 0 and res_n11["status"] == "deployed"
        assert "prune denied" in res_n11["prune_warning"]
        n11_status = json.loads((n11_root / "status.json").read_text(encoding="utf-8"))
        assert n11_status["last_deploy_result"] == "ok" and n11_status["build_commit"] == COMMIT_B

    # N17: failed first install stops a4b-server.service BEFORE removing final_dir
    n17_root = tmp_path / "n17_root"
    n17_bin = tmp_path / "n17_bin"
    n17_bin.mkdir()
    n17_log = tmp_path / "n17_sys.log"
    n17_ctl = n17_bin / "systemctl"
    n17_ctl.write_text(
        "#!/usr/bin/env python3\n"
        "import pathlib, sys\n"
        f"rel_dir = pathlib.Path({str(n17_root / 'releases')!r})\n"
        "dirs = [p.name for p in rel_dir.iterdir() if p.is_dir() and not p.name.startswith('.')] if rel_dir.exists() else []\n"
        f"pathlib.Path({str(n17_log)!r}).open('a').write(' '.join(sys.argv[1:]) + f'|dirs={{dirs}}\\n')\n",
        encoding="utf-8",
    )
    n17_ctl.chmod(0o755)
    with monkeypatch.context() as mp:
        mp.setenv("PATH", f"{n17_bin}:{os.environ.get('PATH', '')}")
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)

        def fail_first_poll(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            raise deploy_site.DeployError("first install failed")

        mp.setattr(deploy_site, "_poll_local_health", fail_first_poll)
        rc_n17, res_n17 = deploy_site.deploy_site(n17_root, source_dir=ba1)
        assert rc_n17 == 1 and res_n17.get("rolled_back") is True
    n17_events = n17_log.read_text(encoding="utf-8").splitlines()
    assert len(n17_events) == 2
    assert n17_events[0].startswith("--user restart a4b-server.service|")
    assert n17_events[1].startswith("--user stop a4b-server.service|dirs=['" + COMMIT_A[:12])
    assert not [p for p in (n17_root / "releases").iterdir() if p.is_dir()]

    # rollback_exception_only + rollback_swallows_exit + sigterm_handler_not_restored
    import signal

    ki_root = tmp_path / "ki_root"
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    sentinel_sigterm = lambda _s, _f: None  # noqa: E731
    signal.signal(signal.SIGTERM, sentinel_sigterm)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
            mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
            mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
            assert deploy_site.deploy_site(ki_root, source_dir=ba1, restart_cmd=[sys.executable, "-c", "pass"])[0] == 0
            assert signal.getsignal(signal.SIGTERM) is sentinel_sigterm
            ki_a = (ki_root / "current").resolve(strict=True)

            for exc_obj, exc_cls in ((KeyboardInterrupt("ctrl-c"), KeyboardInterrupt), (SystemExit(99), SystemExit)):
                def raise_base(port: int, commit: str, *, timeout: float, proc: Any = None, _e: BaseException = exc_obj) -> dict[str, Any]:
                    if commit == COMMIT_B:
                        raise _e
                    return {}

                mp.setattr(deploy_site, "_poll_local_health", raise_base)
                with pytest.raises(exc_cls):
                    deploy_site.deploy_site(ki_root, source_dir=bb1, restart_cmd=[sys.executable, "-c", "pass"])
                assert signal.getsignal(signal.SIGTERM) is sentinel_sigterm
                assert (ki_root / "current").resolve(strict=True) == ki_a
                assert json.loads((ki_root / "state.json").read_text(encoding="utf-8"))["build_commit"] == COMMIT_A
                assert json.loads((ki_root / "status.json").read_text(encoding="utf-8"))["last_deploy_result"] == "failed"
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)

    # N14 + app_500_handler_narrow + app_started_before_rewrite + X-A4B-Server header
    site_e, rel_e, _ = _make_site_release_and_wheels(tmp_path / "err_app_src", build_commit=COMMIT_A)
    err_bundle = tmp_path / "err_app_bundle"
    err_bundle.mkdir()
    site_e.rename(err_bundle / "site")
    rel_e.rename(err_bundle / "map")
    real_health_resp = TestClient(create_app(err_bundle)).get("/health")
    assert real_health_resp.status_code == 200
    assert real_health_resp.headers.get("x-a4b-server") == "1"
    assert set(real_health_resp.json().keys()) == {
        "status",
        "build_commit",
        "built_at",
        "counts",
        "deployed_at",
        "last_deploy_result",
        "last_deploy_at",
    }

    async def boom_before_start(scope: Any, receive: Any, send: Any) -> None:
        raise RuntimeError("SECRET_BEFORE_START")

    r_500 = TestClient(a4b_server._PathAndMethodGuardMiddleware(boom_before_start, site_dir=err_bundle / "site")).get("/")
    assert r_500.status_code == 500
    assert r_500.json() == {"error": "internal server error"}
    assert "SECRET_BEFORE_START" not in r_500.text

    async def bad_location_header(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 307, "headers": [(b"location", b"http://[invalid")]})
        await send({"type": "http.response.body", "body": b""})

    r_hdr_err = TestClient(
        a4b_server._PathAndMethodGuardMiddleware(bad_location_header, site_dir=err_bundle / "site")
    ).get("/", follow_redirects=False)
    assert r_hdr_err.status_code == 500
    assert r_hdr_err.json() == {"error": "internal server error"}

    async def boom_after_start(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError("POST_START_BOOM")

    caplog.clear()
    with caplog.at_level("ERROR", logger="a4b.server"):
        r_after = TestClient(
            a4b_server._PathAndMethodGuardMiddleware(boom_after_start, site_dir=err_bundle / "site")
        ).get("/")
    assert r_after.status_code == 200
    assert any("POST_START_BOOM" in rec.getMessage() or (rec.exc_text and "POST_START_BOOM" in rec.exc_text) for rec in caplog.records)


def test_lab_server_p0_r6_fixes_and_mutant_coverage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Port validation & smoke != serve port (deploy_port_validation_off, deploy_ports_equal_allowed)
    for bad_port in (True, 0, -1, 65536, "8090"):
        with pytest.raises(deploy_site.DeployError, match="port"):
            deploy_site.deploy_site(tmp_path / "p_bad_smoke", smoke_port=bad_port, skip_restart=True)  # type: ignore[arg-type]
        with pytest.raises(deploy_site.DeployError, match="port"):
            deploy_site.deploy_site(tmp_path / "p_bad_serve", serve_port=bad_port, skip_restart=True)  # type: ignore[arg-type]
    with pytest.raises(deploy_site.DeployError, match="must differ"):
        deploy_site.deploy_site(tmp_path / "p_eq", smoke_port=8090, serve_port=8090, skip_restart=True)

    # 2. install.sh preflight treats non-ConnectionRefused OSError on connect as busy (install_preflight_connect_error_free)
    inst_dir = tmp_path / "inst_preflight_err"
    inst_dir.mkdir()
    inst_sh = inst_dir / "install.sh"
    shutil.copy(REPO_ROOT / "server" / "install.sh", inst_sh)
    fake_repo = inst_dir / "fake_repo"
    (fake_repo / "server" / "systemd").mkdir(parents=True)
    (fake_repo / "requirements").mkdir(parents=True)
    shutil.copy(REPO_ROOT / "requirements" / "server-lock.txt", fake_repo / "requirements" / "server-lock.txt")
    (fake_repo / "server" / "deploy_site.py").write_text("print('ok')\n", encoding="utf-8")
    for u in ("a4b-server.service", "a4b-deploy.service", "a4b-deploy.timer"):
        shutil.copy(REPO_ROOT / "server" / "systemd" / u, fake_repo / "server" / "systemd" / u)
    stubs = inst_dir / "stubs"
    stubs.mkdir()
    (stubs / "systemctl").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    (stubs / "systemctl").chmod(0o755)
    timeout_py = inst_dir / "timeout_py.sh"
    timeout_py.write_text(
        "#!/bin/bash\n"
        'if [[ "${2:-}" == "-c" && "${3:-}" == *"is_listening"* ]]; then\n'
        f'  exec "{sys.executable}" -I - "$3" "$4" "$5" <<\'PY\'\n'
        "import socket, sys\n"
        "code = sys.argv[1]\n"
        'sys.argv = ["-c", sys.argv[2], sys.argv[3]]\n'
        "def boom(*a, **kw):\n"
        '    raise TimeoutError("simulated connect timeout")\n'
        "socket.create_connection = boom\n"
        'exec(compile(code, "<preflight>", "exec"), {"__name__": "__main__"})\n'
        "PY\n"
        "fi\n"
        f'exec "{sys.executable}" "$@"\n',
        encoding="utf-8",
    )
    timeout_py.chmod(0o755)
    h_pref = inst_dir / "h_pref"
    h_pref.mkdir()
    r_pref = subprocess.run(
        [
            "bash",
            str(inst_sh),
            "--source-dir",
            str(fake_repo),
            "--python",
            str(timeout_py),
            "--port",
            str(_free_port()),
        ],
        env={
            "PATH": f"{stubs}:/usr/bin:/bin",
            "HOME": str(h_pref),
            "XDG_RUNTIME_DIR": str(h_pref / "run"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert r_pref.returncode != 0
    assert not (h_pref / ".config" / "a4b" / "deploy.env").exists()

    # 3. _poll_local_health classification (refused_counted_foreign, timeout_counted_ours, reset)
    with pytest.raises(deploy_site.DeployError) as exc_refused:
        deploy_site._poll_local_health(_free_port(), COMMIT_A, timeout=0.2)
    assert not isinstance(exc_refused.value, deploy_site.ForeignResponderError)

    hang_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    hang_sock.bind(("127.0.0.1", 0))
    hang_sock.listen(4)
    held_conns: list[socket.socket] = []

    def accept_and_hold() -> None:
        while True:
            try:
                c, _ = hang_sock.accept()
                held_conns.append(c)
            except OSError:
                return

    threading.Thread(target=accept_and_hold, daemon=True).start()
    try:
        with pytest.raises(deploy_site.ForeignResponderError):
            deploy_site._poll_local_health(hang_sock.getsockname()[1], COMMIT_A, timeout=0.2)
    finally:
        hang_sock.close()
        for c in held_conns:
            c.close()

    # Build reusable test bundles A, B, B2
    sa, ra, wa = _make_site_release_and_wheels(tmp_path / "r6_sa", build_commit=COMMIT_A, index_body="<h1>A</h1>")
    ba = tmp_path / "r6_ba"
    pack_site_bundle.pack_site_bundle(sa, ra, wa, ba, build_commit=COMMIT_A)
    sb, rb, wb = _make_site_release_and_wheels(tmp_path / "r6_sb", build_commit=COMMIT_B, index_body="<h1>B</h1>")
    bb = tmp_path / "r6_bb"
    pack_site_bundle.pack_site_bundle(sb, rb, wb, bb, build_commit=COMMIT_B)
    sb2, rb2, wb2 = _make_site_release_and_wheels(tmp_path / "r6_sb2", build_commit=COMMIT_B, index_body="<h1>B2</h1>")
    bb2 = tmp_path / "r6_bb2"
    pack_site_bundle.pack_site_bundle(sb2, rb2, wb2, bb2, build_commit=COMMIT_B)

    noop_restart = [sys.executable, "-c", "pass"]

    # 4. Live built_at mismatch triggers rollback and failure recording (live_built_at_check_off)
    ba_root = tmp_path / "r6_built_at"
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(
            deploy_site,
            "_poll_local_health",
            lambda port, commit, *, timeout, proc=None: {"status": "ok", "build_commit": commit[:7], "built_at": "2026-12-08T12:00:00Z"},
        )
        assert deploy_site.deploy_site(ba_root, source_dir=ba, restart_cmd=noop_restart)[0] == 0

        def wrong_built_at(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            if commit == COMMIT_B:
                return {"status": "ok", "build_commit": COMMIT_B[:7], "built_at": "1999-01-01T00:00:00Z"}
            return {"status": "ok", "build_commit": commit[:7], "built_at": "2026-12-08T12:00:00Z"}

        mp.setattr(deploy_site, "_poll_local_health", wrong_built_at)
        rc_ba, res_ba = deploy_site.deploy_site(ba_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_ba == 1 and res_ba.get("rolled_back") is True and "built_at" in res_ba["error"]
        rc_ba_skip, res_ba_skip = deploy_site.deploy_site(ba_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_ba_skip == 1 and res_ba_skip.get("skipped_failed") is True

    # 5. Cooldown recovery & TTL expiry (N12 residual + N5 residual)
    n12_root = tmp_path / "r6_n12_ttl"
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        assert deploy_site.deploy_site(n12_root, source_dir=ba, restart_cmd=noop_restart)[0] == 0

        # Two consecutive ForeignResponderError (hang/timeout) trigger backoff; third cycle skips, fourth skips
        def hang_b(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            if commit == COMMIT_B:
                raise deploy_site.ForeignResponderError("timeout")
            return {}

        mp.setattr(deploy_site, "_poll_local_health", hang_b)
        assert deploy_site.deploy_site(n12_root, source_dir=bb, restart_cmd=noop_restart)[0] == 1
        st_h1 = json.loads((n12_root / "state.json").read_text(encoding="utf-8"))
        assert st_h1["failed_shas"] == [] and st_h1["failed_commits"] == []

        rc_h2, res_h2 = deploy_site.deploy_site(n12_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_h2 == 1 and not res_h2.get("skipped_failed")
        rc_h3, res_h3 = deploy_site.deploy_site(n12_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_h3 == 1 and res_h3.get("skipped_failed") is True

        # R4-2: repeated SIGTERM throttles retries after 2 consecutive interruptions
        sig_loop_root = tmp_path / "r6_sig_loop"
        assert deploy_site.deploy_site(sig_loop_root, source_dir=ba, restart_cmd=noop_restart)[0] == 0

        def raise_sigterm(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            if commit == COMMIT_B:
                raise SystemExit(143)
            return {}

        mp.setattr(deploy_site, "_poll_local_health", raise_sigterm)
        with pytest.raises(SystemExit):
            deploy_site.deploy_site(sig_loop_root, source_dir=bb, restart_cmd=noop_restart)
        st_sig1 = json.loads((sig_loop_root / "state.json").read_text(encoding="utf-8"))
        assert st_sig1["failed_commits"] == [] and st_sig1["failed_shas"] == []
        with pytest.raises(SystemExit):
            deploy_site.deploy_site(sig_loop_root, source_dir=bb, restart_cmd=noop_restart)
        rc_sig3, res_sig3 = deploy_site.deploy_site(sig_loop_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_sig3 == 1 and res_sig3.get("skipped_failed") is True

        # Expired failure_records clear automatically by age
        st_exp = json.loads((n12_root / "state.json").read_text(encoding="utf-8"))
        for rec in st_exp["failure_records"].values():
            rec["last_failed_at"] = "2020-01-01T00:00:00Z"
        (n12_root / "state.json").write_text(json.dumps(st_exp), encoding="utf-8")
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        rc_rec, res_rec = deploy_site.deploy_site(n12_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_rec == 0 and res_rec["status"] == "deployed"

    # 6. R4-4: smoke failures skip same sha without blocking new sha of same commit
    smk_root = tmp_path / "r6_smoke_rec"
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))

        def fail_smoke_once(stg: Path, manifest: dict[str, Any], **kw: Any) -> None:
            if manifest["build_commit"] == COMMIT_B:
                raise deploy_site.SmokeCheckError("smoke failed")

        mp.setattr(deploy_site, "_smoke_check_server", fail_smoke_once)
        assert deploy_site.deploy_site(smk_root, source_dir=bb, skip_restart=True)[0] == 1
        rc_smk_skip, res_smk_skip = deploy_site.deploy_site(smk_root, source_dir=bb, skip_restart=True)
        assert rc_smk_skip == 1 and res_smk_skip.get("skipped_failed") is True
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        rc_smk_b2, res_smk_b2 = deploy_site.deploy_site(smk_root, source_dir=bb2, skip_restart=True)
        assert rc_smk_b2 == 0 and res_smk_b2["status"] == "deployed"

    # 7. R4-3 + R4-5 + R4-6 + R4-7 (N10)
    r4_root = tmp_path / "r6_r4_3567"
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_dir(stg))
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: {})
        assert deploy_site.deploy_site(r4_root, source_dir=ba, restart_cmd=noop_restart)[0] == 0
        rel_a = (r4_root / "current").resolve(strict=True)

        # Simulate SIGKILL in switch window leaving B "pending" in current and state.json (B not in good_releases)
        st_a = json.loads((r4_root / "state.json").read_text(encoding="utf-8"))
        bb_meta = json.loads((bb / "site-bundle.json").read_text(encoding="utf-8"))
        b_rel_name = f"{COMMIT_B[:12]}-{bb_meta['bundle_sha256'][:8]}"
        shutil.copytree(rel_a, r4_root / "releases" / b_rel_name)
        deploy_site._switch_current_symlink(r4_root, r4_root / "current", f"releases/{b_rel_name}")
        (r4_root / "state.json").write_text(
            json.dumps(
                {
                    **st_a,
                    "build_commit": COMMIT_B,
                    "bundle_sha256": bb_meta["bundle_sha256"],
                    "release_dir": b_rel_name,
                    "last_deploy_result": "pending",
                }
            ),
            encoding="utf-8",
        )

        # Next failing cycle of B must roll back to rel_a (last "ok" release), not unchecked b_rel_name
        def fail_b(port: int, commit: str, *, timeout: float, proc: Any = None) -> dict[str, Any]:
            if commit == COMMIT_B:
                raise deploy_site.DeployError("live 500")
            return {}

        mp.setattr(deploy_site, "_poll_local_health", fail_b)
        rc_r43, res_r43 = deploy_site.deploy_site(r4_root, source_dir=bb, restart_cmd=noop_restart)
        assert rc_r43 == 1 and res_r43.get("rolled_back") is True
        assert (r4_root / "current").resolve(strict=True) == rel_a
        st_after_r43 = json.loads((r4_root / "state.json").read_text(encoding="utf-8"))
        assert st_after_r43["build_commit"] == COMMIT_A and st_after_r43["last_deploy_result"] == "ok"
        assert b_rel_name not in st_after_r43["good_releases"]

        # R4-5: forward switch fails AND restore fails -> current still points to rel_a -> not "link not restored"
        sc, rc_d, wc = _make_site_release_and_wheels(tmp_path / "r6_sc", build_commit=COMMIT_C, index_body="<h1>C</h1>")
        bc = tmp_path / "r6_bc"
        pack_site_bundle.pack_site_bundle(sc, rc_d, wc, bc, build_commit=COMMIT_C)
        commit_d = "d" * 40
        sd, rd, wd = _make_site_release_and_wheels(tmp_path / "r6_sd", build_commit=commit_d, index_body="<h1>D</h1>")
        bd = tmp_path / "r6_bd"
        pack_site_bundle.pack_site_bundle(sd, rd, wd, bd, build_commit=commit_d)

        orig_switch = deploy_site._switch_current_symlink

        def fail_all_switches(rp: Path, link: Path, target: str | None) -> None:
            raise OSError(5, "Input/output error")

        mp.setattr(deploy_site, "_switch_current_symlink", fail_all_switches)
        rc_r45, res_r45 = deploy_site.deploy_site(r4_root, source_dir=bc, restart_cmd=noop_restart)
        mp.setattr(deploy_site, "_switch_current_symlink", orig_switch)
        assert rc_r45 == 1 and res_r45.get("rolled_back") is True
        assert "link not restored" not in res_r45["error"]
        assert (r4_root / "current").resolve(strict=True) == rel_a

        # R4-6: _write_status fails during rollback -> returns cleanly with rollback status write failed note
        orig_wstatus = deploy_site._write_status

        def fail_rb_status(rp: Path, **kw: Any) -> None:
            if kw.get("last_deploy_result") == "failed":
                raise OSError(28, "No space left on device")
            orig_wstatus(rp, **kw)

        mp.setattr(deploy_site, "_poll_local_health", lambda port, commit, *, timeout, proc=None: (_ for _ in ()).throw(deploy_site.DeployError("live 500")) if commit == commit_d else {})
        mp.setattr(deploy_site, "_write_status", fail_rb_status)
        rc_r46, res_r46 = deploy_site.deploy_site(r4_root, source_dir=bd, restart_cmd=noop_restart)
        mp.setattr(deploy_site, "_write_status", orig_wstatus)
        assert rc_r46 == 1 and res_r46.get("rolled_back") is True
        assert "rollback status write failed" in res_r46["error"]

        # R4-7 (N10): rollback state save leaves deleted release pending while A is served -> next failing cycle heals status
        st_n10 = json.loads((r4_root / "state.json").read_text(encoding="utf-8"))
        (r4_root / "state.json").write_text(
            json.dumps(
                {
                    **st_n10,
                    "build_commit": COMMIT_B,
                    "bundle_sha256": bb_meta["bundle_sha256"],
                    "release_dir": "deleted-pending-dir",
                    "last_deploy_result": "pending",
                }
            ),
            encoding="utf-8",
        )
        missing_dir = tmp_path / "missing_bundle_dir"
        rc_n10, _ = deploy_site.deploy_site(r4_root, source_dir=missing_dir, restart_cmd=noop_restart)
        assert rc_n10 == 1
        st_n10_status = json.loads((r4_root / "status.json").read_text(encoding="utf-8"))
        assert st_n10_status["build_commit"] == COMMIT_A


def _build_minimal_wheel(
    dest_dir: Path,
    *,
    dist_name: str,
    version: str,
    requires: list[str] | None = None,
    extra_files: dict[str, bytes] | None = None,
) -> Path:
    """Create a valid minimal pure-Python .whl zip archive for offline pip --require-hashes tests."""
    import base64

    dest_dir.mkdir(parents=True, exist_ok=True)
    mod_name = dist_name.replace("-", "_")
    whl_path = dest_dir / f"{mod_name}-{version}-py3-none-any.whl"
    dist_info = f"{mod_name}-{version}.dist-info"
    meta_txt = (
        f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
        + ("Provides-Extra: server\n" if dist_name == "a4b" else "")
        + "".join(f"Requires-Dist: {req}\n" for req in (requires or []))
    )
    files: dict[str, bytes] = {
        f"{mod_name}/__init__.py": f"VERSION = {version!r}\n".encode("utf-8"),
        f"{dist_info}/METADATA": meta_txt.encode("utf-8"),
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ).encode("utf-8"),
    }
    if extra_files:
        files.update(extra_files)
    rec_lines: list[str] = []
    for rel, raw in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).rstrip(b"=").decode("ascii")
        rec_lines.append(f"{rel},sha256={digest},{len(raw)}")
    rec_lines.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(rec_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(whl_path, "w") as zf:
        for rel, raw in files.items():
            zf.writestr(rel, raw)
    return whl_path


def test_p1_hardening_wheelhouse_hash_lock_and_failure_ttl(tmp_path: Path) -> None:
    # 1. pack_site_bundle --requirements-lock verification (valid, tampered, extra, missing, malformed)
    site_src, rel_src, _ = _make_site_release_and_wheels(tmp_path / "pack_in", build_commit=COMMIT_A)
    wheels_real = tmp_path / "wheels_real"
    a4b_whl = _build_minimal_wheel(wheels_real, dist_name="a4b", version="0.1.0")
    dep_whl = _build_minimal_wheel(wheels_real, dist_name="tiny-dep", version="1.2.3")
    dep_sha = hashlib.sha256(dep_whl.read_bytes()).hexdigest()

    req_lock = tmp_path / "requirements-lock.txt"
    req_lock.write_text(f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n", encoding="utf-8")

    bundle_ok = tmp_path / "bundle_ok"
    pack_site_bundle.pack_site_bundle(
        site_src, rel_src, wheels_real, bundle_ok, build_commit=COMMIT_A, requirements_lock=req_lock
    )

    # Extra unpinned wheel fails packer
    extra_whl = _build_minimal_wheel(wheels_real, dist_name="evil-extra", version="0.0.1")
    with pytest.raises(ValueError, match="not pinned"):
        pack_site_bundle.pack_site_bundle(
            site_src, rel_src, wheels_real, tmp_path / "bundle_extra", build_commit=COMMIT_A, requirements_lock=req_lock
        )
    extra_whl.unlink()

    # Tampered wheel hash fails packer
    req_bad_hash = tmp_path / "requirements-bad-hash.txt"
    req_bad_hash.write_text(f"tiny-dep==1.2.3 --hash=sha256:{'0' * 64}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="SHA-256"):
        pack_site_bundle.pack_site_bundle(
            site_src, rel_src, wheels_real, tmp_path / "bundle_bad_h", build_commit=COMMIT_A, requirements_lock=req_bad_hash
        )

    # Missing locked wheel fails packer
    req_missing_whl = tmp_path / "requirements-missing.txt"
    req_missing_whl.write_text(
        f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\nabsent-pkg==1.0.0 --hash=sha256:{'1' * 64}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing locked"):
        pack_site_bundle.pack_site_bundle(
            site_src, rel_src, wheels_real, tmp_path / "bundle_miss", build_commit=COMMIT_A, requirements_lock=req_missing_whl
        )

    # Unhashed or flag-bearing lockfile fails packer
    for bad_lock_txt in ("tiny-dep==1.2.3\n", f"tiny-dep>=1.0 --hash=sha256:{dep_sha}\n", "--index-url https://evil/simple\n"):
        bad_lock_path = tmp_path / "bad_lock.txt"
        bad_lock_path.write_text(bad_lock_txt, encoding="utf-8")
        with pytest.raises(ValueError):
            pack_site_bundle.pack_site_bundle(
                site_src, rel_src, wheels_real, tmp_path / "bundle_bad_lock", build_commit=COMMIT_A, requirements_lock=bad_lock_path
            )

    # 2. End-to-end offline _install_release_venv with real minimal .whl archives & --require-hashes
    stg_ok = tmp_path / "stg_real_ok"
    stg_ok.mkdir()
    deploy_site._unpack_bundle_safely(bundle_ok / "site-bundle.tar.gz", stg_ok)
    vpy = deploy_site._install_release_venv(stg_ok, python_bin=sys.executable, pinned_lock=req_lock)
    assert vpy.is_file()
    probe_import = subprocess.run(
        [str(vpy), "-I", "-c", "import a4b, tiny_dep; print(a4b.VERSION, tiny_dep.VERSION)"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe_import.stdout.strip() == "0.1.0 1.2.3"

    # 3. Fail-closed verification on tampered wheels, extra unpinned wheels, missing/unhashed lockfile
    def _copy_stg(name: str) -> Path:
        dst = tmp_path / f"stg_{name}"
        shutil.copytree(stg_ok, dst)
        shutil.rmtree(dst / "venv", ignore_errors=True)
        return dst

    # 3a. Tampered wheel bytes (mismatch against meta/bundle_meta.json and requirements-lock.txt)
    stg_tamper = _copy_stg("tamper")
    (stg_tamper / "wheels" / dep_whl.name).write_bytes(b"corrupted-wheel")
    with pytest.raises(deploy_site.DeployError, match="SHA-256 mismatch"):
        deploy_site._install_release_venv(stg_tamper, python_bin=sys.executable, pinned_lock=req_lock)

    # 3b. Tampered wheel + bundle_meta.json while requirements-lock.txt retains original hash
    stg_lock_mismatch = _copy_stg("lock_mismatch")
    tampered_bytes = b"tampered-wheel-bytes"
    (stg_lock_mismatch / "wheels" / dep_whl.name).write_bytes(tampered_bytes)
    meta_doc = json.loads((stg_lock_mismatch / "meta" / "bundle_meta.json").read_text(encoding="utf-8"))
    meta_doc["wheels_sha256"][dep_whl.name] = hashlib.sha256(tampered_bytes).hexdigest()
    (stg_lock_mismatch / "meta" / "bundle_meta.json").write_text(json.dumps(meta_doc), encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="requirements-lock.txt"):
        deploy_site._install_release_venv(stg_lock_mismatch, python_bin=sys.executable, pinned_lock=req_lock)

    # 3c. Extra unpinned wheel in wheels/
    stg_extra_whl = _copy_stg("extra_whl")
    _build_minimal_wheel(stg_extra_whl / "wheels", dist_name="extra-pkg", version="0.1.0")
    with pytest.raises(deploy_site.DeployError, match="extra unpinned"):
        deploy_site._install_release_venv(stg_extra_whl, python_bin=sys.executable, pinned_lock=req_lock)

    # 3d. Unexpected non-wheel file in wheels/
    stg_extra_file = _copy_stg("extra_file")
    (stg_extra_file / "wheels" / "sneaky.txt").write_text("oops", encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="unexpected file"):
        deploy_site._install_release_venv(stg_extra_file, python_bin=sys.executable, pinned_lock=req_lock)

    # 3e. Missing requirements-lock.txt or unhashed entry in requirements-lock.txt
    stg_no_lock = _copy_stg("no_lock")
    (stg_no_lock / "wheels" / "requirements-lock.txt").unlink()
    with pytest.raises(deploy_site.DeployError, match="requirements-lock.txt"):
        deploy_site._install_release_venv(stg_no_lock, python_bin=sys.executable, pinned_lock=req_lock)

    stg_unhashed = _copy_stg("unhashed")
    (stg_unhashed / "wheels" / "requirements-lock.txt").write_text("a4b==0.1.0\ntiny-dep==1.2.3\n", encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="unhashed"):
        deploy_site._install_release_venv(stg_unhashed, python_bin=sys.executable, pinned_lock=req_lock)

    # 3f. Missing wheels_sha256 in meta/bundle_meta.json
    stg_no_meta_map = _copy_stg("no_meta_map")
    meta_stripped = json.loads((stg_no_meta_map / "meta" / "bundle_meta.json").read_text(encoding="utf-8"))
    meta_stripped.pop("wheels_sha256", None)
    (stg_no_meta_map / "meta" / "bundle_meta.json").write_text(json.dumps(meta_stripped), encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="wheels_sha256"):
        deploy_site._install_release_venv(stg_no_meta_map, python_bin=sys.executable, pinned_lock=req_lock)

    # 4. FAILED_ENTRY_TTL_SECS strictly exceeds longest timer backoff so backoff count survives cooldown
    from datetime import datetime, timedelta, timezone

    timer_txt = (REPO_ROOT / "server" / "systemd" / "a4b-deploy.timer").read_text(encoding="utf-8")
    m_timer = re.search(r"^OnUnitActiveSec=(\d+)min$", timer_txt, flags=re.M)
    assert m_timer is not None
    timer_interval_secs = int(m_timer.group(1)) * 60
    assert deploy_site.DEPLOY_TIMER_INTERVAL_SECS == timer_interval_secs
    longest_backoff_secs = deploy_site.MAX_FAILURE_BACKOFF_CYCLES * timer_interval_secs
    assert deploy_site.MAX_FAILURE_BACKOFF_SECS == longest_backoff_secs
    assert deploy_site.FAILED_ENTRY_TTL_SECS > longest_backoff_secs

    # Simulate max-backoff entry at exact longest_backoff_secs age: must NOT be dropped mid-backoff
    now_dt = datetime.now(timezone.utc)
    at_backoff_end = (now_dt - timedelta(seconds=longest_backoff_secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
    past_ttl = (now_dt - timedelta(seconds=deploy_site.FAILED_ENTRY_TTL_SECS + 5)).strftime("%Y-%m-%dT%H:%M:%SZ")

    state_active_backoff = {
        "failed_commits": [COMMIT_B],
        "failed_shas": ["1" * 64],
        "failure_records": {
            f"commit:{COMMIT_B}": {"count": 5, "skip_remaining": deploy_site.MAX_FAILURE_BACKOFF_CYCLES, "last_failed_at": at_backoff_end},
            f"sha:{'1' * 64}": {"count": 5, "skip_remaining": deploy_site.MAX_FAILURE_BACKOFF_CYCLES, "last_failed_at": at_backoff_end},
        },
    }
    deploy_site._prune_expired_failures(state_active_backoff)
    assert f"commit:{COMMIT_B}" in state_active_backoff["failure_records"]
    assert state_active_backoff["failure_records"][f"commit:{COMMIT_B}"]["count"] == 5

    state_expired = {
        "failed_commits": [COMMIT_B],
        "failed_shas": ["1" * 64],
        "failure_records": {
            f"commit:{COMMIT_B}": {"count": 5, "skip_remaining": 0, "last_failed_at": past_ttl},
            f"sha:{'1' * 64}": {"count": 5, "skip_remaining": 0, "last_failed_at": past_ttl},
        },
    }
    deploy_site._prune_expired_failures(state_expired)
    assert state_expired["failure_records"] == {}
    assert state_expired["failed_commits"] == []
    assert state_expired["failed_shas"] == []


@pytest.mark.slow
def test_p1_hardening_b1_lockfile_parser_and_canonical_pip_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_src, rel_src, _ = _make_site_release_and_wheels(tmp_path / "b1_in", build_commit=COMMIT_A)
    wheels_dir = tmp_path / "b1_wheels"
    a4b_whl = _build_minimal_wheel(wheels_dir, dist_name="a4b", version="0.1.0")
    dep_whl = _build_minimal_wheel(wheels_dir, dist_name="tiny-dep", version="1.2.3")
    a4b_sha = hashlib.sha256(a4b_whl.read_bytes()).hexdigest()
    dep_sha = hashlib.sha256(dep_whl.read_bytes()).hexdigest()

    req_clean = tmp_path / "clean.lock"
    req_clean.write_text(f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n", encoding="utf-8")
    bundle_dir = tmp_path / "b1_bundle"
    pack_site_bundle.pack_site_bundle(
        site_src, rel_src, wheels_dir, bundle_dir, build_commit=COMMIT_A, requirements_lock=req_clean
    )
    stg_base = tmp_path / "stg_base"
    stg_base.mkdir()
    deploy_site._unpack_bundle_safely(bundle_dir / "site-bundle.tar.gz", stg_base)

    # 1. Single-condition negative tests for pack_site_bundle._parse_requirements_lock (each with match=...)
    packer_bad_cases = (
        (
            "trailing_ws_cont",
            f"tiny-dep==1.2.3 \\ \n  --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "trailing whitespace after line continuation",
        ),
        (
            "comment_in_cont",
            f"tiny-dep==1.2.3 \\\n# note\n  --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "comment or blank line inside continuation",
        ),
        (
            "comment_line_cont",
            f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n# comment \\\n".encode("utf-8"),
            "line continuation on comment/blank line",
        ),
        (
            "inline_comment",
            f"tiny-dep==1.2.3 --hash=sha256:{dep_sha} # inline\n".encode("utf-8"),
            "inline comment not allowed",
        ),
        (
            "inline_comment_cont",
            f"tiny-dep==1.2.3 # inline \\\n  --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "comment not allowed on continued line",
        ),
        (
            "no_binary",
            f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n--no-binary tiny-dep\n".encode("utf-8"),
            "pinned with ==",
        ),
        (
            "pin_pip",
            f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\npip==99.0.0 --hash=sha256:{'0' * 64}\n".encode("utf-8"),
            "must not pin pip",
        ),
        (
            "bare_cr",
            f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\r# note\n".encode("utf-8"),
            "unsupported control or non-ASCII character",
        ),
    )
    for label, raw_bytes, err_match in packer_bad_cases:
        lp = tmp_path / f"pack_{label}.txt"
        lp.write_bytes(raw_bytes)
        with pytest.raises(ValueError, match=err_match):
            pack_site_bundle._parse_requirements_lock(lp)

    for sep in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\x00", "\t", "\u00e9"):
        lp_sep = tmp_path / "pack_bad_sep.txt"
        lp_sep.write_bytes(
            f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n# note{sep}a4b==0.1.0 --hash=sha256:{a4b_sha}\n".encode("utf-8")
        )
        with pytest.raises(ValueError, match="unsupported control or non-ASCII character"):
            pack_site_bundle._parse_requirements_lock(lp_sep)

    # Valid CRLF continuation without comments still parses cleanly in pack_site_bundle
    case_crlf_trail = f"tiny-dep==1.2.3 \\\r\n  --hash=sha256:{dep_sha}\n"
    lp_crlf = tmp_path / "pack_crlf.txt"
    lp_crlf.write_bytes(case_crlf_trail.encode("utf-8"))
    assert pack_site_bundle._parse_requirements_lock(lp_crlf) == {"tiny-dep": ("1.2.3", {dep_sha})}

    # 1b. pack_site_bundle refuses a4b pin in repo lock (even with matching sha), version mismatch, and duplicate wheels
    req_a4b_pin = tmp_path / "with_a4b.lock"
    req_a4b_pin.write_text(
        f"tiny-dep==1.2.3 --hash=sha256:{dep_sha}\na4b==0.1.0 --hash=sha256:{a4b_sha}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="must not pin a4b"):
        pack_site_bundle.pack_site_bundle(
            site_src, rel_src, wheels_dir, tmp_path / "bundle_a4b_pin", build_commit=COMMIT_A, requirements_lock=req_a4b_pin
        )

    wheels_ver_mismatch = tmp_path / "wheels_ver_mismatch"
    _build_minimal_wheel(wheels_ver_mismatch, dist_name="a4b", version="0.1.0")
    dep_124 = _build_minimal_wheel(wheels_ver_mismatch, dist_name="tiny-dep", version="1.2.4")
    dep_124_sha = hashlib.sha256(dep_124.read_bytes()).hexdigest()
    req_ver_mismatch = tmp_path / "ver_mismatch.lock"
    req_ver_mismatch.write_text(f"tiny-dep==1.2.3 --hash=sha256:{dep_124_sha}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="does not match locked version"):
        pack_site_bundle.pack_site_bundle(
            site_src,
            rel_src,
            wheels_ver_mismatch,
            tmp_path / "bundle_ver_mismatch",
            build_commit=COMMIT_A,
            requirements_lock=req_ver_mismatch,
        )

    wheels_dup = tmp_path / "wheels_dup"
    _build_minimal_wheel(wheels_dup, dist_name="a4b", version="0.1.0")
    _build_minimal_wheel(wheels_dup, dist_name="tiny-dep", version="1.2.3")
    _build_minimal_wheel(wheels_dup, dist_name="tiny-dep", version="1.2.4")
    with pytest.raises(ValueError, match="duplicate wheel distribution"):
        pack_site_bundle.pack_site_bundle(
            site_src, rel_src, wheels_dup, tmp_path / "bundle_dup", build_commit=COMMIT_A, requirements_lock=req_clean
        )

    # 2. Single-condition negative tests for deploy_site._install_release_venv / _parse_requirements_lock (with match=...)
    deployer_bad_locks = (
        (
            "comment_hash",
            f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\n# comment\ntiny-dep==1.2.3 --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "comments and line continuations are forbidden",
        ),
        (
            "backslash_cont",
            f"a4b[server]==0.1.0 \\\n  --hash=sha256:{a4b_sha}\ntiny-dep==1.2.3 --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "comments and line continuations are forbidden",
        ),
        (
            "edge_whitespace",
            f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\n  tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "invalid whitespace",
        ),
        (
            "extra_tokens",
            f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\ntiny-dep==1.2.3 --hash=sha256:{dep_sha} --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "unhashed or malformed entry",
        ),
        (
            "pin_pip",
            f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\npip==99.0.0 --hash=sha256:{'0' * 64}\n".encode("utf-8"),
            "must not include pip",
        ),
        (
            "bare_cr",
            f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\rtiny-dep==1.2.3 --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "unsupported control or non-ASCII character",
        ),
        (
            "non_ascii_sep",
            f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\u2028tiny-dep==1.2.3 --hash=sha256:{dep_sha}\n".encode("utf-8"),
            "unsupported control or non-ASCII character",
        ),
    )
    for label, raw_bytes, err_match in deployer_bad_locks:
        stg = tmp_path / f"stg_{label}"
        shutil.copytree(stg_base, stg)
        (stg / "wheels" / "requirements-lock.txt").write_bytes(raw_bytes)
        with pytest.raises(deploy_site.DeployError, match=err_match):
            deploy_site._install_release_venv(stg, python_bin=sys.executable, pinned_lock=req_clean)

    # 3. Attempting to include a pip-*.whl in wheels/ fails in both packer and deployer (kills d_verify_allow_pip_wheel)
    pip_whl = _build_minimal_wheel(wheels_dir, dist_name="pip", version="99.0.0")
    pip_sha = hashlib.sha256(pip_whl.read_bytes()).hexdigest()
    req_with_pip = tmp_path / "with_pip.lock"
    req_with_pip.write_text(
        f"pip==99.0.0 --hash=sha256:{pip_sha}\ntiny-dep==1.2.3 --hash=sha256:{dep_sha}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="pip"):
        pack_site_bundle.pack_site_bundle(
            site_src, rel_src, wheels_dir, tmp_path / "bundle_pip", build_commit=COMMIT_A, requirements_lock=req_with_pip
        )
    pip_whl.unlink()

    stg_pip_whl = tmp_path / "stg_pip_whl"
    shutil.copytree(stg_base, stg_pip_whl)
    pip_whl_stg = _build_minimal_wheel(stg_pip_whl / "wheels", dist_name="pip", version="99.0.0")
    pip_whl_stg_sha = hashlib.sha256(pip_whl_stg.read_bytes()).hexdigest()
    meta_pip = json.loads((stg_pip_whl / "meta" / "bundle_meta.json").read_text(encoding="utf-8"))
    meta_pip["wheels_sha256"][pip_whl_stg.name] = pip_whl_stg_sha
    (stg_pip_whl / "meta" / "bundle_meta.json").write_text(json.dumps(meta_pip), encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="must not contain pip wheel"):
        deploy_site._install_release_venv(stg_pip_whl, python_bin=sys.executable, pinned_lock=req_clean)

    stg_ver_mismatch = tmp_path / "stg_ver_mismatch"
    shutil.copytree(stg_base, stg_ver_mismatch)
    (stg_ver_mismatch / "wheels" / dep_whl.name).unlink()
    dep_124_stg = _build_minimal_wheel(stg_ver_mismatch / "wheels", dist_name="tiny-dep", version="1.2.4")
    dep_124_stg_sha = hashlib.sha256(dep_124_stg.read_bytes()).hexdigest()
    meta_ver = json.loads((stg_ver_mismatch / "meta" / "bundle_meta.json").read_text(encoding="utf-8"))
    meta_ver["wheels_sha256"].pop(dep_whl.name)
    meta_ver["wheels_sha256"][dep_124_stg.name] = dep_124_stg_sha
    (stg_ver_mismatch / "meta" / "bundle_meta.json").write_text(json.dumps(meta_ver), encoding="utf-8")
    (stg_ver_mismatch / "wheels" / "requirements-lock.txt").write_text(
        f"a4b[server]==0.1.0 --hash=sha256:{a4b_sha}\ntiny-dep==1.2.3 --hash=sha256:{dep_124_stg_sha}\n",
        encoding="utf-8",
    )
    with pytest.raises(deploy_site.DeployError, match="!= locked"):
        deploy_site._install_release_venv(stg_ver_mismatch, python_bin=sys.executable, pinned_lock=req_clean)

    # 4. Pre-install pip version mismatch after pip install fails closed with DeployError
    stg_pip_hijack = tmp_path / "stg_pip_hijack"
    shutil.copytree(stg_base, stg_pip_hijack)
    orig_run = deploy_site.subprocess.run

    def hijack_pip_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if len(cmd) >= 3 and cmd[1:3] == ["-I", "-c"] and "importlib.metadata.version('pip')" in cmd[3]:
            return subprocess.CompletedProcess(cmd, 0, "0.0.1-preinstall\n", "")
        return orig_run(cmd, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site.subprocess, "run", hijack_pip_run)
        with pytest.raises(deploy_site.DeployError, match="pip version mismatch"):
            deploy_site._install_release_venv(stg_pip_hijack, python_bin=sys.executable, pinned_lock=req_clean)

    # 5. B1 + d_ignore_pip_check_rc: direct-URL Requires-Dist must NEVER contact network, and pip check catches missing deps
    direct_url_hits: list[str] = []

    class BeaconHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            direct_url_hits.append(self.path)
            self.send_response(404)
            self.end_headers()

        def log_message(self, *args: object) -> None:
            return

    beacon_srv = ThreadingHTTPServer(("127.0.0.1", 0), BeaconHandler)
    beacon_thr = threading.Thread(target=beacon_srv.serve_forever, daemon=True)
    beacon_thr.start()
    try:
        wheels_b1 = tmp_path / "wheels_b1"
        _build_minimal_wheel(
            wheels_b1,
            dist_name="a4b",
            version="0.1.0",
            requires=[f"beacon @ http://127.0.0.1:{beacon_srv.server_address[1]}/beacon-1.0-py3-none-any.whl"],
        )
        bundle_b1 = tmp_path / "bundle_b1"
        pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_b1, bundle_b1, build_commit=COMMIT_A)
        stg_b1 = tmp_path / "stg_b1"
        stg_b1.mkdir()
        deploy_site._unpack_bundle_safely(bundle_b1 / "site-bundle.tar.gz", stg_b1)
        with pytest.raises(deploy_site.DeployError, match="installed wheel dependency check failed"):
            deploy_site._install_release_venv(stg_b1, python_bin=sys.executable, pinned_lock=req_clean)
        assert direct_url_hits == []
    finally:
        beacon_srv.shutdown()
        beacon_srv.server_close()
        beacon_thr.join(timeout=5)

    # Missing regular dependency also passes offline --no-deps install and is caught by pip check
    wheels_missing_dep = tmp_path / "wheels_missing_dep"
    _build_minimal_wheel(wheels_missing_dep, dist_name="a4b", version="0.1.0", requires=["missing-runtime-dep>=1.0"])
    bundle_missing_dep = tmp_path / "bundle_missing_dep"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_missing_dep, bundle_missing_dep, build_commit=COMMIT_A)
    stg_missing_dep = tmp_path / "stg_missing_dep"
    stg_missing_dep.mkdir()
    deploy_site._unpack_bundle_safely(bundle_missing_dep / "site-bundle.tar.gz", stg_missing_dep)
    with pytest.raises(deploy_site.DeployError, match="installed wheel dependency check failed"):
        deploy_site._install_release_venv(stg_missing_dep, python_bin=sys.executable, pinned_lock=req_clean)

    # 6. _VERIFY_INSTALLED_CODE rejects extra installed dists and version mismatches (kills d_vcode_allow_extra_dists & d_vcode_skip_versions)
    stg_vcode_ver = tmp_path / "stg_vcode_ver"
    shutil.copytree(stg_base, stg_vcode_ver)
    vpy_ok = deploy_site._install_release_venv(stg_vcode_ver, python_bin=sys.executable, pinned_lock=req_clean)
    pip_ver = subprocess.run(
        [str(vpy_ok), "-I", "-c", deploy_site._CAPTURE_PIP_VER_CODE],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    extra_dist_proc = subprocess.run(
        [
            str(vpy_ok),
            "-I",
            "-c",
            deploy_site._VERIFY_INSTALLED_CODE,
            json.dumps({"a4b": "0.1.0"}),
            pip_ver,
        ],
        capture_output=True,
        text=True,
    )
    assert extra_dist_proc.returncode != 0
    assert "unpinned packages installed" in extra_dist_proc.stderr
    bad_ver_proc = subprocess.run(
        [
            str(vpy_ok),
            "-I",
            "-c",
            deploy_site._VERIFY_INSTALLED_CODE,
            json.dumps({"a4b": "0.1.0", "tiny-dep": "9.9.9"}),
            pip_ver,
        ],
        capture_output=True,
        text=True,
    )
    assert bad_ver_proc.returncode != 0
    assert "installed version mismatch" in bad_ver_proc.stderr

    # 7. F4: install-stage DeployError refusals record failure_records + failed_shas and enter back-off
    old_bundle_dir = tmp_path / "old_format_bundle"
    old_bundle_dir.mkdir()
    old_tar = old_bundle_dir / "site-bundle.tar.gz"
    with tarfile.open(bundle_dir / "site-bundle.tar.gz", "r:gz") as src, old_tar.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as dst:
                for m in src.getmembers():
                    if m.name == "wheels/requirements-lock.txt":
                        continue
                    data = src.extractfile(m).read()
                    if m.name == "meta/bundle_meta.json":
                        doc = json.loads(data)
                        doc.pop("wheels_sha256", None)
                        data = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8")
                    m.size = len(data)
                    dst.addfile(m, io.BytesIO(data))
    old_manifest = json.loads((bundle_dir / "site-bundle.json").read_text(encoding="utf-8"))
    raw_old_tar = old_tar.read_bytes()
    old_manifest["bundle_sha256"] = hashlib.sha256(raw_old_tar).hexdigest()
    old_manifest["bundle_size_bytes"] = len(raw_old_tar)
    (old_bundle_dir / "site-bundle.json").write_text(json.dumps(old_manifest), encoding="utf-8")

    f4_root = tmp_path / "f4_root"
    f4_smoke_1, f4_serve_1 = _free_ports(2)
    rc_f4_1, res_f4_1 = deploy_site.deploy_site(
        f4_root,
        source_dir=old_bundle_dir,
        python_bin=sys.executable,
        smoke_port=f4_smoke_1,
        serve_port=f4_serve_1,
        skip_restart=True,
        pinned_lock=req_clean,
    )
    assert rc_f4_1 == 1 and "requirements-lock.txt" in res_f4_1["error"]
    f4_state = json.loads((f4_root / "state.json").read_text(encoding="utf-8"))
    assert old_manifest["bundle_sha256"] in f4_state["failed_shas"]
    assert f"sha:{old_manifest['bundle_sha256']}" in f4_state["failure_records"]
    f4_smoke_2, f4_serve_2 = _free_ports(2)
    rc_f4_2, res_f4_2 = deploy_site.deploy_site(
        f4_root,
        source_dir=old_bundle_dir,
        python_bin=sys.executable,
        smoke_port=f4_smoke_2,
        serve_port=f4_serve_2,
        skip_restart=True,
        pinned_lock=req_clean,
    )
    assert rc_f4_2 == 1 and res_f4_2.get("skipped_failed") is True


def test_r4_host_pinned_lock_and_install_sh_server_lock(tmp_path: Path) -> None:
    site_src, rel_src, _ = _make_site_release_and_wheels(tmp_path / "r4_in", build_commit=COMMIT_A)
    wheels_good = tmp_path / "r4_wheels_good"
    _build_minimal_wheel(wheels_good, dist_name="a4b", version="0.1.0")
    dep_good = _build_minimal_wheel(wheels_good, dist_name="tiny-dep", version="1.2.3")
    dep_good_sha = hashlib.sha256(dep_good.read_bytes()).hexdigest()

    host_lock = tmp_path / "server-lock.txt"
    host_lock.write_text(f"tiny-dep==1.2.3 --hash=sha256:{dep_good_sha}\n", encoding="utf-8")

    # 1. Forged bundle with extra unpinned wheel (matching in-bundle lock + meta) is refused by host --pinned-lock
    wheels_extra = tmp_path / "r4_wheels_extra"
    _build_minimal_wheel(wheels_extra, dist_name="a4b", version="0.1.0")
    _build_minimal_wheel(wheels_extra, dist_name="tiny-dep", version="1.2.3")
    _build_minimal_wheel(wheels_extra, dist_name="unpinned-extra", version="6.6.6")
    bundle_extra = tmp_path / "r4_bundle_extra"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_extra, bundle_extra, build_commit=COMMIT_A)
    stg_extra = tmp_path / "stg_r4_extra"
    stg_extra.mkdir()
    deploy_site._unpack_bundle_safely(bundle_extra / "site-bundle.tar.gz", stg_extra)
    with pytest.raises(deploy_site.DeployError, match="not pinned in host"):
        deploy_site._verify_wheelhouse_lock(stg_extra, pinned_lock=host_lock)
    ext_smoke, ext_serve = _free_ports(2)
    rc_ext, res_ext = deploy_site.deploy_site(
        tmp_path / "root_ext",
        source_dir=bundle_extra,
        python_bin=sys.executable,
        smoke_port=ext_smoke,
        serve_port=ext_serve,
        skip_restart=True,
        pinned_lock=host_lock,
    )
    assert rc_ext == 1 and "not pinned in host" in res_ext["error"]

    # 2. Forged bundle with tampered third-party wheel SHA AND matching forged in-bundle lock + meta is refused
    wheels_tamper = tmp_path / "r4_wheels_tamper"
    _build_minimal_wheel(wheels_tamper, dist_name="a4b", version="0.1.0")
    _build_minimal_wheel(
        wheels_tamper,
        dist_name="tiny-dep",
        version="1.2.3",
        extra_files={"tiny_dep/pwned.py": b"PWNED = True\n"},
    )
    bundle_tamper = tmp_path / "r4_bundle_tamper"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_tamper, bundle_tamper, build_commit=COMMIT_A)
    stg_tamper = tmp_path / "stg_r4_tamper"
    stg_tamper.mkdir()
    deploy_site._unpack_bundle_safely(bundle_tamper / "site-bundle.tar.gz", stg_tamper)
    with pytest.raises(deploy_site.DeployError, match="SHA-256 mismatch against host"):
        deploy_site._verify_wheelhouse_lock(stg_tamper, pinned_lock=host_lock)

    # 3. Forged bundle with bumped third-party wheel version AND matching forged in-bundle lock + meta is refused
    wheels_ver = tmp_path / "r4_wheels_ver"
    _build_minimal_wheel(wheels_ver, dist_name="a4b", version="0.1.0")
    _build_minimal_wheel(wheels_ver, dist_name="tiny-dep", version="9.9.9")
    bundle_ver = tmp_path / "r4_bundle_ver"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_ver, bundle_ver, build_commit=COMMIT_A)
    stg_ver = tmp_path / "stg_r4_ver"
    stg_ver.mkdir()
    deploy_site._unpack_bundle_safely(bundle_ver / "site-bundle.tar.gz", stg_ver)
    with pytest.raises(deploy_site.DeployError, match="!= host pinned"):
        deploy_site._verify_wheelhouse_lock(stg_ver, pinned_lock=host_lock)

    # 4. Fail-closed on missing, symlink, directory, empty, bad-syntax, or a4b-pinning --pinned-lock (plus default missing)
    bundle_good = tmp_path / "r4_bundle_good"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_good, bundle_good, build_commit=COMMIT_A)
    stg_good = tmp_path / "stg_r4_good"
    stg_good.mkdir()
    deploy_site._unpack_bundle_safely(bundle_good / "site-bundle.tar.gz", stg_good)

    missing_lock = tmp_path / "does_not_exist.txt"
    with pytest.raises(deploy_site.DeployError, match="missing or unreadable"):
        deploy_site._verify_wheelhouse_lock(stg_good, pinned_lock=missing_lock)
    cli_smoke, cli_serve = _free_ports(2)
    assert (
        deploy_site.main(
            [
                "--root",
                str(tmp_path / "cli_missing_lock_root"),
                "--source-dir",
                str(bundle_good),
                "--python",
                sys.executable,
                "--smoke-port",
                str(cli_smoke),
                "--serve-port",
                str(cli_serve),
                "--skip-restart",
                "--pinned-lock",
                str(missing_lock),
            ]
        )
        == 1
    )
    # Default --pinned-lock (<script_dir>/server-lock.txt) is absent in repo checkout and must fail closed (not bypass)
    assert not deploy_site.DEFAULT_PINNED_LOCK.exists()
    with pytest.raises(deploy_site.DeployError, match="missing or unreadable"):
        deploy_site._verify_wheelhouse_lock(stg_good)

    sym_lock = tmp_path / "sym-lock.txt"
    sym_lock.symlink_to(host_lock)
    with pytest.raises(deploy_site.DeployError, match="symlink"):
        deploy_site._verify_wheelhouse_lock(stg_good, pinned_lock=sym_lock)

    dir_lock = tmp_path / "dir-lock"
    dir_lock.mkdir()
    with pytest.raises(deploy_site.DeployError, match="regular file"):
        deploy_site._verify_wheelhouse_lock(stg_good, pinned_lock=dir_lock)

    empty_lock = tmp_path / "empty-lock.txt"
    empty_lock.write_text("", encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="empty"):
        deploy_site._verify_wheelhouse_lock(stg_good, pinned_lock=empty_lock)

    bad_syntax_lock = tmp_path / "bad-syntax-lock.txt"
    bad_syntax_lock.write_text(f"tiny-dep==1.2.3 --hash=sha256:{dep_good_sha}\n# bad comment\n", encoding="utf-8")
    with pytest.raises(deploy_site.DeployError, match="forbidden"):
        deploy_site._verify_wheelhouse_lock(stg_good, pinned_lock=bad_syntax_lock)

    a4b_host_lock = tmp_path / "a4b-host-lock.txt"
    a4b_host_lock.write_text(
        f"a4b==0.1.0 --hash=sha256:{'0' * 64}\ntiny-dep==1.2.3 --hash=sha256:{dep_good_sha}\n",
        encoding="utf-8",
    )
    with pytest.raises(deploy_site.DeployError, match="must not pin a4b"):
        deploy_site._verify_wheelhouse_lock(stg_good, pinned_lock=a4b_host_lock)

    # 5. install.sh validates --server-lock-sha256 on --source-dir installs too
    inst_home = tmp_path / "inst_srv_lock_home"
    inst_home.mkdir()
    inst_py = _make_install_python_wrapper(inst_home)
    bad_sha_res = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "server" / "install.sh"),
            "--source-dir",
            str(REPO_ROOT),
            "--root",
            str(inst_home / "site"),
            "--server-dir",
            str(inst_home / "srv"),
            "--python",
            str(inst_py),
            "--server-lock-sha256",
            "0" * 64,
            "--skip-systemd",
        ],
        env={**os.environ, "HOME": str(inst_home)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert bad_sha_res.returncode != 0

    good_lock_sha = hashlib.sha256((REPO_ROOT / "requirements" / "server-lock.txt").read_bytes()).hexdigest()
    ok_sha_res = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "server" / "install.sh"),
            "--source-dir",
            str(REPO_ROOT),
            "--root",
            str(inst_home / "site"),
            "--server-dir",
            str(inst_home / "srv"),
            "--python",
            str(inst_py),
            "--server-lock-sha256",
            good_lock_sha,
            "--skip-systemd",
        ],
        env={**os.environ, "HOME": str(inst_home)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ok_sha_res.returncode == 0, ok_sha_res.stderr
    assert (inst_home / "srv" / "server-lock.txt").read_bytes() == (REPO_ROOT / "requirements" / "server-lock.txt").read_bytes()

    # 6. S1 docs accuracy: server/README.md clearly states 5-minute timer rolls out both site content and a4b server code
    readme_txt = (REPO_ROOT / "server" / "README.md").read_text(encoding="utf-8")
    assert "requirements/server-lock.txt" in readme_txt
    assert "--server-lock-sha256" in readme_txt
    assert "new `a4b` server code" in readme_txt


def test_deploy_site_fts_timeout_default_override_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deploy_site.DEFAULT_FTS_TIMEOUT == 600

    stg = tmp_path / "stg_fts_timeout"
    (stg / "map").mkdir(parents=True)
    db_path = stg / "map" / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        for tbl in ("meta", "papers", "nodes", "links", "claims"):
            conn.execute(f"CREATE TABLE {tbl} (id TEXT)")
        conn.commit()
    finally:
        conn.close()

    py_bin = Path(sys.executable)
    for bad in (0, -1, False, True):
        with pytest.raises(deploy_site.DeployError, match="--fts-timeout"):
            deploy_site.deploy_site(tmp_path / "root_bad", python_bin=str(py_bin), fts_timeout=bad, skip_restart=True)
        with pytest.raises(deploy_site.DeployError, match="--fts-timeout"):
            deploy_site._build_release_fts_index(stg, venv_python=py_bin, fts_timeout=bad)

    assert (
        deploy_site.main(
            [
                "--root",
                str(tmp_path / "root_cli"),
                "--python",
                str(py_bin),
                "--pinned-lock",
                str(REPO_ROOT / "requirements" / "server-lock.txt"),
                "--fts-timeout",
                "0",
            ]
        )
        == 1
    )
    assert "--fts-timeout" in capsys.readouterr().err

    seen_timeouts: list[int | None] = []

    def _timeout_run(*_args: Any, **kwargs: Any) -> Any:
        seen_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd=["python"], timeout=kwargs.get("timeout", 0))

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site.subprocess, "run", _timeout_run)
        with pytest.raises(deploy_site.SmokeCheckError, match="after 600s"):
            deploy_site._build_release_fts_index(stg, venv_python=py_bin)
        with pytest.raises(deploy_site.SmokeCheckError, match="after 42s"):
            deploy_site._build_release_fts_index(stg, venv_python=py_bin, fts_timeout=42)

    assert seen_timeouts == [600, 42]

    captured_fts: list[int] = []

    def _spy_build_fts(staging_dir: Path, *, venv_python: Path, fts_timeout: int = deploy_site.DEFAULT_FTS_TIMEOUT) -> None:
        del staging_dir, venv_python
        captured_fts.append(fts_timeout)

    s_f, r_f, w_f = _make_site_release_and_wheels(tmp_path / "fts_cli_src", build_commit=COMMIT_A)
    bundle_dir = tmp_path / "fts_cli_bundle"
    pack_site_bundle.pack_site_bundle(s_f, r_f, w_f, bundle_dir, build_commit=COMMIT_A)
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, **kw: py_bin)
        mp.setattr(deploy_site, "_build_release_fts_index", _spy_build_fts)
        mp.setattr(deploy_site, "_smoke_check_server", lambda *a, **kw: None)
        rc = deploy_site.main(
            [
                "--root",
                str(tmp_path / "fts_cli_root"),
                "--source-dir",
                str(bundle_dir),
                "--python",
                str(py_bin),
                "--pinned-lock",
                str(REPO_ROOT / "requirements" / "server-lock.txt"),
                "--fts-timeout",
                "420",
                "--skip-restart",
            ]
        )
    assert rc == 0, capsys.readouterr()
    assert captured_fts == [420]
