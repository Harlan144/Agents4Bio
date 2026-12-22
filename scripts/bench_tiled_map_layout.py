#!/usr/bin/env python3
"""Synthetic scaling benchmark for TiledMapLayoutStore (KAN-395).

Measures incremental 14-paper batch latency and peak RSS at 10k, 50k, and 100k nodes
to verify flat O(batch) updates without full-graph recomputation.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import resource
import statistics
import tempfile

from a4b.tiled_map_layout import (
    DEFAULT_MAX_ZOOM,
    LayoutEdge,
    LayoutNode,
    TiledMapLayoutStore,
)

_KINDS = ("gene", "disease", "phenotype", "chemical", "cell_type", "pathway_or_process")


def _build_paper_batch(start_idx: int, num_papers: int, existing_entities: int) -> tuple[list[LayoutNode], list[LayoutEdge]]:
    nodes: list[LayoutNode] = []
    edges: list[LayoutEdge] = []
    for offset in range(num_papers):
        idx = start_idx + offset
        pid = f"paper:P{idx:07d}"
        gid = f"gene:G{idx:07d}"
        did = f"disease:D{idx:07d}"
        nodes.append(LayoutNode(pid, "paper", label=f"P{idx}"))
        nodes.append(LayoutNode(gid, "gene", label=f"G{idx}"))
        nodes.append(LayoutNode(did, _KINDS[idx % len(_KINDS)], label=f"D{idx}"))
        edges.append(LayoutEdge(f"e:{idx}:pg", pid, gid, kind="mentions"))
        edges.append(LayoutEdge(f"e:{idx}:pd", pid, did, kind="mentions"))
        if existing_entities > 0:
            # Link each paper to one pre-existing gene and one pre-existing concept.
            ref = (idx * 2654435761) % existing_entities
            edges.append(LayoutEdge(f"e:{idx}:refg", pid, f"gene:G{ref:07d}", kind="cites_gene"))
            edges.append(LayoutEdge(f"e:{idx}:refd", gid, f"disease:D{ref:07d}", kind="linked"))
    return nodes, edges


def _run_scale(base_nodes: int, max_zoom: int, batch_papers: int, repeats: int, work_root: Path) -> dict[str, object]:
    db_path = work_root / f"scale_{base_nodes}.sqlite"
    tile_dir = work_root / f"tiles_{base_nodes}"
    papers_total = base_nodes // 3
    seed_chunk = 5000

    with TiledMapLayoutStore(db_path, tile_dir, max_zoom=max_zoom) as store:
        cursor = 0
        while cursor < papers_total:
            take = min(seed_chunk, papers_total - cursor)
            nodes, edges = _build_paper_batch(cursor, take, existing_entities=0)
            store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
            cursor += take

        batch_results = []
        for rep in range(repeats):
            nodes, edges = _build_paper_batch(cursor, batch_papers, existing_entities=papers_total)
            res = store.apply_layout_batch(upsert_nodes=nodes, upsert_edges=edges)
            cursor += batch_papers
            batch_results.append(res)

        stats = store.stats()
        db_mb = db_path.stat().st_size / (1024 * 1024)
        rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    elapsed = [r.elapsed_ms for r in batch_results]
    place = [r.place_ms for r in batch_results]
    db = [r.db_ms for r in batch_results]
    tile = [r.tile_ms for r in batch_results]
    dirty = [r.dirty_tiles for r in batch_results]
    written = [r.tiles_written for r in batch_results]

    return {
        "target_nodes": base_nodes,
        "actual_nodes": stats["total_nodes"],
        "actual_edges": stats["total_edges"],
        "total_tiles": stats["total_tiles"],
        "max_zoom": max_zoom,
        "batch_papers": batch_papers,
        "batch_new_nodes": batch_results[0].nodes_added,
        "batch_new_edges": batch_results[0].edges_upserted,
        "repeats": repeats,
        "elapsed_ms_median": round(statistics.median(elapsed), 2),
        "elapsed_ms_min": round(min(elapsed), 2),
        "elapsed_ms_max": round(max(elapsed), 2),
        "place_ms_median": round(statistics.median(place), 2),
        "db_ms_median": round(statistics.median(db), 2),
        "tile_ms_median": round(statistics.median(tile), 2),
        "dirty_tiles_median": statistics.median(dirty),
        "tiles_written_median": statistics.median(written),
        "db_size_mb": round(db_mb, 2),
        "peak_rss_mb": round(rss_mb, 2),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scales", type=int, nargs="+", default=[10000, 50000, 100000])
    parser.add_argument("--max-zoom", type=int, default=DEFAULT_MAX_ZOOM)
    parser.add_argument("--batch-papers", type=int, default=14)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()

    def _exec(root: Path) -> list[dict[str, object]]:
        rows = []
        for scale in args.scales:
            row = _run_scale(scale, args.max_zoom, args.batch_papers, args.repeats, root)
            rows.append(row)
            print(
                f"nodes={row['actual_nodes']:>7} edges={row['actual_edges']:>7} "
                f"tiles={row['total_tiles']:>4} | "
                f"median={row['elapsed_ms_median']:>6.2f} ms "
                f"(min={row['elapsed_ms_min']:>5.2f}, max={row['elapsed_ms_max']:>6.2f}) | "
                f"place={row['place_ms_median']:>5.2f} db={row['db_ms_median']:>5.2f} tile={row['tile_ms_median']:>5.2f} | "
                f"dirty={row['dirty_tiles_median']:>5} written={row['tiles_written_median']:>5} | "
                f"db_mb={row['db_size_mb']:>5.1f} rss_mb={row['peak_rss_mb']:>5.1f}",
                flush=True,
            )
        return rows

    if args.work_dir is not None:
        args.work_dir.mkdir(parents=True, exist_ok=True)
        rows = _exec(args.work_dir)
    else:
        with tempfile.TemporaryDirectory(prefix="a4b_tiled_bench_") as tmp:
            rows = _exec(Path(tmp))

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(rows, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
