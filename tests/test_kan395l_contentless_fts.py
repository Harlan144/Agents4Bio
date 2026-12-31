"""Tests for contentless-delete FTS5 index (KAN-395L Lane 1)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.map_sqlite import MAP_SQLITE_FILENAME, _create_schema  # noqa: E402
from a4b.server import fts as fts_mod  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    API_VERSION,
    FTS_DB_FILENAME,
    build_fts_index,
    query_fts_search,
    quote_fts5_query,
    validate_fts_db,
)

BUILD_COMMIT = "24b0178"
BUILT_AT = "2026-12-31T00:00:00Z"


def _build_fixture_map_db(db_path: Path) -> None:
    """Create a synthetic `a4b_map.sqlite` exercising ontology IDs, hyphens, and BM25 ranking."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        conn.execute("PRAGMA journal_mode = DELETE")

        nodes = [
            (
                "gene:ENSG00000157764",
                "ENSG00000157764",
                "BRAF",
                "gene",
                "Gene",
                "ENSEMBL",
                "NCBITaxon:9606",
                1,
                3,
                2,
                "hgnc",
                "gene",
            ),
            (
                "disease:MONDO:0005061",
                "MONDO:0005061",
                "non-small-cell lung adenocarcinoma",
                "disease",
                "Disease",
                "MONDO",
                "NCBITaxon:9606",
                1,
                4,
                2,
                "mondo",
                "disease",
            ),
            (
                "disease:MONDO:0009999",
                "MONDO:0009999",
                "small-cell carcinoma",
                "disease",
                "Disease",
                "MONDO",
                "NCBITaxon:9606",
                1,
                2,
                1,
                "mondo",
                "disease",
            ),
            (
                "gene:ENSG00000146648",
                "ENSG00000146648",
                "EGFR",
                "gene",
                "Gene",
                "ENSEMBL",
                "NCBITaxon:9606",
                1,
                10,
                5,
                "hgnc",
                "gene",
            ),
        ]
        conn.executemany(
            "INSERT INTO nodes("
            "node_id, registry_id, label, kind, kind_label, namespace, taxon, has_registry_id, "
            "claim_count, paper_count, registry_source, registry_type"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            nodes,
        )

        conn.executemany(
            "INSERT INTO papers(paper_id, title, year, retracted, claim_count) VALUES (?, ?, ?, ?, ?)",
            [
                ("PMC0002001", "Synthetic study 1", 2024, 0, 1),
                ("PMC0002002", "Synthetic study 2", 2025, 0, 1),
            ],
        )

        link_key = json.dumps(
            ["associated_with", [{"node": "gene:ENSG00000146648"}, {"node": "disease:MONDO:0005061"}], False, None, []],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        conn.execute(
            "INSERT INTO links("
            "link_id, link_key, source_id, target_id, directed, predicate_family, predicate_family_label, "
            "status, direction_consensus, directions_agree, directions_json, independence_rule, claim_count, "
            "paper_count, supporting_papers, context_json"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                1,
                link_key,
                "gene:ENSG00000146648",
                "disease:MONDO:0005061",
                0,
                "associated_with",
                "associated with",
                "edge",
                "increase",
                1,
                json.dumps(["increase"]),
                "shared_dataset_excluded",
                2,
                2,
                json.dumps(["PMC0002001", "PMC0002002"]),
                json.dumps({}),
            ),
        )
        conn.executemany(
            "INSERT INTO claims("
            "claim_id, paper_id, claim_kind, claim_type, subject_id, predicate, predicate_label, "
            "predicate_family, direction, direction_label, object_id, significance_label, link_key, "
            "context_json, dataset_ids_json, evidence_summary, verification_status, verification_status_label"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "PMC0002001.c1",
                    "PMC0002001",
                    "biology",
                    "association",
                    "gene:ENSG00000146648",
                    "associated_with",
                    "associated with",
                    "associated_with",
                    "increase",
                    "positive",
                    "disease:MONDO:0005061",
                    "FDR < 0.05",
                    link_key,
                    json.dumps({}),
                    json.dumps(["GSE2001"]),
                    None,
                    "verified",
                    "Verified",
                ),
                (
                    "PMC0002002.c1",
                    "PMC0002002",
                    "biology",
                    "association",
                    "gene:ENSG00000146648",
                    "associated_with",
                    "associated with",
                    "associated_with",
                    "increase",
                    "positive",
                    "disease:MONDO:0005061",
                    "FDR < 0.01",
                    link_key,
                    json.dumps({}),
                    json.dumps(["GSE2002"]),
                    None,
                    "verified",
                    "Verified",
                ),
            ],
        )
        conn.execute(
            "INSERT INTO meta("
            "schema_version, built_at, build_commit, paper_count, claim_count, node_count, "
            "link_count, edge_count, single_claim_link_count, method_performance_claim_count, "
            "open_targets_row_count, license"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("1", BUILT_AT, BUILD_COMMIT, 2, 2, len(nodes), 1, 1, 0, 0, 0, "CC-BY-4.0"),
        )
        conn.commit()
    finally:
        conn.close()


def test_build_fts_rejects_old_sqlite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)
    out_fts = tmp_path / FTS_DB_FILENAME

    proxy = SimpleNamespace(
        sqlite_version_info=(3, 42, 0),
        sqlite_version="3.42.0",
    )
    monkeypatch.setattr(fts_mod, "sqlite3", proxy)
    with pytest.raises(RuntimeError, match="3\\.43\\.0"):
        build_fts_index(map_db, out_fts)
    assert not out_fts.exists()


def test_contentless_schema_integrity_and_no_redundant_index(tmp_path: Path) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)
    out_fts = tmp_path / FTS_DB_FILENAME

    res = build_fts_index(map_db, out_fts, include_doc_keys=True)
    assert res["node_count"] == 4
    assert res["link_count"] == 1

    meta = validate_fts_db(out_fts, expected_commit=BUILD_COMMIT)
    assert meta == {
        "schema_version": API_VERSION,
        "build_commit": BUILD_COMMIT,
        "built_at": BUILT_AT,
        "node_count": 4,
        "link_count": 1,
    }

    conn = sqlite3.connect(out_fts)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "search_fts_content" not in tables
        assert {"search_fts", "search_fts_data", "search_fts_idx", "search_fts_docsize", "search_fts_config"} <= tables

        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_fts_doc_keys_doc" not in indexes
        assert any(idx.startswith("sqlite_autoindex__fts_doc_keys_") for idx in indexes)

        ddl = str(
            conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='search_fts'").fetchone()[0]
        )
        assert "content=''" in ddl
        assert "contentless_delete=1" in ddl
        assert "tokenize='unicode61'" in ddl
        assert "detail=" not in ddl.lower()
        assert "columnsize=0" not in ddl.lower().replace(" ", "")

        # Contentless rows return NULL for stored text columns on direct SELECT.
        row = conn.execute("SELECT title_text, meta_text FROM search_fts LIMIT 1").fetchone()
        assert row == (None, None)

        conn.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
    finally:
        conn.close()


def test_bm25_weights_and_ranking(tmp_path: Path) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)
    out_fts = tmp_path / FTS_DB_FILENAME
    build_fts_index(map_db, out_fts, include_doc_keys=True)

    # Add two synthetic FTS documents sharing "ZNF999": one in title_text, one only in meta_text.
    conn = sqlite3.connect(out_fts)
    try:
        conn.execute(
            "INSERT INTO search_docs VALUES (100, 'node', 'gene', NULL, 'gene', '', 1, ?)",
            (json.dumps({"node_id": "gene:meta_only", "label": "META_ONLY"}),),
        )
        conn.execute(
            "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (100, 'other marker', 'ZNF999 target pathway')"
        )
        conn.execute(
            "INSERT INTO search_docs VALUES (101, 'node', 'gene', NULL, 'gene', '', 1, ?)",
            (json.dumps({"node_id": "gene:title_hit", "label": "TITLE_HIT"}),),
        )
        conn.execute(
            "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (101, 'ZNF999', 'gene marker')"
        )
        conn.commit()

        ranked = conn.execute(
            "SELECT rowid, bm25(search_fts, 4.0, 1.0) AS score "
            "FROM search_fts WHERE search_fts MATCH ? "
            "ORDER BY score, rowid ASC",
            (quote_fts5_query("ZNF999"),),
        ).fetchall()
        assert [r[0] for r in ranked] == [101, 100]
        assert all(math.isfinite(r[1]) and r[1] < 0.0 for r in ranked)
        assert ranked[0][1] < ranked[1][1]
    finally:
        conn.close()

    res = query_fts_search(out_fts, q="ZNF999", kind="node", page=1)
    assert res["total"] == 2
    assert [n["node_id"] for n in res["nodes"]] == ["gene:title_hit", "gene:meta_only"]


def test_quote_fts5_query_special_chars_and_phrases(tmp_path: Path) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)
    out_fts = tmp_path / FTS_DB_FILENAME
    build_fts_index(map_db, out_fts, include_doc_keys=True)

    colon_res = query_fts_search(out_fts, q="MONDO:0005061", kind="node", page=1)
    assert colon_res["total"] == 1
    assert colon_res["nodes"][0]["registry_id"] == "MONDO:0005061"

    colon_link_res = query_fts_search(out_fts, q="MONDO:0005061", kind="link", page=1)
    assert colon_link_res["total"] == 1
    assert colon_link_res["links"][0]["tk"] == "MONDO:0005061"

    hyphen_res = query_fts_search(out_fts, q="non-small-cell", kind="node", page=1)
    assert hyphen_res["total"] == 1
    assert hyphen_res["nodes"][0]["registry_id"] == "MONDO:0005061"

    phrase_res = query_fts_search(out_fts, q="non-small-cell lung adenocarcinoma", kind="node", page=1)
    assert phrase_res["total"] == 1
    assert phrase_res["nodes"][0]["registry_id"] == "MONDO:0005061"

    # Unmatched colon-separated ontology ID returns zero hits cleanly.
    miss_res = query_fts_search(out_fts, q="MONDO:0001234", kind="all", page=1)
    assert miss_res["total"] == 0


def test_delete_reinsert_and_integrity_check(tmp_path: Path) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)
    out_fts = tmp_path / FTS_DB_FILENAME
    build_fts_index(map_db, out_fts, include_doc_keys=True)

    conn = sqlite3.connect(out_fts)
    try:
        braf_doc_id = int(
            conn.execute(
                "SELECT doc_id FROM _fts_doc_keys WHERE item_type = 'node' AND item_key = 'gene:ENSG00000157764'"
            ).fetchone()[0]
        )
        egfr_doc_id = int(
            conn.execute(
                "SELECT doc_id FROM _fts_doc_keys WHERE item_type = 'node' AND item_key = 'gene:ENSG00000146648'"
            ).fetchone()[0]
        )
        assert conn.execute(
            "SELECT rowid FROM search_fts WHERE search_fts MATCH ?",
            (quote_fts5_query("BRAF"),),
        ).fetchall() == [(braf_doc_id,)]

        conn.execute(
            "DELETE FROM search_fts WHERE rowid IN (?, ?)",
            (braf_doc_id, egfr_doc_id),
        )
        assert conn.execute(
            "SELECT rowid FROM search_fts WHERE search_fts MATCH ?",
            (quote_fts5_query("BRAF"),),
        ).fetchall() == []
        # Surviving node remains searchable.
        assert conn.execute(
            "SELECT rowid FROM search_fts WHERE search_fts MATCH ?",
            (quote_fts5_query("non-small-cell"),),
        ).fetchall() != []

        conn.execute(
            "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (?, ?, ?)",
            (braf_doc_id, "BRAF V600E", "kinase oncogene"),
        )
        conn.execute(
            "INSERT INTO search_fts(rowid, title_text, meta_text) VALUES (?, ?, ?)",
            (egfr_doc_id, "ERBB1 EGFR", "receptor tyrosine kinase"),
        )
        conn.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
        conn.commit()
    finally:
        conn.close()

    meta = validate_fts_db(out_fts, expected_commit=BUILD_COMMIT)
    assert meta["node_count"] == 4

    v600e_res = query_fts_search(out_fts, q="V600E", kind="node", page=1)
    assert v600e_res["total"] == 1
    assert v600e_res["nodes"][0]["node_id"] == "gene:ENSG00000157764"

    erbb1_res = query_fts_search(out_fts, q="ERBB1", kind="node", page=1)
    assert erbb1_res["total"] == 1
    assert erbb1_res["nodes"][0]["node_id"] == "gene:ENSG00000146648"
