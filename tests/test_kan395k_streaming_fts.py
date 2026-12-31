"""Tests for streaming single-pass merge-join `build_fts_index` (KAN-395K)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.map_sqlite import MAP_SQLITE_FILENAME, _create_schema  # noqa: E402
from a4b.server import fts as fts_mod  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    API_VERSION,
    FTS_DB_FILENAME,
    _NodeLabelLookup,
    _PaperYearLookup,
    _build_link_payload,
    build_fts_index,
    open_ro_immutable,
    query_fts_search,
    validate_fts_db,
)

BUILD_COMMIT = "abc1234"
BUILT_AT = "2026-12-30T00:00:00Z"


def _make_variant_link_key(
    *,
    src_id: str,
    tgt_id: str,
    pred_family: str,
    dose_val: float,
    comparator: str | None = None,
    context_tag: str = "a",
) -> str:
    comp: dict[str, object] | None = {"type": "two_group", "comparator": comparator} if comparator else None
    end_src = {"node": src_id, "dose": {"value": dose_val, "unit": "uM"}, "tag": context_tag}
    end_tgt = {"node": tgt_id}
    return json.dumps(
        [pred_family, [end_src, end_tgt], True, comp, []],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _build_fixture_map_db(db_path: Path) -> dict[str, str]:
    """Create a rich synthetic `a4b_map.sqlite` covering merge-join and lookup edge cases."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        conn.execute("PRAGMA journal_mode = DELETE")

        nodes = [
            (
                "gene:ENSG00000141510",
                "ENSG00000141510",
                "TP53",
                "gene",
                "Gene",
                "ENSEMBL",
                "NCBITaxon:9606",
                1,
                5,
                3,
                "hgnc",
                "gene",
            ),
            (
                "protein:ENSG00000141510",
                "ENSG00000141510",
                "TP53 protein",
                "protein",
                "Protein",
                "ENSEMBL",
                "NCBITaxon:9606",
                1,
                2,
                1,
                "hgnc",
                "protein",
            ),
            (
                "gene:ENSG00000135679",
                "ENSG00000135679",
                "MDM2",
                "gene",
                "Gene",
                "ENSEMBL",
                "NCBITaxon:9606",
                1,
                4,
                2,
                "hgnc",
                "gene",
            ),
            (
                "disease:MONDO:0007254",
                "MONDO:0007254",
                "Breast carcinoma",
                "disease",
                "Disease",
                "MONDO",
                None,
                1,
                2,
                2,
                "mondo",
                "disease",
            ),
            (
                "cell_type:CL:0000084",
                "CL:0000084",
                "T cell",
                "cell_type",
                "Cell type",
                "CL",
                None,
                1,
                1,
                1,
                "cl",
                "cell_type",
            ),
            (
                "concept:CONCEPT:SYNTHETIC_LETHALITY",
                "CONCEPT:SYNTHETIC_LETHALITY",
                "Synthetic lethality",
                "concept",
                "Concept",
                "CONCEPT",
                None,
                1,
                1,
                1,
                "concepts",
                "concept",
            ),
            (
                "other:unresolved_marker",
                None,
                "Unresolved marker",
                "other",
                "Other",
                None,
                None,
                0,
                1,
                1,
                None,
                None,
            ),
            (
                "other:empty_label",
                "EMPTY:1",
                "",
                "other",
                "Other",
                None,
                None,
                1,
                0,
                0,
                None,
                None,
            ),
        ]
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            nodes,
        )

        papers = [
            ("PMC0001001", "Paper One", "Nature", 2024, None, None, "PMC0001001", None, "v0.3", "oa", "CC-BY", 0, None, None, 3, "2026-01-01"),
            ("PMC0001002", "Paper Two", "Science", None, None, None, "PMC0001002", None, "v0.3", "oa", "CC-BY", 0, None, None, 2, "2026-01-02"),
            ("PMC0001003", "Paper Three", "Cell", 2025, None, None, "PMC0001003", None, "v0.3", "oa", "CC-BY", 0, None, None, 1, "2026-01-03"),
        ]
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            papers,
        )

        # Link keys are deliberately inserted out of link_key sort order relative to link_id.
        k_edge = "m_edge_tp53_mdm2"
        k_zero_claims = "c_zero_claims"
        k_undir = "y_undirected_concept"
        k_var_high = _make_variant_link_key(
            src_id="gene:ENSG00000141510",
            tgt_id="gene:ENSG00000135679",
            pred_family="inhibits",
            dose_val=20,
            comparator="vehicle",
            context_tag="b",
        )
        k_var_low = _make_variant_link_key(
            src_id="gene:ENSG00000141510",
            tgt_id="gene:ENSG00000135679",
            pred_family="inhibits",
            dose_val=5,
            comparator=None,
            context_tag="a",
        )

        links = [
            (
                10,
                k_undir,
                "gene:ENSG00000141510",
                "concept:CONCEPT:SYNTHETIC_LETHALITY",
                0,
                "associated_with",
                "associated with",
                "claim",
                "increase",
                1,
                json.dumps(["increase"]),
                "independent_groups",
                1,
                1,
                json.dumps(["PMC0001001"]),
                json.dumps({"disease": "MONDO:0007254"}),
            ),
            (
                20,
                k_var_high,
                "gene:ENSG00000141510",
                "gene:ENSG00000135679",
                1,
                "inhibits",
                "inhibits",
                "claim",
                "decrease",
                1,
                json.dumps(["decrease"]),
                "independent_groups",
                1,
                1,
                json.dumps(["PMC0001002"]),
                json.dumps({"cell_type": "cell_type:CL:0000084"}),
            ),
            (
                30,
                k_edge,
                "gene:ENSG00000141510",
                "gene:ENSG00000135679",
                1,
                "activates",
                "activates",
                "edge",
                "increase",
                1,
                json.dumps(["increase"]),
                "independent_groups",
                4,
                3,
                json.dumps(["PMC0001001", "PMC0001002", "PMC0001003"]),
                json.dumps(
                    {
                        "disease": "MONDO:0007254",
                        "cell_type": "cell_type:CL:0000084",
                        "taxon": "NCBITaxon:9606",
                    }
                ),
            ),
            (
                40,
                k_zero_claims,
                "gene:ENSG00000135679",
                "other:unresolved_marker",
                1,
                "regulates",
                "regulates",
                "claim",
                "increase",
                1,
                json.dumps(["increase"]),
                "single_paper",
                0,
                1,
                json.dumps(["PMC0001001"]),
                json.dumps({}),
            ),
            (
                50,
                k_var_low,
                "gene:ENSG00000141510",
                "gene:ENSG00000135679",
                1,
                "inhibits",
                "inhibits",
                "claim",
                "decrease",
                1,
                json.dumps(["decrease"]),
                "single_paper",
                1,
                1,
                json.dumps(["PMC0001001"]),
                json.dumps({"disease": "disease:MONDO:0007254"}),
            ),
        ]
        conn.executemany(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            links,
        )

        # Insert claims out of order, including orphans before/between/after link keys.
        claims = [
            # Orphan before all link keys
            ("PMC0001001.c00", "PMC0001001", "000_before_all_links", "orphan_before", "increase", "an increase", "p < 0.01", json.dumps(["GSE000"])),
            # Orphan sorting between k_var_high / k_zero_claims / k_edge
            ("PMC0001001.c01", "PMC0001001", "g_between_links", "orphan_between", "decrease", "a decrease", "p < 0.05", json.dumps(["GSE001"])),
            # Orphan sorting after all link keys
            ("PMC0001001.c99", "PMC0001001", "zzz_after_all_links", "orphan_after", "null", "no change", "ns", json.dumps(["GSE999"])),
            # k_edge claims inserted reversed relative to claim_id ASC
            ("PMC0001001.c30", "PMC0001001", k_edge, "activates", "increase", "an increase", "p < 0.001", json.dumps(["GSE103", "GSE104"])),
            ("PMC0001001.c10", "PMC0001001", k_edge, "activates", "increase", "an increase", "p < 0.01", json.dumps(["GSE101", "GSE102"])),
            ("PMC0001001.c20", "PMC0001001", k_edge, "activates", "increase", "an increase", "p < 0.02", json.dumps(["GSE102", "GSE105"])),
            ("PMC0001002.c10", "PMC0001002", k_edge, "activates", "increase", "an increase", "p < 0.05", json.dumps(["GSE201"])),
            ("PMC0001003.c10", "PMC0001003", k_edge, "activates", "increase", "an increase", "p < 0.05", json.dumps(["GSE301"])),
            # Variant links
            ("PMC0001002.c20", "PMC0001002", k_var_high, "inhibits", "decrease", "a decrease", "p < 0.01", json.dumps(["GSE202"])),
            ("PMC0001001.c40", "PMC0001001", k_var_low, "inhibits", "decrease", "a decrease", "p < 0.05", json.dumps(["GSE106"])),
            # Undirected link
            ("PMC0001001.c50", "PMC0001001", k_undir, "associated_with", "increase", "an increase", "p < 0.01", json.dumps(["GSE107"])),
        ]
        for cl in claims:
            conn.execute(
                "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cl[0],
                    cl[1],
                    "experimental",
                    "entity_pair",
                    "gene:ENSG00000141510",
                    cl[3],
                    cl[3],
                    cl[3],
                    cl[4],
                    cl[5],
                    "gene:ENSG00000135679",
                    "sig",
                    cl[6],
                    cl[2],
                    "NCBITaxon:9606",
                    None,
                    None,
                    None,
                    "{}",
                    cl[7],
                    None,
                    "unverified",
                    "Unverified",
                    None,
                    None,
                    None,
                ),
            )

        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "0.3",
                BUILT_AT,
                BUILD_COMMIT,
                len(papers),
                len(claims),
                len(nodes),
                len(links),
                1,
                4,
                0,
                0,
                "CC0",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "k_edge": k_edge,
        "k_zero_claims": k_zero_claims,
        "k_undir": k_undir,
        "k_var_high": k_var_high,
        "k_var_low": k_var_low,
    }


def _reference_link_payloads(map_db: Path) -> dict[str, tuple[dict, str, str]]:
    """Compute reference payloads in memory to check exact streaming parity."""
    conn = open_ro_immutable(map_db)
    try:
        nodes = conn.execute("SELECT * FROM nodes ORDER BY node_id").fetchall()
        links = conn.execute("SELECT * FROM links ORDER BY link_key ASC, link_id ASC").fetchall()
        papers = conn.execute("SELECT paper_id, year FROM papers").fetchall()
        claims = conn.execute(
            "SELECT claim_id, paper_id, link_key, predicate_label, direction, "
            "direction_label, significance_label, dataset_ids_json "
            "FROM claims ORDER BY claim_id"
        ).fetchall()
    finally:
        conn.close()

    nodes_by_id = {str(r["node_id"]): r for r in nodes}
    labels_by_id: dict[str, str] = {}
    for r in nodes:
        lbl = str(r["label"] or "")
        labels_by_id[str(r["node_id"])] = lbl
        if r["registry_id"]:
            labels_by_id[str(r["registry_id"])] = lbl
    paper_years = {str(r["paper_id"]): r["year"] for r in papers}
    claims_by_link: dict[str, list[sqlite3.Row]] = {}
    for cl in claims:
        claims_by_link.setdefault(str(cl["link_key"]), []).append(cl)
    pair_counts: dict[tuple[str, str, str], int] = {}
    for lk in links:
        pk = (str(lk["source_id"]), str(lk["predicate_family"]), str(lk["target_id"]))
        pair_counts[pk] = pair_counts.get(pk, 0) + 1

    out: dict[str, tuple[dict, str, str]] = {}
    for lk in links:
        pk = (str(lk["source_id"]), str(lk["predicate_family"]), str(lk["target_id"]))
        out[str(lk["link_key"])] = _build_link_payload(
            lk,
            nodes_by_id[str(lk["source_id"])],
            nodes_by_id[str(lk["target_id"])],
            claims_by_link.get(str(lk["link_key"]), []),
            paper_years,
            labels_by_id,
            has_variants=pair_counts[pk] > 1,
        )
    return out


def _dump_table(db_path: Path, sql: str) -> list[tuple]:
    conn = sqlite3.connect(db_path)
    try:
        return list(conn.execute(sql).fetchall())
    finally:
        conn.close()


def test_streaming_fts_payload_and_search_parity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    keys = _build_fixture_map_db(map_db)
    ref_links = _reference_link_payloads(map_db)

    fts_plain = tmp_path / "plain" / FTS_DB_FILENAME
    fts_keyed = tmp_path / "keyed" / FTS_DB_FILENAME
    fts_batched = tmp_path / "batched" / FTS_DB_FILENAME

    res_plain = build_fts_index(map_db, fts_plain, concepts_dir=REPO_ROOT / "concepts")
    res_keyed = build_fts_index(
        map_db, fts_keyed, concepts_dir=REPO_ROOT / "concepts", include_doc_keys=True
    )

    monkeypatch.setattr(fts_mod, "_FTS_STREAM_BATCH", 2)
    res_batched = build_fts_index(
        map_db, fts_batched, concepts_dir=REPO_ROOT / "concepts", include_doc_keys=True
    )

    assert res_plain["node_count"] == 8
    assert res_plain["link_count"] == 5
    assert res_keyed["node_count"] == 8
    assert res_keyed["link_count"] == 5
    assert res_batched["node_count"] == 8
    assert res_batched["link_count"] == 5

    # Validate both plain and keyed DBs with validate_fts_db.
    for path in (fts_plain, fts_keyed, fts_batched):
        meta = validate_fts_db(path, expected_commit=BUILD_COMMIT)
        assert meta == {
            "schema_version": API_VERSION,
            "build_commit": BUILD_COMMIT,
            "built_at": BUILT_AT,
            "node_count": 8,
            "link_count": 5,
        }
        with pytest.raises(ValueError, match="build_commit mismatch"):
            validate_fts_db(path, expected_commit="deadbee")

    # Exact row parity across plain, keyed, and small-batch builds.
    docs_sql = "SELECT doc_id, item_type, subtype, directed, node_kind, status, rank_score, payload_json FROM search_docs ORDER BY doc_id"
    fts_rowid_sql = "SELECT rowid FROM search_fts ORDER BY rowid"
    fts_docsize_sql = "SELECT id, sz FROM search_fts_docsize ORDER BY id"
    assert _dump_table(fts_plain, docs_sql) == _dump_table(fts_keyed, docs_sql)
    assert _dump_table(fts_plain, docs_sql) == _dump_table(fts_batched, docs_sql)
    assert _dump_table(fts_plain, fts_rowid_sql) == _dump_table(fts_keyed, fts_rowid_sql)
    assert _dump_table(fts_plain, fts_rowid_sql) == _dump_table(fts_batched, fts_rowid_sql)
    assert _dump_table(fts_plain, fts_docsize_sql) == _dump_table(fts_keyed, fts_docsize_sql)
    assert _dump_table(fts_plain, fts_docsize_sql) == _dump_table(fts_batched, fts_docsize_sql)

    # Verify exact payload parity and contentless FTS indexing against in-memory reference.
    conn = sqlite3.connect(fts_keyed)
    try:
        rows = conn.execute(
            "SELECT k.item_type, k.item_key, k.doc_id, d.payload_json, f.title_text, f.meta_text "
            "FROM _fts_doc_keys k "
            "JOIN search_docs d ON d.doc_id = k.doc_id "
            "JOIN search_fts f ON f.rowid = k.doc_id "
            "WHERE k.item_type = 'link'"
        ).fetchall()
        assert len(rows) == len(ref_links)
        for _, lk, doc_id, payload_json, title_text, meta_text in rows:
            expected_rec, expected_title, expected_meta = ref_links[lk]
            assert json.loads(payload_json) == expected_rec
            assert title_text is None
            assert meta_text is None
            if expected_title:
                title_expr = fts_mod.quote_fts5_query(expected_title)
                hit_ids = {
                    int(r[0])
                    for r in conn.execute(
                        "SELECT rowid FROM search_fts WHERE search_fts MATCH ?",
                        (f"title_text : ({title_expr})",),
                    ).fetchall()
                }
                assert doc_id in hit_ids
            if expected_meta:
                meta_expr = fts_mod.quote_fts5_query(expected_meta)
                hit_ids = {
                    int(r[0])
                    for r in conn.execute(
                        "SELECT rowid FROM search_fts WHERE search_fts MATCH ?",
                        (f"meta_text : ({meta_expr})",),
                    ).fetchall()
                }
                assert doc_id in hit_ids
    finally:
        conn.close()

    by_key = {lk: json.loads(pj) for _, lk, _, pj, _, _ in rows}

    # Edge link: claim_id ASC order, paper years (2024 and None), more_p/pids, resolved context labels.
    edge = by_key[keys["k_edge"]]
    assert edge["var"] == ""
    assert "Breast carcinoma" in edge["ctx"]
    assert "T cell" in edge["ctx"]
    assert "human" in edge["ctx"]
    assert edge["more_p"] == 1
    assert edge["pids"] == ["PMC0001001", "PMC0001002", "PMC0001003"]
    assert edge["papers"][0]["id"] == "PMC0001001"
    assert edge["papers"][0]["y"] == 2024
    assert [c[0] for c in edge["papers"][0]["c"]] == ["PMC0001001.c10", "PMC0001001.c20"]
    assert edge["papers"][0]["more_c"] == 1
    assert edge["papers"][0]["ds"] == ["GSE101", "GSE102", "GSE105"]
    assert edge["papers"][0]["more_ds"] == 2
    assert edge["papers"][1]["id"] == "PMC0001002"
    assert edge["papers"][1]["y"] is None

    # Multi-variant pair populates `var`.
    assert "5 uM" in by_key[keys["k_var_low"]]["var"]
    assert "20 uM" in by_key[keys["k_var_high"]]["var"]
    assert "vs. vehicle" in by_key[keys["k_var_high"]]["var"]
    assert "Breast carcinoma" in by_key[keys["k_var_low"]]["ctx"]
    assert "T cell" in by_key[keys["k_var_high"]]["ctx"]

    # Zero-claim link has empty claims and no orphan claims leaked in.
    zero = by_key[keys["k_zero_claims"]]
    assert zero["papers"] == [{"id": "PMC0001001", "y": 2024, "ds": [], "more_ds": 0, "c": [], "more_c": 0}]

    # Orphan claims before/between/after links do not appear in search.
    for orphan_tok in ("GSE000", "GSE001", "GSE999", "orphan_before", "orphan_between", "orphan_after"):
        assert query_fts_search(fts_plain, q=orphan_tok, kind="all", page=1)["total"] == 0
        assert query_fts_search(fts_keyed, q=orphan_tok, kind="all", page=1)["total"] == 0

    # Search parity across kinds and concept synonym/definition indexing.
    for kind in ("all", "node", "concept", "link", "edge", "claim", "undirected"):
        assert query_fts_search(fts_plain, q="", kind=kind, page=1) == query_fts_search(
            fts_keyed, q="", kind=kind, page=1
        )
    syn_hit = query_fts_search(fts_keyed, q="synthetic lethal interaction", kind="concept", page=1)
    assert syn_hit["total"] == 1
    assert syn_hit["nodes"][0]["registry_id"] == "CONCEPT:SYNTHETIC_LETHALITY"
    assert syn_hit == query_fts_search(fts_plain, q="synthetic lethal interaction", kind="concept", page=1)

    ctx_hit = query_fts_search(fts_keyed, q="Breast carcinoma", kind="link", page=1)
    assert ctx_hit["total"] == 3
    assert ctx_hit == query_fts_search(fts_plain, q="Breast carcinoma", kind="link", page=1)


def test_streaming_fts_doc_keys_and_meta_integrity(tmp_path: Path) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)

    fts_plain = tmp_path / "plain.sqlite"
    fts_keyed = tmp_path / "keyed.sqlite"
    build_fts_index(map_db, fts_plain, concepts_dir=REPO_ROOT / "concepts", include_doc_keys=False)
    build_fts_index(map_db, fts_keyed, concepts_dir=REPO_ROOT / "concepts", include_doc_keys=True)

    plain_tables = {
        r[0] for r in _dump_table(fts_plain, "SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "_fts_doc_keys" not in plain_tables
    assert "_fts_incremental_meta" not in plain_tables

    conn = sqlite3.connect(fts_keyed)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "_fts_doc_keys" in tables
        assert "_fts_incremental_meta" in tables

        indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
        assert "idx_fts_doc_keys_doc" not in indexes

        cols = [(r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA table_info(_fts_doc_keys)").fetchall()]
        assert cols == [
            ("item_type", "TEXT", 1, 1),
            ("item_key", "TEXT", 1, 2),
            ("doc_id", "INTEGER", 1, 0),
        ]

        # UNIQUE constraint on doc_id rejects duplicate doc_id.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO _fts_doc_keys(item_type, item_key, doc_id) VALUES ('node', 'dup', 1)")

        # _fts_incremental_meta matches exact doc_count.
        meta_rows = conn.execute("SELECT keyed_version, doc_count FROM _fts_incremental_meta").fetchall()
        assert meta_rows == [(1, 13)]

        key_rows = conn.execute(
            "SELECT item_type, item_key, doc_id FROM _fts_doc_keys ORDER BY doc_id ASC"
        ).fetchall()
        doc_rows = conn.execute(
            "SELECT doc_id, item_type, payload_json FROM search_docs ORDER BY doc_id ASC"
        ).fetchall()
        assert len(key_rows) == len(doc_rows) == 13
        assert [r[2] for r in key_rows] == list(range(1, 14))
        assert [r[0] for r in doc_rows] == list(range(1, 14))

        node_keys = [r[1] for r in key_rows if r[0] == "node"]
        link_keys = [r[1] for r in key_rows if r[0] == "link"]
        assert node_keys == sorted(node_keys)
        assert link_keys == sorted(link_keys)
        assert len(node_keys) == 8
        assert len(link_keys) == 5

        for (kt, kk, kdoc), (ddoc, dt, pj) in zip(key_rows, doc_rows):
            assert kdoc == ddoc
            assert kt == dt
            if kt == "node":
                assert json.loads(pj)["node_id"] == kk
    finally:
        conn.close()


def test_lookup_wrappers_and_dangling_link(tmp_path: Path) -> None:
    map_db = tmp_path / MAP_SQLITE_FILENAME
    _build_fixture_map_db(map_db)

    conn = open_ro_immutable(map_db)
    try:
        labels = _NodeLabelLookup(conn)
        assert bool(labels) is True
        assert "gene:ENSG00000141510" in labels
        assert labels["gene:ENSG00000141510"] == "TP53"
        # registry_id matches last node_id DESC (protein:ENSG00000141510 > gene:ENSG00000141510).
        assert labels["ENSG00000141510"] == "TP53 protein"
        assert "other:empty_label" in labels
        assert labels["other:empty_label"] == ""
        assert "MISSING:ID" not in labels
        assert labels.get("MISSING:ID", "fallback") == "fallback"
        with pytest.raises(KeyError):
            _ = labels["MISSING:ID"]

        years = _PaperYearLookup(conn)
        assert bool(years) is True
        assert "PMC0001001" in years
        assert years["PMC0001001"] == 2024
        assert "PMC0001002" in years
        assert years["PMC0001002"] is None
        assert years.get("PMC0001002", 1999) is None
        assert "PMC9999999" not in years
        assert years.get("PMC9999999", 1999) == 1999
        with pytest.raises(KeyError):
            _ = years["PMC9999999"]
    finally:
        conn.close()

    # Dangling link referencing missing node fails loudly.
    bad_db = tmp_path / "dangling.sqlite"
    _build_fixture_map_db(bad_db)
    wconn = sqlite3.connect(bad_db)
    try:
        wconn.execute(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                99,
                "bad_dangling_link",
                "gene:MISSING",
                "gene:ENSG00000135679",
                1,
                "regulates",
                "regulates",
                "claim",
                "increase",
                1,
                json.dumps(["increase"]),
                "single_paper",
                0,
                1,
                json.dumps(["PMC0001001"]),
                json.dumps({}),
            ),
        )
        wconn.commit()
    finally:
        wconn.close()

    with pytest.raises(KeyError, match="missing source node"):
        build_fts_index(bad_db, tmp_path / "bad_out.sqlite", concepts_dir=REPO_ROOT / "concepts")
