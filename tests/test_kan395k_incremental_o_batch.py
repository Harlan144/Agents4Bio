"""KAN-395K Lane 2: partial indexes, O(batch) incremental counts, and hardlink snapshots."""

from __future__ import annotations

import os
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
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b import incremental_serve_db as isdb  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.incremental_serve_db import IncrementalServeDB  # noqa: E402
from a4b.map_sqlite import (  # noqa: E402
    MAP_SQLITE_FILENAME,
    MAP_SQLITE_SHA256_FILENAME,
    _create_schema,
    build_map_sqlite_release,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server import read_health_payload  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    FTS_DB_FILENAME,
    build_fts_index,
    validate_fts_db,
    validate_map_sqlite_no_quotes,
)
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
BUILD_COMMIT = "1111111"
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
    out = tmp_path_factory.mktemp("kan395k_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_entry(
    papers_root: Path,
    paper_id: str,
    *,
    claims_spec: list[dict[str, Any]],
    contributor: str = "synth_alice",
    year: int = 2026,
    dataset_id: str | None = None,
    schema_version: str = "0.4",
    with_method_perf: bool = False,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": schema_version, "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/synth.{paper_id.lower()}",
        "title": f"Synthetic study for {paper_id}",
        "year": year,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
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
        claim_type = spec.get("claim_type", "qualitative_result")
        claim_obj: dict[str, Any] = {
            "claim_id": f"c{idx:02d}",
            "subject": subj,
            "predicate": spec.get("predicate", "differs_between"),
            "object": obj,
            "direction": spec.get("direction", "not_stated" if claim_type == "open_question" else "increase"),
            "context_id": "ctx1",
            "claim_type": claim_type,
            "asserted_strength": "associational",
            "author_certainty": "speculated" if claim_type == "open_question" else "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": f"Synthetic evidence {paper_id} c{idx:02d}."},
        }
        if claim_type != "open_question":
            claim_obj["comparison"] = {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}}
            claim_obj["significance"] = spec.get("significance", "significant")
        claims.append(claim_obj)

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


def _rows(db_path: Path, sql: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _full_rebuild(
    work_dir: Path,
    papers_root: Path,
    views: Path,
    reg: Registry,
    *,
    build_commit: str,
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


def _assert_aux_and_core_parity(inc_map: Path, inc_fts: Path, ref_map: Path) -> None:
    assert _rows(inc_map, "SELECT * FROM meta") == _rows(ref_map, "SELECT * FROM meta")
    assert _rows(inc_map, "SELECT * FROM nodes ORDER BY node_id") == _rows(
        ref_map, "SELECT * FROM nodes ORDER BY node_id"
    )
    ref_contrib = _rows(
        ref_map,
        "SELECT contributor_handle, COUNT(*) AS paper_count, COALESCE(SUM(claim_count), 0) AS claim_count "
        "FROM papers "
        "WHERE contributor_handle IS NOT NULL AND TRIM(contributor_handle) != '' "
        "GROUP BY contributor_handle "
        "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC",
    )
    inc_contrib = _rows(
        inc_map,
        "SELECT contributor_handle, paper_count, claim_count "
        "FROM _contributor_stats "
        "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC",
    )
    assert inc_contrib == ref_contrib

    ref_npc = _rows(
        ref_map,
        "SELECT node_id, paper_id, COUNT(*) AS total_refs, "
        "SUM(CASE WHEN claim_type != 'open_question' THEN 1 ELSE 0 END) AS non_oq_claims "
        "FROM ("
        "    SELECT subject_id AS node_id, paper_id, claim_id, claim_type FROM claims "
        "    UNION "
        "    SELECT object_id AS node_id, paper_id, claim_id, claim_type FROM claims"
        ") GROUP BY node_id, paper_id ORDER BY node_id, paper_id",
    )
    inc_npc = _rows(
        inc_map,
        "SELECT node_id, paper_id, total_refs, non_oq_claims "
        "FROM _node_paper_counts ORDER BY node_id, paper_id",
    )
    assert inc_npc == ref_npc

    fts_meta = _rows(inc_fts, "SELECT node_count, link_count FROM fts_meta")[0]
    im_row = _rows(inc_fts, "SELECT keyed_version, doc_count FROM _fts_incremental_meta")[0]
    n_docs = _rows(inc_fts, "SELECT COUNT(*) AS n FROM search_docs")[0]["n"]
    n_keys = _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_keys")[0]["n"]
    assert im_row["keyed_version"] == 1
    assert im_row["doc_count"] == n_docs == n_keys
    assert n_docs >= fts_meta["node_count"] + fts_meta["link_count"]


def test_partial_indexes_and_evidence_summary_query_plan() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        _create_schema(conn)
        idx_names = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_claims_nonempty_evidence_summary" in idx_names
        assert "idx_nodes_kind_disease" in idx_names

        plan_rows = conn.execute(
            "EXPLAIN QUERY PLAN "
            "SELECT 1 FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != '' LIMIT 1"
        ).fetchall()
        plan_text = " ".join(str(r[3]) for r in plan_rows)
        assert "idx_claims_nonempty_evidence_summary" in plan_text
        assert "USING INDEX idx_claims_nonempty_evidence_summary" in plan_text or (
            "USING COVERING INDEX idx_claims_nonempty_evidence_summary" in plan_text
        )

        validate_map_sqlite_no_quotes(conn)

        conn.execute(
            "INSERT INTO claims(claim_id, paper_id, claim_kind, claim_type, subject_id, predicate, "
            "predicate_label, predicate_family, direction, direction_label, object_id, significance, "
            "significance_label, link_key, context_json, evidence_summary, verification_status, "
            "verification_status_label) VALUES "
            "('c1','p1','biological','qualitative_result','n1','differs_between','differs between',"
            "'differs_between','increase','increase','n2','significant','significant','lk1','{}',"
            "'non-empty summary','unverified','unverified')"
        )
        with pytest.raises(ValueError, match="evidence_summary"):
            validate_map_sqlite_no_quotes(conn)
    finally:
        conn.close()


def test_o_batch_parity_self_loop_oq_reupsert_edge_promo_demo_delete(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True)
    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)

    # Start empty via bootstrap_streaming.
    db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit="aaa0001",
        built_at=BUILT_AT,
        views_dir=views,
    )

    # Step 1: insert paper with normal claim, self-loop claim, and open-question-only node.
    e1 = _write_entry(
        papers_root,
        "PMC0000951",
        contributor="synth_alice",
        dataset_id="GSE300001",
        with_method_perf=True,
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "increase",
            },
            {
                # Self-loop: subject == object == rna:SYNTH_GENE_A
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "rna",
                "object_id": SYNTH_GENE_A,
                "object_label": "SYNTH_GENE_A",
                "predicate": "associated_with",
                "direction": "not_stated",
            },
            {
                # Open-question-only node: rna:SYNTH_GENE_B must stay with claim_count=0, paper_count=0
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_B,
                "subject_label": "SYNTH_GENE_B",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "claim_type": "open_question",
            },
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="aaa0002",
        built_at=BUILT_AT,
    )
    ref1_map, _ = _full_rebuild(tmp_path / "ref1", papers_root, views, reg, build_commit="aaa0002")
    _assert_aux_and_core_parity(inc_map, inc_fts, ref1_map)

    oq_node = _rows(inc_map, f"SELECT claim_count, paper_count FROM nodes WHERE node_id = 'rna:{SYNTH_GENE_B}'")
    assert oq_node == [{"claim_count": 0, "paper_count": 0}]
    # Self-loop counted ONCE per claim: SYNTH_GENE_A has 2 claims (normal + self-loop), 1 paper.
    gene_a = _rows(inc_map, f"SELECT claim_count, paper_count FROM nodes WHERE node_id = 'rna:{SYNTH_GENE_A}'")
    assert gene_a == [{"claim_count": 2, "paper_count": 1}]

    # Step 2: insert second independent paper -> promotes SYNTH_GENE_A -> DISEASE link to status='edge'.
    e2 = _write_entry(
        papers_root,
        "PMC0000952",
        contributor="synth_bob",
        dataset_id="GSE300002",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "increase",
            }
        ],
    )
    assert validate_entry(e2, reg=reg) == []
    d2 = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="aaa0003",
        built_at=BUILT_AT,
    )
    assert d2["fts_mode"] == "incremental"
    assert d2["edge_count"] == 1
    ref2_map, _ = _full_rebuild(tmp_path / "ref2", papers_root, views, reg, build_commit="aaa0003")
    _assert_aux_and_core_parity(inc_map, inc_fts, ref2_map)

    # Step 3: re-upsert PMC0000951 changing contributor to synth_carol, dropping self-loop and adding finding on SYNTH_GENE_B.
    e1 = _write_entry(
        papers_root,
        "PMC0000951",
        contributor="synth_carol",
        dataset_id="GSE300001",
        with_method_perf=False,
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "increase",
            },
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_B,
                "subject_label": "SYNTH_GENE_B",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "decrease",
            },
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    d3 = db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="aaa0004",
        built_at=BUILT_AT,
    )
    assert d3["fts_mode"] == "incremental"
    assert d3["method_performance_claim_count"] == 0
    ref3_map, _ = _full_rebuild(tmp_path / "ref3", papers_root, views, reg, build_commit="aaa0004")
    _assert_aux_and_core_parity(inc_map, inc_fts, ref3_map)
    # synth_alice had only PMC0000951 and must be removed from _contributor_stats.
    assert _rows(inc_map, "SELECT * FROM _contributor_stats WHERE contributor_handle = 'synth_alice'") == []

    # Step 4: delete PMC0000952 -> demotes edge back to claim, removes synth_bob.
    shutil.rmtree(e2)
    d4 = db.apply_paper_delta(
        upsert_paper_dirs=[],
        delete_paper_ids=["PMC0000952"],
        registry=reg,
        build_commit="aaa0005",
        built_at=BUILT_AT,
    )
    assert d4["fts_mode"] == "incremental"
    assert d4["edge_count"] == 0
    ref4_map, _ = _full_rebuild(tmp_path / "ref4", papers_root, views, reg, build_commit="aaa0005")
    _assert_aux_and_core_parity(inc_map, inc_fts, ref4_map)

    # Step 5: delete PMC0000951 -> all papers, nodes, links, contributors cleared.
    shutil.rmtree(e1)
    d5 = db.apply_paper_delta(
        upsert_paper_dirs=[],
        delete_paper_ids=["PMC0000951"],
        registry=reg,
        build_commit="aaa0006",
        built_at=BUILT_AT,
    )
    assert d5["fts_mode"] == "incremental"
    assert d5["paper_count"] == 0
    assert d5["node_count"] == 0
    assert d5["link_count"] == 0
    assert d5["edge_count"] == 0
    ref4_ot = _rows(ref4_map, "SELECT open_targets_row_count FROM meta")[0]["open_targets_row_count"]
    meta5 = _rows(inc_map, "SELECT * FROM meta")[0]
    assert meta5["paper_count"] == 0
    assert meta5["claim_count"] == 0
    assert meta5["node_count"] == 0
    assert meta5["link_count"] == 0
    assert meta5["edge_count"] == 0
    assert meta5["single_claim_link_count"] == 0
    assert meta5["method_performance_claim_count"] == 0
    assert meta5["open_targets_row_count"] == ref4_ot
    for tbl in ("papers", "claims", "nodes", "links", "two_paper_edges", "_node_paper_counts", "_contributor_stats"):
        assert _rows(inc_map, f"SELECT * FROM {tbl}") == []
    assert _rows(inc_fts, "SELECT keyed_version, doc_count FROM _fts_incremental_meta") == [
        {"keyed_version": 1, "doc_count": 0}
    ]
    assert _rows(inc_fts, "SELECT COUNT(*) AS n FROM search_docs") == [{"n": 0}]
    assert _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_keys") == [{"n": 0}]


def test_lazy_aux_v2_backfill_handles_self_loop_and_blank_contributors(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0000961",
        contributor="synth_alice",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "rna",
                "object_id": SYNTH_GENE_A,
                "object_label": "SYNTH_GENE_A",
                "predicate": "associated_with",
                "direction": "not_stated",
            }
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    seed_map, seed_fts = _full_rebuild(tmp_path / "ref", papers_root, views, reg, build_commit="bbb0001")

    # Inject a NULL and blank contributor row to simulate legacy DB state.
    conn = sqlite3.connect(seed_map)
    try:
        conn.execute(
            "INSERT INTO papers(paper_id, title, retracted, contributor_handle, claim_count) "
            "VALUES ('PMC_NULL', 'Null contrib', 0, NULL, 1), ('PMC_BLANK', 'Blank contrib', 0, '   ', 2)"
        )
        conn.commit()
    finally:
        conn.close()

    # Strip _fts_incremental_meta from seed_fts to verify one-time migration path.
    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    db.seed_from_existing(seed_map, seed_commit="bbb0001", src_fts_db=None)

    # Confirm lazy backfill recorded aux_v2 and excluded NULL/blank contributors and deduplicated self-loop.
    assert _rows(inc_map, "SELECT value FROM _incremental_meta WHERE key = 'aux_v2'") == [{"value": "1"}]
    assert _rows(inc_map, "SELECT * FROM _contributor_stats") == [
        {"contributor_handle": "synth_alice", "paper_count": 1, "claim_count": 1}
    ]
    assert _rows(inc_map, f"SELECT total_refs, non_oq_claims FROM _node_paper_counts WHERE node_id = 'rna:{SYNTH_GENE_A}'") == [
        {"total_refs": 1, "non_oq_claims": 1}
    ]

    # Verify _fts_incremental_meta migration when absent on keyed FTS DB.
    fconn = sqlite3.connect(inc_fts)
    try:
        fconn.execute("DROP TABLE _fts_incremental_meta")
        fconn.commit()
    finally:
        fconn.close()

    e2 = _write_entry(
        papers_root,
        "PMC0000962",
        contributor="synth_bob",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_B,
                "subject_label": "SYNTH_GENE_B",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "increase",
            }
        ],
    )
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="bbb0002",
        built_at=BUILT_AT,
    )
    assert res["fts_mode"] == "incremental"
    im = _rows(inc_fts, "SELECT keyed_version, doc_count FROM _fts_incremental_meta")[0]
    n_docs = _rows(inc_fts, "SELECT COUNT(*) AS n FROM search_docs")[0]["n"]
    n_keys = _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_keys")[0]["n"]
    assert im == {"keyed_version": 1, "doc_count": n_docs}
    assert n_keys == n_docs


def test_snapshot_link_in_place_without_sha256(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0000971",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "increase",
            }
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    db.bootstrap_streaming(papers_root, registry=reg, build_commit="ccc0001", built_at=BUILT_AT, views_dir=views)

    # Switch both DBs to WAL mode and keep open/write so sidecars are exercised.
    for p in (inc_map, inc_fts):
        conn = sqlite3.connect(p)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.commit()
        finally:
            conn.close()

    snap_dir = tmp_path / "snap"
    snap_dir.mkdir()
    stale_sha = snap_dir / MAP_SQLITE_SHA256_FILENAME
    stale_sha.write_text("stale\n", encoding="utf-8")

    snap = db.snapshot_for_release(snap_dir, link_in_place=True, compute_sha256=False)
    dst_map = snap_dir / MAP_SQLITE_FILENAME
    dst_fts = snap_dir / FTS_DB_FILENAME
    assert snap["sha256"] is None
    assert snap["sha256_path"] is None
    assert not stale_sha.exists()
    assert os.stat(dst_map).st_ino == os.stat(inc_map).st_ino
    assert os.stat(dst_fts).st_ino == os.stat(inc_fts).st_ino
    for p in (inc_map, inc_fts, dst_map, dst_fts):
        assert not Path(f"{p}-wal").exists()
        assert not Path(f"{p}-shm").exists()
        conn = sqlite3.connect(p)
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"
        finally:
            conn.close()
    assert snap["health"] == read_health_payload(dst_map)
    assert snap["fts"] == validate_fts_db(dst_fts, expected_commit="ccc0001")

    # Re-running onto the same hardlinked targets must leave no temporary .link files.
    snap2 = db.snapshot_for_release(snap_dir, link_in_place=True, compute_sha256=False)
    assert snap2["sha256"] is None
    assert [p.name for p in snap_dir.iterdir() if p.name.endswith(".link")] == []


def test_build_fts_with_keys_forwards_include_doc_keys(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0000981",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_kind": "disease",
                "object_id": DISEASE,
                "object_label": "synthetic fixture condition A",
                "predicate": "differs_between",
                "direction": "increase",
            }
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    ref_map, _ = _full_rebuild(tmp_path / "ref", papers_root, views, reg, build_commit="ddd0001")
    seen_kwargs: list[dict[str, Any]] = []
    real_build = isdb.build_fts_index

    def _wrapped_build(
        map_db_path: str | Path,
        out_fts_path: str | Path,
        *,
        concepts_dir: str | Path | None = None,
        include_doc_keys: bool = False,
    ) -> dict[str, Any]:
        seen_kwargs.append({"include_doc_keys": include_doc_keys})
        return real_build(
            map_db_path,
            out_fts_path,
            concepts_dir=concepts_dir,
            include_doc_keys=include_doc_keys,
        )

    monkeypatch.setattr(isdb, "build_fts_index", _wrapped_build)
    out_fts = tmp_path / FTS_DB_FILENAME
    isdb._build_fts_with_keys(ref_map, out_fts, concepts_dir=REPO_ROOT / "concepts")
    assert seen_kwargs == [{"include_doc_keys": True}]
    im = _rows(out_fts, "SELECT keyed_version, doc_count FROM _fts_incremental_meta")[0]
    n_docs = _rows(out_fts, "SELECT COUNT(*) AS n FROM search_docs")[0]["n"]
    n_keys = _rows(out_fts, "SELECT COUNT(*) AS n FROM _fts_doc_keys")[0]["n"]
    assert im == {"keyed_version": 1, "doc_count": n_docs}
    assert n_keys == n_docs
