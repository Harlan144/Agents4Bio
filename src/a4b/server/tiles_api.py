"""Read-only SQLite query helpers for dynamic `/api/v1/tiles/*` routes (KAN-395H).

Reads strictly from a checkpointed KAN-395F `TiledMapLayoutStore` SQLite
database (`map_layout.sqlite`) using immutable read-only mode and a SQLite
progress-handler timeout guard.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from a4b._sqlite import sqlite3
from a4b.server.entity_disease_api import DatabaseUnavailableError
from a4b.server.fts import (
    PROGRESS_HANDLER_STEPS,
    QUERY_TIMEOUT_SECONDS,
    InvalidQueryError,
    QueryTimeoutError,
    assert_no_quote_fields,
    open_ro_immutable,
    run_with_progress_timeout,
)
from a4b.tiled_map_layout import (
    MAX_ALLOWED_ZOOM,
    SCHEMA_VERSION,
    _IN_CHUNK_SIZE,
    _canonical_json_bytes,
    _morton_encode,
    _tile_bounds,
)

TILES_DB_FILENAME = "map_layout.sqlite"

REQUIRED_TILES_TABLES: frozenset[str] = frozenset(
    {"meta", "nodes", "edges", "tile_nodes", "active_tiles", "pending_tiles"}
)
REQUIRED_META_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "max_zoom",
        "overview_node_cap",
        "overview_edge_cap",
        "leaf_node_cap",
        "leaf_edge_cap",
        "last_batch_id",
        "total_nodes",
        "total_edges",
        "total_tiles",
    }
)

_NONNEG_INT_RE = re.compile(r"^(?:0|[1-9][0-9]{0,9})$")
_HEX_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class TilesDatabaseNotFoundError(FileNotFoundError):
    """Raised when the configured tiles SQLite database does not exist (HTTP 404)."""


class TilesPolicyError(RuntimeError):
    """Raised when a tile payload violates API field policy (e.g. forbidden quote fields)."""


def _open_tiles_db(db_path: Path) -> sqlite3.Connection:
    if db_path.is_symlink():
        raise DatabaseUnavailableError("tiles database unavailable")
    if not db_path.exists():
        raise TilesDatabaseNotFoundError("tiles database not found")
    if not db_path.is_file():
        raise DatabaseUnavailableError("tiles database unavailable")
    try:
        return open_ro_immutable(db_path)
    except FileNotFoundError as exc:
        raise TilesDatabaseNotFoundError("tiles database not found") from exc
    except (OSError, sqlite3.Error) as exc:
        raise DatabaseUnavailableError("tiles database unavailable") from exc


def _parse_nonneg_int(raw: str | int, field: str) -> int:
    if isinstance(raw, bool):
        raise InvalidQueryError(f"invalid tile {field}")
    if isinstance(raw, int):
        if raw < 0:
            raise InvalidQueryError(f"tile {field} must be a non-negative integer")
        return raw
    if not isinstance(raw, str) or not _NONNEG_INT_RE.fullmatch(raw):
        raise InvalidQueryError(f"tile {field} must be a non-negative integer")
    return int(raw)


def _load_layout_meta(conn: sqlite3.Connection) -> dict[str, Any]:
    tables = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    }
    if not REQUIRED_TILES_TABLES.issubset(tables):
        raise DatabaseUnavailableError("tiles database unavailable")

    raw_meta = {
        str(row[0]): str(row[1])
        for row in conn.execute("SELECT key, value FROM meta").fetchall()
    }
    if not REQUIRED_META_KEYS.issubset(raw_meta):
        raise DatabaseUnavailableError("tiles database unavailable")

    schema_version = raw_meta["schema_version"]
    if schema_version != SCHEMA_VERSION:
        raise DatabaseUnavailableError("tiles database unavailable")

    max_zoom = int(raw_meta["max_zoom"])
    if not (0 <= max_zoom <= MAX_ALLOWED_ZOOM):
        raise DatabaseUnavailableError("tiles database unavailable")

    overview_node_cap = int(raw_meta["overview_node_cap"])
    overview_edge_cap = int(raw_meta["overview_edge_cap"])
    leaf_node_cap = int(raw_meta["leaf_node_cap"])
    leaf_edge_cap = int(raw_meta["leaf_edge_cap"])
    if min(overview_node_cap, overview_edge_cap, leaf_node_cap, leaf_edge_cap) < 1:
        raise DatabaseUnavailableError("tiles database unavailable")

    last_batch_id = int(raw_meta["last_batch_id"])
    total_nodes = int(raw_meta["total_nodes"])
    total_edges = int(raw_meta["total_edges"])
    total_tiles = int(raw_meta["total_tiles"])
    if min(last_batch_id, total_nodes, total_edges, total_tiles) < 0:
        raise DatabaseUnavailableError("tiles database unavailable")

    return {
        "schema_version": schema_version,
        "max_zoom": max_zoom,
        "last_batch_id": last_batch_id,
        "caps": {
            "overview_node_cap": overview_node_cap,
            "overview_edge_cap": overview_edge_cap,
            "leaf_node_cap": leaf_node_cap,
            "leaf_edge_cap": leaf_edge_cap,
        },
        "counts": {
            "nodes": total_nodes,
            "edges": total_edges,
            "tiles": total_tiles,
        },
    }


def _validate_tile_params(z: str | int, x: str | int, y: str | int, max_zoom: int) -> tuple[int, int, int]:
    zv = _parse_nonneg_int(z, "z")
    xv = _parse_nonneg_int(x, "x")
    yv = _parse_nonneg_int(y, "y")
    if zv > max_zoom:
        raise InvalidQueryError(f"tile z out of range [0, {max_zoom}]")
    span = 1 << zv
    if xv >= span or yv >= span:
        raise InvalidQueryError(f"tile ({zv}, {xv}, {yv}) out of range for zoom {zv} (0..{span - 1})")
    return zv, xv, yv


def _build_tile_payload_ro(
    conn: sqlite3.Connection,
    meta: dict[str, Any],
    z: int,
    tile_key: int,
    tx: int,
    ty: int,
    node_count_total: int,
) -> dict[str, Any]:
    caps = meta["caps"]
    is_overview = z < meta["max_zoom"]
    node_cap = caps["overview_node_cap"] if is_overview else caps["leaf_node_cap"]
    edge_cap = caps["overview_edge_cap"] if is_overview else caps["leaf_edge_cap"]

    rows = conn.execute(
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
    for row in rows:
        nid, kind, label, meta_json, nx, ny = row[0], row[1], row[2], row[3], row[4], row[5]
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
        edge_rows = conn.execute(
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
        for row in edge_rows:
            eid, src, dst, kind, weight, meta_json = row[0], row[1], row[2], row[3], row[4], row[5]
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
        "schema_version": meta["schema_version"],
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


def _check_no_quote_fields(payload: dict[str, Any]) -> None:
    try:
        assert_no_quote_fields(payload)
    except ValueError as exc:
        raise TilesPolicyError(str(exc)) from exc


def get_tiles_meta(
    db_path: Path,
    *,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> tuple[str, bytes]:
    """Read tile layout metadata and return `(etag, canonical_json_bytes)`."""
    conn = _open_tiles_db(db_path)
    try:
        def _read() -> tuple[str, bytes]:
            payload = _load_layout_meta(conn)
            _check_no_quote_fields(payload)
            body = _canonical_json_bytes(payload)
            digest = hashlib.sha256(body).hexdigest()
            return f'"a4b-tiles-meta-{digest}"', body

        try:
            return run_with_progress_timeout(
                conn,
                _read,
                timeout_seconds=timeout_seconds,
                steps=progress_steps,
            )
        except (InvalidQueryError, QueryTimeoutError, DatabaseUnavailableError, TilesPolicyError):
            raise
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise DatabaseUnavailableError("tiles database unavailable") from exc
    finally:
        conn.close()


def get_tile(
    db_path: Path,
    z: str | int,
    x: str | int,
    y: str | int,
    *,
    if_none_match: str | None = None,
    etag_matcher: Any = None,
    timeout_seconds: float = QUERY_TIMEOUT_SECONDS,
    progress_steps: int = PROGRESS_HANDLER_STEPS,
) -> tuple[str, bytes | None] | None:
    """Read a tile from `map_layout.sqlite`.

    Returns `None` when the tile is absent from `active_tiles`, `(etag, None)`
    when `if_none_match` matches the stored `content_sha256` ETag, or
    `(etag, canonical_json_bytes)` on a cache miss.
    """
    conn = _open_tiles_db(db_path)
    try:
        def _read() -> tuple[str, bytes | None] | None:
            meta = _load_layout_meta(conn)
            zv, xv, yv = _validate_tile_params(z, x, y, meta["max_zoom"])
            tile_key = _morton_encode(xv, yv)
            at_row = conn.execute(
                "SELECT node_count, content_sha256 FROM active_tiles WHERE z = ? AND tile_key = ?",
                (zv, tile_key),
            ).fetchone()
            if at_row is None:
                return None

            node_count_total = int(at_row[0])
            raw_sha = at_row[1]
            stored_sha = (
                raw_sha.lower()
                if isinstance(raw_sha, str) and _HEX_SHA256_RE.fullmatch(raw_sha)
                else None
            )
            if stored_sha is not None and if_none_match and etag_matcher is not None:
                stored_etag = f'"a4b-tile-{stored_sha}"'
                if etag_matcher(if_none_match, stored_etag):
                    return stored_etag, None

            payload = _build_tile_payload_ro(conn, meta, zv, tile_key, xv, yv, node_count_total)
            _check_no_quote_fields(payload)
            body = _canonical_json_bytes(payload)
            sha = stored_sha if stored_sha is not None else hashlib.sha256(body).hexdigest()
            return f'"a4b-tile-{sha}"', body

        try:
            return run_with_progress_timeout(
                conn,
                _read,
                timeout_seconds=timeout_seconds,
                steps=progress_steps,
            )
        except (InvalidQueryError, QueryTimeoutError, DatabaseUnavailableError, TilesPolicyError):
            raise
        except (sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            raise DatabaseUnavailableError("tiles database unavailable") from exc
    finally:
        conn.close()


__all__ = [
    "REQUIRED_META_KEYS",
    "REQUIRED_TILES_TABLES",
    "TILES_DB_FILENAME",
    "TilesDatabaseNotFoundError",
    "TilesPolicyError",
    "get_tile",
    "get_tiles_meta",
]
