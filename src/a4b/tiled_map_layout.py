"""Persistent tiled, anchored incremental map layout store (KAN-395).

Maintains stable 2D coordinates in `[0, 1]^2` inside a WAL-backed SQLite store
and materializes a multi-zoom spatial tile pyramid (`z/x/y.json`). Existing
nodes never drift when new batches arrive. Each batch updates only affected
nodes, edges, and dirty tiles.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Any

from a4b._sqlite import sqlite3

SCHEMA_VERSION = "2"
DEFAULT_MAX_ZOOM = 6
MAX_ALLOWED_ZOOM = 8
DEFAULT_OVERVIEW_NODE_CAP = 256
DEFAULT_OVERVIEW_EDGE_CAP = 1024
DEFAULT_LEAF_NODE_CAP = 500
DEFAULT_LEAF_EDGE_CAP = 1500

_MAX_ID_LEN = 512
_COLLISION_GRID = 4096
_COLLISION_MIN_SEP = 1.0 / _COLLISION_GRID
_MAX_COLLISION_PROBES = 12
_IN_CHUNK_SIZE = 400
_COORD_MAX = 1.0 - 1e-9

# Fixed well-separated anchor positions for common entity kinds inside [0.14, 0.86]^2.
_KNOWN_KIND_ORDER: tuple[str, ...] = (
    "gene",
    "rna",
    "protein",
    "chemical",
    "disease",
    "phenotype",
    "anatomy",
    "cell_type",
    "cell_line",
    "organism",
    "complex",
    "variant",
    "exposure",
    "pathway_or_process",
    "cellular_component",
    "gene_set",
    "measured_outcome",
    "perturbation",
    "paper",
    "claim",
)
_KNOWN_KIND_INDEX: dict[str, int] = {k: i for i, k in enumerate(_KNOWN_KIND_ORDER)}


@dataclass(frozen=True)
class LayoutNode:
    node_id: str
    kind: str
    label: str | None = None
    meta: dict[str, Any] | None = None


@dataclass(frozen=True)
class LayoutEdge:
    edge_id: str
    source_id: str
    target_id: str
    kind: str = "edge"
    weight: float = 1.0
    meta: dict[str, Any] | None = None


@dataclass(frozen=True)
class LayoutBatchResult:
    batch_id: int
    nodes_added: int
    nodes_updated: int
    nodes_deleted: int
    edges_upserted: int
    edges_deleted: int
    dirty_tiles: int
    tiles_written: int
    tiles_deleted: int
    total_tiles: int
    total_nodes: int
    total_edges: int
    elapsed_ms: float
    place_ms: float
    db_ms: float
    tile_ms: float
    dirty_tile_coords: tuple[tuple[int, int, int], ...]


def _morton_encode(x: int, y: int) -> int:
    code = 0
    for bit in range(MAX_ALLOWED_ZOOM):
        code |= ((x >> bit) & 1) << (2 * bit)
        code |= ((y >> bit) & 1) << (2 * bit + 1)
    return code


def _tile_xy_for_point(x: float, y: float, z: int) -> tuple[int, int]:
    span = 1 << z
    tx = int(x * span)
    ty = int(y * span)
    if tx < 0:
        tx = 0
    elif tx >= span:
        tx = span - 1
    if ty < 0:
        ty = 0
    elif ty >= span:
        ty = span - 1
    return tx, ty


def _tile_bounds(z: int, x: int, y: int) -> list[float]:
    inv = 1.0 / (1 << z)
    return [x * inv, y * inv, (x + 1) * inv, (y + 1) * inv]


def _clamp_coord(val: float) -> float:
    if val < 0.0:
        return 0.0
    if val > _COORD_MAX:
        return _COORD_MAX
    return round(val, 8)


def _collision_cell(x: float, y: float) -> int:
    cx = min(max(int(x * _COLLISION_GRID), 0), _COLLISION_GRID - 1)
    cy = min(max(int(y * _COLLISION_GRID), 0), _COLLISION_GRID - 1)
    return cx * _COLLISION_GRID + cy


def _hash_bytes(domain: str, key: str, digest_size: int = 16) -> bytes:
    h = hashlib.blake2b(digest_size=digest_size)
    h.update(domain.encode("utf-8"))
    h.update(b"\x00")
    h.update(key.encode("utf-8"))
    return h.digest()


def _node_priority(node_id: str) -> int:
    digest = _hash_bytes("priority", node_id, digest_size=8)
    return int.from_bytes(digest, "big") & 0x7FFF_FFFF_FFFF_FFFF


def _sector_anchor(kind: str) -> tuple[float, float]:
    idx = _KNOWN_KIND_INDEX.get(kind)
    if idx is not None:
        # Phyllotaxis disk spread keeps sectors balanced across [0.14, 0.86]^2.
        n = len(_KNOWN_KIND_ORDER)
        angle = idx * 2.399963229728653  # golden angle in radians
        radius = 0.34 * math.sqrt((idx + 0.5) / n)
        return (0.5 + radius * math.cos(angle), 0.5 + radius * math.sin(angle))
    raw = _hash_bytes("sector", kind, digest_size=8)
    u = int.from_bytes(raw[:4], "big") / 0x1_0000_0000
    v = int.from_bytes(raw[4:], "big") / 0x1_0000_0000
    return (0.14 + 0.72 * u, 0.14 + 0.72 * v)


def _disk_offset(domain: str, key: str, max_radius: float) -> tuple[float, float]:
    raw = _hash_bytes(domain, key, digest_size=8)
    u = int.from_bytes(raw[:4], "big") / 0x1_0000_0000
    v = int.from_bytes(raw[4:], "big") / 0x1_0000_0000
    radius = max_radius * math.sqrt(u)
    angle = 2.0 * math.pi * v
    return (radius * math.cos(angle), radius * math.sin(angle))


def _validate_identifier(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string, got {type(value).__name__}")
    if not value or value != value.strip():
        raise ValueError(f"{field} must be non-empty without leading/trailing whitespace")
    if len(value) > _MAX_ID_LEN:
        raise ValueError(f"{field} exceeds maximum length {_MAX_ID_LEN}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{field} contains control characters")
    return value


def _validate_label(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"label must be a string or None, got {type(value).__name__}")
    if "\x00" in value:
        raise ValueError("label contains NUL byte")
    return value


def _encode_meta(meta: Any, field: str) -> str | None:
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError(f"{field} must be a dict or None, got {type(meta).__name__}")
    return json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def _validate_zoom(z: Any, max_zoom: int) -> int:
    if isinstance(z, bool) or not isinstance(z, int):
        raise ValueError(f"zoom must be an int, got {type(z).__name__}")
    if z < 0 or z > max_zoom:
        raise ValueError(f"zoom {z} out of range [0, {max_zoom}]")
    return z


def _validate_tile_coords(z: int, x: Any, y: Any, max_zoom: int) -> tuple[int, int, int]:
    zv = _validate_zoom(z, max_zoom)
    span = 1 << zv
    if isinstance(x, bool) or not isinstance(x, int) or isinstance(y, bool) or not isinstance(y, int):
        raise ValueError("tile coordinates x and y must be ints")
    if x < 0 or x >= span or y < 0 or y >= span:
        raise ValueError(f"tile ({zv}, {x}, {y}) out of range for zoom {zv} (0..{span - 1})")
    return zv, x, y


def _refuse_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise ValueError(f"refusing symlink for {label}: {path}")


def _refuse_db_symlinks(db_path: Path) -> None:
    _refuse_symlink(db_path.parent, "db_path parent")
    _refuse_symlink(db_path, "db_path")
    for suffix in ("-wal", "-shm", "-journal"):
        _refuse_symlink(Path(f"{db_path}{suffix}"), f"sqlite sidecar {suffix}")


def _refuse_tile_dir_symlink(tile_dir: Path) -> None:
    _refuse_symlink(tile_dir.parent, "tile_dir parent")
    _refuse_symlink(tile_dir, "tile_dir")


def _canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return (text + "\n").encode("utf-8")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    parent = target.parent
    _refuse_symlink(parent, "tile parent directory")
    _refuse_symlink(target, "tile file")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=".tmp", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _refuse_symlink(target, "tile file")
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _prune_empty_dir(path: Path, stop_at: Path) -> None:
    current = path
    while current != stop_at:
        if current.is_symlink():
            return
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


class TiledMapLayoutStore:
    """Persistent SQLite-backed anchored incremental layout and tile pyramid."""

    def __init__(
        self,
        db_path: str | Path,
        tile_dir: str | Path,
        *,
        max_zoom: int = DEFAULT_MAX_ZOOM,
        overview_node_cap: int = DEFAULT_OVERVIEW_NODE_CAP,
        overview_edge_cap: int = DEFAULT_OVERVIEW_EDGE_CAP,
        leaf_node_cap: int = DEFAULT_LEAF_NODE_CAP,
        leaf_edge_cap: int = DEFAULT_LEAF_EDGE_CAP,
    ) -> None:
        if isinstance(max_zoom, bool) or not isinstance(max_zoom, int) or not (0 <= max_zoom <= MAX_ALLOWED_ZOOM):
            raise ValueError(f"max_zoom must be an int in [0, {MAX_ALLOWED_ZOOM}], got {max_zoom!r}")
        for cap_name, cap_val in (
            ("overview_node_cap", overview_node_cap),
            ("overview_edge_cap", overview_edge_cap),
            ("leaf_node_cap", leaf_node_cap),
            ("leaf_edge_cap", leaf_edge_cap),
        ):
            if isinstance(cap_val, bool) or not isinstance(cap_val, int) or cap_val < 1:
                raise ValueError(f"{cap_name} must be a positive int, got {cap_val!r}")

        self.db_path = Path(db_path)
        self.tile_dir = Path(tile_dir)

        _refuse_db_symlinks(self.db_path)
        _refuse_tile_dir_symlink(self.tile_dir)

        if self.db_path.exists() and not self.db_path.is_file():
            raise ValueError(f"db_path must be a regular file: {self.db_path}")
        if self.tile_dir.exists() and not self.tile_dir.is_dir():
            raise ValueError(f"tile_dir must be a directory: {self.tile_dir}")

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.tile_dir.mkdir(parents=True, exist_ok=True)
        _refuse_db_symlinks(self.db_path)
        _refuse_tile_dir_symlink(self.tile_dir)

        self.max_zoom = max_zoom
        self.overview_node_cap = overview_node_cap
        self.overview_edge_cap = overview_edge_cap
        self.leaf_node_cap = leaf_node_cap
        self.leaf_edge_cap = leaf_edge_cap

        self._conn = sqlite3.connect(str(self.db_path), isolation_level=None)
        try:
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA temp_store = MEMORY")
            self._init_or_validate_schema()
            self.reconcile_pending_tiles()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> TiledMapLayoutStore:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _init_or_validate_schema(self) -> None:
        cur = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'meta'"
        )
        has_meta = cur.fetchone() is not None
        if not has_meta:
            existing_tables = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if existing_tables:
                names = ", ".join(row[0] for row in existing_tables)
                raise ValueError(f"database has unexpected tables without meta table: {names}")
            self._create_schema()
            return

        meta = {
            row[0]: row[1]
            for row in self._conn.execute("SELECT key, value FROM meta").fetchall()
        }
        stored_version = meta.get("schema_version")
        if stored_version != SCHEMA_VERSION:
            raise ValueError(
                f"schema_version mismatch: expected {SCHEMA_VERSION!r}, found {stored_version!r}"
            )
        stored_max_zoom = meta.get("max_zoom")
        if stored_max_zoom != str(self.max_zoom):
            raise ValueError(
                f"max_zoom mismatch: store initialized with {stored_max_zoom!r}, opened with {self.max_zoom}"
            )
        stored_node_cap = meta.get("overview_node_cap")
        if stored_node_cap != str(self.overview_node_cap):
            raise ValueError(
                f"overview_node_cap mismatch: store initialized with {stored_node_cap!r}, "
                f"opened with {self.overview_node_cap}"
            )
        stored_edge_cap = meta.get("overview_edge_cap")
        if stored_edge_cap != str(self.overview_edge_cap):
            raise ValueError(
                f"overview_edge_cap mismatch: store initialized with {stored_edge_cap!r}, "
                f"opened with {self.overview_edge_cap}"
            )
        stored_leaf_node_cap = meta.get("leaf_node_cap")
        if stored_leaf_node_cap != str(self.leaf_node_cap):
            raise ValueError(
                f"leaf_node_cap mismatch: store initialized with {stored_leaf_node_cap!r}, "
                f"opened with {self.leaf_node_cap}"
            )
        stored_leaf_edge_cap = meta.get("leaf_edge_cap")
        if stored_leaf_edge_cap != str(self.leaf_edge_cap):
            raise ValueError(
                f"leaf_edge_cap mismatch: store initialized with {stored_leaf_edge_cap!r}, "
                f"opened with {self.leaf_edge_cap}"
            )

    def _create_schema(self) -> None:
        ddl_statements = (
            """
            CREATE TABLE meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID
            """,
            """
            CREATE TABLE nodes (
                node_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                label TEXT,
                meta_json TEXT,
                x REAL NOT NULL CHECK (x >= 0.0 AND x <= 1.0),
                y REAL NOT NULL CHECK (y >= 0.0 AND y <= 1.0),
                priority INTEGER NOT NULL,
                coll_cell INTEGER NOT NULL
            ) WITHOUT ROWID
            """,
            "CREATE INDEX idx_nodes_coll_cell ON nodes(coll_cell)",
            """
            CREATE TABLE edges (
                edge_id TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                target_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                weight REAL NOT NULL,
                meta_json TEXT
            ) WITHOUT ROWID
            """,
            "CREATE INDEX idx_edges_source ON edges(source_id, edge_id)",
            "CREATE INDEX idx_edges_target ON edges(target_id, edge_id)",
            """
            CREATE TABLE tile_nodes (
                z INTEGER NOT NULL,
                tile_key INTEGER NOT NULL,
                priority INTEGER NOT NULL,
                node_id TEXT NOT NULL,
                PRIMARY KEY (z, tile_key, priority, node_id)
            ) WITHOUT ROWID
            """,
            """
            CREATE TABLE active_tiles (
                z INTEGER NOT NULL,
                tile_key INTEGER NOT NULL,
                x INTEGER NOT NULL,
                y INTEGER NOT NULL,
                node_count INTEGER NOT NULL,
                content_sha256 TEXT,
                PRIMARY KEY (z, tile_key)
            ) WITHOUT ROWID
            """,
            """
            CREATE TABLE pending_tiles (
                z INTEGER NOT NULL,
                tile_key INTEGER NOT NULL,
                x INTEGER NOT NULL,
                y INTEGER NOT NULL,
                PRIMARY KEY (z, tile_key)
            ) WITHOUT ROWID
            """,
        )
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in ddl_statements:
                self._conn.execute(stmt)
            self._conn.executemany(
                "INSERT INTO meta (key, value) VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("max_zoom", str(self.max_zoom)),
                    ("overview_node_cap", str(self.overview_node_cap)),
                    ("overview_edge_cap", str(self.overview_edge_cap)),
                    ("leaf_node_cap", str(self.leaf_node_cap)),
                    ("leaf_edge_cap", str(self.leaf_edge_cap)),
                    ("last_batch_id", "0"),
                    ("total_nodes", "0"),
                    ("total_edges", "0"),
                    ("total_tiles", "0"),
                ],
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise

    @staticmethod
    def tile_coords_for_point(x: float, y: float, z: int, max_zoom: int = DEFAULT_MAX_ZOOM) -> tuple[int, int]:
        zv = _validate_zoom(z, max_zoom)
        if not (isinstance(x, (int, float)) and isinstance(y, (int, float))):
            raise ValueError("coordinates must be numeric")
        if not (math.isfinite(x) and math.isfinite(y)) or x < 0.0 or x > 1.0 or y < 0.0 or y > 1.0:
            raise ValueError(f"coordinates ({x}, {y}) out of [0, 1]^2")
        return _tile_xy_for_point(float(x), float(y), zv)

    def tile_path(self, z: int, x: int, y: int) -> Path:
        zv, xv, yv = _validate_tile_coords(z, x, y, self.max_zoom)
        return self.tile_dir / str(zv) / str(xv) / f"{yv}.json"

    def stats(self) -> dict[str, int | str]:
        meta = {
            row[0]: row[1]
            for row in self._conn.execute("SELECT key, value FROM meta").fetchall()
        }
        return {
            "schema_version": meta["schema_version"],
            "max_zoom": int(meta["max_zoom"]),
            "last_batch_id": int(meta["last_batch_id"]),
            "total_nodes": int(meta["total_nodes"]),
            "total_edges": int(meta["total_edges"]),
            "total_tiles": int(meta["total_tiles"]),
        }

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        nid = _validate_identifier(node_id, "node_id")
        row = self._conn.execute(
            "SELECT node_id, kind, label, meta_json, x, y FROM nodes WHERE node_id = ?",
            (nid,),
        ).fetchone()
        if row is None:
            return None
        out: dict[str, Any] = {
            "id": row[0],
            "kind": row[1],
            "label": row[2],
            "x": row[4],
            "y": row[5],
        }
        if row[3] is not None:
            out["meta"] = json.loads(row[3])
        return out

    def get_edge(self, edge_id: str) -> dict[str, Any] | None:
        eid = _validate_identifier(edge_id, "edge_id")
        row = self._conn.execute(
            "SELECT edge_id, source_id, target_id, kind, weight, meta_json FROM edges WHERE edge_id = ?",
            (eid,),
        ).fetchone()
        if row is None:
            return None
        out: dict[str, Any] = {
            "id": row[0],
            "source": row[1],
            "target": row[2],
            "kind": row[3],
            "weight": row[4],
        }
        if row[5] is not None:
            out["meta"] = json.loads(row[5])
        return out

    def read_tile(self, z: int, x: int, y: int) -> dict[str, Any] | None:
        zv, xv, yv = _validate_tile_coords(z, x, y, self.max_zoom)
        _refuse_tile_dir_symlink(self.tile_dir)
        z_dir = self.tile_dir / str(zv)
        x_dir = z_dir / str(xv)
        path = x_dir / f"{yv}.json"
        _refuse_symlink(z_dir, "tile zoom directory")
        _refuse_symlink(x_dir, "tile x directory")
        _refuse_symlink(path, "tile file")
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def node_coords_snapshot(self) -> dict[str, tuple[float, float]]:
        return {
            row[0]: (row[1], row[2])
            for row in self._conn.execute("SELECT node_id, x, y FROM nodes").fetchall()
        }

    def _tile_set_for_point(self, x: float, y: float) -> list[tuple[int, int, int, int]]:
        items: list[tuple[int, int, int, int]] = []
        for z in range(self.max_zoom + 1):
            tx, ty = _tile_xy_for_point(x, y, z)
            items.append((z, _morton_encode(tx, ty), tx, ty))
        return items

    def _resolve_collision(self, node_id: str, x: float, y: float) -> tuple[float, float, int]:
        cx, cy = _clamp_coord(x), _clamp_coord(y)
        for attempt in range(_MAX_COLLISION_PROBES):
            cell = _collision_cell(cx, cy)
            neighbors = self._conn.execute(
                "SELECT x, y FROM nodes WHERE coll_cell = ? LIMIT 8",
                (cell,),
            ).fetchall()
            collides = any(
                abs(cx - ox) < _COLLISION_MIN_SEP and abs(cy - oy) < _COLLISION_MIN_SEP
                for ox, oy in neighbors
            )
            if not collides:
                return cx, cy, cell
            dx, dy = _disk_offset(f"probe:{attempt}", node_id, _COLLISION_MIN_SEP * (attempt + 2) * 1.5)
            cx, cy = _clamp_coord(x + dx), _clamp_coord(y + dy)
        return cx, cy, _collision_cell(cx, cy)

    def _build_tile_payload(self, z: int, tile_key: int, tx: int, ty: int, node_count_total: int) -> dict[str, Any]:
        node_cap = self.overview_node_cap if z < self.max_zoom else self.leaf_node_cap
        edge_cap = self.overview_edge_cap if z < self.max_zoom else self.leaf_edge_cap

        rows = self._conn.execute(
            """
            SELECT n.node_id, n.kind, n.label, n.meta_json, n.x, n.y
            FROM tile_nodes tn
            JOIN nodes n ON n.node_id = tn.node_id
            WHERE tn.z = ? AND tn.tile_key = ?
            ORDER BY tn.priority ASC, tn.node_id ASC
            LIMIT ?
            """,
            (z, tile_key, node_cap),
        ).fetchall()

        nodes_out: list[dict[str, Any]] = []
        node_ids: list[str] = []
        for nid, kind, label, meta_json, nx, ny in rows:
            node_ids.append(nid)
            entry: dict[str, Any] = {
                "id": nid,
                "kind": kind,
                "x": nx,
                "y": ny,
            }
            if label is not None:
                entry["label"] = label
            if meta_json is not None:
                entry["meta"] = json.loads(meta_json)
            nodes_out.append(entry)
        nodes_out.sort(key=lambda item: item["id"])

        edges_by_id: dict[str, dict[str, Any]] = {}
        edges_truncated = False
        branch_limit = edge_cap + 1
        for start in range(0, len(node_ids), _IN_CHUNK_SIZE):
            chunk = node_ids[start : start + _IN_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            edge_rows = self._conn.execute(
                f"""
                SELECT edge_id, source_id, target_id, kind, weight, meta_json
                FROM (
                    SELECT edge_id, source_id, target_id, kind, weight, meta_json
                    FROM edges
                    WHERE source_id IN ({placeholders})
                    ORDER BY edge_id ASC
                    LIMIT ?
                )
                UNION
                SELECT edge_id, source_id, target_id, kind, weight, meta_json
                FROM (
                    SELECT edge_id, source_id, target_id, kind, weight, meta_json
                    FROM edges
                    WHERE target_id IN ({placeholders})
                    ORDER BY edge_id ASC
                    LIMIT ?
                )
                ORDER BY edge_id ASC
                LIMIT ?
                """,
                (*chunk, branch_limit, *chunk, branch_limit, branch_limit),
            ).fetchall()
            if len(edge_rows) > edge_cap:
                edges_truncated = True
            for eid, src, dst, kind, weight, meta_json in edge_rows:
                if eid in edges_by_id:
                    continue
                edge_entry: dict[str, Any] = {
                    "id": eid,
                    "source": src,
                    "target": dst,
                    "kind": kind,
                    "weight": weight,
                }
                if meta_json is not None:
                    edge_entry["meta"] = json.loads(meta_json)
                edges_by_id[eid] = edge_entry

        sorted_edge_ids = sorted(edges_by_id)
        if len(sorted_edge_ids) > edge_cap:
            edges_truncated = True
            sorted_edge_ids = sorted_edge_ids[:edge_cap]
        edges_out = [edges_by_id[k] for k in sorted_edge_ids]

        return {
            "schema_version": SCHEMA_VERSION,
            "z": z,
            "x": tx,
            "y": ty,
            "bounds": _tile_bounds(z, tx, ty),
            "node_count_total": node_count_total,
            "nodes_truncated": node_count_total > len(nodes_out),
            "edges_truncated": edges_truncated,
            "nodes": nodes_out,
            "edges": edges_out,
        }

    def reconcile_pending_tiles(self) -> tuple[int, int]:
        """Materialize or remove any tiles recorded in pending_tiles after a commit."""
        pending = self._conn.execute(
            "SELECT z, tile_key, x, y FROM pending_tiles ORDER BY z ASC, x ASC, y ASC"
        ).fetchall()
        if not pending:
            return 0, 0

        _refuse_tile_dir_symlink(self.tile_dir)
        tiles_written = 0
        tiles_deleted = 0

        for z, tk, tx, ty in pending:
            z_dir = self.tile_dir / str(z)
            x_dir = z_dir / str(tx)
            t_path = x_dir / f"{ty}.json"
            _refuse_symlink(z_dir, "tile zoom directory")
            _refuse_symlink(x_dir, "tile x directory")
            _refuse_symlink(t_path, "tile file")

            at_row = self._conn.execute(
                "SELECT node_count, content_sha256 FROM active_tiles WHERE z = ? AND tile_key = ?",
                (z, tk),
            ).fetchone()
            digest: str | None = None
            if at_row is None:
                if t_path.exists():
                    t_path.unlink()
                    _prune_empty_dir(x_dir, self.tile_dir)
                    tiles_deleted += 1
            else:
                node_count_total, prev_sha = at_row
                payload = self._build_tile_payload(z, tk, tx, ty, node_count_total)
                data = _canonical_json_bytes(payload)
                digest = hashlib.sha256(data).hexdigest()
                if prev_sha != digest or not t_path.exists():
                    x_dir.mkdir(parents=True, exist_ok=True)
                    _atomic_write_bytes(t_path, data)
                    tiles_written += 1

            self._conn.execute("BEGIN IMMEDIATE")
            try:
                if digest is not None:
                    self._conn.execute(
                        "UPDATE active_tiles SET content_sha256 = ? WHERE z = ? AND tile_key = ?",
                        (digest, z, tk),
                    )
                self._conn.execute(
                    "DELETE FROM pending_tiles WHERE z = ? AND tile_key = ?",
                    (z, tk),
                )
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

        return tiles_written, tiles_deleted

    def apply_layout_batch(
        self,
        upsert_nodes: Sequence[LayoutNode] = (),
        upsert_edges: Sequence[LayoutEdge] = (),
        delete_node_ids: Iterable[str] = (),
        delete_edge_ids: Iterable[str] = (),
    ) -> LayoutBatchResult:
        """Apply an incremental layout batch atomically, rewriting only dirty tiles."""
        t_start = time.perf_counter()

        _refuse_db_symlinks(self.db_path)
        _refuse_tile_dir_symlink(self.tile_dir)

        norm_nodes: dict[str, tuple[str, str | None, str | None]] = {}
        for node in upsert_nodes:
            if not isinstance(node, LayoutNode):
                raise ValueError(f"upsert_nodes entries must be LayoutNode, got {type(node).__name__}")
            nid = _validate_identifier(node.node_id, "node_id")
            if nid in norm_nodes:
                raise ValueError(f"duplicate node_id in upsert_nodes: {nid!r}")
            kind = _validate_identifier(node.kind, "node.kind")
            label = _validate_label(node.label)
            meta_json = _encode_meta(node.meta, f"node({nid}).meta")
            norm_nodes[nid] = (kind, label, meta_json)

        norm_edges: dict[str, tuple[str, str, str, float, str | None]] = {}
        for edge in upsert_edges:
            if not isinstance(edge, LayoutEdge):
                raise ValueError(f"upsert_edges entries must be LayoutEdge, got {type(edge).__name__}")
            eid = _validate_identifier(edge.edge_id, "edge_id")
            if eid in norm_edges:
                raise ValueError(f"duplicate edge_id in upsert_edges: {eid!r}")
            src = _validate_identifier(edge.source_id, "edge.source_id")
            dst = _validate_identifier(edge.target_id, "edge.target_id")
            kind = _validate_identifier(edge.kind, "edge.kind")
            if isinstance(edge.weight, bool) or not isinstance(edge.weight, (int, float)):
                raise ValueError(f"edge({eid}).weight must be numeric")
            weight = float(edge.weight)
            if not math.isfinite(weight) or weight < 0.0:
                raise ValueError(f"edge({eid}).weight must be finite and >= 0, got {edge.weight!r}")
            meta_json = _encode_meta(edge.meta, f"edge({eid}).meta")
            norm_edges[eid] = (src, dst, kind, weight, meta_json)

        del_node_ids = sorted({_validate_identifier(nid, "delete_node_id") for nid in delete_node_ids})
        del_edge_ids = sorted({_validate_identifier(eid, "delete_edge_id") for eid in delete_edge_ids})

        node_overlap = set(norm_nodes).intersection(del_node_ids)
        if node_overlap:
            raise ValueError(f"node_id present in both upsert and delete: {sorted(node_overlap)[0]!r}")
        edge_overlap = set(norm_edges).intersection(del_edge_ids)
        if edge_overlap:
            raise ValueError(f"edge_id present in both upsert and delete: {sorted(edge_overlap)[0]!r}")

        del_node_set = set(del_node_ids)
        for eid, (src, dst, _kind, _weight, _meta) in norm_edges.items():
            if src in del_node_set or dst in del_node_set:
                raise ValueError(f"edge {eid!r} references a node deleted in the same batch")

        dirty: dict[tuple[int, int, int], int] = {}
        nodes_added = 0
        nodes_updated = 0
        nodes_deleted = 0
        edges_upserted = 0
        edges_deleted = 0
        place_ms = 0.0

        def mark_coords(x: float, y: float) -> None:
            for z, tk, tx, ty in self._tile_set_for_point(x, y):
                dirty[(z, tx, ty)] = tk

        t_db_start = time.perf_counter()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            meta = {
                row[0]: row[1]
                for row in self._conn.execute("SELECT key, value FROM meta").fetchall()
            }
            batch_id = int(meta["last_batch_id"]) + 1
            total_nodes = int(meta["total_nodes"])
            total_edges = int(meta["total_edges"])
            total_tiles = int(meta["total_tiles"])

            # Step 1: delete explicit edges.
            for eid in del_edge_ids:
                row = self._conn.execute(
                    "SELECT source_id, target_id FROM edges WHERE edge_id = ?",
                    (eid,),
                ).fetchone()
                if row is None:
                    continue
                for endpoint in (row[0], row[1]):
                    n_row = self._conn.execute(
                        "SELECT x, y FROM nodes WHERE node_id = ?",
                        (endpoint,),
                    ).fetchone()
                    if n_row is not None:
                        mark_coords(n_row[0], n_row[1])
                self._conn.execute("DELETE FROM edges WHERE edge_id = ?", (eid,))
                edges_deleted += 1
                total_edges -= 1

            # Step 2: delete nodes and cascade incident edges.
            for nid in del_node_ids:
                n_row = self._conn.execute(
                    "SELECT x, y, priority FROM nodes WHERE node_id = ?",
                    (nid,),
                ).fetchone()
                if n_row is None:
                    continue
                nx, ny, n_prio = n_row
                mark_coords(nx, ny)

                inc_edges = self._conn.execute(
                    """
                    SELECT edge_id, source_id, target_id FROM edges WHERE source_id = ?
                    UNION
                    SELECT edge_id, source_id, target_id FROM edges WHERE target_id = ?
                    """,
                    (nid, nid),
                ).fetchall()
                for eid, src, dst in inc_edges:
                    other = dst if src == nid else src
                    if other != nid:
                        o_row = self._conn.execute(
                            "SELECT x, y FROM nodes WHERE node_id = ?",
                            (other,),
                        ).fetchone()
                        if o_row is not None:
                            mark_coords(o_row[0], o_row[1])
                    self._conn.execute("DELETE FROM edges WHERE edge_id = ?", (eid,))
                    edges_deleted += 1
                    total_edges -= 1

                for z, tk, _tx, _ty in self._tile_set_for_point(nx, ny):
                    self._conn.execute(
                        "DELETE FROM tile_nodes WHERE z = ? AND tile_key = ? AND priority = ? AND node_id = ?",
                        (z, tk, n_prio, nid),
                    )
                    at_row = self._conn.execute(
                        "SELECT node_count FROM active_tiles WHERE z = ? AND tile_key = ?",
                        (z, tk),
                    ).fetchone()
                    new_count = at_row[0] - 1
                    if new_count <= 0:
                        self._conn.execute(
                            "DELETE FROM active_tiles WHERE z = ? AND tile_key = ?",
                            (z, tk),
                        )
                        total_tiles -= 1
                    else:
                        self._conn.execute(
                            "UPDATE active_tiles SET node_count = ? WHERE z = ? AND tile_key = ?",
                            (new_count, z, tk),
                        )

                self._conn.execute("DELETE FROM nodes WHERE node_id = ?", (nid,))
                nodes_deleted += 1
                total_nodes -= 1

            # Step 3: load existing node metadata for upserts and collect neighbor hints.
            t_place_start = time.perf_counter()
            existing_nodes: dict[str, tuple[str, str | None, str | None, float, float]] = {}
            for nid in sorted(norm_nodes):
                row = self._conn.execute(
                    "SELECT kind, label, meta_json, x, y FROM nodes WHERE node_id = ?",
                    (nid,),
                ).fetchone()
                if row is not None:
                    existing_nodes[nid] = (row[0], row[1], row[2], row[3], row[4])

            # Preload adjacency within this batch so new nodes can anchor on existing neighbors.
            batch_adj: dict[str, list[str]] = {}
            for _eid, (src, dst, _ekind, _weight, _emeta) in sorted(norm_edges.items()):
                if src == dst:
                    continue
                if src in norm_nodes and src not in existing_nodes:
                    batch_adj.setdefault(src, []).append(dst)
                if dst in norm_nodes and dst not in existing_nodes:
                    batch_adj.setdefault(dst, []).append(src)

            coord_cache: dict[str, tuple[float, float]] = {
                nid: (row[3], row[4]) for nid, row in existing_nodes.items()
            }

            # Step 4: update existing nodes (coordinates never change).
            for nid in sorted(existing_nodes):
                new_kind, new_label, new_meta = norm_nodes[nid]
                old_kind, old_label, old_meta, ox, oy = existing_nodes[nid]
                if (new_kind, new_label, new_meta) != (old_kind, old_label, old_meta):
                    self._conn.execute(
                        "UPDATE nodes SET kind = ?, label = ?, meta_json = ? WHERE node_id = ?",
                        (new_kind, new_label, new_meta, nid),
                    )
                    mark_coords(ox, oy)
                    nodes_updated += 1

            # Step 5: place and insert new nodes in deterministic node_id order.
            for nid in sorted(norm_nodes):
                if nid in existing_nodes:
                    continue
                kind, label, meta_json = norm_nodes[nid]
                sx, sy = _sector_anchor(kind)

                neighbor_coords: list[tuple[float, float]] = []
                for nb in sorted(set(batch_adj.get(nid, ()))):
                    pos = coord_cache.get(nb)
                    if pos is None:
                        nb_row = self._conn.execute(
                            "SELECT x, y FROM nodes WHERE node_id = ?",
                            (nb,),
                        ).fetchone()
                        if nb_row is not None:
                            pos = (nb_row[0], nb_row[1])
                            coord_cache[nb] = pos
                    if pos is not None:
                        neighbor_coords.append(pos)

                if neighbor_coords:
                    cx = sum(p[0] for p in neighbor_coords) / len(neighbor_coords)
                    cy = sum(p[1] for p in neighbor_coords) / len(neighbor_coords)
                    ax = 0.72 * cx + 0.28 * sx
                    ay = 0.72 * cy + 0.28 * sy
                    dx, dy = _disk_offset("jitter_nb", nid, 0.045)
                else:
                    ax, ay = sx, sy
                    dx, dy = _disk_offset("jitter_iso", nid, 0.16)

                px, py, coll_cell = self._resolve_collision(nid, ax + dx, ay + dy)
                prio = _node_priority(nid)
                self._conn.execute(
                    """
                    INSERT INTO nodes (node_id, kind, label, meta_json, x, y, priority, coll_cell)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (nid, kind, label, meta_json, px, py, prio, coll_cell),
                )
                coord_cache[nid] = (px, py)

                for z, tk, tx, ty in self._tile_set_for_point(px, py):
                    self._conn.execute(
                        "INSERT INTO tile_nodes (z, tile_key, priority, node_id) VALUES (?, ?, ?, ?)",
                        (z, tk, prio, nid),
                    )
                    at_row = self._conn.execute(
                        "SELECT node_count FROM active_tiles WHERE z = ? AND tile_key = ?",
                        (z, tk),
                    ).fetchone()
                    if at_row is None:
                        self._conn.execute(
                            """
                            INSERT INTO active_tiles (z, tile_key, x, y, node_count, content_sha256)
                            VALUES (?, ?, ?, ?, 1, NULL)
                            """,
                            (z, tk, tx, ty),
                        )
                        total_tiles += 1
                    else:
                        self._conn.execute(
                            "UPDATE active_tiles SET node_count = ? WHERE z = ? AND tile_key = ?",
                            (at_row[0] + 1, z, tk),
                        )
                    dirty[(z, tx, ty)] = tk

                nodes_added += 1
                total_nodes += 1
            place_ms = (time.perf_counter() - t_place_start) * 1000.0

            # Step 6: validate and upsert edges.
            for eid in sorted(norm_edges):
                src, dst, kind, weight, meta_json = norm_edges[eid]
                for endpoint in (src, dst):
                    if endpoint not in coord_cache:
                        ep_row = self._conn.execute(
                            "SELECT x, y FROM nodes WHERE node_id = ?",
                            (endpoint,),
                        ).fetchone()
                        if ep_row is None:
                            raise ValueError(f"edge {eid!r} references missing node {endpoint!r}")
                        coord_cache[endpoint] = (ep_row[0], ep_row[1])

                old_edge = self._conn.execute(
                    "SELECT source_id, target_id, kind, weight, meta_json FROM edges WHERE edge_id = ?",
                    (eid,),
                ).fetchone()
                if old_edge is None:
                    self._conn.execute(
                        """
                        INSERT INTO edges (edge_id, source_id, target_id, kind, weight, meta_json)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (eid, src, dst, kind, weight, meta_json),
                    )
                    edges_upserted += 1
                    total_edges += 1
                    mark_coords(*coord_cache[src])
                    mark_coords(*coord_cache[dst])
                elif old_edge != (src, dst, kind, weight, meta_json):
                    # Mark both old and new endpoint tiles dirty when an edge moves endpoints.
                    for old_ep in (old_edge[0], old_edge[1]):
                        if old_ep not in coord_cache:
                            oe_row = self._conn.execute(
                                "SELECT x, y FROM nodes WHERE node_id = ?",
                                (old_ep,),
                            ).fetchone()
                            if oe_row is not None:
                                coord_cache[old_ep] = (oe_row[0], oe_row[1])
                        if old_ep in coord_cache:
                            mark_coords(*coord_cache[old_ep])
                    self._conn.execute(
                        """
                        UPDATE edges
                        SET source_id = ?, target_id = ?, kind = ?, weight = ?, meta_json = ?
                        WHERE edge_id = ?
                        """,
                        (src, dst, kind, weight, meta_json, eid),
                    )
                    edges_upserted += 1
                    mark_coords(*coord_cache[src])
                    mark_coords(*coord_cache[dst])

            if dirty:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO pending_tiles (z, tile_key, x, y) VALUES (?, ?, ?, ?)",
                    [(z, tk, tx, ty) for (z, tx, ty), tk in dirty.items()],
                )

            self._conn.executemany(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                [
                    ("last_batch_id", str(batch_id)),
                    ("total_nodes", str(total_nodes)),
                    ("total_edges", str(total_edges)),
                    ("total_tiles", str(total_tiles)),
                ],
            )
            self._conn.execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        db_ms = (time.perf_counter() - t_db_start) * 1000.0

        # Step 7: drain pending_tiles atomically (includes this batch plus any prior crash leftovers).
        t_tile_start = time.perf_counter()
        dirty_coords = tuple(sorted(dirty))
        tiles_written, tiles_deleted = self.reconcile_pending_tiles()
        tile_ms = (time.perf_counter() - t_tile_start) * 1000.0
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0

        return LayoutBatchResult(
            batch_id=batch_id,
            nodes_added=nodes_added,
            nodes_updated=nodes_updated,
            nodes_deleted=nodes_deleted,
            edges_upserted=edges_upserted,
            edges_deleted=edges_deleted,
            dirty_tiles=len(dirty_coords),
            tiles_written=tiles_written,
            tiles_deleted=tiles_deleted,
            total_tiles=total_tiles,
            total_nodes=total_nodes,
            total_edges=total_edges,
            elapsed_ms=elapsed_ms,
            place_ms=place_ms,
            db_ms=db_ms,
            tile_ms=tile_ms,
            dirty_tile_coords=dirty_coords,
        )
