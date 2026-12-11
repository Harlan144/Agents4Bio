"""KAN-263: on-demand /disease/?id=<MONDO_ID> views, open-core filter, LRU byte-cap cache, rate limits, and SSRF guards."""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import shutil
import socket
import socketserver
import sqlite3
import struct
import subprocess
import sys
import threading
import time
import tracemalloc
from typing import Any

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

import a4b.server as a4b_server  # noqa: E402
import a4b.server.diseases as diseases_mod  # noqa: E402
from a4b.compiler import compile_edge_views, export_open_core_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.diseases import (  # noqa: E402
    CacheCorruptionError,
    DiseaseViewCache,
    DiseaseViewService,
    IpRateLimiter,
    MAX_ASSOC_RESPONSE_BYTES,
    MAX_DISEASE_PAYLOAD_BYTES,
    MAX_DRUGS_RESPONSE_BYTES,
    MAX_EXPRESSION_RESPONSE_BYTES,
    MAX_JSON_COMMAS,
    MAX_JSON_CONTAINERS,
    MAX_META_RESPONSE_BYTES,
    MAX_REQUEST_TOTAL_BYTES,
    MAX_VIEW_FILE_BYTES,
    Q_DRUGS,
    Q_EXPRESSION,
    Q_META,
    RateLimitExceededError,
    UpstreamBusyError,
    UpstreamFetchError,
    UpstreamTimeoutError,
    _ACTIVE_WATCHDOG,
    _BuiltPayloadBudget,
    _DNS_EXECUTOR,
    _DNS_INFLIGHT_SEM,
    _DNS_MAX_WORKERS,
    _DeadlineWatchdog,
    _assert_host_public_dns,
    _assert_strictly_open_core,
    _assemble_open_core_payload,
    _extract_associations_open_core,
    _extract_drugs_open_core,
    _extract_single_expression_open_core,
    _open_watched_socket,
    _serialize_disease_json,
    build_open_core_view_from_graphql,
    build_open_core_view_from_raw_dir,
    load_open_core_source_table,
    make_http_ot_fetcher,
    validate_mondo_id,
    validate_ot_api_url,
)
from a4b.server.fts import FTS_DB_FILENAME, build_fts_index  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_DISEASE_RAW,
    patch_registry_load,
    stage_synth_kan129_papers,
    with_synth_ot_registry,
)
import web.build as web_build  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
COMMIT_A = "a" * 40

FORBIDDEN_NON_OPEN_CORE_SOURCES = {
    "genomics_england",
    "cancer_gene_census",
    "gene2phenotype",
    "europepmc",
    "clinical_precedence",
    "tabula_sapiens",
    "pride",
    "PRIDE",
    "ttd",
    "TTD",
    "chembl",
}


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


def _create_min_bundle(root: Path, *, build_full_map: bool = False) -> Path:
    site_dir = root / "site"
    map_dir = root / "map"
    site_dir.mkdir(parents=True, exist_ok=True)
    map_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text("<html><body>Home</body></html>\n", encoding="utf-8")
    (site_dir / "disease").mkdir(exist_ok=True)
    (site_dir / "disease" / "index.html").write_text("<html><body>Disease Viewer</body></html>\n", encoding="utf-8")

    db_path = map_dir / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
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
            );
            """
        )
        if build_full_map:
            conn.executescript(
                """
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
                """
            )
            conn.execute(
                "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("disease:MONDO:0005015", "MONDO:0005015", "diabetes mellitus", "disease", "disease", "MONDO", None, 1, 1, 1, "seed", "disease"),
            )
            conn.execute(
                "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                ("gene:ENSG99900000008", "ENSG99900000008", "SYNTH_GENE_H", "gene", "gene", "Ensembl", "NCBITaxon:9606", 1, 1, 1, "ensembl", "gene"),
            )
            conn.execute(
                "INSERT INTO papers VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("PMC9900001", "Synthetic Diabetes Paper", "J1", 2026, None, None, "PMC9900001", None, "0.3", "open_access_reuse", "CC-BY-4.0", 0, "c1", "papers/PMC9900/PMC9900001", 1),
            )
            conn.execute(
                "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (1, "k1", "gene:ENSG99900000008", "disease:MONDO:0005015", 1, "increases", "increases", "claim", "increase", 1, '["increase"]', "different_paper_ids", 1, 1, '["PMC9900001"]', '{}'),
            )
            conn.execute(
                "INSERT INTO claims VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("PMC9900001.c01", "PMC9900001", "biological", "gene:ENSG99900000008", "increases", "increases", "increases", "increase", "an increase", "disease:MONDO:0005015", "significant", "significant", "k1", "NCBITaxon:9606", None, None, None, '{}', '["GSE1"]', None),
            )
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ("0.1", "2026-12-09T12:00:00Z", COMMIT_A[:7], 1, 1, 2, 1, 0, 1, 0, 1, "CC BY 4.0"),
        )
        conn.commit()
    finally:
        conn.close()
    if build_full_map:
        build_fts_index(db_path, map_dir / FTS_DB_FILENAME)
    return root


def _load_fixture_responses(disease_id: str, release: str = "26.09", name: str | None = None) -> dict[str, Any]:
    meta_doc = json.loads((OT_FIXTURE / "meta.json").read_text(encoding="utf-8"))["response"]
    yr, mo, *rest = release.split(".")
    meta_doc["data"]["meta"]["dataVersion"] = {
        "year": yr,
        "month": mo,
        "iteration": rest[0] if rest else None,
    }
    assoc_doc = json.loads((OT_FIXTURE / "associations.json").read_text(encoding="utf-8"))["response"]
    assoc_doc["data"]["disease"]["id"] = disease_id
    if name is not None:
        assoc_doc["data"]["disease"]["name"] = name
    drugs_doc = json.loads((OT_FIXTURE / "drugs.json").read_text(encoding="utf-8"))["response"]
    drugs_doc["data"]["disease"]["id"] = disease_id
    expr_docs = {}
    for p in sorted(OT_FIXTURE.glob("expression_*.json")):
        gid = p.stem.split("_", 1)[1]
        expr_docs[gid] = json.loads(p.read_text(encoding="utf-8"))["response"]
    return {"meta": meta_doc, "associations": assoc_doc, "drugs": drugs_doc, "expression": expr_docs}


def _make_mock_fetcher(
    fixtures_by_id: dict[str, dict[str, Any]],
    *,
    calls_out: list[tuple[str, dict[str, Any]]] | None = None,
    default_release: str = "26.09",
) -> Any:
    def _fetch(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        assert timeout_s > 0
        if calls_out is not None:
            calls_out.append((query.split("{", 1)[0].strip(), dict(variables)))
        if "meta {" in query:
            yr, mo, *rest = default_release.split(".")
            return {
                "data": {
                    "meta": {
                        "apiVersion": {"x": "26", "y": "9", "z": "0"},
                        "dataVersion": {"year": yr, "month": mo, "iteration": rest[0] if rest else None},
                    }
                }
            }
        if "associatedTargets" in query:
            did = variables["id"]
            fx = fixtures_by_id.get(did)
            if fx is None:
                return {"data": {"disease": None}}
            return fx["associations"]
        if "drugAndClinicalCandidates" in query:
            did = variables["id"]
            fx = fixtures_by_id.get(did)
            if fx is None:
                return {"data": {"disease": None}}
            return fx["drugs"]
        if "baselineExpression" in query:
            gid = variables["gene"]
            for fx in fixtures_by_id.values():
                if gid in fx["expression"]:
                    return fx["expression"][gid]
            return {"data": {"target": {"id": gid, "approvedSymbol": gid, "baselineExpression": {"count": 0, "rows": []}}}}
        raise AssertionError(f"unexpected query: {query}")

    return _fetch


def _collect_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            out.append(str(k))
            out.extend(_collect_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_collect_strings(item))
    return out


# ---------------------------------------------------------------- 1. Strict MONDO-only validation


def test_strict_mondo_id_validation_and_http_400(tmp_path: Path) -> None:
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    app = create_app(bundle, ot_fetcher=_make_mock_fetcher({}))
    client = TestClient(app)

    assert validate_mondo_id("MONDO_0001734") == "MONDO_0001734"

    bad_ids = [
        "",
        "MONDO:0001734",
        "MONDO:123",
        "MONDO:0001734x",
        "MONDO: 0001734",
        "MONDO:\u0660\u0660\u0660\u0661\u0667\u0663\u0664",
        "EFO:0000001",
        "mondo_0001734",
        "EFO_0000001",
        "DOID_1234567",
        "HP_0000001",
        "MONDO_000173",
        "MONDO_00017345",
        "MONDO_000173a",
        " MONDO_0001734",
        "MONDO_0001734 ",
        "MONDO_0001734\n",
        "../MONDO_0001734",
        "MONDO_0001734/../etc",
        "MONDO_0001734\x00",
    ]
    for bad in bad_ids:
        with pytest.raises(Exception):
            validate_mondo_id(bad)
        r_api = client.get("/api/disease", params={"id": bad})
        assert r_api.status_code == 400, f"{bad!r} returned {r_api.status_code}"
        assert r_api.headers.get("cache-control") == "no-store"
        assert r_api.headers.get("x-content-type-options") == "nosniff"

        r_page = client.get("/disease/", params={"id": bad})
        if bad == "MONDO:0001734":
            assert r_page.status_code == 200
        else:
            assert r_page.status_code == 400, f"/disease/?id={bad!r} returned {r_page.status_code}"

    # Missing id on /api/disease -> 400; duplicate id params -> 400
    assert client.get("/api/disease").status_code == 400
    assert client.get("/api/disease?id=MONDO_0001734&id=MONDO_0005015").status_code == 400
    assert client.get("/disease/?id=MONDO_0001734&id=MONDO_0005015").status_code == 400

    # /disease/ without id serves HTML shell 200; both MONDO_ and MONDO: (from feeds) serve HTML shell 200
    assert client.get("/disease/").status_code == 200
    assert client.get("/disease/?id=MONDO_0001734").status_code == 200
    assert client.get("/disease/?id=MONDO:0001734").status_code == 200
    assert client.head("/disease/?id=MONDO_0001734").status_code == 200

    # enable_api=False disables /api/disease completely
    static_client = TestClient(create_app(bundle, enable_api=False))
    assert static_client.get("/api/disease?id=MONDO_0001734").status_code == 404


# ---------------------------------------------------------------- 2. Open-core licence filtering parity


def test_open_core_licence_filter_excludes_restricted_share_alike_and_unlisted(tmp_path: Path) -> None:
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    fx = _load_fixture_responses("MONDO_0005015", release="26.09", name="diabetes mellitus")
    # Inject an unlisted/unknown source into one target & one expression row
    fx["associations"]["data"]["disease"]["associatedTargets"]["rows"][0]["datasourceScores"].append(
        {"id": "unknown_proprietary_db", "score": 0.99}
    )
    fx["expression"]["ENSG99900000001"]["data"]["target"]["baselineExpression"]["rows"].append(
        {
            "datasourceId": "unknown_expr_db",
            "datatypeId": "rna-seq",
            "unit": "TPM",
            "median": 500.0,
            "tissueBiosample": {"biosampleId": "UBERON_0000001", "biosampleName": "t"},
            "celltypeBiosample": None,
            "tissueBiosampleFromSource": "t",
            "celltypeBiosampleFromSource": None,
        }
    )
    fx["expression"]["ENSG99900000001"]["data"]["target"]["baselineExpression"]["count"] += 1

    client = TestClient(create_app(bundle, ot_fetcher=_make_mock_fetcher({"MONDO_0005015": fx})))
    resp = client.get("/api/disease?id=MONDO_0005015")
    assert resp.status_code == 200
    doc = resp.json()

    assert doc["disease_id"] == "MONDO_0005015"
    assert doc["disease_curie"] == "MONDO:0005015"
    assert doc["ot_release"] == "26.09"
    assert doc["layer"] == "open_core"
    assert doc["reviewed"] is False
    assert doc["cached"] is False
    assert doc["view_origin"] == "on_demand_live"

    all_tokens = {s.lower() for s in _collect_strings(doc)}
    for forbidden in FORBIDDEN_NON_OPEN_CORE_SOURCES | {"unknown_proprietary_db", "unknown_expr_db"}:
        assert forbidden.lower() not in all_tokens, f"forbidden source {forbidden!r} leaked"

    # Genes without any open_core datasource (e.g. ENSG99900000003 SYNTH_GENE_C) must be excluded
    gene_ids = {g["gene_id"] for g in doc["genes"]}
    assert "ENSG99900000003" not in gene_ids
    assert "ENSG99900000006" not in gene_ids
    assert "ENSG99900000001" in gene_ids

    # open_targets aggregate is kept ONLY for 100% open_core genes (e.g. ENSG99900000008 eva-only),
    # and excluded for mixed genes (ENSG99900000001 has genomics_england/europepmc/etc.)
    by_gid = {g["gene_id"]: g for g in doc["genes"]}
    assert "open_targets" not in {s["source"] for s in by_gid["ENSG99900000001"]["sources"]}
    assert "open_targets" in {s["source"] for s in by_gid["ENSG99900000008"]["sources"]}

    # Ranking uses single-source open_core score (uniprot_variants=0.99 > uniprot_variants=0.98)
    assert [g["gene_id"] for g in doc["genes"][:2]] == ["ENSG99900000001", "ENSG99900000002"]

    # Drugs: TTD-only SYNTHDRUG IOTA (CHEMBL9990009) excluded; AACT/EMA/PMDA kept; ChEMBL excluded
    drug_ids = {d["drug_id"] for d in doc["drugs"]}
    assert "CHEMBL9990009" not in drug_ids
    assert "CHEMBL9990003" in drug_ids
    c3 = next(d for d in doc["drugs"] if d["drug_id"] == "CHEMBL9990003")
    assert sorted(dl["source"] for dl in c3["disease_links"]) == ["aact", "ema", "pmda"]

    # Expression: gtex & DICE kept; PRIDE & tabula_sapiens excluded
    assert len(doc["expression"]) >= 1
    expr_sources = {bs["source"] for e in doc["expression"] for bs in e["by_source"]}
    assert expr_sources <= {"gtex", "DICE", "expression_atlas"}

    # Map links attached from a4b_map.sqlite with zero quotes
    assert doc["stats"]["map_links"] == 1
    assert len(doc["map_links"]) == 1
    assert "quote" not in resp.text.lower()


# ---------------------------------------------------------------- 3. Cache by (disease, release), >25 diseases, LRU byte cap


def test_cache_removes_25_count_cap_enforces_lru_byte_cap_and_release_keying(tmp_path: Path) -> None:
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    fixtures: dict[str, dict[str, Any]] = {}
    for i in range(1, 31):
        did = f"MONDO_{i:07d}"
        fixtures[did] = _load_fixture_responses(did, release="26.09", name=f"Condition {i}")

    calls: list[tuple[str, dict[str, Any]]] = []
    cache_dir = tmp_path / "ot_cache"
    app = create_app(
        bundle,
        ot_cache_dir=cache_dir,
        ot_cache_max_bytes=50 * 1024 * 1024,
        ot_release="26.09",
        ot_rate_limit_requests=200,
        ot_upstream_rate_limit_requests=200,
        ot_fetcher=_make_mock_fetcher(fixtures, calls_out=calls),
    )
    client = TestClient(app)

    # 30 distinct MONDO diseases (> 25 cap!) succeed and are all cached cleanly
    for i in range(1, 31):
        did = f"MONDO_{i:07d}"
        r1 = client.get(f"/api/disease?id={did}")
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["view_origin"] == "on_demand_live"
        assert d1["cached"] is False
        assert d1["reviewed"] is False

    # Repeat calls with pinned release hit cache with ZERO upstream API calls
    calls_before = len(calls)
    for i in range(1, 31):
        did = f"MONDO_{i:07d}"
        r2 = client.get(f"/api/disease?id={did}")
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["view_origin"] == "on_demand_cached"
        assert d2["cached"] is True
        assert d2["reviewed"] is False
    assert len(calls) == calls_before

    # Direct DiseaseViewCache tests: release-keyed storage + LRU byte-cap eviction
    lru_dir = tmp_path / "lru_cache"
    sample_payload = client.get("/api/disease?id=MONDO_0000001").json()
    single_size = len(
        json.dumps(
            {**sample_payload, "disease_id": "MONDO_0000001", "ot_release": "26.09", "reviewed": False, "map_links": []},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ) + 1
    # Cap allows ~2.5 entries -> holding 3 entries triggers LRU eviction of oldest
    cache = DiseaseViewCache(lru_dir, max_bytes=int(single_size * 2.5))
    assert cache.put("MONDO_0000001", "26.09", {**sample_payload, "disease_id": "MONDO_0000001", "ot_release": "26.09"})
    assert cache.put("MONDO_0000002", "26.09", {**sample_payload, "disease_id": "MONDO_0000002", "ot_release": "26.09"})
    # Touch MONDO_0000001 so MONDO_0000002 becomes LRU
    assert cache.get("MONDO_0000001", "26.09") is not None
    # Same disease under different release 26.12 pushes over cap -> evicts MONDO_0000002 (26.09), keeps MONDO_0000001 (26.09)
    assert cache.put("MONDO_0000001", "26.12", {**sample_payload, "disease_id": "MONDO_0000001", "ot_release": "26.12"})
    assert cache.get("MONDO_0000002", "26.09") is None
    assert cache.get("MONDO_0000001", "26.09") is not None
    assert cache.get("MONDO_0000001", "26.12") is not None
    assert cache.stats()["total_bytes"] <= int(single_size * 2.5)
    assert not list((lru_dir / "entries").rglob("*.tmp"))


def test_cache_corruption_and_symlink_tamper_fail_closed(tmp_path: Path) -> None:
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    fx = _load_fixture_responses("MONDO_0005015", release="26.09")
    cache_dir = tmp_path / "ot_cache"
    client_online = TestClient(
        create_app(
            bundle,
            ot_cache_dir=cache_dir,
            ot_release="26.09",
            ot_fetcher=_make_mock_fetcher({"MONDO_0005015": fx}),
        )
    )
    assert client_online.get("/api/disease?id=MONDO_0005015").status_code == 200

    cached_file = cache_dir / "entries" / "26.09" / "MONDO_0005015.json"
    assert cached_file.is_file()

    # Tamper cached file on disk (inject forbidden source) -> offline server must refuse with 502 (never serve tampered!)
    tampered = json.loads(cached_file.read_text(encoding="utf-8"))
    tampered["genes"][0]["sources"].append(
        {"source": "chembl", "source_name": "ChEMBL", "licence": "CC BY-SA 3.0", "layer": "open_core", "score": 0.5}
    )
    cached_file.write_text(json.dumps(tampered), encoding="utf-8")

    client_offline = TestClient(
        create_app(
            bundle,
            ot_cache_dir=cache_dir,
            ot_release="26.09",
            ot_api_url="off",
        )
    )
    r_tamper = client_offline.get("/api/disease?id=MONDO_0005015")
    assert r_tamper.status_code == 502
    assert "chembl" not in r_tamper.text.lower()
    assert not cached_file.exists()

    # Symlinked cache dir refused at startup
    sym_cache = tmp_path / "sym_cache"
    sym_cache.symlink_to(cache_dir)
    with pytest.raises(ValueError, match="symlink"):
        DiseaseViewCache(sym_cache)


# ---------------------------------------------------------------- 4. Reviewed stored views preferred + local mirror


def test_reviewed_stored_views_preferred_and_local_mirror_supported(tmp_path: Path) -> None:
    # Build real site with reviewed stored MONDO_0001734 (from synth fixture)
    work = tmp_path / "work"
    build_open_targets_tables(OT_FIXTURE, work / "tables")
    compile_edge_views(work / "tables", work / "views", combine=["open_core"])
    stored_views = tmp_path / "stored_views"
    export_open_core_views(work / "views", stored_views / SYNTH_DISEASE_RAW, disease_id=SYNTH_DISEASE, release="26.09")

    papers = tmp_path / "papers"
    stage_synth_kan129_papers(papers)
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    exp_dir = tmp_path / "export"
    mat_views = tmp_path / "mat_views"
    from a4b.compiler import materialize_open_core_views

    materialize_open_core_views(stored_views / SYNTH_DISEASE_RAW, mat_views)
    export_site_data([SYNTH_DISEASE], papers, mat_views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    shutil.rmtree(bundle / "site")
    web_build.build_first_slice(exp_dir, bundle / "site", repo_root=REPO_ROOT, papers_root=papers)

    # Also stage a local mirror directory with BOTH raw slice (MONDO_0005015) and views (MONDO_0004975)
    local_dir = tmp_path / "local_ot"
    raw_dest = local_dir / "26.09" / "MONDO_0005015" / "raw"
    shutil.copytree(OT_FIXTURE, raw_dest)
    # Rewrite raw manifest & associations/drugs disease_id to MONDO_0005015 and re-sign
    for fname in ("associations.json", "drugs.json"):
        doc = json.loads((raw_dest / fname).read_text(encoding="utf-8"))
        doc["response"]["data"]["disease"]["id"] = "MONDO_0005015"
        (raw_dest / fname).write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    manifest = json.loads((raw_dest / "manifest.json").read_text(encoding="utf-8"))
    manifest["disease_id"] = "MONDO_0005015"
    for req in manifest["requests"]:
        fn = req["file"]
        manifest["sha256"][fn] = hashlib.sha256((raw_dest / fn).read_bytes()).hexdigest()
    (raw_dest / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")

    export_open_core_views(work / "views", local_dir / "26.09" / SYNTH_DISEASE_RAW, disease_id=SYNTH_DISEASE, release="26.09")

    calls: list[tuple[str, dict[str, Any]]] = []
    fx_synth = _load_fixture_responses(SYNTH_DISEASE_RAW, release="26.09", name="synthetic disease")
    client = TestClient(
        create_app(
            bundle,
            ot_local_dir=local_dir,
            ot_fetcher=_make_mock_fetcher({SYNTH_DISEASE_RAW: fx_synth}, calls_out=calls),
        )
    )

    # Reviewed stored view is preferred (zero upstream calls, reviewed=True)
    r_rev = client.get(f"/api/disease?id={SYNTH_DISEASE_RAW}")
    assert r_rev.status_code == 200
    rev_doc = r_rev.json()
    assert rev_doc["reviewed"] is True
    assert rev_doc["view_origin"] == "reviewed_stored"
    assert rev_doc["ot_release"] == "26.09"
    assert len(calls) == 0

    # Local raw mirror disease works offline and marks reviewed=False (zero upstream calls)
    r_raw = client.get("/api/disease?id=MONDO_0005015")
    assert r_raw.status_code == 200
    raw_doc = r_raw.json()
    assert raw_doc["reviewed"] is False
    assert raw_doc["view_origin"] == "on_demand_local"
    assert raw_doc["ot_release"] == "26.09"
    assert len(calls) == 0
    all_tok = {s.lower() for s in _collect_strings(raw_doc)}
    assert all_tok.isdisjoint({x.lower() for x in FORBIDDEN_NON_OPEN_CORE_SOURCES})

    # Missing disease in both stored & local mirror -> reaches ot_fetcher and gets 404
    assert client.get("/api/disease?id=MONDO_0008888").status_code == 404
    assert len(calls) >= 2

    # Corrupt checksum in local mirror fails closed (502) without falling back to ot_fetcher
    calls_before_corrupt = len(calls)
    (raw_dest / "drugs.json").write_text("{}", encoding="utf-8")
    assert client.get("/api/disease?id=MONDO_0005015").status_code == 502
    assert len(calls) == calls_before_corrupt

    # Offline mode (ot_api_url="off", ot_fetcher=None): missing disease returns 404 (N6)
    offline_client = TestClient(create_app(bundle, ot_api_url="off", ot_local_dir=local_dir, ot_fetcher=None))
    assert offline_client.get("/api/disease?id=MONDO_0008888").status_code == 404
    offline_nolocal = TestClient(create_app(bundle, ot_api_url="off", ot_fetcher=None))
    assert offline_nolocal.get("/api/disease?id=MONDO_0008888").status_code == 404


# ---------------------------------------------------------------- 5. Rate Limiting + SSRF + HTTP Transport


def test_rate_limiting_per_ip_and_proxy_header_trust(tmp_path: Path) -> None:
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    fx = _load_fixture_responses("MONDO_0005015", release="26.09")

    # Untrusted proxy headers: X-Forwarded-For / X-Real-IP cannot bypass per-IP limit
    app_no_proxy = create_app(
        bundle,
        ot_rate_limit_requests=2,
        ot_rate_limit_window_seconds=60.0,
        ot_fetcher=_make_mock_fetcher({"MONDO_0005015": fx}),
        trust_proxy_headers=False,
    )
    c1 = TestClient(app_no_proxy)
    assert c1.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.1"}).status_code == 200
    assert c1.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.2"}).status_code == 200
    r3 = c1.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.3"})
    assert r3.status_code == 429
    assert int(r3.headers["retry-after"]) >= 1

    # Trusted proxy headers from loopback client: distinct X-Real-IPs get independent buckets
    app_proxy = create_app(
        bundle,
        ot_rate_limit_requests=2,
        ot_rate_limit_window_seconds=60.0,
        ot_fetcher=_make_mock_fetcher({"MONDO_0005015": fx}),
        trust_proxy_headers=True,
    )
    c2 = TestClient(app_proxy, client=("127.0.0.1", 12345))
    assert c2.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.10"}).status_code == 200
    assert c2.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.10"}).status_code == 200
    assert c2.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.10"}).status_code == 429
    assert c2.get("/api/disease?id=MONDO_0005015", headers={"X-Real-IP": "198.51.100.11"}).status_code == 200

    # Bounded IP tracking in IpRateLimiter
    lim = IpRateLimiter(max_requests=5, window_seconds=60.0, max_keys=16)
    for i in range(40):
        lim.check_and_record(f"198.51.100.{i}")
    assert len(lim._hits) <= 16


def test_ssrf_url_validation_dns_rebinding_redirects_size_cap_and_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for bad_url in (
        "",
        "http://api.platform.opentargets.org/api/v4/graphql",
        "file:///etc/passwd",
        "ftp://example.org/graphql",
        "https://" + "u:p@" + "api.platform.opentargets.org/graphql",
        "https://localhost/graphql",
        "https://127.0.0.1/graphql",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/graphql",
        "https://192.168.1.1/graphql",
        "https://[::1]/graphql",
        "https://api.platform.opentargets.org/graphql?debug=1",
    ):
        with pytest.raises(ValueError):
            validate_ot_api_url(bad_url)

    assert validate_ot_api_url("https://api.platform.opentargets.org/api/v4/graphql").startswith("https://")

    # DNS rebinding check: public hostname resolving to private/metadata IP must fail closed
    with monkeypatch.context() as mp:
        mp.setattr(
            socket,
            "getaddrinfo",
            lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))],
        )
        with pytest.raises(UpstreamFetchError, match="non-public"):
            _assert_host_public_dns("evil-rebind.example.org")

    # Local HTTP test server for redirect refusal, size cap, timeout, NaN rejection, and happy path
    fx = _load_fixture_responses("MONDO_0005015", release="26.09")
    mode = {"behavior": "ok"}

    class _MockOTHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or "0")
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            q = body.get("query", "")
            b = mode["behavior"]
            if b == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
                return
            if b == "oversize":
                payload = json.dumps({"data": {"pad": "x" * 4096}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(payload)
                return
            if b == "nan":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"data":{"val":NaN}}')
                return
            if b == "timeout":
                time.sleep(0.5)
                self.send_response(200)
                self.end_headers()
                return
            if b == "429":
                self.send_response(429)
                self.end_headers()
                return

            if "meta {" in q:
                resp = fx["meta"]
            elif "associatedTargets" in q:
                resp = fx["associations"]
            elif "drugAndClinicalCandidates" in q:
                resp = fx["drugs"]
            else:
                gid = body["variables"]["gene"]
                resp = fx["expression"].get(gid, {"data": {"target": {"id": gid, "approvedSymbol": gid, "baselineExpression": {"count": 0, "rows": []}}}})
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockOTHandler)
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/graphql"
        bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
        client = TestClient(
            create_app(
                bundle,
                ot_api_url=url,
                ot_request_timeout_seconds=0.15,
                ot_total_fetch_timeout_seconds=1.0,
                allow_insecure_local_ot_for_tests=True,
            )
        )

        mode["behavior"] = "redirect"
        assert client.get("/api/disease?id=MONDO_0005015").status_code == 502

        mode["behavior"] = "nan"
        assert client.get("/api/disease?id=MONDO_0005015").status_code == 502

        mode["behavior"] = "timeout"
        assert client.get("/api/disease?id=MONDO_0005015").status_code == 504

        mode["behavior"] = "429"
        assert client.get("/api/disease?id=MONDO_0005015").status_code == 429

        small_fetcher = make_http_ot_fetcher(url, allow_insecure_local_for_tests=True, max_response_bytes=1024)
        mode["behavior"] = "oversize"
        with pytest.raises(UpstreamFetchError, match="byte cap"):
            small_fetcher("query { meta { apiVersion { x } } }", {}, 2.0)

        mode["behavior"] = "ok"
        r_ok = client.get("/api/disease?id=MONDO_0005015")
        assert r_ok.status_code == 200
        assert r_ok.json()["ot_release"] == "26.09"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------- 6. Static build & Node.js client viewer tests


def test_web_build_and_disease_viewer_js_static_and_server_modes(tmp_path: Path) -> None:
    work = tmp_path / "work"
    build_open_targets_tables(OT_FIXTURE, work / "tables")
    compile_edge_views(work / "tables", work / "views", combine=["open_core"])
    stored_views = tmp_path / "stored_views"
    export_open_core_views(work / "views", stored_views / SYNTH_DISEASE_RAW, disease_id=SYNTH_DISEASE, release="26.09")

    papers = tmp_path / "papers"
    stage_synth_kan129_papers(papers)
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    exp_dir = tmp_path / "export"
    mat_views = tmp_path / "mat_views"
    from a4b.compiler import materialize_open_core_views

    materialize_open_core_views(stored_views / SYNTH_DISEASE_RAW, mat_views)
    export_site_data([SYNTH_DISEASE], papers, mat_views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=papers)

    assert (site_dir / "disease" / "index.html").is_file()
    assert (site_dir / "disease" / "views" / "index.json").is_file()
    assert (site_dir / "disease" / "views" / f"{SYNTH_DISEASE_RAW}.json").is_file()
    assert (site_dir / "assets" / "disease_viewer.js").is_file()

    desk_html = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    assert f'href="../disease/index.html?id={SYNTH_DISEASE_RAW}"' in desk_html

    js_txt = (REPO_ROOT / "web" / "assets" / "disease_viewer.js").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in js_txt

    node_bin = shutil.which("node")
    if node_bin is None:
        cand = Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node"
        if cand.is_file():
            node_bin = str(cand)
    if node_bin is None:
        pytest.skip("Node.js not installed")

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const jsCode = fs.readFileSync(process.argv[2], 'utf8');
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.className = '';
    this.children = [];
    this.attrs = {};
    this.listeners = {};
    this._text = '';
    this.hidden = false;
    this.value = '';
  }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() {
    return this._text + this.children.map(c => c.textContent).join('');
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); }
  get firstChild() { return this.children[0] || null; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
}

const root = new El('div');
root.setAttribute('data-disease-viewer', '');
root.setAttribute('data-views-base', './views/');
root.setAttribute('data-api-base', '/api/disease');
root.setAttribute('data-desk-href', '../desk/index.html');
root.setAttribute('data-map-href', '../map/index.html');
root.setAttribute('data-paper-href', '../paper/index.html');
const input = new El('input');

const fetched = [];
const timeouts = [];
const document = {
  title: '',
  readyState: 'complete',
  createElement: (t) => new El(t),
  createTextNode: (t) => ({ textContent: String(t) }),
  getElementById: (id) => id === 'disease-mondo-input' ? input : null,
  querySelector: (sel) => sel === '[data-disease-viewer]' ? root : null,
  addEventListener: () => {}
};

const sandbox = {
  window: { location: { protocol: spec.protocol || 'https:', search: spec.search || '', hash: '' } },
  document,
  URLSearchParams,
  AbortController,
  setTimeout: (fn, ms) => { timeouts.push(Number(ms || 0)); return setTimeout(fn, ms); },
  clearTimeout,
  Math, Number, String, Array, Object, Promise, encodeURIComponent,
  fetch: (url) => {
    const s = String(url);
    fetched.push(s);
    if (spec.responses && Object.prototype.hasOwnProperty.call(spec.responses, s)) {
      const r = spec.responses[s];
      return Promise.resolve({
        ok: r.status >= 200 && r.status < 300,
        status: r.status,
        json: () => r.nonJson ? Promise.reject(new Error('not json')) : Promise.resolve(r.body)
      });
    }
    return Promise.resolve({ ok: false, status: 404, json: () => Promise.reject(new Error('static 404 html')) });
  }
};

vm.runInNewContext(jsCode, sandbox);
setTimeout(() => {
  process.stdout.write(JSON.stringify({ fetched, timeouts, text: root.textContent, title: document.title }));
}, 30);
"""
    runner = tmp_path / "disease_js_runner.js"
    runner.write_text(harness, encoding="utf-8")

    reviewed_json = json.loads((site_dir / "disease" / "views" / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    index_json = json.loads((site_dir / "disease" / "views" / "index.json").read_text(encoding="utf-8"))

    # Case 1: Static GitHub Pages fallback (API 404 -> ./views/MONDO_9999001.json)
    p1 = subprocess.run(
        [node_bin, str(runner), str(site_dir / "assets" / "disease_viewer.js")],
        input=json.dumps({
            "search": f"?id={SYNTH_DISEASE_RAW}",
            "responses": {
                f"./views/{SYNTH_DISEASE_RAW}.json": {"status": 200, "body": reviewed_json},
            },
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    out1 = json.loads(p1.stdout)
    assert "Reviewed, checksummed stored view" in out1["text"]
    assert "Open Targets release 26.09" in out1["text"]

    # Case 2: Lab Server on-demand cached view with XSS payload
    on_demand_payload = {
        "api_version": "1",
        "disease_id": "MONDO_0005015",
        "disease_curie": "MONDO:0005015",
        "disease_name": "<img src=x onerror=alert(1)>",
        "ot_release": "26.12",
        "layer": "open_core",
        "view_origin": "on_demand_cached",
        "reviewed": False,
        "cached": True,
        "stats": {"genes_associated": 1, "drugs": 0, "claims_from_papers": 0},
        "genes": [{"gene_id": "ENSG00000141510", "symbol": "TP53", "rank": 1, "order_score": 0.9, "order_source_name": "UniProt", "sources": []}],
        "drugs": [],
        "expression": [],
        "sources": [],
        "map_links": [],
    }
    p2 = subprocess.run(
        [node_bin, str(runner), str(site_dir / "assets" / "disease_viewer.js")],
        input=json.dumps({
            "search": "?id=MONDO_0005015",
            "responses": {
                "/api/disease?id=MONDO_0005015": {"status": 200, "body": on_demand_payload},
            },
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    out2 = json.loads(p2.stdout)
    assert "On-demand cached view" in out2["text"]
    assert "not manually reviewed" in out2["text"]
    assert "Open Targets release 26.12" in out2["text"]
    assert max(out2["timeouts"]) > 25000  # F14: client timeout exceeds 25 s server budget

    # Case 3: Static site non-stored MONDO ID falls back cleanly and lists reviewed index
    p3 = subprocess.run(
        [node_bin, str(runner), str(site_dir / "assets" / "disease_viewer.js")],
        input=json.dumps({
            "search": "?id=MONDO_0005015",
            "responses": {
                "./views/index.json": {"status": 200, "body": index_json},
            },
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    out3 = json.loads(p3.stdout)
    assert "not in the static pre-built reviewed set" in out3["text"]
    assert SYNTH_DISEASE_RAW in out3["text"]

    # Case 4: file:// never calls /api/disease
    p4 = subprocess.run(
        [node_bin, str(runner), str(site_dir / "assets" / "disease_viewer.js")],
        input=json.dumps({
            "protocol": "file:",
            "search": f"?id={SYNTH_DISEASE_RAW}",
            "responses": {
                f"./views/{SYNTH_DISEASE_RAW}.json": {"status": 200, "body": reviewed_json},
            },
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    out4 = json.loads(p4.stdout)
    assert not any(u.startswith("/api/") for u in out4["fetched"])

    # Case 5: colon CURIE form (from /feeds/disease/) normalizes cleanly and loads API view
    p5 = subprocess.run(
        [node_bin, str(runner), str(site_dir / "assets" / "disease_viewer.js")],
        input=json.dumps({
            "search": "?id=MONDO%3A0005015",
            "responses": {
                "/api/disease?id=MONDO_0005015": {"status": 200, "body": on_demand_payload},
            },
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    out5 = json.loads(p5.stdout)
    assert "/api/disease?id=MONDO_0005015" in out5["fetched"]
    assert "On-demand cached view" in out5["text"]

    # Case 6: unanchored / prefixed / suffixed MONDO IDs rejected client-side
    for bad_q in ("?id=xMONDO_0005015", "?id=MONDO_0005015y", "?id=MONDO:0005015y"):
        pb = subprocess.run(
            [node_bin, str(runner), str(site_dir / "assets" / "disease_viewer.js")],
            input=json.dumps({"search": bad_q, "responses": {}}),
            capture_output=True,
            text=True,
            check=True,
        )
        outb = json.loads(pb.stdout)
        assert "Invalid disease ID." in outb["text"]
        assert not any(u.startswith("/api/") for u in outb["fetched"])


def test_server_cli_disease_flags_and_pack_bundle_compatibility(tmp_path: Path) -> None:
    import pack_site_bundle

    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    # Build real site output into bundle/site and verify pack_site_bundle packs disease/ cleanly
    work = tmp_path / "work"
    build_open_targets_tables(OT_FIXTURE, work / "tables")
    compile_edge_views(work / "tables", work / "views", combine=["open_core"])
    stored_views = tmp_path / "stored_views"
    export_open_core_views(work / "views", stored_views / SYNTH_DISEASE_RAW, disease_id=SYNTH_DISEASE, release="26.09")

    papers = tmp_path / "papers"
    stage_synth_kan129_papers(papers)
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    exp_dir = tmp_path / "export"
    mat_views = tmp_path / "mat_views"
    from a4b.compiler import materialize_open_core_views

    materialize_open_core_views(stored_views / SYNTH_DISEASE_RAW, mat_views)
    export_site_data([SYNTH_DISEASE], papers, mat_views, exp_dir, reg=reg, repo_root=REPO_ROOT)

    shutil.rmtree(bundle / "site")
    web_build.build_first_slice(exp_dir, bundle / "site", repo_root=REPO_ROOT, papers_root=papers)

    rel_dir = tmp_path / "rel"
    rel_dir.mkdir()
    shutil.copy2(bundle / "map" / "a4b_map.sqlite", rel_dir / "a4b_map.sqlite")
    sha = hashlib.sha256((rel_dir / "a4b_map.sqlite").read_bytes()).hexdigest()
    (rel_dir / "a4b_map.sqlite.sha256").write_text(f"{sha}  a4b_map.sqlite\n", encoding="utf-8")
    (rel_dir / "LICENSE-DATA.md").write_text("CC BY 4.0\n", encoding="utf-8")
    wheels_dir = tmp_path / "wheels"
    wheels_dir.mkdir()
    (wheels_dir / "a4b-0.1.0-py3-none-any.whl").write_bytes(b"stub\n")

    packed = pack_site_bundle.pack_site_bundle(
        bundle / "site",
        rel_dir,
        wheels_dir,
        tmp_path / "packed_out",
        build_commit=COMMIT_A,
        built_at="2026-12-09T12:00:00Z",
    )
    assert packed["bundle_size_bytes"] > 0

    # Verify CLI --ot-* flags start server cleanly and serve /api/disease from local mirror
    local_dir = tmp_path / "local_ot"
    export_open_core_views(work / "views", local_dir / "26.09" / SYNTH_DISEASE_RAW, disease_id=SYNTH_DISEASE, release="26.09")
    # Pick a MONDO ID that is NOT in reviewed stored views (MONDO_0005015)
    local_other = local_dir / "26.09" / "MONDO_0005015"
    shutil.copytree(local_dir / "26.09" / SYNTH_DISEASE_RAW, local_other)
    edges = json.loads((local_other / "edges_open_core.json").read_text(encoding="utf-8"))
    for r in edges:
        if r.get("object_id") == SYNTH_DISEASE:
            r["object_id"] = "MONDO:0005015"
    (local_other / "edges_open_core.json").write_text(json.dumps(edges, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    manifest = json.loads((local_other / "manifest.json").read_text(encoding="utf-8"))
    manifest["disease_id"] = "MONDO:0005015"
    for fn in ("edges_open_core.json", "levels_open_core.json", "view_meta.json"):
        manifest["sha256"][fn] = hashlib.sha256((local_other / fn).read_bytes()).hexdigest()
    (local_other / "manifest.json").write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])

    cache_dir = tmp_path / "cli_cache"
    env = {
        **dict(__import__("os").environ),
        "PYTHONPATH": f"{REPO_ROOT / 'src'}",
    }
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "a4b.server",
            "--bundle",
            str(bundle),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--ot-api-url",
            "off",
            "--ot-local-dir",
            str(local_dir),
            "--ot-release",
            "26.09",
            "--ot-cache-dir",
            str(cache_dir),
            "--ot-cache-max-bytes",
            "1048576",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        import http.client

        ready = False
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                conn.request("GET", "/api/health")
                resp = conn.getresponse()
                body = resp.read()
                conn.close()
                if resp.status == 200 and json.loads(body).get("disease_views") is True:
                    ready = True
                    break
            except OSError:
                time.sleep(0.1)
        if not ready:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            _out, err_txt = proc.communicate(timeout=5)
            pytest.fail(f"server failed to start (rc={proc.returncode}): {err_txt}")

        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        conn2.request("GET", "/api/disease?id=MONDO_0005015")
        r2 = conn2.getresponse()
        d2 = json.loads(r2.read().decode("utf-8"))
        conn2.close()
        assert r2.status == 200
        assert d2["disease_id"] == "MONDO_0005015"
        assert d2["ot_release"] == "26.09"
        assert d2["reviewed"] is False
        assert d2["view_origin"] == "on_demand_local"
        assert (cache_dir / "entries" / "26.09" / "MONDO_0005015.json").is_file()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


# ---------------------------------------------------------------- 7. Hardening & licence-parity regressions


def test_global_upstream_limit_and_meta_release_ttl_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
    # Include a reviewed stored view alongside uncached diseases to verify 0 upstream calls for stored views
    views_dir = bundle / "site" / "disease" / "views"
    views_dir.mkdir(parents=True)
    stored_doc = {
        "api_version": "1",
        "disease_id": "MONDO_0001734",
        "disease_curie": "MONDO:0001734",
        "disease_name": "stored disease",
        "ot_release": "26.09",
        "layer": "open_core",
        "view_origin": "reviewed_stored",
        "reviewed": True,
        "cached": False,
        "origin_label": "Reviewed, checksummed stored view",
        "stats": {"genes_associated": 0, "drugs": 0, "claims_from_papers": 0, "map_links": 0, "expression_genes": 0},
        "genes": [],
        "drugs": [],
        "expression": [],
        "sources": [],
        "map_links": [],
    }
    (views_dir / "MONDO_0001734.json").write_text(json.dumps(stored_doc), encoding="utf-8")

    fixtures = {
        f"MONDO_{i:07d}": _load_fixture_responses(f"MONDO_{i:07d}", release="26.09", name=f"D{i}")
        for i in range(1, 10)
    }

    now = [1000.0]
    monkeypatch.setattr("a4b.server.diseases.time.monotonic", lambda: now[0])

    calls: list[tuple[str, dict[str, Any]]] = []
    # (a) Unpinned release with 60s TTL cache & global limit 2:
    svc = DiseaseViewService(
        site_dir=bundle / "site",
        db_path=bundle / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "cache_a",
        ot_fetcher=_make_mock_fetcher(fixtures, calls_out=calls),
        rate_limit_requests=50,
        upstream_rate_limit_requests=2,
        upstream_rate_limit_window_seconds=60.0,
        expression_genes=0,
    )
    svc.ip_limiter._clock = lambda: now[0]
    svc.upstream_limiter._clock = lambda: now[0]
    assert svc.meta_release_ttl_seconds == 60.0

    # Stored reviewed view makes 0 upstream calls even before meta cache is warm
    assert svc.get_disease_view("MONDO_0001734", client_ip="198.51.100.1")["reviewed"] is True
    assert len(calls) == 0

    # 1st cold uncached disease -> 1 Q_META + data calls
    d1 = svc.get_disease_view("MONDO_0000001", client_ip="198.51.100.1")
    assert d1["ot_release"] == "26.09"
    meta_calls_1 = sum(1 for q, v in calls if q == "query" and v == {})
    assert meta_calls_1 == 1

    # Cache hit on MONDO_0000001 during TTL -> 0 Q_META, 0 data calls
    before_hit = len(calls)
    d1_hit = svc.get_disease_view("MONDO_0000001", client_ip="198.51.100.2")
    assert d1_hit["cached"] is True
    assert len(calls) == before_hit

    # 2nd cold uncached disease during TTL -> 0 additional Q_META calls, uses 2nd global slot
    d2 = svc.get_disease_view("MONDO_0000002", client_ip="198.51.100.3")
    assert d2["ot_release"] == "26.09"
    assert sum(1 for q, v in calls if q == "query" and v == {}) == 1

    # 3rd cold uncached disease from a DIFFERENT IP -> blocked by global limit (429), 0 upstream calls
    before_refuse = len(calls)
    with pytest.raises(RateLimitExceededError) as exc_info:
        svc.get_disease_view("MONDO_0000003", client_ip="198.51.100.4")
    assert exc_info.value.retry_after >= 1
    assert len(calls) == before_refuse

    # Advance past 60s TTL AND past global rate-limit window -> Q_META refreshes once, cache hit makes 0 data calls
    now[0] += 61.0
    before_refresh = len(calls)
    d1_after_ttl = svc.get_disease_view("MONDO_0000001", client_ip="198.51.100.5")
    assert d1_after_ttl["cached"] is True
    after_calls = calls[before_refresh:]
    assert [q for q, _ in after_calls] == ["query"]  # only 1 Q_META call, 0 data calls

    # (b) Uncached Q_META itself is gated behind global upstream limiter
    calls_b: list[tuple[str, dict[str, Any]]] = []
    app_b = create_app(
        bundle,
        ot_cache_dir=tmp_path / "cache_b",
        ot_rate_limit_requests=50,
        ot_upstream_rate_limit_requests=2,
        ot_upstream_rate_limit_window_seconds=60.0,
        ot_fetcher=_make_mock_fetcher(fixtures, calls_out=calls_b),
        trust_proxy_headers=True,
    )
    c_b = TestClient(app_b, client=("127.0.0.1", 12345))
    assert c_b.get("/api/disease?id=MONDO_0000001", headers={"X-Real-IP": "198.51.100.11"}).status_code == 200
    assert c_b.get("/api/disease?id=MONDO_0000002", headers={"X-Real-IP": "198.51.100.12"}).status_code == 200
    r_429 = c_b.get("/api/disease?id=MONDO_0000003", headers={"X-Real-IP": "198.51.100.13"})
    assert r_429.status_code == 429
    assert int(r_429.headers["retry-after"]) >= 1

    # (c) Pinned release also enforces global upstream limiter across distinct IPs (kills global_upstream_limit_off)
    app_c = create_app(
        bundle,
        ot_cache_dir=tmp_path / "cache_c",
        ot_release="26.09",
        ot_rate_limit_requests=50,
        ot_upstream_rate_limit_requests=2,
        ot_upstream_rate_limit_window_seconds=60.0,
        ot_fetcher=_make_mock_fetcher(fixtures),
        trust_proxy_headers=True,
    )
    c_c = TestClient(app_c, client=("127.0.0.1", 12345))
    assert c_c.get("/api/disease?id=MONDO_0000001", headers={"X-Real-IP": "198.51.100.21"}).status_code == 200
    assert c_c.get("/api/disease?id=MONDO_0000002", headers={"X-Real-IP": "198.51.100.22"}).status_code == 200
    assert c_c.get("/api/disease?id=MONDO_0000003", headers={"X-Real-IP": "198.51.100.23"}).status_code == 429


def test_total_budget_drip_server_and_concurrency_saturation_503(tmp_path: Path) -> None:
    did = "MONDO_1000001"
    assoc = {
        "data": {
            "disease": {
                "id": did,
                "name": "synthetic disease",
                "associatedTargets": {
                    "count": 1,
                    "rows": [
                        {
                            "target": {"id": "ENSG99900000001", "approvedSymbol": "SYN1"},
                            "score": 0.5,
                            "datatypeScores": [],
                            "datasourceScores": [{"id": "orphanet", "score": 0.5}],
                        }
                    ],
                },
            }
        }
    }
    drugs = {"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
    stop_ev = threading.Event()

    class _DripHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")))
            doc = assoc if "associatedTargets" in body["query"] else drugs
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.flush()
            for _ in range(24):
                if stop_ev.is_set():
                    return
                try:
                    self.wfile.write(b" ")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.25)
            try:
                self.wfile.write(json.dumps(doc).encode("utf-8"))
            except OSError:
                return

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _DripHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
        url = f"http://127.0.0.1:{server.server_address[1]}/graphql"
        client = TestClient(
            create_app(
                bundle,
                ot_cache_dir=tmp_path / "drip_cache",
                ot_api_url=url,
                ot_release="26.09",
                ot_request_timeout_seconds=1.0,
                ot_total_fetch_timeout_seconds=1.5,
                allow_insecure_local_ot_for_tests=True,
            )
        )
        t0 = time.monotonic()
        r_drip = client.get(f"/api/disease?id={did}")
        elapsed = time.monotonic() - t0
        assert r_drip.status_code == 504
        assert elapsed < 3.0
    finally:
        stop_ev.set()
        server.shutdown()
        server.server_close()

    # Multi-call total budget across sequential calls (also kills _rem() mutant)
    fx = _load_fixture_responses("MONDO_0005015", release="26.09")
    base_fetch = _make_mock_fetcher({"MONDO_0005015": fx})

    def slow_multi_fetch(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        assert timeout_s > 0
        if "associatedTargets" in query or "drugAndClinicalCandidates" in query:
            time.sleep(0.55)
        return base_fetch(query, variables, timeout_s)

    svc_seq = DiseaseViewService(
        site_dir=bundle / "site",
        db_path=bundle / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "seq_cache",
        ot_release="26.09",
        ot_fetcher=slow_multi_fetch,
        request_timeout_seconds=1.0,
        total_fetch_timeout_seconds=0.4,
        expression_genes=0,
    )
    with pytest.raises(UpstreamTimeoutError):
        svc_seq.get_disease_view("MONDO_0005015", client_ip="198.51.100.1")

    # Concurrency saturation: 4 concurrent upstream fetches -> 5th returns HTTP 503 Retry-After: 5 immediately
    views_dir = bundle / "site" / "disease" / "views"
    views_dir.mkdir(parents=True)
    (views_dir / "MONDO_0001734.json").write_text(
        json.dumps(
            {
                "api_version": "1",
                "disease_id": "MONDO_0001734",
                "disease_curie": "MONDO:0001734",
                "disease_name": "stored disease",
                "ot_release": "26.09",
                "layer": "open_core",
                "view_origin": "reviewed_stored",
                "reviewed": True,
                "cached": False,
                "stats": {"genes_associated": 0, "drugs": 0, "claims_from_papers": 0, "map_links": 0, "expression_genes": 0},
                "genes": [],
                "drugs": [],
                "expression": [],
                "sources": [],
                "map_links": [],
            }
        ),
        encoding="utf-8",
    )

    entered_lock = threading.Lock()
    entered_count = [0]
    all_four_entered = threading.Event()
    release_gate = threading.Event()
    fixtures_conc = {
        f"MONDO_{i:07d}": _load_fixture_responses(f"MONDO_{i:07d}", release="26.09")
        for i in range(1, 7)
    }
    mock_conc = _make_mock_fetcher(fixtures_conc)

    def blocking_fetcher(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        if "associatedTargets" in query:
            with entered_lock:
                entered_count[0] += 1
                if entered_count[0] >= 4:
                    all_four_entered.set()
            assert release_gate.wait(timeout=10.0)
        return mock_conc(query, variables, timeout_s)

    app_conc = create_app(
        bundle,
        ot_cache_dir=tmp_path / "conc_cache",
        ot_release="26.09",
        ot_fetcher=blocking_fetcher,
        ot_rate_limit_requests=50,
        ot_upstream_rate_limit_requests=50,
    )
    c_conc = TestClient(app_conc)
    results: list[int] = []
    threads = [
        threading.Thread(target=lambda idx=i: results.append(c_conc.get(f"/api/disease?id=MONDO_{idx:07d}").status_code))
        for i in range(1, 5)
    ]
    for th in threads:
        th.start()
    try:
        assert all_four_entered.wait(timeout=5.0)
        r_503 = c_conc.get("/api/disease?id=MONDO_0000005")
        assert r_503.status_code == 503
        assert r_503.headers.get("retry-after") == "5"
        assert r_503.headers.get("cache-control") == "no-store"

        # Reviewed stored view still serves 200 immediately while upstream slots are saturated
        assert c_conc.get("/api/disease?id=MONDO_0001734").status_code == 200
    finally:
        release_gate.set()
        for th in threads:
            th.join(timeout=5.0)

    assert results == [200, 200, 200, 200]
    # Slot is released after completion
    assert c_conc.get("/api/disease?id=MONDO_0000006").status_code == 200

    # N4 + meta_slot_blocks_instead_of_503: unpinned release with expired TTL:
    # (a) cached view still serves 200 while all 4 slots are held,
    # (b) uncached view immediately returns 503 Retry-After: 5 without blocking
    now_n4 = [2000.0]
    orig_mono = time.monotonic
    try:
        import a4b.server.diseases as diseases_mod

        diseases_mod.time.monotonic = lambda: now_n4[0]
        entered_lock2 = threading.Lock()
        entered_cnt2 = [0]
        all_four_2 = threading.Event()
        gate_2 = threading.Event()

        def blocking_unpinned(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
            if "associatedTargets" in query and variables.get("id") in {f"MONDO_{i:07d}" for i in range(1, 5)}:
                with entered_lock2:
                    entered_cnt2[0] += 1
                    if entered_cnt2[0] >= 4:
                        all_four_2.set()
                assert gate_2.wait(timeout=10.0)
            return mock_conc(query, variables, timeout_s)

        app_n4 = create_app(
            bundle,
            ot_cache_dir=tmp_path / "n4_cache",
            ot_release=None,
            ot_fetcher=blocking_unpinned,
            ot_rate_limit_requests=100,
            ot_upstream_rate_limit_requests=100,
        )
        c_n4 = TestClient(app_n4)
        # Seed MONDO_0000005 in cache while release TTL is fresh
        assert c_n4.get("/api/disease?id=MONDO_0000005").status_code == 200
        # Occupy all 4 slots with uncached diseases
        ths2 = [
            threading.Thread(target=lambda idx=i: c_n4.get(f"/api/disease?id=MONDO_{idx:07d}"))
            for i in range(1, 5)
        ]
        for th in ths2:
            th.start()
        try:
            assert all_four_2.wait(timeout=5.0)
            now_n4[0] += 61.0  # Expire 60 s meta release TTL
            r_cached_full = c_n4.get("/api/disease?id=MONDO_0000005")
            assert r_cached_full.status_code == 200
            assert r_cached_full.json()["cached"] is True

            r_uncached_503 = c_n4.get("/api/disease?id=MONDO_0000006")
            assert r_uncached_503.status_code == 503
            assert r_uncached_503.headers.get("retry-after") == "5"
        finally:
            gate_2.set()
            for th in ths2:
                th.join(timeout=5.0)
    finally:
        diseases_mod.time.monotonic = orig_mono


def test_open_core_licence_parity_differential_and_combines_validation(tmp_path: Path) -> None:
    def _set_provider(drug_id: str, provider: str, combines: list[str] | None = None) -> Any:
        def _mutate_drugs(doc: dict[str, Any]) -> None:
            for row in doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"]:
                if row["drug"]["id"] == drug_id:
                    for rep in row["clinicalReports"]:
                        rep["provider"] = provider
                        if combines is not None:
                            rep["combines_datasources"] = list(combines)

        return ("drugs.json", _mutate_drugs)

    def _clear_first_assoc_datasources(doc: dict[str, Any]) -> None:
        doc["response"]["data"]["disease"]["associatedTargets"]["rows"][0]["datasourceScores"] = []

    def _mutate_drug_row(drug_id: str, fn: Any) -> Any:
        def _mut(doc: dict[str, Any]) -> None:
            rows = doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"]
            for row in rows:
                if row["drug"]["id"] == drug_id:
                    fn(row)

        return ("drugs.json", _mut)

    def _mutate_expr_row(fn: Any) -> Any:
        def _mut(doc: dict[str, Any]) -> None:
            fn(doc["response"]["data"]["target"]["baselineExpression"]["rows"][0])

        return ("expression_ENSG99900000001.json", _mut)

    def _mutate_drug_dup(drug_id: str, *, new_provider: str | None = None) -> Any:
        def _mut(doc: dict[str, Any]) -> None:
            dc = doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]
            src = next(r for r in dc["rows"] if r["drug"]["id"] == drug_id)
            extra = json.loads(json.dumps(src))
            if new_provider is not None:
                for rep in extra["clinicalReports"]:
                    rep["provider"] = new_provider
                    rep["id"] = rep["id"] + "_dup"
            dc["rows"].append(extra)
            dc["count"] += 1

        return ("drugs.json", _mut)

    def _mutate_moa(fn: Any) -> Any:
        return _mutate_drug_row("CHEMBL9990011", lambda r: fn(r["drug"]))

    cases = {
        "base": None,
        "padded": _set_provider("CHEMBL9990009", " AACT"),
        "ot_prov": _set_provider("CHEMBL9990011", "open_targets"),
        "ot_prov_combines": _set_provider("CHEMBL9990011", "Open_Targets", combines=["aact"]),
        "empty_ds_scores": ("associations.json", _clear_first_assoc_datasources),
        "report_stage_missing": _mutate_drug_row(
            "CHEMBL9990011", lambda r: [rep.pop("clinicalStage", None) for rep in r["clinicalReports"]]
        ),
        "report_stage_list": _mutate_drug_row(
            "CHEMBL9990011", lambda r: [rep.__setitem__("clinicalStage", ["PHASE_2"]) for rep in r["clinicalReports"]]
        ),
        "report_id_missing": _mutate_drug_row(
            "CHEMBL9990011", lambda r: [rep.pop("id", None) for rep in r["clinicalReports"]]
        ),
        "report_source_missing": _mutate_drug_row(
            "CHEMBL9990011", lambda r: [rep.pop("source", None) for rep in r["clinicalReports"]]
        ),
        "clinical_reports_null": _mutate_drug_row("CHEMBL9990011", lambda r: r.__setitem__("clinicalReports", None)),
        "clinical_reports_missing": _mutate_drug_row("CHEMBL9990011", lambda r: r.pop("clinicalReports", None)),
        "drug_name_missing": _mutate_drug_row("CHEMBL9990011", lambda r: r["drug"].pop("name", None)),
        "drug_name_int": _mutate_drug_row("CHEMBL9990011", lambda r: r["drug"].__setitem__("name", 123)),
        "drug_id_missing": _mutate_drug_row("CHEMBL9990011", lambda r: r["drug"].pop("id", None)),
        "drug_id_int": _mutate_drug_row("CHEMBL9990011", lambda r: r["drug"].__setitem__("id", 123)),
        "drug_id_padded": _mutate_drug_row("CHEMBL9990011", lambda r: r["drug"].__setitem__("id", " CHEMBL9990011 ")),
        "drug_row_duplicated": _mutate_drug_dup("CHEMBL9990001"),
        "drug_row_duplicated_no_moa": _mutate_drug_dup("CHEMBL9990012"),
        "drug_row_repeated_ema": _mutate_drug_dup("CHEMBL9990011", new_provider="EMA"),
        "moa_str": _mutate_moa(lambda d: d.__setitem__("mechanismsOfAction", "bad")),
        "moa_list": _mutate_moa(lambda d: d.__setitem__("mechanismsOfAction", ["bad"])),
        "moa_bad_dict": _mutate_moa(lambda d: d.__setitem__("mechanismsOfAction", {"rows": {"other": 1}})),
        "moa_rows_not_list": _mutate_moa(lambda d: d["mechanismsOfAction"].__setitem__("rows", "bad")),
        "moa_targets_null": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].__setitem__("targets", None)),
        "moa_targets_missing": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].pop("targets", None)),
        "moa_targets_str": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].__setitem__("targets", "ENSG1")),
        "moa_references_missing": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].pop("references", None)),
        "moa_references_dict": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].__setitem__("references", {"bad": 1})),
        "moa_action_type_missing": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].pop("actionType", None)),
        "moa_text_missing": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].pop("mechanismOfAction", None)),
        "moa_target_symbol_missing": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"][0]["targets"][0].pop("approvedSymbol", None)
        ),
        "moa_target_id_missing": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"][0]["targets"][0].pop("id", None)
        ),
        "moa_ref_no_source": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"][0]["references"][0].pop("source", None)
        ),
        "moa_pubmed_ids_null": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"][0]["references"][0].__setitem__("ids", None)
        ),
        "moa_pubmed_ids_missing": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"][0]["references"][0].pop("ids", None)
        ),
        "moa_pubmed_ids_unhashable": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"][0]["references"][0].__setitem__("ids", [["nested"]])
        ),
        "assoc_symbol_missing": (
            "associations.json",
            lambda doc: doc["response"]["data"]["disease"]["associatedTargets"]["rows"][0]["target"].pop(
                "approvedSymbol", None
            ),
        ),
        "assoc_symbol_dict": (
            "associations.json",
            lambda doc: doc["response"]["data"]["disease"]["associatedTargets"]["rows"][0]["target"].__setitem__(
                "approvedSymbol", {"sym": "X"}
            ),
        ),
        "assoc_datatype_missing": (
            "associations.json",
            lambda doc: doc["response"]["data"]["disease"]["associatedTargets"]["rows"][0].pop("datatypeScores", None),
        ),
        "assoc_datatype_null": (
            "associations.json",
            lambda doc: doc["response"]["data"]["disease"]["associatedTargets"]["rows"][0].__setitem__(
                "datatypeScores", None
            ),
        ),
        "expr_source_missing": _mutate_expr_row(lambda row: row.pop("datasourceId", None)),
        "expr_source_null": _mutate_expr_row(lambda row: row.__setitem__("datasourceId", None)),
        "expr_source_int": _mutate_expr_row(lambda row: row.__setitem__("datasourceId", 42)),
        "expr_median_missing": _mutate_expr_row(lambda row: row.pop("median", None)),
        "expr_unit_missing": _mutate_expr_row(lambda row: row.pop("unit", None)),
        "expr_tissue_missing": _mutate_expr_row(lambda row: row.pop("tissueBiosample", None)),
        "expr_tissue_str": _mutate_expr_row(lambda row: row.__setitem__("tissueBiosample", "UBERON_1")),
        "expr_cell_missing": _mutate_expr_row(lambda row: row.pop("celltypeBiosample", None)),
        "expr_cell_list": _mutate_expr_row(lambda row: row.__setitem__("celltypeBiosample", ["bad"])),
        "expr_tissue_from_src_missing": _mutate_expr_row(lambda row: row.pop("tissueBiosampleFromSource", None)),
        "expr_cell_from_src_int": _mutate_expr_row(lambda row: row.__setitem__("celltypeBiosampleFromSource", 99)),
        "expr_datatype_missing": _mutate_expr_row(lambda row: row.pop("datatypeId", None)),
        "expr_datatype_int": _mutate_expr_row(lambda row: row.__setitem__("datatypeId", 7)),
        "expr_biosample_name_int": _mutate_expr_row(
            lambda row: row["celltypeBiosample"].__setitem__("biosampleName", 12)
        ),
        "expr_biosample_name_dict": _mutate_expr_row(
            lambda row: row["celltypeBiosample"].__setitem__("biosampleName", {"bad": 1})
        ),
        "expr_count_missing": (
            "expression_ENSG99900000001.json",
            lambda doc: doc["response"]["data"]["target"]["baselineExpression"].pop("count", None),
        ),
        "expr_count_wrong": (
            "expression_ENSG99900000001.json",
            lambda doc: doc["response"]["data"]["target"]["baselineExpression"].__setitem__("count", 999),
        ),
        "expr_count_str": (
            "expression_ENSG99900000001.json",
            lambda doc: doc["response"]["data"]["target"]["baselineExpression"].__setitem__("count", "31"),
        ),
        "expr_count_negative": (
            "expression_ENSG99900000001.json",
            lambda doc: doc["response"]["data"]["target"]["baselineExpression"].__setitem__("count", -1),
        ),
        "expr_count_bool": (
            "expression_ENSG99900000001.json",
            lambda doc: doc["response"]["data"]["target"]["baselineExpression"].__setitem__("count", True),
        ),
        "expr_count_gt_cap_fewer_rows": (
            "expression_ENSG99900000001.json",
            lambda doc: doc["response"]["data"]["target"]["baselineExpression"].__setitem__("count", 5000),
        ),
        "moa_row_not_object": _mutate_moa(lambda d: d["mechanismsOfAction"].__setitem__("rows", ["bad"])),
        "moa_target_not_object": _mutate_moa(lambda d: d["mechanismsOfAction"]["rows"][0].__setitem__("targets", ["bad"])),
        "moa_distinct_detail": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"].append(
                {**json.loads(json.dumps(d["mechanismsOfAction"]["rows"][0])), "mechanismOfAction": "Distinct mechanism text"}
            )
        ),
        "moa_distinct_target": _mutate_moa(
            lambda d: d["mechanismsOfAction"]["rows"].append(
                {
                    **json.loads(json.dumps(d["mechanismsOfAction"]["rows"][0])),
                    "targets": [{"id": "ENSG99900000002", "approvedSymbol": "SYN2"}],
                }
            )
        ),
    }

    both_refused = {
        "ot_prov",
        "ot_prov_combines",
        "empty_ds_scores",
        "report_stage_missing",
        "report_stage_list",
        "report_id_missing",
        "report_source_missing",
        "clinical_reports_null",
        "clinical_reports_missing",
        "drug_name_missing",
        "drug_name_int",
        "drug_id_missing",
        "drug_id_int",
        "drug_row_duplicated",
        "drug_row_duplicated_no_moa",
        "drug_row_repeated_ema",
        "moa_str",
        "moa_list",
        "moa_bad_dict",
        "moa_rows_not_list",
        "moa_targets_null",
        "moa_targets_missing",
        "moa_targets_str",
        "moa_references_missing",
        "moa_references_dict",
        "moa_action_type_missing",
        "moa_text_missing",
        "moa_target_symbol_missing",
        "moa_target_id_missing",
        "moa_ref_no_source",
        "moa_pubmed_ids_null",
        "moa_pubmed_ids_missing",
        "moa_pubmed_ids_unhashable",
        "assoc_symbol_missing",
        "assoc_symbol_dict",
        "assoc_datatype_missing",
        "assoc_datatype_null",
        "expr_source_missing",
        "expr_source_null",
        "expr_source_int",
        "expr_median_missing",
        "expr_unit_missing",
        "expr_tissue_missing",
        "expr_tissue_str",
        "expr_cell_missing",
        "expr_cell_list",
        "expr_tissue_from_src_missing",
        "expr_cell_from_src_int",
        "expr_datatype_missing",
        "expr_datatype_int",
        "expr_biosample_name_int",
        "expr_biosample_name_dict",
        "expr_count_missing",
        "expr_count_wrong",
        "expr_count_str",
        "expr_count_negative",
        "expr_count_bool",
        "expr_count_gt_cap_fewer_rows",
        "moa_row_not_object",
        "moa_target_not_object",
    }

    for name, mutator in cases.items():
        raw_dir = tmp_path / name / "raw"
        shutil.copytree(OT_FIXTURE, raw_dir)
        if mutator is not None:
            fname, fn = mutator
            target_path = raw_dir / fname
            doc = json.loads(target_path.read_text(encoding="utf-8"))
            fn(doc)
            target_path.write_text(json.dumps(doc), encoding="utf-8")
            manifest = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
            manifest["sha256"][fname] = hashlib.sha256(target_path.read_bytes()).hexdigest()
            (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

        pipe_dir = tmp_path / name / "pipe"
        try:
            build_open_targets_tables(raw_dir, pipe_dir / "tables")
            compile_edge_views(pipe_dir / "tables", pipe_dir / "views", combine=["open_core"])
            export_open_core_views(pipe_dir / "views", pipe_dir / "out", disease_id=SYNTH_DISEASE, release="26.09")
            p_edges = json.loads((pipe_dir / "out" / "edges_open_core.json").read_text(encoding="utf-8"))
            p_levels = json.loads((pipe_dir / "out" / "levels_open_core.json").read_text(encoding="utf-8"))
            p_genes = {(e["subject_id"], e["original_source"]) for e in p_edges if e["subject_type"] == "gene"}
            p_drugs = {
                (e["subject_id"], e["original_source"])
                for e in p_edges
                if e["subject_type"] == "drug" and e["object_type"] == "disease"
            }
            p_expr = {(lv["feature_id"], lv["original_source"]) for lv in p_levels}
            p_status = "ok"
        except Exception as exc:
            p_genes, p_drugs, p_expr, p_status = set(), set(), set(), f"refused:{type(exc).__name__}"

        try:
            srv_view = build_open_core_view_from_raw_dir(raw_dir, SYNTH_DISEASE_RAW)
            s_genes = {(g["gene_id"], s["source"]) for g in srv_view["genes"] for s in g["sources"]}
            s_drugs = {(d["drug_id"], dl["source"]) for d in srv_view["drugs"] for dl in d["disease_links"]}
            s_expr = {(e["gene_id"], b["source"]) for e in srv_view["expression"] for b in e["by_source"]}
            s_status = "ok"
        except Exception as exc:
            s_genes, s_drugs, s_expr, s_status = set(), set(), set(), f"refused:{type(exc).__name__}"

        if name in both_refused:
            assert p_status.startswith("refused:"), f"{name}: expected pipeline refusal, got {p_status}"
            assert s_status == "refused:UpstreamFetchError", f"{name}: expected UpstreamFetchError, got {s_status}"
        elif name == "drug_id_padded":
            assert s_status == "refused:UpstreamFetchError", f"{name}: expected UpstreamFetchError, got {s_status}"
        else:
            assert p_status == "ok" and s_status == "ok"
            assert s_genes == p_genes
            assert s_drugs == p_drugs
            assert s_expr <= p_expr
            if name == "padded":
                assert not any(did == "CHEMBL9990009" for did, _ in s_drugs)

    # F15: _assert_strictly_open_core validates combines_datasources and refuses any open_targets drug links
    _table, allowed, forbidden_lower = load_open_core_source_table()
    base_payload = {
        "layer": "open_core",
        "genes": [
            {
                "gene_id": "ENSG99900000008",
                "sources": [
                    {
                        "source": "open_targets",
                        "layer": "open_core",
                        "score": 0.5,
                        "combines_datasources": ["eva"],
                    }
                ],
            }
        ],
        "drugs": [],
        "sources": [],
    }
    _assert_strictly_open_core(base_payload, allowed, forbidden_lower)

    for bad_combines in ([], "eva", ["chembl"], ["open_targets"], ["unknown_source"]):
        bad = json.loads(json.dumps(base_payload))
        bad["genes"][0]["sources"][0]["combines_datasources"] = bad_combines
        with pytest.raises(ValueError, match="combines_datasources"):
            _assert_strictly_open_core(bad, allowed, forbidden_lower)

    bad_drug = json.loads(json.dumps(base_payload))
    bad_drug["drugs"] = [
        {"drug_id": "CHEMBL1", "disease_links": [{"source": "open_targets", "layer": "open_core", "combines_datasources": ["aact"]}]}
    ]
    with pytest.raises(ValueError, match="open_targets"):
        _assert_strictly_open_core(bad_drug, allowed, forbidden_lower)


def test_outbound_headers_generic_user_agent() -> None:
    captured: dict[str, Any] = {}

    class _CaptureHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            captured["headers"] = {k.lower(): v for k, v in self.headers.items()}
            captured["body"] = self.rfile.read(int(self.headers.get("Content-Length") or "0")).decode("utf-8")
            out = json.dumps({"data": {"meta": {"dataVersion": {"year": 26, "month": 9, "iteration": 0}}}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _CaptureHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        fetch = make_http_ot_fetcher(
            f"http://127.0.0.1:{server.server_address[1]}/graphql",
            allow_insecure_local_for_tests=True,
        )
        fetch("query { meta { dataVersion { year month iteration } } }", {}, 2.0)
    finally:
        server.shutdown()
        server.server_close()

    headers = captured["headers"]
    assert headers.get("user-agent") == "Python-urllib/3"
    assert "cookie" not in headers
    assert "authorization" not in headers
    project_re = re.compile(r"agents|biology|a4b|lab ?server|agents4bio", re.I)
    for k, v in headers.items():
        assert not project_re.search(v), f"project identifier leaked in header {k}: {v!r}"
    assert not project_re.search(captured["body"])


def test_per_query_and_cumulative_byte_budgets_and_payload_discard(tmp_path: Path) -> None:
    assert MAX_REQUEST_TOTAL_BYTES == 16 * 1024 * 1024
    assert MAX_META_RESPONSE_BYTES == 1 * 1024 * 1024
    assert MAX_DRUGS_RESPONSE_BYTES == 8 * 1024 * 1024
    assert MAX_EXPRESSION_RESPONSE_BYTES == 4 * 1024 * 1024
    assert MAX_ASSOC_RESPONSE_BYTES == 8 * 1024 * 1024

    did = "MONDO_0005015"
    top_genes = [f"ENSG9990000000{i}" for i in range(1, 6)]
    mode = {"size": "normal"}

    def _make_big_doc(base: dict[str, Any], pad_bytes: int) -> bytes:
        doc = {**base, "pad": "x" * pad_bytes}
        return json.dumps(doc).encode("utf-8")

    assoc_base = {
        "data": {
            "disease": {
                "id": did,
                "name": "test disease",
                "associatedTargets": {
                    "count": 5,
                    "rows": [
                        {
                            "target": {"id": gid, "approvedSymbol": f"G{i}"},
                            "score": 0.9 - 0.01 * i,
                            "datatypeScores": [],
                            "datasourceScores": [{"id": "orphanet", "score": 0.9 - 0.01 * i}],
                        }
                        for i, gid in enumerate(top_genes, start=1)
                    ],
                },
            }
        }
    }
    drugs_base = {"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}

    class _HostileSizeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")))
            q = body["query"]
            if mode["size"] == "oversize_meta":
                raw = _make_big_doc({"data": {"meta": {"dataVersion": {"year": 26, "month": 9}}}}, MAX_META_RESPONSE_BYTES + 1024)
            elif mode["size"] == "oversize_drugs":
                raw = _make_big_doc(drugs_base, MAX_DRUGS_RESPONSE_BYTES + 1024)
            elif mode["size"] == "oversize_expr":
                raw = _make_big_doc({"data": {"target": {"id": top_genes[0], "approvedSymbol": "G1", "baselineExpression": {"count": 0, "rows": []}}}}, MAX_EXPRESSION_RESPONSE_BYTES + 1024)
            elif mode["size"] == "oversize_assoc":
                raw = _make_big_doc(assoc_base, MAX_ASSOC_RESPONSE_BYTES + 1024)
            elif mode["size"] == "too_many_containers":
                raw = json.dumps({"data": {"meta": {"dataVersion": {"year": 26, "month": 9}}}, "pad": [{} for _ in range(MAX_JSON_CONTAINERS + 10)]}, separators=(",", ":")).encode("utf-8")
            elif mode["size"] == "over_3000_rows" and "associatedTargets" in q:
                over_rows = [
                    {
                        "target": {"id": f"ENSG{90000000000 + i:011d}", "approvedSymbol": f"G{i}"},
                        "score": 0.5,
                        "datatypeScores": [],
                        "datasourceScores": [{"id": "orphanet", "score": 0.5}],
                    }
                    for i in range(3005)
                ]
                raw = json.dumps({"data": {"disease": {"id": did, "name": "x", "associatedTargets": {"count": 10**9, "rows": over_rows}}}}, separators=(",", ":")).encode("utf-8")
            else:
                # Total > 16 MiB across 7 answers while each stays under its own per-query cap:
                # 7 MiB assoc + 6 MiB drugs + 5 * 1.5 MiB expr = 20.5 MiB > 16 MiB
                if "associatedTargets" in q:
                    raw = _make_big_doc(assoc_base, 7 * 1024 * 1024)
                elif "drugAndClinicalCandidates" in q:
                    raw = _make_big_doc(drugs_base, 6 * 1024 * 1024)
                else:
                    gid = body["variables"]["gene"]
                    raw = _make_big_doc(
                        {"data": {"target": {"id": gid, "approvedSymbol": gid, "baselineExpression": {"count": 0, "rows": []}}}},
                        int(1.5 * 1024 * 1024),
                    )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                return

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _HostileSizeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/graphql"
        fetcher = make_http_ot_fetcher(url, allow_insecure_local_for_tests=True)

        mode["size"] = "oversize_meta"
        with pytest.raises(UpstreamFetchError, match="byte cap"):
            fetcher("query { meta { dataVersion { year month } } }", {}, 5.0)
        mode["size"] = "oversize_drugs"
        with pytest.raises(UpstreamFetchError, match="byte cap"):
            fetcher("query($id: String!) { disease(efoId: $id) { id drugAndClinicalCandidates { count rows { id } } } }", {"id": did}, 5.0)
        mode["size"] = "oversize_expr"
        with pytest.raises(UpstreamFetchError, match="byte cap"):
            fetcher("query($gene: String!) { target(ensemblId: $gene) { id baselineExpression { count rows { median } } } }", {"gene": top_genes[0]}, 5.0)
        mode["size"] = "oversize_assoc"
        with pytest.raises(UpstreamFetchError, match="byte cap"):
            fetcher("query($id: String!) { disease(efoId: $id) { id associatedTargets { count rows { score } } } }", {"id": did}, 5.0)
        mode["size"] = "too_many_containers"
        with pytest.raises(UpstreamFetchError, match="complexity cap"):
            fetcher("query { meta { dataVersion { year month } } }", {}, 5.0)

        bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
        client = TestClient(
            create_app(
                bundle,
                ot_cache_dir=tmp_path / "hostile_cache",
                ot_api_url=url,
                ot_release="26.09",
                ot_total_fetch_timeout_seconds=10.0,
                allow_insecure_local_ot_for_tests=True,
            )
        )
        mode["size"] = "over_3000_rows"
        assert client.get(f"/api/disease?id={did}").status_code == 502
        mode["size"] = "cumulative_exceeds"
        assert client.get(f"/api/disease?id={did}").status_code == 502
    finally:
        server.shutdown()
        server.server_close()

    # Verify incremental built payload budget rejects oversize built views before full json.dumps
    inc_budget = _BuiltPayloadBudget(max_bytes=512)
    inc_budget.add({"gene_id": "ENSG99900000001", "pad": "a" * 200})
    with pytest.raises(UpstreamFetchError, match="maximum allowed size"):
        inc_budget.add({"gene_id": "ENSG99900000002", "pad": "b" * 400})
    assert MAX_DISEASE_PAYLOAD_BYTES == 4 * 1024 * 1024

    # Verify parsed GraphQL payloads are discarded per step rather than held simultaneously
    pad_objs = [{} for _ in range(15000)]

    def padded_mock_fetcher(query: str, variables: dict[str, Any], timeout_s: float) -> dict[str, Any]:
        assert timeout_s > 0
        if "associatedTargets" in query:
            return {**assoc_base, "extra_pad": [dict(x) for x in pad_objs]}
        if "drugAndClinicalCandidates" in query:
            return {**drugs_base, "extra_pad": [dict(x) for x in pad_objs]}
        gid = variables["gene"]
        return {
            "data": {"target": {"id": gid, "approvedSymbol": gid, "baselineExpression": {"count": 0, "rows": []}}},
            "extra_pad": [dict(x) for x in pad_objs],
        }

    bundle2 = _create_min_bundle(tmp_path / "bundle2", build_full_map=True)
    svc_mem = DiseaseViewService(
        site_dir=bundle2 / "site",
        db_path=bundle2 / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "mem_cache",
        ot_release="26.09",
        ot_fetcher=padded_mock_fetcher,
        expression_genes=5,
    )
    tracemalloc.start()
    try:
        single_doc = padded_mock_fetcher("query { target(ensemblId: \"ENSG99900000001\") { baselineExpression } }", {"gene": "ENSG99900000001"}, 1.0)
        tracemalloc.reset_peak()
        _ = len(json.dumps(single_doc))
        _, single_peak = tracemalloc.get_traced_memory()
        del single_doc

        tracemalloc.reset_peak()
        res_mem = svc_mem.get_disease_view(did, client_ip="198.51.100.1")
        _, total_peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert res_mem["disease_id"] == did
    # Peak memory stays well below holding 7 full parsed payloads together (which would be > 5x single_peak)
    assert total_peak < single_peak * 3.5


def test_cache_unlink_containment_f1_and_disease_pages_f2(tmp_path: Path) -> None:
    # F1: get() and put() eviction must not unlink files outside cache entries_root
    victim_get = tmp_path / "victim_get.txt"
    victim_get.write_text("keep me\n", encoding="utf-8")
    cache_dir = tmp_path / "cache_f1"
    cache = DiseaseViewCache(cache_dir, max_bytes=4096)
    payload = {"disease_id": "MONDO_1000001", "ot_release": "26.09", "layer": "open_core", "genes": []}
    assert cache.put("MONDO_1000001", "26.09", payload)

    conn = sqlite3.connect(cache.db_path)
    conn.execute("UPDATE cache_entries SET rel_path = ?", ("../../victim_get.txt",))
    conn.commit()
    conn.close()
    with pytest.raises(CacheCorruptionError):
        cache.get("MONDO_1000001", "26.09")
    assert victim_get.exists()

    # Also test eviction path in put()
    victim_evict = tmp_path / "victim_evict.txt"
    victim_evict.write_text("keep me too\n", encoding="utf-8")
    big_pad = "x" * 1800
    cache2 = DiseaseViewCache(tmp_path / "cache_f1_evict", max_bytes=2500)
    assert cache2.put("MONDO_1000001", "26.09", {**payload, "pad": big_pad})
    conn2 = sqlite3.connect(cache2.db_path)
    conn2.execute("UPDATE cache_entries SET rel_path = ?", ("../../victim_evict.txt",))
    conn2.commit()
    conn2.close()
    assert cache2.put("MONDO_1000002", "26.09", {"disease_id": "MONDO_1000002", "ot_release": "26.09", "layer": "open_core", "genes": [], "pad": big_pad})
    assert victim_evict.exists()

    # F2: web/disease_pages.py must not silently fall back to "26.09"
    import web.disease_pages as dp

    no_rel_doc = {
        "disease": {"id": "MONDO:1000001", "name": "synthetic disease"},
        "genes": [
            {
                "gene_id": "ENSG99900000001",
                "symbol": "SYN1",
                "in_open_sources": True,
                "sources": [{"source": "orphanet", "source_name": "Orphanet", "licence": "CC-BY 4.0", "layer": "open_core", "score": 0.5}],
            }
        ],
        "drugs": [],
        "claims": [],
        "sources": [],
        "stats": {},
    }
    built = dp._build_reviewed_disease_payload(no_rel_doc, repo_root=None)
    assert built["ot_release"] != "26.09"
    assert built["ot_release"] == ""


def test_outbound_hardening_cgnat_proxy_f11_f13_and_nginx_f16(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F4: CGNAT 100.64.0.0/10 blocked in URL and DNS check
    for cgnat_ip in ("100.64.0.1", "100.127.255.254"):
        with pytest.raises(ValueError):
            validate_ot_api_url(f"https://{cgnat_ip}/graphql")
        with monkeypatch.context() as mp:
            mp.setattr(
                socket,
                "getaddrinfo",
                lambda *_a, ip=cgnat_ip, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))],
            )
            with pytest.raises(UpstreamFetchError, match="non-public"):
                _assert_host_public_dns("cgnat.example.org")

    # F16 mutant gap: unicode digits rejected by MONDO_ID_RE
    with pytest.raises(Exception):
        validate_mondo_id("MONDO_\u0660\u0660\u0660\u0661\u0667\u0663\u0664")

    # F4 proxy bypass + F13 connection reset / HTTP status / GraphQL errors + F11 mismatched drugs id
    fx = _load_fixture_responses("MONDO_0005015", release="26.09")
    behavior = {"mode": "ok"}

    class _EdgeHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")))
            q = body["query"]
            m = behavior["mode"]
            if m == "reset":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'{"data":')
                self.wfile.flush()
                # Force TCP RST (SO_LINGER 1,0) so client hits ConnectionResetError (OSError), not just EOF
                self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.connection.close()
                return
            if m == "status_201":
                out = json.dumps({"data": {"meta": {"dataVersion": {"year": 26, "month": 9}}}}).encode("utf-8")
                self.send_response(201)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
                return
            if m == "gql_errors":
                out = json.dumps({"errors": [{"message": "boom"}], "data": {"meta": {"dataVersion": {"year": 26, "month": 9}}}}).encode("utf-8")
            elif m == "bad_release":
                out = json.dumps({"data": {"meta": {"dataVersion": {"year": "bad", "month": "xx"}}}}).encode("utf-8")
            elif m == "bad_drugs_id" and "drugAndClinicalCandidates" in q:
                bad_drugs = json.loads(json.dumps(fx["drugs"]))
                bad_drugs["data"]["disease"]["id"] = "MONDO_9999999"
                out = json.dumps(bad_drugs).encode("utf-8")
            elif m == "bad_assoc_id" and "associatedTargets" in q:
                bad_assoc = json.loads(json.dumps(fx["associations"]))
                bad_assoc["data"]["disease"]["id"] = "MONDO_9999999"
                out = json.dumps(bad_assoc).encode("utf-8")
            elif "meta {" in q:
                out = json.dumps(fx["meta"]).encode("utf-8")
            elif "associatedTargets" in q:
                out = json.dumps(fx["associations"]).encode("utf-8")
            elif "drugAndClinicalCandidates" in q:
                out = json.dumps(fx["drugs"]).encode("utf-8")
            else:
                gid = body["variables"]["gene"]
                out = json.dumps(fx["expression"].get(gid, {"data": {"target": {"id": gid, "approvedSymbol": gid, "baselineExpression": {"count": 0, "rows": []}}}})).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _EdgeHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/graphql"
        bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
        cache_dir = tmp_path / "edge_cache"

        # F4: proxy env vars are ignored by make_http_ot_fetcher
        with monkeypatch.context() as mp:
            mp.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            mp.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
            direct_fetch = make_http_ot_fetcher(url, allow_insecure_local_for_tests=True)
            assert direct_fetch("query { meta { dataVersion { year month iteration } } }", {}, 2.0)["data"]["meta"]

        client_pinned = TestClient(
            create_app(
                bundle,
                ot_cache_dir=cache_dir,
                ot_api_url=url,
                ot_release="26.09",
                allow_insecure_local_ot_for_tests=True,
            )
        )
        for bad_mode in ("reset", "status_201", "gql_errors", "bad_drugs_id", "bad_assoc_id"):
            behavior["mode"] = bad_mode
            assert client_pinned.get("/api/disease?id=MONDO_0005015").status_code == 502, bad_mode

        # Seed cache, then verify Q_META reset falls back to cached view (200) & bad release fails (502)
        behavior["mode"] = "ok"
        assert client_pinned.get("/api/disease?id=MONDO_0005015").status_code == 200

        client_unpinned = TestClient(
            create_app(
                bundle,
                ot_cache_dir=cache_dir,
                ot_api_url=url,
                allow_insecure_local_ot_for_tests=True,
            )
        )
        behavior["mode"] = "reset"
        r_fallback = client_unpinned.get("/api/disease?id=MONDO_0005015")
        assert r_fallback.status_code == 200
        assert r_fallback.json()["cached"] is True

        behavior["mode"] = "bad_release"
        client_bad_rel = TestClient(
            create_app(
                bundle,
                ot_cache_dir=tmp_path / "empty_cache",
                ot_api_url=url,
                allow_insecure_local_ot_for_tests=True,
            )
        )
        assert client_bad_rel.get("/api/disease?id=MONDO_0005015").status_code == 502
    finally:
        server.shutdown()
        server.server_close()

    # Cache identity & oversize entry checks (kill cache_identity_unchecked and oversize_entry_cached)
    c_id = DiseaseViewCache(tmp_path / "id_cache", max_bytes=4096)
    base_entry = {"disease_id": "MONDO_1000001", "ot_release": "26.09", "layer": "open_core", "genes": []}
    assert c_id.put("MONDO_1000001", "26.09", base_entry)
    assert c_id.put("MONDO_1000002", "26.09", {**base_entry, "disease_id": "MONDO_1000002", "pad": "x" * 5000}) is False
    c_file = tmp_path / "id_cache" / "entries" / "26.09" / "MONDO_1000001.json"
    bad_rel_bytes = json.dumps({**base_entry, "ot_release": "26.12"}).encode("utf-8")
    c_file.write_bytes(bad_rel_bytes)
    conn_id = sqlite3.connect(c_id.db_path)
    conn_id.execute(
        "UPDATE cache_entries SET size_bytes = ?, sha256 = ? WHERE disease_id = ?",
        (len(bad_rel_bytes), hashlib.sha256(bad_rel_bytes).hexdigest(), "MONDO_1000001"),
    )
    conn_id.commit()
    conn_id.close()
    with pytest.raises(CacheCorruptionError, match="identity"):
        c_id.get("MONDO_1000001", "26.09")

    # F16: verify /api/disease nginx directives in server/nginx/*.conf
    rate_conf = (REPO_ROOT / "server" / "nginx" / "a4b-rate-limit.conf").read_text(encoding="utf-8")
    assert "limit_req_zone $binary_remote_addr zone=a4b_disease_per_ip:10m rate=2r/s;" in rate_conf
    for fname in ("agents4bio-apex.conf", "agents4bio-staging.conf"):
        conf_txt = (REPO_ROOT / "server" / "nginx" / fname).read_text(encoding="utf-8")
        m = re.search(r"location\s*=\s*/api/disease\s*\{([^}]*)\}", conf_txt, flags=re.S)
        assert m is not None, f"{fname} missing location = /api/disease"
        blk = m.group(1)
        assert "limit_req zone=a4b_per_ip burst=20 nodelay;" in blk
        assert "limit_req zone=a4b_disease_per_ip burst=5 nodelay;" in blk
        assert "proxy_pass http://127.0.0.1:8090;" in blk
        assert "proxy_set_header X-Real-IP $remote_addr;" in blk
        assert "proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;" in blk
        assert "proxy_read_timeout 30s;" in blk


def test_pre_body_and_dns_deadline_watchdog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # N3: header drip, 100-Continue flood, chunked trailer flood, and slow DNS must end within deadline
    did = "MONDO_1000001"
    assoc_bytes = json.dumps(
        {
            "data": {
                "disease": {
                    "id": did,
                    "name": "synthetic",
                    "associatedTargets": {
                        "count": 1,
                        "rows": [
                            {
                                "target": {"id": "ENSG99900000001", "approvedSymbol": "SYN1"},
                                "score": 0.5,
                                "datatypeScores": [],
                                "datasourceScores": [{"id": "orphanet", "score": 0.5}],
                            }
                        ],
                    },
                }
            }
        }
    ).encode("utf-8")
    mode = {"m": "header_drip"}
    stop_ev = threading.Event()

    class _SlowPreBodyHandler(socketserver.BaseRequestHandler):
        def handle(self) -> None:
            sock = self.request
            buf = b""
            while b"\r\n\r\n" not in buf:
                d = sock.recv(65536)
                if not d:
                    return
                buf += d
            head, rest = buf.split(b"\r\n\r\n", 1)
            cl = 0
            for ln in head.split(b"\r\n")[1:]:
                k, _, v = ln.partition(b":")
                if k.strip().lower() == b"content-length":
                    cl = int(v.strip())
            while len(rest) < cl:
                d = sock.recv(65536)
                if not d:
                    return
                rest += d
            t_end = time.monotonic() + 4.0
            m = mode["m"]
            try:
                if m == "header_drip":
                    sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Pad: ")
                    while time.monotonic() < t_end and not stop_ev.is_set():
                        sock.sendall(b"a")
                        time.sleep(0.25)
                elif m == "continue_flood":
                    while time.monotonic() < t_end and not stop_ev.is_set():
                        sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                        time.sleep(0.02)
                elif m == "trailer_flood":
                    sock.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n"
                        b"Connection: close\r\n\r\n" + b"%x\r\n" % len(assoc_bytes) + assoc_bytes + b"\r\n0\r\n"
                    )
                    while time.monotonic() < t_end and not stop_ev.is_set():
                        sock.sendall(b"X-Trailer: y\r\n")
                        time.sleep(0.02)
            except OSError:
                return

    class _TcpSrv(socketserver.ThreadingTCPServer):
        daemon_threads = True
        allow_reuse_address = True

    srv = _TcpSrv(("127.0.0.1", 0), _SlowPreBodyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/graphql"
        bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
        for idx, m in enumerate(("header_drip", "continue_flood", "trailer_flood")):
            mode["m"] = m
            svc = DiseaseViewService(
                site_dir=bundle / "site",
                db_path=bundle / "map" / "a4b_map.sqlite",
                cache_dir=tmp_path / f"wd_cache_{idx}",
                ot_api_url=url,
                ot_release="26.09",
                request_timeout_seconds=0.4,
                total_fetch_timeout_seconds=0.6,
                allow_insecure_local_for_tests=True,
                expression_genes=0,
            )
            t0 = time.monotonic()
            with pytest.raises(UpstreamTimeoutError):
                svc.get_disease_view(did, client_ip="198.51.100.9")
            assert (time.monotonic() - t0) < 2.0, m
    finally:
        stop_ev.set()
        srv.shutdown()
        srv.server_close()

    # Slow DNS lookup must also time out cleanly within deadline
    dns_gate = threading.Event()
    try:
        with monkeypatch.context() as mp:
            def slow_dns(*_a: Any, **_kw: Any) -> list[Any]:
                dns_gate.wait(timeout=5.0)
                return []

            mp.setattr(socket, "getaddrinfo", slow_dns)
            t0 = time.monotonic()
            with pytest.raises(UpstreamTimeoutError, match="DNS"):
                _assert_host_public_dns("slow.example.org", timeout_s=0.15)
            assert (time.monotonic() - t0) < 1.0
    finally:
        dns_gate.set()


def test_repeated_drug_rows_linear_capped_and_deadline_enforced(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    did = "MONDO_1000001"
    table, allowed, forbidden_lower = load_open_core_source_table()

    # Over-3,000 drug rows must be refused regardless of count
    over_drugs = {
        "data": {
            "disease": {
                "id": did,
                "drugAndClinicalCandidates": {
                    "count": 10**9,
                    "rows": [
                        {
                            "drug": {"id": f"CHEMBL{i:07d}", "name": f"Drug {i}"},
                            "clinicalReports": [
                                {"id": f"r-{i}", "source": "CT.gov", "provider": "AACT", "clinicalStage": "PHASE_2"}
                            ],
                        }
                        for i in range(3005)
                    ],
                },
            }
        }
    }
    with pytest.raises(UpstreamFetchError, match="exceeding limit"):
        _extract_drugs_open_core(
            did,
            drugs_doc=over_drugs,
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
        )

    # 300 vs 3,000 repeated drug rows with distinct stages run in O(n), not quadratic
    def _rep_rows(n: int) -> list[dict[str, Any]]:
        return [
            {
                "drug": {"id": "CHEMBL1", "name": "SYNTHDRUG"},
                "clinicalReports": [
                    {"id": f"r-{i}", "source": "CT.gov", "provider": "AACT", "clinicalStage": f"S{i:06d}"}
                ],
            }
            for i in range(n)
        ]

    import gc

    rows_300 = _rep_rows(300)
    gc.collect()
    t_300_start = time.monotonic()
    _extract_drugs_open_core(
        did,
        drugs_doc={"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 300, "rows": rows_300}}}},
        table=table,
        allowed=allowed,
        forbidden_lower=forbidden_lower,
    )
    t_300 = time.monotonic() - t_300_start

    repeated_rows = _rep_rows(3000)
    gc.collect()
    t0 = time.monotonic()
    drugs_out, used_src = _extract_drugs_open_core(
        did,
        drugs_doc={"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 3000, "rows": repeated_rows}}}},
        table=table,
        allowed=allowed,
        forbidden_lower=forbidden_lower,
    )
    t_3000 = time.monotonic() - t0
    assert t_3000 < 0.35
    assert (t_3000 / max(t_300, 0.005)) < 25.0
    assert len(drugs_out) == 1
    assert len(drugs_out[0]["disease_links"][0]["stages"]) == 3000
    assert "aact" in used_src

    # Expired deadline inside assoc, drugs, and expression extraction raises UpstreamTimeoutError
    expired = time.monotonic() - 0.1
    with pytest.raises(UpstreamTimeoutError):
        _extract_associations_open_core(
            did,
            release="26.09",
            assoc_doc={
                "data": {
                    "disease": {
                        "id": did,
                        "name": "syn",
                        "associatedTargets": {
                            "count": 1,
                            "rows": [
                                {
                                    "target": {"id": "ENSG99900000001", "approvedSymbol": "SYN1"},
                                    "score": 0.5,
                                    "datatypeScores": [],
                                    "datasourceScores": [{"id": "orphanet", "score": 0.5}],
                                }
                            ],
                        },
                    }
                }
            },
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
            deadline=expired,
        )
    with pytest.raises(UpstreamTimeoutError):
        _extract_drugs_open_core(
            did,
            drugs_doc={"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 3000, "rows": repeated_rows}}}},
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
            deadline=expired,
        )
    # Row-loop, MoA-loop, and payload-assembly deadline checks fire on expired/advancing deadlines
    with pytest.raises(UpstreamTimeoutError):
        _extract_drugs_open_core(
            did,
            drugs_doc={
                "data": {
                    "disease": {
                        "id": did,
                        "drugAndClinicalCandidates": {
                            "count": 1,
                            "rows": [{"drug": {"id": "CHEMBL1", "name": "D"}, "clinicalReports": []}],
                        },
                    }
                }
            },
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
            deadline=expired,
        )
    with monkeypatch.context() as mp:
        ticks_moa = iter([10.0, 25.0])
        mp.setattr(diseases_mod.time, "monotonic", lambda: next(ticks_moa, 25.0))
        with pytest.raises(UpstreamTimeoutError):
            _extract_drugs_open_core(
                did,
                drugs_doc={
                    "data": {
                        "disease": {
                            "id": did,
                            "drugAndClinicalCandidates": {
                                "count": 1,
                                "rows": [
                                    {
                                        "drug": {
                                            "id": "CHEMBL1",
                                            "name": "D",
                                            "mechanismsOfAction": {
                                                "rows": [
                                                    {
                                                        "mechanismOfAction": "Inhibitor",
                                                        "actionType": "INHIBITOR",
                                                        "references": [],
                                                        "targets": [],
                                                    }
                                                ]
                                            },
                                        },
                                        "clinicalReports": [],
                                    }
                                ],
                            },
                        }
                    }
                },
                table=table,
                allowed=allowed,
                forbidden_lower=forbidden_lower,
                deadline=20.0,
            )
    with pytest.raises(UpstreamTimeoutError):
        _assemble_open_core_payload(
            did,
            release="26.09",
            disease_name="D",
            assoc_total_count=0,
            assoc_rows_count=0,
            genes_out=[],
            drugs_out=[],
            expression_out=[],
            used_sources=set(),
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
            view_origin="on_demand_ot",
            reviewed=False,
            cached=False,
            origin_label="OT",
            deadline=expired,
        )
    with pytest.raises(UpstreamTimeoutError):
        _extract_single_expression_open_core(
            "ENSG99900000001",
            edoc={
                "data": {
                    "target": {
                        "id": "ENSG99900000001",
                        "approvedSymbol": "SYN1",
                        "baselineExpression": {
                            "count": 1,
                            "rows": [
                                {
                                    "datasourceId": "gtex",
                                    "datatypeId": "rna",
                                    "unit": "TPM",
                                    "median": 1.0,
                                    "tissueBiosample": None,
                                    "celltypeBiosample": None,
                                    "tissueBiosampleFromSource": "t",
                                    "celltypeBiosampleFromSource": None,
                                }
                            ],
                        },
                    }
                }
            },
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
            deadline=expired,
        )

    # Missing disease.name and missing expression approvedSymbol must be refused (not fall back to ID)
    with pytest.raises(UpstreamFetchError, match="missing name"):
        _extract_associations_open_core(
            did,
            release="26.09",
            assoc_doc={"data": {"disease": {"id": did, "associatedTargets": {"count": 0, "rows": []}}}},
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
        )
    with pytest.raises(UpstreamFetchError, match="approvedSymbol"):
        _extract_single_expression_open_core(
            "ENSG99900000001",
            edoc={"data": {"target": {"id": "ENSG99900000001", "baselineExpression": {"count": 0, "rows": []}}}},
            table=table,
            allowed=allowed,
            forbidden_lower=forbidden_lower,
        )


def test_bounded_dns_pool_pinned_ip_connect_and_watchdog_timer_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect

    def _guard_nonlocal(self: socket.socket, address: Any) -> Any:
        if self.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1"):
            raise OSError("test refuses non-local connect")
        return real_connect(self, address)

    # Bounded DNS pool prevents unbounded thread growth during stalled DNS
    never = threading.Event()
    try:
        with monkeypatch.context() as mp:
            mp.setattr(socket.socket, "connect", _guard_nonlocal)
            mp.setattr(socket, "getaddrinfo", lambda *_a, **_kw: never.wait() and [])
            fetch = make_http_ot_fetcher("https://upstream.invalid/graphql")
            th0 = threading.active_count()
            t_pool0 = time.monotonic()
            for _ in range(20):
                with pytest.raises(UpstreamTimeoutError):
                    fetch(Q_META, {}, 0.05)
            assert (time.monotonic() - t_pool0) < 2.0
            time.sleep(0.1)
            assert threading.active_count() - th0 < 10
    finally:
        never.set()
        time.sleep(0.05)

    # Pinned-IP connect avoids second getaddrinfo inside connection, and DNS respects fetch deadline
    calls = {"n": 0}
    with monkeypatch.context() as mp:
        def _gai_once(host: Any, port: Any, *_a: Any, **_kw: Any) -> list[Any]:
            calls["n"] += 1
            if calls["n"] == 1:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", port or 0))]
            time.sleep(2.5)
            raise OSError("second lookup stalled")

        mp.setattr(socket.socket, "connect", _guard_nonlocal)
        mp.setattr(socket, "getaddrinfo", _gai_once)
        fetch = make_http_ot_fetcher("https://upstream.invalid/graphql")
        t0 = time.monotonic()
        with pytest.raises(UpstreamFetchError):
            fetch(Q_META, {}, 0.4)
        assert (time.monotonic() - t0) < 1.2
        assert calls["n"] == 1

    # Passing deadline to _assert_host_public_dns kills dns_deadline_not_passed
    dns_gate = threading.Event()
    try:
        with monkeypatch.context() as mp:
            def _slow_first(*_a: Any, **_kw: Any) -> list[Any]:
                dns_gate.wait(timeout=2.0)
                return []

            mp.setattr(socket, "getaddrinfo", _slow_first)
            fetch = make_http_ot_fetcher("https://upstream.invalid/graphql")
            t0 = time.monotonic()
            with pytest.raises(UpstreamTimeoutError):
                fetch(Q_META, {}, 0.08)
            assert (time.monotonic() - t0) < 0.4
    finally:
        dns_gate.set()
        time.sleep(0.05)

    # Queued DNS lookup cancelled when workers are busy releases its permit (N14) and fails fast (dns_pool_full)
    gate = threading.Event()
    started = threading.Barrier(_DNS_MAX_WORKERS + 1, timeout=5.0)
    blockers = [_DNS_EXECUTOR.submit(lambda: (started.wait(), gate.wait(5.0))) for _ in range(_DNS_MAX_WORKERS)]
    try:
        started.wait()
        with monkeypatch.context() as mp:
            mp.setattr(socket.socket, "connect", _guard_nonlocal)
            mp.setattr(
                socket,
                "getaddrinfo",
                lambda host, port, *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))],
            )
            fetch = make_http_ot_fetcher("https://upstream.invalid/graphql")
            t0 = time.monotonic()
            with pytest.raises(UpstreamTimeoutError):
                fetch(Q_META, {}, 0.05)
            # Cancelled queued lookup fails at budget without waiting 2.0 s for pool permit
            assert (time.monotonic() - t0) < 0.25
        gate.set()
        for b in blockers:
            b.result(timeout=5.0)
        assert _DNS_INFLIGHT_SEM._value == _DNS_MAX_WORKERS
    finally:
        gate.set()

    # Connect uses pinned IP, clamps timeout to remaining deadline, and attaches socket to watchdog
    observed_connects: list[tuple[Any, float | None, Any]] = []

    class _AbortConnect(OSError):
        pass

    with monkeypatch.context() as mp:
        def _slow_public_gai(host: Any, port: Any, *_a: Any, **_kw: Any) -> list[Any]:
            time.sleep(0.15)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port or 443))]

        def _spy_connect(self: socket.socket, address: Any) -> Any:
            wd = _ACTIVE_WATCHDOG.get()
            wd_sock = wd._sock if wd is not None else None
            observed_connects.append((address, self.gettimeout(), wd_sock is self))
            raise _AbortConnect("stop after recording pinned connect")

        mp.setattr(socket, "getaddrinfo", _slow_public_gai)
        mp.setattr(socket.socket, "connect", _spy_connect)
        fetch = make_http_ot_fetcher("https://upstream.invalid/graphql")
        with pytest.raises(UpstreamFetchError):
            fetch(Q_META, {}, 0.3)
    assert len(observed_connects) == 1
    conn_addr, conn_timeout, was_watched = observed_connects[0]
    assert conn_addr == ("93.184.216.34", 443)
    assert conn_timeout is not None and conn_timeout <= 0.18
    assert was_watched is True

    # Direct _open_watched_socket clamps socket timeout to remaining deadline (kills connect_timeout_ignores_deadline)
    import http.client

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv_sock:
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        srv_port = srv_sock.getsockname()[1]
        wd_direct = _DeadlineWatchdog(time.monotonic() + 0.12)
        wd_tok = _ACTIVE_WATCHDOG.set(wd_direct)
        conn_direct = http.client.HTTPConnection("127.0.0.1", srv_port, timeout=10.0)
        opened_sock: socket.socket | None = None
        try:
            opened_sock = _open_watched_socket(conn_direct, [(socket.AF_INET, socket.SOCK_STREAM, 6, "127.0.0.1")])
            t_set = opened_sock.gettimeout()
            assert t_set is not None and t_set <= 0.15
        finally:
            if opened_sock is not None:
                opened_sock.close()
            _ACTIVE_WATCHDOG.reset(wd_tok)
            wd_direct.close()

    # Fast HTTP call cancels _DeadlineWatchdog timer immediately (kills watchdog_timer_not_cancelled)
    class _FastMetaHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            _ = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
            out = json.dumps({"data": {"meta": {"dataVersion": {"year": 26, "month": 9}}}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def log_message(self, *_args: Any) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FastMetaHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        before_timers = {t.ident for t in threading.enumerate() if isinstance(t, threading.Timer) and t.is_alive()}
        fetch_local = make_http_ot_fetcher(f"http://127.0.0.1:{srv.server_address[1]}/graphql", allow_insecure_local_for_tests=True)
        doc = fetch_local(Q_META, {}, 30.0)
        assert doc["data"]["meta"]["dataVersion"]["year"] == 26
        time.sleep(0.05)
        after_timers = {t.ident for t in threading.enumerate() if isinstance(t, threading.Timer) and t.is_alive()}
        assert not (after_timers - before_timers)
    finally:
        srv.shutdown()
        srv.server_close()


def test_r3_live_built_budget_comma_cap_and_expression_row_cap(tmp_path: Path) -> None:
    did = "MONDO_1000001"
    calls_seen: list[str] = []

    # Build ~2,900 valid genes with long padded symbols (> 4 MiB built view, < 8 MiB raw answer)
    # so live_built_budget_none fails in _fetch_from_upstream BEFORE Q_DRUGS is requested.
    many_genes = [
        {
            "target": {"id": f"ENSG{90000000000 + i:011d}", "approvedSymbol": f"GENE{i:04d}_" + ("A" * 1100)},
            "score": 0.5,
            "datatypeScores": [],
            "datasourceScores": [{"id": "orphanet", "score": 0.5}],
        }
        for i in range(2950)
    ]
    oversize_built_assoc = json.dumps(
        {
            "data": {
                "disease": {
                    "id": did,
                    "name": "synthetic disease",
                    "associatedTargets": {"count": len(many_genes), "rows": many_genes},
                }
            }
        },
        separators=(",", ":"),
    ).encode("utf-8")
    comma_pad_drugs = (
        '{"data":{"disease":{"id":"' + did + '","drugAndClinicalCandidates":{"count":0,"rows":[]}}},"pad":"'
        + ("," * (MAX_JSON_COMMAS + 10))
        + '"}'
    ).encode("utf-8")
    over_expr = json.dumps(
        {
            "data": {
                "target": {
                    "id": "ENSG99900000001",
                    "approvedSymbol": "SYN1",
                    "baselineExpression": {
                        "count": 3005,
                        "rows": [
                            {
                                "datasourceId": "gtex",
                                "datatypeId": "rna",
                                "unit": "TPM",
                                "median": 1.0,
                                "tissueBiosample": {"biosampleId": f"UBERON_{i:07d}", "biosampleName": "t"},
                                "celltypeBiosample": None,
                                "tissueBiosampleFromSource": "t",
                                "celltypeBiosampleFromSource": None,
                            }
                            for i in range(3005)
                        ],
                    },
                }
            }
        },
        separators=(",", ":"),
    ).encode("utf-8")

    class _MutantKillHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or "0")))
            q = body["query"]
            if "associatedTargets" in q:
                calls_seen.append("assoc")
                out = oversize_built_assoc
            elif "drugAndClinicalCandidates" in q:
                calls_seen.append("drugs")
                out = comma_pad_drugs
            else:
                calls_seen.append("expr")
                out = over_expr
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            try:
                self.wfile.write(out)
            except OSError:
                return

        def log_message(self, *_args: Any) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), _MutantKillHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/graphql"
        fetcher = make_http_ot_fetcher(url, allow_insecure_local_for_tests=True)

        # Kills json_comma_cap_off
        with pytest.raises(UpstreamFetchError, match="complexity cap"):
            fetcher(Q_DRUGS, {"id": did}, 5.0)

        # Kills expression_rows_over_3000_allowed
        bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)
        svc_expr = DiseaseViewService(
            site_dir=bundle / "site",
            db_path=bundle / "map" / "a4b_map.sqlite",
            cache_dir=tmp_path / "cache_expr",
            ot_api_url=url,
            ot_release="26.09",
            allow_insecure_local_for_tests=True,
            expression_genes=1,
        )
        assoc_ok = {
            "data": {
                "disease": {
                    "id": did,
                    "name": "synthetic",
                    "associatedTargets": {
                        "count": 1,
                        "rows": [
                            {
                                "target": {"id": "ENSG99900000001", "approvedSymbol": "SYN1"},
                                "score": 0.5,
                                "datatypeScores": [],
                                "datasourceScores": [{"id": "orphanet", "score": 0.5}],
                            }
                        ],
                    },
                }
            }
        }
        drugs_ok = {"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
        svc_expr.fetcher = lambda q, v, t: (
            assoc_ok if "associatedTargets" in q else (drugs_ok if "drugAndClinicalCandidates" in q else fetcher(q, v, t))
        )
        with pytest.raises(UpstreamFetchError, match="exceeding limit"):
            svc_expr.get_disease_view(did, client_ip="198.51.100.1")

        # Kills live_built_budget_none: _fetch_from_upstream must fail inside assoc extraction before Q_DRUGS runs
        calls_seen.clear()
        client = TestClient(
            create_app(
                bundle,
                ot_cache_dir=tmp_path / "cache_budget",
                ot_api_url=url,
                ot_release="26.09",
                allow_insecure_local_ot_for_tests=True,
            )
        )
        assert client.get(f"/api/disease?id={did}").status_code == 502
        assert calls_seen == ["assoc"]

        # Verify bounded JSON endpoint GET/HEAD with reviewed stored view
        views_dir = bundle / "site" / "disease" / "views"
        views_dir.mkdir(parents=True, exist_ok=True)
        (views_dir / "MONDO_0001734.json").write_text(
            json.dumps({"disease_id": "MONDO_0001734", "layer": "open_core", "genes": [], "drugs": [], "sources": []}),
            encoding="utf-8",
        )
        r_head = client.head("/api/disease?id=MONDO_0001734")
        assert r_head.status_code == 200
        assert r_head.headers.get("cache-control") == "no-store"
        assert r_head.headers.get("x-content-type-options") == "nosniff"
        r_get = client.get("/api/disease?id=MONDO_0001734")
        assert r_get.status_code == 200
        assert r_get.json()["reviewed"] is True

        # Kills total_budget_off: once assoc consumes the budget, Q_DRUGS must not be called
        slow_calls: list[str] = []

        def _slow_assoc_fetcher(q: str, _v: dict[str, Any], _t: float) -> dict[str, Any]:
            if "associatedTargets" in q:
                slow_calls.append("assoc")
                time.sleep(0.15)
                return assoc_ok
            slow_calls.append("other")
            return drugs_ok

        svc_budget = DiseaseViewService(
            site_dir=bundle / "site",
            db_path=bundle / "map" / "a4b_map.sqlite",
            cache_dir=tmp_path / "cache_tb",
            ot_release="26.09",
            ot_fetcher=_slow_assoc_fetcher,
            request_timeout_seconds=1.0,
            total_fetch_timeout_seconds=0.1,
            expression_genes=0,
        )
        with pytest.raises(UpstreamTimeoutError):
            svc_budget.get_disease_view(did, client_ip="198.51.100.8")
        assert slow_calls == ["assoc"]

        # Kills drugs_deadline_not_passed: Q_DRUGS finishing past budget raises inside _extract_drugs_open_core
        def _slow_drugs_fetcher(q: str, _v: dict[str, Any], _t: float) -> dict[str, Any]:
            if "associatedTargets" in q:
                return assoc_ok
            time.sleep(0.15)
            return {
                "data": {
                    "disease": {
                        "id": did,
                        "drugAndClinicalCandidates": {
                            "count": 1,
                            "rows": [
                                {
                                    "drug": {"id": "CHEMBL1", "name": "SYNTHDRUG"},
                                    "clinicalReports": [
                                        {"id": "r-1", "source": "CT.gov", "provider": "AACT", "clinicalStage": "PHASE_2"}
                                    ],
                                }
                            ],
                        },
                    }
                }
            }

        svc_drugs_tb = DiseaseViewService(
            site_dir=bundle / "site",
            db_path=bundle / "map" / "a4b_map.sqlite",
            cache_dir=tmp_path / "cache_dtb",
            ot_release="26.09",
            ot_fetcher=_slow_drugs_fetcher,
            request_timeout_seconds=1.0,
            total_fetch_timeout_seconds=0.1,
            expression_genes=0,
        )
        with pytest.raises(UpstreamTimeoutError):
            svc_drugs_tb.get_disease_view(did, client_ip="198.51.100.9")
    finally:
        srv.shutdown()
        srv.server_close()


def test_r5_post_loop_deadline_n15_stored_cap_n16_render_slots_n17_and_quote_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    did = "MONDO_1000001"
    bundle = _create_min_bundle(tmp_path / "bundle", build_full_map=True)

    # N16: reviewed stored view, cache entry, and local mirror > 4 MiB (< MAX_VIEW_FILE_BYTES) all serve 200
    large_id = "MONDO_1000099"
    large_genes = [
        {
            "gene_id": f"ENSG{90000000000 + i:011d}",
            "symbol": f"G{i}",
            "rank": i + 1,
            "order_score": 0.5,
            "order_source": "orphanet",
            "order_source_name": "Orphanet",
            "sources": [
                {
                    "source": "orphanet",
                    "source_name": "Orphanet",
                    "licence": "CC BY 4.0",
                    "layer": "open_core",
                    "score": 0.5,
                    "release": "26.09",
                    "pad": "x" * 1400,
                }
            ],
        }
        for i in range(2800)
    ]
    large_view = {
        "api_version": "0.1",
        "disease_id": large_id,
        "disease_curie": "MONDO:1000099",
        "disease_name": "large stored view",
        "ot_release": "26.09",
        "layer": "open_core",
        "view_origin": "reviewed_stored",
        "reviewed": True,
        "cached": False,
        "origin_label": "Reviewed",
        "stats": {"genes_associated": len(large_genes), "drugs": 0, "claims_from_papers": 0, "map_links": 0, "expression_genes": 0},
        "genes": large_genes,
        "drugs": [],
        "expression": [],
        "sources": [],
        "map_links": [],
    }
    raw_large = (json.dumps(large_view, separators=(",", ":")) + "\n").encode("utf-8")
    assert MAX_DISEASE_PAYLOAD_BYTES < len(raw_large) < MAX_VIEW_FILE_BYTES
    views_dir = bundle / "site" / "disease" / "views"
    views_dir.mkdir(parents=True, exist_ok=True)
    (views_dir / f"{large_id}.json").write_bytes(raw_large)

    big_cache = DiseaseViewCache(tmp_path / "big_cache", max_bytes=16 * 1024 * 1024)
    assert big_cache.put(large_id, "26.09", large_view)
    assert big_cache.get(large_id, "26.09") is not None

    client_big = TestClient(create_app(bundle, ot_cache_dir=tmp_path / "big_svc_cache", ot_api_url="off"))
    assert client_big.get(f"/api/disease?id={large_id}").status_code == 200

    # N15: deadline expiring before cache.put and before serialization raises UpstreamTimeoutError
    assoc_min = {
        "data": {
            "disease": {
                "id": did,
                "name": "synthetic",
                "associatedTargets": {
                    "count": 1,
                    "rows": [
                        {
                            "target": {"id": "ENSG99900000001", "approvedSymbol": "SYN1"},
                            "score": 0.5,
                            "datatypeScores": [],
                            "datasourceScores": [{"id": "orphanet", "score": 0.5}],
                        }
                    ],
                },
            }
        }
    }
    drugs_min = {"data": {"disease": {"id": did, "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}

    def _ok_fetch(q: str, _v: dict[str, Any], _t: float) -> dict[str, Any]:
        return assoc_min if "associatedTargets" in q else drugs_min

    svc_n15 = DiseaseViewService(
        site_dir=bundle / "site",
        db_path=bundle / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "cache_n15",
        ot_release="26.09",
        ot_fetcher=_ok_fetch,
        total_fetch_timeout_seconds=0.2,
        expression_genes=0,
    )
    orig_assemble = diseases_mod._assemble_open_core_payload

    def _slow_assemble(*args: Any, **kwargs: Any) -> dict[str, Any]:
        time.sleep(0.25)
        return orig_assemble(*args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(diseases_mod, "_assemble_open_core_payload", _slow_assemble)
        with pytest.raises(UpstreamTimeoutError):
            svc_n15.get_disease_view_json(did, client_ip="198.51.100.1")
    assert svc_n15.cache.get(did, "26.09") is None

    # Quote check inside _serialize_disease_json (kills serialize_quote_check_off)
    with pytest.raises(ValueError, match="quote"):
        _serialize_disease_json({"disease_id": did, "quote": "disallowed"})
    svc_quote = DiseaseViewService(
        site_dir=bundle / "site",
        db_path=bundle / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "cache_quote",
        ot_release="26.09",
        ot_fetcher=_ok_fetch,
        expression_genes=0,
    )
    with monkeypatch.context() as mp:
        mp.setattr(svc_quote, "_attach_map_links", lambda payload, _curie, **_kw: {**payload, "quote": "bad"})
        with pytest.raises(ValueError, match="quote"):
            svc_quote.get_disease_view_json(did, client_ip="198.51.100.2")

    # N17 & render-slot mutants: bounded render slot times out -> 503 across stored, pinned cache, meta cache, and busy fallback
    bundle_slots = _create_min_bundle(tmp_path / "bundle_slots", build_full_map=True)
    small_view = {"disease_id": "MONDO_1000050", "layer": "open_core", "genes": [], "drugs": [], "sources": []}
    sviews = bundle_slots / "site" / "disease" / "views"
    sviews.mkdir(parents=True, exist_ok=True)
    (sviews / "MONDO_1000050.json").write_text(json.dumps(small_view), encoding="utf-8")

    # Test 1: stored_view_render_outside_slot + render_slots_unbounded + N17 503 timeout
    app_stored = create_app(
        bundle_slots,
        ot_cache_dir=tmp_path / "slot_cache_1",
        ot_api_url="off",
        ot_request_timeout_seconds=0.15,
    )
    c_stored = TestClient(app_stored)
    hold = threading.Event()
    entered_n = [0]
    entered_lock = threading.Lock()
    all_entered = threading.Event()
    orig_load = DiseaseViewService._load_reviewed_stored_view

    def _slow_stored(self: DiseaseViewService, disease_id: str) -> dict[str, Any] | None:
        if disease_id == "MONDO_1000050":
            with entered_lock:
                entered_n[0] += 1
                if entered_n[0] >= 4:
                    all_entered.set()
            hold.wait(timeout=2.0)
        return orig_load(self, disease_id)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(DiseaseViewService, "_load_reviewed_stored_view", _slow_stored)
            ths = [threading.Thread(target=lambda: c_stored.get("/api/disease?id=MONDO_1000050")) for _ in range(4)]
            for th in ths:
                th.start()
            assert all_entered.wait(timeout=2.0)
            r_busy = c_stored.get("/api/disease?id=MONDO_1000050")
            assert r_busy.status_code == 503
            assert r_busy.headers.get("retry-after") == "5"
            hold.set()
            for th in ths:
                th.join(timeout=2.0)
    finally:
        hold.set()

    # Test 2: pinned_cache_render_outside_slot, cache_hit_render_outside_slot, busy_fallback_render_outside_slot, json_render_outside_slots
    fetch_gate = threading.Event()
    fetch_entered = threading.Event()

    def _meta_and_data_fetch(q: str, v: dict[str, Any], _t: float) -> dict[str, Any]:
        if "meta {" in q:
            return {"data": {"meta": {"apiVersion": {"x": 26, "y": 9, "z": 0}, "dataVersion": {"year": 26, "month": 9}}}}
        if v.get("id") == "MONDO_1000060":
            return (
                {**assoc_min, "data": {"disease": {**assoc_min["data"]["disease"], "id": "MONDO_1000060"}}}
                if "associatedTargets" in q
                else {**drugs_min, "data": {"disease": {"id": "MONDO_1000060", "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
            )
        if "associatedTargets" in q:
            fetch_entered.set()
            fetch_gate.wait(timeout=2.0)
            return {**assoc_min, "data": {"disease": {**assoc_min["data"]["disease"], "id": v["id"]}}}
        return {**drugs_min, "data": {"disease": {"id": v["id"], "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}

    # Warm pinned & unpinned caches and check live json_render_outside_slots concurrency == 1
    svc_pinned = DiseaseViewService(
        site_dir=bundle_slots / "site",
        db_path=bundle_slots / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "slot_cache_pinned",
        ot_release="26.09",
        ot_fetcher=_meta_and_data_fetch,
        request_timeout_seconds=0.15,
        max_concurrent_fetches=1,
        expression_genes=0,
    )
    assert svc_pinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.1")

    # Pinned cache render slot timeout -> UpstreamBusyError
    p_entered = threading.Event()
    p_hold = threading.Event()
    orig_p_get = svc_pinned.cache.get

    def _slow_p_get(d: str, r: str) -> dict[str, Any] | None:
        p_entered.set()
        p_hold.wait(timeout=2.0)
        return orig_p_get(d, r)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(svc_pinned.cache, "get", _slow_p_get)
            th = threading.Thread(target=lambda: svc_pinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.2"))
            th.start()
            assert p_entered.wait(timeout=2.0)
            with pytest.raises(UpstreamBusyError):
                svc_pinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.3")
            p_hold.set()
            th.join(timeout=2.0)
    finally:
        p_hold.set()

    # Non-pinned service: check cache_hit_render_outside_slot AND busy_fallback_render_outside_slot
    svc_unpinned = DiseaseViewService(
        site_dir=bundle_slots / "site",
        db_path=bundle_slots / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "slot_cache_unpinned",
        ot_fetcher=_meta_and_data_fetch,
        request_timeout_seconds=0.15,
        total_fetch_timeout_seconds=5.0,
        max_concurrent_fetches=1,
        expression_genes=0,
    )
    assert svc_unpinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.1")

    # cache_hit_render_outside_slot (TTL still warm, sem_acquired is False)
    u_entered = threading.Event()
    u_hold = threading.Event()
    orig_u_get = svc_unpinned.cache.get

    def _slow_u_get(d: str, r: str) -> dict[str, Any] | None:
        u_entered.set()
        u_hold.wait(timeout=2.0)
        return orig_u_get(d, r)

    try:
        with monkeypatch.context() as mp:
            mp.setattr(svc_unpinned.cache, "get", _slow_u_get)
            th = threading.Thread(target=lambda: svc_unpinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.2"))
            th.start()
            assert u_entered.wait(timeout=2.0)
            with pytest.raises(UpstreamBusyError):
                svc_unpinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.3")
            u_hold.set()
            th.join(timeout=2.0)
    finally:
        u_hold.set()

    # busy_fallback_render_outside_slot: expire meta TTL, occupy fetch slot, slow latest_for_disease
    svc_unpinned._cached_meta_release = None
    b_entered = threading.Event()
    b_hold = threading.Event()
    orig_latest = svc_unpinned.cache.latest_for_disease

    def _slow_latest(d: str) -> dict[str, Any] | None:
        b_entered.set()
        b_hold.wait(timeout=2.0)
        return orig_latest(d)

    try:
        th_fetch = threading.Thread(target=lambda: svc_unpinned.get_disease_view_json("MONDO_1000061", client_ip="198.51.100.4"))
        th_fetch.start()
        assert fetch_entered.wait(timeout=2.0)
        svc_unpinned._cached_meta_release = None
        with monkeypatch.context() as mp:
            mp.setattr(svc_unpinned.cache, "latest_for_disease", _slow_latest)
            th_fallback = threading.Thread(
                target=lambda: svc_unpinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.5")
            )
            th_fallback.start()
            assert b_entered.wait(timeout=2.0)
            with pytest.raises(UpstreamBusyError):
                svc_unpinned.get_disease_view_json("MONDO_1000060", client_ip="198.51.100.6")
            b_hold.set()
            th_fallback.join(timeout=2.0)
        fetch_gate.set()
        th_fetch.join(timeout=2.0)
    finally:
        b_hold.set()
        fetch_gate.set()

    # Live JSON serialization inside fetch slot (kills json_render_outside_slots): slot stays held across _serialize_disease_json
    ser_entered = threading.Event()
    ser_hold = threading.Event()
    orig_ser = diseases_mod._serialize_disease_json

    def _tracked_ser(payload: dict[str, Any]) -> bytes:
        if payload.get("disease_id") == "MONDO_1000071":
            ser_entered.set()
            ser_hold.wait(timeout=2.0)
        return orig_ser(payload)

    svc_live = DiseaseViewService(
        site_dir=bundle_slots / "site",
        db_path=bundle_slots / "map" / "a4b_map.sqlite",
        cache_dir=tmp_path / "slot_cache_live",
        ot_release="26.09",
        ot_fetcher=lambda q, v, _t: (
            {**assoc_min, "data": {"disease": {**assoc_min["data"]["disease"], "id": v["id"]}}}
            if "associatedTargets" in q
            else {**drugs_min, "data": {"disease": {"id": v["id"], "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
        ),
        max_concurrent_fetches=1,
        expression_genes=0,
    )
    try:
        with monkeypatch.context() as mp:
            mp.setattr(diseases_mod, "_serialize_disease_json", _tracked_ser)
            th_l = threading.Thread(target=lambda: svc_live.get_disease_view_json("MONDO_1000071", client_ip="198.51.100.1"))
            th_l.start()
            assert ser_entered.wait(timeout=2.0)
            with pytest.raises(UpstreamBusyError):
                svc_live.get_disease_view_json("MONDO_1000079", client_ip="198.51.100.2")
            ser_hold.set()
            th_l.join(timeout=2.0)
    finally:
        ser_hold.set()


def test_r6_local_mirror_10mib_n21_and_render_wait_timeout(tmp_path: Path) -> None:
    # N21: local raw mirrors and GraphQL builder obey MAX_VIEW_FILE_BYTES (10 MiB) when requested, vs 4 MiB live cap
    bundle = _create_min_bundle(tmp_path / "bundle_n21", build_full_map=True)
    target_id = "MONDO_0005015"

    local_dir = tmp_path / "local_mirror"
    raw_dir = local_dir / "26.09" / target_id / "raw"
    shutil.copytree(OT_FIXTURE, raw_dir)

    assoc_path = raw_dir / "associations.json"
    drugs_path = raw_dir / "drugs.json"
    assoc_doc = json.loads(assoc_path.read_text(encoding="utf-8"))
    drugs_doc = json.loads(drugs_path.read_text(encoding="utf-8"))
    expr_doc = json.loads((raw_dir / "expression_ENSG99900000001.json").read_text(encoding="utf-8"))

    assoc_doc["response"]["data"]["disease"]["id"] = target_id
    drugs_doc["response"]["data"]["disease"]["id"] = target_id
    drugs_path.write_text(json.dumps(drugs_doc), encoding="utf-8")

    orig_rows = assoc_doc["response"]["data"]["disease"]["associatedTargets"]["rows"]
    template_row = json.loads(json.dumps(orig_rows[0]))
    pad_sym = "X" * 2000
    extra_rows = []
    for idx in range(2200):
        row = json.loads(json.dumps(template_row))
        row["target"] = {"id": f"ENSG999{idx + 100:08d}", "approvedSymbol": f"BIG_{idx:04d}_{pad_sym}"}
        extra_rows.append(row)
    all_rows = list(orig_rows) + extra_rows
    assoc_doc["response"]["data"]["disease"]["associatedTargets"]["rows"] = all_rows
    assoc_doc["response"]["data"]["disease"]["associatedTargets"]["count"] = len(all_rows)
    assoc_path.write_text(json.dumps(assoc_doc), encoding="utf-8")

    manifest = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["disease_id"] = target_id
    for req in manifest["requests"]:
        fn = req["file"]
        manifest["sha256"][fn] = hashlib.sha256((raw_dir / fn).read_bytes()).hexdigest()
    (raw_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    # Default 4 MiB cap refuses >4 MiB view; explicit 10 MiB cap succeeds on both raw_dir and graphql builders
    with pytest.raises(UpstreamFetchError, match="maximum allowed size"):
        build_open_core_view_from_raw_dir(raw_dir, target_id)

    big_raw_view = build_open_core_view_from_raw_dir(raw_dir, target_id, max_payload_bytes=MAX_VIEW_FILE_BYTES)
    assert len(json.dumps(big_raw_view).encode("utf-8")) > MAX_DISEASE_PAYLOAD_BYTES

    gql_assoc = {"data": assoc_doc["response"]["data"]}
    gql_drugs = {"data": drugs_doc["response"]["data"]}
    gql_expr = {"ENSG99900000001": {"data": expr_doc["response"]["data"]}}
    with pytest.raises(UpstreamFetchError, match="maximum allowed size"):
        build_open_core_view_from_graphql(
            target_id,
            release="26.09",
            assoc_doc=gql_assoc,
            drugs_doc=gql_drugs,
            expression_docs=gql_expr,
            view_origin="on_demand_ot",
            reviewed=False,
            cached=False,
            origin_label="OT",
        )
    big_gql_view = build_open_core_view_from_graphql(
        target_id,
        release="26.09",
        assoc_doc=gql_assoc,
        drugs_doc=gql_drugs,
        expression_docs=gql_expr,
        view_origin="on_demand_local",
        reviewed=False,
        cached=False,
        origin_label="Local",
        max_payload_bytes=MAX_VIEW_FILE_BYTES,
    )
    assert len(big_gql_view["genes"]) == len(big_raw_view["genes"])
    assert len(big_gql_view["genes"]) > 2200
    assert len(json.dumps(big_gql_view).encode("utf-8")) > MAX_DISEASE_PAYLOAD_BYTES

    app_cache_dir = tmp_path / "app_cache_n21"
    app = create_app(
        bundle,
        ot_cache_dir=app_cache_dir,
        ot_cache_max_bytes=50 * 1024 * 1024,
        ot_local_dir=local_dir,
        ot_api_url="off",
        ot_rate_limit_requests=100,
    )
    client = TestClient(app)
    resp = client.get(f"/api/disease?id={target_id}")
    assert resp.status_code == 200
    assert len(resp.content) > MAX_DISEASE_PAYLOAD_BYTES
    assert resp.json()["view_origin"] == "on_demand_local"
    assert DiseaseViewCache(app_cache_dir, max_bytes=50 * 1024 * 1024).get(target_id, "26.09") is not None

    # _render_slot waits up to request_timeout_seconds and succeeds when a slot frees before timeout
    svc_n21 = DiseaseViewService(
        site_dir=bundle / "site",
        db_path=bundle / "map" / "a4b_map.sqlite",
        cache_dir=app_cache_dir,
        cache_max_bytes=50 * 1024 * 1024,
        ot_local_dir=local_dir,
        ot_fetcher=None,
        max_concurrent_fetches=1,
        request_timeout_seconds=0.8,
    )
    held = svc_n21._render_semaphore.acquire(blocking=False)
    assert held is True
    releaser = threading.Timer(0.15, svc_n21._render_semaphore.release)
    releaser.daemon = True
    releaser.start()
    try:
        out_bytes = svc_n21.get_disease_view_json(target_id, client_ip="198.51.100.1")
        assert len(out_bytes) > MAX_DISEASE_PAYLOAD_BYTES
    finally:
        releaser.join(timeout=1.0)
