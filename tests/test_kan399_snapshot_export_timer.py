from __future__ import annotations

import configparser
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import textwrap

REPO_ROOT = Path(__file__).resolve().parent.parent
WRAPPER_SCRIPT = REPO_ROOT / "server" / "export_local_snapshot.py"
REAL_EXPORTER = REPO_ROOT / "scripts" / "export_public_snapshot.py"
SERVICE_UNIT = REPO_ROOT / "server" / "systemd" / "a4b-snapshot-export.service"
TIMER_UNIT = REPO_ROOT / "server" / "systemd" / "a4b-snapshot-export.timer"
PUBLISH_TIMER_UNIT = REPO_ROOT / "server" / "systemd" / "a4b-snapshot-publish.timer"

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40


def _make_sqlite(path: Path, build_commit: str = COMMIT_A, built_at: str = "2026-12-21T00:00:00Z") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE meta (build_commit TEXT, built_at TEXT)")
        conn.execute("INSERT INTO meta (build_commit, built_at) VALUES (?, ?)", (build_commit, built_at))
        conn.commit()
    finally:
        conn.close()
    return path


def _make_papers_root(path: Path, title: str = "Example Paper") -> Path:
    paper_dir = path / "p1"
    paper_dir.mkdir(parents=True, exist_ok=True)
    (paper_dir / "paper.yaml").write_text(f"title: {title}\n", encoding="utf-8")
    (paper_dir / "claims.yaml").write_text("claims: []\n", encoding="utf-8")
    return path


def _make_license(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# Data License\nCC BY 4.0\n", encoding="utf-8")
    return path


def _write_stub_exporter(path: Path) -> Path:
    code = textwrap.dedent(
        """\
        #!/usr/bin/env python3
        import argparse
        import json
        from pathlib import Path
        import sys

        parser = argparse.ArgumentParser()
        parser.add_argument("--sqlite", required=True)
        parser.add_argument("--license-file", required=True)
        parser.add_argument("--out-dir", required=True)
        parser.add_argument("--papers-root", default=None)
        parser.add_argument("--shard-size", type=int, default=None)
        parser.add_argument("--include-sqlite-gz", action="store_true")
        parser.add_argument("--build-commit", default=None)
        args = parser.parse_args()

        if Path(args.sqlite).read_bytes() == b"FAIL_EXPORTER":
            print("simulated exporter failure", file=sys.stderr)
            raise SystemExit(3)

        out = Path(args.out_dir)
        (out / "data").mkdir(parents=True, exist_ok=True)
        (out / "data" / "papers.parquet").write_bytes(b"PAR1")
        (out / "LICENSE-DATA.md").write_text("CC BY 4.0\\n", encoding="utf-8")
        (out / "README.md").write_text("# Snapshot\\n", encoding="utf-8")

        manifest = {
            "schema_version": 1,
            "build_commit": args.build_commit or "0" * 40,
            "args": {
                "papers_root": args.papers_root,
                "shard_size": args.shard_size,
                "include_sqlite_gz": args.include_sqlite_gz,
                "build_commit": args.build_commit,
            },
            "files": [],
        }
        (out / "snapshot_manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\\n", encoding="utf-8")
        (out / "SHA256SUMS").write_text("0" * 64 + "  README.md\\n", encoding="utf-8")

        fail_marker = out.parent.parent / "FAIL_NEXT"
        if fail_marker.exists():
            print("forced failure", file=sys.stderr)
            raise SystemExit(4)

        print(json.dumps({"schema_version": 1, "build_commit": manifest["build_commit"], "file_count": 3}, sort_keys=True))
        """
    )
    path.write_text(code, encoding="utf-8")
    path.chmod(0o755)
    return path


def _run_wrapper(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(WRAPPER_SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _make_full_sqlite(path: Path, build_commit: str = COMMIT_A) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE meta (build_commit TEXT, built_at TEXT)")
        conn.execute("INSERT INTO meta VALUES (?, ?)", (build_commit, "2026-12-21T00:00:00Z"))
        conn.execute(
            """
            CREATE TABLE papers (
                paper_id TEXT, title TEXT, journal TEXT, year INT, doi TEXT, pmid TEXT,
                pmcid TEXT, url TEXT, schema_version TEXT, access_status TEXT, license TEXT,
                retracted INT, contributor_handle TEXT, entry_rel TEXT, claim_count INT, added_at TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO papers VALUES ('p1','T','J',2026,'10.1/x','1','PMC1','https://e','1','open_access_reuse','CC BY',0,'h','papers/p1',1,'2026-12-21')"
        )
        conn.execute(
            """
            CREATE TABLE claims (
                claim_id TEXT, paper_id TEXT, claim_kind TEXT, claim_type TEXT, subject_id TEXT,
                predicate TEXT, predicate_label TEXT, predicate_family TEXT, direction TEXT,
                direction_label TEXT, object_id TEXT, significance TEXT, significance_label TEXT,
                link_key TEXT, taxon TEXT, disease_context TEXT, tissue_context TEXT,
                cell_type_context TEXT, context_json TEXT, dataset_ids_json TEXT,
                evidence_summary TEXT, verification_status TEXT, verification_status_label TEXT,
                locator_section TEXT, locator_figure_or_table TEXT, study_design TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO claims VALUES ('c1','p1','k','t','s','p','pl','pf','d','dl','o','sig','sigl','lk','tx','','','','{}','[]',NULL,'v','vl','S1','F1','sd')"
        )
        conn.execute(
            """
            CREATE TABLE nodes (
                node_id TEXT, registry_id TEXT, label TEXT, kind TEXT, kind_label TEXT,
                namespace TEXT, taxon TEXT, has_registry_id INT, claim_count INT,
                paper_count INT, registry_source TEXT, registry_type TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO nodes VALUES ('n1','r1','L','gene','Gene','ns','tx',1,1,1,'src','rt')"
        )
        conn.execute(
            """
            CREATE TABLE links (
                link_id TEXT, link_key TEXT, source_id TEXT, target_id TEXT, directed INT,
                predicate_family TEXT, predicate_family_label TEXT, status TEXT,
                direction_consensus TEXT, directions_agree INT, directions_json TEXT,
                independence_rule TEXT, claim_count INT, paper_count INT,
                supporting_papers TEXT, context_json TEXT
            )
            """
        )
        conn.execute(
            "INSERT INTO links VALUES ('l1','lk','n1','n2',1,'pf','pfl','ok','up',1,'{}','r',1,1,'p1','{}')"
        )
        conn.execute(
            """
            CREATE TABLE method_performance_claims (
                claim_id TEXT, paper_id TEXT, method_label TEXT, method_version TEXT,
                comparator_label TEXT, comparator_version TEXT, comparison_outcome TEXT,
                task_label TEXT, target_entity_id TEXT, target_entity_label TEXT,
                assay_ref TEXT, significance TEXT, evaluation_split TEXT, context_id TEXT,
                dataset_count INT, verification_status TEXT, verification_status_label TEXT
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE two_paper_edges (
                edge_key TEXT, edge_kind TEXT, source_id TEXT, target_id TEXT,
                source_label TEXT, target_label TEXT, directed INT,
                predicate_family TEXT, predicate_family_label TEXT, context_json TEXT,
                claim_count INT, paper_count INT, independent_paper_count INT,
                paper_ids_json TEXT, papers_json TEXT, directions_json TEXT,
                directions_agree INT, direction_status TEXT, direction_counts_json TEXT,
                independence_rule TEXT, shared_authors_json TEXT, recomputed_supported INT,
                recomputed_status TEXT, recomputed_support_json TEXT
            )
            """
        )
        conn.commit()
    finally:
        conn.close()
    return path


def test_initial_export_atomic_swap_and_noop(tmp_path: Path) -> None:
    sqlite_path = _make_sqlite(tmp_path / "inputs" / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(tmp_path / "inputs" / "LICENSE-DATA.md")
    papers_root = _make_papers_root(tmp_path / "inputs" / "papers")
    snapshot_root = tmp_path / "snapshot"
    stub = _write_stub_exporter(tmp_path / "stub_export.py")
    meta_path = tmp_path / "inputs" / "bundle_meta.json"
    meta_path.write_text(json.dumps({"build_commit": COMMIT_B}), encoding="utf-8")

    base_args = [
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--papers-root", str(papers_root),
        "--snapshot-root", str(snapshot_root),
        "--bundle-meta", str(meta_path),
        "--export-script", str(stub),
        "--include-sqlite-gz",
        "--shard-size", "250",
    ]

    first = _run_wrapper(base_args)
    assert first.returncode == 0, first.stderr
    first_data = json.loads(first.stdout)
    assert first_data["status"] == "exported"
    assert first_data["build_commit"] == COMMIT_B
    assert first_data["pruned"] == []

    current_link = snapshot_root / "current"
    assert current_link.is_symlink()
    assert os.readlink(current_link) == f"releases/{first_data['release']}"
    manifest = json.loads((current_link / "snapshot_manifest.json").read_text(encoding="utf-8"))
    assert manifest["build_commit"] == COMMIT_B
    assert manifest["args"]["include_sqlite_gz"] is True
    assert manifest["args"]["shard_size"] == 250

    state = json.loads((snapshot_root / "export_state.json").read_text(encoding="utf-8"))
    assert state["release_name"] == first_data["release"]
    assert state["build_commit"] == COMMIT_B
    assert (snapshot_root / ".snapshot.lock").is_file()

    second = _run_wrapper(base_args)
    assert second.returncode == 0, second.stderr
    second_data = json.loads(second.stdout)
    assert second_data["status"] == "noop"
    assert second_data["release"] == first_data["release"]
    assert os.readlink(current_link) == f"releases/{first_data['release']}"


def test_reexport_on_sqlite_papers_bundle_meta_and_force(tmp_path: Path) -> None:
    sqlite_path = _make_sqlite(tmp_path / "inputs" / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(tmp_path / "inputs" / "LICENSE-DATA.md")
    papers_root = _make_papers_root(tmp_path / "inputs" / "papers", "Paper V1")
    snapshot_root = tmp_path / "snapshot"
    stub = _write_stub_exporter(tmp_path / "stub_export.py")
    meta_path = tmp_path / "inputs" / "bundle_meta.json"
    meta_path.write_text(json.dumps({"build_commit": COMMIT_A}), encoding="utf-8")

    args = [
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--papers-root", str(papers_root),
        "--snapshot-root", str(snapshot_root),
        "--bundle-meta", str(meta_path),
        "--export-script", str(stub),
        "--keep", "2",
    ]

    r1 = json.loads(_run_wrapper(args).stdout)
    assert r1["status"] == "exported"

    # Changed papers tree triggers re-export.
    (papers_root / "p1" / "paper.yaml").write_text("title: Paper V2\n", encoding="utf-8")
    p2 = _run_wrapper(args)
    assert p2.returncode == 0, p2.stderr
    r2 = json.loads(p2.stdout)
    assert r2["status"] == "exported"
    assert r2["release"] != r1["release"]
    assert r2["pruned"] == []

    # Changed sqlite triggers re-export and prunes oldest (keeping 2).
    _make_sqlite(sqlite_path, COMMIT_A, built_at="2026-12-22T00:00:00Z")
    p3 = _run_wrapper(args)
    assert p3.returncode == 0, p3.stderr
    r3 = json.loads(p3.stdout)
    assert r3["status"] == "exported"
    assert r3["pruned"] == [r1["release"]]
    assert not (snapshot_root / "releases" / r1["release"]).exists()
    assert (snapshot_root / "releases" / r2["release"]).is_dir()
    assert (snapshot_root / "releases" / r3["release"]).is_dir()

    # Changed bundle_meta commit triggers re-export.
    meta_path.write_text(json.dumps({"build_commit": COMMIT_B}), encoding="utf-8")
    p4 = _run_wrapper(args)
    assert p4.returncode == 0, p4.stderr
    r4 = json.loads(p4.stdout)
    assert r4["status"] == "exported"
    assert r4["build_commit"] == COMMIT_B
    assert r4["pruned"] == [r2["release"]]

    # --force overrides no-op and prunes down to keep=1 while never deleting active.
    p5 = _run_wrapper([*args[: args.index("--keep")], "--keep", "1", "--force"])
    assert p5.returncode == 0, p5.stderr
    r5 = json.loads(p5.stdout)
    assert r5["status"] == "exported"
    assert (snapshot_root / "current").resolve() == (snapshot_root / "releases" / r5["release"]).resolve()
    remaining = sorted(e.name for e in os.scandir(snapshot_root / "releases") if not e.name.startswith("."))
    assert remaining == [r5["release"]]


def test_exporter_failure_cleans_staging_and_preserves_current(tmp_path: Path) -> None:
    sqlite_path = _make_sqlite(tmp_path / "inputs" / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(tmp_path / "inputs" / "LICENSE-DATA.md")
    papers_root = _make_papers_root(tmp_path / "inputs" / "papers")
    snapshot_root = tmp_path / "snapshot"
    stub = _write_stub_exporter(tmp_path / "stub_export.py")

    args = [
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--papers-root", str(papers_root),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(stub),
    ]

    ok = _run_wrapper(args)
    assert ok.returncode == 0, ok.stderr
    active_before = os.readlink(snapshot_root / "current")

    (snapshot_root / "FAIL_NEXT").write_text("1", encoding="utf-8")
    fail = _run_wrapper([*args, "--force"])
    assert fail.returncode != 0
    assert "exporter failed" in fail.stderr
    assert os.readlink(snapshot_root / "current") == active_before
    staging = [e.name for e in os.scandir(snapshot_root / "releases") if e.name.startswith(".staging_")]
    assert staging == []


def test_symlink_refusals_and_single_current_opt_in(tmp_path: Path) -> None:
    real_inputs = tmp_path / "site" / "releases" / "r1"
    sqlite_path = _make_sqlite(real_inputs / "map" / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(real_inputs / "LICENSE-DATA.md")
    meta_path = real_inputs / "meta" / "bundle_meta.json"
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.write_text(json.dumps({"build_commit": COMMIT_A}), encoding="utf-8")
    papers_root = _make_papers_root(tmp_path / "papers")
    snapshot_root = tmp_path / "snapshot"
    stub = _write_stub_exporter(tmp_path / "stub_export.py")

    site_current = tmp_path / "site" / "current"
    site_current.symlink_to("releases/r1")

    base_args = [
        "--sqlite", str(site_current / "map" / "a4b_map.sqlite"),
        "--license-file", str(site_current / "LICENSE-DATA.md"),
        "--bundle-meta", str(site_current / "meta" / "bundle_meta.json"),
        "--papers-root", str(papers_root),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(stub),
    ]

    # Refused without --resolve-input-symlinks.
    denied = _run_wrapper(base_args)
    assert denied.returncode != 0
    assert "symlink" in denied.stderr.lower()

    # Accepted with --resolve-input-symlinks through a single `current` directory symlink.
    allowed = _run_wrapper([*base_args, "--resolve-input-symlinks"])
    assert allowed.returncode == 0, allowed.stderr
    assert json.loads(allowed.stdout)["status"] == "exported"

    # Non-`current` directory symlink refused even with --resolve-input-symlinks.
    other_link = tmp_path / "site" / "latest"
    other_link.symlink_to("releases/r1")
    denied_other = _run_wrapper([
        "--sqlite", str(other_link / "map" / "a4b_map.sqlite"),
        "--license-file", str(license_path),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(stub),
        "--resolve-input-symlinks",
    ])
    assert denied_other.returncode != 0
    assert "non-current symlink" in denied_other.stderr

    # Symlinked input file always refused.
    sym_sqlite = tmp_path / "sym.sqlite"
    sym_sqlite.symlink_to(sqlite_path)
    denied_file = _run_wrapper([
        "--sqlite", str(sym_sqlite),
        "--license-file", str(license_path),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(stub),
        "--resolve-input-symlinks",
    ])
    assert denied_file.returncode != 0
    assert "symlink" in denied_file.stderr.lower()

    # Symlinked snapshot_root refused.
    real_root = tmp_path / "real_root"
    real_root.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_root)
    denied_root = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(sym_root),
        "--export-script", str(stub),
    ])
    assert denied_root.returncode != 0
    assert "symlink" in denied_root.stderr.lower()

    # Symlinked releases/ refused.
    bad_rel_root = tmp_path / "bad_rel_root"
    bad_rel_root.mkdir()
    other_rel = tmp_path / "other_rel"
    other_rel.mkdir()
    (bad_rel_root / "releases").symlink_to(other_rel)
    denied_rel = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(bad_rel_root),
        "--export-script", str(stub),
    ])
    assert denied_rel.returncode != 0
    assert "symlink" in denied_rel.stderr.lower()

    # Symlinked export_state.json refused.
    bad_state_root = tmp_path / "bad_state_root"
    bad_state_root.mkdir()
    target_state = tmp_path / "target_state.json"
    target_state.write_text("{}", encoding="utf-8")
    (bad_state_root / "export_state.json").symlink_to(target_state)
    denied_state = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(bad_state_root),
        "--export-script", str(stub),
    ])
    assert denied_state.returncode != 0
    assert "symlink" in denied_state.stderr.lower()

    # Symlinked .snapshot.lock refused.
    bad_lock_root = tmp_path / "bad_lock_root"
    bad_lock_root.mkdir()
    target_lock = tmp_path / "target.lock"
    target_lock.write_text("", encoding="utf-8")
    (bad_lock_root / ".snapshot.lock").symlink_to(target_lock)
    denied_lock = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(bad_lock_root),
        "--export-script", str(stub),
    ])
    assert denied_lock.returncode != 0
    assert "symlink" in denied_lock.stderr.lower()


def test_invalid_args_and_malformed_bundle_meta(tmp_path: Path) -> None:
    sqlite_path = _make_sqlite(tmp_path / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(tmp_path / "LICENSE-DATA.md")
    snapshot_root = tmp_path / "snapshot"
    stub = _write_stub_exporter(tmp_path / "stub_export.py")

    bad_keep = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(stub),
        "--keep", "0",
    ])
    assert bad_keep.returncode != 0
    assert "--keep" in bad_keep.stderr

    bad_shard = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(stub),
        "--shard-size", "0",
    ])
    assert bad_shard.returncode != 0
    assert "--shard-size" in bad_shard.stderr

    bad_meta = tmp_path / "bad_meta.json"
    bad_meta.write_text(json.dumps({"build_commit": "not-a-sha"}), encoding="utf-8")
    res_meta = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--snapshot-root", str(snapshot_root),
        "--bundle-meta", str(bad_meta),
        "--export-script", str(stub),
    ])
    assert res_meta.returncode != 0
    assert "40-char" in res_meta.stderr


def test_shared_flock_contention(tmp_path: Path) -> None:
    sqlite_path = _make_sqlite(tmp_path / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(tmp_path / "LICENSE-DATA.md")
    snapshot_root = tmp_path / "snapshot"
    snapshot_root.mkdir()
    lock_path = snapshot_root / ".snapshot.lock"
    stub = _write_stub_exporter(tmp_path / "stub_export.py")

    fd = os.open(lock_path, os.O_RDONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        res = _run_wrapper([
            "--sqlite", str(sqlite_path),
            "--license-file", str(license_path),
            "--snapshot-root", str(snapshot_root),
            "--export-script", str(stub),
        ])
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    assert res.returncode != 0
    assert "lock" in res.stderr.lower()


def test_real_exporter_integration(tmp_path: Path) -> None:
    sqlite_path = _make_full_sqlite(tmp_path / "inputs" / "a4b_map.sqlite", COMMIT_A)
    license_path = _make_license(tmp_path / "inputs" / "LICENSE-DATA.md")
    papers_root = _make_papers_root(tmp_path / "inputs" / "papers")
    snapshot_root = tmp_path / "snapshot"

    res = _run_wrapper([
        "--sqlite", str(sqlite_path),
        "--license-file", str(license_path),
        "--papers-root", str(papers_root),
        "--snapshot-root", str(snapshot_root),
        "--export-script", str(REAL_EXPORTER),
    ])
    assert res.returncode == 0, res.stderr
    data = json.loads(res.stdout)
    assert data["status"] == "exported"
    assert (snapshot_root / "current" / "data" / "papers.parquet").is_file()
    assert (snapshot_root / "current" / "archives" / "papers_0000.tar.gz").is_file()
    assert (snapshot_root / "current" / "snapshot_manifest.json").is_file()


def test_systemd_units() -> None:
    svc = configparser.ConfigParser(interpolation=None, strict=False)
    svc.optionxform = str
    svc.read(SERVICE_UNIT, encoding="utf-8")
    assert svc["Service"]["Type"] == "oneshot"
    assert svc["Service"]["UMask"] == "0077"
    assert svc["Service"]["NoNewPrivileges"] == "yes"
    assert svc["Service"]["PrivateTmp"] == "yes"
    assert svc["Service"]["ProtectHome"] == "read-only"
    assert svc["Service"]["ReadWritePaths"] == "-%h/a4b-snapshot -/var/lib/a4b-snapshot"
    assert svc["Service"]["MemoryMax"] == "12G"
    assert svc["Service"]["TimeoutStartSec"] == "1800"
    assert svc["Service"]["RestrictAddressFamilies"] == "AF_UNIX"
    assert "snapshot-export.env" in svc.get("Service", "EnvironmentFile", raw=True)
    exec_start = svc["Service"]["ExecStart"]
    assert "set -f" in exec_start
    assert "--snapshot-root" in exec_start

    timer = configparser.ConfigParser(interpolation=None)
    timer.optionxform = str
    timer.read(TIMER_UNIT, encoding="utf-8")
    assert timer["Timer"]["OnCalendar"] == "*-*-* 23:00:00"
    assert timer["Timer"]["RandomizedDelaySec"] == "10min"
    assert timer["Timer"]["Persistent"] == "true"
    assert timer["Timer"]["Unit"] == "a4b-snapshot-export.service"
    assert timer["Install"]["WantedBy"] == "timers.target"

    pub_timer = configparser.ConfigParser(interpolation=None)
    pub_timer.optionxform = str
    pub_timer.read(PUBLISH_TIMER_UNIT, encoding="utf-8")
    assert pub_timer["Timer"]["OnCalendar"] == "daily"
