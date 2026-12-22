"""Tests for KAN-395 Track B: dynamic SQLite-backed /api/v1/diseases and /api/v1/nodes endpoints."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.map_sqlite import MAP_SQLITE_SCHEMA_VERSION, _create_schema  # noqa: E402
from a4b.server import create_app  # noqa: E402
import a4b.server as server_mod  # noqa: E402
import a4b.server.entity_disease_api as ed_mod  # noqa: E402
from a4b.server.entity_disease_api import (  # noqa: E402
    DatabaseUnavailableError,
    _open_verified_ro,
    clear_disease_list_cache,
    get_disease,
    get_node,
    list_diseases,
    validate_disease_curie,
    validate_node_id_param,
)
from a4b.server.fts import InvalidQueryError, QueryTimeoutError, assert_no_quote_fields, build_fts_index  # noqa: E402

SENTINEL_SUMMARY = "PRIVATE_EVIDENCE_SUMMARY_MUST_NOT_LEAK"
SENTINEL_QUOTE = "PRIVATE_VERBATIM_QUOTE_MUST_NOT_LEAK"


def _build_synth_db(
    db_path: Path,
    *,
    build_commit: str = "abcdef1",
    include_evidence_summary: bool = False,
    include_quote_column: bool = False,
) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        if include_quote_column:
            conn.execute("ALTER TABLE claims ADD COLUMN quote TEXT")
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                MAP_SQLITE_SCHEMA_VERSION,
                "2026-12-01T00:00:00Z",
                build_commit,
                3,
                5,
                7,
                4,
                2,
                2,
                0,
                3,
                "CC BY 4.0",
            ),
        )
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "PMC9910001", "Alpha study in synthetic liver", "Synth J Bio", 2024,
                    "10.1000/k395.1", "20000001", "PMC9910001", "https://example.org/PMC9910001",
                    "0.3", "open_access_reuse", "CC-BY-4.0", 0, "alice-bio",
                    "papers/PMC9910/PMC9910001", 3, "2026-11-10T12:00:00Z",
                ),
                (
                    "PMC9910002", "Beta follow-up on condition", "Synth J Med", 2025,
                    "10.1000/k395.2", "20000002", "PMC9910002", "https://example.org/PMC9910002",
                    "0.3", "open_access_reuse", "CC-BY-4.0", 0, "bob-lab",
                    "papers/PMC9910/PMC9910002", 2, "2026-11-20T12:00:00Z",
                ),
                (
                    "PMC9910003", "Gamma unrelated control", "Synth J Ctrl", 2026,
                    "10.1000/k395.3", "20000003", "PMC9910003", "https://example.org/PMC9910003",
                    "0.3", "open_access_reuse", "CC-BY-4.0", 0, "alice-bio",
                    "papers/PMC9910/PMC9910003", 0, "2026-11-25T12:00:00Z",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("gene:HGNC:999001", "HGNC:999001", "SYNTH_A", "gene", "Gene", "HGNC", "NCBITaxon:9606", 1, 3, 2, "HGNC", "gene"),
                ("rna:HGNC:999001", "HGNC:999001", "SYNTH_A (RNA)", "rna", "RNA", "HGNC", "NCBITaxon:9606", 1, 1, 1, "HGNC", "rna"),
                ("disease:MONDO:0099999", "MONDO:0099999", "Synth 100% Condition_X", "disease", "Disease", "MONDO", None, 1, 3, 2, "MONDO", "disease"),
                ("disease:DOID:12", "DOID:12", "Short DOID Condition", "disease", "Disease", "DOID", None, 1, 1, 1, "DOID", "disease"),
                ("disease:DOID:123", "DOID:123", "Long DOID Condition", "disease", "Disease", "DOID", None, 1, 0, 0, "DOID", "disease"),
                ("concept:CONCEPT:MITO_STRESS", "CONCEPT:MITO_STRESS", "Mitochondrial stress", "concept", "Concept", "CONCEPT", None, 1, 1, 1, "CONCEPT", "concept"),
                ("perturbation:knockout gene:HGNC:999001", None, "knockout SYNTH_A", "drug_or_perturbation", "Perturbation", None, "NCBITaxon:9606", 0, 1, 1, None, None),
            ],
        )
        ev = SENTINEL_SUMMARY if include_evidence_summary else None
        claims = [
            (
                "PMC9910001.c01", "PMC9910001", "biological", "qualitative_result",
                "gene:HGNC:999001", "increases", "increases", "increases", "increase", "Increase",
                "disease:MONDO:0099999", "significant", "Significant", "k1", "NCBITaxon:9606",
                "MONDO:0099999", "liver", "hepatocyte", '{"taxon":"NCBITaxon:9606"}', '["GSE00001"]',
                ev, "verified", "Verified", "Results", "Figure 1", "controlled_laboratory_experiment",
            ),
            (
                "PMC9910002.c01", "PMC9910002", "biological", "qualitative_result",
                "gene:HGNC:999001", "increases", "increases", "increases", "increase", "Increase",
                "disease:MONDO:0099999", "significant", "Significant", "k1", "NCBITaxon:9606",
                "MONDO:0099999", None, None, '{"taxon":"NCBITaxon:9606"}', "[]",
                ev, "verified", "Verified", "Results", None, None,
            ),
            (
                "PMC9910001.c02", "PMC9910001", "biological", "qualitative_result",
                "rna:HGNC:999001", "regulates", "regulates", "regulates", "increase", "Increase",
                "concept:CONCEPT:MITO_STRESS", "significant", "Significant", "k2", "NCBITaxon:9606",
                "MONDO:0099999", None, None, "{}", "[]",
                ev, "unverified", "Unverified", "Discussion", None, None,
            ),
            (
                "PMC9910002.c02", "PMC9910002", "biological", "qualitative_result",
                "perturbation:knockout gene:HGNC:999001", "decreases", "decreases", "decreases", "decrease", "Decrease",
                "disease:DOID:12", "significant", "Significant", "k3", "NCBITaxon:9606",
                None, None, None, "{}", "[]",
                ev, "verified", "Verified", "Results", "Figure 2", None,
            ),
            (
                "PMC9910001.c03", "PMC9910001", "biological", "qualitative_result",
                "gene:HGNC:999001", "interacts_with", "interacts with", "interacts", "undirected", "Undirected",
                "gene:HGNC:999001", "significant", "Significant", "k4", "NCBITaxon:9606",
                None, None, None, "{}", "[]",
                ev, "verified", "Verified", "Results", None, None,
            ),
        ]
        if include_quote_column:
            conn.executemany(
                "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(*c, SENTINEL_QUOTE) for c in claims],
            )
        else:
            conn.executemany(
                "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                claims,
            )
        conn.executemany(
            "INSERT INTO claim_diseases VALUES (?,?)",
            [
                ("PMC9910001.c01", "MONDO:0099999"),
                ("PMC9910002.c01", "MONDO:0099999"),
                ("PMC9910001.c02", "MONDO:0099999"),
            ],
        )
        conn.executemany(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "k1", "gene:HGNC:999001", "disease:MONDO:0099999", 1, "increases", "increases", "edge", "increase", 1, '["increase"]', "independent", 2, 2, '["PMC9910001","PMC9910002"]', '{"taxon":"NCBITaxon:9606"}'),
                (2, "k2", "rna:HGNC:999001", "concept:CONCEPT:MITO_STRESS", 1, "regulates", "regulates", "single_claim", "increase", 1, '["increase"]', "single_paper", 1, 1, '["PMC9910001"]', "{}"),
                (3, "k3", "perturbation:knockout gene:HGNC:999001", "disease:DOID:12", 1, "decreases", "decreases", "single_claim", "decrease", 1, '["decrease"]', "single_paper", 1, 1, '["PMC9910002"]', "{}"),
                (4, "k4", "gene:HGNC:999001", "gene:HGNC:999001", 0, "interacts", "interacts", "single_claim", "undirected", 1, '["undirected"]', "single_paper", 1, 1, '["PMC9910001"]', "{}"),
            ],
        )
        conn.executemany(
            "INSERT INTO open_targets_derived VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "MONDO:0099999", "Synth OT Label", "gene", "ENSG00000000001", "SYNTH_A", None, "associated_with_disease", "eva", "ClinVar (via EVA)", "CC0 1.0", "open_core", 0.9, "26.09", 1),
                (2, "MONDO:0099999", "Synth OT Label", "gene", "ENSG00000000002", "SYNTH_B", None, "associated_with_disease", "eva", "ClinVar (via EVA)", "CC0 1.0", "open_core", 0.5, "26.09", 2),
                (3, "MONDO:0099998", "OT Only Condition", "gene", "ENSG00000000003", "SYNTH_C", None, "associated_with_disease", "eva", "ClinVar (via EVA)", "CC0 1.0", "open_core", 0.7, "26.09", 1),
                (4, "MONDO:0099997", "Restricted Must Not Appear", "gene", "ENSG00000000004", "SYNTH_D", None, "associated_with_disease", "restricted_src", "Restricted", "restricted", "restricted", 0.99, "26.09", 1),
                (5, "MONDO:0099999", "Synth OT Label", "gene", "ENSG00000000005", "SYNTH_E", None, "associated_with_disease", "restricted_src", "Restricted", "restricted", "restricted", 0.88, "26.09", 3),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _make_bundle(tmp_path: Path, *, build_commit: str = "abcdef1") -> Path:
    bundle = tmp_path / "bundle"
    site_dir = bundle / "site"
    map_dir = bundle / "map"
    site_dir.mkdir(parents=True)
    map_dir.mkdir(parents=True)
    (site_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    db_path = map_dir / "a4b_map.sqlite"
    _build_synth_db(db_path, build_commit=build_commit)
    build_fts_index(db_path, map_dir / "a4b_map_fts.sqlite")
    return bundle


def _assert_clean_payload(payload: Any) -> None:
    assert_no_quote_fields(payload)
    serialized = json.dumps(payload)
    assert SENTINEL_SUMMARY not in serialized
    assert SENTINEL_QUOTE not in serialized
    assert '"evidence_summary"' not in serialized
    assert '"quote"' not in serialized
    assert '"restricted_src"' not in serialized
    assert "Restricted Must Not Appear" not in serialized


def test_list_diseases_counts_sort_filter_and_open_core_only(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    resp = client.get("/api/v1/diseases")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "public, max-age=300"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers.get("etag")
    data = resp.json()
    _assert_clean_payload(data)

    # Restricted-only MONDO:0099997 must be excluded.
    assert data["total"] == 4
    assert data["limit"] == 25
    assert data["offset"] == 0
    assert data["sort"] == "claims"
    assert [d["disease_id"] for d in data["diseases"]] == [
        "MONDO:0099999",
        "MONDO:0099998",
        "DOID:12",
        "DOID:123",
    ]
    top = data["diseases"][0]
    assert top["name"] == "Synth 100% Condition_X"
    assert top["claim_count"] == 3
    assert top["paper_count"] == 2
    assert top["open_targets_row_count"] == 2  # excludes restricted row_id=5
    assert top["has_node"] is True

    ot_only = data["diseases"][1]
    assert ot_only["name"] == "OT Only Condition"
    assert ot_only["has_node"] is False
    assert ot_only["open_targets_row_count"] == 1

    # Pagination
    p1 = client.get("/api/v1/diseases?limit=2&offset=0&sort=id").json()
    p2 = client.get("/api/v1/diseases?limit=2&offset=2&sort=id").json()
    assert [d["disease_id"] for d in p1["diseases"]] == ["DOID:12", "DOID:123"]
    assert [d["disease_id"] for d in p2["diseases"]] == ["MONDO:0099998", "MONDO:0099999"]

    # Sort by name and papers
    by_name = client.get("/api/v1/diseases?sort=name").json()
    assert [d["disease_id"] for d in by_name["diseases"]] == [
        "DOID:123",
        "MONDO:0099998",
        "DOID:12",
        "MONDO:0099999",
    ]
    by_papers = client.get("/api/v1/diseases?sort=papers").json()
    assert by_papers["diseases"][0]["disease_id"] == "MONDO:0099999"

    # SQL LIKE wildcard escaping
    pct = client.get("/api/v1/diseases", params={"q": "100%"}).json()
    assert [d["disease_id"] for d in pct["diseases"]] == ["MONDO:0099999"]
    underscore = client.get("/api/v1/diseases", params={"q": "Condition_X"}).json()
    assert [d["disease_id"] for d in underscore["diseases"]] == ["MONDO:0099999"]
    no_wild = client.get("/api/v1/diseases", params={"q": "ConditionYX"}).json()
    assert no_wild["total"] == 0
    assert no_wild["diseases"] == []


def test_disease_detail_curies_pagination_and_no_prefix_collision(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    # MONDO with literal colon and percent-encoded colon
    r1 = client.get("/api/v1/diseases/MONDO:0099999?limit=2&offset=0")
    r2 = client.get("/api/v1/diseases/MONDO%3A0099999?limit=2&offset=0")
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r1.headers["etag"] == r2.headers["etag"]
    d = r1.json()
    _assert_clean_payload(d)
    assert d["disease_id"] == "MONDO:0099999"
    assert d["name"] == "Synth 100% Condition_X"
    assert d["counts"] == {"claims": 3, "links": 2, "papers": 2, "open_targets_rows": 2}
    assert len(d["claims"]) == 2
    assert [c["claim_id"] for c in d["claims"]] == ["PMC9910001.c01", "PMC9910001.c02"]
    assert [lk["link_key"] for lk in d["links"]] == ["k1", "k2"]
    assert [p["paper_id"] for p in d["papers"]] == ["PMC9910002", "PMC9910001"]
    assert [ot["row_id"] for ot in d["open_targets_rows"]] == [1, 2]

    # Second page of claims
    p2 = client.get("/api/v1/diseases/MONDO:0099999?limit=2&offset=2").json()
    assert [c["claim_id"] for c in p2["claims"]] == ["PMC9910002.c01"]
    assert p2["links"] == []
    assert p2["open_targets_rows"] == []

    # DOID:12 matches only its own claim/link (not DOID:123)
    d12 = client.get("/api/v1/diseases/DOID:12").json()
    _assert_clean_payload(d12)
    assert d12["counts"] == {"claims": 1, "links": 1, "papers": 1, "open_targets_rows": 0}
    assert [c["claim_id"] for c in d12["claims"]] == ["PMC9910002.c02"]

    d123 = client.get("/api/v1/diseases/DOID:123").json()
    assert d123["counts"] == {"claims": 0, "links": 0, "papers": 0, "open_targets_rows": 0}

    # OT-only disease returns 200
    ot_only = client.get("/api/v1/diseases/MONDO:0099998").json()
    _assert_clean_payload(ot_only)
    assert ot_only["name"] == "OT Only Condition"
    assert ot_only["counts"] == {"claims": 0, "links": 0, "papers": 0, "open_targets_rows": 1}

    # Restricted-only disease returns 404
    assert client.get("/api/v1/diseases/MONDO:0099997").status_code == 404
    assert client.get("/api/v1/diseases/MONDO:9999999").status_code == 404
    assert client.get("/api/v1/diseases/DOID:9999999").status_code == 404


def test_node_detail_full_curie_concept_perturbation_and_parity(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    # Full node ID with colons (self-loop claim k4/c03 must appear once).
    r_gene = client.get("/api/v1/nodes/gene:HGNC:999001")
    r_enc = client.get("/api/v1/nodes/gene%3AHGNC%3A999001")
    assert r_gene.status_code == 200
    assert r_enc.status_code == 200
    assert r_gene.headers["etag"] == r_enc.headers["etag"]
    g = r_gene.json()
    _assert_clean_payload(g)
    assert g["node"]["node_id"] == "gene:HGNC:999001"
    assert len(g["nodes"]) == 1
    assert g["counts"] == {"links": 2, "claims": 3}
    assert [lk["link_key"] for lk in g["links"]] == ["k1", "k4"]
    assert [c["claim_id"] for c in g["claims"]] == ["PMC9910001.c01", "PMC9910001.c03", "PMC9910002.c01"]

    # Bare registry CURIE matches both gene and rna modality nodes.
    r_reg = client.get("/api/v1/nodes/HGNC:999001")
    assert r_reg.status_code == 200
    reg = r_reg.json()
    assert [n["node_id"] for n in reg["nodes"]] == ["gene:HGNC:999001", "rna:HGNC:999001"]
    assert reg["counts"] == {"links": 3, "claims": 4}

    # Concept node
    r_concept = client.get("/api/v1/nodes/concept:CONCEPT:MITO_STRESS")
    assert r_concept.status_code == 200
    assert r_concept.json()["counts"] == {"links": 1, "claims": 1}

    # Perturbation node (contains space)
    r_pert = client.get("/api/v1/nodes/perturbation:knockout%20gene:HGNC:999001")
    assert r_pert.status_code == 200
    assert r_pert.json()["counts"] == {"links": 1, "claims": 1}

    # Pagination
    p_page = client.get("/api/v1/nodes/gene:HGNC:999001?limit=1&offset=1").json()
    assert [lk["link_key"] for lk in p_page["links"]] == ["k4"]
    assert [c["claim_id"] for c in p_page["claims"]] == ["PMC9910001.c03"]

    # Parity with existing /api/links endpoint
    legacy_links = client.get("/api/links", params={"node": "gene:HGNC:999001"}).json()
    assert legacy_links["total"] == g["counts"]["links"]
    assert {(lk["source_id"], lk["p"], lk["np"], lk["nc"]) for lk in legacy_links["links"]} == {
        (lk["source_id"], lk["predicate_family_label"], lk["paper_count"], lk["claim_count"])
        for lk in g["links"]
    }

    # Parity between list_diseases and get_disease counts
    listing = client.get("/api/v1/diseases").json()
    for row in listing["diseases"]:
        detail = client.get(f"/api/v1/diseases/{row['disease_id']}").json()
        assert detail["counts"]["open_targets_rows"] == row["open_targets_row_count"]
        if row["disease_id"].startswith("MONDO:"):
            assert detail["counts"]["claims"] == row["claim_count"]
            assert detail["counts"]["papers"] == row["paper_count"]

    assert client.get("/api/v1/nodes/gene:NONEXISTENT").status_code == 404
    assert client.get("/api/v1/nodes/HGNC:0000000").status_code == 404


def test_etag_304_cache_control_and_head(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path, build_commit="1111111")
    client = TestClient(create_app(bundle))

    for url in (
        "/api/v1/diseases?limit=2&offset=0",
        "/api/v1/diseases/MONDO:0099999?limit=2&offset=0",
        "/api/v1/nodes/gene:HGNC:999001?limit=2&offset=0",
    ):
        r200 = client.get(url)
        assert r200.status_code == 200
        etag = r200.headers["etag"]
        assert etag.startswith('"a4b-1111111-')
        assert r200.headers["cache-control"] == "public, max-age=300"
        assert r200.headers["x-content-type-options"] == "nosniff"

        for inm in (etag, f"W/{etag}", f'"other", {etag}', "*"):
            r304 = client.get(url, headers={"If-None-Match": inm})
            assert r304.status_code == 304
            assert r304.content == b""
            assert r304.headers["etag"] == etag
            assert r304.headers["cache-control"] == "public, max-age=300"

        r_miss = client.get(url, headers={"If-None-Match": '"stale-etag"'})
        assert r_miss.status_code == 200

        r_head = client.head(url)
        assert r_head.status_code == 200
        assert r_head.content == b""
        assert int(r_head.headers["content-length"]) == len(r200.content)
        assert r_head.headers["etag"] == etag

        r_head_304 = client.head(url, headers={"If-None-Match": etag})
        assert r_head_304.status_code == 304
        assert r_head_304.content == b""

    # Canonical ETag invariance across parameter ordering and defaults.
    e_a = client.get("/api/v1/diseases?limit=2&offset=0").headers["etag"]
    e_b = client.get("/api/v1/diseases?offset=0&sort=claims&limit=2").headers["etag"]
    e_c = client.get("/api/v1/diseases?limit=2&offset=2").headers["etag"]
    assert e_a == e_b
    assert e_a != e_c

    # Build commit change rotates ETag.
    bundle2 = _make_bundle(tmp_path / "b2", build_commit="2222222")
    client2 = TestClient(create_app(bundle2))
    assert client2.get("/api/v1/diseases?limit=2&offset=0").headers["etag"] != e_a

    # If-None-Match: * must NOT mask 400 or 404.
    assert client.get("/api/v1/diseases/bad-id", headers={"If-None-Match": "*"}).status_code == 400
    assert client.get("/api/v1/diseases/MONDO:9999999", headers={"If-None-Match": "*"}).status_code == 404
    assert client.get("/api/v1/nodes/gene:NONEXISTENT", headers={"If-None-Match": "*"}).status_code == 404


def test_validation_injection_and_traversal_fail_closed(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    bad_diseases = [
        "bad-id",
        "MONDO:abc",
        "MONDO:123",
        "MONDO:0005148' OR '1'='1",
        "MONDO:0005148;DROP",
        "FOO:12345",
        "disease:MONDO:0099999",
    ]
    for bad in bad_diseases:
        resp = client.get(f"/api/v1/diseases/{bad}")
        assert resp.status_code == 400, f"expected 400 for {bad!r}, got {resp.status_code}"
        assert resp.headers["cache-control"] == "no-store"

    # Path traversal blocked by middleware (403) or validator/router (400/404).
    assert client.get("/api/v1/diseases/../../etc/passwd").status_code in (400, 403, 404)
    assert client.get("/api/v1/diseases/MONDO:0099999%2F..%2Fetc").status_code in (400, 403, 404)
    assert client.get("/api/v1/nodes/../../etc/passwd").status_code in (400, 403, 404)

    bad_nodes = [
        "gene:HGNC:999001' OR '1'='1",
        "UNRESOLVED:foo",
        "MONDO:bad",
        "x" * 257,
        "gene:SYNTH;DROP",
    ]
    for bad in bad_nodes:
        resp = client.get(f"/api/v1/nodes/{bad}")
        assert resp.status_code == 400, f"expected 400 for {bad!r}, got {resp.status_code}"

    # Leading/trailing whitespace rejected in direct validators.
    with pytest.raises(InvalidQueryError):
        validate_disease_curie(" MONDO:0099999")
    with pytest.raises(InvalidQueryError):
        validate_node_id_param(" gene:HGNC:999001 ")

    # Pagination bounds & sort validation.
    for path in ("/api/v1/diseases", "/api/v1/diseases/MONDO:0099999", "/api/v1/nodes/gene:HGNC:999001"):
        for bad_lim in ("0", "-1", "101", "abc", "true"):
            assert client.get(path, params={"limit": bad_lim}).status_code == 400
        for bad_off in ("-1", "xyz", "1.5", "1000001"):
            assert client.get(path, params={"offset": bad_off}).status_code == 400

    assert client.get("/api/v1/diseases", params={"sort": "claims; DROP TABLE nodes"}).status_code == 400
    assert client.get("/api/v1/diseases", params={"q": "x" * 201}).status_code == 400
    assert client.get("/api/v1/diseases", params={"q": "bad\x00query"}).status_code == 400

    inj_q = client.get("/api/v1/diseases", params={"q": "' OR '1'='1' --"})
    assert inj_q.status_code == 200
    assert inj_q.json()["total"] == 0


def test_zero_quote_and_evidence_summary_leakage_even_when_planted(tmp_path: Path) -> None:
    dirty_db = tmp_path / "dirty.sqlite"
    _build_synth_db(dirty_db, include_evidence_summary=True, include_quote_column=True)

    _, listing = list_diseases(dirty_db)
    _assert_clean_payload(listing)
    _, disease = get_disease(dirty_db, "MONDO:0099999")
    assert disease is not None
    _assert_clean_payload(disease)
    _, node = get_node(dirty_db, "gene:HGNC:999001")
    assert node is not None
    _assert_clean_payload(node)

    # Also test over HTTP by planting after app validation (app startup rejects non-empty evidence_summary only when requested).
    bundle = _make_bundle(tmp_path)
    db_path = bundle / "map" / "a4b_map.sqlite"
    client = TestClient(create_app(bundle))
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("ALTER TABLE claims ADD COLUMN quote TEXT")
        conn.execute("UPDATE claims SET evidence_summary = ?, quote = ?", (SENTINEL_SUMMARY, SENTINEL_QUOTE))
        conn.commit()
    finally:
        conn.close()

    for url in (
        "/api/v1/diseases",
        "/api/v1/diseases/MONDO:0099999",
        "/api/v1/nodes/gene:HGNC:999001",
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        _assert_clean_payload(resp.json())


def test_missing_table_db_and_timeout_return_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _make_bundle(tmp_path)
    db_path = bundle / "map" / "a4b_map.sqlite"
    client = TestClient(create_app(bundle))

    # Optional companion tables missing -> graceful empty lists / zero counts.
    opt_db = tmp_path / "no_opt.sqlite"
    _build_synth_db(opt_db)
    conn = sqlite3.connect(opt_db)
    try:
        conn.execute("DROP TABLE claim_diseases")
        conn.execute("DROP TABLE open_targets_derived")
        conn.commit()
    finally:
        conn.close()
    _, d_list = list_diseases(opt_db)
    assert d_list["total"] == 3  # DOID:12, DOID:123, MONDO:0099999 (OT-only MONDO:0099998 absent)
    _, d_det = get_disease(opt_db, "MONDO:0099999")
    assert d_det is not None
    assert d_det["open_targets_rows"] == []
    assert d_det["counts"]["open_targets_rows"] == 0

    # Timeout maps to 503.
    def _timeout(*_args: Any, **_kwargs: Any) -> Any:
        raise QueryTimeoutError("timed out")

    with monkeypatch.context() as mp:
        mp.setattr(server_mod, "list_diseases", _timeout)
        mp.setattr(server_mod, "get_disease", _timeout)
        mp.setattr(server_mod, "get_node", _timeout)
        for url in ("/api/v1/diseases", "/api/v1/diseases/MONDO:0099999", "/api/v1/nodes/gene:HGNC:999001"):
            r = client.get(url)
            assert r.status_code == 503
            assert r.headers["cache-control"] == "no-store"

    # Drop required table after startup -> 503 (even with If-None-Match: *).
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE links")
        conn.commit()
    finally:
        conn.close()
    for url in ("/api/v1/diseases", "/api/v1/diseases/MONDO:0099999", "/api/v1/nodes/gene:HGNC:999001"):
        r = client.get(url, headers={"If-None-Match": "*"})
        assert r.status_code == 503
        assert r.headers["cache-control"] == "no-store"

    with pytest.raises(DatabaseUnavailableError):
        list_diseases(db_path)

    # Delete DB file completely after startup -> 503.
    db_path.unlink()
    for url in ("/api/v1/diseases", "/api/v1/diseases/MONDO:0099999", "/api/v1/nodes/gene:HGNC:999001"):
        r = client.get(url)
        assert r.status_code == 503
        assert r.headers["cache-control"] == "no-store"


def test_route_ordering_disable_api_and_static_fallback(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)

    # Disabled API mode serves 404 for all dynamic routes while static works.
    disabled = TestClient(create_app(bundle, enable_api=False))
    assert disabled.get("/").status_code == 200
    for url in ("/api/v1/diseases", "/api/v1/diseases/MONDO:0099999", "/api/v1/nodes/gene:HGNC:999001"):
        assert disabled.get(url).status_code == 404
        assert disabled.head(url).status_code == 404

    # Enabled API preserves static fallback, legacy API routes, and 404 catch-all.
    enabled = TestClient(create_app(bundle))
    assert enabled.get("/").status_code == 200
    assert enabled.get("/api/papers").status_code == 200
    assert enabled.get("/api/paper/PMC9910001").status_code == 200
    assert enabled.get("/api/contributor/alice-bio").status_code == 200
    assert enabled.get("/api/v1/diseases").status_code == 200
    assert enabled.get("/api/v1/unknown").status_code == 404
    assert enabled.post("/api/v1/submit", json={"papers": []}).status_code == 404


def test_disease_list_cache_hit_invalidation_and_constant_warm_cost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_disease_list_cache()
    db_path = tmp_path / "cache.sqlite"
    _build_synth_db(db_path, build_commit="aaa1111")

    calls = [0]
    orig_loader = ed_mod._load_disease_summary_rows

    def _counting_loader(conn: Any) -> Any:
        calls[0] += 1
        return orig_loader(conn)

    monkeypatch.setattr(ed_mod, "_load_disease_summary_rows", _counting_loader)

    # First call populates cache; subsequent calls with varied query params hit cache.
    c1, p1 = list_diseases(db_path, sort="claims", limit=2, offset=0)
    assert c1 == "aaa1111"
    assert calls[0] == 1
    assert p1["total"] == 4

    c2, p2 = list_diseases(db_path, q="100%", sort="name", limit=1, offset=0)
    assert c2 == "aaa1111"
    assert calls[0] == 1
    assert [d["disease_id"] for d in p2["diseases"]] == ["MONDO:0099999"]

    # Updating build_commit in meta invalidates cache immediately.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE meta SET build_commit = 'bbb2222'")
        conn.commit()
    finally:
        conn.close()

    c3, _ = list_diseases(db_path)
    assert c3 == "bbb2222"
    assert calls[0] == 2

    # Atomic swap to a new file (new inode) with same build_commit also invalidates cache.
    swapped = tmp_path / "swapped.sqlite"
    _build_synth_db(swapped, build_commit="bbb2222")
    conn = sqlite3.connect(swapped)
    try:
        conn.execute(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("disease:MONDO:0088888", "MONDO:0088888", "Added Disease", "disease", "Disease", "MONDO", None, 1, 0, 0, "MONDO", "disease"),
        )
        conn.commit()
    finally:
        conn.close()
    swapped.replace(db_path)

    _, p4 = list_diseases(db_path)
    assert calls[0] == 3
    assert p4["total"] == 5

    # Dropping a required table still returns 503 even when the cache was warm.
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TABLE links")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(DatabaseUnavailableError):
        list_diseases(db_path)

    # Bounded LRU never exceeds _DISEASE_CACHE_MAX_ENTRIES.
    clear_disease_list_cache()
    for i in range(ed_mod._DISEASE_CACHE_MAX_ENTRIES + 2):
        d = tmp_path / f"lru_{i}.sqlite"
        _build_synth_db(d, build_commit=f"c{i:06d}")
        list_diseases(d)
    assert len(ed_mod._DISEASE_SUMMARY_CACHE) == ed_mod._DISEASE_CACHE_MAX_ENTRIES

    # Read-only connection refuses writes.
    ro_conn = _open_verified_ro(tmp_path / "lru_0.sqlite")
    try:
        with pytest.raises(sqlite3.OperationalError):
            ro_conn.execute("CREATE TABLE should_fail (x INT)")
    finally:
        ro_conn.close()


def test_disease_route_rejects_non_disease_nodes(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    db_path = bundle / "map" / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("chemical:MeSH:D999999", "MeSH:D999999", "Synth Drug", "chemical", "Chemical", "MeSH", None, 1, 0, 0, "MeSH", "chemical"),
                ("measured_outcome:EFO:0000638", "EFO:0000638", "overall survival", "measured_outcome", "Outcome", "EFO", None, 1, 0, 0, "EFO", "measured_outcome"),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    client = TestClient(create_app(bundle))
    listed_ids = {d["disease_id"] for d in client.get("/api/v1/diseases", params={"limit": 100}).json()["diseases"]}
    assert "MeSH:D999999" not in listed_ids
    assert "EFO:0000638" not in listed_ids

    assert client.get("/api/v1/diseases/MeSH:D999999").status_code == 404
    assert client.get("/api/v1/diseases/EFO:0000638").status_code == 404
    # Still reachable via the node route.
    assert client.get("/api/v1/nodes/MeSH:D999999").status_code == 200
    assert client.get("/api/v1/nodes/EFO:0000638").status_code == 200


def test_real_timeout_nested_quote_guard_length_cap_and_etag_params(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    # ETag varies with q and offset; unbounded disease CURIE length cap is enforced.
    e_base = client.get("/api/v1/diseases?limit=1&offset=0").headers["etag"]
    e_off = client.get("/api/v1/diseases?limit=1&offset=1").headers["etag"]
    e_q = client.get("/api/v1/diseases?limit=1&offset=0&q=Synth").headers["etag"]
    assert e_base != e_off
    assert e_base != e_q
    assert client.get("/api/v1/diseases/DOID:" + "9" * 100).status_code == 400

    # Open Targets pagination past limit.
    ot_p1 = client.get("/api/v1/diseases/MONDO:0099999?limit=1&offset=0").json()
    ot_p2 = client.get("/api/v1/diseases/MONDO:0099999?limit=1&offset=1").json()
    assert [r["row_id"] for r in ot_p1["open_targets_rows"]] == [1]
    assert [r["row_id"] for r in ot_p2["open_targets_rows"]] == [2]

    # Real SQLite progress timeout returns 503 with no-store on all three routes.
    timeout_client = TestClient(create_app(bundle, query_timeout_seconds=0.0, progress_steps=1))
    for url in ("/api/v1/diseases", "/api/v1/diseases/MONDO:0099999", "/api/v1/nodes/gene:HGNC:999001"):
        r = timeout_client.get(url)
        assert r.status_code == 503
        assert r.headers["cache-control"] == "no-store"

    # Nested quote key inside context_json triggers assert_no_quote_fields loudly.
    bad_db = tmp_path / "nested_quote.sqlite"
    _build_synth_db(bad_db)
    conn = sqlite3.connect(bad_db)
    try:
        conn.execute(
            "UPDATE claims SET context_json = ? WHERE claim_id = 'PMC9910001.c01'",
            (json.dumps({"quote": SENTINEL_QUOTE}),),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="forbidden field"):
        get_disease(bad_db, "MONDO:0099999")
    with pytest.raises(ValueError, match="forbidden field"):
        get_node(bad_db, "gene:HGNC:999001")
