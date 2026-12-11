"""Deterministic 2D biological claims network layout and compact JSON payload builder."""

from __future__ import annotations

import collections
import heapq
import importlib.util
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable


def _get_node_id_validator() -> Callable[[str | None], bool] | None:
    mod = sys.modules.get("a4b.server.node_ids")
    if mod is not None and hasattr(mod, "is_valid_node_id"):
        return mod.is_valid_node_id
    path = Path(__file__).resolve().parents[1] / "src" / "a4b" / "server" / "node_ids.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location("a4b.server.node_ids", path)
        if spec is not None and spec.loader is not None:
            loaded = importlib.util.module_from_spec(spec)
            sys.modules["a4b.server.node_ids"] = loaded
            spec.loader.exec_module(loaded)
            return loaded.is_valid_node_id
    return None

MAP_NETWORK_SCHEMA_VERSION = 1
MAP_NETWORK_MAX_NODES = 1500
MAP_NETWORK_MAX_LINKS = 4000
MAP_NETWORK_SAMPLE_PAPERS = 3
MAP_SEARCH_INDEX_CAP = 20000
MAP_SEARCH_PAPERS_PER_LINK = 10
MAP_SEARCH_DATASETS_PER_PAPER = 3
MAP_SEARCH_CLAIMS_PER_PAPER = 5
MAP_NETWORK_MAX_BYTES = 20_000_000
MAP_LINKS_MAX_BYTES = 50_000_000

_GOLDEN_ANGLE = math.pi * (3.0 - math.sqrt(5.0))
_DIR_CODES = {
    "increase": 0,
    "decrease": 1,
    "null": 2,
    "absent": 4,
}


def _direction_code(link: dict[str, Any]) -> int:
    if not link.get("directions_agree"):
        return 3
    dirs = link.get("directions") or []
    if not dirs:
        return 3
    return _DIR_CODES.get(str(dirs[0]), 3)


def _node_select_key(nid: str, nd: dict[str, Any], deg: int, in_edge: bool) -> tuple[Any, ...]:
    n_papers = int(nd.get("n_papers") or 0)
    n_claims = int(nd.get("n_claims") or 0)
    has_reg = 1 if nd.get("has_registry_id") else 0
    return (
        -(1 if in_edge else 0),
        -(1 if n_papers >= 2 else 0),
        -n_papers,
        -has_reg,
        -deg,
        -n_claims,
        nid,
    )


def _link_select_key(lk: dict[str, Any], deg_by_node: dict[str, int]) -> tuple[Any, ...]:
    is_edge = lk.get("status") == "edge"
    n_papers = int(lk.get("n_papers") or 0)
    n_claims = int(lk.get("n_claims") or 0)
    src = str(lk["source"])
    tgt = str(lk["target"])
    return (
        0 if is_edge else 1,
        -n_papers,
        -n_claims,
        -(deg_by_node.get(src, 0) + deg_by_node.get(tgt, 0)),
        str(lk.get("key") or ""),
    )


def _initial_component_coords(comp: list[int], adj: list[list[int]]) -> tuple[list[float], list[float]]:
    n = len(comp)
    pos_in_comp = {u: i for i, u in enumerate(comp)}
    root = max(comp, key=lambda u: (len(adj[u]), -u))

    dist = [-1] * n
    order: list[int] = []
    q: collections.deque[int] = collections.deque()
    r_pos = pos_in_comp[root]
    dist[r_pos] = 0
    q.append(root)
    while q:
        u = q.popleft()
        order.append(u)
        du = dist[pos_in_comp[u]]
        for v in sorted(adj[u]):
            vp = pos_in_comp.get(v)
            if vp is not None and dist[vp] == -1:
                dist[vp] = du + 1
                q.append(v)

    xs = [0.0] * n
    ys = [0.0] * n
    ring_counts: dict[int, int] = collections.Counter(dist)
    seen_in_ring: dict[int, int] = collections.Counter()
    for rank, u in enumerate(order):
        pi = pos_in_comp[u]
        d = dist[pi]
        if d == 0:
            xs[pi] = 0.0
            ys[pi] = 0.0
            continue
        cnt = max(1, ring_counts[d])
        slot = seen_in_ring[d]
        seen_in_ring[d] = slot + 1
        angle = (2.0 * math.pi * slot) / cnt + d * _GOLDEN_ANGLE
        radius = max(38.0 * d, (cnt * 18.0) / (2.0 * math.pi)) + (slot % 3) * 5.0 + 0.02 * rank
        xs[pi] = radius * math.cos(angle)
        ys[pi] = radius * math.sin(angle)
    return xs, ys


def _layout_component(comp: list[int], adj: list[list[int]]) -> list[tuple[float, float]]:
    n = len(comp)
    if n == 0:
        return []
    if n == 1:
        return [(0.0, 0.0)]
    if n == 2:
        return [(-18.0, 0.0), (18.0, 0.0)]

    pos_in_comp = {u: i for i, u in enumerate(comp)}
    local_edges: list[tuple[int, int]] = []
    for i, u in enumerate(comp):
        for v in adj[u]:
            j = pos_in_comp.get(v)
            if j is not None and i < j:
                local_edges.append((i, j))

    xs, ys = _initial_component_coords(comp, adj)
    k = max(28.0, 42.0 * (1.0 + 0.12 * math.log1p(n)))
    k2 = k * k
    cell_size = 1.25 * k
    cutoff2 = cell_size * cell_size
    n_iters = 70 if n <= 150 else (45 if n <= 400 else 30)
    t_start = max(36.0, k * 1.4)

    for step in range(n_iters):
        temp = t_start * (1.0 - step / n_iters) + 0.5
        dx = [0.0] * n
        dy = [0.0] * n

        if n <= 90:
            for i in range(n):
                xi, yi = xs[i], ys[i]
                for j in range(i + 1, n):
                    rx = xi - xs[j]
                    ry = yi - ys[j]
                    d2 = rx * rx + ry * ry
                    if d2 < 1e-4:
                        ang = ((i * 73 + j * 37) % 360) * (math.pi / 180.0)
                        rx = 0.5 * math.cos(ang)
                        ry = 0.5 * math.sin(ang)
                        d2 = 0.25
                    if d2 > cutoff2 * 4.0:
                        continue
                    f = k2 / d2
                    fx = rx * f
                    fy = ry * f
                    dx[i] += fx
                    dy[i] += fy
                    dx[j] -= fx
                    dy[j] -= fy
        else:
            grid: dict[tuple[int, int], list[int]] = collections.defaultdict(list)
            for i in range(n):
                gx = int(math.floor(xs[i] / cell_size))
                gy = int(math.floor(ys[i] / cell_size))
                grid[(gx, gy)].append(i)
            for i in range(n):
                xi, yi = xs[i], ys[i]
                gx = int(math.floor(xi / cell_size))
                gy = int(math.floor(yi / cell_size))
                for nx in (gx - 1, gx, gx + 1):
                    for ny in (gy - 1, gy, gy + 1):
                        bucket = grid.get((nx, ny))
                        if not bucket:
                            continue
                        stride = max(1, len(bucket) // 24)
                        for j in bucket[::stride]:
                            if j <= i:
                                continue
                            rx = xi - xs[j]
                            ry = yi - ys[j]
                            d2 = rx * rx + ry * ry
                            if d2 < 1e-4:
                                ang = ((i * 73 + j * 37) % 360) * (math.pi / 180.0)
                                rx = 0.5 * math.cos(ang)
                                ry = 0.5 * math.sin(ang)
                                d2 = 0.25
                            elif d2 > cutoff2:
                                continue
                            f = (k2 * stride) / d2
                            fx = rx * f
                            fy = ry * f
                            dx[i] += fx
                            dy[i] += fy
                            dx[j] -= fx
                            dy[j] -= fy

        for i, j in local_edges:
            ax = xs[i] - xs[j]
            ay = ys[i] - ys[j]
            d = math.hypot(ax, ay)
            if d > 1e-6:
                f = (d * d) / k / d
                fx = ax * f
                fy = ay * f
                dx[i] -= fx
                dy[i] -= fy
                dx[j] += fx
                dy[j] += fy

        # Gentle centering gravity keeps disconnected sub-branches compact
        for i in range(n):
            dx[i] -= xs[i] * 0.045
            dy[i] -= ys[i] * 0.045
            disp = math.hypot(dx[i], dy[i])
            if disp > 1e-6:
                step_d = min(disp, temp)
                xs[i] += (dx[i] / disp) * step_d
                ys[i] += (dy[i] / disp) * step_d

    return list(zip(xs, ys))


def _pack_components(
    components: list[list[int]],
    comp_coords: list[list[tuple[float, float]]],
) -> dict[int, tuple[float, float]]:
    if not components:
        return {}

    aabb_gap = 2.5
    centered_list: list[list[tuple[float, float]]] = []
    radii: list[float] = []
    local_boxes: list[tuple[float, float, float, float]] = []
    extents: list[float] = []
    for comp, local_pts in zip(components, comp_coords):
        n = len(comp)
        cx = sum(x for x, _ in local_pts) / n
        cy = sum(y for _, y in local_pts) / n
        centered = [(x - cx, y - cy) for x, y in local_pts]
        pad = 8.0 if n <= 3 else (12.0 if n <= 10 else 18.0)
        rad = max((math.hypot(x, y) for x, y in centered), default=0.0) + pad
        lx0 = min(x for x, _ in centered)
        lx1 = max(x for x, _ in centered)
        ly0 = min(y for _, y in centered)
        ly1 = max(y for _, y in centered)
        box_r = math.hypot(max(abs(lx0), abs(lx1)) + aabb_gap, max(abs(ly0), abs(ly1)) + aabb_gap)
        centered_list.append(centered)
        radii.append(rad)
        local_boxes.append((lx0, lx1, ly0, ly1))
        extents.append(max(rad, box_r))

    # Place largest component centered at (0, 0) and orbit smaller components
    # along a deterministic golden-angle spiral with spatial-hashed circle + AABB non-overlap.
    level_grids: dict[int, dict[tuple[int, int], list[tuple[float, float, float, float, float, float, float]]]] = {}
    level_items: dict[int, list[tuple[float, float, float, float, float, float, float]]] = {}
    active_levels: list[tuple[int, float]] = []
    out: dict[int, tuple[float, float]] = {}

    circle_pad = 0.35

    def _fits(px: float, py: float, rad: float, lx0: float, lx1: float, ly0: float, ly1: float) -> bool:
        ax0 = px + lx0 - aabb_gap
        ax1 = px + lx1 + aabb_gap
        ay0 = py + ly0 - aabb_gap
        ay1 = py + ly1 + aabb_gap
        for lvl, cell in active_levels:
            items = level_items[lvl]
            reach = rad + 0.5 * cell + circle_pad + 1e-6
            gx0 = math.floor((px - reach) / cell)
            gx1 = math.floor((px + reach) / cell)
            gy0 = math.floor((py - reach) / cell)
            gy1 = math.floor((py + reach) / cell)
            if (gx1 - gx0 + 1) * (gy1 - gy0 + 1) > len(items):
                cand_lists: Any = (items,)
            else:
                grid = level_grids[lvl]
                cand_lists = (
                    grid[(gx, gy)]
                    for gx in range(gx0, gx1 + 1)
                    for gy in range(gy0, gy1 + 1)
                    if (gx, gy) in grid
                )
            for bucket in cand_lists:
                for ox, oy, orad, ox0, ox1, oy0, oy1 in bucket:
                    dx = px - ox
                    dy = py - oy
                    min_d = rad + orad + circle_pad
                    if dx * dx + dy * dy < min_d * min_d:
                        return False
                    if not (ax1 < ox0 or ox1 < ax0 or ay1 < oy0 or oy1 < ay0):
                        return False
        return True

    def _register(px: float, py: float, rad: float, lx0: float, lx1: float, ly0: float, ly1: float) -> None:
        entry = (px, py, rad, px + lx0, px + lx1, py + ly0, py + ly1)
        lvl = max(6, math.ceil(math.log2(max(64.0, 2.0 * rad))))
        if lvl not in level_grids:
            level_grids[lvl] = {}
            level_items[lvl] = []
            active_levels.append((lvl, float(1 << lvl)))
        cell = float(1 << lvl)
        key = (math.floor(px / cell), math.floor(py / cell))
        level_grids[lvl].setdefault(key, []).append(entry)
        level_items[lvl].append(entry)

    filled_area = 0.0
    max_outer_r = 0.0
    cursor_r = 0.0
    cursor_theta = 0.0
    cursor_rad = 0.0
    for idx, (comp, centered, rad, (lx0, lx1, ly0, ly1), extent) in enumerate(
        zip(components, centered_list, radii, local_boxes, extents)
    ):
        if idx == 0:
            px, py = 0.0, 0.0
        else:
            if cursor_r > 0.0 and 0.75 * cursor_rad <= rad <= cursor_rad + 1e-6:
                r_cur = max(radii[0] + rad, cursor_r)
                theta = cursor_theta
            else:
                r_cur = max(radii[0] + rad, 1.05 * math.sqrt(filled_area / math.pi))
                theta = idx * _GOLDEN_ANGLE
            radial_step = max(10.0, 0.70 * rad)
            arc = max(16.0, 0.85 * rad)
            placed_ok = False
            for _ in range(4000):
                cand_x = r_cur * math.cos(theta)
                cand_y = r_cur * math.sin(theta)
                if _fits(cand_x, cand_y, rad, lx0, lx1, ly0, ly1):
                    px, py = cand_x, cand_y
                    placed_ok = True
                    break
                d_theta = min(0.55, arc / max(r_cur, 20.0))
                theta += d_theta
                r_cur += radial_step * (d_theta / (2.0 * math.pi))
            if not placed_ok:
                r_cur = max(r_cur, max_outer_r + extent + 1.0)
                for _ in range(1024):
                    cand_x = r_cur * math.cos(theta)
                    cand_y = r_cur * math.sin(theta)
                    if _fits(cand_x, cand_y, rad, lx0, lx1, ly0, ly1):
                        px, py = cand_x, cand_y
                        placed_ok = True
                        break
                    theta += _GOLDEN_ANGLE
                    r_cur += max(10.0, 0.5 * rad)
                if not placed_ok:
                    raise RuntimeError(f"failed to place component {idx} without overlap")
            cursor_r = math.hypot(px, py)
            cursor_theta = theta + min(0.55, arc / max(max(cursor_r, r_cur), 20.0))
            cursor_rad = rad
        _register(px, py, rad, lx0, lx1, ly0, ly1)
        max_outer_r = max(max_outer_r, math.hypot(px, py) + extent)
        filled_area += math.pi * rad * rad
        for u, (lx, ly) in zip(comp, centered):
            out[u] = (px + lx, py + ly)

    centered_out: dict[int, tuple[float, float]] = {}
    for u, (x, y) in out.items():
        rx = round(x, 1)
        ry = round(y, 1)
        if not (math.isfinite(rx) and math.isfinite(ry)):
            raise ValueError(f"non-finite network coordinate computed for node index {u}")
        centered_out[u] = (rx, ry)
    return centered_out


def _select_connected_nodes(
    connected_ids: set[str],
    nodes_by_id: dict[str, dict[str, Any]],
    deg_full: dict[str, int],
    edge_nodes: set[str],
    raw_links: list[dict[str, Any]],
    max_nodes: int,
) -> set[str]:
    """Select up to `max_nodes` deterministically while expanding along dense links."""
    if len(connected_ids) <= max_nodes:
        return set(connected_ids)

    base_key = {
        nid: _node_select_key(nid, nodes_by_id[nid], deg_full[nid], nid in edge_nodes)
        for nid in connected_ids
    }
    adj_sets: dict[str, set[str]] = collections.defaultdict(set)
    for lk in raw_links:
        src = str(lk["source"])
        tgt = str(lk["target"])
        if src != tgt and src in connected_ids and tgt in connected_ids:
            adj_sets[src].add(tgt)
            adj_sets[tgt].add(src)
    adj = {nid: sorted(neighs) for nid, neighs in adj_sets.items()}

    in_deg: dict[str, int] = collections.Counter()
    heap: list[tuple[int, tuple[Any, ...], str]] = [(0, base_key[nid], nid) for nid in sorted(connected_ids)]
    heapq.heapify(heap)

    selected: set[str] = set()
    while len(selected) < max_nodes and heap:
        neg_in, _bkey, nid = heapq.heappop(heap)
        if nid in selected or -neg_in != in_deg[nid]:
            continue
        selected.add(nid)
        for nb in adj.get(nid, ()):
            if nb not in selected:
                in_deg[nb] += 1
                heapq.heappush(heap, (-in_deg[nb], base_key[nb], nb))
    return selected


def _get_postprocess_fn(repo_root: Path | None = None) -> Any:
    mod = sys.modules.get("a4b.map_postprocess")
    if mod is not None and hasattr(mod, "postprocess_claims_map"):
        return mod.postprocess_claims_map
    try:
        from a4b.map_postprocess import postprocess_claims_map
        return postprocess_claims_map
    except ImportError:
        pass
    base = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[1]
    path = base / "src" / "a4b" / "map_postprocess.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location("a4b.map_postprocess", path)
        if spec is not None and spec.loader is not None:
            loaded = importlib.util.module_from_spec(spec)
            sys.modules["a4b.map_postprocess"] = loaded
            spec.loader.exec_module(loaded)
            return loaded.postprocess_claims_map
    raise ImportError("unable to locate a4b.map_postprocess.postprocess_claims_map")


def _build_map_network_payload_with_trace(
    cm: dict[str, Any],
    *,
    max_nodes: int = MAP_NETWORK_MAX_NODES,
    max_links: int = MAP_NETWORK_MAX_LINKS,
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """Build deterministic compact graph JSON payload (`map/graph.json`) from validated `claims_map.json`."""
    if max_nodes <= 0 or max_links <= 0:
        raise ValueError("max_nodes and max_links must be positive")

    raw_nodes = cm.get("nodes") or []
    raw_links = cm.get("links") or []
    nodes_by_id = {str(nd["id"]): nd for nd in raw_nodes}

    deg_full: dict[str, int] = collections.Counter()
    connected_ids: set[str] = set()
    edge_nodes: set[str] = set()
    for lk in raw_links:
        src = str(lk["source"])
        tgt = str(lk["target"])
        if src in nodes_by_id and tgt in nodes_by_id:
            deg_full.setdefault(src, 0)
            deg_full.setdefault(tgt, 0)
            if int(lk.get("n_claims") or 0) > 0:
                deg_full[src] += 1
                deg_full[tgt] += 1
            connected_ids.add(src)
            connected_ids.add(tgt)
            if lk.get("status") == "edge":
                edge_nodes.add(src)
                edge_nodes.add(tgt)

    if not connected_ids or not raw_links:
        empty = {
            "v": MAP_NETWORK_SCHEMA_VERSION,
            "meta": {
                "total_nodes": len(raw_nodes),
                "total_links": len(raw_links),
                "shown_nodes": 0,
                "shown_links": 0,
                "components": 0,
                "multi_paper_nodes": 0,
                "edges_2plus": 0,
                "truncated": False,
            },
            "nodes": [],
            "links": [],
            "papers": [],
        }
        return empty, [], []

    selected_ids = _select_connected_nodes(connected_ids, nodes_by_id, deg_full, edge_nodes, raw_links, max_nodes)

    cand_links = [
        lk
        for lk in raw_links
        if str(lk["source"]) in selected_ids and str(lk["target"]) in selected_ids
    ]
    if len(cand_links) > max_links:
        cand_links = sorted(cand_links, key=lambda lk: _link_select_key(lk, deg_full))[:max_links]
    else:
        cand_links = sorted(cand_links, key=lambda lk: _link_select_key(lk, deg_full))

    active_deg: dict[str, int] = collections.Counter()
    for lk in cand_links:
        src_id = str(lk["source"])
        tgt_id = str(lk["target"])
        active_deg.setdefault(src_id, 0)
        active_deg.setdefault(tgt_id, 0)
        if int(lk.get("n_claims") or 0) > 0:
            active_deg[src_id] += 1
            active_deg[tgt_id] += 1

    active_nids = sorted(
        active_deg.keys(),
        key=lambda nid: (
            -(int(nodes_by_id[nid].get("n_papers") or 0)),
            -active_deg[nid],
            -(int(nodes_by_id[nid].get("n_claims") or 0)),
            str(nodes_by_id[nid].get("label") or "").lower(),
            nid,
        ),
    )
    idx_by_id = {nid: idx for idx, nid in enumerate(active_nids)}
    n_active = len(active_nids)

    adj: list[list[int]] = [[] for _ in range(n_active)]
    for lk in cand_links:
        u = idx_by_id[str(lk["source"])]
        v = idx_by_id[str(lk["target"])]
        if u != v:
            adj[u].append(v)
            adj[v].append(u)

    visited = [False] * n_active
    raw_comps: list[list[int]] = []
    for start in range(n_active):
        if visited[start]:
            continue
        comp: list[int] = []
        q: collections.deque[int] = collections.deque([start])
        visited[start] = True
        while q:
            u = q.popleft()
            comp.append(u)
            for v in adj[u]:
                if not visited[v]:
                    visited[v] = True
                    q.append(v)
        comp.sort()
        raw_comps.append(comp)

    raw_comps.sort(
        key=lambda comp: (
            -len(comp),
            -sum(int(nodes_by_id[active_nids[u]].get("n_papers") or 0) for u in comp),
            comp[0],
        )
    )
    comp_id_by_idx = [0] * n_active
    for cid, comp in enumerate(raw_comps):
        for u in comp:
            comp_id_by_idx[u] = cid

    comp_coords = [_layout_component(comp, adj) for comp in raw_comps]
    coords_by_idx = _pack_components(raw_comps, comp_coords)

    node_validator = _get_node_id_validator()
    node_rows: list[list[Any]] = []
    for idx, nid in enumerate(active_nids):
        nd = nodes_by_id[nid]
        has_reg = 1 if nd.get("has_registry_id") else 0
        key_val = str(nd.get("key") or "") if has_reg else ""
        api_nid = str(nid) if (has_reg and (node_validator is None or node_validator(str(nid)))) else ""
        px, py = coords_by_idx[idx]
        node_rows.append(
            [
                idx,
                str(nd.get("label") or ""),
                str(nd.get("kind") or "other"),
                key_val,
                has_reg,
                int(nd.get("n_papers") or 0),
                int(nd.get("n_claims") or 0),
                active_deg[nid],
                comp_id_by_idx[idx],
                px,
                py,
                api_nid,
            ]
        )

    link_rows: list[list[Any]] = []
    for lk in cand_links:
        u = idx_by_id[str(lk["source"])]
        v = idx_by_id[str(lk["target"])]
        status = 1 if lk.get("status") == "edge" else 0
        directed = 1 if lk.get("directed") else 0
        agree = 1 if lk.get("directions_agree", True) else 0
        rule_short = "datasets" if lk.get("independence_rule") == "different_datasets" else "papers"
        sample_papers = [str(p["paper_id"]) for p in (lk.get("papers") or [])[:MAP_NETWORK_SAMPLE_PAPERS]]
        link_rows.append(
            [
                u,
                v,
                status,
                directed,
                _direction_code(lk),
                agree,
                int(lk.get("n_papers") or 0),
                int(lk.get("n_claims") or 0),
                str(lk.get("predicate_family_label") or lk.get("predicate_family") or "relates to"),
                rule_short,
                sample_papers,
            ]
        )

    paper_nodes: dict[str, set[int]] = {}
    for lk in raw_links:
        u = idx_by_id.get(str(lk["source"]))
        v = idx_by_id.get(str(lk["target"]))
        if u is None and v is None:
            continue
        for p in lk.get("papers") or []:
            pid = str(p.get("paper_id") or "")
            if pid:
                pset = paper_nodes.setdefault(pid, set())
                if u is not None:
                    pset.add(u)
                if v is not None:
                    pset.add(v)
    paper_rows = [[pid, sorted(paper_nodes[pid])] for pid in sorted(paper_nodes)]

    payload = {
        "v": MAP_NETWORK_SCHEMA_VERSION,
        "meta": {
            "total_nodes": len(raw_nodes),
            "total_links": len(raw_links),
            "shown_nodes": len(node_rows),
            "shown_links": len(link_rows),
            "components": len(raw_comps),
            "multi_paper_nodes": sum(1 for row in node_rows if row[5] >= 2),
            "edges_2plus": sum(1 for row in link_rows if row[2] == 1),
            "truncated": len(node_rows) < len(connected_ids) or len(link_rows) < len(raw_links),
        },
        "nodes": node_rows,
        "links": link_rows,
        "papers": paper_rows,
    }
    return payload, active_nids, cand_links


def build_map_network_payload(
    cm: dict[str, Any],
    *,
    max_nodes: int = MAP_NETWORK_MAX_NODES,
    max_links: int = MAP_NETWORK_MAX_LINKS,
) -> dict[str, Any]:
    """Build deterministic compact graph JSON payload (`map/graph.json`) from validated `claims_map.json`."""
    payload, _, _ = _build_map_network_payload_with_trace(
        cm,
        max_nodes=max_nodes,
        max_links=max_links,
    )
    return payload


def build_layered_map_network_payloads(
    cm: dict[str, Any],
    *,
    reg: Any = None,
    repo_root: Path | None = None,
    max_nodes: int = MAP_NETWORK_MAX_NODES,
    max_links: int = MAP_NETWORK_MAX_LINKS,
    max_bytes: int = MAP_NETWORK_MAX_BYTES,
) -> dict[str, Any]:
    """Build additive L1 (`graph_gene.json`), L2 (`graph_bundles.json`), L2+ortholog, and `map_layers.json`."""
    postprocess_fn = _get_postprocess_fn(repo_root)
    pp = postprocess_fn(cm, reg=reg, repo_root=repo_root)

    layer_specs = (
        ("gene", "L1"),
        ("bundle", "L2"),
        ("bundle_ortholog", "L2_ortholog"),
    )
    graphs: dict[str, dict[str, Any]] = {}
    node_meta: dict[str, dict[str, Any]] = {}
    link_meta: dict[str, dict[str, Any]] = {}
    summary: dict[str, Any] = {
        "strict": {
            "node_count": len(cm.get("nodes") or []),
            "link_count": len(cm.get("links") or []),
            "edge_count": int((cm.get("counts") or {}).get("edge") or 0),
        }
    }

    cg_by_node: dict[str, str] = {}
    concept_groups_out: list[dict[str, Any]] = []
    for grp in pp["concept_groups"]["groups"]:
        gid = str(grp["group_id"])
        members_compact = [
            {
                "id": str(m["node_id"]),
                "kind": str(m["kind"]),
                "label": str(m["label"]),
                "np": int(m["n_papers"]),
                "nc": int(m["n_claims"]),
            }
            for m in grp["members"]
        ]
        concept_groups_out.append(
            {
                "id": gid,
                "label": str(grp["canonical_label"]),
                "members": members_compact,
            }
        )
        for m in grp["members"]:
            cg_by_node[str(m["node_id"])] = gid

    for ui_key, layer_name in layer_specs:
        layer_doc = pp["layers"][layer_name]
        layer_cm = {"nodes": layer_doc["nodes"], "links": layer_doc["links"]}
        payload, shown_nids, shown_links = _build_map_network_payload_with_trace(
            layer_cm,
            max_nodes=max_nodes,
            max_links=max_links,
        )
        validate_map_network_payload(payload, max_bytes=max_bytes)
        graphs[ui_key] = payload
        summary[ui_key] = layer_doc["stats"]

        nodes_by_id = {str(nd["id"]): nd for nd in layer_doc["nodes"]}
        n_meta: dict[str, Any] = {}
        for idx, nid in enumerate(shown_nids):
            nd = nodes_by_id.get(nid)
            if not nd:
                continue
            mods = nd.get("modalities") or []
            species = nd.get("species") or []
            mem_ids = nd.get("member_node_ids") or []
            cg_id = next((cg_by_node[mid] for mid in mem_ids if mid in cg_by_node), None)
            if mods or len(species) > 1 or len(mem_ids) > 1 or cg_id:
                rec_n: dict[str, Any] = {}
                if mods:
                    rec_n["mods"] = mods
                if species:
                    rec_n["species"] = species
                if len(mem_ids) > 1:
                    rec_n["n_members"] = len(mem_ids)
                if cg_id:
                    rec_n["cg"] = cg_id
                n_meta[str(idx)] = rec_n
        node_meta[ui_key] = n_meta

        l_meta: dict[str, Any] = {}
        for idx, lk in enumerate(shown_links):
            n_strict = int(lk.get("strict_link_count") or 1)
            has_se = bool(lk.get("has_strict_edge"))
            rec_l: dict[str, Any] = {
                "st": str(lk.get("bundle_status") or ""),
                "se": has_se,
                "n_strict": n_strict,
            }
            if has_se:
                rec_l["sep"] = int(lk.get("strict_edge_papers") or 0)
            if lk.get("cross_modality_consistent"):
                rec_l["cmc"] = True
            if lk.get("modality_discordant"):
                rec_l["md"] = True
            if lk.get("form_discordant"):
                rec_l["fd"] = True
            if lk.get("gene_modalities"):
                rec_l["mods"] = lk["gene_modalities"]
            if lk.get("species"):
                rec_l["species"] = lk["species"]
            if ui_key != "gene":
                rec_l["ca"] = str(lk.get("context_agreement") or "consistent_across_contexts")
            cd = lk.get("context_diff")
            if isinstance(cd, dict) and (
                ui_key != "gene"
                or n_strict > 1
                or lk.get("modality_discordant")
                or lk.get("form_discordant")
            ):
                cd_rows = cd.get("rows") or []
                if len(cd_rows) > 12:
                    rec_l["cd"] = {**cd, "rows": cd_rows[:12], "rows_total": len(cd_rows)}
                else:
                    rec_l["cd"] = cd
            l_meta[str(idx)] = rec_l
        link_meta[ui_key] = l_meta

    layers_payload = {
        "v": MAP_NETWORK_SCHEMA_VERSION,
        "summary": summary,
        "node_meta": node_meta,
        "link_meta": link_meta,
        "concept_groups": concept_groups_out,
    }
    _check_serialized_size(layers_payload, max_bytes, "map/map_layers.json")

    return {
        "graphs": graphs,
        "layers_payload": layers_payload,
        "postprocess": pp,
    }


_KNOWN_RAW_KINDS = frozenset(
    {
        "perturbation",
        "gene",
        "rna",
        "protein",
        "chemical",
        "disease",
        "anatomy",
        "cell_type",
        "phenotype",
        "organism",
        "complex",
        "variant",
        "cell_line",
        "exposure",
        "pathway_or_process",
        "cellular_component",
        "gene_set",
        "measured_outcome",
        "other",
    }
)
_MODALITY_DISPLAY = {"rna": "RNA", "protein": "protein"}
_UNDIRECTED_CLAIM_DIRECTIONS = {
    "increase": "positive correlation",
    "decrease": "negative correlation",
    "null": "no association",
}
_UNDIRECTED_LABEL_FALLBACKS = {
    "an increase": "positive correlation",
    "increase": "positive correlation",
    "a decrease": "negative correlation",
    "decrease": "negative correlation",
    "no change": "no association",
    "null": "no association",
}


def _node_modality_suffix(node_id: str) -> str:
    first, sep, rest = node_id.partition(":")
    if not sep:
        return ""
    if first in _KNOWN_RAW_KINDS:
        raw_kind, raw_key = first, rest
    else:
        raw_kind, sep2, raw_key = rest.partition(":")
        if not sep2:
            return ""
    if raw_kind in _MODALITY_DISPLAY:
        return _MODALITY_DISPLAY[raw_kind]
    if raw_kind == "perturbation":
        _, sp, target_part = raw_key.partition(" ")
        if sp and ":" in target_part:
            target_kind = target_part.split(":", 1)[0]
            if target_kind in _MODALITY_DISPLAY:
                return _MODALITY_DISPLAY[target_kind]
    return ""


def _claim_direction_text(cl: dict[str, Any], *, directed: bool) -> str:
    lbl = str(cl.get("direction_label") or "")
    if directed:
        return lbl
    raw = str(cl.get("direction") or "").strip()
    if raw in _UNDIRECTED_CLAIM_DIRECTIONS:
        return _UNDIRECTED_CLAIM_DIRECTIONS[raw]
    return _UNDIRECTED_LABEL_FALLBACKS.get(lbl.strip().lower(), lbl)


def build_map_links_payload(
    claims_map: dict[str, Any],
    *,
    format_context: Any,
    format_variant: Any,
    ind_rules: dict[str, str],
    sort_key_fn: Any,
    max_links: int = MAP_SEARCH_INDEX_CAP,
) -> dict[str, Any]:
    """Build compact JSON payload of all claims-map links (up to `max_links`) for full client-side search."""
    if max_links <= 0:
        raise ValueError("max_links must be positive")
    raw_nodes = claims_map.get("nodes") or []
    raw_links = claims_map.get("links") or []
    nodes_by_id = {str(nd["id"]): nd for nd in raw_nodes}

    ordered = sorted(raw_links, key=lambda lk: sort_key_fn(lk, nodes_by_id))
    selected = ordered[:max_links]

    pair_counts: dict[tuple[str, str, str], int] = {}
    for lk in selected:
        pk = (str(lk["source"]), str(lk.get("predicate_family") or ""), str(lk["target"]))
        pair_counts[pk] = pair_counts.get(pk, 0) + 1

    rows: list[dict[str, Any]] = []
    for lk in selected:
        src = nodes_by_id[str(lk["source"])]
        tgt = nodes_by_id[str(lk["target"])]
        directed = bool(lk.get("directed"))
        agree = bool(lk.get("directions_agree", True))
        dirs = lk.get("directions") or []
        d0 = str(dirs[0]) if agree and dirs else ""
        pk = (str(lk["source"]), str(lk.get("predicate_family") or ""), str(lk["target"]))
        var_txt = str(format_variant(lk)) if pair_counts[pk] > 1 else ""

        papers_all = lk.get("papers") or []
        paper_items: list[dict[str, Any]] = []
        for p in papers_all[:MAP_SEARCH_PAPERS_PER_LINK]:
            ds_all = [str(x) for x in (p.get("dataset_ids") or [])]
            cl_all = p.get("claims") or []
            cl_items = [
                [
                    str(cl.get("claim_id") or ""),
                    str(cl.get("predicate_label") or ""),
                    _claim_direction_text(cl, directed=directed),
                    str(cl.get("significance_label") or ""),
                ]
                for cl in cl_all[:MAP_SEARCH_CLAIMS_PER_PAPER]
            ]
            paper_items.append(
                {
                    "id": str(p.get("paper_id") or ""),
                    "y": p.get("year"),
                    "ds": ds_all[:MAP_SEARCH_DATASETS_PER_PAPER],
                    "more_ds": max(0, len(ds_all) - MAP_SEARCH_DATASETS_PER_PAPER),
                    "c": cl_items,
                    "more_c": max(0, len(cl_all) - MAP_SEARCH_CLAIMS_PER_PAPER),
                }
            )

        src_mod = _node_modality_suffix(str(lk["source"]))
        tgt_mod = _node_modality_suffix(str(lk["target"]))
        rec: dict[str, Any] = {
            "s": str(src.get("label") or ""),
            "sk": str(src.get("key") or "") if src.get("has_registry_id") else "",
            **({"sm": src_mod} if src_mod else {}),
            "t": str(tgt.get("label") or ""),
            "tk": str(tgt.get("key") or "") if tgt.get("has_registry_id") else "",
            **({"tm": tgt_mod} if tgt_mod else {}),
            "p": str(lk.get("predicate_family_label") or lk.get("predicate_family") or ""),
            "dir": directed,
            "st": "edge" if lk.get("status") == "edge" else "claim",
            "u": 0 if directed else 1,
            "da": agree,
            "d": d0,
            "np": int(lk.get("n_papers") or 0),
            "nc": int(lk.get("n_claims") or 0),
            "ctx": str(format_context(lk.get("context") or {})),
            "var": var_txt,
            "rule": str(ind_rules.get(str(lk.get("independence_rule") or ""), lk.get("independence_rule") or "")),
            "papers": paper_items,
            "more_p": max(0, len(papers_all) - MAP_SEARCH_PAPERS_PER_LINK),
        }
        if len(papers_all) > MAP_SEARCH_PAPERS_PER_LINK:
            rec["pids"] = [str(p.get("paper_id") or "") for p in papers_all if p.get("paper_id")]
        if int(lk.get("open_question_count") or 0) > 0:
            rec["oq"] = int(lk["open_question_count"])
            rec["lpc"] = int(lk.get("later_papers_with_claims") or 0)
        rows.append(rec)

    return {
        "v": MAP_NETWORK_SCHEMA_VERSION,
        "meta": {
            "total_links": len(raw_links),
            "indexed_links": len(rows),
            "truncated": len(raw_links) > max_links,
        },
        "links": rows,
    }


def _is_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_finite_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _check_exact_keys(obj: Any, expected: set[str], label: str) -> None:
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    got = set(obj.keys())
    if got != expected:
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        raise ValueError(f"{label} keys mismatch (missing={missing}, extra={extra})")


def _check_serialized_size(payload: Any, max_bytes: int, label: str) -> bytes:
    if not _is_int(max_bytes) or max_bytes <= 0:
        raise ValueError(f"{label} max_bytes must be positive")
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    if len(raw) > max_bytes:
        raise ValueError(f"{label} exceeds max_bytes ({len(raw)} > {max_bytes})")
    return raw


def validate_map_network_payload(
    payload: Any,
    *,
    max_bytes: int = MAP_NETWORK_MAX_BYTES,
) -> None:
    """Validate `map/graph.json` schema, types, bounds, node index ranges, and byte size."""
    _check_exact_keys(payload, {"v", "meta", "nodes", "links", "papers"}, "map/graph.json")
    if not _is_int(payload["v"]) or payload["v"] != MAP_NETWORK_SCHEMA_VERSION:
        raise ValueError(f"map/graph.json unsupported version: {payload['v']!r}")

    meta = payload["meta"]
    meta_int_keys = {
        "total_nodes",
        "total_links",
        "shown_nodes",
        "shown_links",
        "components",
        "multi_paper_nodes",
        "edges_2plus",
    }
    _check_exact_keys(meta, meta_int_keys | {"truncated"}, "map/graph.json meta")
    for k in meta_int_keys:
        if not _is_int(meta[k]) or meta[k] < 0:
            raise ValueError(f"map/graph.json meta[{k!r}] must be a non-negative int")
    if not isinstance(meta["truncated"], bool):
        raise ValueError("map/graph.json meta['truncated'] must be bool")

    nodes = payload["nodes"]
    links = payload["links"]
    papers = payload["papers"]
    if not isinstance(nodes, list) or not isinstance(links, list) or not isinstance(papers, list):
        raise ValueError("map/graph.json nodes, links, and papers must be lists")
    if meta["shown_nodes"] != len(nodes) or meta["shown_links"] != len(links):
        raise ValueError("map/graph.json meta counts do not match nodes/links length")

    n_nodes = len(nodes)
    for i, row in enumerate(nodes):
        if not isinstance(row, list) or len(row) not in (11, 12):
            raise ValueError(f"map/graph.json nodes[{i}] must be a 11- or 12-element list")
        if not _is_int(row[0]) or row[0] != i:
            raise ValueError(f"map/graph.json nodes[{i}][0] must equal {i}")
        if not isinstance(row[1], str) or not isinstance(row[2], str) or not isinstance(row[3], str):
            raise ValueError(f"map/graph.json nodes[{i}] label/kind/key must be strings")
        if len(row) == 12 and not isinstance(row[11], str):
            raise ValueError(f"map/graph.json nodes[{i}][11] api_node_id must be a string")
        if not _is_int(row[4]) or row[4] not in (0, 1):
            raise ValueError(f"map/graph.json nodes[{i}][4] must be 0 or 1")
        for idx in (5, 6, 7, 8):
            if not _is_int(row[idx]) or row[idx] < 0:
                raise ValueError(f"map/graph.json nodes[{i}][{idx}] must be non-negative int")
        if not _is_finite_num(row[9]) or not _is_finite_num(row[10]):
            raise ValueError(f"map/graph.json nodes[{i}] coordinates must be finite numbers")

    for i, row in enumerate(links):
        if not isinstance(row, list) or len(row) != 11:
            raise ValueError(f"map/graph.json links[{i}] must be a 11-element list")
        for end_col in (0, 1):
            if not _is_int(row[end_col]) or not (0 <= row[end_col] < n_nodes):
                raise ValueError(f"map/graph.json links[{i}][{end_col}] node index out of range")
        if not _is_int(row[2]) or row[2] not in (0, 1):
            raise ValueError(f"map/graph.json links[{i}][2] status must be 0 or 1")
        if not _is_int(row[3]) or row[3] not in (0, 1):
            raise ValueError(f"map/graph.json links[{i}][3] directed must be 0 or 1")
        if not _is_int(row[4]) or row[4] not in (0, 1, 2, 3, 4):
            raise ValueError(f"map/graph.json links[{i}][4] direction code must be 0..4")
        if not _is_int(row[5]) or row[5] not in (0, 1):
            raise ValueError(f"map/graph.json links[{i}][5] agree must be 0 or 1")
        for cnt_col in (6, 7):
            if not _is_int(row[cnt_col]) or row[cnt_col] < 0:
                raise ValueError(f"map/graph.json links[{i}][{cnt_col}] must be non-negative int")
        if not isinstance(row[8], str):
            raise ValueError(f"map/graph.json links[{i}][8] predicate must be str")
        if not isinstance(row[9], str) or row[9] not in ("datasets", "papers"):
            raise ValueError(f"map/graph.json links[{i}][9] invalid rule: {row[9]!r}")
        if not isinstance(row[10], list) or not all(isinstance(p, str) for p in row[10]):
            raise ValueError(f"map/graph.json links[{i}][10] sample_papers must be list[str]")

    for i, row in enumerate(papers):
        if not isinstance(row, list) or len(row) != 2:
            raise ValueError(f"map/graph.json papers[{i}] must be a 2-element list")
        if not isinstance(row[0], str) or not row[0]:
            raise ValueError(f"map/graph.json papers[{i}][0] must be non-empty str")
        if not isinstance(row[1], list) or not row[1]:
            raise ValueError(f"map/graph.json papers[{i}][1] must be non-empty list[int]")
        for nidx in row[1]:
            if not _is_int(nidx) or not (0 <= nidx < n_nodes):
                raise ValueError(f"map/graph.json papers[{i}][1] node index {nidx!r} out of range")

    _check_serialized_size(payload, max_bytes, "map/graph.json")


_LINK_ROW_REQUIRED_KEYS = {
    "s",
    "sk",
    "t",
    "tk",
    "p",
    "dir",
    "st",
    "u",
    "da",
    "d",
    "np",
    "nc",
    "ctx",
    "var",
    "rule",
    "papers",
    "more_p",
}
_LINK_ROW_ALLOWED_KEYS = _LINK_ROW_REQUIRED_KEYS | {"pids", "oq", "lpc", "sm", "tm"}
_LINK_PAPER_KEYS = {"id", "y", "ds", "more_ds", "c", "more_c"}


def validate_map_links_payload(
    payload: Any,
    *,
    max_bytes: int = MAP_LINKS_MAX_BYTES,
) -> None:
    """Validate `map/links.json` schema, types, row shapes, bounds, and byte size."""
    _check_exact_keys(payload, {"v", "meta", "links"}, "map/links.json")
    if not _is_int(payload["v"]) or payload["v"] != MAP_NETWORK_SCHEMA_VERSION:
        raise ValueError(f"map/links.json unsupported version: {payload['v']!r}")

    meta = payload["meta"]
    _check_exact_keys(meta, {"total_links", "indexed_links", "truncated"}, "map/links.json meta")
    if not _is_int(meta["total_links"]) or meta["total_links"] < 0:
        raise ValueError("map/links.json meta['total_links'] must be non-negative int")
    if not _is_int(meta["indexed_links"]) or meta["indexed_links"] < 0:
        raise ValueError("map/links.json meta['indexed_links'] must be non-negative int")
    if not isinstance(meta["truncated"], bool):
        raise ValueError("map/links.json meta['truncated'] must be bool")

    links = payload["links"]
    if not isinstance(links, list):
        raise ValueError("map/links.json links must be a list")
    if meta["indexed_links"] != len(links):
        raise ValueError("map/links.json meta['indexed_links'] does not match links length")

    for i, rec in enumerate(links):
        if not isinstance(rec, dict):
            raise ValueError(f"map/links.json links[{i}] must be an object")
        got = set(rec.keys())
        missing = sorted(_LINK_ROW_REQUIRED_KEYS - got)
        extra = sorted(got - _LINK_ROW_ALLOWED_KEYS)
        if missing or extra:
            raise ValueError(f"map/links.json links[{i}] keys mismatch (missing={missing}, extra={extra})")
        for sk in ("s", "sk", "t", "tk", "p", "d", "ctx", "var", "rule"):
            if not isinstance(rec[sk], str):
                raise ValueError(f"map/links.json links[{i}][{sk!r}] must be str")
        for mk in ("sm", "tm"):
            if mk in rec and not isinstance(rec[mk], str):
                raise ValueError(f"map/links.json links[{i}][{mk!r}] must be str")
        if not isinstance(rec["dir"], bool) or not isinstance(rec["da"], bool):
            raise ValueError(f"map/links.json links[{i}] dir/da must be bool")
        if rec["st"] not in ("edge", "claim"):
            raise ValueError(f"map/links.json links[{i}]['st'] invalid: {rec['st']!r}")
        if not _is_int(rec["u"]) or rec["u"] not in (0, 1):
            raise ValueError(f"map/links.json links[{i}]['u'] must be 0 or 1")
        for ik in ("np", "nc", "more_p"):
            if not _is_int(rec[ik]) or rec[ik] < 0:
                raise ValueError(f"map/links.json links[{i}][{ik!r}] must be non-negative int")
        papers = rec["papers"]
        if not isinstance(papers, list) or len(papers) > MAP_SEARCH_PAPERS_PER_LINK:
            raise ValueError(f"map/links.json links[{i}]['papers'] must be a bounded list")
        for j, pap in enumerate(papers):
            _check_exact_keys(pap, _LINK_PAPER_KEYS, f"map/links.json links[{i}].papers[{j}]")
            if not isinstance(pap["id"], str):
                raise ValueError(f"map/links.json links[{i}].papers[{j}]['id'] must be str")
            if pap["y"] is not None and not _is_int(pap["y"]):
                raise ValueError(f"map/links.json links[{i}].papers[{j}]['y'] must be int or None")
            if not isinstance(pap["ds"], list) or len(pap["ds"]) > MAP_SEARCH_DATASETS_PER_PAPER or not all(isinstance(x, str) for x in pap["ds"]):
                raise ValueError(f"map/links.json links[{i}].papers[{j}]['ds'] must be bounded list[str]")
            for pik in ("more_ds", "more_c"):
                if not _is_int(pap[pik]) or pap[pik] < 0:
                    raise ValueError(f"map/links.json links[{i}].papers[{j}][{pik!r}] must be non-negative int")
            claims = pap["c"]
            if not isinstance(claims, list) or len(claims) > MAP_SEARCH_CLAIMS_PER_PAPER:
                raise ValueError(f"map/links.json links[{i}].papers[{j}]['c'] must be bounded list")
            for k, cl in enumerate(claims):
                if not isinstance(cl, list) or len(cl) != 4 or not all(isinstance(x, str) for x in cl):
                    raise ValueError(f"map/links.json links[{i}].papers[{j}].c[{k}] must be 4-str list")
        if "pids" in rec:
            pids = rec["pids"]
            if not isinstance(pids, list) or not all(isinstance(x, str) for x in pids):
                raise ValueError(f"map/links.json links[{i}]['pids'] must be list[str]")
        for oq_k in ("oq", "lpc"):
            if oq_k in rec and (not _is_int(rec[oq_k]) or rec[oq_k] < 0):
                raise ValueError(f"map/links.json links[{i}][{oq_k!r}] must be non-negative int")

    _check_serialized_size(payload, max_bytes, "map/links.json")
