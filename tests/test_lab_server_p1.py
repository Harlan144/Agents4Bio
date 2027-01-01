"""Lab Server Phase 1 tests: FTS5 index build, read-only /api/* endpoints, timeouts, zero-quotes, and JS fallback."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import quote

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "server"))
sys.path.insert(0, str(REPO_ROOT))

import a4b.server as a4b_server  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME, build_map_sqlite_release  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server import create_app, validate_bundle_dir  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    FTS_DB_FILENAME,
    QueryTimeoutError,
    assert_no_quote_fields,
    build_fts_index,
    quote_fts5_query,
    query_fts_search,
    query_node_links,
    validate_node_id,
)
from a4b.server.node_ids import is_full_node_id  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import deploy_site  # noqa: E402
import pack_site_bundle  # noqa: E402
import web.build as web_build  # noqa: E402
import web.map_network as map_network  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    patch_registry_load,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"
COMMIT_A = "a" * 40


@pytest.fixture(autouse=True)
def no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    orig_connect = socket.socket.connect

    def guarded_connect(self: socket.socket, address: Any) -> Any:
        host = address[0] if isinstance(address, tuple) and address else None
        if host in {"127.0.0.1", "::1", "localhost"}:
            return orig_connect(self, address)
        raise RuntimeError(f"tests must not touch external network: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def views(views_dir_open_core: Path) -> Path:
    return views_dir_open_core

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _write_synth_entry(
    papers_root: Path,
    paper_id: str,
    *,
    gene_id: str = SYNTH_GENE_A,
    gene_label: str = "SYNTH_GENE_A",
    quote_sentinel: str = "SENTINEL_VERBATIM_PAPER_SENTENCE_NEVER_EXPORTED",
) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.3", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"Synthetic benchmark paper {paper_id}",
        "year": 2026,
        "journal": "Synthetic Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": "synth_contrib",
            "agent": "synth-agent",
            "model": "synth-model-1",
        },
    }
    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "SYNTH_TISSUE"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    experiments = [
        {
            "experiment_id": "exp1",
            "locator": "Figure 1",
            "assay": "UNRESOLVED:SYNTH_ASSAY",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx1",
            "reported_n": "not_reported",
            "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    claims = [
        {
            "claim_id": "c01",
            "claim_kind": "biological",
            "subject": {"kind": "gene", "id": gene_id, "label": gene_label},
            "predicate": "increases",
            "object": {"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": quote_sentinel},
        }
    ]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _create_rich_map_sqlite(
    db_path: Path,
    *,
    build_commit: str = COMMIT_A[:7],
    built_at: str = "2026-12-08T12:00:00Z",
    n_links: int = 80,
    with_quote_col: bool = False,
    non_empty_evidence_summary: str | None = None,
) -> None:
    """Create a full-schema `a4b_map.sqlite` fixture with controllable row counts for pagination/hostile tests."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    try:
        quote_col = ", quote TEXT" if with_quote_col else ""
        conn.executescript(
            f"""
            CREATE TABLE meta (
                schema_version TEXT NOT NULL,
                built_at TEXT NOT NULL,
                build_commit TEXT NOT NULL,
                paper_count INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                link_count INTEGER NOT NULL,
                edge_count INTEGER NOT NULL,
                single_claim_link_count INTEGER NOT NULL,
                method_performance_claim_count INTEGER NOT NULL,
                open_targets_row_count INTEGER NOT NULL,
                license TEXT NOT NULL
            );
            CREATE TABLE papers (
                paper_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                journal TEXT,
                year INTEGER,
                doi TEXT,
                pmid TEXT,
                pmcid TEXT,
                url TEXT,
                schema_version TEXT,
                access_status TEXT,
                license TEXT,
                retracted INTEGER NOT NULL,
                contributor_handle TEXT,
                entry_rel TEXT,
                claim_count INTEGER NOT NULL
            );
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY,
                registry_id TEXT,
                label TEXT NOT NULL,
                kind TEXT NOT NULL,
                kind_label TEXT NOT NULL,
                namespace TEXT,
                taxon TEXT,
                has_registry_id INTEGER NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                registry_source TEXT,
                registry_type TEXT
            );
            CREATE TABLE links (
                link_id INTEGER PRIMARY KEY,
                link_key TEXT NOT NULL UNIQUE,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                directed INTEGER NOT NULL,
                predicate_family TEXT NOT NULL,
                predicate_family_label TEXT NOT NULL,
                status TEXT NOT NULL,
                direction_consensus TEXT NOT NULL,
                directions_agree INTEGER NOT NULL,
                directions_json TEXT NOT NULL,
                independence_rule TEXT NOT NULL,
                claim_count INTEGER NOT NULL,
                paper_count INTEGER NOT NULL,
                supporting_papers TEXT NOT NULL,
                context_json TEXT NOT NULL
            );
            CREATE TABLE claims (
                claim_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL,
                claim_kind TEXT NOT NULL,
                subject_id TEXT NOT NULL,
                predicate TEXT NOT NULL,
                predicate_label TEXT NOT NULL,
                predicate_family TEXT NOT NULL,
                direction TEXT NOT NULL,
                direction_label TEXT NOT NULL,
                object_id TEXT NOT NULL,
                significance TEXT,
                significance_label TEXT NOT NULL,
                link_key TEXT NOT NULL,
                taxon TEXT,
                disease_context TEXT,
                tissue_context TEXT,
                cell_type_context TEXT,
                context_json TEXT NOT NULL,
                dataset_ids_json TEXT,
                evidence_summary TEXT
                {quote_col}
            );
            CREATE INDEX idx_claims_link_key ON claims(link_key);
            CREATE INDEX idx_links_source ON links(source_id);
            CREATE INDEX idx_links_target ON links(target_id);
            CREATE INDEX idx_nodes_registry_id ON nodes(registry_id);
            """
        )

        # Anchor disease node + TP53 + TP53BP1 + N target genes
        node_rows: list[tuple[Any, ...]] = [
            ("disease:MONDO:9999001", "MONDO:9999001", "Synthetic Condition Alpha", "disease", "disease", "MONDO", None, 1, n_links, 4, "seed", "disease"),
            ("gene:ENSG00000141510", "ENSG00000141510", "TP53", "gene", "gene", "Ensembl", "NCBITaxon:9606", 1, 3, 2, "ensembl", "gene"),
            ("gene:ENSG00000067369", "ENSG00000067369", "TP53BP1", "gene", "gene", "Ensembl", "NCBITaxon:9606", 1, 2, 1, "ensembl", "gene"),
            ("gene:ENSG00000146648", "ENSG00000146648", "EGFR", "gene", "gene", "Ensembl", "NCBITaxon:9606", 1, 2, 1, "ensembl", "gene"),
        ]
        for i in range(n_links):
            gid = f"ENSG999{i:08d}"
            node_rows.append(
                (f"gene:{gid}", gid, f"TargetGene_{i:03d}", "gene", "gene", "Ensembl", "NCBITaxon:9606", 1, 1, 1, "ensembl", "gene")
            )
        conn.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", node_rows)

        paper_rows = [
            ("PMC9900001", "Paper 1", "J1", 2024, None, None, "PMC9900001", None, "0.3", "open_access_reuse", "CC-BY-4.0", 0, "c1", "papers/PMC9900/PMC9900001", n_links + 2),
            ("PMC9900002", "Paper 2", "J2", 2025, None, None, "PMC9900002", None, "0.3", "open_access_reuse", "CC-BY-4.0", 0, "c2", "papers/PMC9900/PMC9900002", 2),
        ]
        conn.executemany("INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", paper_rows)

        link_rows: list[tuple[Any, ...]] = []
        claim_rows: list[tuple[Any, ...]] = []
        edge_count = 0
        single_count = 0

        # Link 1: TP53 -> MONDO:9999001 (multi-paper edge)
        lk1 = "k_tp53_mondo"
        link_rows.append(
            (
                1,
                lk1,
                "gene:ENSG00000141510",
                "disease:MONDO:9999001",
                1,
                "increases",
                "increases",
                "edge",
                "increase",
                1,
                '["increase"]',
                "different_datasets",
                2,
                2,
                '["PMC9900001","PMC9900002"]',
                '{"taxon":"NCBITaxon:9606"}',
            )
        )
        edge_count += 1
        for p_idx, pid in enumerate(("PMC9900001", "PMC9900002"), start=1):
            c_vals: list[Any] = [
                f"{pid}.c01",
                pid,
                "biological",
                "gene:ENSG00000141510",
                "increases",
                "increases",
                "increases",
                "increase",
                "an increase",
                "disease:MONDO:9999001",
                "significant",
                "significant",
                lk1,
                "NCBITaxon:9606",
                None,
                None,
                None,
                '{"taxon":"NCBITaxon:9606"}',
                f'["GSE9900{p_idx}"]',
                non_empty_evidence_summary,
            ]
            if with_quote_col:
                c_vals.append("FORBIDDEN_QUOTE")
            claim_rows.append(tuple(c_vals))

        # Link 2: TP53BP1 <-> EGFR (undirected association)
        lk2 = "k_tp53bp1_egfr"
        link_rows.append(
            (
                2,
                lk2,
                "gene:ENSG00000067369",
                "gene:ENSG00000146648",
                0,
                "associated_with",
                "is associated with",
                "claim",
                "present",
                1,
                '["present"]',
                "different_paper_ids",
                1,
                1,
                '["PMC9900001"]',
                '{"taxon":"NCBITaxon:9606"}',
            )
        )
        single_count += 1
        c2_vals: list[Any] = [
            "PMC9900001.c02",
            "PMC9900001",
            "biological",
            "gene:ENSG00000067369",
            "associated_with",
            "is associated with",
            "associated_with",
            "present",
            "present",
            "gene:ENSG00000146648",
            "significant",
            "significant",
            lk2,
            "NCBITaxon:9606",
            None,
            None,
            None,
            '{"taxon":"NCBITaxon:9606"}',
            "[]",
            None,
        ]
        if with_quote_col:
            c2_vals.append("FORBIDDEN_QUOTE")
        claim_rows.append(tuple(c2_vals))

        # Links 3..n_links+2: TargetGene_i -> MONDO:9999001 (gives >50 links on MONDO:9999001 for pagination)
        for i in range(n_links):
            lid = 3 + i
            gid = f"gene:ENSG999{i:08d}"
            lkey = f"k_target_{i:04d}"
            is_edge = i < 5
            st = "edge" if is_edge else "claim"
            if is_edge:
                edge_count += 1
            else:
                single_count += 1
            link_rows.append(
                (
                    lid,
                    lkey,
                    gid,
                    "disease:MONDO:9999001",
                    1,
                    "decreases",
                    "decreases",
                    st,
                    "decrease",
                    1,
                    '["decrease"]',
                    "different_paper_ids",
                    1,
                    2 if is_edge else 1,
                    '["PMC9900001","PMC9900002"]' if is_edge else '["PMC9900001"]',
                    '{"taxon":"NCBITaxon:9606"}',
                )
            )
            ci_vals: list[Any] = [
                f"PMC9900001.t{i:04d}",
                "PMC9900001",
                "biological",
                gid,
                "decreases",
                "decreases",
                "decreases",
                "decrease",
                "a decrease",
                "disease:MONDO:9999001",
                "significant",
                "significant",
                lkey,
                "NCBITaxon:9606",
                None,
                None,
                None,
                '{"taxon":"NCBITaxon:9606"}',
                "[]",
                None,
            ]
            if with_quote_col:
                ci_vals.append("FORBIDDEN_QUOTE")
            claim_rows.append(tuple(ci_vals))

        conn.executemany("INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", link_rows)
        ph = ",".join("?" for _ in claim_rows[0])
        conn.executemany(f"INSERT INTO claims VALUES ({ph})", claim_rows)
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "0.1",
                built_at,
                build_commit,
                len(paper_rows),
                len(claim_rows),
                len(node_rows),
                len(link_rows),
                edge_count,
                single_count,
                0,
                0,
                "CC BY 4.0 (see LICENSE-DATA.md)",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _make_bundle_dir(
    root: Path,
    *,
    n_links: int = 80,
    build_fts: bool = True,
    with_quote_col: bool = False,
    non_empty_evidence_summary: str | None = None,
) -> Path:
    bundle = root / "bundle"
    (bundle / "site").mkdir(parents=True, exist_ok=True)
    (bundle / "map").mkdir(parents=True, exist_ok=True)
    (bundle / "site" / "index.html").write_text("<!doctype html><html><body>Home</body></html>\n", encoding="utf-8")
    (bundle / "site" / "map").mkdir(exist_ok=True)
    (bundle / "site" / "map" / "index.html").write_text("<html><body>Map</body></html>\n", encoding="utf-8")

    db_path = bundle / "map" / MAP_SQLITE_FILENAME
    _create_rich_map_sqlite(
        db_path,
        n_links=n_links,
        with_quote_col=with_quote_col,
        non_empty_evidence_summary=non_empty_evidence_summary,
    )
    if build_fts and not with_quote_col and non_empty_evidence_summary is None:
        build_fts_index(db_path, bundle / "map" / FTS_DB_FILENAME)
    return bundle


# ---------------------------------------------------------------- 1. API health, static-only, security headers, methods


def test_api_health_modes_methods_headers_and_no_leaks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _make_bundle_dir(tmp_path / "on", n_links=10, build_fts=True)

    # Static-only mode (enable_api=False) preserves /health and returns 404 on /api/*
    static_app = create_app(bundle, enable_api=False)
    static_client = TestClient(static_app)
    assert static_client.get("/health").status_code == 200
    assert static_client.get("/api/health").status_code == 404
    assert static_client.get("/api/search?q=TP53").status_code == 404
    assert static_client.get("/api/links?node=MONDO:9999001").status_code == 404

    # API-on mode
    app = create_app(bundle)
    client = TestClient(app)

    r_h = client.get("/api/health")
    assert r_h.status_code == 200
    h_doc = r_h.json()
    assert h_doc["ok"] is True
    assert h_doc["status"] == "ok"
    assert h_doc["api_version"] == "1"
    assert h_doc["build_commit"] == COMMIT_A[:7]
    assert h_doc["built_at"] == "2026-12-08T12:00:00Z"
    assert h_doc["indexed_links"] == 12
    assert h_doc["indexed_nodes"] == 14

    # P0 /health remains unchanged
    p0_h = client.get("/health")
    assert p0_h.status_code == 200
    assert p0_h.json()["status"] == "ok"
    assert "api_version" not in p0_h.json()

    # Security headers: no cookies, no CORS, nosniff, no-store, JSON content-type
    for ep in ("/api/health", "/api/search?q=TP53", "/api/links?node=MONDO:9999001"):
        resp = client.get(ep)
        assert resp.status_code == 200
        assert "application/json" in resp.headers.get("content-type", "")
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert "set-cookie" not in resp.headers
        assert not any(k.lower().startswith("access-control-") for k in resp.headers)
        assert str(tmp_path) not in resp.text

        # HEAD supported cleanly
        h_resp = client.head(ep)
        assert h_resp.status_code == 200
        assert h_resp.content == b""

        # Non-GET/HEAD -> 405 with Allow: GET, HEAD
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            m_resp = client.request(method, ep)
            assert m_resp.status_code == 405
            assert m_resp.headers.get("allow") == "GET, HEAD"
            assert m_resp.json() == {"error": "method not allowed"}

    # Unknown /api/* returns 404 JSON
    r_unk = client.get("/api/does-not-exist")
    assert r_unk.status_code == 404
    assert r_unk.json() == {"error": "not found"}

    # Unreadable / corrupted SQLite under /api/health returns generic 503 with zero path/traceback leaks
    with monkeypatch.context() as mp:
        def boom(_db: Path, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError(f"SECRET_PATH_LEAK {tmp_path}/secret.db")

        mp.setattr(a4b_server, "read_health_payload", boom)
        r_err = client.get("/api/health")
        assert r_err.status_code == 503
        assert "SECRET_PATH_LEAK" not in r_err.text
        assert str(tmp_path) not in r_err.text
        assert r_err.json() == {"error": "api unavailable"}

    # Obs 4: /api/health calls validate_map_sqlite_no_quotes ONCE per request with check_evidence_summary=False
    scan_calls: list[bool] = []
    orig_validate_nq = a4b_server.fts.validate_map_sqlite_no_quotes

    def spy_validate_nq(conn: sqlite3.Connection, *, check_evidence_summary: bool = True) -> None:
        scan_calls.append(check_evidence_summary)
        orig_validate_nq(conn, check_evidence_summary=check_evidence_summary)

    with monkeypatch.context() as mp:
        mp.setattr(a4b_server, "validate_map_sqlite_no_quotes", spy_validate_nq)
        mp.setattr(a4b_server.fts, "validate_map_sqlite_no_quotes", spy_validate_nq)
        r_h2 = client.get("/api/health")
        assert r_h2.status_code == 200
    assert scan_calls == [False]


# ---------------------------------------------------------------- 2. /api/search validation, FTS5 quoting, pagination


def test_api_search_pagination_filters_and_hostile_queries(tmp_path: Path) -> None:
    # 1050 links -> tests page=1..20 (max 1000) and >20 -> 400
    bundle = _make_bundle_dir(tmp_path / "search_big", n_links=1050, build_fts=True)
    client = TestClient(create_app(bundle))

    # Normal search for gene symbol and CURIE
    r_tp53 = client.get("/api/search?q=TP53&kind=all&page=1")
    assert r_tp53.status_code == 200
    d_tp53 = r_tp53.json()
    assert d_tp53["api_version"] == "1"
    assert d_tp53["page_size"] == 50
    assert len(d_tp53["nodes"]) == 1 and d_tp53["nodes"][0]["label"] == "TP53"
    assert len(d_tp53["links"]) == 1 and d_tp53["links"][0]["sk"] == "ENSG00000141510"

    r_curie = client.get("/api/search?q=MONDO:9999001&kind=link&page=1")
    assert r_curie.status_code == 200
    d_curie = r_curie.json()
    assert len(d_curie["links"]) == 50
    assert d_curie["nodes"] == []
    assert d_curie["total"] == 1000
    assert d_curie["total_capped"] is True
    assert d_curie["has_more"] is True

    # Pagination boundaries: page=20 returns 50 rows with has_more=False; page=21 -> 400
    r_p20 = client.get("/api/search?q=MONDO:9999001&kind=link&page=20")
    assert r_p20.status_code == 200
    d_p20 = r_p20.json()
    assert len(d_p20["links"]) == 50
    assert d_p20["has_more"] is False
    p1_keys = {(lk["s"], lk["sk"], lk["p"], lk["t"], lk["tk"], lk["var"]) for lk in d_curie["links"]}
    p20_keys = {(lk["s"], lk["sk"], lk["p"], lk["t"], lk["tk"], lk["var"]) for lk in d_p20["links"]}
    assert p1_keys.isdisjoint(p20_keys)
    for forbidden_key in ("link_id", "link_key", "target_id"):
        assert forbidden_key not in d_curie["links"][0]

    for bad_page in ("0", "-1", "21", "999", "abc", "1.5", "1e2"):
        r_bp = client.get(f"/api/search?q=TP53&page={quote(bad_page)}")
        assert r_bp.status_code == 400, f"page={bad_page!r} got {r_bp.status_code}"

    # kind allowlist filtering
    r_edge = client.get("/api/search?q=&kind=edge&page=1")
    assert r_edge.status_code == 200
    assert all(lk["st"] == "edge" for lk in r_edge.json()["links"])
    assert r_edge.json()["total"] == 6  # TP53 edge + 5 TargetGene edges

    r_undir = client.get("/api/search?q=&kind=undirected&page=1")
    assert r_undir.status_code == 200
    assert len(r_undir.json()["links"]) == 1
    assert r_undir.json()["links"][0]["u"] == 1

    r_gene = client.get("/api/search?q=EGFR&kind=gene&page=1")
    assert r_gene.status_code == 200
    assert len(r_gene.json()["nodes"]) == 1 and r_gene.json()["links"] == []

    for bad_kind in ("evil", "all' OR '1'='1", "links", "claims", "123"):
        r_bk = client.get(f"/api/search?q=TP53&kind={quote(bad_kind)}")
        assert r_bk.status_code == 400

    # Length boundary: 200 ok, 201 -> 400, 10 KB -> 400
    q_200 = "a" * 200
    q_201 = "a" * 201
    q_10k = "a" * 10240
    assert client.get(f"/api/search?q={q_200}").status_code == 200
    assert client.get(f"/api/search?q={q_201}").status_code == 400
    assert client.get(f"/api/search?q={q_10k}").status_code == 400

    # Control characters & NUL rejected with 400
    for ctrl in ("TP53\x00", "TP53\nDROP", "TP53\r", "TP53\x1b[31m", "TP53\x7f"):
        r_ctrl = client.get(f"/api/search?q={quote(ctrl)}")
        assert r_ctrl.status_code == 400

    # Hostile FTS5 operators MUST be quoted as plain words, NEVER parsed as operators
    assert quote_fts5_query('AND OR NOT NEAR * () : " \' -- ; DROP TABLE') == (
        '"AND" "OR" "NOT" "NEAR" "*" "()" ":" """" "\'" "--" ";" "DROP" "TABLE"'
    )
    # Wildcard '*' must not match TP53BP1 when searching TP53*
    r_star = client.get(f"/api/search?q={quote('TP53*')}&kind=node")
    assert r_star.status_code == 200
    assert [n["label"] for n in r_star.json()["nodes"]] == ["TP53"]

    # Boolean NOT must NOT invert to return all other nodes
    r_not = client.get(f"/api/search?q={quote('NOT TP53')}&kind=node")
    assert r_not.status_code == 200
    assert r_not.json()["nodes"] == []

    # Hostile query mix + odd Unicode + SQL text never 500s
    hostile_queries = [
        'AND OR NOT NEAR * () : " \' -- ; DROP TABLE',
        'NEAR(TP53 MONDO)',
        'title_text:TP53',
        '-TP53',
        '^TP53',
        '"""',
        "***",
        "🧬",
        "e\u0301",
        "\u202eTP53",
        "'; SELECT * FROM sqlite_master; --",
    ]
    for hq in hostile_queries:
        r_hq = client.get(f"/api/search?q={quote(hq)}")
        assert r_hq.status_code == 200, f"hostile query {hq!r} returned {r_hq.status_code}: {r_hq.text}"
        assert r_hq.json()["api_version"] == "1"


# ---------------------------------------------------------------- 3. /api/links validation & pagination


def test_api_links_validation_and_pagination(tmp_path: Path) -> None:
    bundle = _make_bundle_dir(tmp_path / "links_test", n_links=75, build_fts=True)
    client = TestClient(create_app(bundle))

    # Query by registry_id (MONDO:9999001 -> 76 touching links: TP53 + 75 TargetGenes)
    r_p1 = client.get("/api/links?node=MONDO:9999001&page=1")
    assert r_p1.status_code == 200
    d_p1 = r_p1.json()
    assert d_p1["api_version"] == "1"
    assert d_p1["total"] == 76
    assert len(d_p1["links"]) == 50
    assert d_p1["has_more"] is True
    assert d_p1["links"][0]["st"] == "edge"

    r_p2 = client.get("/api/links?node=MONDO:9999001&page=2")
    assert r_p2.status_code == 200
    d_p2 = r_p2.json()
    assert len(d_p2["links"]) == 26
    assert d_p2["has_more"] is False

    # Query by full node_id (disease:MONDO:9999001, gene:ENSG00000141510)
    r_nid = client.get("/api/links?node=disease:MONDO:9999001&page=1")
    assert r_nid.status_code == 200 and r_nid.json()["total"] == 76
    r_g = client.get("/api/links?node=ENSG00000141510")
    assert r_g.status_code == 200 and r_g.json()["total"] == 1

    # Valid ID not present in DB -> empty 200
    r_miss = client.get("/api/links?node=MONDO:8888888")
    assert r_miss.status_code == 200
    assert r_miss.json()["total"] == 0 and r_miss.json()["links"] == []

    # Hostile/invalid node IDs -> 400
    for bad_node in (
        "",
        "MONDO:123",
        "CHEBI:abc",
        "NCBITaxon:human",
        "UNRESOLVED:FAKE",
        "PENDING:FAKE",
        "../etc/passwd",
        "ENSG00000141510' OR '1'='1",
        "MONDO:9999001; DROP TABLE links",
        "gene:*",
        "gene:a\nb",
        "a" * 150,
        "foo:bar",
        "gene:foo:bar",
        "gene_set:UNRESOLVED:FAKE",
        "gene_set:MONDO:123",
        "knockdown gene:ENSG00000141510",
        "GO:0008219 of ",
        "measured_outcome:GO:0008219 of ",
        "GO:0008219 of bad id",
        "measured_outcome:GO:0008219 of bad id",
        "a of b of c",
        "measured_outcome:a of b of c",
        "GO:0008219 of ../etc",
        "measured_outcome:GO:0008219 of ../etc",
        "GO:0008219  of CL:0000625",
        "gene:TP53 of CL:0000625",
        "perturbation:knockout gene:TP53 of CL:0000625",
        "measured_outcome:GO:0008219 of UNRESOLVED:TP53",
    ):
        r_bad = client.get(f"/api/links?node={quote(bad_node)}")
        assert r_bad.status_code == 400, f"bad node {bad_node!r} got {r_bad.status_code}"

    # Invalid pages -> 400
    for bad_page in ("0", "-1", "101", "xyz"):
        assert client.get(f"/api/links?node=MONDO:9999001&page={bad_page}").status_code == 400

    # Unit & endpoint checks on perturbation, parentheses gene IDs (e.g. tA(AGC)D), gene_set:<source>:<id>, and <id> of <id>
    assert validate_node_id("perturbation:knockout gene:ENSG00000141510") == "perturbation:knockout gene:ENSG00000141510"
    for ok_node in (
        "tA(AGC)D",
        "gene:tA(AGC)D",
        "perturbation:knockout gene:tA(AGC)D",
        "gene_set:msigdb:HALLMARK_P53_PATHWAY",
        "perturbation:treatment chemical:CHEBI:9168",
        "GO:0008219 of CL:0000625",
        "measured_outcome:GO:0008219 of CL:0000625",
        "GO:0005488 of SPBC1778.05c",
        "measured_outcome:GO:0005488 of SPBC1778.05c",
        "measured_outcome:OBA:0000093 of ENSMUSG00000066551",
        "measured_outcome:GO:0005488 of tA(AGC)D",
    ):
        assert validate_node_id(ok_node) == ok_node
        assert is_full_node_id(ok_node) == (
            ok_node.startswith(("gene:", "perturbation:", "gene_set:", "measured_outcome:"))
        )
        assert client.get(f"/api/links?node={quote(ok_node)}").status_code == 200


def test_build_link_payload_populates_var_on_variant_links(tmp_path: Path) -> None:
    bundle = _make_bundle_dir(tmp_path / "var_bundle", n_links=1, build_fts=False)
    db_path = bundle / "map" / MAP_SQLITE_FILENAME
    conn = sqlite3.connect(db_path)
    try:
        # Insert two links sharing (source_id, predicate_family, target_id) with distinct doses/context
        k1 = json.dumps(["increases", [json.dumps({"node": "gene:ENSG00000141510", "dose": {"value": 5, "unit": "uM"}}), json.dumps({"node": "disease:MONDO:9999001"})], "{}", None, []], sort_keys=True)
        k2 = json.dumps(["increases", [json.dumps({"node": "gene:ENSG00000141510", "dose": {"value": 20, "unit": "uM"}}), json.dumps({"node": "disease:MONDO:9999001"})], "{}", {"type": "two_group", "comparator": {"label": "vehicle"}}, []], sort_keys=True)
        conn.execute("UPDATE links SET link_key = ? WHERE link_id = 1", (k1,))
        conn.execute("UPDATE claims SET link_key = ? WHERE link_key = 'k_tp53_mondo'", (k1,))
        conn.execute(
            "INSERT INTO links VALUES (99, ?, 'gene:ENSG00000141510', 'disease:MONDO:9999001', 1, 'increases', 'increases', 'claim', 'increase', 1, '[\"increase\"]', 'different_paper_ids', 1, 1, '[\"PMC9900002\"]', '{\"taxon\":\"NCBITaxon:9606\"}')",
            (k2,),
        )
        conn.execute(
            "INSERT INTO claims VALUES ('PMC9900002.var2', 'PMC9900002', 'biological', 'gene:ENSG00000141510', 'increases', 'increases', 'increases', 'increase', 'an increase', 'disease:MONDO:9999001', 'significant', 'significant', ?, 'NCBITaxon:9606', NULL, NULL, NULL, '{\"taxon\":\"NCBITaxon:9606\"}', '[]', NULL)",
            (k2,),
        )
        conn.commit()
    finally:
        conn.close()

    fts_path = bundle / "map" / FTS_DB_FILENAME
    build_fts_index(db_path, fts_path)
    client = TestClient(create_app(bundle))
    l_res = client.get("/api/links?node=ENSG00000141510").json()
    vars_tp53 = [lk["var"] for lk in l_res["links"]]
    assert any("5 uM" in v for v in vars_tp53)
    assert any("20 uM" in v and "vs. vehicle" in v for v in vars_tp53)
    # Single-variant link (TP53BP1 -> EGFR) keeps var == ""
    s_res = client.get("/api/search?q=TP53BP1&kind=link").json()
    assert s_res["links"][0]["var"] == ""


@pytest.mark.slow
def test_real_papers_export_focal_svg_and_registry_nodes_pass_api_links(
    tmp_path: Path, real_corpus_site_bundle: dict[str, Any]
) -> None:
    exp_dir: Path = real_corpus_site_bundle["exp_dir"]
    rel_dir: Path = real_corpus_site_bundle["rel_dir"]
    site_dir: Path = real_corpus_site_bundle["site_dir"]
    cm = json.loads((exp_dir / "claims_map.json").read_text(encoding="utf-8"))
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")

    # Verify static/Pages compatibility without fastapi (isolated -I subprocess)
    isolated_code = (
        "import sys; sys.modules['fastapi'] = None; "
        f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
        "import web.build as wb; "
        "assert wb._is_valid_api_node_id('perturbation:knockout gene:ENSG00000141510'); "
        "assert not wb._is_valid_api_node_id('measured_outcome:cell growth')"
    )
    subprocess.run([sys.executable, "-I", "-c", isolated_code], check=True)

    bundle = tmp_path / "bundle"
    shutil.copytree(site_dir, bundle / "site")
    shutil.copytree(rel_dir, bundle / "map")
    build_fts_index(bundle / "map" / MAP_SQLITE_FILENAME, bundle / "map" / FTS_DB_FILENAME)
    client = TestClient(create_app(bundle))

    import re as _re
    focal_node_ids = _re.findall(r'data-cmap-node-id="([^"]+)"', map_html)
    assert len(focal_node_ids) >= 5
    for nid in focal_node_ids:
        assert validate_node_id(nid) == nid
        resp = client.get(f"/api/links?node={quote(nid)}")
        assert resp.status_code == 200, f"focal node {nid!r} failed /api/links: {resp.status_code}"
        assert resp.json()["total"] >= 1

    # Non-registry / label-keyed focal nodes omit data-cmap-node-id while keeping label click search
    focal_groups = _re.findall(r'<g class="cmap-node-group"[^>]*>', map_html)
    assert len(focal_groups) >= 5
    assert all('data-cmap-node-label="' in tag for tag in focal_groups)
    non_reg_ids = {str(nd["id"]) for nd in cm["nodes"] if not nd.get("has_registry_id")}
    assert len(non_reg_ids) >= 1
    assert not (non_reg_ids & set(focal_node_ids))

    # Deterministic check: non-registry "measured_outcome:cell growth" emits label but omits data-cmap-node-id
    synth_nodes = {
        "perturbation:knockout gene:ENSG00000141510": {
            "id": "perturbation:knockout gene:ENSG00000141510",
            "label": "TP53 knockout",
            "key": "knockout gene:ENSG00000141510",
            "n_papers": 2,
            "n_claims": 2,
            "has_registry_id": True,
        },
        "measured_outcome:cell growth": {
            "id": "measured_outcome:cell growth",
            "label": "cell growth",
            "key": "cell growth",
            "n_papers": 2,
            "n_claims": 2,
            "has_registry_id": False,
        },
    }
    synth_links = [
        {
            "key": "tp53_ko|decreases|cell_growth|all",
            "source": "perturbation:knockout gene:ENSG00000141510",
            "target": "measured_outcome:cell growth",
            "predicate": "decreases",
            "predicate_label": "decreases",
            "predicate_families": ["causal"],
            "directed": True,
            "directions": ["decrease"],
            "directions_agree": True,
            "n_papers": 2,
            "n_claims": 2,
            "status": "edge",
            "papers": [{"paper_id": "PMC9000001"}, {"paper_id": "PMC9000002"}],
        }
    ]
    synth_svg = web_build._render_claims_map_focal_svg({"links": synth_links}, synth_nodes)
    assert 'data-cmap-node-label="cell growth"' in synth_svg
    assert 'data-cmap-node-id="measured_outcome:cell growth"' not in synth_svg
    assert 'data-cmap-node-id="perturbation:knockout gene:ENSG00000141510"' in synth_svg

    # Every has_registry_id node (including all perturbations) passes validate_node_id & /api/links HTTP 200
    reg_nodes = [nd for nd in cm["nodes"] if nd.get("has_registry_id")]
    pert_nodes = [nd for nd in reg_nodes if str(nd["id"]).startswith("perturbation:")]
    assert len(pert_nodes) >= 1
    assert any(" of " in str(nd["id"]) for nd in reg_nodes)
    for nd in reg_nodes:
        nid = str(nd["id"])
        assert validate_node_id(nid) == nid
        resp = client.get(f"/api/links?node={quote(nid)}")
        assert resp.status_code == 200, f"registry node {nid!r} failed /api/links: {resp.status_code}"
        assert resp.json()["total"] >= 1


# ---------------------------------------------------------------- 4. 250ms Progress handler timeout -> HTTP 503


def test_progress_handler_timeout_returns_503(tmp_path: Path) -> None:
    bundle = _make_bundle_dir(tmp_path / "timeout_test", n_links=60, build_fts=True)

    # Real SQLite progress handler interrupting queries via expired 0.0s deadline on step 1
    app = create_app(bundle, query_timeout_seconds=0.0, progress_steps=1)
    client = TestClient(app)

    r_s = client.get("/api/search?q=MONDO:9999001")
    assert r_s.status_code == 503
    assert r_s.json() == {"error": "query timed out"}
    assert r_s.headers.get("cache-control") == "no-store"
    assert r_s.headers.get("x-content-type-options") == "nosniff"
    assert str(tmp_path) not in r_s.text

    r_l = client.get("/api/links?node=MONDO:9999001")
    assert r_l.status_code == 503
    assert r_l.json() == {"error": "query timed out"}
    assert r_l.headers.get("cache-control") == "no-store"
    assert r_l.headers.get("x-content-type-options") == "nosniff"

    # Verify default timeout constant is 1500 ms and real slow query is interrupted
    assert a4b_server.fts.QUERY_TIMEOUT_SECONDS == 1.500
    conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(QueryTimeoutError, match="20 ms"):
            a4b_server.fts.run_with_progress_timeout(
                conn,
                lambda: conn.execute(
                    "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x+1 FROM cnt WHERE x < 100000000) "
                    "SELECT MAX(x) FROM cnt"
                ).fetchall(),
                timeout_seconds=0.02,
                steps=500,
            )
    finally:
        conn.close()


# ---------------------------------------------------------------- 5. Zero-quotes & immutable read-only invariants


def test_zero_quotes_invariant_across_export_sqlite_fts_and_api(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    sentinel = "SENTINEL_VERBATIM_PAPER_SENTENCE_NEVER_EXPORTED"
    papers_root = tmp_path / "papers"
    e1 = _write_synth_entry(papers_root, "PMC9900101", gene_id=SYNTH_GENE_A, gene_label="SYNTH_GENE_A", quote_sentinel=sentinel)
    e2 = _write_synth_entry(papers_root, "PMC9900102", gene_id=SYNTH_GENE_B, gene_label="SYNTH_GENE_B", quote_sentinel=sentinel)
    assert validate_entry(e1, reg=reg) == []
    assert validate_entry(e2, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, include_share_alike=False, reg=reg)
    rel_dir = tmp_path / "release"
    build_map_sqlite_release(
        exp_dir,
        rel_dir,
        papers_root=papers_root,
        repo_root=REPO_ROOT,
        reg=reg,
        built_at="2026-12-08T12:00:00Z",
        build_commit=COMMIT_A[:7],
    )

    db_path = rel_dir / MAP_SQLITE_FILENAME
    conn = sqlite3.connect(db_path)
    try:
        claim_cols = [str(r[1]).lower() for r in conn.execute("PRAGMA table_info(claims)").fetchall()]
        assert "quote" not in claim_cols
        assert "evidence_summary" in claim_cols
        non_empty = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE evidence_summary IS NOT NULL AND TRIM(evidence_summary) != ''"
        ).fetchone()[0]
        assert non_empty == 0
    finally:
        conn.close()

    # Build FTS index and test API over real built a4b_map.sqlite
    bundle = tmp_path / "real_bundle"
    (bundle / "site").mkdir(parents=True)
    (bundle / "site" / "index.html").write_text("<html><body>OK</body></html>\n", encoding="utf-8")
    shutil.copytree(rel_dir, bundle / "map")
    fts_path = bundle / "map" / FTS_DB_FILENAME
    build_fts_index(bundle / "map" / MAP_SQLITE_FILENAME, fts_path)

    # Simulate ProtectHome=read-only: chmod map/ 0555 and sqlite files 0444
    os.chmod(bundle / "map" / MAP_SQLITE_FILENAME, 0o444)
    os.chmod(fts_path, 0o444)
    os.chmod(bundle / "map", 0o555)
    try:
        client = TestClient(create_app(bundle))
        r_s = client.get("/api/search?q=SYNTH_GENE_A")
        assert r_s.status_code == 200
        assert sentinel not in r_s.text
        assert '"quote"' not in r_s.text.lower()
        assert len(r_s.json()["links"]) >= 1

        r_l = client.get(f"/api/links?node={DISEASE}")
        assert r_l.status_code == 200
        assert sentinel not in r_l.text
        assert '"quote"' not in r_l.text.lower()
        assert r_l.json()["total"] >= 2
    finally:
        os.chmod(bundle / "map", 0o755)
        os.chmod(bundle / "map" / MAP_SQLITE_FILENAME, 0o644)
        os.chmod(fts_path, 0o644)

    # Runtime rejection if a4b_map.sqlite has quote column or non-empty evidence_summary
    bad_q_bundle = _make_bundle_dir(tmp_path / "bad_q", n_links=2, build_fts=False, with_quote_col=True)
    with pytest.raises(ValueError, match="quote"):
        validate_bundle_dir(bad_q_bundle)

    bad_ev_bundle = _make_bundle_dir(
        tmp_path / "bad_ev", n_links=2, build_fts=False, non_empty_evidence_summary="Leaked sentence"
    )
    with pytest.raises(ValueError, match="evidence_summary"):
        validate_bundle_dir(bad_ev_bundle)

    with pytest.raises(ValueError, match="quote"):
        assert_no_quote_fields({"links": [{"quote": "oops"}]})


# ---------------------------------------------------------------- 6. deploy_site.py FTS5 build & local dev CLI


def test_deploy_site_builds_readonly_fts_index_before_8081_smoke_and_local_dev_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_src = tmp_path / "site_src"
    rel_src = tmp_path / "rel_src"
    wheels_src = tmp_path / "wheels_src"
    site_src.mkdir()
    rel_src.mkdir()
    wheels_src.mkdir()
    (site_src / "index.html").write_text("<html><body>Home</body></html>\n", encoding="utf-8")
    (wheels_src / "a4b-0.1.0-py3-none-any.whl").write_bytes(b"stub\n")

    db_src = rel_src / MAP_SQLITE_FILENAME
    _create_rich_map_sqlite(db_src, build_commit=COMMIT_A[:7], n_links=10)
    db_sha = hashlib.sha256(db_src.read_bytes()).hexdigest()
    (rel_src / f"{MAP_SQLITE_FILENAME}.sha256").write_text(f"{db_sha}  {MAP_SQLITE_FILENAME}\n", encoding="utf-8")
    (rel_src / "LICENSE-DATA.md").write_text("CC BY 4.0\n", encoding="utf-8")

    bundle_out = tmp_path / "bundle_out"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_src, bundle_out, build_commit=COMMIT_A)

    def _fake_venv_with_src(staging_dir: Path) -> Path:
        vpy = staging_dir / "venv" / "bin" / "python"
        vpy.parent.mkdir(parents=True, exist_ok=True)
        # Wrapper script adding REPO_ROOT/src so `-P -m a4b.server*` works without pip wheel build
        vpy.write_text(
            f'#!/bin/bash\nexport PYTHONPATH="{REPO_ROOT / "src"}"\nexec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        vpy.chmod(0o755)
        return vpy

    deploy_root = tmp_path / "deploy_root"
    smoke_saw_fts: list[bool] = []
    orig_smoke_srv = deploy_site._smoke_check_server

    def spy_smoke_srv(staging_dir: Path, manifest: dict[str, Any], **kw: Any) -> None:
        smoke_saw_fts.append((staging_dir / "map" / FTS_DB_FILENAME).is_file())
        orig_smoke_srv(staging_dir, manifest, **kw)

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", lambda stg, *, python_bin: _fake_venv_with_src(stg))
        mp.setattr(deploy_site, "_smoke_check_server", spy_smoke_srv)
        rc, res = deploy_site.deploy_site(
            deploy_root, source_dir=bundle_out, smoke_port=_free_port(), skip_restart=True
        )
    assert rc == 0 and res["status"] == "deployed"
    assert smoke_saw_fts == [True]

    active_rel = (deploy_root / "current").resolve(strict=True)
    built_fts = active_rel / "map" / FTS_DB_FILENAME
    assert built_fts.is_file() and not built_fts.is_symlink()
    assert (built_fts.stat().st_mode & 0o777) == 0o644
    # Original a4b_map.sqlite checksum remains untouched
    assert hashlib.sha256((active_rel / "map" / MAP_SQLITE_FILENAME).read_bytes()).hexdigest() == db_sha

    # Verify read-only queries work on the deploy-built FTS5 index
    s_res = query_fts_search(built_fts, q="TP53", kind="all", page=1)
    assert len(s_res["nodes"]) == 1 and len(s_res["links"]) == 1
    l_res = query_node_links(active_rel / "map" / MAP_SQLITE_FILENAME, node="MONDO:9999001", page=1)
    assert l_res["total"] == 11

    # Local dev CLI (`python -m a4b.server --bundle ...`) auto-builds FTS in temp when absent without writing to bundle
    ro_bundle = _make_bundle_dir(tmp_path / "ro_bundle", n_links=5, build_fts=False)
    os.chmod(ro_bundle / "map", 0o555)
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "a4b.server", "--bundle", str(ro_bundle), "--host", "127.0.0.1", "--port", str(port)],
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"server exited: {proc.stderr.read() if proc.stderr else ''}")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                conn.request("GET", "/api/health")
                resp = conn.getresponse()
                body = resp.read()
                conn.close()
                if resp.status == 200 and json.loads(body)["api_version"] == "1":
                    ready = True
                    break
            except OSError:
                time.sleep(0.1)
        assert ready, "local dev server did not expose /api/health"
        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        conn2.request("GET", "/api/search?q=TP53")
        r2 = conn2.getresponse()
        d2 = json.loads(r2.read())
        conn2.close()
        assert r2.status == 200 and len(d2["links"]) == 1
        assert not (ro_bundle / "map" / FTS_DB_FILENAME).exists()
    finally:
        os.chmod(ro_bundle / "map", 0o755)
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)


# ---------------------------------------------------------------- 7. JS VM tests: API progressive enhancement & static fallback


def _find_node_binary() -> Path | None:
    on_path = shutil.which("node")
    if on_path:
        return Path(on_path)
    candidate = Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node"
    if candidate.is_file():
        return candidate
    return None


def test_map_js_api_upgrade_pagination_and_static_fallback_in_node(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    from tests.test_map_full_search import _extract_claims_map_tree, _make_synthetic_claims_map

    cm = _make_synthetic_claims_map(n_edges=2, n_single=220)
    id_remap: dict[str, tuple[str, str, bool]] = {"n:hub": ("gene:ENSG00000141510", "ENSG00000141510", True)}
    for idx, nd in enumerate(cm["nodes"]):
        nid = nd["id"]
        if nid == "n:hub":
            new_id, new_key, has_reg = id_remap["n:hub"]
        elif idx == 1:
            # Keep one focal non-registry node so we verify it omits data-cmap-node-id and searches by label
            new_id, new_key, has_reg = "measured_outcome:cell growth", "cell growth", False
            nd["kind"] = "measured_outcome"
            nd["label"] = "cell growth"
        else:
            gid = f"ENSG999{idx:08d}"
            new_id, new_key, has_reg = f"gene:{gid}", gid, True
        id_remap[nid] = (new_id, new_key, has_reg)
        nd["id"] = new_id
        nd["key"] = new_key
        nd["has_registry_id"] = has_reg
    for lk in cm["links"]:
        lk["source"] = id_remap[lk["source"]][0]
        lk["target"] = id_remap[lk["target"]][0]

    html_str = web_build._render_claims_map_body(
        {"claims_map": cm, "observed_disease_edges": [], "excluded_entries": [], "counts": {"papers_in_export": 1}},
        links_src="links.json",
        graph_src="graph.json",
    )
    assert 'data-cmap-node-id="gene:ENSG00000141510"' in html_str
    assert 'data-cmap-node-id="measured_outcome:cell growth"' not in html_str
    assert 'data-cmap-node-label="cell growth"' in html_str
    tree = _extract_claims_map_tree(html_str)

    full_payload = map_network.build_map_links_payload(
        cm,
        format_context=web_build._format_context_summary,
        format_variant=web_build._link_variant_note,
        ind_rules=cm["independence_rules"],
        sort_key_fn=web_build._map_link_sort_key,
    )
    api_page1_rows = [{**full_payload["links"][i], "s": f"API_ROW_{i}"} for i in range(50)]
    api_page2_rows = [{**full_payload["links"][50], "s": "API_ROW_50_PAGE2"}]
    api_node_rows = [{**full_payload["links"][0], "s": "API_NODE_LINK_0"}]

    runner = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const appPath = process.argv[2];
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(appPath, 'utf8');
const violations = [];
const fetchedUrls = [];

class El {
  constructor(tag, attrs) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attrs = {};
    this._style = {};
    this._text = '';
    this._className = '';
    this._value = '';
    this.hidden = false;
    this.listeners = {};
    this.classList = {
      toggle(c, on) {
        const s = new Set(this._owner._className.split(/\s+/).filter(Boolean));
        if (on === undefined ? !s.has(c) : on) s.add(c); else s.delete(c);
        this._owner._className = Array.from(s).join(' ');
      },
      _owner: null,
      contains(c) { return this._owner._className.split(/\s+/).includes(c); },
      add(c) { this.toggle(c, true); },
      remove(c) { this.toggle(c, false); }
    };
    this.classList._owner = this;
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'class') this._className = v; else this.attrs[k] = v;
      if (k === 'hidden') this.hidden = true;
      if (k === 'value') this._value = v;
    }
  }
  get style() { return this._style; }
  get className() { return this._className; }
  set className(v) { this._className = String(v); }
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
  set innerHTML(v) { violations.push('innerHTML'); }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this.tagName === '#TEXT' ? this._text : this.children.map(c => c.textContent || '').join(''); }
  set textContent(v) { const t = new El('#text'); t._text = String(v == null ? '' : v); this.children = [t]; }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); return ch; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  fire(type, ev) { (this.listeners[type] || []).forEach(fn => fn(Object.assign({ type, target: this }, ev || {}))); }
  click() { this.fire('click'); }
  focus() {}
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const m = sel.match(/^(\w+)?(?:\.([\w-]+))?(?:\[([^=\]]+)(?:="([^"]*)")?\])?$/);
    if (!m) return [];
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch.tagName !== '#TEXT') {
          let ok = true;
          if (m[1] && ch.tagName !== m[1].toUpperCase()) ok = false;
          if (ok && m[2] && !ch._className.split(/\s+/).includes(m[2])) ok = false;
          if (ok && m[3]) {
            const val = ch.getAttribute(m[3]);
            if (m[4] !== undefined ? val !== m[4] : val === null) ok = false;
          }
          if (ok) out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

function build(node) {
  if (typeof node === 'string') { const t = new El('#text'); t._text = node; return t; }
  const el = new El(node.tag, node.attrs);
  for (const ch of node.children || []) el.appendChild(build(ch));
  return el;
}

const body = new El('body');
const root = build(spec.tree);
body.appendChild(root);
function findById(id) {
  let hit = null;
  const walk = (n) => { for (const c of n.children) { if (hit) return; if (c.attrs && c.attrs.id === id) { hit = c; return; } walk(c); } };
  walk(body);
  return hit;
}

const document = {
  documentElement: { dataset: { theme: 'light' }, setAttribute() {}, getAttribute() { return null; } },
  body,
  createElement: (tag) => new El(tag),
  createTextNode: (t) => { const n = new El('#text'); n._text = String(t); return n; },
  getElementById: (id) => findById(id),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  querySelector: (sel) => body.querySelectorAll(sel)[0] || null,
  addEventListener: () => {}
};

const sandbox = {
  document,
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { protocol: spec.protocol || 'https:', search: '', hash: '' } },
  navigator: {},
  AbortController: spec.no_abort ? undefined : class FakeAbort { constructor() { this.signal = { aborted: false }; } abort() { this.signal.aborted = true; } },
  setTimeout: (fn) => { if (spec.trigger_timeout && typeof fn === 'function') fn(); return 1; },
  clearTimeout: () => {},
  URLSearchParams,
  console,
  fetch: (url) => {
    const s = String(url);
    fetchedUrls.push(s);
    if (s === '/api/health') {
      if (spec.health_ok) {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ ok: true, status: 'ok', api_version: '1', build_commit: 'aaaaaaa', indexed_links: 25000 }) });
      }
      return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({ error: 'not found' }) });
    }
    if (s.startsWith('/api/search')) {
      if (spec.fail_search) {
        return Promise.resolve({ ok: false, status: 503, json: () => Promise.resolve({ error: 'query timed out' }) });
      }
      if (spec.stall_search_body) {
        return Promise.resolve({ ok: true, status: 200, json: () => new Promise(() => {}) });
      }
      if (s.indexOf('page=2') >= 0) {
        return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ api_version: '1', total: 51, has_more: false, links: spec.api_page2 }) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ api_version: '1', total: 51, has_more: true, links: spec.api_page1 }) });
    }
    if (s.startsWith('/api/links')) {
      if (spec.fail_links_400) {
        return Promise.resolve({ ok: false, status: 400, json: () => Promise.resolve({ error: 'invalid node id' }) });
      }
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve({ api_version: '1', total: 1, has_more: false, links: spec.api_node }) });
    }
    if (s === 'links.json') {
      return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(spec.static_links) });
    }
    return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
  }
};
sandbox.location = sandbox.window.location;

const ctx = vm.createContext(sandbox);
vm.runInContext(code, ctx);

async function settle() {
  for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r));
}

setImmediate(async () => {
  await settle();
  const inp = findById('claims-map-filter');
  const dyn = root.querySelector('[data-cmap-dynamic]');
  const count = findById('claims-map-count');
  const tabAll = root.querySelector('[data-cmap-tab="all"]');
  const tabEdge = root.querySelector('[data-cmap-tab="edge"]');

  // 1. Type search query
  inp.value = 'hubgene';
  inp.fire('input');
  await settle();
  const afterTypeCount = count.textContent;
  const afterTypeText = dyn.textContent;
  const afterTypeRows = dyn.children.filter(c => c.tagName === 'DETAILS').length;

  // 2. Click load next page if present
  const nextBtn = dyn.children.filter(c => c.tagName === 'BUTTON')[0] || null;
  let afterPage2Rows = afterTypeRows;
  let afterPage2Text = afterTypeText;
  if (nextBtn) {
    nextBtn.click();
    await settle();
    afterPage2Rows = dyn.children.filter(c => c.tagName === 'DETAILS').length;
    afterPage2Text = dyn.textContent;
  }

  // 3. Blocker 2: Clear search -> re-search same query MUST request page=1 (never page=2)
  inp.value = '';
  inp.fire('input');
  await settle();
  inp.value = 'hubgene';
  inp.fire('input');
  await settle();
  const afterClearResearchRows = dyn.children.filter(c => c.tagName === 'DETAILS').length;
  const searchHubUrls = fetchedUrls.filter(u => u.indexOf('/api/search?q=hubgene') === 0);

  // 4. Obs 1: Select Edges tab, then click focal SVG node -> tab resets to All
  if (tabEdge) tabEdge.click();
  await settle();
  const svgNode = root.querySelector('[data-cmap-node-id]');
  const svgNodeLabel = svgNode ? (svgNode.getAttribute('data-cmap-node-label') || '') : '';
  const svgNodeId = svgNode ? (svgNode.getAttribute('data-cmap-node-id') || '') : '';
  if (svgNode) svgNode.click();
  await settle();
  const afterNodeText = dyn.textContent;
  const tabAllSelectedAfterSvg = tabAll ? tabAll.getAttribute('aria-selected') : null;
  const tabEdgeSelectedAfterSvg = tabEdge ? tabEdge.getAttribute('aria-selected') : null;

  // 5. Subsequent search after node lookup (verifies HTTP 400 on /api/links did NOT poison apiMode)
  inp.value = 'EGFR & BRCA1=1#2';
  inp.fire('input');
  await settle();
  const after400SubsequentRows = dyn.children.filter(c => c.tagName === 'DETAILS').length;

  // 6. Encoded node-ID click (space + colon in perturbation ID)
  if (svgNode) {
    svgNode.setAttribute('data-cmap-node-id', 'perturbation:knockout gene:ENSG00000141510');
    svgNode.click();
    await settle();
  }

  const polluted = vm.runInContext('(function(){var o={};return ["polluted"].filter(function(k){return k in o;});})()', ctx);
  process.stdout.write(JSON.stringify({
    fetchedUrls,
    searchHubUrls,
    svgNodeLabel,
    svgNodeId,
    afterTypeCount,
    afterTypeText,
    afterTypeRows,
    afterPage2Rows,
    afterPage2Text,
    afterClearResearchRows,
    afterNodeText,
    tabAllSelectedAfterSvg,
    tabEdgeSelectedAfterSvg,
    after400SubsequentRows,
    violations,
    polluted
  }));
});
"""
    runner_path = tmp_path / "p1_app_runner.js"
    runner_path.write_text(runner, encoding="utf-8")

    def run_case(
        *,
        health_ok: bool,
        fail_search: bool,
        fail_links_400: bool = False,
        protocol: str = "https:",
        trigger_timeout: bool = False,
        stall_search_body: bool = False,
        no_abort: bool = False,
    ) -> dict[str, Any]:
        spec = {
            "tree": tree,
            "health_ok": health_ok,
            "fail_search": fail_search,
            "fail_links_400": fail_links_400,
            "protocol": protocol,
            "trigger_timeout": trigger_timeout,
            "stall_search_body": stall_search_body,
            "no_abort": no_abort,
            "api_page1": api_page1_rows,
            "api_page2": api_page2_rows,
            "api_node": api_node_rows,
            "static_links": full_payload,
        }
        proc = subprocess.run(
            [str(node_bin), str(runner_path), str(REPO_ROOT / "web" / "assets" / "app.js")],
            input=json.dumps(spec),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout)

    # Case A: /api/health succeeds -> uses /api/search, paginates page 2, clear resets to page 1, SVG click resets tab & calls /api/links
    res_api = run_case(health_ok=True, fail_search=False)
    assert res_api["violations"] == [] and res_api["polluted"] == []
    assert res_api["afterTypeRows"] == 50
    assert "API_ROW_0" in res_api["afterTypeText"]
    assert res_api["afterPage2Rows"] == 51
    assert "API_ROW_50_PAGE2" in res_api["afterPage2Text"]
    assert res_api["afterClearResearchRows"] == 50
    assert res_api["searchHubUrls"] == [
        "/api/search?q=hubgene&kind=link&view=bundle&page=1",
        "/api/search?q=hubgene&kind=link&view=bundle&page=2",
        "/api/search?q=hubgene&kind=link&view=bundle&page=1",
    ]
    assert "API_NODE_LINK_0" in res_api["afterNodeText"]
    assert res_api["tabAllSelectedAfterSvg"] == "true"
    assert res_api["tabEdgeSelectedAfterSvg"] == "false"
    assert res_api["svgNodeId"]
    assert any(u.startswith(f"/api/links?node={quote(res_api['svgNodeId'])}") for u in res_api["fetchedUrls"])
    assert any(u.startswith("/api/links?node=perturbation%3Aknockout%20gene%3AENSG00000141510") for u in res_api["fetchedUrls"])
    assert any(u.startswith("/api/search?q=EGFR%20%26%20BRCA1%3D1%232") for u in res_api["fetchedUrls"])
    assert "links.json" not in res_api["fetchedUrls"]

    # Case B: /api/links returns HTTP 400 -> does NOT poison apiMode, falls back to label search & keeps API active
    res_400 = run_case(health_ok=True, fail_search=False, fail_links_400=True)
    assert res_400["violations"] == [] and res_400["polluted"] == []
    assert "links.json" not in res_400["fetchedUrls"]
    assert res_400["svgNodeLabel"]
    assert any(u.startswith("/api/links?") for u in res_400["fetchedUrls"])
    assert any(u.startswith(f"/api/search?q={quote(res_400['svgNodeLabel'])}") for u in res_400["fetchedUrls"])
    assert any(u.startswith("/api/search?q=EGFR%20%26%20BRCA1%3D1%232") for u in res_400["fetchedUrls"])
    assert res_400["after400SubsequentRows"] == 50

    # Case C: /api/health returns 404 -> falls back seamlessly to static links.json
    res_pages = run_case(health_ok=False, fail_search=False)
    assert res_pages["violations"] == [] and res_pages["polluted"] == []
    assert "links.json" in res_pages["fetchedUrls"]
    assert not any(u.startswith("/api/search") for u in res_pages["fetchedUrls"])
    assert res_pages["afterTypeRows"] == 200

    # Case D: /api/health succeeds, but /api/search returns 503 -> falls back seamlessly to static links.json!
    res_broken = run_case(health_ok=True, fail_search=True)
    assert res_broken["violations"] == [] and res_broken["polluted"] == []
    assert any(u.startswith("/api/search") for u in res_broken["fetchedUrls"])
    assert "links.json" in res_broken["fetchedUrls"]
    assert res_broken["afterTypeRows"] == 200

    # Case E (m39): file:// pages NEVER probe /api/health
    res_file = run_case(health_ok=True, fail_search=False, protocol="file:")
    assert not any(u.startswith("/api/") for u in res_file["fetchedUrls"])

    # Case F (F10): fetchJsonTimeout handles stalled body even without AbortController
    res_stall = run_case(health_ok=True, fail_search=False, trigger_timeout=True, stall_search_body=True, no_abort=True)
    assert res_stall["violations"] == [] and not any(u.startswith("/api/search") for u in res_stall["fetchedUrls"])


def test_map_network_js_api_links_upgrade_and_fallback_in_node(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    js_path = REPO_ROOT / "web" / "assets" / "map_network.js"
    payload = {
        "v": 1,
        "meta": {
            "total_nodes": 2,
            "total_links": 5,
            "shown_nodes": 2,
            "shown_links": 1,
            "components": 1,
            "multi_paper_nodes": 1,
            "edges_2plus": 1,
            "truncated": True,
        },
        "nodes": [
            [0, "AlphaDisease", "disease", "MONDO:9999001", 1, 2, 2, 1, 0, 0.0, 0.0],
            [1, "BetaGene", "gene", "ENSG99900000001", 1, 1, 1, 1, 0, 20.0, 0.0],
            [2, "knockdown of PTGS2", "drug_or_perturbation", "knockdown gene:ENSG00000073792", 1, 2, 3, 1, 0, 40.0, 0.0],
        ],
        "links": [
            [0, 1, 1, 1, 0, 1, 2, 2, "increases", "different_datasets", ["PMC9900001"]],
            [2, 0, 1, 1, 1, 1, 2, 3, "decreases", "different_datasets", ["PMC9900002"]],
        ],
        "papers": [["PMC9900001", [0, 1]], ["PMC9900002", [0, 2]]],
    }

    harness = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(jsPath, 'utf8');
const fetched = [];
const abortedUrls = [];
const violations = [];

class FakeAbortController {
  constructor() { this.signal = { aborted: false }; }
  abort() { this.signal.aborted = true; }
}

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this._text = '';
    this.value = '';
    this.hidden = false;
    this.listeners = {};
    this.classList = { toggle: () => {} };
    this.parentElement = { clientWidth: 800, clientHeight: 560 };
  }
  set innerHTML(v) { violations.push('innerHTML'); }
  set outerHTML(v) { violations.push('outerHTML'); }
  insertAdjacentHTML() { violations.push('insertAdjacentHTML'); }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this.children.length === 0 ? this._text : this.children.map(c => c.textContent || '').join(''); }
  set textContent(v) { this.children = []; this._text = String(v == null ? '' : v); }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  removeAttribute(k) { delete this.attrs[k]; }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { (this.listeners.click || []).forEach(fn => fn({ target: this })); }
  focus() {}
  scrollIntoView() {}
  getContext() { return { save(){}, restore(){}, setTransform(){}, fillRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, arc(){}, fill(){}, closePath(){}, strokeText(){}, fillText(){}, setLineDash(){}, measureText(s){ return { width: String(s).length * 6 }; } }; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    const out = [];
    const walk = (n) => {
      for (const ch of n.children) {
        if (m) {
          const v = ch.getAttribute(m[1]);
          if (m[2] !== undefined ? v === m[2] : v !== null) out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

const stage = new El('div');
stage.setAttribute('data-map-network', '');
stage.setAttribute('data-graph-src', 'graph.json');
const staticFallback = new El('div'); staticFallback.setAttribute('data-map-static-fallback', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const searchInput = new El('input'); searchInput.setAttribute('data-map-search', '');
const searchResults = new El('div'); searchResults.setAttribute('data-map-search-results', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
const tooltip = new El('div'); tooltip.setAttribute('data-map-tooltip', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
[staticFallback, statusEl, searchInput, searchResults, canvas, tooltip, inspector].forEach(c => stage.appendChild(c));

const ledgerInput = new El('input');
const document = {
  documentElement: { dataset: { theme: 'light' } },
  createElement: (tag) => new El(tag),
  getElementById: (id) => id === 'claims-map-filter' ? ledgerInput : null,
  querySelectorAll: (sel) => sel === '[data-map-network]' ? [stage] : [],
  addEventListener: () => {}
};
const sandbox = {
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { protocol: 'https:', hash: '' } },
  document,
  navigator: {},
  AbortController: FakeAbortController,
  Event: function(name) { this.type = name; },
  setTimeout: (fn) => { if (spec.trigger_timeout && typeof fn === 'function') fn(); return 1; },
  clearTimeout: () => {},
  Math, Number, String, Array, Object, Promise, Date,
  fetch: (url, opts) => {
    const s = String(url);
    fetched.push(s);
    if (opts && opts.signal && opts.signal.aborted) {
      abortedUrls.push(s);
      return Promise.reject(new Error('aborted'));
    }
    if (s === '/api/health') {
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, status: 'ok', api_version: '1', build_commit: 'aaaaaaa' }) });
    }
    if (s === 'graph.json') {
      return Promise.resolve({ ok: true, json: () => Promise.resolve(spec.graph) });
    }
    if (s.startsWith('/api/links?')) {
      if (spec.fail_links) {
        return Promise.resolve({ ok: false, status: 503, json: () => Promise.resolve({ error: 'timeout' }) });
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          api_version: '1',
          total: 2,
          has_more: false,
          links: [
            { source_id: 'disease:MONDO:9999001', s: 'AlphaDisease', sk: 'MONDO:9999001', t: 'BetaGene', tk: 'ENSG99900000001', p: 'increases', dir: true, st: 'edge', d: 'increase', da: true, np: 2, nc: 2, pids: ['PMC9900001', '<img src=x onerror=alert(1)>'] },
            { source_id: 'disease:MONDO:9999001', s: 'AlphaDisease', sk: 'MONDO:9999001', t: 'ExtraApiGene', tk: 'ENSG99900000099', p: 'decreases', dir: true, st: 'claim', d: 'decrease', da: true, np: 1, nc: 1, pids: ['PMC9900099'] }
          ]
        })
      });
    }
    return Promise.resolve({ ok: false, status: 404, json: () => Promise.resolve({}) });
  }
};

vm.runInNewContext(code, sandbox);

async function settle() {
  for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r));
}

setImmediate(async () => {
  await settle();
  const hubBtn = inspector.querySelector('[data-map-hub-btn="0"]');
  hubBtn.click();
  await settle();
  const inspText = inspector.textContent;
  const filterBtn = inspector.querySelector('[data-map-filter-ledger]');
  filterBtn.click();
  const apiNodeAttr = ledgerInput._a4bApiNodeId || null;

  // Select perturbation node (index 2) and verify full perturbation:... node_id is used
  const clearBtn = inspector.querySelector('[data-map-clear]');
  if (clearBtn) clearBtn.click();
  await settle();
  const pertBtn = inspector.querySelector('[data-map-hub-btn="2"]');
  if (pertBtn) pertBtn.click();
  await settle();
  const filterPertBtn = inspector.querySelector('[data-map-filter-ledger]');
  if (filterPertBtn) filterPertBtn.click();
  const pertNodeAttr = ledgerInput._a4bApiNodeId || null;

  process.stdout.write(JSON.stringify({ fetched, abortedUrls, violations, inspText, apiNodeAttr, pertNodeAttr }));
});
"""
    runner_path = tmp_path / "p1_net_runner.js"
    runner_path.write_text(harness, encoding="utf-8")

    p_ok = subprocess.run(
        [str(node_bin), str(runner_path), str(js_path)],
        input=json.dumps({"graph": payload, "fail_links": False}),
        capture_output=True,
        text=True,
        check=True,
    )
    res_ok = json.loads(p_ok.stdout)
    assert res_ok["violations"] == []
    assert any(u.startswith("/api/links?node=disease%3AMONDO%3A9999001") for u in res_ok["fetched"])
    assert any(u.startswith("/api/links?node=perturbation%3Aknockdown%20gene%3AENSG00000073792") for u in res_ok["fetched"])
    assert "ExtraApiGene" in res_ok["inspText"]
    assert res_ok["apiNodeAttr"] == "disease:MONDO:9999001"
    assert res_ok["pertNodeAttr"] == "perturbation:knockdown gene:ENSG00000073792"

    p_fb = subprocess.run(
        [str(node_bin), str(runner_path), str(js_path)],
        input=json.dumps({"graph": payload, "fail_links": True}),
        capture_output=True,
        text=True,
        check=True,
    )
    res_fb = json.loads(p_fb.stdout)
    assert "BetaGene" in res_fb["inspText"]
    assert "ExtraApiGene" not in res_fb["inspText"]

    p_to = subprocess.run(
        [str(node_bin), str(runner_path), str(js_path)],
        input=json.dumps({"graph": payload, "fail_links": False, "trigger_timeout": True}),
        capture_output=True,
        text=True,
        check=True,
    )
    res_to = json.loads(p_to.stdout)
    assert "/api/health" in res_to["abortedUrls"]


# ---------------------------------------------------------------- 8. R4 fixes & mutant-killing coverage


def test_r4_payload_hygiene_node_isolation_and_canonical_independence_rule(tmp_path: Path) -> None:
    from a4b.site import INDEPENDENCE

    bundle = _make_bundle_dir(tmp_path / "r4_isolation", n_links=1, build_fts=False)
    db_path = bundle / "map" / MAP_SQLITE_FILENAME
    conn = sqlite3.connect(db_path)
    try:
        # Same registry_id shared across gene and perturbation nodes; description inside link_key
        conn.execute(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "perturbation:knockdown gene:ENSG00000141510",
                "ENSG00000141510",
                "knockdown of TP53",
                "drug_or_perturbation",
                "drug or perturbation",
                None,
                None,
                1,
                1,
                1,
                None,
                None,
            ),
        )
        desc_sent = "velvet orbit lantern quietly folds seven amber kites beneath the glass harbour"
        lk_pert = json.dumps(
            [
                "decreases",
                [
                    json.dumps({"description": desc_sent, "node": "perturbation:knockdown gene:ENSG00000141510"}),
                    json.dumps({"node": "gene:ENSG00000146648"}),
                ],
                json.dumps({"taxon": HUMAN}),
                None,
                [],
            ]
        )
        conn.execute(
            "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                99,
                lk_pert,
                "perturbation:knockdown gene:ENSG00000141510",
                "gene:ENSG00000146648",
                1,
                "decreases",
                "decreases",
                "claim",
                "decrease",
                1,
                '["decrease"]',
                "different_datasets",
                1,
                1,
                '["PMC9900001"]',
                '{"taxon":"NCBITaxon:9606"}',
            ),
        )
        conn.execute(
            "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "PMC9900001.pert1",
                "PMC9900001",
                "biological",
                "perturbation:knockdown gene:ENSG00000141510",
                "decreases",
                "decreases",
                "decreases",
                "decrease",
                "a decrease",
                "gene:ENSG00000146648",
                "significant",
                "significant",
                lk_pert,
                HUMAN,
                None,
                None,
                None,
                '{"taxon":"NCBITaxon:9606"}',
                "[]",
                None,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    fts_path = bundle / "map" / FTS_DB_FILENAME
    build_fts_index(db_path, fts_path)
    client = TestClient(create_app(bundle))

    # Full node_id query isolates gene:ENSG00000141510 from perturbation:knockdown gene:ENSG00000141510
    r_gene = client.get("/api/links?node=gene:ENSG00000141510")
    assert r_gene.status_code == 200
    g_doc = r_gene.json()
    assert g_doc["total"] == 1
    assert [lk["t"] for lk in g_doc["links"]] == ["Synthetic Condition Alpha"]
    assert g_doc["links"][0]["rule"] == INDEPENDENCE["different_datasets"]

    r_pert = client.get(f"/api/links?node={quote('perturbation:knockdown gene:ENSG00000141510')}")
    assert r_pert.status_code == 200
    p_doc = r_pert.json()
    assert p_doc["total"] == 1
    assert [lk["t"] for lk in p_doc["links"]] == ["EGFR"]

    # Unused key/id fields stripped from /api/search and /api/links and description not echoed
    r_search = client.get("/api/search?q=TP53&kind=link")
    assert r_search.status_code == 200
    for body_doc in (g_doc, p_doc, r_search.json()):
        for lk in body_doc["links"]:
            assert "link_id" not in lk
            assert "link_key" not in lk
            assert "target_id" not in lk
    assert desc_sent not in r_search.text
    assert desc_sent not in r_pert.text

    # graph.json carries full api_node_id in row[11] for registry-backed nodes
    cm_graph = {
        "nodes": [
            {"id": "gene:ENSG00000141510", "label": "TP53", "kind": "gene", "key": "ENSG00000141510", "has_registry_id": True, "n_papers": 2, "n_claims": 2},
            {"id": "perturbation:knockdown gene:ENSG00000141510", "label": "knockdown of TP53", "kind": "drug_or_perturbation", "key": "knockdown gene:ENSG00000141510", "has_registry_id": True, "n_papers": 1, "n_claims": 1},
            {"id": "gene:ENSG00000146648", "label": "EGFR", "kind": "gene", "key": "ENSG00000146648", "has_registry_id": True, "n_papers": 1, "n_claims": 1},
            {"id": "measured_outcome:growth", "label": "growth", "kind": "measured_outcome", "key": "growth", "has_registry_id": False, "n_papers": 1, "n_claims": 1},
        ],
        "links": [
            {"source": "gene:ENSG00000141510", "target": "measured_outcome:growth", "status": "edge", "directed": True, "directions": ["increase"], "directions_agree": True, "n_papers": 2, "n_claims": 2, "predicate_family_label": "increases", "independence_rule": "different_datasets", "papers": [{"paper_id": "PMC9900001"}]},
            {"source": "perturbation:knockdown gene:ENSG00000141510", "target": "gene:ENSG00000146648", "status": "claim", "directed": True, "directions": ["decrease"], "directions_agree": True, "n_papers": 1, "n_claims": 1, "predicate_family_label": "decreases", "independence_rule": "different_paper_ids", "papers": [{"paper_id": "PMC9900001"}]},
        ],
    }
    graph_out = map_network.build_map_network_payload(cm_graph)
    map_network.validate_map_network_payload(graph_out)
    by_label = {row[1]: row[11] for row in graph_out["nodes"]}
    assert by_label["TP53"] == "gene:ENSG00000141510"
    assert by_label["knockdown of TP53"] == "perturbation:knockdown gene:ENSG00000141510"
    assert by_label["growth"] == ""


def test_r4_b2_fts_failures_record_smoke_error_without_runpy_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site_src = tmp_path / "site_src"
    rel_src = tmp_path / "rel_src"
    wheels_src = tmp_path / "wheels_src"
    for d in (site_src, rel_src, wheels_src):
        d.mkdir()
    (site_src / "index.html").write_text("<html><body>Home</body></html>\n", encoding="utf-8")
    (wheels_src / "a4b-0.1.0-py3-none-any.whl").write_bytes(b"stub\n")
    db_src = rel_src / MAP_SQLITE_FILENAME
    _create_rich_map_sqlite(db_src, build_commit=COMMIT_A[:7], n_links=2)
    # Add a dangling link so FTS indexing raises KeyError after unpacking
    conn = sqlite3.connect(db_src)
    conn.execute(
        "INSERT INTO links VALUES (999,'k_bad','gene:ENSG00000000000','disease:MONDO:9999001',1,'decreases','decreases','claim','decrease',1,'[\"decrease\"]','different_paper_ids',1,1,'[\"PMC9900001\"]','{}')"
    )
    conn.commit()
    conn.close()
    db_sha = hashlib.sha256(db_src.read_bytes()).hexdigest()
    (rel_src / f"{MAP_SQLITE_FILENAME}.sha256").write_text(f"{db_sha}  {MAP_SQLITE_FILENAME}\n", encoding="utf-8")
    (rel_src / "LICENSE-DATA.md").write_text("CC BY 4.0\n", encoding="utf-8")

    bundle_out = tmp_path / "bundle_dangling"
    pack_site_bundle.pack_site_bundle(site_src, rel_src, wheels_src, bundle_out, build_commit=COMMIT_A)
    bundle_sha = json.loads((bundle_out / "site-bundle.json").read_text(encoding="utf-8"))["bundle_sha256"]

    def _fake_venv(staging_dir: Path, *, python_bin: str) -> Path:
        vpy = staging_dir / "venv" / "bin" / "python"
        vpy.parent.mkdir(parents=True, exist_ok=True)
        vpy.write_text(
            f'#!/bin/bash\nexport PYTHONPATH="{REPO_ROOT / "src"}"\nexec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        vpy.chmod(0o755)
        return vpy

    deploy_root = tmp_path / "deploy_root"
    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", _fake_venv)
        rc1, res1 = deploy_site.deploy_site(deploy_root, source_dir=bundle_out, smoke_port=_free_port(), skip_restart=True)
        assert rc1 == 1
        assert "RuntimeWarning" not in res1["error"]
        state = json.loads((deploy_root / "state.json").read_text(encoding="utf-8"))
        assert bundle_sha in state.get("failed_shas", [])

        rc2, res2 = deploy_site.deploy_site(deploy_root, source_dir=bundle_out, smoke_port=_free_port(), skip_restart=True)
        assert rc2 == 1 and res2.get("skipped_failed") is True

    # TimeoutExpired during FTS build raises SmokeCheckError
    stg = tmp_path / "stg_timeout"
    (stg / "map").mkdir(parents=True)
    _create_rich_map_sqlite(stg / "map" / MAP_SQLITE_FILENAME, build_commit=COMMIT_A[:7], n_links=1)

    def _timeout_run(*_args: Any, **_kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["python"], timeout=120)

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site.subprocess, "run", _timeout_run)
        with pytest.raises(deploy_site.SmokeCheckError, match="timed out"):
            deploy_site._build_release_fts_index(stg, venv_python=Path(sys.executable))


def test_r4_f8_readonly_wal_quotes_every_table_and_500_no_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. m16: WAL-mode SQLite in 0555 dir + 0444 file fails under mode=rwc, succeeds under mode=ro&immutable=1
    wal_bundle = _make_bundle_dir(tmp_path / "wal_bundle", n_links=3, build_fts=True)
    for db_p in (wal_bundle / "map" / MAP_SQLITE_FILENAME, wal_bundle / "map" / FTS_DB_FILENAME):
        c = sqlite3.connect(db_p)
        c.execute("PRAGMA journal_mode=WAL")
        c.commit()
        c.close()
        for suf in ("-wal", "-shm"):
            Path(f"{db_p}{suf}").unlink(missing_ok=True)

    # Verify direct open_ro_immutable rejects writes on a writable DB
    ro_conn = a4b_server.fts.open_ro_immutable(wal_bundle / "map" / MAP_SQLITE_FILENAME)
    try:
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ro_conn.execute("CREATE TABLE _mut_probe(x INT)")
    finally:
        ro_conn.close()

    os.chmod(wal_bundle / "map" / MAP_SQLITE_FILENAME, 0o444)
    os.chmod(wal_bundle / "map" / FTS_DB_FILENAME, 0o444)
    os.chmod(wal_bundle / "map", 0o555)
    try:
        wal_client = TestClient(create_app(wal_bundle))
        assert wal_client.get("/api/search?q=TP53").status_code == 200
        assert wal_client.get("/api/links?node=MONDO:9999001").status_code == 200
    finally:
        os.chmod(wal_bundle / "map", 0o755)
        os.chmod(wal_bundle / "map" / MAP_SQLITE_FILENAME, 0o644)
        os.chmod(wal_bundle / "map" / FTS_DB_FILENAME, 0o644)

    # 2. m18: quote column on a NON-claims table must fail validation
    bad_tbl_bundle = _make_bundle_dir(tmp_path / "bad_tbl", n_links=2, build_fts=False)
    conn = sqlite3.connect(bad_tbl_bundle / "map" / MAP_SQLITE_FILENAME)
    conn.execute("ALTER TABLE papers ADD COLUMN quote TEXT")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="quote"):
        validate_bundle_dir(bad_tbl_bundle)
    with pytest.raises(ValueError, match="quote"):
        build_fts_index(bad_tbl_bundle / "map" / MAP_SQLITE_FILENAME, bad_tbl_bundle / "map" / FTS_DB_FILENAME)

    # 3. m22: FTS index with mismatched build_commit rejected
    good_bundle = _make_bundle_dir(tmp_path / "commit_mismatch", n_links=2, build_fts=True)
    fconn = sqlite3.connect(good_bundle / "map" / FTS_DB_FILENAME)
    fconn.execute("UPDATE fts_meta SET build_commit = 'deadbee'")
    fconn.commit()
    fconn.close()
    with pytest.raises(ValueError, match="build_commit"):
        create_app(good_bundle)

    # 4. m23: symlinked default a4b_map_fts.sqlite rejected
    sym_bundle = _make_bundle_dir(tmp_path / "sym_fts", n_links=2, build_fts=True)
    real_fts = tmp_path / "real_fts.sqlite"
    shutil.move(str(sym_bundle / "map" / FTS_DB_FILENAME), str(real_fts))
    (sym_bundle / "map" / FTS_DB_FILENAME).symlink_to(real_fts)
    with pytest.raises(ValueError, match="symlink"):
        create_app(sym_bundle)

    # 5. m24: unhandled exception in /api/search or /api/links returns fixed 500 JSON with zero leak
    ok_bundle = _make_bundle_dir(tmp_path / "err500", n_links=2, build_fts=True)
    ok_client = TestClient(create_app(ok_bundle))
    with monkeypatch.context() as mp:
        def boom_search(*_a: Any, **_kw: Any) -> dict[str, Any]:
            raise RuntimeError("SECRET_500_TRACEBACK_LEAK")

        mp.setattr(a4b_server, "query_fts_search", boom_search)
        mp.setattr(a4b_server, "query_node_links", boom_search)
        r500_s = ok_client.get("/api/search?q=TP53")
        assert r500_s.status_code == 500
        assert r500_s.json() == {"error": "internal server error"}
        assert "SECRET_500_TRACEBACK_LEAK" not in r500_s.text

        r500_l = ok_client.get("/api/links?node=MONDO:9999001")
        assert r500_l.status_code == 500
        assert r500_l.json() == {"error": "internal server error"}
        assert "SECRET_500_TRACEBACK_LEAK" not in r500_l.text


def test_r4_f7_f8_packer_and_deployer_checks_kill_surviving_mutants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _make_inputs(tag: str, *, quote_on_papers: bool = False, ev_summary: str | None = None) -> tuple[Path, Path, Path]:
        base = tmp_path / tag
        site_src, rel_src, wheels_src = base / "site", base / "rel", base / "wheels"
        for d in (site_src, rel_src, wheels_src):
            d.mkdir(parents=True)
        (site_src / "index.html").write_text("<html><body>Home</body></html>\n", encoding="utf-8")
        (wheels_src / "a4b-0.1.0-py3-none-any.whl").write_bytes(b"stub\n")
        db_src = rel_src / MAP_SQLITE_FILENAME
        _create_rich_map_sqlite(db_src, build_commit=COMMIT_A[:7], n_links=2, non_empty_evidence_summary=ev_summary)
        if quote_on_papers:
            c = sqlite3.connect(db_src)
            c.execute("ALTER TABLE papers ADD COLUMN quote TEXT")
            c.commit()
            c.close()
        sha = hashlib.sha256(db_src.read_bytes()).hexdigest()
        (rel_src / f"{MAP_SQLITE_FILENAME}.sha256").write_text(f"{sha}  {MAP_SQLITE_FILENAME}\n", encoding="utf-8")
        (rel_src / "LICENSE-DATA.md").write_text("CC BY 4.0\n", encoding="utf-8")
        return site_src, rel_src, wheels_src

    # m21 & F7: packer rejects non-empty evidence_summary AND quote column on non-claims table
    s_ev, r_ev, w_ev = _make_inputs("pack_ev", ev_summary="leaked summary")
    with pytest.raises(ValueError, match="evidence_summary"):
        pack_site_bundle.pack_site_bundle(s_ev, r_ev, w_ev, tmp_path / "out_ev", build_commit=COMMIT_A)

    s_qt, r_qt, w_qt = _make_inputs("pack_qt", quote_on_papers=True)
    with pytest.raises(ValueError, match="quote"):
        pack_site_bundle.pack_site_bundle(s_qt, r_qt, w_qt, tmp_path / "out_qt", build_commit=COMMIT_A)

    # m31 & m32: deployer rejects quote column on non-claims table & non-empty evidence_summary (bypassing packer check)
    def _bypass_pack(tag: str, *, quote_on_papers: bool = False, ev_summary: str | None = None) -> Path:
        s_ok, r_ok, w_ok = _make_inputs(tag)
        out = tmp_path / f"bundle_{tag}"
        pack_site_bundle.pack_site_bundle(s_ok, r_ok, w_ok, out, build_commit=COMMIT_A)
        # Re-pack tar with mutated sqlite by temporarily stubbing _verify_map_sqlite
        s_bad, r_bad, w_bad = _make_inputs(f"{tag}_bad", quote_on_papers=quote_on_papers, ev_summary=ev_summary)
        out_bad = tmp_path / f"bundle_{tag}_bad"
        with monkeypatch.context() as mp:
            mp.setattr(pack_site_bundle, "_verify_map_sqlite", lambda _p, _c: "2026-12-08T12:00:00Z")
            pack_site_bundle.pack_site_bundle(s_bad, r_bad, w_bad, out_bad, build_commit=COMMIT_A)
        return out_bad

    def _fake_venv(staging_dir: Path, *, python_bin: str) -> Path:
        vpy = staging_dir / "venv" / "bin" / "python"
        vpy.parent.mkdir(parents=True, exist_ok=True)
        vpy.write_text(f'#!/bin/bash\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        vpy.chmod(0o755)
        return vpy

    with monkeypatch.context() as mp:
        mp.setattr(deploy_site, "_install_release_venv", _fake_venv)
        b_m31 = _bypass_pack("m31", quote_on_papers=True)
        rc_31, res_31 = deploy_site.deploy_site(tmp_path / "dep_m31", source_dir=b_m31, smoke_port=_free_port(), skip_restart=True)
        assert rc_31 == 1 and "quote" in res_31["error"]

        b_m32 = _bypass_pack("m32", ev_summary="leaked")
        rc_32, res_32 = deploy_site.deploy_site(tmp_path / "dep_m32", source_dir=b_m32, smoke_port=_free_port(), skip_restart=True)
        assert rc_32 == 1 and "evidence_summary" in res_32["error"]

    # m27 & m28: _build_release_fts_index rejects malformed fts_meta & symlinked FTS output with SmokeCheckError
    stg_27 = tmp_path / "stg_m27"
    (stg_27 / "map").mkdir(parents=True)
    _create_rich_map_sqlite(stg_27 / "map" / MAP_SQLITE_FILENAME, build_commit=COMMIT_A[:7], n_links=1)
    bad_meta_py = tmp_path / "bad_meta_py.py"
    bad_meta_py.write_text(
        "import sqlite3, sys\n"
        "out = sys.argv[sys.argv.index('--out') + 1]\n"
        "c = sqlite3.connect(out)\n"
        "c.executescript('CREATE TABLE fts_meta (schema_version TEXT, build_commit TEXT); "
        "INSERT INTO fts_meta VALUES (\"99\", \"aaaaaaa\"); "
        "CREATE TABLE search_docs(doc_id INT, item_type TEXT, subkind TEXT, directed INT, node_kind TEXT, link_status TEXT, rank_score INT, payload_json TEXT); "
        "CREATE VIRTUAL TABLE search_fts USING fts5(title_text, meta_text);')\n"
        "c.commit(); c.close()\n",
        encoding="utf-8",
    )
    bad_meta_sh = tmp_path / "bad_meta.sh"
    bad_meta_sh.write_text(f'#!/bin/bash\nexec "{sys.executable}" "{bad_meta_py}" "$@"\n', encoding="utf-8")
    bad_meta_sh.chmod(0o755)
    with pytest.raises(deploy_site.SmokeCheckError, match="fts_meta"):
        deploy_site._build_release_fts_index(stg_27, venv_python=bad_meta_sh)

    stg_28 = tmp_path / "stg_m28"
    (stg_28 / "map").mkdir(parents=True)
    _create_rich_map_sqlite(stg_28 / "map" / MAP_SQLITE_FILENAME, build_commit=COMMIT_A[:7], n_links=1)
    target_fts = tmp_path / "sym_target.sqlite"
    build_fts_index(stg_28 / "map" / MAP_SQLITE_FILENAME, target_fts)
    sym_sh = tmp_path / "sym_fts.sh"
    sym_sh.write_text(f'#!/bin/bash\nln -s "{target_fts}" "{stg_28 / "map" / FTS_DB_FILENAME}"\n', encoding="utf-8")
    sym_sh.chmod(0o755)
    with pytest.raises(deploy_site.SmokeCheckError, match="regular"):
        deploy_site._build_release_fts_index(stg_28, venv_python=sym_sh)

    # m29 & m30: _smoke_check_server fails with SmokeCheckError when /api/health returns 503 or wrong build_commit
    def _run_api_health_smoke(tag: str, api_status: int, api_commit: str) -> None:
        stg = tmp_path / f"stg_{tag}"
        (stg / "site").mkdir(parents=True)
        (stg / "site" / "index.html").write_text("<html></html>", encoding="utf-8")
        (stg / "map").mkdir(parents=True)
        _create_rich_map_sqlite(stg / "map" / MAP_SQLITE_FILENAME, build_commit=COMMIT_A[:7], n_links=1)
        build_fts_index(stg / "map" / MAP_SQLITE_FILENAME, stg / "map" / FTS_DB_FILENAME)
        srv_py = tmp_path / f"fake_srv_{tag}.py"
        srv_py.write_text(
            "import json, sys\n"
            "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
            "port = int(sys.argv[sys.argv.index('--port') + 1])\n"
            "class H(BaseHTTPRequestHandler):\n"
            "  def do_GET(self):\n"
            "    if self.path == '/health':\n"
            f"      body = json.dumps({{'status':'ok','build_commit':{COMMIT_A[:7]!r}}}).encode()\n"
            "      self.send_response(200); self.send_header('X-A4B-Server','1'); self.end_headers(); self.wfile.write(body)\n"
            "    elif self.path == '/api/health':\n"
            f"      body = json.dumps({{'ok':True,'status':'ok','api_version':'1','build_commit':{api_commit!r}}}).encode()\n"
            f"      self.send_response({api_status}); self.end_headers(); self.wfile.write(body)\n"
            "    else:\n"
            "      self.send_response(404); self.end_headers()\n"
            "  def log_message(self, *a): pass\n"
            "HTTPServer(('127.0.0.1', port), H).serve_forever()\n",
            encoding="utf-8",
        )
        srv_sh = tmp_path / f"fake_srv_{tag}.sh"
        srv_sh.write_text(f'#!/bin/bash\nexec "{sys.executable}" "{srv_py}" "$@"\n', encoding="utf-8")
        srv_sh.chmod(0o755)
        with pytest.raises(deploy_site.SmokeCheckError, match="/api/health"):
            deploy_site._smoke_check_server(
                stg,
                {"build_commit": COMMIT_A},
                venv_python=srv_sh,
                smoke_port=_free_port(),
                timeout=10,
            )

    _run_api_health_smoke("m29", 503, COMMIT_A[:7])
    _run_api_health_smoke("m30", 200, "deadbeef")


def test_r4_f8_build_node_id_unvalidated_omits_attr() -> None:
    from tests.test_map_full_search import _make_synthetic_claims_map

    cm = _make_synthetic_claims_map(n_edges=1, n_single=3)
    cm["nodes"][0]["id"] = "gene:invalid node id with spaces"
    cm["nodes"][0]["has_registry_id"] = True
    for lk in cm["links"]:
        if lk["source"] == "n:hub":
            lk["source"] = cm["nodes"][0]["id"]
        if lk["target"] == "n:hub":
            lk["target"] = cm["nodes"][0]["id"]
    html_str = web_build._render_claims_map_body(
        {"claims_map": cm, "observed_disease_edges": [], "excluded_entries": [], "counts": {"papers_in_export": 1}},
        links_src="links.json",
        graph_src="graph.json",
    )
    assert "data-cmap-node-id" not in html_str


def test_submit_installed_wheel_threads_repo_root_without_find_repo_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: SubmitService with explicit repo_root works from an installed wheel outside any checkout."""
    import a4b.map_postprocess as map_postprocess
    import a4b.paper_check_v02 as paper_check_v02
    import a4b.registry as a4b_registry
    import a4b.schema_v02 as schema_v02
    import a4b.server.submit as submit_mod
    from a4b.server.submit import SubmitService

    def _fail_find_repo_root(*_args: Any, **_kwargs: Any) -> Path:
        raise FileNotFoundError("no repo root in wheel env")

    monkeypatch.setattr(a4b_registry, "find_repo_root", _fail_find_repo_root)
    monkeypatch.setattr(schema_v02, "find_repo_root", _fail_find_repo_root)
    monkeypatch.setattr(submit_mod, "find_repo_root", _fail_find_repo_root)
    monkeypatch.setattr(map_postprocess, "find_repo_root", _fail_find_repo_root)
    monkeypatch.chdir(tmp_path)

    captured_ce: list[dict[str, Any]] = []
    orig_check_entry = paper_check_v02.check_entry

    def _spy_check_entry(*args: Any, **kwargs: Any) -> dict[str, Any]:
        res = orig_check_entry(*args, **kwargs)
        captured_ce.append(res)
        return res

    monkeypatch.setattr(paper_check_v02, "check_entry", _spy_check_entry)

    pmcid = "PMC9199001"
    q1 = "SYNTH_GENE_A increased synthetic fixture condition A in treated samples."
    q2 = "SYNTH_GENE_B increased SYNTH_NOVEL_UNMAPPED_GENE_XYZ in treated samples."
    paper_text = f"{q1}\n{q2}\n"
    paper_doc = {
        "schema_version": "0.4",
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "paper_id": pmcid,
        "kind": "research",
        "pmcid": pmcid,
        "pmid": "39199001",
        "doi": "10.1234/wheel.9199001",
        "title": f"Wheel repo_root threading regression {pmcid}",
        "year": 2026,
        "journal": "Synthetic Biology Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": "wheel-user",
            "agent": "test-client",
            "model": "test-model",
        },
    }
    exp_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "models": [],
        "contexts": [
            {
                "context_id": "ctx1",
                "taxon": HUMAN,
                "anatomy": [{"kind": "anatomy", "id": "UBERON:0002107", "label": "liver"}],
                "cell_type": [],
                "disease_state": {"kind": "disease", "label": "NAFLD"},
                "model_system": "human_in_vivo",
                "sex": "not_reported",
                "age_or_stage": "not_reported",
            }
        ],
        "experiments": [
            {
                "experiment_id": "exp1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:SYNTH_ASSAY",
                "design": "controlled_laboratory_experiment",
                "context_id": "ctx1",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ],
    }
    claims_doc = {
        "schema_version": "0.4",
        "paper_id": pmcid,
        "claims": [
            {
                "claim_id": f"{pmcid}.c01",
                "claim_kind": "biological",
                "subject": {"kind": "gene", "id": SYNTH_GENE_A, "label": "SYNTH_GENE_A"},
                "predicate": "increases",
                "object": {"kind": "disease", "id": DISEASE, "label": "synthetic fixture condition A"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control group"}},
                "context_id": "ctx1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": q1},
            },
            {
                "claim_id": f"{pmcid}.c02",
                "claim_kind": "biological",
                "subject": {"kind": "gene", "id": SYNTH_GENE_B, "label": "SYNTH_GENE_B"},
                "predicate": "increases",
                "object": {"kind": "gene", "label": "SYNTH_NOVEL_UNMAPPED_GENE_XYZ"},
                "direction": "increase",
                "comparison": {"type": "two_group", "comparator": {"label": "control group"}},
                "context_id": "ctx1",
                "significance": "significant",
                "claim_type": "qualitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "backed_by": ["exp1"],
                "rests_on": "text",
                "locator": {"section": "Results", "quote": q2},
            },
        ],
        "citations": [],
    }
    raw_body = json.dumps(
        {
            "papers": [
                {
                    "pmcid": pmcid,
                    "files": {
                        "paper.yaml": yaml.safe_dump(paper_doc, sort_keys=False),
                        "experiments.yaml": yaml.safe_dump(exp_doc, sort_keys=False),
                        "claims.yaml": yaml.safe_dump(claims_doc, sort_keys=False),
                    },
                }
            ]
        }
    ).encode("utf-8")

    schema_v02._schema_dir_cached.cache_clear()
    schema_v02._default_registry_cached.cache_clear()
    try:
        qdb = tmp_path / "submit_queue.sqlite"
        svc = SubmitService(
            queue_db_path=qdb,
            repo_root=REPO_ROOT,
            paper_text_provider=lambda _pmcid: paper_text,
            fetch_paper_text=False,
            verify_licence=False,
            verify_sources=False,
        )
        status_code, payload = svc.submit_authenticated_payload(
            424242, "wheel-user", "ghp_wheel_test_token_1234567890", raw_body
        )
    finally:
        schema_v02._schema_dir_cached.cache_clear()
        schema_v02._default_registry_cached.cache_clear()

    assert status_code == 202, payload
    assert len(payload["submissions"]) == 1
    sub = payload["submissions"][0]
    assert sub["pmcid"] == pmcid
    assert sub["status"] == "queued"
    assert len(captured_ce) == 1
    ce = captured_ce[0]
    assert ce["result"] == "passed"
    assert "gene:SYNTH_NOVEL_UNMAPPED_GENE_XYZ" in ce["unresolved_terms"]
    assert any(
        m.get("mark") == "unlinked_disease_state" and "MONDO:0013209" in m.get("sentence", "")
        for m in ce["marks"]
    )

