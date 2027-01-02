"""KAN-395I: tests for incremental local release orchestrator (`server/incremental_update.py`)."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any
from unittest import mock

import pytest
import yaml

_ORIG_SOCKET_CONNECT = socket.socket.connect
_ORIG_CREATE_CONNECTION = socket.create_connection

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))

import incremental_update as IU  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.incremental_map_store import IncrementalMapStore  # noqa: E402
from a4b.incremental_reviews_store import IncrementalReviewsStore  # noqa: E402
from a4b.incremental_serve_db import IncrementalServeDB  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.server.fts import query_fts_search  # noqa: E402
from a4b.tiled_map_layout import TiledMapLayoutStore  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

_SYNTH_GENES = (
    ("ENSG00000141510", "TP53"),
    ("ENSG00000012048", "BRCA1"),
    ("ENSG00000146648", "EGFR"),
    ("ENSG00000136997", "MYC"),
    ("ENSG00000171862", "PTEN"),
    ("ENSG00000133703", "KRAS"),
    ("ENSG00000198712", "MT-CO2"),
    ("ENSG00000157764", "BRAF"),
)
_SYNTH_DISEASES = (
    ("MONDO:0004975", "Alzheimer disease"),
    ("MONDO:0005015", "diabetes mellitus"),
)


def _make_synth_registry() -> Registry:
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE terms(seq INTEGER PRIMARY KEY, id TEXT UNIQUE, type TEXT, taxon TEXT, record TEXT);
        CREATE TABLE keys(key TEXT, seq INTEGER, rank INTEGER);
        CREATE TABLE taxa(id TEXT PRIMARY KEY, record TEXT);
        CREATE TABLE taxon_keys(key TEXT, id TEXT, rank INTEGER, tier INTEGER);
        CREATE TABLE term_equivalences(term_id TEXT, target_id TEXT, link_kind TEXT,
                                       PRIMARY KEY(term_id, target_id, link_kind));
        CREATE TABLE non_open_layers(id TEXT PRIMARY KEY, licence_layer TEXT);
        CREATE TABLE term_parents(child_id TEXT, parent_id TEXT, relation TEXT);
        CREATE TABLE set_members(set_id TEXT, gene_id TEXT, member_role TEXT, stoichiometry TEXT,
                                 source TEXT, release TEXT, licence TEXT, licence_layer TEXT);
        """
    )
    human_rec = json.dumps({"id": "NCBITaxon:9606", "name": "Homo sapiens", "synonyms": ["human"]})
    conn.execute("INSERT INTO taxa(id, record) VALUES (?, ?)", ("NCBITaxon:9606", human_rec))
    conn.execute("INSERT INTO taxon_keys(key, id, rank, tier) VALUES (?, ?, 0, 0)", ("homo sapiens", "NCBITaxon:9606"))
    conn.execute("INSERT INTO meta(k, v) VALUES ('snapshot_sha256', '0' )", ())
    conn.execute("INSERT INTO meta(k, v) VALUES ('gene_taxa', ?)", (json.dumps(["NCBITaxon:9606"]),))

    seed_terms: list[dict[str, Any]] = []
    for gid, sym in _SYNTH_GENES:
        seed_terms.append({"id": gid, "type": "gene", "taxon": "NCBITaxon:9606", "name": sym, "synonyms": []})
    for did, name in _SYNTH_DISEASES:
        seed_terms.append({"id": did, "type": "disease", "name": name, "synonyms": []})

    data = {
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "terms": seed_terms,
        "relations": [],
        "sex_marker_defaults": {},
    }
    return Registry(data, conn, "0" * 64)


@pytest.fixture(autouse=True)
def _synth_registry_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_load(*_args: Any, **_kwargs: Any) -> Registry:
        return _make_synth_registry()

    monkeypatch.setattr(Registry, "load", staticmethod(_fake_load))


def _git(repo: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_AUTHOR_NAME": "Synth Tester",
        "GIT_AUTHOR_EMAIL": "synth-tester-local",
        "GIT_COMMITTER_NAME": "Synth Tester",
        "GIT_COMMITTER_EMAIL": "synth-tester-local",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def _write_shell_assets(repo: Path) -> None:
    assets_dir = repo / "web" / "assets"
    shutil.copytree(REPO_ROOT / "web" / "assets", assets_dir)
    docs_dir = repo / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "JOIN.md").write_text("# Join\nSynthetic join instructions.\n", encoding="utf-8")
    # The shell build renders the designed web templates, so the data repo carries the web code and its inputs.
    for py in (REPO_ROOT / "web").glob("*.py"):
        shutil.copy2(py, repo / "web" / py.name)
    shutil.copytree(REPO_ROOT / "web" / "templates", repo / "web" / "templates")
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    shutil.copytree(REPO_ROOT / "concepts", repo / "concepts")
    shutil.copytree(REPO_ROOT / "docs" / "playbooks", docs_dir / "playbooks")
    for doc in ("DATASETS.md", "FORMAT_0_4_QUICKREF.md"):
        shutil.copy2(REPO_ROOT / "docs" / doc, docs_dir / doc)
    (repo / "registry").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "registry" / "registry_v1_sources.yaml", repo / "registry" / "registry_v1_sources.yaml")
    (repo / "src" / "a4b").mkdir(parents=True, exist_ok=True)
    shutil.copy2(REPO_ROOT / "src" / "a4b" / "site_export.schema.json", repo / "src" / "a4b" / "site_export.schema.json")
    (repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")


def _write_paper(
    repo: Path,
    paper_id: str,
    year: int,
    claims: list[dict[str, Any]],
    *,
    bucket: str = "PMC1000",
    contexts: list[dict[str, Any]] | None = None,
) -> Path:
    pdir = repo / "papers" / bucket / paper_id
    pdir.mkdir(parents=True, exist_ok=True)
    paper_doc = {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"Synthetic study for {paper_id}",
        "year": year,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": "synth_contrib",
            "agent": "synth-agent",
            "model": "synth-model",
        },
    }
    ctx_list = (
        [
            {
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
                **c,
            }
            for c in contexts
        ]
        if contexts is not None
        else [
            {
                "context_id": "ctx1",
                "taxon": "NCBITaxon:9606",
                "anatomy": [],
                "cell_type": [],
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ]
    )
    exp_doc = {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "models": [],
        "contexts": ctx_list,
        "experiments": [
            {
                "experiment_id": "exp1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:SYNTH_ASSAY",
                "design": "cross_sectional",
                "context_id": ctx_list[0]["context_id"],
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    claims_doc = {
        "schema_version": "0.4",
        "paper_id": paper_id,
        "claims": claims,
        "citations": [],
    }
    (pdir / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (pdir / "claims.yaml").write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")
    (pdir / "experiments.yaml").write_text(yaml.safe_dump(exp_doc, sort_keys=False), encoding="utf-8")
    return pdir


def _claim(
    cid: str,
    subj_id: str,
    subj_label: str,
    obj_id: str,
    obj_label: str,
    *,
    subj_kind: str = "gene",
    obj_kind: str = "disease",
    predicate: str = "differs_between",
    direction: str = "increase",
    significance: str = "significant",
    context_id: str | None = "ctx1",
    quote: str = "Synthetic evidence text that must be stripped.",
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "claim_id": cid,
        "subject": {"kind": subj_kind, "id": subj_id, "label": subj_label},
        "object": {"kind": obj_kind, "id": obj_id, "label": obj_label},
        "predicate": predicate,
        "direction": direction,
        "comparison": {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}},
        "significance": significance,
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {"section": "Results", "quote": quote},
    }
    if context_id is not None:
        doc["context_id"] = context_id
    return doc


def _write_review(
    repo: Path,
    paper_id: str,
    reviewer: str,
    reviewer_id: int,
    verdicts: list[dict[str, Any]],
    *,
    bucket: str = "PMC1000",
) -> Path:
    pdir = repo / "papers" / bucket / paper_id
    claims_raw = (pdir / "claims.yaml").read_bytes()
    rdir = pdir / "reviews"
    rdir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": "review-0.1",
        "paper_id": paper_id,
        "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(claims_raw),
        "provenance": {
            "reviewer": reviewer,
            "reviewer_id": reviewer_id,
            "model": "test-model",
            "reviewed_at": "2026-12-20",
        },
        "verdicts": verdicts,
    }
    rpath = rdir / f"{reviewer.lower()}.yaml"
    rpath.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return rpath


def _write_verif(
    repo: Path,
    paper_id: str,
    statuses: dict[str, str],
    *,
    bucket: str = "PMC1000",
) -> Path:
    claims_raw = (repo / "papers" / bucket / paper_id / "claims.yaml").read_bytes()
    vdir = repo / "trusted_verifications"
    vdir.mkdir(parents=True, exist_ok=True)
    doc = {
        "schema_version": "claim-verification-0.1",
        "paper_id": paper_id,
        "claims_content_sha256": claims_content_sha256(claims_raw),
        "claims": {cid: {"status": st, "grounded_quote": st == "machine_verified"} for cid, st in statuses.items()},
    }
    vpath = vdir / f"{paper_id}.claims.json"
    vpath.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return vpath


def _commit_all(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _init_corpus_repo(tmp_path: Path, name: str = "repo") -> tuple[Path, str]:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "--initial-branch=main")
    _write_shell_assets(repo)
    genes = [
        ("ENSG00000141510", "TP53"),
        ("ENSG00000012048", "BRCA1"),
        ("ENSG00000146648", "EGFR"),
        ("ENSG00000136997", "MYC"),
        ("ENSG00000171862", "PTEN"),
        ("ENSG00000133703", "KRAS"),
    ]
    for i in range(1, 7):
        pid = f"PMC100000{i}"
        g1_id, g1_lbl = genes[(i - 1) % len(genes)]
        g2_id, g2_lbl = genes[i % len(genes)]
        _write_paper(
            repo,
            pid,
            2020 + i,
            [
                _claim(f"{pid}.c01", g1_id, g1_lbl, "MONDO:0004975", "Alzheimer disease", context_id="ctx1"),
                _claim(f"{pid}.c02", g1_id, g1_lbl, g2_id, g2_lbl, obj_kind="gene", predicate="increases"),
            ],
            contexts=[{"context_id": "ctx1", "taxon": "NCBITaxon:9606"}],
        )
    _write_review(
        repo,
        "PMC1000001",
        "alice-rev",
        101,
        [{"claim_id": "PMC1000001.c01", "verdict": "agrees", "quote": "q", "where": "Results"}],
    )
    _write_verif(repo, "PMC1000001", {"PMC1000001.c01": "machine_verified", "PMC1000001.c02": "unverified"})
    _write_verif(repo, "PMC1000002", {"PMC1000002.c01": "machine_verified"})
    sha = _commit_all(repo, "initial synthetic corpus")
    return repo, sha


def _layout_logical_state(db_path: Path) -> tuple[dict[str, tuple[Any, ...]], dict[str, tuple[Any, ...]], int]:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        nodes = {
            str(r[0]): (str(r[1]), r[2], r[3])
            for r in conn.execute("SELECT node_id, kind, label, meta_json FROM nodes ORDER BY node_id").fetchall()
        }
        edges = {
            str(r[0]): (str(r[1]), str(r[2]), str(r[3]), float(r[4]), r[5])
            for r in conn.execute(
                "SELECT edge_id, source_id, target_id, kind, weight, meta_json FROM edges ORDER BY edge_id"
            ).fetchall()
        }
        pending = int(conn.execute("SELECT COUNT(*) FROM pending_tiles").fetchone()[0])
        return nodes, edges, pending
    finally:
        conn.close()


def _layout_coords(db_path: Path) -> dict[str, tuple[float, float]]:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        return {
            str(r[0]): (float(r[1]), float(r[2]))
            for r in conn.execute("SELECT node_id, x, y FROM nodes").fetchall()
        }
    finally:
        conn.close()


def test_bootstrap_delta_parity_and_timing(tmp_path: Path) -> None:
    repo, base_sha = _init_corpus_repo(tmp_path)
    deploy_inc = tmp_path / "deploy_inc"
    deploy_fresh = tmp_path / "deploy_fresh"

    t0 = time.perf_counter()
    rc, res_boot = IU.run_incremental_update(repo, deploy_inc, bootstrap=True, no_restart=True)
    boot_elapsed = time.perf_counter() - t0
    assert rc == 0
    assert res_boot["status"] == "deployed"
    assert res_boot["mode"] == "bootstrap"
    assert res_boot["generation"] == 1
    assert res_boot["build_commit"] == base_sha
    assert boot_elapsed < 5.0

    rel1 = Path(res_boot["release_dir"])
    assert (deploy_inc / "current").resolve() == rel1.resolve()
    coords_before = _layout_coords(rel1 / IU.LAYOUT_DB_FILENAME)

    # Apply 5-paper add/edit/delete delta + review add + verification add.
    # 1. Add PMC1000007 (new node + shared gene)
    _write_paper(
        repo,
        "PMC1000007",
        2026,
        [
            _claim("PMC1000007.c01", "ENSG00000141510", "TP53", "MONDO:0004975", "Alzheimer disease"),
            {
                "claim_id": "PMC1000007.c02",
                "subject": {"action": "knockout", "entity": {"kind": "gene", "id": "ENSG00000198712", "label": "MT-CO2"}},
                "object": {"kind": "disease", "id": "MONDO:0005015", "label": "diabetes mellitus"},
                "predicate": "increases",
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}},
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "context_id": "ctx1",
                "locator": {"section": "Results", "quote": "Perturbation evidence text."},
            },
        ],
    )
    # 2. Add PMC1000008
    _write_paper(
        repo,
        "PMC1000008",
        2026,
        [_claim("PMC1000008.c01", "ENSG00000171862", "PTEN", "MONDO:0004975", "Alzheimer disease", direction="decrease")],
    )
    # 3. Edit PMC1000002 (change direction and add claim)
    _write_paper(
        repo,
        "PMC1000002",
        2022,
        [
            _claim("PMC1000002.c01", "ENSG00000012048", "BRCA1", "MONDO:0004975", "Alzheimer disease", direction="decrease"),
            _claim("PMC1000002.c02", "ENSG00000012048", "BRCA1", "ENSG00000141510", "TP53", obj_kind="gene", predicate="increases"),
            _claim("PMC1000002.c03", "ENSG00000012048", "BRCA1", "MONDO:0005015", "diabetes mellitus"),
        ],
    )
    # 4. Edit PMC1000001 (new claim -> makes alice-rev stale unless refreshed)
    _write_paper(
        repo,
        "PMC1000001",
        2021,
        [
            _claim("PMC1000001.c01", "ENSG00000141510", "TP53", "MONDO:0004975", "Alzheimer disease", context_id="ctx1"),
            _claim("PMC1000001.c02", "ENSG00000141510", "TP53", "ENSG00000012048", "BRCA1", obj_kind="gene", predicate="increases"),
            _claim("PMC1000001.c03", "ENSG00000141510", "TP53", "MONDO:0005015", "diabetes mellitus"),
        ],
        contexts=[{"context_id": "ctx1", "taxon": "NCBITaxon:9606"}],
    )
    # 5. Delete PMC1000006
    shutil.rmtree(repo / "papers" / "PMC1000" / "PMC1000006")

    # Add reviews & verifications
    _write_review(
        repo,
        "PMC1000007",
        "bob-rev",
        102,
        [
            {"claim_id": "PMC1000007.c01", "verdict": "conflicts", "quote": "q", "where": "Results", "note": "differs"},
            {"claim_id": "PMC1000007.c02", "verdict": "agrees", "quote": "q", "where": "Results"},
        ],
    )
    _write_verif(repo, "PMC1000007", {"PMC1000007.c01": "machine_verified", "PMC1000007.c02": "unverified"})
    head_sha = _commit_all(repo, "5-paper delta plus review and verification")

    t1 = time.perf_counter()
    rc, res_inc = IU.run_incremental_update(repo, deploy_inc, no_restart=True)
    inc_elapsed = time.perf_counter() - t1
    assert rc == 0
    assert res_inc["status"] == "deployed"
    assert res_inc["mode"] == "incremental"
    assert res_inc["generation"] == 2
    assert res_inc["build_commit"] == head_sha
    assert inc_elapsed < 5.0

    rel2 = Path(res_inc["release_dir"])
    assert (deploy_inc / "current").resolve() == rel2.resolve()
    assert rel2.name == f"{head_sha[:12]}-2"

    # Zero drift for surviving layout nodes.
    coords_after = _layout_coords(rel2 / IU.LAYOUT_DB_FILENAME)
    for nid, xy in coords_before.items():
        if nid in coords_after:
            assert coords_after[nid] == xy, f"node {nid} drifted"

    # Compare against fresh bootstrap on the exact same HEAD.
    rc, res_fresh = IU.run_incremental_update(repo, deploy_fresh, bootstrap=True, no_restart=True)
    assert rc == 0
    rel_fresh = Path(res_fresh["release_dir"])

    with IncrementalMapStore(rel2 / IU.MAP_DB_FILENAME) as m_inc, IncrementalMapStore(
        rel_fresh / IU.MAP_DB_FILENAME
    ) as m_fresh:
        assert m_inc.snapshot() == m_fresh.snapshot()

    with IncrementalReviewsStore(rel2 / IU.REVIEWS_DB_FILENAME) as r_inc, IncrementalReviewsStore(
        rel_fresh / IU.REVIEWS_DB_FILENAME
    ) as r_fresh:
        assert r_inc.snapshot() == r_fresh.snapshot()

    nodes_inc, edges_inc, pend_inc = _layout_logical_state(rel2 / IU.LAYOUT_DB_FILENAME)
    nodes_fresh, edges_fresh, pend_fresh = _layout_logical_state(rel_fresh / IU.LAYOUT_DB_FILENAME)
    assert pend_inc == 0 and pend_fresh == 0
    assert nodes_inc == nodes_fresh
    assert edges_inc == edges_fresh

    # No forbidden quote columns in released map DB.
    conn = sqlite3.connect(f"{(rel2 / IU.MAP_DB_FILENAME).resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        cols = {str(r[1]).lower() for r in conn.execute("PRAGMA table_info(claims)").fetchall()}
        assert "quote" not in cols
        assert "evidence_summary" not in cols
    finally:
        conn.close()


def test_noop_on_unchanged_commit(tmp_path: Path) -> None:
    repo, sha = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0 and res1["status"] == "deployed"
    releases_before = sorted(p.name for p in (deploy_root / "releases").iterdir())

    rc, res2 = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 0
    assert res2["status"] == "noop"
    assert res2["build_commit"] == sha
    assert res2["generation"] == 1
    assert sorted(p.name for p in (deploy_root / "releases").iterdir()) == releases_before


def test_fail_closed_on_non_data_change_and_optional_fallback(tmp_path: Path) -> None:
    repo, base_sha = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    rel1 = Path(res1["release_dir"])

    code_file = repo / "src" / "a4b" / "example.py"
    code_file.parent.mkdir(parents=True, exist_ok=True)
    code_file.write_text("VALUE = 1\n", encoding="utf-8")
    _commit_all(repo, "touch code file")

    rc, res2 = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 2
    assert res2["status"] == "fallback_full_build_required"
    assert "src/a4b/example.py" in res2["non_data_paths"]
    assert (deploy_root / "current").resolve() == rel1.resolve()
    status_doc = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status_doc["last_deploy_result"] == "fallback_full_build_required"
    assert status_doc["build_commit"] == base_sha

    with mock.patch("build_local_site._build_local_site_locked", return_value=(0, {"status": "deployed"})) as m_full:
        rc, res3 = IU.run_incremental_update(repo, deploy_root, allow_full_fallback=True, no_restart=True)
    assert rc == 0
    assert res3["fallback"] == "full_build"
    assert m_full.called
    state_doc = json.loads((deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_doc["needs_bootstrap"] is True


def test_allow_non_data_advance_updates_state_and_shell(tmp_path: Path) -> None:
    repo, _ = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    rel1 = Path(res1["release_dir"])

    code_file = repo / "src" / "a4b" / "example.py"
    code_file.parent.mkdir(parents=True, exist_ok=True)
    code_file.write_text("VALUE = 2\n", encoding="utf-8")
    code_sha = _commit_all(repo, "code-only change")

    # Default remains fail-closed (rc=2).
    rc_def, res_def = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc_def == 2
    assert res_def["status"] == "fallback_full_build_required"

    # Opt-in advances state, records non-data summary, and deploys new thin shell.
    parsed = IU._build_parser().parse_args(
        ["--repo-root", str(repo), "--deploy-root", str(deploy_root), "--allow-non-data-advance"]
    )
    assert parsed.allow_non_data_advance is True

    rc_adv, res_adv = IU.run_incremental_update(repo, deploy_root, allow_non_data_advance=True, no_restart=True)
    assert rc_adv == 0
    assert res_adv["status"] == "deployed"
    assert res_adv["build_commit"] == code_sha
    assert res_adv["delta"]["non_data_paths_count"] == 1
    assert res_adv["delta"]["non_data_paths_sample"] == ["src/a4b/example.py"]
    rel2 = Path(res_adv["release_dir"])
    assert rel2.resolve() != rel1.resolve()
    assert (deploy_root / "current").resolve() == rel2.resolve()
    assert (rel2 / "site" / "index.html").is_file()
    state_doc = json.loads((deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_doc["last_applied_commit"] == code_sha


def test_crash_safety_and_rollback_keep_previous_current(tmp_path: Path) -> None:
    repo, base_sha = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    rel1 = Path(res1["release_dir"])

    # 1. Corrupt claims.yaml fails loudly before flipping current or advancing state.
    bad_claims = repo / "papers" / "PMC1000" / "PMC1000002" / "claims.yaml"
    bad_claims.write_text("schema_version: '0.4'\npaper_id: PMC1000002\nclaims: not_a_list\n", encoding="utf-8")
    _commit_all(repo, "corrupt claims.yaml")
    with pytest.raises(IU.IncrementalUpdateError, match="claims list"):
        IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert (deploy_root / "current").resolve() == rel1.resolve()
    state_doc = json.loads((deploy_root / IU.DEFAULT_STATE_DIRNAME / IU.STATE_FILENAME).read_text(encoding="utf-8"))
    assert state_doc["last_applied_commit"] == base_sha

    # 2. Repair paper, then make restart command fail -> symlink rolls back to rel1.
    _write_paper(
        repo,
        "PMC1000002",
        2022,
        [_claim("PMC1000002.c01", "ENSG00000012048", "BRCA1", "MONDO:0004975", "Alzheimer disease", direction="decrease")],
    )
    _commit_all(repo, "fix claims.yaml")
    with pytest.raises(IU.IncrementalUpdateError, match="activation failed"):
        IU.run_incremental_update(
            repo,
            deploy_root,
            no_restart=False,
            restart_cmd=[sys.executable, "-c", "raise SystemExit(1)"],
        )
    assert (deploy_root / "current").resolve() == rel1.resolve()
    status_doc = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status_doc["last_deploy_result"] == "failed"


def test_smoke_validation_rejects_pending_dirty_tiles(tmp_path: Path) -> None:
    repo, sha = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    rel1 = Path(res1["release_dir"])

    bad_stage = tmp_path / "bad_stage"
    shutil.copytree(rel1, bad_stage)
    lay_db = bad_stage / IU.LAYOUT_DB_FILENAME
    conn = sqlite3.connect(str(lay_db))
    conn.execute("INSERT INTO pending_tiles (z, tile_key, x, y) VALUES (0, 0, 0, 0)")
    conn.commit()
    conn.close()
    digest = IU._sha256_file(lay_db)
    (bad_stage / f"{IU.LAYOUT_DB_FILENAME}.sha256").write_text(f"{digest}  {IU.LAYOUT_DB_FILENAME}\n", encoding="utf-8")

    with pytest.raises(IU.IncrementalUpdateError, match="pending dirty tiles"):
        IU._validate_stage_release(sqlite3, bad_stage, sha, 2)


def test_symlink_refusal_and_lock_contention(tmp_path: Path) -> None:
    repo, _ = _init_corpus_repo(tmp_path)
    target_dir = tmp_path / "real_target"
    target_dir.mkdir()

    # Symlinked state dir refused.
    deploy_root = tmp_path / "deploy"
    deploy_root.mkdir()
    sym_state = tmp_path / "sym_state"
    sym_state.symlink_to(target_dir)
    with pytest.raises(IU.IncrementalUpdateError, match="symlinked state directory"):
        IU.run_incremental_update(repo, deploy_root, state_dir=sym_state, bootstrap=True, no_restart=True)

    # Symlinked lock file refused.
    real_lock = tmp_path / "real.lock"
    real_lock.write_text("", encoding="utf-8")
    sym_lock = deploy_root / IU.LOCK_FILENAME
    sym_lock.symlink_to(real_lock)
    with pytest.raises(IU.IncrementalUpdateError, match="symlinked lock file"):
        IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    sym_lock.unlink()

    # Lock contention returns locked cleanly.
    lock_path = deploy_root / IU.LOCK_FILENAME
    with lock_path.open("w", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc, res = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
        assert rc == 0
        assert res["status"] == "locked"

    # Non-symlink current path refused.
    (deploy_root / "current").mkdir()
    with pytest.raises(IU.IncrementalUpdateError, match="non-symlink"):
        IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)


def test_systemd_units_and_hygiene() -> None:
    svc = (REPO_ROOT / "server" / "systemd" / "a4b-incremental-update.service").read_text(encoding="utf-8")
    tmr = (REPO_ROOT / "server" / "systemd" / "a4b-incremental-update.timer").read_text(encoding="utf-8")

    for directive in (
        "Type=oneshot",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectHome=read-only",
        "MemoryMax=24G",
        "TimeoutStartSec=7200",
        "--allow-non-data-advance",
        "--step-timeout 7200",
        "Environment=A4B_REGISTRY_INDEX=/var/lib/a4b-submit/registry_v1.sqlite",
        '--registry-index "${A4B_REGISTRY_INDEX}"',
        "Conflicts=a4b-deploy.service a4b-deploy.timer a4b-local-build.service a4b-local-build.timer",
    ):
        assert directive in svc, f"service missing {directive!r}"

    for directive in (
        "OnUnitActiveSec=3min",
        "Persistent=true",
        "Unit=a4b-incremental-update.service",
        "Conflicts=a4b-deploy.timer a4b-local-build.timer",
    ):
        assert directive in tmr, f"timer missing {directive!r}"


def test_bootable_release_layout_and_serve_db_delta(tmp_path: Path) -> None:
    repo, sha1 = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"

    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    assert res1["status"] == "deployed"
    rel1 = Path(res1["release_dir"])

    # Verify full bootable layout plus preserved KAN-395I top-level artifacts.
    for rel_path in (
        IU.MAP_DB_FILENAME,
        IU.REVIEWS_DB_FILENAME,
        IU.LAYOUT_DB_FILENAME,
        "map/a4b_map.sqlite",
        "map/a4b_map_fts.sqlite",
        "map/map_layout.sqlite",
        "site/index.html",
        "site/join.txt",
        "meta/bundle_meta.json",
    ):
        p = rel1 / rel_path
        assert p.is_file() and not p.is_symlink() and p.stat().st_size > 0, f"missing or empty {rel_path}"
    assert not (rel1 / "map/a4b_map.sqlite.sha256").exists()
    assert (rel1 / IU.TILES_DIRNAME).is_dir()

    bmeta1 = json.loads((rel1 / "meta" / "bundle_meta.json").read_text(encoding="utf-8"))
    assert bmeta1["build_commit"] == sha1
    assert bmeta1["generation"] == 1
    assert bmeta1["schema_version"] == IU.RELEASE_SCHEMA_VERSION
    assert bmeta1["mode"] == "bootstrap"
    assert isinstance(bmeta1["built_at"], str) and bmeta1["built_at"]

    conn = sqlite3.connect(f"{(rel1 / 'map' / 'a4b_map.sqlite').resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        papers1, claims1 = conn.execute("SELECT paper_count, claim_count FROM meta").fetchone()
        assert (papers1, claims1) == (6, 12)
    finally:
        conn.close()

    # Incremental add (PMC1000007 with BRAF), edit (PMC1000002 +1 claim), and delete (PMC1000006).
    _write_paper(
        repo,
        "PMC1000007",
        2026,
        [_claim("PMC1000007.c01", "ENSG00000157764", "BRAF", "MONDO:0005015", "diabetes mellitus")],
    )
    _write_paper(
        repo,
        "PMC1000002",
        2022,
        [
            _claim("PMC1000002.c01", "ENSG00000012048", "BRCA1", "MONDO:0004975", "Alzheimer disease"),
            _claim("PMC1000002.c02", "ENSG00000012048", "BRCA1", "ENSG00000146648", "EGFR", obj_kind="gene", predicate="increases"),
            _claim("PMC1000002.c03", "ENSG00000012048", "BRCA1", "MONDO:0005015", "diabetes mellitus"),
        ],
    )
    shutil.rmtree(repo / "papers" / "PMC1000" / "PMC1000006")
    sha2 = _commit_all(repo, "add BRAF paper, edit PMC1000002, delete PMC1000006")

    rc, res2 = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 0
    assert res2["mode"] == "incremental"
    assert res2["stores"]["serve"]["mode"] == "seed_plus_delta"
    rel2 = Path(res2["release_dir"])

    bmeta2 = json.loads((rel2 / "meta" / "bundle_meta.json").read_text(encoding="utf-8"))
    assert bmeta2["build_commit"] == sha2
    assert bmeta2["generation"] == 2
    assert bmeta2["mode"] == "incremental"

    conn = sqlite3.connect(f"{(rel2 / 'map' / 'a4b_map.sqlite').resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        papers2, claims2 = conn.execute("SELECT paper_count, claim_count FROM meta").fetchone()
        assert (papers2, claims2) == (6, 12)
        pids = {str(r[0]) for r in conn.execute("SELECT paper_id FROM papers").fetchall()}
        assert "PMC1000007" in pids
        assert "PMC1000006" not in pids
    finally:
        conn.close()

    fts_hits = query_fts_search(rel2 / "map" / "a4b_map_fts.sqlite", q="BRAF", kind="node", page=1)
    assert fts_hits["total"] == 1


def test_seed_from_existing_fast_path_and_delta(tmp_path: Path) -> None:
    repo, sha1 = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"

    # Initial bootstrap creates current/map/a4b_map.sqlite at sha1.
    rc, res1 = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    assert res1["stores"]["serve"]["mode"] == "bootstrap_streaming"

    # Wipe persistent state while keeping current release -> exact-commit seed fast path.
    state_dir = deploy_root / IU.DEFAULT_STATE_DIRNAME
    shutil.rmtree(state_dir)
    with mock.patch.object(
        IncrementalServeDB,
        "bootstrap_streaming",
        side_effect=AssertionError("bootstrap_streaming must not run when valid current/map/a4b_map.sqlite exists"),
    ):
        rc, res_seed = IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert rc == 0
    assert res_seed["stores"]["serve"]["mode"] == "seed"
    assert res_seed["build_commit"] == sha1

    # Add a paper at sha2, wipe state again while keeping current at sha1 -> seed + delta path.
    rel_seed = Path(res_seed["release_dir"])
    _write_paper(
        repo,
        "PMC1000007",
        2026,
        [_claim("PMC1000007.c01", "ENSG00000157764", "BRAF", "MONDO:0005015", "diabetes mellitus")],
    )
    sha2 = _commit_all(repo, "add PMC1000007 after seed release")
    shutil.rmtree(state_dir)
    # Point current back at sha1 release to force seed_commit != HEAD.
    current_link = deploy_root / "current"
    current_link.unlink()
    os.symlink(f"releases/{rel_seed.name}", current_link)

    with mock.patch.object(
        IncrementalServeDB,
        "bootstrap_streaming",
        side_effect=AssertionError("bootstrap_streaming must not run during seed_plus_delta"),
    ):
        rc, res_sd = IU.run_incremental_update(repo, deploy_root, no_restart=True)
    assert rc == 0
    assert res_sd["stores"]["serve"]["mode"] == "seed_plus_delta"
    assert res_sd["build_commit"] == sha2
    rel_sd = Path(res_sd["release_dir"])
    conn = sqlite3.connect(f"{(rel_sd / 'map' / 'a4b_map.sqlite').resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        papers_n, claims_n = conn.execute("SELECT paper_count, claim_count FROM meta").fetchone()
        assert (papers_n, claims_n) == (7, 13)
    finally:
        conn.close()
    fts_hits = query_fts_search(rel_sd / "map" / "a4b_map_fts.sqlite", q="BRAF", kind="node", page=1)
    assert fts_hits["total"] == 1


def test_cli_flags_and_smoke_check_ephemeral_port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"
    fake_reg = tmp_path / "registry_v1.sqlite"
    fake_reg.write_text("", encoding="utf-8")

    def _loopback_only_connect(sock: Any, address: Any, *args: Any, **kwargs: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else ""
        if host != "127.0.0.1":
            raise RuntimeError(f"blocked non-loopback connection to {address!r}")
        return _ORIG_SOCKET_CONNECT(sock, address, *args, **kwargs)

    def _loopback_only_create_connection(address: Any, *args: Any, **kwargs: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else ""
        if host != "127.0.0.1":
            raise RuntimeError(f"blocked non-loopback connection to {address!r}")
        return _ORIG_CREATE_CONNECTION(address, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", _loopback_only_connect)
    monkeypatch.setattr(socket, "create_connection", _loopback_only_create_connection)

    parser = IU._build_parser()
    parsed = parser.parse_args(
        [
            "--repo-root",
            str(repo),
            "--deploy-root",
            str(deploy_root),
            "--registry-index",
            str(fake_reg),
            "--skip-venv-link",
            "--no-smoke-test",
            "--smoke-port",
            "0",
            "--views-dir",
            str(tmp_path),
            "--serve-python",
            sys.executable,
        ]
    )
    assert parsed.registry_index == str(fake_reg)
    assert parsed.skip_venv_link is True
    assert parsed.no_smoke_test is True
    assert parsed.smoke_port == 0
    assert parsed.views_dir == str(tmp_path)
    assert parsed.serve_python == sys.executable

    rc, res = IU.run_incremental_update(
        repo,
        deploy_root,
        bootstrap=True,
        registry_index=fake_reg,
        skip_venv_link=True,
        no_smoke_test=False,
        smoke_port=None,
        serve_python=sys.executable,
        no_restart=True,
    )
    assert rc == 0
    assert res["status"] == "deployed"


def test_temp_cwd_restores_and_systemd_sets_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside = tmp_path / "outside"
    target = tmp_path / "target"
    outside.mkdir()
    target.mkdir()
    monkeypatch.chdir(outside)

    with pytest.raises(RuntimeError, match="boom"):
        with IU._temp_cwd(target):
            assert Path.cwd().resolve() == target.resolve()
            raise RuntimeError("boom")
    assert Path.cwd().resolve() == outside.resolve()

    unit = (REPO_ROOT / "server" / "systemd" / "a4b-incremental-update.service").read_text(encoding="utf-8")
    assert "WorkingDirectory=%h/a4b-repo" in unit
    assert "MemoryMax=24G" in unit
    assert "TimeoutStartSec=7200" in unit
    assert "--allow-non-data-advance" in unit
    assert "--step-timeout 7200" in unit
    exec_lines = [ln for ln in unit.splitlines() if ln.startswith("ExecStart=")]
    assert len(exec_lines) == 1
    assert exec_lines[0].startswith("ExecStart=/bin/sh ")


def test_concepts_schema_path_wheel_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil
    from a4b import concepts

    fake_pkg = tmp_path / "site-packages" / "a4b"
    fake_pkg.mkdir(parents=True)
    monkeypatch.setattr(concepts, "__file__", str(fake_pkg / "concepts.py"))

    repo_dir = tmp_path / "repo"
    schema_dir = repo_dir / "schema"
    concepts_dir = repo_dir / "concepts"
    schema_dir.mkdir(parents=True)
    concepts_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "schema" / "concept_card.schema.json", schema_dir / "concept_card.schema.json")
    outside = tmp_path / "outside"
    outside.mkdir()

    # Fallback to cwd and parent when installed as a wheel outside the source checkout.
    sub = repo_dir / "nested" / "dir"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert concepts._schema_path(None).resolve() == (schema_dir / "concept_card.schema.json").resolve()

    # load_concept_cards resolves schema from concepts_dir.parent even when cwd is outside repo.
    sample_cards = sorted((REPO_ROOT / "concepts").glob("*.yaml"))
    if sample_cards:
        shutil.copy2(sample_cards[0], concepts_dir / sample_cards[0].name)
        monkeypatch.chdir(outside)
        cards = concepts.load_concept_cards(concepts_dir)
        assert len(cards) == 1


def test_failure_detail_includes_phase_and_elapsed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert IU._format_failure_detail(SystemExit(143)) == "interrupted (SystemExit: 143)"
    assert IU._format_failure_detail(RuntimeError("boom")) == "boom"
    assert (
        IU._format_failure_detail(SystemExit(143), phase="serve_db:seed_plus_delta")
        == "interrupted in serve_db:seed_plus_delta (SystemExit: 143)"
    )
    assert (
        IU._format_failure_detail(
            SystemExit(143),
            phase="serve_db:seed_plus_delta",
            phase_elapsed_s=12.4,
            total_elapsed_s=45.6,
        )
        == "interrupted in serve_db:seed_plus_delta (12s phase, 46s total; SystemExit: 143)"
    )
    assert (
        IU._format_failure_detail(
            RuntimeError("boom"),
            phase="thin_shell",
            phase_elapsed_s=3.2,
            total_elapsed_s=10.1,
        )
        == "thin_shell (3s phase, 10s total): boom"
    )

    repo, _ = _init_corpus_repo(tmp_path)
    deploy_root = tmp_path / "deploy"

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise SystemExit(143)

    monkeypatch.setattr(IU, "_apply_delta_to_stores", _boom)
    with pytest.raises(SystemExit) as exc_info:
        IU.run_incremental_update(repo, deploy_root, bootstrap=True, no_restart=True)
    assert exc_info.value.code == 143

    status = json.loads((deploy_root / "status.json").read_text(encoding="utf-8"))
    assert status["last_deploy_result"] == "failed"
    assert "stores_bootstrap" in status["detail"]
    assert "SystemExit: 143" in status["detail"]
