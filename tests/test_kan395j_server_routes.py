"""Integration tests for KAN-395J Lane 3: dynamic paper/contributor HTML routes."""

from __future__ import annotations

from pathlib import Path
import socket
import sqlite3
import sys
from typing import Any
from urllib.parse import quote as url_quote

from fastapi.testclient import TestClient
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.incremental_serve_db import IncrementalServeDB  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_FILENAME  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.fts import FTS_DB_FILENAME  # noqa: E402
from a4b.server.shell_pages import build_thin_shell_site  # noqa: E402
from a4b.tiled_map_layout import (  # noqa: E402
    LayoutEdge,
    LayoutNode,
    TiledMapLayoutStore,
)
from ot_synth_fixture import (  # noqa: E402
    SYNTH_DISEASE,
    SYNTH_GENE_A,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
HUMAN = "NCBITaxon:9606"
BUILD_COMMIT = "abc1234"
BUILT_AT = "2026-12-29T00:00:00Z"
TEST_PMCID = "PMC0000901"
TEST_HANDLE = "synth-contrib"
SENTINEL_QUOTE = "SYNTH_PRIVATE_QUOTE_MUST_NEVER_APPEAR_987654"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.delenv("A4B_TILES_DB", raising=False)


def _write_synthetic_entry(papers_root: Path, paper_id: str, handle: str) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.3", "paper_id": paper_id}
    paper_doc: dict[str, Any] = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmid": "99990001",
        "pmcid": paper_id,
        "doi": f"10.1234/synth.{paper_id.lower()}",
        "title": f"Synthetic study for {paper_id}",
        "year": 2026,
        "journal": "Journal of Synthetic Tests",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": handle,
            "agent": "synth-tool",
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
    exp = {
        "experiment_id": "exp1",
        "locator": "Figure 1",
        "assay": "UNRESOLVED:SYNTH_ASSAY",
        "design": "cross_sectional",
        "context_id": "ctx1",
        "reported_n": "not_reported",
        "reported_unit": "not_reported",
        "data_availability": {"kind": "not_deposited", "accession_or_file": None},
    }
    claims = [
        {
            "claim_id": "c01",
            "subject": {"kind": "rna", "label": "SYNTH_GENE_A", "id": SYNTH_GENE_A},
            "predicate": "differs_between",
            "object": {
                "kind": "disease",
                "label": "synthetic fixture condition A",
                "id": SYNTH_DISEASE,
            },
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "SYNTH_CONTROL"}},
            "context_id": "ctx1",
            "significance": "significant",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results", "quote": SENTINEL_QUOTE},
        }
    ]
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


def _build_layout_sqlite(target_db: Path, tile_dir: Path) -> None:
    target_db.parent.mkdir(parents=True, exist_ok=True)
    work_db = target_db.parent / f".{target_db.name}.build"
    store = TiledMapLayoutStore(work_db, tile_dir, max_zoom=2)
    try:
        store.apply_layout_batch(
            upsert_nodes=[
                LayoutNode(f"rna:{SYNTH_GENE_A}", "rna", label="SYNTH_GENE_A"),
                LayoutNode(f"disease:{SYNTH_DISEASE}", "disease", label="synthetic fixture condition A"),
            ],
            upsert_edges=[
                LayoutEdge(
                    "e:1",
                    f"rna:{SYNTH_GENE_A}",
                    f"disease:{SYNTH_DISEASE}",
                    kind="differs_between",
                    weight=1.0,
                )
            ],
        )
    finally:
        store.close()

    src = sqlite3.connect(work_db)
    dst = sqlite3.connect(target_db)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()
    work_db.unlink(missing_ok=True)


@pytest.fixture(scope="module")
def thin_bundle(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("kan395j_lane3_bundle")
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))

    tables_dir = root / "ot_tables"
    views_dir = root / "ot_views"
    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])

    papers_root = root / "papers"
    _write_synthetic_entry(papers_root, TEST_PMCID, TEST_HANDLE)

    work_map = root / "work" / MAP_SQLITE_FILENAME
    work_fts = root / "work" / FTS_DB_FILENAME
    inc_db = IncrementalServeDB(work_map, work_fts, repo_root=REPO_ROOT)
    inc_db.bootstrap_streaming(
        papers_root,
        registry=reg,
        build_commit=BUILD_COMMIT,
        built_at=BUILT_AT,
        views_dir=views_dir,
    )

    bundle_dir = root / "bundle"
    snap = inc_db.snapshot_for_release(bundle_dir / "map")
    build_thin_shell_site(
        REPO_ROOT,
        Path(snap["map_db_path"]),
        bundle_dir / "site",
    )
    _build_layout_sqlite(bundle_dir / "map" / "map_layout.sqlite", root / "tiles_work")
    return bundle_dir


def test_all_live_routes_return_200(thin_bundle: Path) -> None:
    app = create_app(thin_bundle)
    client = TestClient(app)

    node_id_enc = url_quote(f"rna:{SYNTH_GENE_A}", safe="")
    ok_routes = [
        "/health",
        "/api/health",
        "/api/search?q=SYNTH_GENE_A",
        "/api/papers",
        f"/api/paper/{TEST_PMCID}",
        f"/api/contributor/{TEST_HANDLE}",
        "/api/v1/diseases",
        f"/api/v1/nodes/{node_id_enc}",
        "/api/v1/tiles/meta",
        "/feeds/all.xml",
        f"/papers/{TEST_PMCID}/",
        f"/papers/{TEST_PMCID}/index.html",
        f"/contributors/{TEST_HANDLE}/",
        f"/contributors/{TEST_HANDLE}/index.html",
        "/join.txt",
        "/",
        "/papers/",
        "/paper/",
        "/map/",
    ]
    for path in ok_routes:
        resp = client.get(path)
        assert resp.status_code == 200, f"expected 200 for {path}, got {resp.status_code}: {resp.text[:200]}"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert SENTINEL_QUOTE not in resp.text

    for dynamic_path, expected_marker in (
        (f"/papers/{TEST_PMCID}/", TEST_PMCID),
        (f"/papers/{TEST_PMCID}/index.html", f"Synthetic study for {TEST_PMCID}"),
        (f"/contributors/{TEST_HANDLE}/", TEST_HANDLE),
        (f"/contributors/{TEST_HANDLE}/index.html", TEST_PMCID),
    ):
        resp = client.get(dynamic_path)
        assert resp.headers.get("cache-control") == "public, max-age=60"
        assert "text/html" in resp.headers.get("content-type", "")
        assert expected_marker in resp.text

        head = client.head(dynamic_path)
        assert head.status_code == 200
        assert head.content == b""
        assert head.headers.get("cache-control") == "public, max-age=60"
        assert head.headers.get("x-content-type-options") == "nosniff"
        assert int(head.headers["content-length"]) == len(resp.content)

    # Trailing-slash canonicalization redirects cleanly when no static dir exists.
    for no_slash, with_slash in (
        (f"/papers/{TEST_PMCID}", f"/papers/{TEST_PMCID}/"),
        (f"/contributors/{TEST_HANDLE}", f"/contributors/{TEST_HANDLE}/"),
    ):
        redir = client.get(no_slash, follow_redirects=False)
        assert redir.status_code in {307, 308}
        assert redir.headers["location"] == with_slash
        assert redir.headers.get("x-content-type-options") == "nosniff"


def test_unknown_paper_and_contributor_return_404_no_store(thin_bundle: Path) -> None:
    client = TestClient(create_app(thin_bundle))

    for missing in (
        "/papers/PMC9999999/",
        "/papers/PMC9999999/index.html",
        "/contributors/no-such-user-999/",
        "/contributors/no-such-user-999/index.html",
        "/papers/bad_id!/",
        "/contributors/bad_handle!/",
    ):
        resp = client.get(missing)
        assert resp.status_code == 404, f"expected 404 for {missing}, got {resp.status_code}"
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert "text/html" in resp.headers.get("content-type", "")

        head = client.head(missing)
        assert head.status_code == 404
        assert head.content == b""
        assert head.headers.get("cache-control") == "no-store"
        assert int(head.headers["content-length"]) == len(resp.content)


def test_static_file_precedence_and_symlink_rejection(thin_bundle: Path, tmp_path: Path) -> None:
    site_dir = thin_bundle / "site"
    static_paper = site_dir / "papers" / TEST_PMCID / "index.html"
    static_contrib = site_dir / "contributors" / TEST_HANDLE / "index.html"
    static_paper.parent.mkdir(parents=True, exist_ok=True)
    static_contrib.parent.mkdir(parents=True, exist_ok=True)
    paper_marker = "<html><body>STATIC_PAPER_PRECEDENCE_OK</body></html>\n"
    contrib_marker = "<html><body>STATIC_CONTRIB_PRECEDENCE_OK</body></html>\n"
    static_paper.write_text(paper_marker, encoding="utf-8")
    static_contrib.write_text(contrib_marker, encoding="utf-8")

    outside_file = tmp_path / "outside.html"
    outside_file.write_text("<html><body>OUTSIDE_SECRET</body></html>\n", encoding="utf-8")
    sym_paper = site_dir / "papers" / "PMC0000999" / "index.html"
    sym_paper.parent.mkdir(parents=True, exist_ok=True)
    sym_paper.symlink_to(outside_file)

    try:
        client = TestClient(create_app(thin_bundle))
        rp = client.get(f"/papers/{TEST_PMCID}/")
        assert rp.status_code == 200
        assert rp.text == paper_marker
        assert rp.headers.get("x-content-type-options") == "nosniff"

        rp_idx = client.get(f"/papers/{TEST_PMCID}/index.html")
        assert rp_idx.status_code == 200
        assert rp_idx.text == paper_marker

        rc = client.get(f"/contributors/{TEST_HANDLE}/")
        assert rc.status_code == 200
        assert rc.text == contrib_marker

        rsym = client.get("/papers/PMC0000999/")
        assert rsym.status_code == 403
        assert "OUTSIDE_SECRET" not in rsym.text
    finally:
        sym_paper.unlink(missing_ok=True)
        sym_paper.parent.rmdir()
        static_paper.unlink(missing_ok=True)
        static_paper.parent.rmdir()
        static_contrib.unlink(missing_ok=True)
        static_contrib.parent.rmdir()


def test_traversal_and_invalid_paths_rejected(thin_bundle: Path) -> None:
    client = TestClient(create_app(thin_bundle))

    for path in (
        "/papers/%2e%2e/map/a4b_map.sqlite",
        "/papers/..%2f..%2fetc/passwd",
        "/papers/PMC0000901%2f../",
        "/contributors/%2e%2e/map/a4b_map.sqlite",
        "/contributors/..%2fetc/passwd",
    ):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code in {400, 403}, f"expected 400/403 for {path}, got {resp.status_code}"
        assert resp.headers.get("x-content-type-options") == "nosniff"

    for bad in (
        "/papers/PMC0000901%5cindex.html",
        "/papers/PMC0000901%00/",
        "/papers//PMC0000901/",
    ):
        resp = client.get(bad, follow_redirects=False)
        assert resp.status_code == 400, f"expected 400 for {bad}, got {resp.status_code}"
        assert resp.headers.get("x-content-type-options") == "nosniff"

    assert client.post(f"/papers/{TEST_PMCID}/").status_code == 405
    assert client.post(f"/contributors/{TEST_HANDLE}/").status_code == 405
