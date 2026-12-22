"""Tests for the persistent tiled anchored incremental map layout store (KAN-395)."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from a4b import tiled_map_layout as T
from a4b.tiled_map_layout import (
    DEFAULT_LEAF_EDGE_CAP,
    DEFAULT_LEAF_NODE_CAP,
    DEFAULT_MAX_ZOOM,
    MAX_ALLOWED_ZOOM,
    SCHEMA_VERSION,
    LayoutEdge,
    LayoutNode,
    TiledMapLayoutStore,
)


def _open_store(tmp_path: Path, name: str = "layout", **kwargs: object) -> TiledMapLayoutStore:
    root = tmp_path / name
    return TiledMapLayoutStore(root / "map_layout.sqlite", root / "tiles", **kwargs)


def _collect_tile_bytes(tile_dir: Path) -> dict[str, bytes]:
    if not tile_dir.exists():
        return {}
    return {
        str(p.relative_to(tile_dir)): p.read_bytes()
        for p in sorted(tile_dir.rglob("*.json"))
    }


def _make_batch(batch_idx: int, papers: int = 4) -> tuple[list[LayoutNode], list[LayoutEdge]]:
    nodes: list[LayoutNode] = []
    edges: list[LayoutEdge] = []
    for i in range(papers):
        pid = f"paper:B{batch_idx}P{i}"
        gid = f"gene:B{batch_idx}G{i}"
        did = f"disease:B{batch_idx}D{i}"
        nodes.extend(
            [
                LayoutNode(pid, "paper", label=f"Paper {batch_idx}-{i}", meta={"batch": batch_idx}),
                LayoutNode(gid, "gene", label=f"GENE{batch_idx}_{i}"),
                LayoutNode(did, "disease", label=f"Disease {batch_idx}-{i}"),
            ]
        )
        edges.extend(
            [
                LayoutEdge(f"e:{pid}:{gid}", pid, gid, kind="mentions", weight=1.0),
                LayoutEdge(f"e:{gid}:{did}", gid, did, kind="associated", weight=2.5),
            ]
        )
        if batch_idx > 0:
            prev_gid = f"gene:B{batch_idx - 1}G{i}"
            edges.append(LayoutEdge(f"e:{gid}:{prev_gid}", gid, prev_gid, kind="co_mentioned", weight=0.5))
    return nodes, edges


def test_zero_drift_across_five_batches(tmp_path: Path) -> None:
    with _open_store(tmp_path, max_zoom=4) as store:
        seen_coords: dict[str, tuple[float, float]] = {}
        for batch_idx in range(5):
            nodes, edges = _make_batch(batch_idx, papers=4)
            # Also mutate metadata/label/kind on an already-placed node from batch 0.
            if batch_idx >= 1:
                nodes.append(
                    LayoutNode(
                        "gene:B0G0",
                        "protein",
                        label=f"Updated {batch_idx}",
                        meta={"rev": batch_idx},
                    )
                )
            store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
            snapshot = store.node_coords_snapshot()
            for nid, old_xy in seen_coords.items():
                assert snapshot[nid] == old_xy, f"node {nid} drifted in batch {batch_idx}"
            seen_coords.update(snapshot)

        assert store.stats()["total_nodes"] == 60
        assert store.stats()["last_batch_id"] == 5
        mutated = store.get_node("gene:B0G0")
        assert mutated is not None
        assert mutated["kind"] == "protein"
        assert mutated["label"] == "Updated 4"
        assert mutated["meta"] == {"rev": 4}
        assert (mutated["x"], mutated["y"]) == seen_coords["gene:B0G0"]


def test_deterministic_parity_coords_and_tile_bytes(tmp_path: Path) -> None:
    batches = [_make_batch(i, papers=3) for i in range(4)]

    with _open_store(tmp_path, name="run_a", max_zoom=4) as store_a, _open_store(
        tmp_path, name="run_b", max_zoom=4
    ) as store_b:
        for nodes, edges in batches:
            res_a = store_a.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
            res_b = store_b.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
            assert res_a.dirty_tile_coords == res_b.dirty_tile_coords
            assert res_a.total_tiles == res_b.total_tiles

        assert store_a.node_coords_snapshot() == store_b.node_coords_snapshot()
        tiles_a = _collect_tile_bytes(store_a.tile_dir)
        tiles_b = _collect_tile_bytes(store_b.tile_dir)
        assert tiles_a
        assert tiles_a == tiles_b


def test_dirty_tile_bound_fourteen_isolated_nodes(tmp_path: Path) -> None:
    max_zoom = DEFAULT_MAX_ZOOM
    isolated = [
        LayoutNode(f"gene:ISO{i}", "gene", label=f"ISO{i}")
        for i in range(14)
    ]
    with _open_store(tmp_path, max_zoom=max_zoom) as store:
        res = store.apply_layout_batch(upsert_nodes=isolated)
        bound = 14 * (max_zoom + 1)
        assert res.nodes_added == 14
        assert res.dirty_tiles <= bound
        assert res.tiles_written <= bound
        assert res.tiles_written == res.dirty_tiles
        assert res.total_tiles == res.tiles_written

        # Re-applying identical batch changes nothing and writes zero tiles.
        noop = store.apply_layout_batch(upsert_nodes=isolated)
        assert noop.nodes_added == 0
        assert noop.nodes_updated == 0
        assert noop.dirty_tiles == 0
        assert noop.tiles_written == 0


def test_exact_delete_cleanup_removes_empty_tiles(tmp_path: Path) -> None:
    with _open_store(tmp_path, max_zoom=3) as store:
        n1 = LayoutNode("gene:A", "gene", label="A")
        n2 = LayoutNode("disease:B", "disease", label="B")
        e1 = LayoutEdge("e:ab", "gene:A", "disease:B")
        res1 = store.apply_layout_batch(upsert_nodes=[n1, n2], upsert_edges=[e1])
        assert res1.total_nodes == 2
        assert res1.total_edges == 1
        tiles_before = _collect_tile_bytes(store.tile_dir)
        assert len(tiles_before) == res1.total_tiles

        # Delete n1: cascades edge e:ab, removes n1's exclusive tiles and tile_nodes rows.
        n1_xy = store.node_coords_snapshot()["gene:A"]
        n2_xy = store.node_coords_snapshot()["disease:B"]
        res2 = store.apply_layout_batch(delete_node_ids=["gene:A"])
        assert res2.nodes_deleted == 1
        assert res2.edges_deleted == 1
        assert res2.total_nodes == 1
        assert res2.total_edges == 0
        assert store.get_edge("e:ab") is None

        # Verify surviving neighbor's leaf tile dropped the cascaded edge immediately.
        n2_lx, n2_ly = TiledMapLayoutStore.tile_coords_for_point(n2_xy[0], n2_xy[1], 3, max_zoom=3)
        n2_leaf = store.read_tile(3, n2_lx, n2_ly)
        assert n2_leaf is not None
        assert [n["id"] for n in n2_leaf["nodes"]] == ["disease:B"]
        assert n2_leaf["edges"] == []

        # Verify SQLite tile_nodes index removed gene:A rows.
        conn = sqlite3.connect(str(store.db_path))
        try:
            remaining_tn = conn.execute(
                "SELECT COUNT(*) FROM tile_nodes WHERE node_id = 'gene:A'"
            ).fetchone()[0]
            assert remaining_tn == 0
        finally:
            conn.close()
        assert n1_xy != n2_xy

        # Verify n2's root tile has no n1 and no e:ab.
        root_tile = store.read_tile(0, 0, 0)
        assert root_tile is not None
        assert [n["id"] for n in root_tile["nodes"]] == ["disease:B"]
        assert root_tile["edges"] == []

        # Delete final node: zero tiles left on disk.
        res3 = store.apply_layout_batch(delete_node_ids=["disease:B"])
        assert res3.nodes_deleted == 1
        assert res3.total_nodes == 0
        assert res3.total_tiles == 0
        assert res3.tiles_deleted >= 1
        assert _collect_tile_bytes(store.tile_dir) == {}
        assert list(store.tile_dir.iterdir()) == []


def test_neighbor_centroid_anchoring(tmp_path: Path) -> None:
    with _open_store(tmp_path, max_zoom=4) as store:
        store.apply_layout_batch(
            upsert_nodes=[
                LayoutNode("gene:ANCHOR1", "gene"),
                LayoutNode("disease:ANCHOR2", "disease"),
            ]
        )
        a1 = store.get_node("gene:ANCHOR1")
        a2 = store.get_node("disease:ANCHOR2")
        assert a1 is not None and a2 is not None
        cx = (a1["x"] + a2["x"]) / 2.0
        cy = (a1["y"] + a2["y"]) / 2.0

        # Add a node linked to both anchors vs an unlinked twin of the same kind.
        store.apply_layout_batch(
            upsert_nodes=[
                LayoutNode("variant:LINKED", "variant"),
                LayoutNode("variant:ISOLATED", "variant"),
            ],
            upsert_edges=[
                LayoutEdge("e1", "variant:LINKED", "gene:ANCHOR1"),
                LayoutEdge("e2", "variant:LINKED", "disease:ANCHOR2"),
            ],
        )
        linked = store.get_node("variant:LINKED")
        isolated = store.get_node("variant:ISOLATED")
        assert linked is not None and isolated is not None
        d_linked = math.hypot(linked["x"] - cx, linked["y"] - cy)
        d_isolated = math.hypot(isolated["x"] - cx, isolated["y"] - cy)
        assert d_linked < d_isolated


def test_symlink_refusal(tmp_path: Path) -> None:
    real_db = tmp_path / "real.sqlite"
    real_db.write_bytes(b"")
    real_dir = tmp_path / "real_tiles"
    real_dir.mkdir()

    # 1. Symlinked db_path.
    sym_db = tmp_path / "sym.sqlite"
    sym_db.symlink_to(real_db)
    with pytest.raises(ValueError, match="symlink"):
        TiledMapLayoutStore(sym_db, tmp_path / "t1")

    # 2. Symlinked tile_dir.
    sym_tiles = tmp_path / "sym_tiles"
    sym_tiles.symlink_to(real_dir)
    with pytest.raises(ValueError, match="symlink"):
        TiledMapLayoutStore(tmp_path / "d2.sqlite", sym_tiles)

    # 3. Symlinked SQLite sidecars (-wal, -shm, -journal).
    for suffix in ("-wal", "-shm", "-journal"):
        db_file = tmp_path / f"sidecar_{suffix.lstrip('-')}.sqlite"
        target = tmp_path / f"target_{suffix.lstrip('-')}"
        target.write_bytes(b"")
        Path(f"{db_file}{suffix}").symlink_to(target)
        with pytest.raises(ValueError, match="symlink"):
            TiledMapLayoutStore(db_file, tmp_path / f"tiles_{suffix.lstrip('-')}")

    # 4. Symlinked tile file inside valid tile_dir (read, upsert, and delete).
    with _open_store(tmp_path, name="sym_tile", max_zoom=2) as store:
        store.apply_layout_batch(upsert_nodes=[LayoutNode("gene:X", "gene")])
        tpath = store.tile_path(0, 0, 0)
        hijack = tmp_path / "hijack.json"
        hijack.write_text("{}", encoding="utf-8")
        tpath.unlink()
        tpath.symlink_to(hijack)
        with pytest.raises(ValueError, match="symlink"):
            store.read_tile(0, 0, 0)
        with pytest.raises(ValueError, match="symlink"):
            store.apply_layout_batch(upsert_nodes=[LayoutNode("gene:Y", "gene")])
        with pytest.raises(ValueError, match="symlink"):
            store.apply_layout_batch(delete_node_ids=["gene:X", "gene:Y"])
        assert tpath.is_symlink()


def test_schema_mismatch_and_parameter_refusal(tmp_path: Path) -> None:
    db_path = tmp_path / "mismatch.sqlite"
    tile_dir = tmp_path / "mismatch_tiles"
    with TiledMapLayoutStore(db_path, tile_dir, max_zoom=3, overview_node_cap=64):
        pass

    with pytest.raises(ValueError, match="max_zoom mismatch"):
        TiledMapLayoutStore(db_path, tile_dir, max_zoom=4, overview_node_cap=64)

    with pytest.raises(ValueError, match="overview_node_cap mismatch"):
        TiledMapLayoutStore(db_path, tile_dir, max_zoom=3, overview_node_cap=32)

    with pytest.raises(ValueError, match="leaf_node_cap mismatch"):
        TiledMapLayoutStore(db_path, tile_dir, max_zoom=3, overview_node_cap=64, leaf_node_cap=123)

    with pytest.raises(ValueError, match="leaf_edge_cap mismatch"):
        TiledMapLayoutStore(db_path, tile_dir, max_zoom=3, overview_node_cap=64, leaf_edge_cap=456)

    # Corrupt schema_version in meta table.
    conn = sqlite3.connect(str(db_path))
    conn.execute("UPDATE meta SET value = '999' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="schema_version mismatch"):
        TiledMapLayoutStore(db_path, tile_dir, max_zoom=3, overview_node_cap=64)

    # Unexpected foreign DB without meta table.
    foreign_db = tmp_path / "foreign.sqlite"
    conn = sqlite3.connect(str(foreign_db))
    conn.execute("CREATE TABLE other (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="unexpected tables"):
        TiledMapLayoutStore(foreign_db, tmp_path / "foreign_tiles")


def test_validation_and_atomic_rollback(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="max_zoom"):
        _open_store(tmp_path, name="z_neg", max_zoom=-1)
    with pytest.raises(ValueError, match="max_zoom"):
        _open_store(tmp_path, name="z_big", max_zoom=MAX_ALLOWED_ZOOM + 1)
    with pytest.raises(ValueError, match="max_zoom"):
        _open_store(tmp_path, name="z_bool", max_zoom=True)

    with _open_store(tmp_path, max_zoom=2) as store:
        with pytest.raises(ValueError, match="out of range"):
            store.tile_path(3, 0, 0)
        with pytest.raises(ValueError, match="out of range"):
            store.tile_path(2, 4, 0)
        with pytest.raises(ValueError, match="out of range"):
            store.read_tile(1, -1, 0)
        with pytest.raises(ValueError, match="zoom must be an int"):
            store.tile_path(True, 0, 0)
        with pytest.raises(ValueError, match="non-empty"):
            store.apply_layout_batch(upsert_nodes=[LayoutNode("", "gene")])
        with pytest.raises(ValueError, match="whitespace"):
            store.apply_layout_batch(upsert_nodes=[LayoutNode(" gene:1", "gene")])
        with pytest.raises(ValueError, match="control characters"):
            store.apply_layout_batch(upsert_nodes=[LayoutNode("gene:1\x00x", "gene")])
        with pytest.raises(ValueError, match="duplicate node_id"):
            store.apply_layout_batch(upsert_nodes=[LayoutNode("gene:1", "gene"), LayoutNode("gene:1", "gene")])
        with pytest.raises(ValueError, match="both upsert and delete"):
            store.apply_layout_batch(upsert_nodes=[LayoutNode("gene:1", "gene")], delete_node_ids=["gene:1"])
        with pytest.raises(ValueError, match="deleted in the same batch"):
            store.apply_layout_batch(
                upsert_nodes=[LayoutNode("gene:1", "gene")],
                upsert_edges=[LayoutEdge("e1", "gene:1", "gene:2")],
                delete_node_ids=["gene:2"],
            )
        with pytest.raises(ValueError, match="finite"):
            store.apply_layout_batch(
                upsert_nodes=[LayoutNode("gene:1", "gene")],
                upsert_edges=[LayoutEdge("e1", "gene:1", "gene:1", weight=float("nan"))],
            )
        with pytest.raises(ValueError, match="finite and >= 0"):
            store.apply_layout_batch(
                upsert_nodes=[LayoutNode("gene:1", "gene")],
                upsert_edges=[LayoutEdge("e1", "gene:1", "gene:1", weight=-0.1)],
            )

        # Dangling edge must roll back the node insert and pending_tiles cleanly.
        with pytest.raises(ValueError, match="missing node"):
            store.apply_layout_batch(
                upsert_nodes=[LayoutNode("gene:1", "gene")],
                upsert_edges=[LayoutEdge("e1", "gene:1", "gene:DOES_NOT_EXIST")],
            )
        assert store.stats()["total_nodes"] == 0
        assert store.stats()["total_edges"] == 0
        assert store.stats()["total_tiles"] == 0
        assert _collect_tile_bytes(store.tile_dir) == {}
        conn = sqlite3.connect(str(store.db_path))
        try:
            assert conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM pending_tiles").fetchone()[0] == 0
        finally:
            conn.close()


def test_overview_cap_and_leaf_completeness(tmp_path: Path) -> None:
    with _open_store(tmp_path, max_zoom=3, overview_node_cap=8, overview_edge_cap=10) as store:
        nodes = [LayoutNode(f"gene:G{i:03d}", "gene") for i in range(30)]
        edges = [
            LayoutEdge(f"e:{i}", f"gene:G{i:03d}", f"gene:G{(i + 1) % 30:03d}")
            for i in range(30)
        ]
        res = store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
        assert res.total_nodes == 30
        assert res.total_edges == 30

        root = store.read_tile(0, 0, 0)
        assert root is not None
        assert root["schema_version"] == SCHEMA_VERSION
        assert root["node_count_total"] == 30
        assert len(root["nodes"]) == 8
        assert len(root["edges"]) <= 10

        leaf_ids: set[str] = set()
        for x in range(1 << 3):
            for y in range(1 << 3):
                tile = store.read_tile(3, x, y)
                if tile is not None:
                    leaf_ids.update(n["id"] for n in tile["nodes"])
        assert leaf_ids == {f"gene:G{i:03d}" for i in range(30)}


def test_edge_reassignment_updates_old_and_new_tiles(tmp_path: Path) -> None:
    with _open_store(tmp_path, max_zoom=4) as store:
        store.apply_layout_batch(
            upsert_nodes=[
                LayoutNode("gene:A", "gene"),
                LayoutNode("disease:B", "disease"),
                LayoutNode("chemical:C", "chemical"),
                LayoutNode("paper:D", "paper"),
            ],
            upsert_edges=[LayoutEdge("e:move", "gene:A", "disease:B")],
        )
        na = store.get_node("gene:A")
        nb = store.get_node("disease:B")
        nc = store.get_node("chemical:C")
        nd = store.get_node("paper:D")
        assert na is not None and nb is not None and nc is not None and nd is not None

        # Verify edit updates both root and leaf tiles.
        store.apply_layout_batch(
            upsert_nodes=[LayoutNode("gene:A", "gene", label="A-edited", meta={"k": 1})]
        )
        ax, ay = TiledMapLayoutStore.tile_coords_for_point(na["x"], na["y"], 4, max_zoom=4)
        tile_a_edited = store.read_tile(4, ax, ay)
        assert tile_a_edited is not None
        node_a = [n for n in tile_a_edited["nodes"] if n["id"] == "gene:A"][0]
        assert node_a["label"] == "A-edited"
        assert node_a["meta"] == {"k": 1}

        # Reassign BOTH source and target endpoints.
        store.apply_layout_batch(
            upsert_edges=[LayoutEdge("e:move", "paper:D", "chemical:C")],
        )
        bx, by = TiledMapLayoutStore.tile_coords_for_point(nb["x"], nb["y"], 4, max_zoom=4)
        cx, cy = TiledMapLayoutStore.tile_coords_for_point(nc["x"], nc["y"], 4, max_zoom=4)
        dx, dy = TiledMapLayoutStore.tile_coords_for_point(nd["x"], nd["y"], 4, max_zoom=4)

        tile_a = store.read_tile(4, ax, ay)
        tile_b = store.read_tile(4, bx, by)
        tile_c = store.read_tile(4, cx, cy)
        tile_d = store.read_tile(4, dx, dy)
        assert tile_a is not None and tile_b is not None and tile_c is not None and tile_d is not None
        if (ax, ay) not in {(dx, dy), (cx, cy)}:
            assert all(e["id"] != "e:move" for e in tile_a["edges"])
        if (bx, by) not in {(dx, dy), (cx, cy)}:
            assert all(e["id"] != "e:move" for e in tile_b["edges"])
        assert [e for e in tile_c["edges"] if e["id"] == "e:move"][0]["source"] == "paper:D"
        assert [e for e in tile_d["edges"] if e["id"] == "e:move"][0]["target"] == "chemical:C"

        # Explicit edge delete clears BOTH endpoint leaf tiles while keeping nodes.
        del_res = store.apply_layout_batch(delete_edge_ids=["e:move"])
        assert del_res.edges_deleted == 1
        assert del_res.total_edges == 0
        tile_c2 = store.read_tile(4, cx, cy)
        tile_d2 = store.read_tile(4, dx, dy)
        assert tile_c2 is not None and tile_d2 is not None
        assert tile_c2["edges"] == []
        assert tile_d2["edges"] == []


def test_crash_after_commit_reconciles_pending_tiles(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "crash.sqlite"
    tile_dir = tmp_path / "crash_tiles"
    nodes = [LayoutNode(f"gene:G{i}", "gene", label=f"G{i}") for i in range(10)]
    edges = [LayoutEdge(f"e{i}", f"gene:G{i}", f"gene:G{i + 1}") for i in range(9)]

    real_write = T._atomic_write_bytes
    calls = {"n": 0}

    def fail_after_three(target: Path, data: bytes) -> None:
        calls["n"] += 1
        if calls["n"] > 3:
            raise OSError("simulated disk full after commit")
        real_write(target, data)

    with TiledMapLayoutStore(db_path, tile_dir) as store:
        monkeypatch.setattr(T, "_atomic_write_bytes", fail_after_three)
        with pytest.raises(OSError, match="simulated disk full"):
            store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
        monkeypatch.setattr(T, "_atomic_write_bytes", real_write)

        # Pending rows must be durably recorded in SQLite right after the crash.
        conn = sqlite3.connect(str(db_path))
        try:
            pending_count = conn.execute("SELECT COUNT(*) FROM pending_tiles").fetchone()[0]
            assert pending_count > 0
        finally:
            conn.close()

    # Reopening reconciles all pending tiles automatically.
    with TiledMapLayoutStore(db_path, tile_dir) as store:
        conn = sqlite3.connect(str(db_path))
        try:
            assert conn.execute("SELECT COUNT(*) FROM pending_tiles").fetchone()[0] == 0
        finally:
            conn.close()
        for nid, (x, y) in store.node_coords_snapshot().items():
            for z in range(store.max_zoom + 1):
                tx, ty = TiledMapLayoutStore.tile_coords_for_point(x, y, z, max_zoom=store.max_zoom)
                tile = store.read_tile(z, tx, ty)
                assert tile is not None
                if z == store.max_zoom:
                    assert nid in {n["id"] for n in tile["nodes"]}

    # Also verify retry on the SAME open store without reopening drains pending_tiles.
    db2 = tmp_path / "crash2.sqlite"
    td2 = tmp_path / "crash2_tiles"
    with TiledMapLayoutStore(db2, td2) as store:
        calls["n"] = 0
        monkeypatch.setattr(T, "_atomic_write_bytes", fail_after_three)
        with pytest.raises(OSError, match="simulated disk full"):
            store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
        monkeypatch.setattr(T, "_atomic_write_bytes", real_write)
        retry = store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
        assert retry.tiles_written > 0
        for nid, (x, y) in store.node_coords_snapshot().items():
            tx, ty = TiledMapLayoutStore.tile_coords_for_point(x, y, store.max_zoom, max_zoom=store.max_zoom)
            leaf = store.read_tile(store.max_zoom, tx, ty)
            assert leaf is not None
            assert nid in {n["id"] for n in leaf["nodes"]}


def test_leaf_tile_caps_nodes_and_edges_for_hub(tmp_path: Path) -> None:
    with _open_store(tmp_path, name="hub") as store:
        store.apply_layout_batch(upsert_nodes=[LayoutNode("disease:HUB", "disease")])
        nodes = [LayoutNode(f"gene:G{i:05d}", "gene") for i in range(2000)]
        edges = [LayoutEdge(f"c{i:05d}", f"gene:G{i:05d}", "disease:HUB") for i in range(2000)]
        store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
        store.apply_layout_batch(
            upsert_nodes=[LayoutNode("gene:NEW", "gene")],
            upsert_edges=[LayoutEdge("cNEW", "gene:NEW", "disease:HUB")],
        )
        hx, hy = store.node_coords_snapshot()["disease:HUB"]
        tx, ty = TiledMapLayoutStore.tile_coords_for_point(hx, hy, store.max_zoom, max_zoom=store.max_zoom)
        leaf = store.read_tile(store.max_zoom, tx, ty)
        assert leaf is not None
        assert len(leaf["nodes"]) <= DEFAULT_LEAF_NODE_CAP
        assert len(leaf["edges"]) <= DEFAULT_LEAF_EDGE_CAP
        assert leaf["edges_truncated"] is True


def test_cross_process_determinism_clamp_and_collision(tmp_path: Path) -> None:
    # Edge clamping at [0, 1]^2 upper boundary.
    assert TiledMapLayoutStore.tile_coords_for_point(1.0, 1.0, 4, max_zoom=4) == (15, 15)
    assert TiledMapLayoutStore.tile_coords_for_point(0.0, 0.0, 4, max_zoom=4) == (0, 0)

    # Collision avoidance displaces a second node landing on the same coordinate.
    with _open_store(tmp_path, name="coll", max_zoom=4) as store:
        store.apply_layout_batch(upsert_nodes=[LayoutNode("gene:FIRST", "gene")])
        first = store.get_node("gene:FIRST")
        assert first is not None
        cx, cy, _cell = store._resolve_collision("gene:SECOND", first["x"], first["y"])
        assert (cx, cy) != (first["x"], first["y"])

    # Cross-process determinism under different PYTHONHASHSEED values.
    script = (
        "import json, sys; from pathlib import Path; "
        "from a4b.tiled_map_layout import LayoutEdge, LayoutNode, TiledMapLayoutStore; "
        "root = Path(sys.argv[1]); "
        "s = TiledMapLayoutStore(root / 'm.sqlite', root / 'tiles', max_zoom=4); "
        "s.apply_layout_batch("
        "upsert_nodes=[LayoutNode(f'gene:G{i}', 'gene') for i in range(6)], "
        "upsert_edges=[LayoutEdge(f'e{i}', f'gene:G{i}', f'gene:G{(i+1)%6}') for i in range(6)]); "
        "print(json.dumps(s.node_coords_snapshot(), sort_keys=True)); "
        "s.close()"
    )
    outputs = []
    for idx, seed in enumerate(("1", "987654321")):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = seed
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
        proc = subprocess.run(
            [sys.executable, "-c", script, str(tmp_path / f"proc_{idx}")],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
        outputs.append(proc.stdout.strip())
    assert outputs[0] == outputs[1]
