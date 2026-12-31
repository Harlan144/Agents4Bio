"""KAN-395K Lane 4: tests for A/B dual serve slots in `server/incremental_update.py`."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))

import incremental_update as IU  # noqa: E402
from a4b._release import sha256_file  # noqa: E402
from a4b.incremental_serve_db import IncrementalServeDB  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME, MAP_SQLITE_SHA256_FILENAME  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.server import read_health_payload  # noqa: E402
from a4b.server.fts import FTS_DB_FILENAME, query_fts_search, validate_fts_db  # noqa: E402
from test_kan395i_incremental_update import (  # noqa: E402
    _claim,
    _commit_all,
    _git,
    _init_corpus_repo,
    _make_synth_registry,
    _write_paper,
)

pytestmark = pytest.mark.usefixtures("no_network")


@pytest.fixture(autouse=True)
def _synth_registry_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Registry, "load", staticmethod(lambda *_a, **_kw: _make_synth_registry()))


@pytest.fixture(autouse=True)
def _lane2_snapshot_contract_if_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Apply the Lane 2 hardlink snapshot contract only when absent in this standalone worktree."""
    sig = inspect.signature(IncrementalServeDB.snapshot_for_release)
    if "link_in_place" in sig.parameters and "compute_sha256" in sig.parameters:
        return

    def _hardlink_snapshot(
        self: IncrementalServeDB,
        dst_map_dir: Path | str,
        *,
        link_in_place: bool = False,
        compute_sha256: bool = True,
    ) -> dict[str, Any]:
        dst_dir = Path(dst_map_dir)
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst_map_db = dst_dir / MAP_SQLITE_FILENAME
        dst_fts_db = dst_dir / FTS_DB_FILENAME
        dst_sha_path = dst_dir / MAP_SQLITE_SHA256_FILENAME

        assert link_in_place is True
        if dst_map_db.exists():
            dst_map_db.unlink()
        if dst_fts_db.exists():
            dst_fts_db.unlink()
        os.link(self.map_db_path, dst_map_db)
        os.link(self.fts_db_path, dst_fts_db)

        sha_hex: str | None = None
        if compute_sha256:
            sha_hex = sha256_file(dst_map_db)
            dst_sha_path.write_text(f"{sha_hex}  {MAP_SQLITE_FILENAME}\n", encoding="utf-8")

        health = read_health_payload(dst_map_db)
        fts_info = validate_fts_db(dst_fts_db, expected_commit=health["build_commit"])
        return {
            "dst_map_dir": str(dst_dir),
            "map_db_path": str(dst_map_db),
            "sha256_path": str(dst_sha_path) if sha_hex is not None else None,
            "fts_db_path": str(dst_fts_db),
            "sha256": sha_hex,
            "size_bytes": dst_map_db.stat().st_size,
            "health": health,
            "fts": fts_info,
        }

    monkeypatch.setattr(IncrementalServeDB, "snapshot_for_release", _hardlink_snapshot)


def _ino(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


def _sha256_bytes(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _read_state(deploy_root: Path) -> dict[str, Any]:
    return json.loads((deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.STATE_FILENAME).read_text(encoding="utf-8"))


def _assert_commit_matches(got: str, expected_full: str) -> None:
    assert len(got) >= 7 and expected_full.startswith(got), f"{got!r} does not match {expected_full!r}"


def _read_build_commit(sqlite_path: Path) -> str:
    conn = sqlite3.connect(f"{sqlite_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        return str(conn.execute("SELECT build_commit FROM meta").fetchone()[0])
    finally:
        conn.close()


def test_dual_slot_alternating_commits_inodes_and_rollback(tmp_path: Path) -> None:
    repo, c1 = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    slots_root = deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.SERVE_SLOTS_DIRNAME
    slot_a = slots_root / IU.SERVE_SLOT_A
    slot_b = slots_root / IU.SERVE_SLOT_B

    # Commit 1 -> slot_a (bootstrap_streaming).
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    assert res1["active_slot"] == IU.SERVE_SLOT_A
    assert _read_state(deploy_root)["active_slot"] == IU.SERVE_SLOT_A
    rel1 = Path(res1["release_dir"])
    assert not (rel1 / "map" / IU.SERVE_MAP_SHA256_FILENAME).exists()
    assert _ino(rel1 / "map" / IU.SERVE_MAP_DB_FILENAME) == _ino(slot_a / IU.SERVE_MAP_DB_FILENAME)
    assert _ino(rel1 / "map" / IU.SERVE_FTS_DB_FILENAME) == _ino(slot_a / IU.SERVE_FTS_DB_FILENAME)
    ino_a = _ino(slot_a / IU.SERVE_MAP_DB_FILENAME)
    fts_ino_a = _ino(slot_a / IU.SERVE_FTS_DB_FILENAME)
    rel1_digest = _sha256_bytes(rel1 / "map" / IU.SERVE_MAP_DB_FILENAME)

    # Commit 2 -> slot_b (seeded from slot_a + delta C1..C2).
    _write_paper(
        repo,
        "PMC1000007",
        2026,
        [_claim("PMC1000007.c01", "ENSG00000157764", "BRAF", "MONDO:0005015", "diabetes mellitus")],
    )
    c2 = _commit_all(repo, "add PMC1000007 (BRAF)")

    rc, res2 = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 0
    assert res2["active_slot"] == IU.SERVE_SLOT_B
    assert res2["stores"]["serve"]["mode"] == "seed_plus_delta"
    assert _read_state(deploy_root)["active_slot"] == IU.SERVE_SLOT_B
    rel2 = Path(res2["release_dir"])
    assert not (rel2 / "map" / IU.SERVE_MAP_SHA256_FILENAME).exists()

    ino_b = _ino(slot_b / IU.SERVE_MAP_DB_FILENAME)
    fts_ino_b = _ino(slot_b / IU.SERVE_FTS_DB_FILENAME)
    assert ino_b != ino_a
    assert fts_ino_b != fts_ino_a
    assert _ino(rel2 / "map" / IU.SERVE_MAP_DB_FILENAME) == ino_b
    assert _ino(rel2 / "map" / IU.SERVE_FTS_DB_FILENAME) == fts_ino_b
    assert _ino(rel1 / "map" / IU.SERVE_MAP_DB_FILENAME) == ino_a
    assert _sha256_bytes(rel1 / "map" / IU.SERVE_MAP_DB_FILENAME) == rel1_digest
    _assert_commit_matches(_read_build_commit(rel1 / "map" / IU.SERVE_MAP_DB_FILENAME), c1)
    _assert_commit_matches(_read_build_commit(rel2 / "map" / IU.SERVE_MAP_DB_FILENAME), c2)
    rel2_digest = _sha256_bytes(rel2 / "map" / IU.SERVE_MAP_DB_FILENAME)

    # Commit 3 -> slot_a (incremental delta C1..C3 on slot_a, leaving rel2/slot_b untouched).
    _write_paper(
        repo,
        "PMC1000008",
        2026,
        [_claim("PMC1000008.c01", "ENSG00000171862", "PTEN", "MONDO:0004975", "Alzheimer disease")],
    )
    shutil.rmtree(repo / "papers" / "PMC1000" / "PMC1000006")
    c3 = _commit_all(repo, "add PMC1000008 and delete PMC1000006")

    rc, res3 = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 0
    assert res3["active_slot"] == IU.SERVE_SLOT_A
    assert res3["stores"]["serve"]["mode"] == "incremental"
    assert _read_state(deploy_root)["active_slot"] == IU.SERVE_SLOT_A
    rel3 = Path(res3["release_dir"])
    assert _ino(rel3 / "map" / IU.SERVE_MAP_DB_FILENAME) == ino_a
    _assert_commit_matches(_read_build_commit(rel3 / "map" / IU.SERVE_MAP_DB_FILENAME), c3)

    # Previous live release (rel2) and slot_b remain completely untouched.
    assert _ino(rel2 / "map" / IU.SERVE_MAP_DB_FILENAME) == ino_b
    assert _sha256_bytes(rel2 / "map" / IU.SERVE_MAP_DB_FILENAME) == rel2_digest
    _assert_commit_matches(_read_build_commit(rel2 / "map" / IU.SERVE_MAP_DB_FILENAME), c2)

    # Both C1->C2 (BRAF) and C2->C3 (PTEN, deleted PMC1000006) are reflected in slot_a.
    conn = sqlite3.connect(f"{(rel3 / 'map' / IU.SERVE_MAP_DB_FILENAME).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        pids = {str(r[0]) for r in conn.execute("SELECT paper_id FROM papers").fetchall()}
        assert {"PMC1000007", "PMC1000008"}.issubset(pids)
        assert "PMC1000006" not in pids
    finally:
        conn.close()
    assert query_fts_search(rel3 / "map" / IU.SERVE_FTS_DB_FILENAME, q="BRAF", kind="node", page=1)["total"] == 1

    # Commit 4 fails during restart -> rollback keeps active_slot=slot_a and rel3 inode intact.
    rel3_digest = _sha256_bytes(rel3 / "map" / IU.SERVE_MAP_DB_FILENAME)
    _write_paper(
        repo,
        "PMC1000009",
        2026,
        [_claim("PMC1000009.c01", "ENSG00000133703", "KRAS", "MONDO:0005015", "diabetes mellitus")],
    )
    _commit_all(repo, "add PMC1000009 (will fail restart)")

    with pytest.raises(IU.IncrementalUpdateError, match="activation failed"):
        IU.run_incremental_update(
            repo,
            deploy_root,
            no_restart=False,
            restart_cmd=[sys.executable, "-c", "raise SystemExit(1)"],
        )

    state_after_rb = _read_state(deploy_root)
    assert state_after_rb["active_slot"] == IU.SERVE_SLOT_A
    assert state_after_rb["last_applied_commit"] == c3
    assert (deploy_root / "current").resolve() == rel3.resolve()
    assert _ino(rel3 / "map" / IU.SERVE_MAP_DB_FILENAME) == ino_a
    assert _sha256_bytes(rel3 / "map" / IU.SERVE_MAP_DB_FILENAME) == rel3_digest
    _assert_commit_matches(_read_build_commit(rel3 / "map" / IU.SERVE_MAP_DB_FILENAME), c3)


@pytest.mark.parametrize("db_filename", [IU.SERVE_MAP_DB_FILENAME, IU.SERVE_FTS_DB_FILENAME])
def test_safety_guard_refuses_matching_live_inode(tmp_path: Path, db_filename: str) -> None:
    repo, _ = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    rel1 = Path(res1["release_dir"])

    # Force inactive slot (slot_b) to hardlink to the live release's DB inode.
    slot_b = deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.SERVE_SLOTS_DIRNAME / IU.SERVE_SLOT_B
    slot_b.mkdir(parents=True, exist_ok=True)
    colliding = slot_b / db_filename
    live_file = rel1 / "map" / db_filename
    os.link(live_file, colliding)
    live_digest = _sha256_bytes(live_file)

    _write_paper(
        repo,
        "PMC1000007",
        2026,
        [_claim("PMC1000007.c01", "ENSG00000157764", "BRAF", "MONDO:0005015", "diabetes mellitus")],
    )
    _commit_all(repo, "add paper that must fail safety guard")

    with pytest.raises(IU.IncrementalUpdateError, match=f"refusing to mutate {IU.SERVE_SLOT_B}/{db_filename}"):
        IU.run_incremental_update(repo, deploy_root, no_restart=True)

    assert _sha256_bytes(live_file) == live_digest
    assert (deploy_root / "current").resolve() == rel1.resolve()
    assert _read_state(deploy_root)["active_slot"] == IU.SERVE_SLOT_A


def test_compute_serve_sha256_flag_and_validation(tmp_path: Path) -> None:
    repo, sha = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"

    parser = IU._build_parser()
    assert parser.parse_args(["--repo-root", str(repo), "--deploy-root", str(deploy_root)]).compute_serve_sha256 is False
    assert (
        parser.parse_args(["--repo-root", str(repo), "--deploy-root", str(deploy_root), "--compute-serve-sha256"]).compute_serve_sha256
        is True
    )

    rc, res = IU.run_incremental_update(
        repo,
        deploy_root,
        bootstrap=True,
        no_restart=True,
        compute_serve_sha256=True,
    )
    assert rc == 0
    rel = Path(res["release_dir"])
    sha_path = rel / "map" / IU.SERVE_MAP_SHA256_FILENAME
    assert sha_path.is_file() and not sha_path.is_symlink()
    expected = _sha256_bytes(rel / "map" / IU.SERVE_MAP_DB_FILENAME)
    assert sha_path.read_text(encoding="utf-8").strip().startswith(expected)
    assert res["sha256"][f"map/{IU.SERVE_MAP_DB_FILENAME}"] == expected

    # Missing sidecar fails when compute_serve_sha256=True, passes when False.
    bad_stage = tmp_path / "stage_missing_sha"
    shutil.copytree(rel, bad_stage)
    (bad_stage / "map" / IU.SERVE_MAP_SHA256_FILENAME).unlink()
    with pytest.raises(IU.IncrementalUpdateError, match="missing or empty"):
        IU._validate_stage_release(sqlite3, bad_stage, sha, 1, compute_serve_sha256=True)
    ok_info = IU._validate_stage_release(sqlite3, bad_stage, sha, 1, compute_serve_sha256=False)
    assert f"map/{IU.SERVE_MAP_DB_FILENAME}" not in ok_info["sha256"]

    # Present but corrupted sidecar still fails even when compute_serve_sha256=False.
    (bad_stage / "map" / IU.SERVE_MAP_SHA256_FILENAME).write_text(f"{'0' * 64}  a4b_map.sqlite\n", encoding="utf-8")
    with pytest.raises(IU.IncrementalUpdateError, match="sha256 mismatch"):
        IU._validate_stage_release(sqlite3, bad_stage, sha, 1, compute_serve_sha256=False)


def test_non_ancestor_slot_commit_fails_loudly(tmp_path: Path) -> None:
    repo, c1 = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    rel1 = Path(res1["release_dir"])

    # Advance slot_b on c2.
    _write_paper(
        repo,
        "PMC1000007",
        2026,
        [_claim("PMC1000007.c01", "ENSG00000157764", "BRAF", "MONDO:0005015", "diabetes mellitus")],
    )
    c2 = _commit_all(repo, "c2")
    rc, res2 = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 0
    rel2 = Path(res2["release_dir"])

    # Rewrite slot_a's _incremental_meta.last_commit to an unrelated commit hash (not an ancestor of HEAD).
    _git(repo, "checkout", "--orphan", "unrelated")
    _write_paper(
        repo,
        "PMC1000008",
        2026,
        [_claim("PMC1000008.c01", "ENSG00000171862", "PTEN", "MONDO:0004975", "Alzheimer disease")],
    )
    orphan_sha = _commit_all(repo, "orphan commit")
    _git(repo, "checkout", "main")

    _write_paper(
        repo,
        "PMC1000009",
        2026,
        [_claim("PMC1000009.c01", "ENSG00000133703", "KRAS", "MONDO:0005015", "diabetes mellitus")],
    )
    _commit_all(repo, "c3")

    slot_a_db = deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.SERVE_SLOTS_DIRNAME / IU.SERVE_SLOT_A / IU.SERVE_MAP_DB_FILENAME
    conn = sqlite3.connect(slot_a_db)
    conn.execute("UPDATE _incremental_meta SET value = ? WHERE key = 'seed_commit'", (orphan_sha,))
    conn.execute(
        "INSERT INTO _incremental_meta(key, value) VALUES ('last_commit', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (orphan_sha,),
    )
    conn.commit()
    conn.close()

    with pytest.raises(IU.IncrementalUpdateError, match="not an ancestor"):
        IU.run_incremental_update(repo, deploy_root, no_restart=True)

    # active_slot and live release stay untouched.
    assert _read_state(deploy_root)["active_slot"] == IU.SERVE_SLOT_B
    assert _read_state(deploy_root)["last_applied_commit"] == c2
    assert (deploy_root / "current").resolve() == rel2.resolve()
    _assert_commit_matches(_read_build_commit(rel1 / "map" / IU.SERVE_MAP_DB_FILENAME), c1)


def test_method_performance_claims_skipped_in_map_store_and_indexed_in_serve_db(tmp_path: Path) -> None:
    import yaml

    def _mp_claim(cid: str) -> dict[str, Any]:
        return {
            "claim_id": cid,
            "claim_kind": "method_performance",
            "method": {"kind": "method", "label": "Synthetic benchmark method"},
            "task": {"label": "Synthetic classification task"},
            "comparator": {"kind": "method", "label": "Synthetic baseline method"},
            "comparison_outcome": "outperforms",
            "metrics": [
                {
                    "name": "accuracy",
                    "higher_is_better": True,
                    "method_value": 0.92,
                    "comparator_value": 0.81,
                    "unit": "fraction",
                }
            ],
            "significance": "asserted_without_test",
            "evaluation_split": "authors_own_data",
            "is_authors_own_method": True,
            "context_id": "ctx1",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {
                "section": "Results",
                "figure_or_table": "Table 1",
                "quote": "Synthetic benchmark method outperformed the baseline.",
            },
        }

    repo, _ = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    mixed_dir = _write_paper(
        repo,
        "PMC1000010",
        2026,
        [
            _claim("PMC1000010.c01", "ENSG00000012048", "BRCA1", "MONDO:0004975", "Alzheimer disease"),
            _mp_claim("PMC1000010.c02"),
        ],
    )
    mp_only_dir = _write_paper(
        repo,
        "PMC1000011",
        2026,
        [_mp_claim("PMC1000011.c01")],
    )
    _commit_all(repo, "add mixed and method_performance-only papers")

    parsed_mixed, real_mixed, _ = IU._parse_paper_folder(mixed_dir, "PMC1000010", yaml.safe_load)
    assert real_mixed == {"PMC1000010.c01", "PMC1000010.c02"}
    assert [c["claim_id"] for c in parsed_mixed["claims"]] == ["PMC1000010.c01"]

    parsed_only, real_only, _ = IU._parse_paper_folder(mp_only_dir, "PMC1000011", yaml.safe_load)
    assert real_only == {"PMC1000011.c01"}
    assert parsed_only["claims"] == []

    rc, res = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    assert res["status"] == "deployed"
    rel = Path(res["release_dir"])
    conn = sqlite3.connect(f"{(rel / 'map' / IU.SERVE_MAP_DB_FILENAME).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        mp_ids = {
            str(r[0])
            for r in conn.execute("SELECT claim_id FROM method_performance_claims").fetchall()
        }
    finally:
        conn.close()
    assert {"PMC1000010.c02", "PMC1000011.c01"}.issubset(mp_ids)


def test_duplicate_local_claim_ids_qualified_across_papers_and_reviews(tmp_path: Path) -> None:
    import yaml

    repo, _ = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    p1 = _write_paper(
        repo,
        "PMC1000020",
        2026,
        [_claim("C10", "ENSG00000012048", "BRCA1", "MONDO:0004975", "Alzheimer disease")],
    )
    p2 = _write_paper(
        repo,
        "PMC1000021",
        2026,
        [_claim("C10", "ENSG00000146648", "EGFR", "MONDO:0004975", "Alzheimer disease")],
    )
    rev_dir = p1 / "reviews"
    rev_dir.mkdir(parents=True, exist_ok=True)
    (rev_dir / "alice.yaml").write_text(
        yaml.safe_dump(
            {
                "paper_id": "PMC1000020",
                "provenance": {"reviewer": "alice", "reviewer_id": 101},
                "verdicts": [{"claim_id": "C10", "verdict": "agrees"}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    _commit_all(repo, "add two papers with local C10 and review")

    doc1, real1, _ = IU._parse_paper_folder(p1, "PMC1000020", yaml.safe_load)
    doc2, real2, _ = IU._parse_paper_folder(p2, "PMC1000021", yaml.safe_load)
    assert [c["claim_id"] for c in doc1["claims"]] == ["PMC1000020.C10"]
    assert [c["claim_id"] for c in doc2["claims"]] == ["PMC1000021.C10"]
    assert real1 == {"C10", "PMC1000020.C10"}
    assert real2 == {"C10", "PMC1000021.C10"}

    info = IU._find_paper_claims_info(repo, "PMC1000020", yaml.safe_load)
    assert info is not None
    assert info[0] == {"C10", "PMC1000020.C10"}

    rc, res = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    assert res["status"] == "deployed"
    rel = Path(res["release_dir"])
    conn = sqlite3.connect(f"{(rel / IU.MAP_DB_FILENAME).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        cids = {str(r[0]) for r in conn.execute("SELECT claim_id FROM claims WHERE claim_id LIKE '%C10'").fetchall()}
    finally:
        conn.close()
    assert cids == {"PMC1000020.C10", "PMC1000021.C10"}


