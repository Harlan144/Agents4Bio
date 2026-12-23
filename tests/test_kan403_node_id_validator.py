"""Tests for KAN-403 Option B: paper-scoped free-text node ID lookup validator."""

from __future__ import annotations

from pathlib import Path
import sqlite3
import sys
import urllib.parse

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.map_sqlite import MAP_SQLITE_SCHEMA_VERSION, _create_schema  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.entity_disease_api import get_node, validate_node_id_param  # noqa: E402
from a4b.server.fts import InvalidQueryError, build_fts_index  # noqa: E402
from a4b.server.node_ids import (  # noqa: E402
    is_full_node_id,
    is_paper_scoped_node_id,
    is_valid_node_id,
    is_valid_node_lookup_id,
)

VALID_PAPER_SCOPED_FREE_TEXT: tuple[str, ...] = (
    "PMC10000492:measured_outcome:cell viability",
    "PMC10000492:measured_outcome:TUNEL signal",
    "PMC8119420:gene_set:the signature exhaustion genes Pdcd1, Tigit, Tox2 and Cxcr5, differentially expressed in all four exhausted clusters",
    "PMC8119420:cellular_component:promoters and 5' untranslated regions",
    "PMC1234567:rna:3'-UTR",
    "PMC1234567:measured_outcome:IL-6 (serum, day 3)",
    "PMC1234567:protein:TNF-α",
    "PMC1234567:measured_outcome:Δψm (mV), β-catenin ≥ 2×",
    "PMID12345678:measured_outcome:κB activity",
    "DOI_10_1000_xyz123:other:heart rate, E' and LVID;s at P21",
    "PMC10567561:measured_outcome:Dlx1::eGFP-positive cells",
    "PMC1234567:perturbation:knockout gene:TNF-α",
    "PMC1234567:perturbation:knockdown rna:3'-UTR (isoform 1)",
    "PMC1234567:perturbation:overexpression protein:β-catenin",
    "PMC1234567:perturbation:mutation variant:p.Arg175His (hotspot)",
    "PMC1234567:perturbation:treatment chemical:IL-6 (10 ng)",
    "PMC1234567:perturbation:other gene_set:signature A, B",
    "PMC1000_A1:concept:mitochondrial stress response",
)


@pytest.mark.parametrize("node_id", VALID_PAPER_SCOPED_FREE_TEXT)
def test_paper_scoped_free_text_accepted_for_lookup_only(node_id: str) -> None:
    assert is_paper_scoped_node_id(node_id) is True
    assert is_valid_node_lookup_id(node_id) is True
    assert validate_node_id_param(node_id) == node_id
    # Strict canonical validators must keep rejecting free-text paper-scoped IDs.
    assert is_valid_node_id(node_id) is False
    assert is_full_node_id(node_id) is False


def test_canonical_ids_unchanged() -> None:
    for canonical in (
        "gene:HGNC:999001",
        "HGNC:999001",
        "PMC1234567:gene:HGNC:999001",
        "perturbation:knockout gene:HGNC:999001",
        "PMC1234567:perturbation:mutation variant:p.Arg175His",
    ):
        assert is_valid_node_id(canonical) is True
        assert is_valid_node_lookup_id(canonical) is True
    assert is_paper_scoped_node_id("PMC1234567:gene:HGNC:999001") is True
    assert is_paper_scoped_node_id("gene:HGNC:999001") is False
    assert is_paper_scoped_node_id("HGNC:999001") is False


@pytest.mark.parametrize(
    "bad_id",
    [
        None,
        123,
        "",
        "   ",
        # Bare free-text without paper+kind prefix
        "cell viability",
        "measured_outcome:cell viability",
        "perturbation:knockout gene:TNF-α",
        "gene:TNF-α",
        # Malformed prefixes / kinds / perturbation ops
        "pmc1234567:gene:alpha",
        "PMC:gene:alpha",
        "PMIDabc:gene:alpha",
        "DOI_bad-dash:gene:alpha",
        "FOO123:gene:alpha",
        "PMC1234567:unknown_kind:alpha",
        "PMC1234567:perturbation:delete gene:alpha",
        "PMC1234567:perturbation:knockout unknown_kind:alpha",
        "PMC1234567:perturbation:knockout gene:",
        # Empty / untrimmed suffix or outer whitespace
        "PMC1234567:measured_outcome:",
        "PMC1234567:measured_outcome:   ",
        "PMC1234567:measured_outcome: leading",
        "PMC1234567:measured_outcome:trailing ",
        " PMC1234567:measured_outcome:ok",
        # Control / DEL / surrogate chars
        "PMC1234567:measured_outcome:bad\x00name",
        "PMC1234567:measured_outcome:bad\nname",
        "PMC1234567:measured_outcome:bad\rname",
        "PMC1234567:measured_outcome:bad\tname",
        "PMC1234567:measured_outcome:bad\x1fname",
        "PMC1234567:measured_outcome:bad\x7fname",
        "PMC1234567:measured_outcome:bad\ud800name",
        "PMC1234567:measured_outcome:bad\udfffname",
        # Path-traversal / separator tokens (including real slash-containing label)
        "PMC10567561:measured_outcome:Proportion of Dlxi1/2b::eGFP-positive cells",
        "PMC1234567:measured_outcome:a/b",
        "PMC1234567:measured_outcome:a\\b",
        "PMC1234567:measured_outcome:a..b",
        "PMC1234567:measured_outcome:..",
        # Overlong (> 256)
        "PMC1234567:measured_outcome:" + "a" * (257 - len("PMC1234567:measured_outcome:")),
    ],
)
def test_invalid_paper_scoped_node_ids_rejected(bad_id: object) -> None:
    assert is_paper_scoped_node_id(bad_id) is False  # type: ignore[arg-type]
    assert is_valid_node_lookup_id(bad_id) is False  # type: ignore[arg-type]
    with pytest.raises(InvalidQueryError):
        validate_node_id_param(bad_id)  # type: ignore[arg-type]


def test_length_boundary_256_accepted_257_rejected() -> None:
    prefix = "PMC1234567:measured_outcome:"
    exact_256 = prefix + "a" * (256 - len(prefix))
    over_257 = exact_256 + "a"
    assert len(exact_256) == 256
    assert is_paper_scoped_node_id(exact_256) is True
    assert is_valid_node_lookup_id(exact_256) is True
    assert is_paper_scoped_node_id(over_257) is False
    assert is_valid_node_lookup_id(over_257) is False


def _make_bundle(tmp_path: Path) -> tuple[Path, Path]:
    bundle = tmp_path / "bundle"
    site_dir = bundle / "site"
    map_dir = bundle / "map"
    site_dir.mkdir(parents=True)
    map_dir.mkdir(parents=True)
    (site_dir / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    db_path = map_dir / "a4b_map.sqlite"

    free_text_id = "PMC10000492:measured_outcome:cell viability"
    unicode_id = "PMC1234567:rna:α-synuclein (3'-UTR), β-form"
    pert_id = "PMC1234567:perturbation:knockdown gene:TNF-α (isoform 1)"
    registry_trap_target = "PMC1234567:measured_outcome:exact only"

    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (MAP_SQLITE_SCHEMA_VERSION, "2026-12-01T00:00:00Z", "abc1234", 2, 4, 2, 2, 0, 0, 0, 2, "CC BY 4.0"),
        )
        conn.executemany(
            "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "PMC10000492", "Paper A", "J Bio", 2024, "10.1000/a", "10000001", "PMC10000492",
                    "https://example.org/PMC10000492", "0.3", "open_access_reuse", "CC-BY-4.0", 0, "alice",
                    "papers/PMC1000/PMC10000492", 1, "2026-11-10T12:00:00Z",
                ),
                (
                    "PMC1234567", "Paper B", "J Med", 2025, "10.1000/b", "10000002", "PMC1234567",
                    "https://example.org/PMC1234567", "0.3", "open_access_reuse", "CC-BY-4.0", 0, "bob",
                    "papers/PMC1234/PMC1234567", 1, "2026-11-20T12:00:00Z",
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (free_text_id, None, "cell viability", "measured_outcome", "Outcome", None, None, 0, 1, 1, None, None),
                (unicode_id, None, "α-synuclein (3'-UTR), β-form", "rna", "RNA", None, None, 0, 1, 1, None, None),
                (pert_id, None, "knockdown of TNF-α (isoform 1)", "drug_or_perturbation", "Perturbation", None, None, 0, 1, 1, None, None),
                # Poisoned registry_id that equals `registry_trap_target`: must never be returned by get_node.
                ("gene:HGNC:12345", registry_trap_target, "TRAP", "gene", "Gene", "HGNC", "NCBITaxon:9606", 1, 0, 0, "HGNC", "gene"),
            ],
        )
        conn.executemany(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "PMC10000492.c01", "PMC10000492", "biological", "qualitative_result",
                    pert_id, "decreases", "decreases", "decreases", "decrease", "Decrease",
                    free_text_id, "significant", "Significant", "k1", "NCBITaxon:9606",
                    None, None, None, "{}", "[]", None, "verified", "Verified", "Results", "Figure 1", None,
                ),
                (
                    "PMC1234567.c01", "PMC1234567", "biological", "qualitative_result",
                    unicode_id, "increases", "increases", "increases", "increase", "Increase",
                    free_text_id, "significant", "Significant", "k2", "NCBITaxon:9606",
                    None, None, None, "{}", "[]", None, "verified", "Verified", "Results", None, None,
                ),
            ],
        )
        conn.executemany(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (1, "k1", pert_id, free_text_id, 1, "decreases", "decreases", "single_claim", "decrease", 1, '["decrease"]', "single_paper", 1, 1, '["PMC10000492"]', "{}"),
                (2, "k2", unicode_id, free_text_id, 1, "increases", "increases", "single_claim", "increase", 1, '["increase"]', "single_paper", 1, 1, '["PMC1234567"]', "{}"),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    build_fts_index(db_path, map_dir / "a4b_map_fts.sqlite")
    return bundle, db_path


def test_api_v1_nodes_percent_decoded_exact_match_and_api_links_stays_strict(tmp_path: Path) -> None:
    bundle, db_path = _make_bundle(tmp_path)
    client = TestClient(create_app(bundle))

    free_text_id = "PMC10000492:measured_outcome:cell viability"
    unicode_id = "PMC1234567:rna:α-synuclein (3'-UTR), β-form"
    pert_id = "PMC1234567:perturbation:knockdown gene:TNF-α (isoform 1)"

    # Exact lookup via percent-encoded URL works for spaces, punctuation, primes, Unicode, perturbations.
    r_free = client.get(f"/api/v1/nodes/{urllib.parse.quote(free_text_id, safe='')}")
    assert r_free.status_code == 200
    body = r_free.json()
    assert body["node_id"] == free_text_id
    assert body["node"]["node_id"] == free_text_id
    assert body["counts"] == {"links": 2, "claims": 2}
    etag = r_free.headers["etag"]
    assert client.get(
        f"/api/v1/nodes/{urllib.parse.quote(free_text_id, safe='')}",
        headers={"If-None-Match": etag},
    ).status_code == 304

    r_unicode = client.get(f"/api/v1/nodes/{urllib.parse.quote(unicode_id, safe='')}")
    assert r_unicode.status_code == 200
    assert r_unicode.json()["node_id"] == unicode_id
    assert r_unicode.json()["counts"] == {"links": 1, "claims": 1}

    r_pert = client.get(f"/api/v1/nodes/{urllib.parse.quote(pert_id, safe='')}")
    assert r_pert.status_code == 200
    assert r_pert.json()["node_id"] == pert_id
    assert r_pert.json()["counts"] == {"links": 1, "claims": 1}

    # Exact `WHERE node_id = ?` only: never matches `registry_id` for paper-scoped free-text IDs.
    _, trap_res = get_node(db_path, "PMC1234567:measured_outcome:exact only")
    assert trap_res is None
    assert client.get(
        f"/api/v1/nodes/{urllib.parse.quote('PMC1234567:measured_outcome:exact only', safe='')}"
    ).status_code == 404

    # Parameterized SQL safety: apostrophes/SQL syntax in paper-scoped free-text returns 404, not 500.
    inj_id = "PMC1234567:measured_outcome:foo' OR '1'='1"
    assert client.get(f"/api/v1/nodes/{urllib.parse.quote(inj_id, safe='')}").status_code == 404

    # Traversal / separator / malformed / control-char cases fail closed.
    for bad in (
        "cell viability",
        "PMC10567561:measured_outcome:Dlxi1/2b::eGFP",
        "PMC1234567:measured_outcome:a..b",
        "PMC1234567:measured_outcome:a\\b",
        "PMC1234567:measured_outcome:bad\x00name",
        "PMC1234567:bad_kind:cell viability",
    ):
        resp = client.get(f"/api/v1/nodes/{urllib.parse.quote(bad, safe='')}")
        assert resp.status_code in (400, 403, 404), f"unexpected {resp.status_code} for {bad!r}"

    # `/api/links` MUST stay strict and reject paper-scoped free-text node IDs with HTTP 400.
    for node_id in (free_text_id, unicode_id, pert_id):
        links_resp = client.get("/api/links", params={"node": node_id})
        assert links_resp.status_code == 400, f"expected 400 from /api/links for {node_id!r}, got {links_resp.status_code}"
