"""Tests for B1-Backend: incremental L1/L2 bundles, bundle search, and full strict-member pagination."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import sqlite3
import sys
from typing import Any

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b import incremental_serve_db as isdb  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.incremental_serve_db import IncrementalServeDB  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME, build_map_sqlite_release  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.fts import (  # noqa: E402
    FTS_DB_FILENAME,
    PAGE_SIZE,
    InvalidQueryError,
    assert_no_quote_fields,
    build_fts_index,
    query_bundle_members,
    query_fts_search,
)
from a4b.server.shell_pages import build_thin_shell_site  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    SYNTH_GENE_B,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
HUMAN = "NCBITaxon:9606"
BUILT_AT = "2026-12-31T00:00:00Z"
SENTINEL_QUOTE = "SYNTH_B1_PRIVATE_QUOTE_DO_NOT_LEAK_731942"

ANATOMIES = [
    ("UBERON:0002113", "kidney"),
    ("UBERON:0002107", "liver"),
    ("UBERON:0000955", "brain"),
    ("UBERON:0002048", "lung"),
    ("UBERON:0000948", "heart"),
    ("UBERON:0001264", "pancreas"),
]


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.delenv("A4B_TILES_DB", raising=False)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("b1_backend_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_entry(
    papers_root: Path,
    paper_id: str,
    *,
    claims_spec: list[dict[str, Any]],
    title: str | None = None,
    year: int = 2026,
    dataset_id: str | None = None,
    anatomy_id: str = "UBERON:0002113",
    anatomy_label: str = "kidney",
    contributor: str = "synth_alice",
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
        "doi": f"10.1234/b1.{paper_id.lower()}",
        "title": title or f"Synthetic B1 study {paper_id}",
        "year": year,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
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
        if "subject_form" in spec:
            subj["form"] = spec["subject_form"]
        obj: dict[str, Any] = {
            "kind": spec.get("object_kind", "disease"),
            "label": spec.get("object_label", "synthetic fixture condition A"),
            "id": spec.get("object_id", SYNTH_DISEASE),
        }
        claim_obj: dict[str, Any] = {
            "claim_id": spec.get("claim_id", f"c{idx:02d}"),
            "subject": subj,
            "predicate": spec.get("predicate", "differs_between"),
            "object": obj,
            "direction": spec.get("direction", "increase"),
            "context_id": "ctx1",
            "significance": spec.get("significance", "significant"),
            "claim_type": spec.get("claim_type", "qualitative_result"),
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": SENTINEL_QUOTE},
        }
        if "comparison" in spec and spec["comparison"] is None:
            pass
        else:
            claim_obj["comparison"] = spec.get(
                "comparison", {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}}
            )
        claims.append(claim_obj)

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


def _rows(db_path: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _full_rebuild(
    work_dir: Path,
    papers_root: Path,
    views: Path,
    reg: Registry,
    *,
    build_commit: str,
) -> tuple[Path, Path]:
    exp_dir = work_dir / "export"
    rel_dir = work_dir / "release"
    export_site_data(
        [SYNTH_DISEASE],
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
        built_at=BUILT_AT,
        skip_git_history=True,
    )
    map_db = rel_dir / MAP_SQLITE_FILENAME
    fts_db = rel_dir / FTS_DB_FILENAME
    build_fts_index(map_db, fts_db, concepts_dir=REPO_ROOT / "concepts")
    return map_db, fts_db


def _assert_l1_l2_parity(inc_map: Path, inc_fts: Path, ref_map: Path, ref_fts: Path) -> None:
    for table, order in (
        ("node_clusters", "cluster_id"),
        ("node_cluster_members", "cluster_id, node_id"),
        ("link_bundles", "bundle_id"),
        ("link_bundle_members", "bundle_id, link_key"),
    ):
        inc_rows = _rows(
            inc_map,
            f"SELECT * FROM {table} WHERE {'cluster_id' if 'cluster' in table else 'bundle_id'} LIKE 'L1:%' "
            f"OR {'cluster_id' if 'cluster' in table else 'bundle_id'} LIKE 'L2:%' ORDER BY {order}",
        )
        ref_rows = _rows(
            ref_map,
            f"SELECT * FROM {table} WHERE {'cluster_id' if 'cluster' in table else 'bundle_id'} LIKE 'L1:%' "
            f"OR {'cluster_id' if 'cluster' in table else 'bundle_id'} LIKE 'L2:%' ORDER BY {order}",
        )
        assert inc_rows == ref_rows, f"L1/L2 mismatch in {table}"

    # Verify FTS bundle docs match full rebuild identically.
    inc_bundle_docs = {
        r["item_key"]: (r["subtype"], r["directed"], r["status"], r["rank_score"], r["payload_json"])
        for r in _rows(
            inc_fts,
            "SELECT k.item_key, d.subtype, d.directed, d.status, d.rank_score, d.payload_json "
            "FROM _fts_doc_keys k JOIN search_docs d ON d.doc_id = k.doc_id "
            "WHERE k.item_type = 'bundle' ORDER BY k.item_key",
        )
    }
    ref_bundle_docs = {
        json.loads(r["payload_json"])["id"]: (
            r["subtype"],
            r["directed"],
            r["status"],
            r["rank_score"],
            r["payload_json"],
        )
        for r in _rows(
            ref_fts,
            "SELECT subtype, directed, status, rank_score, payload_json "
            "FROM search_docs WHERE item_type = 'bundle' ORDER BY doc_id",
        )
    }
    assert inc_bundle_docs == ref_bundle_docs

    n_docs = _rows(inc_fts, "SELECT COUNT(*) AS n FROM search_docs")[0]["n"]
    n_keys = _rows(inc_fts, "SELECT COUNT(*) AS n FROM _fts_doc_keys")[0]["n"]
    im = _rows(inc_fts, "SELECT keyed_version, doc_count FROM _fts_incremental_meta")[0]
    assert im == {"keyed_version": 1, "doc_count": n_docs}
    assert n_keys == n_docs


def test_incremental_l1_l2_parity_across_bootstrap_inserts_edits_deletes(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_entry(
        papers_root,
        "PMC0002001",
        dataset_id="GSE700001",
        anatomy_id="UBERON:0002113",
        anatomy_label="kidney",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_id": SYNTH_DISEASE,
                "direction": "increase",
            }
        ],
    )
    assert validate_entry(e1, reg=reg) == []

    inc_map = tmp_path / "inc" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "inc" / FTS_DB_FILENAME
    db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit="b100001",
        built_at=BUILT_AT,
        views_dir=views,
    )
    ref1_map, ref1_fts = _full_rebuild(tmp_path / "ref1", papers_root, views, reg, build_commit="b100001")
    _assert_l1_l2_parity(inc_map, inc_fts, ref1_map, ref1_fts)

    # Insert paper 2: same gene (protein modality), different anatomy (liver) -> joins L2 bundle across contexts.
    e2 = _write_entry(
        papers_root,
        "PMC0002002",
        dataset_id="GSE700002",
        anatomy_id="UBERON:0002107",
        anatomy_label="liver",
        claims_spec=[
            {
                "subject_kind": "protein",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_id": SYNTH_DISEASE,
                "direction": "increase",
            },
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_B,
                "subject_label": "SYNTH_GENE_B",
                "object_id": SYNTH_DISEASE,
                "predicate": "associated_with",
                "direction": "not_stated",
                "comparison": {"type": "continuous"},
            },
        ],
    )
    assert validate_entry(e2, reg=reg) == []
    res2 = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="b100002",
        built_at=BUILT_AT,
    )
    assert res2["fts_mode"] == "incremental"
    ref2_map, ref2_fts = _full_rebuild(tmp_path / "ref2", papers_root, views, reg, build_commit="b100002")
    _assert_l1_l2_parity(inc_map, inc_fts, ref2_map, ref2_fts)

    # Re-upsert e1 with title-only edit -> zero FTS rewrites and single FTS open.
    _write_entry(
        papers_root,
        "PMC0002001",
        title="Title-only edit for PMC0002001",
        dataset_id="GSE700001",
        anatomy_id="UBERON:0002113",
        anatomy_label="kidney",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_id": SYNTH_DISEASE,
                "direction": "increase",
            }
        ],
    )
    fts_opens: list[str] = []
    traced_sql: list[str] = []
    real_connect = isdb.sqlite3.connect

    def tracing_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        if FTS_DB_FILENAME in str(database):
            fts_opens.append(str(database))
        conn = real_connect(database, *args, **kwargs)
        conn.set_trace_callback(traced_sql.append)
        return conn

    monkeypatch.setattr(isdb.sqlite3, "connect", tracing_connect)
    res_noop = db.apply_paper_delta(
        upsert_paper_dirs=[e1],
        delete_paper_ids=[],
        registry=reg,
        build_commit="b100003",
        built_at=BUILT_AT,
    )
    monkeypatch.setattr(isdb.sqlite3, "connect", real_connect)
    assert res_noop["fts_mode"] == "incremental"
    assert len(fts_opens) == 1
    assert not any(s.startswith("DELETE FROM search_fts") for s in traced_sql)
    assert not any(s.startswith("INSERT INTO search_fts") for s in traced_sql)
    assert not any(s.startswith("DELETE FROM search_docs") for s in traced_sql)
    assert not any(s.startswith("INSERT INTO search_docs") for s in traced_sql)

    # Edit paper 2: flip direction to decrease (creates modality_discordant & context_divergent).
    _write_entry(
        papers_root,
        "PMC0002002",
        dataset_id="GSE700002",
        anatomy_id="UBERON:0002107",
        anatomy_label="liver",
        claims_spec=[
            {
                "subject_kind": "protein",
                "subject_id": SYNTH_GENE_A,
                "subject_label": "SYNTH_GENE_A",
                "object_id": SYNTH_DISEASE,
                "direction": "decrease",
            },
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_B,
                "subject_label": "SYNTH_GENE_B",
                "object_id": SYNTH_DISEASE,
                "predicate": "associated_with",
                "direction": "not_stated",
                "comparison": {"type": "continuous"},
            },
        ],
    )
    res3 = db.apply_paper_delta(
        upsert_paper_dirs=[e2],
        delete_paper_ids=[],
        registry=reg,
        build_commit="b100004",
        built_at=BUILT_AT,
    )
    assert res3["fts_mode"] == "incremental"
    ref3_map, ref3_fts = _full_rebuild(tmp_path / "ref3", papers_root, views, reg, build_commit="b100004")
    _assert_l1_l2_parity(inc_map, inc_fts, ref3_map, ref3_fts)

    # Delete paper 2 -> SYNTH_GENE_B cluster/bundle removed, SYNTH_GENE_A bundle shrinks to 1 paper.
    for child in list(e2.iterdir()):
        child.unlink()
    e2.rmdir()
    res4 = db.apply_paper_delta(
        upsert_paper_dirs=[],
        delete_paper_ids=["PMC0002002"],
        registry=reg,
        build_commit="b100005",
        built_at=BUILT_AT,
    )
    assert res4["fts_mode"] == "incremental"
    ref4_map, ref4_fts = _full_rebuild(tmp_path / "ref4", papers_root, views, reg, build_commit="b100005")
    _assert_l1_l2_parity(inc_map, inc_fts, ref4_map, ref4_fts)


def test_search_bundle_view_and_bundle_members_api_full_pagination(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    # Create 12 distinct strict L0 links (6 anatomies x 2 modalities: rna & protein) in ONE L2 bundle.
    paper_idx = 1
    for mod in ("rna", "protein"):
        for anat_id, anat_lbl in ANATOMIES:
            pid = f"PMC0003{paper_idx:03d}"
            paper_idx += 1
            entry = _write_entry(
                papers_root,
                pid,
                dataset_id=f"GSE80{paper_idx:04d}",
                anatomy_id=anat_id,
                anatomy_label=anat_lbl,
                claims_spec=[
                    {
                        "subject_kind": mod,
                        "subject_id": SYNTH_GENE_A,
                        "subject_label": "SYNTH_GENE_A",
                        "object_id": SYNTH_DISEASE,
                        "predicate": "differs_between",
                        "direction": "increase",
                    }
                ],
            )
            assert validate_entry(entry, reg=reg) == []

    # Add a single-paper undirected bundle for SYNTH_GENE_B.
    entry_single = _write_entry(
        papers_root,
        "PMC0003999",
        dataset_id="GSE809999",
        anatomy_id="UBERON:0002113",
        anatomy_label="kidney",
        claims_spec=[
            {
                "subject_kind": "rna",
                "subject_id": SYNTH_GENE_B,
                "subject_label": "SYNTH_GENE_B",
                "object_id": SYNTH_DISEASE,
                "predicate": "associated_with",
                "direction": "not_stated",
                "comparison": {"type": "continuous"},
            }
        ],
    )
    assert validate_entry(entry_single, reg=reg) == []

    inc_map = tmp_path / "work" / MAP_SQLITE_FILENAME
    inc_fts = tmp_path / "work" / FTS_DB_FILENAME
    inc_db = IncrementalServeDB(inc_map, inc_fts, repo_root=REPO_ROOT)
    inc_db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit="b200001",
        built_at=BUILT_AT,
        views_dir=views,
    )

    bundle_dir = tmp_path / "bundle"
    snap = inc_db.snapshot_for_release(bundle_dir / "map")
    build_thin_shell_site(REPO_ROOT, Path(snap["map_db_path"]), bundle_dir / "site")

    app = create_app(bundle_dir)
    client = TestClient(app)

    # Strict view remains unchanged and never returns bundle items.
    strict_resp = client.get("/api/search?q=&kind=all&view=strict")
    assert strict_resp.status_code == 200
    strict_body = strict_resp.json()
    assert "bundle" not in {r["item_type"] for r in strict_body["results"]}
    assert SENTINEL_QUOTE not in strict_resp.text

    assert client.get("/api/search?q=&kind=bundle&view=strict").json()["total"] == 0
    assert client.get("/api/search?view=bogus").status_code == 400

    # Bundle view ranks multi-paper L2 bundle above single-paper bundle.
    b_resp = client.get("/api/search?view=bundle&kind=all")
    assert b_resp.status_code == 200
    b_body = b_resp.json()
    assert b_body["view"] == "bundle"
    assert b_body["nodes"] == []
    assert len(b_body["links"]) >= 2
    assert SENTINEL_QUOTE not in b_resp.text
    assert_no_quote_fields(b_body)

    top = b_body["links"][0]
    assert top["n_papers"] == 12
    assert top["bundle"]["layer"] == "L2"
    assert top["bundle"]["strict_link_count"] == 12
    assert len(top["bundle"]["sample_members"]) == 10
    for req_key in ("id", "src", "tgt", "src_mod", "tgt_mod", "pf", "pfl", "dir", "st", "n_papers", "n_claims", "da", "dirs", "bundle"):
        assert req_key in top
    for req_bkey in ("bundle_id", "layer", "status", "strict_link_count", "has_strict_edge", "context_diff", "sample_members"):
        assert req_bkey in top["bundle"]

    # Kind filters in bundle view.
    for k in ("link", "bundle"):
        assert client.get(f"/api/search?view=bundle&kind={k}").json()["total"] == b_body["total"]
    for k in ("edge", "bundle_multi"):
        res_k = client.get(f"/api/search?view=bundle&kind={k}").json()
        assert res_k["total"] >= 1
        assert all(item["n_papers"] >= 2 or item["bundle"]["has_strict_edge"] for item in res_k["links"])
    claim_k = client.get("/api/search?view=bundle&kind=claim").json()
    assert claim_k["total"] >= 1
    assert all(item["n_papers"] == 1 and not item["bundle"]["has_strict_edge"] for item in claim_k["links"])
    undir_k = client.get("/api/search?view=bundle&kind=undirected").json()
    assert undir_k["total"] >= 1
    assert all(item["dir"] is False for item in undir_k["links"])

    # /api/bundle/{bundle_id} returns ALL 12 strict member links (no 10-member cap!).
    bid = top["bundle"]["bundle_id"]
    bm_resp = client.get(f"/api/bundle/{bid}")
    assert bm_resp.status_code == 200
    assert bm_resp.headers.get("cache-control") == "no-store"
    assert SENTINEL_QUOTE not in bm_resp.text
    bm = bm_resp.json()
    assert_no_quote_fields(bm)
    assert bm["api_version"] == "1"
    assert bm["bundle_id"] == bid
    assert bm["layer"] == "L2"
    assert bm["total"] == 12
    assert bm["has_more"] is False
    assert len(bm["members"]) == 12
    mods_seen = {m["src_modality"] for m in bm["members"]}
    assert mods_seen == {"rna", "protein"}
    for m in bm["members"]:
        for key in (
            "link_key",
            "source_id",
            "target_id",
            "src_modality",
            "tgt_modality",
            "form",
            "context",
            "context_summary",
            "comparison",
            "independence_rule",
            "supporting_papers",
            "datasets",
            "papers_detail",
        ):
            assert key in m

    # Error paths: 400 on invalid ID, 404 on unknown ID.
    assert client.get("/api/bundle/L2:000000000000000000000000").status_code == 404
    assert client.get("/api/bundle/bad%20id").status_code == 400
    assert client.get("/api/bundle/L2:bad!id").status_code == 400
    with pytest.raises(InvalidQueryError):
        query_bundle_members(Path(snap["map_db_path"]), bundle_id="x" * 257)


def test_query_bundle_members_multi_page_no_cap(tmp_path: Path) -> None:
    """Verify pagination across > PAGE_SIZE (50) strict members returns every member once."""
    db_path = tmp_path / MAP_SQLITE_FILENAME
    conn = sqlite3.connect(db_path)
    try:
        from a4b.map_sqlite import _create_schema

        _create_schema(conn)
        conn.execute(
            "INSERT INTO meta VALUES ('0.3','2026-12-31T00:00:00Z','abc1234',55,55,2,55,0,55,0,0,'CC-BY-4.0')"
        )
        conn.executemany(
            "INSERT INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("gene:ENSG00000000001", "ENSG00000000001", "G1", "gene", "gene", "ENSEMBL", "NCBITaxon:9606", 1, 55, 55, "ensembl", "gene"),
                ("disease:MONDO:0000001", "MONDO:0000001", "D1", "disease", "disease", "MONDO", None, 1, 55, 55, "mondo", "disease"),
            ],
        )
        conn.execute(
            "INSERT INTO node_clusters VALUES ('L2:gene:ENSG00000000001','L2','G1','ENSG00000000001',1,55)"
        )
        conn.execute(
            "INSERT INTO node_clusters VALUES ('L2:disease:MONDO:0000001','L2','D1','MONDO:0000001',1,55)"
        )
        conn.execute(
            "INSERT INTO node_cluster_members VALUES ('L2:gene:ENSG00000000001','gene:ENSG00000000001','gene')"
        )
        conn.execute(
            "INSERT INTO node_cluster_members VALUES ('L2:disease:MONDO:0000001','disease:MONDO:0000001','disease')"
        )
        bid = "L2:" + "a" * 24
        conn.execute(
            "INSERT INTO link_bundles VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (bid, "L2", "L2:gene:ENSG00000000001", "L2:disease:MONDO:0000001", "differs_between", 1, 55, 55, 55, "consistent_across_contexts", 0, json.dumps({"directions": ["increase"], "directions_agree": True})),
        )
        for i in range(1, 56):
            pid = f"PMC9000{i:03d}"
            lk = json.dumps(["differs_between", [{"node": "gene:ENSG00000000001"}, {"node": "disease:MONDO:0000001"}], json.dumps({"idx": i}), None, []])
            conn.execute(
                "INSERT INTO papers(paper_id,title,year,retracted,claim_count) VALUES (?,?,?,?,?)",
                (pid, f"Paper {i}", 2025, 0, 1),
            )
            conn.execute(
                "INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (i, lk, "gene:ENSG00000000001", "disease:MONDO:0000001", 1, "differs_between", "differs between groups", "claim", "increase", 1, '["increase"]', "different_paper_ids", 1, 1, json.dumps([pid]), json.dumps({"idx": i})),
            )
            conn.execute(
                "INSERT INTO link_bundle_members VALUES (?,?)",
                (bid, lk),
            )
            conn.execute(
                "INSERT INTO claims(claim_id,paper_id,claim_kind,claim_type,subject_id,predicate,predicate_label,predicate_family,direction,direction_label,object_id,significance_label,link_key,context_json,dataset_ids_json,evidence_summary,verification_status,verification_status_label) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f"{pid}.c1", pid, "biological", "qualitative_result", "gene:ENSG00000000001", "differs_between", "differs between groups", "differs_between", "increase", "increase", "disease:MONDO:0000001", "significant", lk, json.dumps({"idx": i}), json.dumps([f"GSE{i}"]), None, "unverified", "Unverified"),
            )
        conn.commit()
    finally:
        conn.close()

    p1 = query_bundle_members(db_path, bundle_id=bid, page=1)
    p2 = query_bundle_members(db_path, bundle_id=bid, page=2)
    assert p1["total"] == 55
    assert p1["page_size"] == PAGE_SIZE == 50
    assert len(p1["members"]) == 50
    assert p1["has_more"] is True
    assert len(p2["members"]) == 5
    assert p2["has_more"] is False
    keys_1 = {m["link_key"] for m in p1["members"]}
    keys_2 = {m["link_key"] for m in p2["members"]}
    assert keys_1.isdisjoint(keys_2)
    assert len(keys_1 | keys_2) == 55


def test_incremental_bundle_query_plans_use_selective_indexes() -> None:
    """Verify CROSS JOIN and UNION queries avoid full-layer scans on link_bundles."""
    conn = sqlite3.connect(":memory:")
    try:
        from a4b.map_sqlite import _create_schema

        _create_schema(conn)
        join_plan = [
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT DISTINCT bm.bundle_id FROM link_bundle_members bm "
                "CROSS JOIN link_bundles b ON b.bundle_id = bm.bundle_id "
                "WHERE bm.link_key IN (?, ?) AND b.layer = ?",
                ("k1", "k2", "L2"),
            ).fetchall()
        ]
        assert any("idx_link_bundle_members_key" in p for p in join_plan), join_plan
        assert not any("idx_link_bundles_layer_tgt (layer=?)" in p for p in join_plan), join_plan

        union_plan = [
            str(r[3])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT bundle_id FROM link_bundles WHERE layer = 'L2' AND source_cluster_id IN (?, ?) "
                "UNION "
                "SELECT bundle_id FROM link_bundles WHERE layer = 'L2' AND target_cluster_id IN (?, ?)",
                ("c1", "c2", "c1", "c2"),
            ).fetchall()
        ]
        assert any("idx_link_bundles_layer_src" in p and "source_cluster_id=?" in p for p in union_plan), union_plan
        assert any("idx_link_bundles_layer_tgt" in p and "target_cluster_id=?" in p for p in union_plan), union_plan
    finally:
        conn.close()


def test_fts_and_bundle_search_query_plans_avoid_full_scans() -> None:
    """Guard against full-layer / covering-index scans in FTS and bundled node-links queries."""
    from a4b.map_sqlite import _create_schema

    # 1. FTS search + count queries must drive from search_fts MATCH ?, not idx_sdocs_type_rank.
    fts_conn = sqlite3.connect(":memory:")
    try:
        fts_conn.executescript(
            """
            CREATE TABLE search_docs (
                doc_id INTEGER PRIMARY KEY,
                item_type TEXT NOT NULL,
                subtype TEXT NOT NULL,
                directed INTEGER,
                node_kind TEXT NOT NULL,
                status TEXT NOT NULL,
                rank_score INTEGER NOT NULL,
                payload_json TEXT NOT NULL
            );
            CREATE INDEX idx_sdocs_type_rank ON search_docs(item_type, rank_score DESC, doc_id ASC);
            CREATE VIRTUAL TABLE search_fts USING fts5(
                title_text,
                meta_text,
                content='',
                contentless_delete=1,
                tokenize='unicode61'
            );
            """
        )
        rows_plan = [
            str(r[3])
            for r in fts_conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT d.item_type, d.payload_json "
                "FROM search_fts f CROSS JOIN search_docs d ON d.doc_id = f.rowid "
                "WHERE search_fts MATCH ? AND d.item_type = ? "
                "ORDER BY bm25(search_fts, 4.0, 1.0), d.rank_score DESC, d.doc_id ASC "
                "LIMIT 50 OFFSET 0",
                ("BRCA1", "bundle"),
            ).fetchall()
        ]
        cnt_plan = [
            str(r[3])
            for r in fts_conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT COUNT(*) FROM ("
                "SELECT 1 FROM search_fts f CROSS JOIN search_docs d ON d.doc_id = f.rowid "
                "WHERE search_fts MATCH ? AND d.item_type = ? LIMIT 1001"
                ")",
                ("BRCA1", "bundle"),
            ).fetchall()
        ]
        for plan in (rows_plan, cnt_plan):
            fts_idx = next((i for i, p in enumerate(plan) if "VIRTUAL TABLE" in p), -1)
            docs_idx = next((i for i, p in enumerate(plan) if "INTEGER PRIMARY KEY" in p), -1)
            assert 0 <= fts_idx < docs_idx, plan
            assert not any("idx_sdocs_type_rank" in p for p in plan), plan
    finally:
        fts_conn.close()

    # 2. Bundle / concept-group queries must probe node_id, cluster_id/registry_id, and UNION endpoints.
    map_conn = sqlite3.connect(":memory:")
    try:
        _create_schema(map_conn)
        ncm_plan = [
            str(r[3])
            for r in map_conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT DISTINCT m.cluster_id FROM node_cluster_members m "
                "CROSS JOIN node_clusters c ON c.cluster_id = m.cluster_id "
                "WHERE c.layer = ? AND m.node_id IN (?, ?)",
                ("L2", "n1", "n2"),
            ).fetchall()
        ]
        assert any("idx_node_cluster_members_node" in p and "node_id=?" in p for p in ncm_plan), ncm_plan
        assert not any("idx_node_clusters_layer (layer=?)" in p for p in ncm_plan), ncm_plan

        nc_union_plan = [
            str(r[3])
            for r in map_conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT cluster_id FROM node_clusters WHERE cluster_id = ? AND layer = ? "
                "UNION "
                "SELECT cluster_id FROM node_clusters WHERE layer = ? AND registry_id = ?",
                ("L2:x", "L2", "L2", "x"),
            ).fetchall()
        ]
        assert any("cluster_id=?" in p for p in nc_union_plan), nc_union_plan
        assert any("idx_node_clusters_layer" in p and "registry_id=?" in p for p in nc_union_plan), nc_union_plan
        assert not any("idx_node_clusters_layer (layer=?)" in p for p in nc_union_plan), nc_union_plan

        lb_union_sql = (
            "SELECT bundle_id FROM link_bundles WHERE layer = ? AND source_cluster_id IN (?, ?) "
            "UNION "
            "SELECT bundle_id FROM link_bundles WHERE layer = ? AND target_cluster_id IN (?, ?)"
        )
        lb_plan = [
            str(r[3])
            for r in map_conn.execute(
                "EXPLAIN QUERY PLAN "
                f"SELECT * FROM link_bundles WHERE bundle_id IN ({lb_union_sql}) "
                "ORDER BY paper_count DESC, claim_count DESC, bundle_id ASC LIMIT 50 OFFSET 0",
                ("L2", "c1", "c2", "L2", "c1", "c2"),
            ).fetchall()
        ]
        assert any("idx_link_bundles_layer_src" in p and "source_cluster_id=?" in p for p in lb_plan), lb_plan
        assert any("idx_link_bundles_layer_tgt" in p and "target_cluster_id=?" in p for p in lb_plan), lb_plan
        assert not any("idx_link_bundles_layer_tgt (layer=?)" in p for p in lb_plan), lb_plan
        assert not any("idx_link_bundles_layer_src (layer=?)" in p for p in lb_plan), lb_plan
    finally:
        map_conn.close()
