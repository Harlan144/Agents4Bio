"""KAN-395J Lane 1: IncrementalServeDB parity, incremental updates, snapshot, and safety guards."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import socket
import sqlite3
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.incremental_serve_db import IncrementalServeDB  # noqa: E402
from a4b.map_sqlite import (  # noqa: E402
    DATA_LICENSE_NOTE,
    MAP_SQLITE_FILENAME,
    MAP_SQLITE_SCHEMA_VERSION,
    MAP_SQLITE_SHA256_FILENAME,
    build_map_sqlite_release,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server import read_health_payload  # noqa: E402
from a4b.server.entity_disease_api import get_node  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    FTS_DB_FILENAME,
    build_fts_index,
    query_fts_search,
    validate_fts_db,
)
from a4b.server.paper_api import get_paper  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"
BUILD_COMMIT = "abc1234"
BUILT_AT = "2026-12-29T00:00:00Z"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan395j_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_entry(
    papers_root: Path,
    paper_id: str,
    *,
    claims_spec: list[dict[str, Any]],
    contributor: str = "synth_contrib",
    title: str | None = None,
    journal: str = "Journal of Synthetic Tests",
    year: int = 2026,
    dataset_id: str | None = None,
    retracted: bool = False,
    with_method_perf: bool = False,
    with_open_question: bool = False,
) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4" if with_open_question else "0.3", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/synth.{paper_id.lower()}",
        "title": title or f"Synthetic study for {paper_id}",
        "year": year,
        "journal": journal,
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": retracted,
        "provenance": {
            "contributor": contributor,
            "agent": "synth-agent",
            "model": "synth-model",
        },
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "kidney", "id": "UBERON:0002113"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    exp: dict[str, Any] = {
        "experiment_id": "exp1",
        "locator": "Figure 1",
        "assay": "UNRESOLVED:SYNTH_ASSAY",
        "design": "cross_sectional",
        "context_id": "ctx1",
        "reported_n": "not_reported",
        "reported_unit": "not_reported",
        "data_availability": (
            {"kind": "deposited_accession", "accession_or_file": dataset_id}
            if dataset_id
            else {"kind": "not_deposited", "accession_or_file": None}
        ),
    }
    if dataset_id:
        exp["datasets"] = [
            {
                "dataset_id": dataset_id,
                "source_kind": "repository",
                "repository": "GEO",
                "described_as": f"synthetic dataset {dataset_id}",
                "locatable": True,
                "use": "reused",
            }
        ]

    claims: list[dict[str, Any]] = []
    for idx, spec in enumerate(claims_spec, start=1):
        subj: dict[str, Any] = {
            "kind": spec.get("subject_kind", "rna"),
            "label": spec.get("subject_label", "SYNTH_GENE_A"),
        }
        if spec.get("subject_id") is not None:
            subj["id"] = spec["subject_id"]
        obj: dict[str, Any] = {
            "kind": spec.get("object_kind", "disease"),
            "label": spec.get("object_label", "synthetic fixture condition A"),
        }
        if spec.get("object_id") is not None:
            obj["id"] = spec["object_id"]
        claims.append(
            {
                "claim_id": f"c{idx:02d}",
                "subject": subj,
                "predicate": spec.get("predicate", "differs_between"),
                "object": obj,
                "direction": spec.get("direction", "increase"),
                "comparison": {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}},
                "context_id": "ctx1",
                "significance": spec.get("significance", "significant"),
                "claim_type": spec.get("claim_type", "qualitative_result"),
                "asserted_strength": "associational",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": f"Synthetic evidence {paper_id} c{idx:02d}."},
            }
        )

    if with_open_question:
        oq_idx = len(claims) + 1
        claims.append(
            {
                "claim_id": f"c{oq_idx:02d}",
                "subject": {"kind": "rna", "label": "SYNTH_GENE_B", "id": SYNTH_GENE_B},
                "predicate": "differs_between",
                "object": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
                "direction": "not_stated",
                "context_id": "ctx1",
                "claim_type": "open_question",
                "asserted_strength": "associational",
                "author_certainty": "speculated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Discussion", "quote": f"Open question for {paper_id}."},
            }
        )

    if with_method_perf:
        mp_idx = len(claims) + 1
        claims.append(
            {
                "claim_id": f"c{mp_idx:02d}",
                "claim_kind": "method_performance",
                "method": {"kind": "method", "label": "SynthModel", "version": "1.0"},
                "comparator": {"kind": "method", "label": "BaselineModel"},
                "comparison_outcome": "outperforms",
                "task": {
                    "label": "disease classification",
                    "target_entity": {"kind": "disease", "label": "synthetic fixture condition A", "id": DISEASE},
                },
                "metrics": [
                    {
                        "name": "AUROC",
                        "higher_is_better": True,
                        "method_value": 0.90,
                        "comparator_value": 0.80,
                        "delta": 0.10,
                    }
                ],
                "significance": "significant",
                "evaluation_split": "held_out_external",
                "is_authors_own_method": True,
                "context_id": "ctx1",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": f"SynthModel AUROC 0.90 in {paper_id}."},
            }
        )

    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": [exp]}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _full_rebuild(
    work_dir: Path,
    papers_root: Path,
    views: Path,
    reg: Registry,
    *,
    build_commit: str = BUILD_COMMIT,
    built_at: str = BUILT_AT,
) -> tuple[Path, Path]:
    exp_dir = work_dir / "export"
    rel_dir = work_dir / "release"
    export_site_data(
        [DISEASE],
        papers_root,
        views,
        exp_dir,
        reg=reg,
        repo_root=REPO_ROOT,
        skip_git_history=True,
    )
    build_map_sqlite_release(
        exp_dir,
        rel_dir,
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        build_commit=build_commit,
        built_at=built_at,
        skip_git_history=True,
    )
    map_db = rel_dir / MAP_SQLITE_FILENAME
    fts_db = rel_dir / FTS_DB_FILENAME
    build_fts_index(map_db, fts_db, concepts_dir=REPO_ROOT / "concepts")
    return map_db, fts_db


def _rows(db_path: Path, sql: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _normalize_links(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["link_key"]: {k: v for k, v in r.items() if k != "link_id"} for r in rows}


def _normalize_search_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "total": payload["total"],
        "links": sorted(payload["links"], key=lambda x: (x["source_id"], x["s"], x["t"], x["p"], x["st"], x["d"])),
        "nodes": sorted(payload["nodes"], key=lambda x: x["node_id"]),
    }


def _assert_db_parity(
    inc_map: Path,
    inc_fts: Path,
    ref_map: Path,
    ref_fts: Path,
    *,
    paper_ids: list[str],
    node_ids: list[str],
    search_queries: list[tuple[str, str]],
    check_open_targets: bool = True,
) -> None:
    inc_meta = _rows(inc_map, "SELECT * FROM meta")[0]
    ref_meta = _rows(ref_map, "SELECT * FROM meta")[0]
    assert inc_meta == ref_meta

    assert _rows(inc_map, "SELECT * FROM papers ORDER BY paper_id") == _rows(
        ref_map, "SELECT * FROM papers ORDER BY paper_id"
    )
    assert _rows(inc_map, "SELECT * FROM claims ORDER BY claim_id") == _rows(
        ref_map, "SELECT * FROM claims ORDER BY claim_id"
    )
    assert _rows(inc_map, "SELECT * FROM claim_diseases ORDER BY claim_id, disease_id") == _rows(
        ref_map, "SELECT * FROM claim_diseases ORDER BY claim_id, disease_id"
    )
    assert _rows(inc_map, "SELECT * FROM method_performance_claims ORDER BY claim_id") == _rows(
        ref_map, "SELECT * FROM method_performance_claims ORDER BY claim_id"
    )
    if check_open_targets:
        assert _rows(inc_map, "SELECT * FROM open_targets_derived ORDER BY row_id") == _rows(
            ref_map, "SELECT * FROM open_targets_derived ORDER BY row_id"
        )
    assert _rows(inc_map, "SELECT * FROM nodes ORDER BY node_id") == _rows(
        ref_map, "SELECT * FROM nodes ORDER BY node_id"
    )
    assert _normalize_links(_rows(inc_map, "SELECT * FROM links")) == _normalize_links(
        _rows(ref_map, "SELECT * FROM links")
    )
    assert _rows(inc_map, "SELECT * FROM two_paper_edges ORDER BY edge_key") == _rows(
        ref_map, "SELECT * FROM two_paper_edges ORDER BY edge_key"
    )

    assert validate_fts_db(inc_fts, expected_commit=inc_meta["build_commit"]) == validate_fts_db(
        ref_fts, expected_commit=ref_meta["build_commit"]
    )
    for q, kind in search_queries:
        assert _normalize_search_payload(
            query_fts_search(inc_fts, q=q, kind=kind, page=1)
        ) == _normalize_search_payload(query_fts_search(ref_fts, q=q, kind=kind, page=1))

    for pid in paper_ids:
        inc_p = get_paper(inc_map, pid)
        ref_p = get_paper(ref_map, pid)
        assert inc_p == ref_p

    for nid in node_ids:
        inc_bc, inc_n = get_node(inc_map, nid)
        ref_bc, ref_n = get_node(ref_map, nid)
        assert inc_bc == ref_bc
        if inc_n is None or ref_n is None:
            assert inc_n == ref_n
        else:
            inc_links = sorted(
                ({k: v for k, v in lk.items() if k != "link_id"} for lk in inc_n["links"]),
                key=lambda x: x["link_key"],
            )
            ref_links = sorted(
                ({k: v for k, v in lk.items() if k != "link_id"} for lk in ref_n["links"]),
                key=lambda x: x["link_key"],
            )
            assert {**inc_n, "links": inc_links} == {**ref_n, "links": ref_links}


def test_bootstrap_streaming_matches_full_rebuild(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0000901",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
        contributor="alice_gh",
        dataset_id="GSE100001",
        with_method_perf=True,
    )
    e2 = _write_entry(
        papers_root,
        "PMC0000902",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
        contributor="bob_gh",
        dataset_id="GSE100002",
    )
    e3 = _write_entry(
        papers_root,
        "PMC0000903",
        claims_spec=[
            {"subject_id": SYNTH_GENE_B, "subject_label": "SYNTH_GENE_B", "object_id": DISEASE, "direction": "decrease"}
        ],
        contributor="carol_gh",
        with_open_question=True,
    )
    for ed in (e1, e2, e3):
        assert validate_entry(ed, reg=reg) == []

    ref_map, ref_fts = _full_rebuild(tmp_path / "ref", papers_root, views, reg)

    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    summary = db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit=BUILD_COMMIT,
        built_at=BUILT_AT,
        views_dir=views,
        batch_size=1,
    )
    assert summary["batches_applied"] == 3
    assert summary["paper_count"] == 3
    assert summary["edge_count"] == 1
    assert summary["method_performance_claim_count"] == 1

    # Verify _incremental_meta table records seed_commit & schema_version.
    meta_kv = {r["key"]: r["value"] for r in _rows(inc_map, "SELECT key, value FROM _incremental_meta")}
    assert meta_kv["seed_commit"] == BUILD_COMMIT
    assert meta_kv["schema_version"] == MAP_SQLITE_SCHEMA_VERSION

    _assert_db_parity(
        inc_map,
        inc_fts,
        ref_map,
        ref_fts,
        paper_ids=["PMC0000901", "PMC0000902", "PMC0000903"],
        node_ids=[f"rna:{SYNTH_GENE_A}", f"rna:{SYNTH_GENE_B}", f"disease:{DISEASE}"],
        search_queries=[("", "all"), ("SYNTH_GENE_A", "all"), ("SYNTH_GENE_B", "link"), ("kidney", "edge")],
        check_open_targets=True,
    )


def test_seed_and_incremental_add_edit_delete_parity(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0000911",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
        contributor="alice_gh",
        dataset_id="GSE200001",
    )
    assert validate_entry(e1, reg=reg) == []

    seed_map, seed_fts = _full_rebuild(
        tmp_path / "seed_ref", papers_root, views, reg, build_commit="1111111", built_at="2026-12-20T00:00:00Z"
    )

    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)

    # Seed from existing map + plain FTS (no _fts_doc_keys yet).
    seed_res = db.seed_from_existing(seed_map, seed_commit="1111111", src_fts_db=seed_fts)
    assert seed_res["paper_count"] == 1
    assert seed_res["seed_commit"] == "1111111"

    # Step 1: ADD PMC0000912 (same link -> promotes to edge + two_paper_edge) and PMC0000913 (new gene + method_perf).
    e2 = _write_entry(
        papers_root,
        "PMC0000912",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
        contributor="bob_gh",
        dataset_id="GSE200002",
    )
    e3 = _write_entry(
        papers_root,
        "PMC0000913",
        claims_spec=[
            {"subject_id": SYNTH_GENE_B, "subject_label": "SYNTH_GENE_B", "object_id": DISEASE, "direction": "decrease"}
        ],
        contributor="carol_gh",
        with_method_perf=True,
    )
    assert validate_entry(e2, reg=reg) == []
    assert validate_entry(e3, reg=reg) == []

    d1 = db.apply_paper_delta(
        upsert_paper_dirs=[e2, e3],
        delete_paper_ids=[],
        registry=reg,
        build_commit="2222222",
        built_at="2026-12-21T00:00:00Z",
    )
    # Seeded plain FTS lacks _fts_doc_keys, so first update rebuilds cleanly once.
    assert d1["fts_mode"] == "rebuilt"
    assert d1["edge_count"] == 1
    ref1_map, ref1_fts = _full_rebuild(
        tmp_path / "ref1", papers_root, views, reg, build_commit="2222222", built_at="2026-12-21T00:00:00Z"
    )
    _assert_db_parity(
        inc_map,
        inc_fts,
        ref1_map,
        ref1_fts,
        paper_ids=["PMC0000911", "PMC0000912", "PMC0000913"],
        node_ids=[f"rna:{SYNTH_GENE_A}", f"rna:{SYNTH_GENE_B}", f"disease:{DISEASE}"],
        search_queries=[("", "all"), ("SYNTH_GENE_A", "edge"), ("SYNTH_GENE_B", "node"), ("GSE200002", "link")],
    )

    # Step 2: EDIT PMC0000912 to flip direction -> edge becomes disagreeing claim, two_paper_edge stays!
    e2_edited = _write_entry(
        papers_root,
        "PMC0000912",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "decrease"}
        ],
        contributor="bob_gh",
        title="Updated title for PMC0000912",
        dataset_id="GSE200002",
    )
    assert validate_entry(e2_edited, reg=reg) == []
    d2 = db.apply_paper_delta(
        upsert_paper_dirs=[e2_edited],
        delete_paper_ids=[],
        registry=reg,
        build_commit="3333333",
        built_at="2026-12-22T00:00:00Z",
    )
    assert d2["fts_mode"] == "incremental"
    assert d2["edge_count"] == 0
    ref2_map, ref2_fts = _full_rebuild(
        tmp_path / "ref2", papers_root, views, reg, build_commit="3333333", built_at="2026-12-22T00:00:00Z"
    )
    _assert_db_parity(
        inc_map,
        inc_fts,
        ref2_map,
        ref2_fts,
        paper_ids=["PMC0000911", "PMC0000912", "PMC0000913"],
        node_ids=[f"rna:{SYNTH_GENE_A}", f"rna:{SYNTH_GENE_B}", f"disease:{DISEASE}"],
        search_queries=[("", "all"), ("SYNTH_GENE_A", "all"), ("SYNTH_GENE_A", "edge")],
    )

    # Step 3: DELETE PMC0000912 and PMC0000913 -> SYNTH_GENE_B node is orphaned and deleted, two_paper_edge removed.
    shutil.rmtree(e2)
    shutil.rmtree(e3)
    d3 = db.apply_paper_delta(
        upsert_paper_dirs=[],
        delete_paper_ids=["PMC0000912", "PMC0000913"],
        registry=reg,
        build_commit="4444444",
        built_at="2026-12-23T00:00:00Z",
    )
    assert d3["fts_mode"] == "incremental"
    assert d3["deleted_nodes"] == 1
    assert d3["deleted_links"] == 1
    ref3_map, ref3_fts = _full_rebuild(
        tmp_path / "ref3", papers_root, views, reg, build_commit="4444444", built_at="2026-12-23T00:00:00Z"
    )
    _assert_db_parity(
        inc_map,
        inc_fts,
        ref3_map,
        ref3_fts,
        paper_ids=["PMC0000911", "PMC0000912", "PMC0000913"],
        node_ids=[f"rna:{SYNTH_GENE_A}", f"rna:{SYNTH_GENE_B}", f"disease:{DISEASE}"],
        search_queries=[("", "all"), ("SYNTH_GENE_B", "all"), ("GSE200002", "all"), ("SYNTH_GENE_A", "all")],
    )

    # Verify snapshot_for_release outputs WAL-clean DB + sha256 + FTS index.
    snap_dir = tmp_path / "snapshot_map"
    snap = db.snapshot_for_release(snap_dir)
    dst_map = snap_dir / MAP_SQLITE_FILENAME
    dst_sha = snap_dir / MAP_SQLITE_SHA256_FILENAME
    dst_fts = snap_dir / FTS_DB_FILENAME
    assert dst_map.is_file() and dst_sha.is_file() and dst_fts.is_file()
    actual_sha = hashlib.sha256(dst_map.read_bytes()).hexdigest()
    assert dst_sha.read_text(encoding="utf-8") == f"{actual_sha}  {MAP_SQLITE_FILENAME}\n"
    assert snap["sha256"] == actual_sha
    assert snap["health"] == read_health_payload(dst_map)
    assert snap["fts"] == validate_fts_db(dst_fts, expected_commit="4444444")
    conn = sqlite3.connect(dst_map)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
    finally:
        conn.close()


def test_seed_without_fts_builds_keyed_fts(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0000921",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    seed_map, _ = _full_rebuild(tmp_path / "ref", papers_root, views, reg, build_commit="5555555")

    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    db.seed_from_existing(seed_map, seed_commit="5555555", src_fts_db=None)

    e2 = _write_entry(
        papers_root,
        "PMC0000922",
        claims_spec=[
            {"subject_id": SYNTH_GENE_B, "subject_label": "SYNTH_GENE_B", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    assert validate_entry(e2, reg=reg) == []
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="6666666",
        built_at="2026-12-24T00:00:00Z",
    )
    assert res["fts_mode"] == "incremental"
    assert query_fts_search(inc_fts, q="SYNTH_GENE_B", kind="node", page=1)["total"] == 1


def test_leak_checker_refuses_private_path(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    papers_root.mkdir(parents=True, exist_ok=True)
    db.bootstrap_streaming(papers_root, registry=reg, build_commit=BUILD_COMMIT, built_at=BUILT_AT)

    # Construct a forbidden path dynamically so this test file itself stays leak-free.
    leaked_path = "/" + "Users" + "/" + "exampleacct" + "/" + "secret.txt"
    bad_entry = _write_entry(
        papers_root,
        "PMC0000931",
        title=f"Study referencing {leaked_path}",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    assert validate_entry(bad_entry, reg=reg) == []

    with pytest.raises(ValueError, match="private filesystem path"):
        db.apply_paper_delta(
            upsert_paper_dirs=[bad_entry],
            delete_paper_ids=[],
            registry=reg,
            build_commit="7777777",
            built_at="2026-12-25T00:00:00Z",
        )
    # Failed transaction must leave the DB unchanged.
    assert read_health_payload(inc_map)["counts"]["papers"] == 0


def test_non_open_core_views_refused(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True, exist_ok=True)
    bad_views = tmp_path / "bad_views"
    bad_views.mkdir()
    bad_db = bad_views / "edges_open_core.sqlite"
    shutil.copyfile(views / "edges_open_core.sqlite", bad_db)
    conn = sqlite3.connect(bad_db)
    try:
        conn.execute("UPDATE edges SET licence_layer = 'share_alike' WHERE rowid = 1")
        conn.commit()
    finally:
        conn.close()

    db = IncrementalServeDB(
        tmp_path / "inc" / MAP_SQLITE_FILENAME,
        tmp_path / "inc" / FTS_DB_FILENAME,
        repo_root=REPO_ROOT,
    )
    with pytest.raises(ValueError, match="non-open source row"):
        db.bootstrap_streaming(
            papers_root,
            registry=reg,
            build_commit=BUILD_COMMIT,
            built_at=BUILT_AT,
            views_dir=bad_views,
        )


def test_demo_paper_refused(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True, exist_ok=True)
    db = IncrementalServeDB(
        tmp_path / "inc" / MAP_SQLITE_FILENAME,
        tmp_path / "inc" / FTS_DB_FILENAME,
        repo_root=REPO_ROOT,
    )
    db.bootstrap_streaming(papers_root, registry=reg, build_commit=BUILD_COMMIT, built_at=BUILT_AT)

    demo_entry = _write_entry(
        papers_root,
        "PMC0000001",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    with pytest.raises(ValueError, match="demo paper"):
        db.apply_paper_delta(
            upsert_paper_dirs=[demo_entry],
            delete_paper_ids=[],
            registry=reg,
            build_commit="8888888",
            built_at="2026-12-26T00:00:00Z",
        )


def test_missing_fts_rebuilds_cleanly(tmp_path: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True, exist_ok=True)
    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    db.bootstrap_streaming(papers_root, registry=reg, build_commit=BUILD_COMMIT, built_at=BUILT_AT)
    inc_fts.unlink()

    e1 = _write_entry(
        papers_root,
        "PMC0000941",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="9999999",
        built_at="2026-12-27T00:00:00Z",
    )
    assert res["fts_mode"] == "rebuilt"
    assert validate_fts_db(inc_fts, expected_commit="9999999")["node_count"] == 2
