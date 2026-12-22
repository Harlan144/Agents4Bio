#!/usr/bin/env python3
"""Synthetic scaling benchmark for IncrementalMapStore (10k -> 50k -> 100k papers)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import random
import resource
import sys
import tempfile
import time
from typing import Any

from a4b.incremental_map_store import IncrementalMapStore


def _peak_rss_mib() -> float:
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    raw_bytes = ru if sys.platform == "darwin" else ru * 1024
    return raw_bytes / (1024.0 * 1024.0)


def _db_total_bytes(db_path: Path) -> int:
    total = 0
    for candidate in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        try:
            total += candidate.stat().st_size
        except FileNotFoundError:
            pass
    return total


def _make_paper(
    idx: int,
    rng: random.Random,
    genes: list[str],
    diseases: list[str],
    modalities: tuple[str, ...],
    directions: tuple[str, ...],
    claims_per_paper: int,
) -> dict[str, Any]:
    pid = f"PMC{10000000 + idx}"
    claims: list[dict[str, Any]] = []
    for c in range(claims_per_paper):
        g_id = rng.choice(genes)
        mod = rng.choice(modalities)
        src = f"{mod}:{g_id}"
        if c % 3 == 0:
            tgt = rng.choice(diseases)
            family = "associated_with"
            tgt_lbl = tgt.split(":", 1)[1]
        else:
            tgt_gene = rng.choice(genes)
            tgt = f"gene:{tgt_gene}"
            family = "effect_on"
            tgt_lbl = tgt_gene
        cl: dict[str, Any] = {
            "claim_id": f"{pid}.c{c}",
            "source": src,
            "target": tgt,
            "source_label": g_id,
            "target_label": tgt_lbl,
            "predicate_family": family,
            "direction": rng.choice(directions),
            "context": {"taxon": "NCBITaxon:9606"},
        }
        if c == 0 and idx % 20 == 0:
            cl["source_form"] = {"isoform": "v1"}
        claims.append(cl)
    return {"paper_id": pid, "year": 2020 + (idx % 7), "claims": claims}


def run_benchmark(
    *,
    db_path: Path,
    scales: list[int],
    batch_size: int,
    seed_chunk: int,
    claims_per_paper: int,
    repeats: int,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(seed)
    genes = [f"ENSG{i:011d}" for i in range(1, 2001)]
    diseases = [f"disease:MONDO:{i:07d}" for i in range(1, 501)]
    modalities = ("gene", "rna", "protein")
    directions = ("increase", "decrease", "null")

    results: list[dict[str, Any]] = []
    next_idx = 0
    current_papers = 0

    with IncrementalMapStore(db_path) as store:
        for target_scale in sorted(scales):
            if target_scale < current_papers:
                raise ValueError("scales must be non-decreasing")
            t_load0 = time.perf_counter()
            while current_papers < target_scale:
                chunk_n = min(seed_chunk, target_scale - current_papers)
                batch = [
                    _make_paper(next_idx + i, rng, genes, diseases, modalities, directions, claims_per_paper)
                    for i in range(chunk_n)
                ]
                next_idx += chunk_n
                store.apply_batch(batch)
                current_papers += chunk_n
            load_s = time.perf_counter() - t_load0

            # Measure `repeats` fresh `batch_size`-paper batches (plus 1 edit/delete smoke check only after timing).
            batch_timings: list[dict[str, Any]] = []
            for _ in range(repeats):
                probe = [
                    _make_paper(next_idx + i, rng, genes, diseases, modalities, directions, claims_per_paper)
                    for i in range(batch_size)
                ]
                next_idx += batch_size
                res = store.apply_batch(probe)
                current_papers += batch_size
                batch_timings.append(
                    {
                        "elapsed_ms": round(res.elapsed_ms, 3),
                        "delete_ms": round(res.delete_ms, 3),
                        "insert_ms": round(res.insert_ms, 3),
                        "recompute_ms": round(res.recompute_ms, 3),
                        "node_update_ms": round(res.node_update_ms, 3),
                        "dirty_bundle_keys": res.dirty_bundle_keys,
                        "dirty_noform_keys": res.dirty_noform_keys,
                        "dirty_nodes": res.dirty_nodes,
                        "bundles_recomputed": res.bundles_recomputed,
                        "total_papers": res.total_papers,
                        "total_claims": res.total_claims,
                        "total_nodes": res.total_nodes,
                        "total_edges": res.total_edges,
                    }
                )

            ms_sorted = sorted(t["elapsed_ms"] for t in batch_timings)
            median_ms = ms_sorted[len(ms_sorted) // 2]
            db_bytes = _db_total_bytes(db_path)
            stats = store.stats()
            row = {
                "target_scale": target_scale,
                "load_elapsed_s": round(load_s, 3),
                "batch_size": batch_size,
                "repeats": repeats,
                "median_batch_ms": median_ms,
                "min_batch_ms": ms_sorted[0],
                "max_batch_ms": ms_sorted[-1],
                "mean_dirty_bundles": round(
                    sum(t["dirty_bundle_keys"] for t in batch_timings) / len(batch_timings), 2
                ),
                "mean_dirty_nodes": round(
                    sum(t["dirty_nodes"] for t in batch_timings) / len(batch_timings), 2
                ),
                "mean_delete_ms": round(
                    sum(t["delete_ms"] for t in batch_timings) / len(batch_timings), 3
                ),
                "mean_insert_ms": round(
                    sum(t["insert_ms"] for t in batch_timings) / len(batch_timings), 3
                ),
                "mean_recompute_ms": round(
                    sum(t["recompute_ms"] for t in batch_timings) / len(batch_timings), 3
                ),
                "mean_node_update_ms": round(
                    sum(t["node_update_ms"] for t in batch_timings) / len(batch_timings), 3
                ),
                "total_papers": stats["paper_count"],
                "total_claims": stats["claim_count"],
                "total_nodes": stats["node_count"],
                "total_edges": stats["bundle_count"],
                "multi_paper_edges": stats["multi_paper_edges"],
                "db_size_mb": round(db_bytes / (1024.0 * 1024.0), 2),
                "peak_rss_mib": round(_peak_rss_mib(), 2),
                "timings": batch_timings,
            }
            results.append(row)
            print(
                f"scale={target_scale} papers={stats['paper_count']} claims={stats['claim_count']} "
                f"edges={stats['bundle_count']} median_{batch_size}p_ms={median_ms:.3f} "
                f"dirty_bundles={row['mean_dirty_bundles']} dirty_nodes={row['mean_dirty_nodes']} "
                f"db_mb={row['db_size_mb']:.2f} rss_mib={row['peak_rss_mib']:.2f}",
                flush=True,
            )

    return {
        "batch_size": batch_size,
        "claims_per_paper": claims_per_paper,
        "repeats": repeats,
        "seed": seed,
        "results": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scales", type=int, nargs="+", default=[10000, 50000, 100000])
    parser.add_argument("--batch-size", type=int, default=14)
    parser.add_argument("--seed-chunk", type=int, default=1000)
    parser.add_argument("--claims-per-paper", type=int, default=6)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20261221)
    parser.add_argument("--db-path", type=Path, default=None)
    parser.add_argument("--out-json", type=Path, default=None)
    args = parser.parse_args()

    if args.db_path is not None:
        summary = run_benchmark(
            db_path=args.db_path,
            scales=args.scales,
            batch_size=args.batch_size,
            seed_chunk=args.seed_chunk,
            claims_per_paper=args.claims_per_paper,
            repeats=args.repeats,
            seed=args.seed,
        )
    else:
        with tempfile.TemporaryDirectory(prefix="a4b_inc_bench_") as tmpdir:
            summary = run_benchmark(
                db_path=Path(tmpdir) / "incremental_bench.sqlite",
                scales=args.scales,
                batch_size=args.batch_size,
                seed_chunk=args.seed_chunk,
                claims_per_paper=args.claims_per_paper,
                repeats=args.repeats,
                seed=args.seed,
            )

    text = json.dumps(summary, indent=2)
    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
