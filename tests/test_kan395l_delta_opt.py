"""KAN-395L Lane 2: composite indexes, zero-rewrite delta skips, FTS doc hashes, and parity."""

from __future__ import annotations

import json
from pathlib import Path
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
    _create_schema,
    build_map_sqlite_release,
)
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    FTS_DB_FILENAME,
    build_fts_index,
    query_fts_search,
    validate_fts_db,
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
BUILT_AT = "2026-12-31T00:00:00Z"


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
    out = tmp_path_factory.mktemp("kan395l_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_entry(
    papers_root: Path,
    paper_id: str,
    *,
    claims_spec: list[dict[str, Any]],
    contributor: str = "synth_alice",
    title: str | None = None,
    year: int = 2026,
    dataset_id: str | None = None,
    strain: str | None = None,
    anatomy_id: str = "UBERON:0002113",
    anatomy_label: str = "kidney",
    retracted: bool = False,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.4", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/synth.{paper_id.lower()}",
        "title": title or f"Synthetic study for {paper_id}",
        "year": year,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": retracted,
        "provenance": {
            "contributor": contributor,
            "agent": "synth-pipeline",
            "model": "synth-model",
        },
    }
    ctx: dict[str, Any] = {
        "context_id": "ctx1",
        "taxon": HUMAN,
        "anatomy": [{"kind": "anatomy", "label": anatomy_label, "id": anatomy_id}],
        "cell_type": [],
        "model_system": "human_in_vivo",
        "sex": "not_reported",
        "age_or_stage": "not_reported",
    }
    if strain is not None:
        ctx["strain_or_population"] = strain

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
            "id": spec.get("subject_id", SYNTH_GENE_A),
        }
        obj: dict[str, Any] = {
            "kind": spec.get("object_kind", "disease"),
            "label": spec.get("object_label", "synthetic fixture condition A"),
            "id": spec.get("object_id", DISEASE),
        }
        claims.append(
            {
                "claim_id": spec.get("claim_id", f"c{idx:02d}"),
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

    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": [ctx], "experiments": [exp]}, sort_keys=False),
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


def _normalize_links(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["link_key"]: {k: v for k, v in r.items() if k != "link_id"} for r in rows}


def _normalize_search(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "total": payload["total"],
        "links": sorted(payload["links"], key=lambda x: (x["source_id"], x["s"], x["t"], x["p"], x["st"], x["d"])),
        "nodes": sorted(payload["nodes"], key=lambda x: x["node_id"]),
    }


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


def _assert_full_parity(
    inc_map: Path,
    inc_fts: Path,
    ref_map: Path,
    ref_fts: Path,
    *,
    queries: list[tuple[str, str]],
) -> None:
    inc_meta = _rows(inc_map, "SELECT * FROM meta")[0]
    ref_meta = _rows(ref_map, "SELECT * FROM meta")[0]
    assert inc_meta == ref_meta

    for table, order in (
        ("papers", "paper_id"),
        ("claims", "claim_id"),
        ("claim_diseases", "claim_id, disease_id"),
        ("method_performance_claims", "claim_id"),
        ("open_targets_derived", "row_id"),
        ("nodes", "node_id"),
        ("two_paper_edges", "edge_key"),
    ):
        assert _rows(inc_map, f"SELECT * FROM {table} ORDER BY {order}") == _rows(
            ref_map, f"SELECT * FROM {table} ORDER BY {order}"
        ), f"mismatch in {table}"

    assert _normalize_links(_rows(inc_map, "SELECT * FROM links")) == _normalize_links(
        _rows(ref_map, "SELECT * FROM links")
    )

    ref_contrib = _rows(
        ref_map,
        "SELECT contributor_handle, COUNT(*) AS paper_count, COALESCE(SUM(claim_count), 0) AS claim_count "
        "FROM papers WHERE contributor_handle IS NOT NULL AND TRIM(contributor_handle) != '' "
        "GROUP BY contributor_handle "
        "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC",
    )
    assert _rows(
        inc_map,
        "SELECT contributor_handle, paper_count, claim_count FROM _contributor_stats "
        "ORDER BY paper_count DESC, claim_count DESC, contributor_handle ASC",
    ) == ref_contrib

    ref_npc = _rows(
        ref_map,
        "SELECT node_id, paper_id, COUNT(*) AS total_refs, "
        "SUM(CASE WHEN claim_type != 'open_question' THEN 1 ELSE 0 END) AS non_oq_claims "
        "FROM (SELECT subject_id AS node_id, paper_id, claim_id, claim_type FROM claims "
        "UNION SELECT object_id AS node_id, paper_id, claim_id, claim_type FROM claims) "
        "GROUP BY node_id, paper_id ORDER BY node_id, paper_id",
    )
    assert _rows(
        inc_map,
        "SELECT node_id, paper_id, total_refs, non_oq_claims FROM _node_paper_counts "
        "ORDER BY node_id, paper_id",
    ) == ref_npc

    assert validate_fts_db(inc_fts, expected_commit=inc_meta["build_commit"]) == validate_fts_db(
        ref_fts, expected_commit=ref_meta["build_commit"]
    )
    for q, kind in queries:
        assert _normalize_search(query_fts_search(inc_fts, q=q, kind=kind, page=1)) == _normalize_search(
            query_fts_search(ref_fts, q=q, kind=kind, page=1)
        )

    n_docs = _rows(inc_fts, "SELECT COUNT(*) AS n FROM search_docs")[0]["n"]
    n_keys = _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_keys")[0]["n"]
    im = _rows(inc_fts, "SELECT keyed_version, doc_count FROM _fts_incremental_meta")[0]
    assert im == {"keyed_version": 1, "doc_count": n_docs}
    assert n_keys == n_docs
    # Every row in _fts_doc_hashes must correspond to an existing doc_id.
    orphan_hashes = _rows(
        inc_fts,
        "SELECT h.doc_id FROM _fts_doc_hashes h LEFT JOIN search_docs d ON d.doc_id = h.doc_id "
        "WHERE d.doc_id IS NULL",
    )
    assert orphan_hashes == []


def test_composite_indexes_query_plans_and_aux_v3_migration() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        _create_schema(conn)
        idx_names = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {
            "idx_links_src_fam_tgt",
            "idx_two_paper_edges_src_fam_tgt",
            "idx_claims_link_key_cid",
        }.issubset(idx_names)

        # Single pair_counts query uses covering index.
        plan_single = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM links "
                "WHERE source_id = ? AND predicate_family = ? AND target_id = ?",
                ("a", "b", "c"),
            ).fetchall()
        )
        assert "COVERING INDEX idx_links_src_fam_tgt" in plan_single

        # Chunked pair_counts CTE query uses covering index with zero temp B-tree.
        plan_batch = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN WITH q(s, f, t) AS (VALUES (?,?,?),(?,?,?)) "
                "SELECT q.s, q.f, q.t, "
                "(SELECT COUNT(*) FROM links l "
                "WHERE l.source_id = q.s AND l.predicate_family = q.f AND l.target_id = q.t) "
                "FROM q",
                ("a", "b", "c", "d", "e", "f"),
            ).fetchall()
        )
        assert "COVERING INDEX idx_links_src_fam_tgt" in plan_batch
        assert "USE TEMP B-TREE" not in plan_batch

        # two_paper_edges delete uses composite index.
        plan_tpe = " ".join(
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM two_paper_edges "
                "WHERE source_id = ? AND predicate_family = ? AND target_id = ?",
                ("a", "b", "c"),
            ).fetchall()
        )
        assert "idx_two_paper_edges_src_fam_tgt" in plan_tpe

        # claims reads ordered by claim_id use idx_claims_link_key_cid with zero temp B-tree.
        for sql, params in (
            (
                "EXPLAIN QUERY PLAN SELECT c.*, p.retracted, p.year "
                "FROM claims c JOIN papers p ON p.paper_id = c.paper_id "
                "WHERE c.link_key = ? ORDER BY c.claim_id ASC",
                ("k1",),
            ),
            (
                "EXPLAIN QUERY PLAN SELECT c.*, p.retracted, p.year "
                "FROM claims c JOIN papers p ON p.paper_id = c.paper_id "
                "WHERE c.link_key IN (?,?) ORDER BY c.link_key ASC, c.claim_id ASC",
                ("k1", "k2"),
            ),
        ):
            plan_claims = " ".join(str(r[3]) for r in conn.execute(sql, params).fetchall())
            assert "idx_claims_link_key_cid" in plan_claims
            assert "USE TEMP B-TREE FOR ORDER BY" not in plan_claims
    finally:
        conn.close()

    # Verify aux_v2 -> aux_v3 migration creates the 3 indexes without re-running backfill.
    mig = sqlite3.connect(":memory:")
    try:
        _create_schema(mig)
        for idx in ("idx_links_src_fam_tgt", "idx_two_paper_edges_src_fam_tgt", "idx_claims_link_key_cid"):
            mig.execute(f"DROP INDEX IF EXISTS {idx}")
        isdb._create_incremental_meta_table(mig)
        mig.execute(
            "CREATE TABLE _node_paper_counts (node_id TEXT NOT NULL, paper_id TEXT NOT NULL, "
            "total_refs INTEGER NOT NULL, non_oq_claims INTEGER NOT NULL, PRIMARY KEY (node_id, paper_id))"
        )
        mig.execute(
            "CREATE TABLE _contributor_stats (contributor_handle TEXT PRIMARY KEY, "
            "paper_count INTEGER NOT NULL, claim_count INTEGER NOT NULL)"
        )
        mig.execute("INSERT INTO _contributor_stats VALUES ('sentinel_user', 7, 13)")
        isdb._set_incremental_meta(mig, {"aux_v2": "1"})

        isdb._ensure_incremental_aux_structures(mig)

        idx_names = {
            r[0] for r in mig.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert {
            "idx_links_src_fam_tgt",
            "idx_two_paper_edges_src_fam_tgt",
            "idx_claims_link_key_cid",
        }.issubset(idx_names)
        markers = {
            r[0]: r[1] for r in mig.execute("SELECT key, value FROM _incremental_meta").fetchall()
        }
        assert markers["aux_v2"] == "1"
        assert markers["aux_v3"] == "1"
        # Sentinel proves aux_v2 backfill was NOT re-run during aux_v3 upgrade.
        assert mig.execute("SELECT contributor_handle, paper_count, claim_count FROM _contributor_stats").fetchall() == [
            ("sentinel_user", 7, 13)
        ]
    finally:
        mig.close()


def test_fts_key_table_omits_redundant_doc_index() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        isdb._ensure_fts_key_table(conn)
        idx_names = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
        }
        assert "idx_fts_doc_keys_doc" not in idx_names
    finally:
        conn.close()


def test_zero_rewrite_skips_and_single_fts_open(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0001001",
        contributor="synth_alice",
        dataset_id="GSE400001",
        strain="cohort_alpha",
        claims_spec=[{"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE}],
    )
    assert validate_entry(e1, reg=reg) == []

    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit="c000001",
        built_at=BUILT_AT,
        views_dir=views,
    )

    # First incremental write populates _fts_doc_hashes and sets automerge = 8.
    e2 = _write_entry(
        papers_root,
        "PMC0001002",
        contributor="synth_bob",
        dataset_id="GSE400002",
        strain="cohort_alpha",
        claims_spec=[{"subject_id": SYNTH_GENE_B, "subject_label": "SYNTH_GENE_B", "object_id": DISEASE}],
    )
    assert validate_entry(e2, reg=reg) == []

    fts_opens: list[str] = []
    traced_sql: list[str] = []
    real_connect = isdb.sqlite3.connect

    def tracing_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        db_str = str(database)
        if FTS_DB_FILENAME in db_str:
            fts_opens.append(db_str)
        conn = real_connect(database, *args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(isdb.sqlite3, "connect", tracing_connect)

    res2 = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="c000002",
        built_at=BUILT_AT,
    )
    assert res2["fts_mode"] == "incremental"
    assert len(fts_opens) == 1
    assert _rows(inc_fts, "SELECT v FROM search_fts_config WHERE k = 'automerge'") == [{"v": 8}]
    assert _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_hashes")[0]["n"] >= 2

    # Add a 3rd paper on the SAME link with identical strain:
    # remaining claims context_json is unchanged -> ZERO UPDATE claims!
    # Re-upserting e1 with only a changed title -> ZERO UPDATE links and ZERO FTS DELETE/INSERT!
    _write_entry(
        papers_root,
        "PMC0001001",
        contributor="synth_alice",
        title="Edited title only for PMC0001001",
        dataset_id="GSE400001",
        strain="cohort_alpha",
        claims_spec=[{"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE}],
    )
    fts_opens.clear()
    traced_sql.clear()
    res_noop = db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="c000003",
        built_at=BUILT_AT,
    )
    assert res_noop["fts_mode"] == "incremental"
    assert len(fts_opens) == 1
    assert not any(s.startswith("UPDATE claims SET") for s in traced_sql)
    assert not any(s.startswith("UPDATE links SET") for s in traced_sql)
    assert not any(s.startswith("DELETE FROM search_fts") for s in traced_sql)
    assert not any(s.startswith("INSERT INTO search_fts") for s in traced_sql)
    assert not any(s.startswith("DELETE FROM search_docs") for s in traced_sql)
    assert not any(s.startswith("INSERT INTO search_docs") for s in traced_sql)

    # On contentless search_fts, dropping _fts_doc_hashes cannot read back text;
    # the first delta safely repopulates _fts_doc_hashes and the next delta skips all rewrites.
    fconn = real_connect(inc_fts)
    try:
        fconn.execute("DROP TABLE _fts_doc_hashes")
        fconn.commit()
    finally:
        fconn.close()

    fts_opens.clear()
    traced_sql.clear()
    res_lazy = db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="c000004",
        built_at=BUILT_AT,
    )
    assert res_lazy["fts_mode"] == "incremental"
    assert len(fts_opens) == 1
    assert _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_hashes")[0]["n"] >= 1

    fts_opens.clear()
    traced_sql.clear()
    res_after_repopulate = db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="c000005",
        built_at=BUILT_AT,
    )
    assert res_after_repopulate["fts_mode"] == "incremental"
    assert len(fts_opens) == 1
    assert not any(s.startswith("DELETE FROM search_fts") for s in traced_sql)
    assert not any(s.startswith("INSERT INTO search_fts") for s in traced_sql)
    assert not any(s.startswith("DELETE FROM search_docs") for s in traced_sql)
    assert not any(s.startswith("INSERT INTO search_docs") for s in traced_sql)


def test_full_parity_across_inserts_edits_promotions_demotions_strains_variants_deletes(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True)
    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)

    db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit="d000001",
        built_at=BUILT_AT,
        views_dir=views,
    )

    queries = [
        ("SYNTH_GENE_A", "all"),
        ("SYNTH_GENE_B", "all"),
        ("synthetic fixture condition A", "all"),
        ("", "edge"),
        ("", "claim"),
        ("", "node"),
    ]

    # Step 1: insert paper A (kidney, strain cohort_alpha) and variant on liver.
    e1 = _write_entry(
        papers_root,
        "PMC0001011",
        contributor="synth_alice",
        dataset_id="GSE500001",
        strain="cohort_alpha",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    e1_var = _write_entry(
        papers_root,
        "PMC0001012",
        contributor="synth_alice",
        dataset_id="GSE500002",
        anatomy_id="UBERON:0002107",
        anatomy_label="liver",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"}
        ],
    )
    assert validate_entry(e1, reg=reg) == []
    assert validate_entry(e1_var, reg=reg) == []
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e1, e1_var],
        delete_paper_ids=[],
        registry=reg,
        build_commit="d000002",
        built_at=BUILT_AT,
    )
    assert res["fts_mode"] == "incremental"
    ref_map, ref_fts = _full_rebuild(tmp_path / "ref_s1", papers_root, views, reg, build_commit="d000002")
    _assert_full_parity(inc_map, inc_fts, ref_map, ref_fts, queries=queries)

    # Step 2: insert paper B promoting SYNTH_GENE_A -> DISEASE (kidney) to an edge.
    e2 = _write_entry(
        papers_root,
        "PMC0001013",
        contributor="synth_bob",
        dataset_id="GSE500003",
        strain="cohort_alpha",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"},
            {"subject_id": SYNTH_GENE_B, "subject_label": "SYNTH_GENE_B", "object_id": DISEASE, "direction": "decrease"},
        ],
    )
    assert validate_entry(e2, reg=reg) == []
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="d000003",
        built_at=BUILT_AT,
    )
    assert res["fts_mode"] == "incremental"
    ref_map, ref_fts = _full_rebuild(tmp_path / "ref_s2", papers_root, views, reg, build_commit="d000003")
    _assert_full_parity(inc_map, inc_fts, ref_map, ref_fts, queries=queries)

    # Step 3: edit paper B direction to decrease on SYNTH_GENE_A (disagreeing consensus) and update title.
    _write_entry(
        papers_root,
        "PMC0001013",
        contributor="synth_bob",
        title="Updated direction for PMC0001013",
        dataset_id="GSE500003",
        strain="cohort_alpha",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "decrease"},
            {"subject_id": SYNTH_GENE_B, "subject_label": "SYNTH_GENE_B", "object_id": DISEASE, "direction": "decrease"},
        ],
    )
    assert validate_entry(e2, reg=reg) == []
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="d000004",
        built_at=BUILT_AT,
    )
    assert res["fts_mode"] == "incremental"
    ref_map, ref_fts = _full_rebuild(tmp_path / "ref_s3", papers_root, views, reg, build_commit="d000004")
    _assert_full_parity(inc_map, inc_fts, ref_map, ref_fts, queries=queries)

    # Step 4: delete paper B -> demotes edge back to claim and removes SYNTH_GENE_B node, link, and hash.
    for child in list(e2.iterdir()):
        child.unlink()
    e2.rmdir()
    res = db.apply_paper_delta(
        upsert_paper_dirs=[],
        delete_paper_ids=["PMC0001013"],
        registry=reg,
        build_commit="d000005",
        built_at=BUILT_AT,
    )
    assert res["fts_mode"] == "incremental"
    ref_map, ref_fts = _full_rebuild(tmp_path / "ref_s4", papers_root, views, reg, build_commit="d000005")
    _assert_full_parity(inc_map, inc_fts, ref_map, ref_fts, queries=queries)

    # Step 5: add paper C introducing strain cohort_beta -> propagates merged context_json to existing claim.
    e3 = _write_entry(
        papers_root,
        "PMC0001014",
        contributor="synth_carol",
        dataset_id="GSE500004",
        strain="cohort_beta",
        claims_spec=[
            {"subject_id": SYNTH_GENE_A, "subject_label": "SYNTH_GENE_A", "object_id": DISEASE, "direction": "increase"},
        ],
    )
    assert validate_entry(e3, reg=reg) == []
    res = db.apply_paper_delta(
        upsert_paper_dirs=[e3],
        delete_paper_ids=[],
        registry=reg,
        build_commit="d000006",
        built_at=BUILT_AT,
    )
    assert res["fts_mode"] == "incremental"
    ref_map, ref_fts = _full_rebuild(tmp_path / "ref_s5", papers_root, views, reg, build_commit="d000006")
    _assert_full_parity(inc_map, inc_fts, ref_map, ref_fts, queries=queries)

    c1_ctx_merged = json.loads(
        _rows(inc_map, "SELECT context_json FROM claims WHERE paper_id = 'PMC0001011'")[0]["context_json"]
    )
    assert c1_ctx_merged["strain_or_population"] == ["cohort_alpha", "cohort_beta"]
