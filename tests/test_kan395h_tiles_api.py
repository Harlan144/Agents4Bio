"""Tests for read-only dynamic `/api/v1/tiles/*` endpoints (KAN-395H)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import sys

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.feeds import CACHE_CONTROL_PUBLIC  # noqa: E402
from a4b.map_sqlite import MAP_SQLITE_SCHEMA_VERSION, _create_schema  # noqa: E402
from a4b.server import create_app  # noqa: E402
from a4b.server.fts import QueryTimeoutError  # noqa: E402
from a4b.server import tiles_api  # noqa: E402
from a4b.tiled_map_layout import (  # noqa: E402
    LayoutEdge,
    LayoutNode,
    TiledMapLayoutStore,
    _canonical_json_bytes,
    _morton_encode,
)

SENTINEL_QUOTE = "SENSITIVE_QUOTE_TEXT_MUST_NOT_LEAK"


def _make_bundle(bundle_dir: Path) -> Path:
    site_dir = bundle_dir / "site"
    map_dir = bundle_dir / "map"
    site_dir.mkdir(parents=True, exist_ok=True)
    map_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "index.html").write_text("<!doctype html><title>ok</title>\n", encoding="utf-8")

    db_path = map_dir / "a4b_map.sqlite"
    conn = sqlite3.connect(db_path)
    try:
        _create_schema(conn)
        conn.execute(
            "INSERT INTO meta VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                MAP_SQLITE_SCHEMA_VERSION,
                "2026-12-23T00:00:00Z",
                "abc1234",
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                "CC BY 4.0",
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return bundle_dir


def _build_layout_db(
    target_db: Path,
    tile_dir: Path,
    *,
    max_zoom: int = 3,
    overview_node_cap: int = 16,
    overview_edge_cap: int = 32,
    leaf_node_cap: int = 64,
    leaf_edge_cap: int = 128,
) -> tuple[TiledMapLayoutStore, dict[tuple[int, int, int], dict]]:
    work_db = target_db.parent / f".{target_db.name}.build"
    store = TiledMapLayoutStore(
        work_db,
        tile_dir,
        max_zoom=max_zoom,
        overview_node_cap=overview_node_cap,
        overview_edge_cap=overview_edge_cap,
        leaf_node_cap=leaf_node_cap,
        leaf_edge_cap=leaf_edge_cap,
    )
    nodes = [
        LayoutNode("gene:TP53", "gene", label="TP53", meta={"symbol": "TP53"}),
        LayoutNode("disease:MONDO:0005148", "disease", label="Type 2 diabetes"),
        LayoutNode("paper:PMC100", "paper", label="Example paper", meta={"year": 2025}),
    ]
    edges = [
        LayoutEdge("e:1", "paper:PMC100", "gene:TP53", kind="mentions", weight=1.5),
        LayoutEdge("e:2", "gene:TP53", "disease:MONDO:0005148", kind="associated", weight=2.0, meta={"n": 1}),
    ]
    store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)

    # Read materialized tiles and snapshot WAL DB into target_db for immutable=1 reads.
    tiles: dict[tuple[int, int, int], dict] = {}
    for z in range(max_zoom + 1):
        span = 1 << z
        for x in range(span):
            for y in range(span):
                t = store.read_tile(z, x, y)
                if t is not None:
                    tiles[(z, x, y)] = t

    src = sqlite3.connect(work_db)
    dst = sqlite3.connect(target_db)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()

    return store, tiles


def test_round_trip_meta_tiles_etag_and_head(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path / "bundle")
    layout_db = tmp_path / "layout" / "map_layout.sqlite"
    layout_db.parent.mkdir(parents=True, exist_ok=True)
    store, expected_tiles = _build_layout_db(layout_db, tmp_path / "layout" / "tiles", max_zoom=3)
    try:
        expected_stats = store.stats()
        expected_max_zoom = store.max_zoom
        expected_leaf = next(k for k in expected_tiles if k[0] == expected_max_zoom)
    finally:
        store.close()

    app = create_app(bundle, tiles_db_path=layout_db)
    client = TestClient(app)

    # GET /api/v1/tiles/meta
    r_meta = client.get("/api/v1/tiles/meta")
    assert r_meta.status_code == 200
    assert r_meta.headers["cache-control"] == CACHE_CONTROL_PUBLIC
    assert r_meta.headers["x-content-type-options"] == "nosniff"
    meta_etag = r_meta.headers["etag"]
    assert meta_etag.startswith('"a4b-tiles-meta-') and meta_etag.endswith('"')
    meta_doc = r_meta.json()
    assert meta_doc == {
        "schema_version": expected_stats["schema_version"],
        "max_zoom": expected_stats["max_zoom"],
        "last_batch_id": expected_stats["last_batch_id"],
        "caps": {
            "overview_node_cap": 16,
            "overview_edge_cap": 32,
            "leaf_node_cap": 64,
            "leaf_edge_cap": 128,
        },
        "counts": {
            "nodes": expected_stats["total_nodes"],
            "edges": expected_stats["total_edges"],
            "tiles": expected_stats["total_tiles"],
        },
    }

    # HEAD /api/v1/tiles/meta
    h_meta = client.head("/api/v1/tiles/meta")
    assert h_meta.status_code == 200
    assert h_meta.content == b""
    assert h_meta.headers["etag"] == meta_etag
    assert int(h_meta.headers["content-length"]) == len(r_meta.content)

    # 304 on meta
    r_meta_304 = client.get("/api/v1/tiles/meta", headers={"If-None-Match": meta_etag})
    assert r_meta_304.status_code == 304
    assert r_meta_304.content == b""
    assert r_meta_304.headers["etag"] == meta_etag

    # Round-trip parity on root (z=0) and a leaf tile (z=max_zoom)
    for z, x, y in ((0, 0, 0), expected_leaf):
        r_tile = client.get(f"/api/v1/tiles/{z}/{x}/{y}")
        assert r_tile.status_code == 200
        assert r_tile.headers["cache-control"] == CACHE_CONTROL_PUBLIC
        assert r_tile.headers["x-content-type-options"] == "nosniff"
        assert r_tile.content == _canonical_json_bytes(expected_tiles[(z, x, y)])
        assert r_tile.json() == expected_tiles[(z, x, y)]
        expected_sha = hashlib.sha256(r_tile.content).hexdigest()
        tile_etag = r_tile.headers["etag"]
        assert tile_etag == f'"a4b-tile-{expected_sha}"'

        # HEAD tile
        h_tile = client.head(f"/api/v1/tiles/{z}/{x}/{y}")
        assert h_tile.status_code == 200
        assert h_tile.content == b""
        assert h_tile.headers["etag"] == tile_etag
        assert int(h_tile.headers["content-length"]) == len(r_tile.content)

        # 304 strong, weak, and wildcard
        for inm in (tile_etag, f"W/{tile_etag}", "*"):
            r_304 = client.get(f"/api/v1/tiles/{z}/{x}/{y}", headers={"If-None-Match": inm})
            assert r_304.status_code == 304
            assert r_304.content == b""
            assert r_304.headers["etag"] == tile_etag

        # 200 on non-matching If-None-Match
        r_miss = client.get(f"/api/v1/tiles/{z}/{x}/{y}", headers={"If-None-Match": '"different"'})
        assert r_miss.status_code == 200
        assert r_miss.content == r_tile.content

    # POST is rejected (read-only API)
    assert client.post("/api/v1/tiles/meta").status_code == 405


def test_null_content_sha256_falls_back_to_payload_sha(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path / "bundle")
    layout_db = tmp_path / "layout" / "map_layout.sqlite"
    layout_db.parent.mkdir(parents=True, exist_ok=True)
    store, expected_tiles = _build_layout_db(layout_db, tmp_path / "layout" / "tiles", max_zoom=2)
    store.close()

    conn = sqlite3.connect(layout_db)
    try:
        conn.execute(
            "UPDATE active_tiles SET content_sha256 = NULL WHERE z = 0 AND tile_key = ?",
            (_morton_encode(0, 0),),
        )
        conn.commit()
    finally:
        conn.close()

    client = TestClient(create_app(bundle, tiles_db_path=layout_db))
    r = client.get("/api/v1/tiles/0/0/0")
    assert r.status_code == 200
    expected_bytes = _canonical_json_bytes(expected_tiles[(0, 0, 0)])
    assert r.content == expected_bytes
    expected_etag = f'"a4b-tile-{hashlib.sha256(expected_bytes).hexdigest()}"'
    assert r.headers["etag"] == expected_etag

    r_304 = client.get("/api/v1/tiles/0/0/0", headers={"If-None-Match": expected_etag})
    assert r_304.status_code == 304


def test_invalid_params_and_missing_tile(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path / "bundle")
    layout_db = tmp_path / "layout" / "map_layout.sqlite"
    layout_db.parent.mkdir(parents=True, exist_ok=True)
    store, expected_tiles = _build_layout_db(layout_db, tmp_path / "layout" / "tiles", max_zoom=3)
    store.close()

    client = TestClient(create_app(bundle, tiles_db_path=layout_db))

    for bad_path in (
        "/api/v1/tiles/abc/0/0",
        "/api/v1/tiles/0/abc/0",
        "/api/v1/tiles/0/0/abc",
        "/api/v1/tiles/-1/0/0",
        "/api/v1/tiles/0/-1/0",
        "/api/v1/tiles/0/0/-1",
        "/api/v1/tiles/1.5/0/0",
        "/api/v1/tiles/01/0/0",
        "/api/v1/tiles/4/0/0",  # z > max_zoom (3)
        "/api/v1/tiles/0/1/0",  # x >= 2**0
        "/api/v1/tiles/0/0/1",  # y >= 2**0
        "/api/v1/tiles/2/4/0",  # x >= 2**2
        "/api/v1/tiles/2/0/4",  # y >= 2**2
    ):
        resp = client.get(bad_path)
        assert resp.status_code == 400, f"expected 400 for {bad_path}, got {resp.status_code}"

    # Find an in-range leaf tile with no nodes -> 404
    empty_coord = None
    for x in range(1 << 3):
        for y in range(1 << 3):
            if (3, x, y) not in expected_tiles:
                empty_coord = (3, x, y)
                break
        if empty_coord is not None:
            break
    assert empty_coord is not None
    r_empty = client.get(f"/api/v1/tiles/{empty_coord[0]}/{empty_coord[1]}/{empty_coord[2]}")
    assert r_empty.status_code == 404
    assert r_empty.json() == {"error": "tile not found"}


def test_missing_corrupt_symlink_and_wrong_schema_db(tmp_path: Path) -> None:
    bundle = _make_bundle(tmp_path / "bundle")

    # Missing DB -> 404
    missing_db = tmp_path / "does_not_exist.sqlite"
    c_missing = TestClient(create_app(bundle, tiles_db_path=missing_db))
    assert c_missing.get("/api/v1/tiles/meta").status_code == 404
    assert c_missing.get("/api/v1/tiles/0/0/0").status_code == 404

    # Corrupted DB (non-SQLite bytes) -> 503
    corrupt_db = tmp_path / "corrupt.sqlite"
    corrupt_db.write_bytes(b"not a sqlite database at all")
    c_corrupt = TestClient(create_app(bundle, tiles_db_path=corrupt_db))
    assert c_corrupt.get("/api/v1/tiles/meta").status_code == 503
    assert c_corrupt.get("/api/v1/tiles/0/0/0").status_code == 503

    # Valid SQLite missing required tables -> 503
    wrong_db = tmp_path / "wrong.sqlite"
    conn = sqlite3.connect(wrong_db)
    conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    c_wrong = TestClient(create_app(bundle, tiles_db_path=wrong_db))
    assert c_wrong.get("/api/v1/tiles/meta").status_code == 503
    assert c_wrong.get("/api/v1/tiles/0/0/0").status_code == 503

    # Wrong schema_version -> 503
    bad_ver_db = tmp_path / "bad_ver.sqlite"
    store, _ = _build_layout_db(bad_ver_db, tmp_path / "bv_tiles", max_zoom=2)
    store.close()
    conn = sqlite3.connect(bad_ver_db)
    conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    c_bv = TestClient(create_app(bundle, tiles_db_path=bad_ver_db))
    assert c_bv.get("/api/v1/tiles/meta").status_code == 503
    assert c_bv.get("/api/v1/tiles/0/0/0").status_code == 503

    # Symlink DB -> 503
    sym_db = tmp_path / "sym.sqlite"
    sym_db.symlink_to(bad_ver_db)
    c_sym = TestClient(create_app(bundle, tiles_db_path=sym_db))
    assert c_sym.get("/api/v1/tiles/meta").status_code == 503
    assert c_sym.get("/api/v1/tiles/0/0/0").status_code == 503


def test_quote_field_guard_and_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle = _make_bundle(tmp_path / "bundle")
    layout_db = tmp_path / "layout" / "map_layout.sqlite"
    layout_db.parent.mkdir(parents=True, exist_ok=True)
    store, _ = _build_layout_db(layout_db, tmp_path / "layout" / "tiles", max_zoom=2)
    store.close()

    # Inject a forbidden quote field in node meta_json and clear content_sha256
    # so payload is rebuilt and inspected.
    conn = sqlite3.connect(layout_db)
    try:
        conn.execute(
            "UPDATE nodes SET meta_json = ? WHERE node_id = 'gene:TP53'",
            (json.dumps({"quote": SENTINEL_QUOTE}),),
        )
        conn.execute("UPDATE active_tiles SET content_sha256 = NULL")
        conn.commit()
    finally:
        conn.close()

    client = TestClient(create_app(bundle, tiles_db_path=layout_db))
    r_leak = client.get("/api/v1/tiles/0/0/0")
    assert r_leak.status_code == 500
    assert SENTINEL_QUOTE not in r_leak.text

    def _raise_timeout(*_args: object, **_kwargs: object) -> None:
        raise QueryTimeoutError("query exceeded 250 ms time limit")

    monkeypatch.setattr(tiles_api, "run_with_progress_timeout", _raise_timeout)
    r_to_meta = client.get("/api/v1/tiles/meta")
    assert r_to_meta.status_code == 503
    assert r_to_meta.json() == {"error": "query timed out"}
    r_to_tile = client.get("/api/v1/tiles/0/0/0")
    assert r_to_tile.status_code == 503
    assert r_to_tile.json() == {"error": "query timed out"}


def test_unconfigured_env_sibling_and_disable_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("A4B_TILES_DB", raising=False)
    bundle = _make_bundle(tmp_path / "bundle")

    # Unconfigured server: existing routes work, tiles routes return 404.
    c_off = TestClient(create_app(bundle))
    assert c_off.get("/health").status_code == 200
    assert c_off.get("/").status_code == 200
    assert c_off.get("/api/v1/tiles/meta").status_code == 404

    # Env var A4B_TILES_DB wiring.
    layout_db = tmp_path / "env_layout" / "map_layout.sqlite"
    layout_db.parent.mkdir(parents=True, exist_ok=True)
    store, _ = _build_layout_db(layout_db, tmp_path / "env_layout" / "tiles", max_zoom=2)
    store.close()
    monkeypatch.setenv("A4B_TILES_DB", str(layout_db))
    c_env = TestClient(create_app(bundle))
    assert c_env.get("/api/v1/tiles/meta").status_code == 200
    assert c_env.get("/api/v1/tiles/0/0/0").status_code == 200
    assert c_env.get("/api/v1/tiles/unknown").status_code == 404

    # enable_api=False disables tiles even with kwarg/env.
    c_disabled = TestClient(create_app(bundle, tiles_db_path=layout_db, enable_api=False))
    assert c_disabled.get("/health").status_code == 200
    assert c_disabled.get("/api/v1/tiles/meta").status_code == 404

    # Sibling <bundle>/map/map_layout.sqlite auto-discovery.
    monkeypatch.delenv("A4B_TILES_DB", raising=False)
    sibling_db = bundle / "map" / "map_layout.sqlite"
    store2, _ = _build_layout_db(sibling_db, tmp_path / "sib_tiles", max_zoom=2)
    store2.close()
    c_sib = TestClient(create_app(bundle))
    assert c_sib.get("/api/v1/tiles/meta").status_code == 200
    assert c_sib.get("/api/v1/tiles/0/0/0").status_code == 200

    # Release-root <bundle>/map_layout.sqlite fallback when <bundle>/map/map_layout.sqlite is absent.
    sibling_db.unlink()
    root_db = bundle / "map_layout.sqlite"
    store3, _ = _build_layout_db(root_db, tmp_path / "root_tiles", max_zoom=2)
    store3.close()
    c_root = TestClient(create_app(bundle))
    assert c_root.get("/api/v1/tiles/meta").status_code == 200
    assert c_root.get("/api/v1/tiles/0/0/0").status_code == 200
