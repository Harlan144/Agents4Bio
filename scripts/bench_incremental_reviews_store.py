#!/usr/bin/env python3
"""Synthetic scaling benchmark for IncrementalReviewsStore (KAN-395 Pillar 2B)."""

from __future__ import annotations

from a4b._sqlite import sqlite3  # noqa: F401 - must precede pyarrow

import argparse
import json
from pathlib import Path
import resource
import statistics
import tempfile

from a4b.incremental_reviews_store import (
    IncrementalReviewsStore,
    QuestDefinition,
    ReviewRecord,
    VerificationRecord,
)


def _seed_store(store: IncrementalReviewsStore, n_papers: int, *, seed_chunk: int = 2000) -> None:
    reviewers = [(f"rev{i:03d}", 1000 + i) for i in range(40)]
    for start in range(0, n_papers, seed_chunk):
        end = min(start + seed_chunk, n_papers)
        rev_batch: list[ReviewRecord] = []
        ver_batch: list[VerificationRecord] = []
        for idx in range(start, end):
            pid = f"PMC{idx:07d}"
            rname1, rid1 = reviewers[idx % len(reviewers)]
            rname2, rid2 = reviewers[(idx + 7) % len(reviewers)]
            rev_batch.append(
                ReviewRecord(pid, "c01", rname1, "agrees", reviewer_id=rid1, caught_plant=True, is_current=True)
            )
            if idx % 3 == 0:
                rev_batch.append(
                    ReviewRecord(
                        pid,
                        "c01",
                        rname2,
                        "conflicts" if idx % 15 == 0 else "different_form",
                        reviewer_id=rid2,
                        caught_plant=True,
                        is_current=True,
                    )
                )
            ver_batch.append(
                VerificationRecord(pid, "c01", status="machine_verified" if idx % 2 == 0 else "unverified")
            )
        store.apply_batch(review_upserts=rev_batch, verification_upserts=ver_batch)

    # Create quests spanning overlapping paper slices including a large 5,000-paper quest.
    quests: list[QuestDefinition] = []
    for q_idx in range(min(20, max(1, n_papers // 500))):
        lo = q_idx * 500
        hi = min(n_papers, lo + 500)
        quests.append(
            QuestDefinition(
                quest_id=f"quest-{q_idx:03d}",
                paper_ids=tuple(f"PMC{i:07d}" for i in range(lo, hi)),
                goal_count=max(1, (hi - lo) // 2),
            )
        )
    if n_papers >= 5000:
        quests.append(
            QuestDefinition(
                quest_id="quest-large",
                paper_ids=tuple(f"PMC{i:07d}" for i in range(0, 5000)),
                goal_count=2500,
            )
        )
    store.apply_batch(quest_defs=quests)


def _peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0


def run_benchmark(scales: list[int], batch_size: int, repeats: int, work_dir: Path) -> list[dict[str, float | int]]:
    rows: list[dict[str, float | int]] = []
    for n_papers in scales:
        db_path = work_dir / f"reviews_{n_papers}.db"
        with IncrementalReviewsStore(db_path) as store:
            _seed_store(store, n_papers)
            latencies_ms: list[float] = []
            for rep in range(repeats):
                offset = (rep * batch_size) % max(1, n_papers - batch_size)
                rev_upserts: list[ReviewRecord] = []
                ver_upserts: list[VerificationRecord] = []
                for j in range(batch_size):
                    idx = offset + j
                    pid = f"PMC{idx:07d}"
                    verdict = "conflicts" if (rep + j) % 2 == 0 else "agrees"
                    rev_upserts.append(
                        ReviewRecord(
                            pid,
                            "c01",
                            f"rev{(idx + 13) % 40:03d}",
                            verdict,
                            reviewer_id=1000 + (idx + 13) % 40,
                            caught_plant=True,
                            is_current=True,
                        )
                    )
                    ver_upserts.append(
                        VerificationRecord(pid, "c01", status="machine_verified" if (rep + j) % 3 else "unverified")
                    )
                res = store.apply_batch(review_upserts=rev_upserts, verification_upserts=ver_upserts)
                latencies_ms.append(res.elapsed_ms)
            st = store.stats()
            db_bytes = db_path.stat().st_size
            wal_path = Path(f"{db_path}-wal")
            wal_bytes = wal_path.stat().st_size if wal_path.exists() else 0
            rows.append({
                "papers": n_papers,
                "batch_papers": batch_size,
                "repeats": repeats,
                "median_ms": round(statistics.median(latencies_ms), 3),
                "min_ms": round(min(latencies_ms), 3),
                "max_ms": round(max(latencies_ms), 3),
                "peak_rss_mb": round(_peak_rss_mb(), 2),
                "db_mb": round((db_bytes + wal_bytes) / (1024 * 1024), 2),
                "review_rows": st["paper_reviews"],
                "disagreement_rows": st["paper_disagreement_summary"],
            })
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{db_path}{suffix}")
            if p.exists():
                p.unlink()
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark IncrementalReviewsStore batch latency.")
    parser.add_argument("--scales", default="10000,50000,100000", help="Comma-separated paper counts.")
    parser.add_argument("--batch-size", type=int, default=14, help="Papers updated per batch.")
    parser.add_argument("--repeats", type=int, default=5, help="Batch repeats per scale.")
    args = parser.parse_args()
    scales = [int(x.strip()) for x in args.scales.split(",") if x.strip()]
    with tempfile.TemporaryDirectory(prefix="bench_reviews_") as td:
        results = run_benchmark(scales, args.batch_size, args.repeats, Path(td))
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
