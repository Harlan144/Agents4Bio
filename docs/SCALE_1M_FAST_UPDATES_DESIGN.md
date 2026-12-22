# Scaling to 1M Papers with 5-Minute Incremental Updates

**Scope:** Architecture design, per-step latency budget, and empirical incremental-update benchmark for **`KAN-395`**: taking a merged batch (default 14 papers; up to `BATCH_MAX_PAPERS = 25`) live on `agents4bio.com` within **300 s (5 minutes)** at **1,000,000 papers**, with update cost scaling with the batch rather than the corpus.

This document extends:
- **`KAN-382` (`docs/LOCAL_SERVER_BUILD_AND_DYNAMIC_PAGES.md`)** — 4,674-paper full-build profile (`37.5 min`, `15.22 GiB` peak RSS, `4.44 GiB` unslimmed `a4b_map.sqlite`) and SQLite slimming plan.
- **`KAN-383` (`docs/DATA_PLANE_100K_DESIGN.md`)** — off-GitHub three-tier data plane and Zstd Parquet snapshot exporter (`scripts/export_public_snapshot.py`).
- **`KAN-384 R2` (`63521263`)** — local site builder (`server/build_local_site.py`) and `server/systemd/a4b-local-build.service` (already raised to `MemoryMax=24G`, `TimeoutStartSec=3600`, full rebuild per new `HEAD`).
- **`KAN-385` (`14db309a`)** — read-only JSON routes (`/api/papers`, `/api/paper/{pmcid}`, `/api/contributor/{handle}`) in `src/a4b/server/paper_api.py`.
- **`KAN-386` (`e257de49`)** — checksum-verified public snapshot publisher (`scripts/publish_public_snapshot.py`).

---

## 1. Why the Current Full-Rebuild Pipeline Cannot Reach 1M Papers

Extrapolating linearly from the `KAN-382` / `KAN-383` 4,674-paper baseline (and noting that `review_disagreement`, `postprocess_claims_map`, `build_layered_map_network_payloads`, and cross-paper deduplication contain superlinear paths, so linear numbers are lower bounds):

| Metric | 4,674 papers | 100k papers (linear) | 1M papers (linear) | Hard ceiling hit |
| --- | ---: | ---: | ---: | --- |
| Full rebuild (`export-site-data` + `web/build.py` + bundle) | 37.5 min (measured) | ~13.3 h | ~5.5 days | 15–60 min update cadence |
| Full-rebuild peak RSS | 15.22 GiB (measured) | ~325–333 GiB | ~3.2 TiB | Commodity server RAM |
| Unslimmed `a4b_map.sqlite` | 4.44 GiB (measured) | ~95 GiB | ~950 GiB | Disk I/O, backup, distribution |
| Slimmed `a4b_map.sqlite` (Phase 2A target) | ~0.45–0.60 GiB (target, unmeasured) | ~9.6–12.8 GiB | ~96–128 GiB | Fits on single NVMe data volume |
| Raw `papers/` tree (git) | 319 MB / 14,983 files (measured) | ~6.8 GB / 320k files | ~68.3 GB / 3.2M files | Git clone/index/status time |
| Paper shards (`papers/shards/*.json`) | 118.5 MiB / 257 files (measured) | ~2.5 GiB | ~25 GiB | `MAX_SHARD_BYTES = 8 MiB` at ~40k papers |
| Hosted CI stored-paper scan (`.github/workflows/ci.yml`) | 6 shards (measured) | Minutes–hours | Infeasible | Runner timeouts & full-tree checkout |

---

## 2. Empirical Incremental-Update Benchmark (`scripts/benchmark_1m_incremental.py`)

We benchmarked a five-stage incremental update pipeline against a persistent WAL-mode, integer-PK SQLite store (`papers`, `contexts`, `nodes`, `entity_paper_index`, `links`, `claims`, `link_bundles`, `link_bundle_members`, `two_paper_edges`, `review_state`, `meta`) plus a companion FTS5 index (`search_docs`, `search_fts`), without modifying `src/a4b/`.

- **Benchmark run:** SLURM job `63632227` (`-p short -c 4 --mem=12G -t 00:30:00`, completed in `00:10:52`, overall `MaxRSS = 6.14 GiB`, exit `0:0`).
- **Real corpus:** `public_snapshot` had grown to **5,611 valid papers** (`5,597` base + `14`-paper incremental batch; `370,942` claims, `215,819` nodes, `314,414` links, `311,460` bundles, `1,195` `two_paper_edges`, `530,233` FTS5 docs). Each stage was measured across `5` full `COMMIT` repeats (deleting and reverting touched aggregates between repeats).
- **Synthetic scaling:** isolated child processes at `5,000`, `25,000`, and `100,000` papers (`64` claims/paper, `14`-paper batch, `5` repeats each) with skewed hub genes (45% of claims target 200 hub genes) to expose degree-dependent bottlenecks.

### 2.1 Measured Per-Step Prototype Latency (14-Paper Batch, Median / p95 ms; Cold Repeat 1)

| Stage | Real 5,611 papers (945 claims, 917 entities, 865 links) | Synthetic 5,000 (896 claims) | Synthetic 25,000 (896 claims) | Synthetic 100,000 (896 claims) |
| --- | ---: | ---: | ---: | ---: |
| 1. `parse_validate_yaml` | 293.16 / 568.35 ms | 32.46 / 32.69 ms | 32.49 / 32.74 ms | 32.03 / 32.59 ms |
| 2. `sqlite_upsert` | 43.45 / 193.06 ms | 110.36 / 282.04 ms | 159.12 / 518.73 ms | 162.95 / 640.08 ms |
| 3. `entity_indexed_recompute` | 71.41 / 128.34 ms | 120.99 / 197.18 ms | 294.20 / 354.59 ms | 763.59 / 856.33 ms |
| 4. `fts5_incremental_update` | 103.44 / 151.03 ms | 192.44 / 312.15 ms | 120.89 / 617.16 ms | 137.34 / 551.26 ms |
| 5. `artifact_manifest_swap` | 3.26 / 3.57 ms | 3.50 / 3.77 ms | 3.25 / 3.82 ms | 3.14 / 3.47 ms |
| **5-step prototype total** | **514.51 / 1,029.85 ms** | **458.11 / 827.55 ms** | **609.95 / 1,468.72 ms** | **1,099.12 / 2,080.54 ms** |
| *Cold repeat 1 (closest to new batch)* | *1,144.92 ms* | *911.05 ms* | *1,554.13 ms* | *2,320.47 ms* |

**Scope note:** the **5-step prototype total** sums only the five steps above. It does **not** include `check_paper`/gate checks, registry canonicalization, `review_and_rerun_tallies`, `review_disagreement`, `resolve_papers_verification_statuses`, `freeze_completed_quests`, points/profiles/gamification, `two_paper_edges` dataset/author independence checks, `L1`/`L2_ortholog`/`L3` layers, `node_clusters`, unresolved-term candidates, Open Targets/disease views, map layout/tiles, or deployment/reload. See §3 for the full end-to-end 300 s budget.

With `n = 5` repeats, `p95` sits close to the sample maximum, and repeats 2–5 re-apply a batch whose nodes, contexts, and FTS entries already exist in the database. Cold repeat 1 (`1,144.92 ms` real; `2,320.47 ms` at synthetic 100k) is therefore the more realistic proxy for a newly merged production batch. Real `parse_validate_yaml` (`293.16 ms` med; `636.24 ms` cold) is higher than synthetic (`32.03 ms`) because real `claims.yaml` and `experiments.yaml` carry full prose, locators, and experimental contexts parsed via `a4b.schema_v02.safe_yaml_load`.

### 2.2 Store Footprint, Touched Counts, and Peak RSS

| Corpus | Claims | Nodes | Links | Bundles | Map SQLite | FTS5 SQLite | Total Store | Peak RSS (seed + batch) | `rows_read` |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Real 5,611 | 370,942 | 215,819 | 314,414 | 311,460 | 292.70 MiB | 162.34 MiB | 455.04 MiB | 324.33 MiB | 6,413 |
| Synthetic 5,000 | 320,896 | 5,360 | 314,917 | 244,345 | 189.50 MiB | 78.43 MiB | 267.93 MiB | 626.43 MiB | 7,827 |
| Synthetic 25,000 | 1,600,896 | 20,760 | 1,497,783 | 1,121,791 | 897.99 MiB | 365.22 MiB | 1.23 GiB | 1.90 GiB | 12,761 |
| Synthetic 100,000 | 6,400,896 | 22,240 | 5,422,317 | 3,955,860 | 3.27 GiB | 1.29 GiB | 4.56 GiB | 5.79 GiB | 16,280 |

Key scaling finding surfaced by the benchmark:
- **`parse_validate_yaml`, `sqlite_upsert`, `fts5_incremental_update`, and `artifact_manifest_swap` are nearly flat** from 5k to 100k papers (`32 ms`, `110 → 163 ms`, `192 → 137 ms`, `3.5 → 3.1 ms` median).
- **`entity_indexed_recompute` scaled linearly** (`121 → 294 → 764 ms` median; `R² = 0.9961`, `slope = 0.0066 ms/paper`) because the prototype contains **two** linear `COUNT(*)` terms:
  1. **Per-node incident `COUNT(*)` (dominant term):** `SELECT COUNT(*) FROM claims WHERE subject_int_id = ? OR object_int_id = ?` and `SELECT COUNT(*) FROM entity_paper_index WHERE node_int_id = ?` on touched hub genes (degree `O(N)`).
  2. **Whole-table `meta` refresh (second linear term, breaks the §3 no-full-table-scan invariant):** `scripts/benchmark_1m_incremental.py` lines `1033–1045` run six bare `COUNT(*)` queries over `papers`, `claims`, `nodes`, `links`, `two_paper_edges`, and `link_bundles` on every batch.
  Switching **both** per-node counts and `meta` row counts to **O(1) delta counters** on insert/delete removes both linear terms from the prototype recompute path.
- Even with both `COUNT(*)` terms still present in the shipped prototype, **OLS projections to 1,000,000 papers** from `[5000, 25000, 100000]` for the 5-step prototype total are:

| Metric (5-step prototype only) | Linear projection at 1M | Linear `R²` | Log-linear projection at 1M | Log-linear `R²` |
| --- | ---: | ---: | ---: | ---: |
| `5-step prototype total` median | **7.12 s** | 0.9992 | **1.52 s** | 0.8901 |
| `5-step prototype total` p95 | **12.76 s** | 0.8912 | **3.03 s** | 0.9991 |
| `entity_indexed_recompute` median | 6.73 s | 0.9961 | 1.19 s | 0.9109 |
| `sqlite_upsert` median / p95 | 0.54 s / 3.52 s | 0.5046 / 0.7647 | 0.21 s / 0.93 s | 0.8372 / 0.9803 |
| `map.sqlite` (synthetic slim schema) | **34.77 GB (32.38 GiB)** | 0.9998 | — | — |
| `fts.sqlite` (synthetic) | **13.61 GB (12.67 GiB)** | 0.9995 | — | — |
| Combined live store (synthetic) | **48.37 GB (45.05 GiB)** | 0.9997 | — | — |
| Combined live store (linear from real 5,611) | **~85.0 GB** | — | — | — |

### 2.3 Honest Benchmark Limitations and Remaining Gaps

1. **Synthetic corpus realism:** `_build_synthetic_entity_pools` capped tail genes at `20,000` (`total_nodes` saturated at `22,240` at 100k vs. `215,819` already in the real 5,611-paper corpus), generated only `25` contexts (vs. `~22,192` distinct in the real 4,674-paper store), and mapped each node to a single `L2` cluster (so bundles hold at most 25 links and bundle fan-in never grows). In addition, the batch generator's object mix differs slightly from the seed generator's, the synthetic parse step parses a slim YAML blob and reuses pre-parsed claims, and the real "batch" is the last 14 sorted directories rather than an actual merged PR batch.
2. **Page cache residency:** every benchmark store (`<= 4.56 GiB`) fits comfortably in OS page cache on the compute node, unlike a `45–85+ GB` live store at 1M papers. Real cold-disk random B-tree I/O will be higher unless hot indexes stay resident in RAM.
3. **Omitted production tables, checks, and semantics:** the prototype omits `claim_diseases`, `method_performance_claims`, `open_targets_derived`, `unresolved_term_candidates`, `node_clusters`, `node_cluster_members`, `link_bundles.context_diff_json`, `L1`/`L2_ortholog`/`L3` layers, registry canonicalization (`Registry.load()`), `check_paper`/gate checks, `review_and_rerun_tallies`, `review_disagreement`, `resolve_papers_verification_statuses`, `freeze_completed_quests`, points/profiles/gamification, OT/disease views, map layout updates, and deployment. In addition, the prototype computes `two_paper_edges` and bundle `paper_count` using max per-context link count rather than distinct independent papers (`claim_identity.build_two_paper_edges` checks dataset overlap and shared authors).
4. **Seed + batch RSS ≠ incremental-only RSS:** peak RSS in §2.2 measures the full process (seeding + batch). On synthetic 100k, `5.79 GiB` is dominated by in-memory Python dicts (`link_stats`, `bundle_agg`, `edge_agg`) during bulk seeding; on the real 5,611-paper run, `324.33 MiB` is likewise the combined seed + batch peak, not an isolated incremental measurement.
5. **Hub skew beyond 200 genes:** mega-hubs (`TP53`, `cancer`, `human`, `RNA-seq`) can accumulate 10⁴–10⁵ claims at 1M papers. Both `nodes` / `meta` count maintenance and `L2`/`L3` bundle aggregation must be O(Δ) or bounded-fanout rather than scanning full hub adjacency lists or whole tables.
6. **Production `src/a4b/` incremental paths are not yet built:** today's `src/a4b/map_postprocess.py`, `src/a4b/claim_identity.py:build_two_paper_edges`, `src/a4b/reviews.py:review_disagreement`, `src/a4b/quests.py:_evaluate_quests`, `src/a4b/map_sqlite.py`, `src/a4b/server/fts.py`, and `web/map_network.py` still assume full-corpus in-memory rebuilds.

---

## 3. End-to-End 5-Minute Latency Budget at 1M Papers (≤ 300 s)

Budgeted for a **merged 14-paper batch** (up to 25 papers max, `~900–1,600` claims) from merge event to live read visibility on `agents4bio.com`. The **Status** column explicitly separates what was measured in the 5-step prototype from steps that are only budgeted/unbuilt today.

| # | Stage | Budget (s) | Scaling | Status | Current baseline / basis |
| ---: | --- | ---: | --- | --- | --- |
| 1 | Event-driven trigger & delta fetch (`.path` sentinel / webhook; fetch only changed paper payloads or submission receipts; zero full-tree `git status`) | **10 s** | `O(batch)` | Budgeted (unbuilt) | Must replace **all** polling timers: `a4b-local-build.timer` (15 min), `a4b-repo-sync.timer` (5 min), `a4b-deploy.timer` (5 min), and `a4b-submit-flush.timer` (5 min) — polling alone can exceed 300 s |
| 2 | Parse, bounds-check, `check_paper` / gate checks, & registry canonicalization (pre-warmed `registry_v1.sqlite`) | **15 s** | `O(batch)` | Partially measured | Parse measured (`0.29 s` med / `0.57 s` p95 / `0.64 s` cold real); `check_paper` + canonicalization unmeasured at 1M, budgeted ~14 s |
| 3 | Canonical store write (content-addressed object write + ledger append + idempotent DB upsert incl. `claim_diseases`, `method_performance_claims`) | **10 s** | `O(batch log N)` | Partially measured | Core upsert measured (`0.04–0.16 s` med / `0.64 s` p95 at 100k; proj. `0.21–0.54 s` med / `0.93–3.52 s` p95 at 1M); auxiliary tables + WAL fsync budgeted |
| 4a | Entity-indexed graph recompute (`nodes` & `meta` O(1) deltas, `links`, `L1`/`L2`/`L2_ortholog`/`L3` bundles, `node_clusters`, `unresolved_term_candidates`) | **20 s** | `O(batch + Δhub)` | Partially measured | Prototype `L2` recompute measured (`0.76 s` med at 100k w/ both `COUNT(*)` scans); `L1`/`L2_ortholog`/`L3`, `node_clusters`, and unresolved terms unbuilt |
| 4b | Two-paper edge independence check (`claim_identity.build_two_paper_edges`: `different_datasets`/`different_paper_ids` + `compute_shared_authors`) | **10 s** | `O(batch × papers_on_link)` | Budgeted (unbuilt) | **Not** an O(1) histogram; requires checking dataset IDs and shared authors across papers on each touched link (cap/queue mega-hub pairs offline) |
| 4c | Reviews, verification, tallies, & gamification (`review_and_rerun_tallies`, `review_disagreement`, `resolve_papers_verification_statuses`, `freeze_completed_quests`, `points`, `profiles`, contributor stats) | **15 s** | `O(batch)` | Budgeted (unbuilt) | Today's `KAN-382` full scans at 4,674 papers: `review_and_rerun_tallies` `241.3 s`, `review_disagreement` `224.5 s`, `resolve_papers_verification_statuses` `138.8 s`, `freeze_completed_quests` `50.4 s`, `points`/`profiles`/`reviews`/`quests` `<3 s` each |
| 5 | Incremental FTS5 index & search-doc update (delete/reinsert only touched `node_int_id` / `link_id` / `paper_id`) | **15 s** | `O(batch log N)` | Measured (proto) | Bench: `0.14 s` med / `0.55 s` p95 at 100k |
| 6 | Incremental map tile & summary delta + dynamic OT/disease view invalidation | **30 s** | `O(dirty_tiles)` | Budgeted (unbuilt) | Replaces `build_layered_map_network_payloads` (`162.3 s` + `+4.82 GiB` spike at 4,674) and static `disease/views/*.json` (`30.0 MiB`) |
| 7 | Atomic publication, generation bump, selective LRU cache purge, & deploy/smoke check (no process restart, no 5-min deploy poll) | **15 s** | `O(batch)` | Partially measured | Manifest swap measured (`0.003 s`); hot generation reload + health check + nginx/app cache purge budgeted |
| 8 | **Queueing, lock wait, disk I/O jitter, & retry reserve** | **160 s** | — | Reserve | Absorbs bursty concurrent merges, WAL checkpoint spikes, and cold-page I/O stalls |
| — | **Total end-to-end budget** | **300 s** | — | — | **140 s active budget + 160 s reserve** |

**Design invariant:** no step on the hot path may iterate over `papers`, `claims`, `links`, `two_paper_edges`, `link_bundles`, or `search_docs` without a selective index keyed by the batch's `paper_id`s or touched entity IDs (including `meta` row-count refreshes, which must move to O(1) deltas).

---

## 4. Architecture: Six Pillars for 1M Papers

```mermaid
flowchart LR
    subgraph SUB["Submission & O(batch) Gate"]
        PR["Git PR or POST /api/v1/submit (batch <= 25)"]
        GATE["O(batch) CI Gate + fixed canary sample"]
    end

    subgraph STORE["Canonical Persistent Store (data server)"]
        OBJ["Content-addressed raw YAML packs + ledger"]
        DB["Persistent WAL SQLite (v0.4 integer PKs) + Postgres upgrade path"]
        FTS["Incremental FTS5 index (touched doc_ids only)"]
        TILES["Tiled spatial map store (dirty tiles only)"]
    end

    subgraph INC["Incremental Updater (< 140 s active)"]
        UP["1. Parse & upsert batch"]
        IDX["2. Entity-indexed recompute (links, bundles, reviews, quests)"]
        PUB["3. Generation bump + selective cache purge"]
    end

    subgraph SERVE["Serving & Public Distribution"]
        API["FastAPI dynamic JSON + HTML (papers, diseases, concepts, quests)"]
        SHELL["Thin GitHub Pages shell (< 20 MB)"]
        MIR["External bulk mirrors (HF Parquet + Zenodo + optional R2)"]
    end

    PR --> GATE --> UP
    UP --> OBJ
    UP --> DB --> IDX
    IDX --> DB
    IDX --> FTS
    IDX --> TILES
    IDX --> PUB --> API
    API -.->|"bulk downloads redirect"| MIR
    DB -.->|"scheduled streaming export"| MIR
    SHELL -.->|"links/docs/join"| API
```

### Pillar 1 — Persistent Canonical Store & Git as Submission Channel Only

Revisits **`KAN-383`'s three tiers** for **1,000,000 papers** (`~68.3 GB` raw unpacked YAML across `~3.2M` files if kept loose on disk):

| Tier | 100k-paper plan (`KAN-383`) | 1M-paper design (`KAN-395`) |
| --- | --- | --- |
| **Tier 1: GitHub** | Code, schemas, registry definitions (`<20 MB`) | **Unchanged (`<20 MB`)**: Git is the **submission/review channel and code host**, never the canonical database. Accepted submissions are purged from working trees after ingest (or accepted directly via `POST /api/v1/submit`). |
| **Tier 2: Canonical Data Server** | Unpacked `papers/` (`~6.8 GB`) + working SQLite (`~102 GB` unslimmed) | **No 3.2M loose files on ext4/NFS.** Store immutable submission payloads inside **content-addressed chunked packs / object store** (e.g., hourly/daily sealed `tar.zst` segments with a `paper_id -> (segment_id, offset, len, sha256)` SQLite index, ~6.3 GB compressed at 1M vs. 68.3 GB unpacked). Maintain a **persistent WAL-mode slim SQLite DB** (`~50–120 GB` live with full auxiliary tables + `~15–30 GB` FTS5) on local NVMe — never rebuild-from-scratch per merge. |
| **Tier 3: Public Bulk Mirrors** | HF Parquet (`~697 MB` core) + YAML shards (`~625 MB`) + Zenodo (`~11.1 GB` full) | **Parquet partitioned by shard/year** (`~6.97 GB` core Zstd Parquet across 6 tables), sealed YAML `tar.zst` packs (`~6.3 GB`), and split/multi-deposit Zenodo archival releases when full `+sqlite.zst` crosses the 50 GB single-deposit limit (~12–20 GB compressed `sqlite.zst` slimmed, or ~110 GB unslimmed — slimming keeps 1M inside 50 GB). |

**Backup & DR:** keep daily encrypted incremental backups of sealed submission segments, the append-only attribution ledger (Merkle/SHA-256 chained), and periodic WAL-consistent SQLite snapshots (`VACUUM INTO` / Litestream / `.backup` API on a read replica) to off-box object storage. Target RPO ≤ 24 h (or ≤ 5 min with continuous WAL shipping), RTO ≤ 4 h.

**SQLite → PostgreSQL trigger:** WAL SQLite handles single-writer incremental batches comfortably in the prototype (projected `0.21–0.54 s` median for the `sqlite_upsert` transaction and `1.52–7.12 s` median for the 5-step prototype total at 1M papers). Move canonical writes to PostgreSQL (keeping SQLite/DuckDB snapshots as read/export artifacts) only if multi-node active-active writes, >500 concurrent write-heavy API users, or single-volume NVMe capacity (>500 GB) become limiting.

### Pillar 2 — Persistent Incremental Build (Replacing Full Rebuilds)

Extend `server/build_local_site.py` (`KAN-384 R2`) with a **persistent state directory** (`<deploy-root>/state/`) holding:
1. `canonical_map.sqlite` (WAL mode, schema v0.4 with integer PKs, `WITHOUT ROWID` join tables, normalized `contexts` lookup table, and `context_diff_json = NULL` for singleton bundles — saving ~90% of `KAN-382`'s 4.44 GiB baseline).
2. `canonical_fts.sqlite` (WAL mode, stable `doc_id` mapped via `ref_key UNIQUE` so incremental `DELETE`/`INSERT` never reindexes untouched documents).
3. `paper_cache.sqlite` (keyed by `(paper_id, content_tree_sha256)`, recording normalized claims, extracted contexts, verification state, and review hashes so re-running an unchanged batch is a `<1 s` no-op).
4. **Generation-stamped atomic reads:** instead of copying a 50–120 GB SQLite file on every batch (which would blow the 300 s budget), use **WAL-mode readers with a pinned `generation_id`** (readers query committed WAL snapshots without blocking the single writer) plus an immutable `manifest.json` swapped via `fsync` + `os.replace`. Periodic compacted read-only snapshots run **off the hot path** (e.g., hourly/nightly) for public exports.
5. **Code/schema-change rebuilds:** changes under `src/a4b/`, `registry/`, or `imports/open_targets_open_core/` are **not** 5-minute incremental batches. They run as explicit offline blue/green backfills (chunked streaming reads over the sealed segments, never loading the corpus into RAM) and atomically swap into place once verified.

### Pillar 3 — Entity-Indexed Incremental Cross-Paper Work

Every cross-paper computation must expose an **`apply_batch(conn, batch_delta)`** entry point (supporting both add and retract/update):

1. **`nodes` and `meta` counts (O(1) delta fix for both benchmark linear terms):**
   - Maintain `entity_paper_index(node_int_id, paper_id, claim_count) WITHOUT ROWID`.
   - On insert, increment `nodes.claim_count` directly by `Δclaims`, and increment `nodes.paper_count` only when inserting a new `(node_int_id, paper_id)` row reports `rowcount == 1`. On retraction, decrement and delete the index row only when its `claim_count` hits zero.
   - Maintain `meta` counts (`paper_count`, `claim_count`, `node_count`, `link_count`, `edge_count`, `bundle_count`) via **O(1) deltas inside the batch transaction**, replacing the prototype's six whole-table `COUNT(*)` queries (`scripts/benchmark_1m_incremental.py:1033–1045`).
   - **Result:** eliminates **both** linear `COUNT(*)` terms measured in §2.2 (per-node hub `COUNT(*)` and whole-table `meta` `COUNT(*)`).
2. **`links` and `two_paper_edges` (independence check is NOT O(1) histogram):**
   - Key `links` by integer `(source_int_id, target_int_id, predicate_family, directed, context_id)`.
   - Maintain per-link direction histogram counts (`inc_cnt`, `dec_cnt`, `null_cnt`, `absent_cnt`, `present_cnt`, `paper_cnt`, `claim_cnt`) so direction consensus, `directions_agree`, and `status` (`single` vs `edge`) update in **O(1)** without reading all claims on a mega-hub link.
   - **Two-paper independence check (`src/a4b/claim_identity.py:build_two_paper_edges`):** promoting a link to a verified multi-paper edge requires checking dataset independence (`different_datasets` vs. `different_paper_ids`) and author overlap (`compute_shared_authors`) across papers supporting that link. It cannot be reduced to a direction histogram. Persist per-paper `(dataset_ids, author_keys)` indexed by `paper_id` and evaluate independence only for newly added paper pairings on touched links; for mega-hub links exceeding a per-pair fanout cap, defer full pairwise recompute to a background queue while immediately updating `paper_cnt`/`claim_cnt`.
3. **`link_bundles` and `node_clusters` across `L1`, `L2`, `L2_ortholog`, `L3` (`src/a4b/map_postprocess.py`):**
   - Index `link_bundle_members(bundle_id, link_id) WITHOUT ROWID` plus reverse index `(link_id, bundle_id)`.
   - Store **non-singleton bundles only** (at 4,674 papers, ≥88.3% of bundles are singletons; readers fall back to `links` when no bundle exists).
   - When a link is created or changes, recompute only its touched `(layer, source_cluster_id, target_cluster_id, predicate_family, directed)` bundle across all four layers (`L1`, `L2`, `L2_ortholog`, `L3`) using incremental member counts/direction histograms.
   - **Cluster merge/split guard:** if a registry or alias update merges two clusters, queue that cluster pair in a bounded background repair job rather than stalling the 5-minute paper batch.
4. **Reviews, verification status, & tallies (`src/a4b/reviews.py`, `src/a4b/verification.py`):**
   - Today's full scans at 4,674 papers dominate `export-site-data`: `review_and_rerun_tallies` (`241.3 s`), `review_disagreement` (`224.5 s`), and `resolve_papers_verification_statuses` (`138.8 s`).
   - Store `review_claim_verdicts(paper_id, claim_id, reviewer_id, verdict, content_hash)`, `paper_verification_status(paper_id, status, updated_at)`, `contributor_review_stats(contributor_id, checked, agreed, disagreed, not_comparable)`, and `reviewer_stats(...)`.
   - When a review, rerun, or paper batch lands, recompute verdicts, disagreement, verification status, and contributor/reviewer tallies **only for the touched `paper_id`s** and apply the delta to rollup tables (`O(claims_in_batch)`), eliminating git-history scans on the hot path.
5. **Quests, points, profiles, & gamification (`src/a4b/quests.py:_evaluate_quests`, `web/gamification.py`):**
   - Today's `freeze_completed_quests` took `50.4 s` at 4,674 papers due to git timestamp scans; points, profiles, and gamification took `<3 s` each at 4,674 papers but still scan all papers/contributors.
   - Persist `quest_paper_matches(quest_slug, paper_id, matched_at_utc, contributor_id)` indexed by `quest_slug`, plus `contributor_points_rollup(contributor_id, ...)` and `contributor_profile_stats(contributor_id, ...)`. On each batch, evaluate only the `<= 25` new papers against active quest predicates, record completion timestamps from the submission ledger (zero git log scans), and apply point/profile deltas only for the batch's contributors and reviewers.
6. **Unresolved term candidates (`src/a4b/map_postprocess.py`):**
   - Maintain `unresolved_term_candidates(kind, canonical_label, paper_count, occurrence_count)` with a companion `(kind, canonical_label, paper_id)` membership table so new terms update in `O(terms_in_batch)`.

### Pillar 4 — Dynamic FastAPI Serving & Thin Static Shell

Extend **`KAN-385`** (`src/a4b/server/paper_api.py`, which already serves `/api/papers`, `/api/paper/{pmcid}`, `/api/contributor/{handle}`) so **no per-entity static HTML or growing JSON shard is built per batch**:

| Route | Data source (RO snapshot / WAL) | Replaces |
| --- | --- | --- |
| `GET /api/papers`, `/papers/` | `papers` (`idx_papers_added_at`, keyset pagination) | `papers/index.html` (`6.01 MiB`) & `papers/shards/*.json` (`118.5 MiB`) |
| `GET /api/paper/{pmcid}`, `/papers/{pmcid}/` | `papers`, `claims`, `links`, `method_performance_claims`, `contexts` | `papers/shards/00..ff.json` |
| `GET /api/contributor/{handle}`, `/contributors/{slug}/` | `contributor_stats` + paginated `papers` by `contributor_handle` | Static contributor HTML (up to `6.59 MiB` each) |
| `GET /api/disease/{mondo_id}`, `/diseases/{mondo_id}/` | `open_targets_derived`, `claim_diseases`, `claims`, `nodes` | `disease/views/MONDO_*.json` (`30.0 MiB`) |
| `GET /api/node/{node_id}`, `/api/concept/{slug}`, `/concepts/{slug}/` | `nodes`, `links`, `link_bundles`, `claims` (strictly paginated) | Static `concepts/` pages & oversized hub dumps |
| `GET /api/quests`, `/api/quest/{slug}`, `/quests/` | `quests`, `quest_paper_matches` | Full-corpus quest freeze & static rebuild |
| `GET /api/map/tile/{layer}/{z}/{x}/{y}`, `/api/map/node/{id}` | Tiled spatial store (Pillar 6) | `map/links.json` (`13.86 MiB`) & `map/map_layers.json` (`10.48 MiB`) |

**Key serving rules:**
- Keyset pagination (`(sort_key, tie_breaker)` cursors) instead of deep `OFFSET` scans (`OFFSET 500000` degrades to linear).
- Strict regex validation on every path/query parameter, `250 ms` SQLite progress-handler timeout (`run_with_progress_timeout`), Jinja2 `autoescape=True` + `StrictUndefined`, and zero verbatim quote columns in public DBs (`validate_map_sqlite_no_quotes`).
- **Generation-based cache invalidation:** replace process restart on deploy with a hot-reloadable generation handle and a bounded LRU cache keyed by `(generation_id, route_key)` (or targeted eviction for touched `pmcid`s, `node_id`s, `mondo_id`s, and `quest_slug`s), emitting `ETag` + `304`.
- **Thin GitHub Pages shell (`<20 MB`):** keeps landing page, docs, `join.txt`, onboarding playbooks, `assets/`, and outage fallback notice. Bulk downloads redirect to Tier 3 (HF / Zenodo / R2).

### Pillar 5 — `O(batch)` CI and Merge Gates (Zero Full-Corpus Scans)

1. **Remove full-corpus loops from PR CI:** replace `.github/workflows/ci.yml`'s 6-shard `"Check every stored paper entry under papers/"` loop with:
   - **On every paper PR / submission batch:** validate **only** the submitted papers (`<= 25`, `O(batch)`) plus schema/link-integrity checks against `registry_v1.sqlite`.
   - **Fixed canary sample:** run a deterministic, pinned sample (e.g., 50 representative papers covering schema versions `0.2–0.4`, reviews, reproductions, and edge cases) on code/checker PRs — bounded runtime regardless of corpus size.
   - **Nightly / weekly integrity sweep:** run rotating checksum/schema audits on the data server against sealed segments (outside the PR merge path).
2. **Scoped merge worker checks:** deduplication and conflict detection query the persistent `papers(paper_id, doi, pmid, pmcid)` unique indexes in **O(1)** instead of scanning `papers/` directories in git.
3. **Zero full-history git checkouts:** PR CI uses shallow/blobless checkouts (`--depth=1` or Tier 1 repo without `papers/`).

### Pillar 6 — Tiled / Anchored Incremental Map Layout

Today's `web/map_network.py:build_layered_map_network_payloads` takes `162.3 s` and spikes `+4.82 GiB` RSS at 4,674 papers (`MAP_NETWORK_MAX_NODES = 1500`, `MAP_NETWORK_MAX_LINKS = 4000`, `MAP_SEARCH_INDEX_CAP = 20000`) because it lays out components globally on every build.

At 1M papers (`~10M+` nodes, `~50M+` links), replace global re-layout with a **hierarchical anchored spatial index**:
1. **Persistent node anchors (`node_coords(layer, node_int_id, x, y, tile_z, tile_x, tile_y, anchor_fixed)`):**
   - Existing nodes keep stable `(x, y)` coordinates across batches (**zero visual jumping** for users).
   - A **new node** is placed deterministically at the degree-weighted centroid of its already-anchored neighbors (with deterministic hash jitter to avoid exact overlap), or in the lowest-density slot of its `kind`/topic sector if isolated.
2. **Quadtree / slippy-map tiles (`map_tiles(layer, z, x, y, payload_zst, updated_gen)`):**
   - Low zoom levels (`z = 0..2`) show **pre-aggregated super-clusters** (hub genes, top diseases, pathways, and aggregated inter-cluster edge counts — bounded payload `<200 KiB` per tile).
   - Deep zoom levels (`z = 3..8`) return individual nodes and top-ranked links inside the viewport bounding box, capped per tile (e.g., 500 nodes / 1,500 links).
3. **Incremental dirty-tile refresh:**
   - Each batch marks only the tiles containing touched nodes and their incident edges as dirty (`<= O(batch)` tiles; typically 5–200 tiles).
   - Re-serialize only dirty tiles (plus ancestor zoom summary tiles up to `z = 0`) inside the 30 s budget.
4. **Periodic offline global relaxation:** run a full community-detection / layout refinement **monthly** as a background job (emitting a new `layout_epoch` version) without blocking live 5-minute updates.

---

## 5. Phased Implementation Roadmap & Exit Criteria

1. **Phase A — Baseline & Design (this document + `scripts/benchmark_1m_incremental.py`):**
   - Verified real 14-paper incremental batch (`514.5 ms` med / `1.03 s` p95) and synthetic 100k scaling (`1.10 s` med / `2.08 s` p95) in SLURM job `63632227`.
2. **Phase B — O(Δ) Production Incremental Store & Schema v0.4:**
   - Implement integer-PK `a4b_map.sqlite` v0.4 (`link_id`, `WITHOUT ROWID`, `contexts`, singleton-bundle omission), O(1) delta counters for **both** `nodes` and `meta` (removing both `COUNT(*)` terms identified in §2.2), link direction histograms, and incremental `fts.sqlite` updates inside `src/a4b/`.
   - *Exit criterion:* real 14-paper batch updates production-schema store in `<5 s` p95; flat latency (`<2×` growth from 5k → 100k synthetic) including hub nodes.
3. **Phase C — Incremental Cross-Paper Engines:**
   - Add `apply_batch` paths for `link_bundles`/`node_clusters` (`L1`, `L2`, `L2_ortholog`, `L3`), `two_paper_edges` dataset/author independence checks, `review_and_rerun_tallies`, `review_disagreement`, `resolve_papers_verification_statuses`, `quests`, points/profiles/gamification rollups, and `unresolved_term_candidates`.
   - *Exit criterion:* parity test matches full rebuild byte-for-byte on a golden fixture; full Stage 4a–4c stays `<45 s` p95 at synthetic 100k.
4. **Phase D — Dynamic Serving Expansion & Thin Pages Shell:**
   - Extend `KAN-385` API + HTML templates to diseases, nodes/concepts, quests, and keyset-paginated indexes; drop static paper/disease shards and switch GitHub Pages to `<20 MB` thin shell.
   - *Exit criterion:* zero HTTP `5xx` across generation swaps; p95 dynamic page render `<100 ms` on a 100k SQLite DB.
5. **Phase E — `O(batch)` CI & Canonical Store Cutover:**
   - Replace full-corpus CI scans with `O(batch)` + fixed canary; transition `papers/` off git into sealed content-addressed packs on the data server (`KAN-383` Phase 3).
   - *Exit criterion:* 30 days of zero-divergence dual-write, verified encrypted off-box restore drill, and `<300 s` p95 merge-to-live end-to-end latency.
6. **Phase F — Tiled Anchored Map Layout:**
   - Replace `build_layered_map_network_payloads` with anchored `node_coords` + dirty-tile refresh.
   - *Exit criterion:* dirty-tile refresh `<30 s` p95 at synthetic 100k; viewport tile payloads `<200 KiB`.

---

## 6. Open Decisions for the Project Owner

1. **Canonical cutover timing:** approve freezing bulk `papers/` in GitHub once Phase E dual-write reaches 30 days zero-divergence (same prerequisite as `KAN-383` §7).
2. **Storage engine threshold:** stay on single-writer WAL SQLite v0.4 through ~250k–1M papers, or plan PostgreSQL adoption earlier if multi-writer throughput is needed.
3. **Zenodo deposit strategy at 1M:** confirm whether to publish slim Parquet + sealed YAML packs (`~13–15 GB`) as the single DOI deposit alongside slimmed `a4b_map.sqlite.zst` (`<20 GB`), staying under Zenodo's 50 GB cap.
4. **Map visual stability vs. global layout drift:** confirm monthly offline `layout_epoch` re-relaxation cadence vs. strictly fixed anchors between major releases.
5. **Update trigger SLA:** confirm replacing all polling timers (`a4b-local-build.timer` 15 min, `a4b-repo-sync.timer` 5 min, `a4b-deploy.timer` 5 min, and `a4b-submit-flush.timer` 5 min) with event-driven triggers (webhooks or systemd `.path` sentinels) so queueing stays well inside the 160 s reserve.
