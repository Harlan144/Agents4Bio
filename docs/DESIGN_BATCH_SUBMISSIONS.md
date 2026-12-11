# Batch Submissions: Up to 25 Papers per Pull Request (`KAN-293`)

**Status:** Revised design specification incorporating R1–R3 review findings and owner rulings (no code changes yet; Tier 2 scale plan lever 3).
**Baseline:** `origin/main` (`scripts/_paper_gate/`, `scripts/ci_paper_gate.py`, `scripts/publish_trusted_verifications.py`, `scripts/sweep_paper_gate.py`, `scripts/check_site_health.py`, `.github/workflows/paper_gate.yml`, `.github/workflows/paper_gate_sweep.yml`, `.github/workflows/pages.yml`, `.github/workflows/trusted_verifications.yml`, `.github/workflows/ci.yml`, `.github/workflows/health_check.yml`, `src/a4b/registry.py`, `src/a4b/submit.py`, `src/a4b/site.py`, `src/a4b/reviews.py`, `src/a4b/verification.py`, `docs/JOIN.md`).

**Hard Prerequisites Before Enabling `N = 25` at Tier 2:**

1. Format-changing tickets (`KAN-161` first) land before batching opens on public `main`.
2. **Scoped GitHub App tokens (`5,000` req/hr)** + one-time owner/admin repository branch ruleset restricting `bot/batch-merge-*` exclusively to the write App actor (`A4B_APP_ID`, Section 3.3, Section 5.1): a dedicated **read-only App** (`A4B_READ_APP_ID`) for `pushbound`/`gate` and a **write App** (`A4B_APP_ID`) scoped strictly to `merge` / `KAN-294` `merge-worker` (never exposed in `gate`). `GITHUB_TOKEN` (`1,000` req/hr) fails at Tier 2.
3. **`KAN-291` incremental site-export dry-run** with a measured `N = 25` per-batch timing and per-worker peak RSS budget (Section 1.4, Section 5.2).
4. **`KAN-295` incremental gate sweep** so open-PR polling stays constant in open PR count (Section 5.1, Section 5.4).
5. **`KAN-294` serialized merge worker (`Ticket 5e`)** is a hard prerequisite before enabling `N = 25` (`Ticket 6`) and before `N > 1` batches may carry `edit`, `review_add`, `review_amend`, or `reproduction_add` (Section 5.3). (If an early `N > 1` pilot runs for `new`/`new_with_data`/`data_add`/`data_edit` before `KAN-294`, Ticket 5d provides the interim `N > 1`-only PR-number concurrency key.)

---

## 0. Goal, Single-Author Scope, and Trust Invariants

Allow a single pull request to carry up to `BATCH_MAX_PAPERS = 25` paper folders under `papers/`, giving each paper an independent verdict while preserving every security boundary of the trusted paper gate (`KAN-187`, `KAN-199`, `KAN-269`):

1. `pull_request_target` checks out and executes code only from `main` (`python3 -I`); contributor branch code is never checked out or executed.
2. `merge` remains standard-library + `git` only, uses only a tightly scoped write token (Section 5.1), builds bot commits strictly from git index/tree objects without ever checking out contributor content onto disk, and re-verifies PR metadata, blob SHAs, tree modes (`100644` regular blobs only), body rules, ownership/provenance, checker `main` SHA freshness, and fresh `main` state before merging via SHA-pinned `PUT /merge`.
3. No path outside `papers/<shard>/<PMCID>/` (and never `trusted_verifications/`) may be touched when `papers/` is touched; non-`papers/` PRs continue to classify as `tooling`.
4. No raw paths, file names, or untrusted error strings are written to `$GITHUB_OUTPUT`, and no contributor-controlled strings are interpolated unescaped into Markdown table cells.
5. **Single-author batches only:** Every batch PR belongs to a single GitHub account (`pr.user.id`), which governs `provenance.contributor`, `edit`/`data_add` ownership checks, self-review/self-reproduction exclusions, and `DATA_RECEIPT_CAP_PER_DAY`. Multi-contributor service-account batches (`KAN-165`) are out of scope for this design and require their own design note, because tying provenance and self-review to `pr.user.id` would attribute every paper to the service account and weaken self-review enforcement.
6. No paper in a batch is ever silently dropped, altered on the contributor's branch, or merged with a hidden failure.

---

## 1. Batch Scope, Bounds & Parallel Execution Architecture (`N = 25`)

### 1.1 Hard Structural Bounds

| Parameter | Current (`N = 1`) | Proposed (`N <= 25`) | Rationale |
|---|---|---|---|
| `BATCH_MAX_PAPERS` | `1` folder | `1..25` distinct `papers/<shard>/<PMCID>/` folders (raised only in final Ticket 6) | Owner ruling (`N = 25`); `> 25` folders fails at classification before blob fetch or Europe PMC calls. |
| `MAX_PR_FILES` | `3_000` | `3_000` (unchanged) | 25 folders x max ~25 files = ~625 files, well under GitHub's 3,000-file PR listing limit. |
| `MAX_PR_COMMITS` | `50` (`common.py:41`) | `100` | Multi-paper branches written iteratively can exceed 50 commits; `merge` squashes so commit count does not affect `main`. |
| `MAX_FETCH_BLOB_BYTES` | `1_048_576` (1 MB) | `1_048_576` per blob (unchanged) | Caps total batch YAML fetch at <= 25 MB worst case. |
| `CHECK_PAPER_TIMEOUT_S` | `420` s (`common.py:64`) | `420` s per paper, process pool | Slow Europe PMC replies affect one paper without hanging the whole batch. |
| `SITE_EXPORT_TIMEOUT_S` | `360` s (`common.py:57`) | `min(360, remaining - EMIT_RESERVE_S)` | Requires `KAN-291` incremental export before `N = 25` opens (Section 1.4, Section 5.2). |
| `gate` job timeout & unified clock | `25` min (`paper_gate.yml:123`); `GATE_JOB_TIMEOUT_S = 25 * 60` (`sweep_paper_gate.py:31`) | `30` min (`1_800` s) job limit; `GATE_JOB_TIMEOUT_S = 30 * 60`; `BATCH_JOB_LIMIT_S = 1_740` s (`60` s under timeout) from `JOB_START_EPOCH`, with `PHASE2_RESERVE_S = 420` s and `EMIT_RESERVE_S = 60` s | Leaves `60` s headroom for runner setup and post steps; terminates active Phase-1 workers at `1_260` s; reserves `420` s for Phase 2 + `60` s for emission so `report` always runs. |
| `merge` job timeout | `5` min (`paper_gate.yml:178`) | `10` min (`15` min under `KAN-294` burst drain) | Covers union-of-folders blob verification, `git log` history checks for <= 25 folders, Design B bot PR push/merge, and post-merge checks. |

Single-paper PRs (`N = 1`) are size-1 batches and keep exact behavioral parity.

### 1.2 Allowed File Shapes per Folder & Union-of-Folders Blob Fetch

Each touched folder `papers/<shard>/<PMCID>/` (`shard == PMCID[:7]`, `PMCID_RE = ^PMC[0-9]{1,12}$`) is classified independently by the existing per-folder rules in `scripts/_paper_gate/validation.py`:

- `new`: `paper.yaml`, `experiments.yaml`, `claims.yaml` (`added`; folder absent on `main`). Covers research, review (`kind: review`), method, and other paper kinds.
- `new_with_data`: core 3 files + `data.yaml` (`added`; folder absent on `main`).
- `edit`: 1-3 core files (`modified`; folder present on `main`; requires `KAN-294` for `N > 1`).
- `data_add`: `data.yaml` (`added`; core present on `main`, `data.yaml` absent on `main`).
- `data_edit`: `data.yaml` (`modified`; core + `data.yaml` present on `main`).
- `reproduction_add`: `reproductions/<lowercase_login>.yaml` (`added`; core + `data.yaml` present on `main`; requires `KAN-294` for `N > 1`).
- `review_add`: `reviews/<lowercase_login>.yaml` (`added`; core present on `main`; requires `KAN-294` for `N > 1`).
- `review_amend`: `reviews/<lowercase_login>.yaml` (`modified`; core + existing review present on `main`; requires `KAN-294` for `N > 1`).
- `already_merged` (Design B follow-up pushes only, decided **per touched path**): touched file(s) whose `head_sha` blob SHA equals `refs/heads/trusted_main`'s blob SHA at that exact path (Section 3.4).

Any folder with unsupported file combinations, invalid filenames, `removed`/`renamed` files, or symlink/mode errors receives per-paper verdict `fail` (or `need_owner` for deletions/renames) without blocking classification of the remaining folders.

**Union-of-folders `fetch_and_verify_blobs` (`validation.py:1210-1426`):** Today `fetch_and_verify_blobs` takes a single `FileClassification` and verifies `git diff merge_base..head_sha` against that single folder's API paths (`validation.py:1270-1282`). For batches:

1. Run **one** blobless bare fetch of `refs/pull/{pr}/head` and **one** `merge_base..head_sha` diff check against the **union** of `files_by_name` paths across all classified folders in the PR (still failing closed if any path outside that union differs or if `set(git_changed) != union_api_paths`).
2. Run **one** depth-1 `--filter=blob:limit=1_048_576` bare fetch of `refs/pull/{pr}/head`.
3. For each classified folder, run `_ls_tree_folder`, verify expected file sets/modes (`100644` regular blobs)/API blob SHAs/unchanged `main` blob SHAs, record the folder's 40-hex git `tree_id` (`git rev-parse <head_sha>:<folder>`), and populate `raw_blobs_by_folder[folder]` (skipping folders already classified `already_merged` or pre-classification `fail`).

### 1.3 Homogeneous vs. Mixed-Mode Batches (Owner-Approved Option C)

- Allow mixing auto-mergeable classes (`new`, `new_with_data`, `data_add`, own `data_edit`, and — once `KAN-294` lands — own `edit`, `reproduction_add`, `review_add`, and `review_amend`) within one `N <= 25` PR. This supports mixed research/review/reproduction/data batches (`docs/JOIN.md`).
- Keep **third-party suggestions** (edits to another contributor's `paper.yaml`/`experiments.yaml`/`claims.yaml` or `data.yaml` requiring `a4b-approve <40-hex SHA>`) restricted to **`N = 1`** PRs. If a third-party suggestion appears inside an `N > 1` batch, classify that folder as `need_owner` (`subtype = third_party_suggestion`), exclude it from Design B's merge subset, and refuse `issue_comment` `a4b-approve` triggers on `N > 1` PRs so one contributor's approval can never apply across unrelated folders.

### 1.4 Isolated Parallel Execution, Unified Deadline Budget & Europe PMC Policy

**Why a shared checkout + thread pool fails:** In the current single-paper gate (`scripts/_paper_gate/check.py`):

- `_stage_and_check_entry` backs up, deletes, and rewrites `repo_root/papers/<folder>` in place (`check.py:194-197`) and `rmtree`s/restores it at the end (`check.py:438-442`).
- `export_site_data` loads every entry under `papers/` via `_load_site_entries` (`src/a4b/site.py:3422`); `only_dirs` scopes only review/receipt/verification checks (`site.py:3411`).
- `find_duplicate_ids_on_main(..., use_yaml=True)` walks all of `papers/` (`validation.py:997`), so concurrent workers writing into the same `papers/` tree see one another's half-written or staged folders as duplicates or mutated `main` entries.
- The export timeout (`check.py:369-409`) uses `signal.SIGALRM` only on `threading.main_thread()`; off the main thread it falls back to a daemon thread that continues running unkilled after timeout.

**Required isolated parallel architecture:**

1. **Prebuilt read-only `main` state & shared registry index before spawning workers:** On clean `main` (before any staging), prepare once:
   - Restored SQLite registry index at `repo_root/registry/build/registry_v1.sqlite` (`.gitignore:30` keeps `registry/build/` untracked, so detached worktrees do not inherit it); pass `A4B_REGISTRY_INDEX=<repo_root>/registry/build/registry_v1.sqlite` (`src/a4b/registry.py:10, 48`) into every worker's environment so workers open the prebuilt index read-only without rebuilding SQLite per worktree;
   - Immutable in-memory `main` duplicate index `(pmcid -> folder, pmid -> folder, norm_doi -> folder)`;
   - Daily reproduction count `count_receipts_by_id(repo_root, author_id)`;
   - Pre-staging `main_invalid_by_folder` and `main_disputed_by_folder` maps for existing `main` folders touched by the PR (Section 5.2).
   Workers never call `find_duplicate_ids_on_main` against a mutating `papers/` directory and do not rely on sharing a live parent `Registry` object across `ProcessPoolExecutor` boundaries.
2. **Process pool (`concurrent.futures.ProcessPoolExecutor`), not threads:** Run Phase-1 per-paper checks (`BATCH_CHECK_WORKERS = 4`, configurable up to `6`) in separate worker **processes** placed in their own process groups (`os.setpgrp()`). Each worker runs on its own OS main thread (making `SIGALRM` and subprocess timeouts/kills reliable) and isolates `os.chdir`, `PYTHONPATH`, and temporary state.
3. **Isolated git worktree per worker:** Give each worker process its own detached checkout of `main` (`git worktree add --detach <tmp>/worker_<id> HEAD`, removed on pool shutdown), using `A4B_REGISTRY_INDEX` pointing back to the restored main-checkout SQLite cache. Staging `papers/<shard>/<PMCID>/` in worker `i` is completely invisible to worker `j` and leaves the main checkout untouched.

**Unified job-start deadline & hard dependency on `KAN-291`:**

- On `origin/main` today, `SITE_EXPORT_TIMEOUT_S = 360` s (`common.py:57`) and `CHECK_PAPER_TIMEOUT_S = 420` s (`common.py:64`). In the 1,000-paper scale benchmark (`notes/scale_benchmark_kan209/REPORT.md`), offline `a4b check-paper` takes `0.68` s cold (`45.9` ms warm, `45.94` s per 1,000 entries), whereas full `export-site-data` takes `443.35` s (`7.39` min); online Europe PMC / PMC mirror fetches add network latency per paper. Without `KAN-291` incremental export, 25 papers x `(420 s check + 360 s export) / 4 workers` is ~81 min worst case (and ~44 min for `check-paper` alone), exceeding the 25–30 min job limit and leaving `gate` with empty outputs (`paper_gate.yml:218`, meaning `report` never runs).
- **`KAN-291` is therefore a hard prerequisite before `N = 25` opens.** Its benchmark (extending `scripts/benchmark_scale.py` to an `N = 25` batch incremental dry-run) must measure: (a) end-to-end Phase-1 + Phase-2 wall time confirming typical batches finish in `~2–5` min (required for runner-pool headroom in Section 5.1) and worst-case batches fit inside Phase 1 + Phase 2 budgets, and (b) **per-worker peak RSS** across `4..6` concurrent workers to confirm total memory fits inside standard GitHub Actions `ubuntu-latest` RAM (`7` GB / `16` GB).
- **One unified budget measured from workflow job start (`60` s under `timeout-minutes: 30`):**
  1. Record `JOB_START_EPOCH=$(date +%s)` in the **first step** of the `gate` job (`.github/workflows/paper_gate.yml`) and pass `--job-start-epoch "$JOB_START_EPOCH"` to `scripts/ci_paper_gate.py check` so checkout (`fetch-depth: 0`), `pip install`, and cache restore (`paper_gate.yml:138-154`) count inside the same clock.
  2. Set `BATCH_JOB_LIMIT_S = 1_740` s (`60` s below the `1,800` s `timeout-minutes: 30` runner ceiling so runner "Set up job" and post steps never eat into `EMIT_RESERVE_S`) and partition it into explicit non-overlapping slices:
     - `EMIT_RESERVE_S = 60` s: reserved for `summary_b64` truncation/encoding, `$GITHUB_OUTPUT`, artifact upload, and cleanup;
     - `PHASE2_RESERVE_S = 420` s (`7` min): dedicated slice reserved exclusively for Phase 2 (staging `candidates`, combined `view_entry` + `export_site_data` + `build_first_slice`, and capped bisection);
     - `phase1_cutoff = job_start + (BATCH_JOB_LIMIT_S - PHASE2_RESERVE_S - EMIT_RESERVE_S)` (`job_start + 1_260` s = `21` min from `JOB_START_EPOCH`, including setup steps).
  3. **Hard worker termination at `phase1_cutoff`:** When `phase1_cutoff` is reached, `gate` does not merely cancel unstarted futures — it actively **terminates running Phase-1 worker processes** (sending `SIGTERM` to each active worker process group, waiting up to `5` s, then `SIGKILL` to any remaining worker process before joining), marks every uncompleted or terminated paper `verdict = "not_checked"` (`reasons: ["batch Phase-1 deadline reached before check completed"]`), and enters Phase 2 immediately with the full `PHASE2_RESERVE_S = 420` s slice intact (or more if Phase 1 finished early).
  4. **Dedicated Phase-2 slice & dynamic export timeout:** Compute `phase2_end = job_start + BATCH_JOB_LIMIT_S - EMIT_RESERVE_S` (`job_start + 1_680` s). For every Phase-2 dry-run call (the initial combined run and any bisection run), set the `SIGALRM` timeout dynamically to `min(SITE_EXPORT_TIMEOUT_S, max(1, int(phase2_end - now)))`. Bisection draws from this same Phase-2 slice and stops whenever `BISECT_MAX_EXPORT_RUNS = 8` is reached or `phase2_end - now < MIN_BISECT_RUN_S` (e.g., `30` s), marking any unresolved candidates `not_checked` cleanly with `>= 60` s in-budget plus `60` s runner margin before hard timeout.
  5. **Sweep timeout alignment:** Raise `GATE_JOB_TIMEOUT_S` in `scripts/sweep_paper_gate.py:31` from `25 * 60` (`1_500` s) to `30 * 60` (`1_800` s) to match the `30`-min `gate` job limit (`TIMED_OUT_MIN_DURATION_S = GATE_JOB_TIMEOUT_S - 60 = 1_740` s at `sweep_paper_gate.py:32`) so clean deadline runs are never misclassified as job-limit timeouts.

**Europe PMC concurrency:** Use a shared in-job `A4B_TEXT_CACHE` directory outside `repo_root` and a cross-process semaphore (e.g., `fcntl.flock` token files across `4` slots) capping concurrent Europe PMC REST requests at `<= 4` per job with jittered exponential backoff on `HTTP 429`/`503`. Most `open_access_reuse` articles resolve via the NCBI PMC open-data S3 mirror; Europe PMC REST is queried once per paper for licence verification (`fetch_epmc_licence`) and as fallback when the mirror lacks the PMCID. Europe PMC's bulk usage policy at peak Tier 2 load (~1,000–2,000 checks/hr) remains to be confirmed before lifting caps.

---

## 2. Per-Paper Verdicts Inside One PR

Every paper in a batch receives an explicit, independent verdict so one failure never hides another and passing entries remain clearly visible.

### 2.1 Canonical Per-Paper Verdict Schema

Each folder in the PR produces one record with canonical `verdict` in `{"pass", "fail", "not_checked", "need_owner", "already_merged"}`:

| Per-Paper `verdict` | Optional `subtype` | Meaning | Triggers |
|---|---|---|---|
| `pass` | `null` | Ready to merge | All structural, byte, schema, licence, text/quote, data/review, duplicate, and incremental dry-run checks passed; no soft limit or block triggered. |
| `fail` | `null` | Hard validation failure | `FORMAT`/`QUOTE`/`IDENTITY` error, path leak, YAML/depth/line-length violation, intra-batch or `main` duplicate PMCID/PMID/DOI/`qualified_id`, provenance/author mismatch, orphaned `claim_evidence`, receipt cap exceeded, dry-run failure. `reasons` is non-empty. |
| `not_checked` | `null` | Transient / unverified | `PaperTextError`, Europe PMC or PMC mirror timeout/5xx, `check-paper`/`check-data` exit `2`, per-paper or export timeout, or `phase1_cutoff`/`phase2_end` reached. Eligible for sweep retry (`KAN-295`). |
| `need_owner` | `soft_limit` \| `blocked` \| `sparse_suggest` \| `third_party_suggestion` \| `owner_flag` | Requires contributor or owner follow-up | File > 400 KB, > 400 claims, > 250 citations, > 2,000-char string; active `Blocked:` / `Blocked (PMC<id>):` (or out-of-batch `Blocked (PMC<id>):` PR-wide block); deletions/renames; severe-sparse `research` entry (`< 1.0` claims/fig on >= 3 figs & >= 2,500 words with uncovered figures); third-party edit in a batch; `replaceable_junk` replacement. |
| `already_merged` | `null` | Already landed on `main` | Every PR-touched path in the folder has `blob_sha(head_sha, path) == blob_sha(main, path)` (Section 3.4). Skipped cleanly. |

*Note on `sparse_suggest` in batches:* When `N = 1`, `sparse_suggest` maps to PR-level `verdict = "suggest"` (existing behavior). When `N > 1`, `subtype = "sparse_suggest"` records the exact same completeness bounce under `need_owner` and is excluded from the Design B merge subset so it never blocks healthy papers. *(Any change to how single-paper `N = 1` flagged PRs are released remains a separate policy decision outside `KAN-293`.)*

### 2.2 PR-Level Rollup & `$GITHUB_OUTPUT` Schema

To preserve the `scripts/ci_paper_gate.py` invariant that `$GITHUB_OUTPUT` accepts only short, strictly validated tokens (`common.py:236-265`):

| Job | Output Key | Validation Regex / Domain | Semantics (`N = 1` and `N > 1`) |
|---|---|---|---|
| `gate` | `verdict` | `merge \| partial_merge \| suggest \| flag \| tooling \| fail` | All non-`already_merged` folders `pass` with zero `already_merged` -> `merge`. `>= 1 pass` with any non-`pass` (including `already_merged`) -> `partial_merge` (triggers Design B bot PR). `0 pass` + `already_merged` only -> `merge` (no-op close/report). `0 pass` + any `fail`/`not_checked` -> `fail`. `0 pass` + `need_owner` only -> `suggest` (when `N = 1` suggestion/sparse) or `flag`. No `papers/` files -> `tooling`. |
| `gate` | `checked_sha` | `^[0-9a-f]{40}$` | PR head SHA verified by `gate`. |
| `gate` | `pmcid` | `^(?:PMC[0-9]{1,12})?$` | Set to `PMC<id>` when `N = 1`; empty string `""` when `N > 1` so single-ID consumers do not misparse a list. |
| `gate` | `pmcids` | `^(?:PMC[0-9]{1,12}(?:,PMC[0-9]{1,12}){0,24})?$` | Sorted comma-separated list of all PMCIDs in the PR. |
| `gate` | `pass_pmcids` | `^(?:PMC[0-9]{1,12}(?:,PMC[0-9]{1,12}){0,24})?$` | Sorted comma-separated list of PMCIDs with per-paper verdict `pass`. |
| `gate` | `claims_hash` | `^([0-9a-f]{64}:[0-9a-f]{64})?$` | Preserved for `N = 1` reviews; for batches, per-paper `claims_hash` values are carried inside `summary_b64.results[]` and the `gate` verdict artifact. |
| `gate` | `summary_b64` | `^[A-Za-z0-9+/=]*$`, `<= 65_536` bytes | Compact base64 JSON (`schema_version: 2`, bumped from `32_768` to `65_536` bytes). |
| `merge` | `merged_pmcids` | `^(?:PMC[0-9]{1,12}(?:,PMC[0-9]{1,12}){0,24})?$` | Sorted comma-separated list of PMCIDs actually landed by `merge` (for `report` per-row status). |
| `merge` | `dropped_pmcids` | `^(?:PMC[0-9]{1,12}(?:,PMC[0-9]{1,12}){0,24})?$` | Sorted comma-separated list of `pass_pmcids` dropped during `merge` fresh-`main` / `kind` re-verification. |
| `merge` | `bot_pr_number` | `^(?:[1-9][0-9]{0,8})?$` | Numeric PR number of the Design B `bot/batch-merge-*` PR when partial merge ran, else `""`. |
| `merge` | `merge_sha` | `^(?:[0-9a-f]{40})?$` | 40-hex commit SHA landed on `main`, else `""`. |
| `merge` | `merge_status` | `merged \| partial_merged \| already_merged \| behind_main_403 \| duplicate_ids_post_merge \| stale_checker` | Extends `common.py:258` with `partial_merged`, `already_merged`, and `stale_checker` (Section 5.3). |

Every new output above is validated by `validate_output_token` (`common.py:236-265`) before writing `$GITHUB_OUTPUT`.

#### `summary_b64` & `gate` Verdict Artifact JSON Schema (`schema_version: 2`)

Every `summary_b64` payload (and the matching `gate` workflow artifact uploaded for `KAN-294`) stamps `checker_main_sha` (the 40-hex `main` commit SHA checked out by `gate`) at the top level, optional `approval_comment_id` (`int | None`, preserving `--comment-id` approval re-verification for `N = 1` `issue_comment` `a4b-approve` merges under `KAN-294`), and each folder's 40-hex git `tree_id` (`git rev-parse <checked_sha>:<folder>`) inside `results[]`:

```json
{
  "schema_version": 2,
  "verdict": "partial_merge",
  "mode": "batch",
  "batch_size": 25,
  "checker_main_sha": "ca54a62f38edfd29bfe0bbe6cdea10495cbbfa72",
  "counts": {"pass": 22, "fail": 1, "not_checked": 1, "need_owner": 1, "already_merged": 0},
  "body_hash": "a1b2c3d4e5f6",
  "pr_number": 142,
  "checked_sha": "0123456789abcdef0123456789abcdef01234567",
  "approval_comment_id": null,
  "results": [
    {
      "pmcid": "PMC1234567",
      "folder": "papers/PMC1234/PMC1234567",
      "tree_id": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b",
      "kind": "new",
      "verdict": "pass",
      "subtype": null,
      "reasons": [],
      "claims_hash": null,
      "completeness": {
        "status": "checked",
        "n_claims": 12,
        "n_figures": 4,
        "n_tables": 1,
        "word_count": 4200,
        "result_stat_sentences": 18,
        "uncovered_figures": [],
        "uncovered_tables": [],
        "sparse_flag": false
      }
    },
    {
      "pmcid": "PMC2345678",
      "folder": "papers/PMC2345/PMC2345678",
      "tree_id": "4b227777d4dd1fc61c6f884f48641d02b4d121d3",
      "kind": "new",
      "verdict": "fail",
      "subtype": null,
      "reasons": ["QUOTE: claim c3 quote not found in article text"],
      "claims_hash": null,
      "completeness": null
    }
  ]
}
```

**Deterministic truncation guarantee:** `results` is sorted lexicographically by `pmcid`. The uploaded `gate` artifact stores the full untruncated JSON; for `$GITHUB_OUTPUT`'s `summary_b64`, if encoded bytes exceed `65_536`, the encoder trims in strict order: (1) drop `completeness` payloads on `pass` papers, (2) cap `reasons` per paper to the first `3` entries x `200` chars, (3) cap `reasons` to `1` entry x `120` chars, (4) drop `reasons` strings (`[]`) while keeping `verdict`/`subtype`. It **never** drops a paper record from `results`, and never drops `pmcid`, `folder`, `tree_id`, `kind`, `verdict`, `subtype`, or `claims_hash`.

### 2.3 Deterministic Sticky Comment Format (Escaped Table)

`report` updates one trusted sticky comment (`<!-- a4b-paper-gate -->`) within `MAX_COMMENT_CHARS = 60_000`:

1. **Headline + batch summary line:** e.g. `**Batch paper gate: 22/25 passed (merged), 1 failed, 1 not checked, 1 needs owner** (\`<sha12>\`).`
2. **Per-paper status table (fixed-vocabulary `Notes` column, sorted by `PMCID`):**
   - To prevent Markdown table-row injection via `|` or newlines in contributor-derived YAML strings, PR body lines, or checker messages, the `Notes` column is rendered **strictly from a fixed static vocabulary** (plus integer counts from `completeness` and trusted merge outputs `bot_pr_number` / `merge_sha`). Free-text `reasons` are **never** placed in the Markdown table.

```markdown
| Paper | Type | Verdict | Notes |
|---|---|---|---|
| `PMC1234567` | `new` | `pass` | merged (PR #143, `abc123def456`); 12 claims, 4 figs, 1 table (~4,200 words) |
| `PMC2345678` | `new` | `fail` | validation failed (see details below) |
| `PMC3456789` | `review_add` | `not_checked` | transient fetch/timeout; queued for auto-retry |
| `PMC4567890` | `new` | `need_owner` | soft_limit (see details below) |
| `PMC5678901` | `new` | `already_merged` | already merged on main |
```

   Allowed `Notes` templates: `merged (PR #<n>, <sha12>)`, `<n> claims, <n> figs, <n> tables (~<n> words)`, `already merged on main`, `validation failed (see details below)`, `transient fetch/timeout; queued for auto-retry`, `dropped at merge re-verify (see details below)`, `stale checker on main; queued for re-gate`, and `<subtype> (see details below)` for `subtype in {"soft_limit", "blocked", "sparse_suggest", "third_party_suggestion", "owner_flag"}`.

3. **Per-paper fenced detail blocks:** Rendered only for non-`pass` papers (and `dropped_pmcids`) with `reasons` using `_safe_fence` and `_break_mentions` (`report.py:33-39`). Remaining character budget after the header, table, and anchored footer (~55,000 chars) is divided evenly across all papers with reasons (`budget // n_with_reasons`, minimum 400 chars/paper) so an early verbose failure cannot starve later papers.
4. **Anchored final-line footer (compatible with `KAN-295`, `sweep_paper_gate.py:61-63`):**

```text
_mode: batch · sha: <40-hex> · body: <12-hex>[ · status: <retry_or_403_status>]_
```

- When any unmerged paper is `not_checked`, set `status: not_checked` so `sweep_paper_gate.py` (`KAN-295`) retries automatically up to `MAX_RERUNS_PER_KEY = 2` per 24h (`sweep_paper_gate.py:33`).
- When `merge` refuses because `checker_main_sha` is stale against `main`, set `status: stale_checker` (Section 5.3) so `sweep_paper_gate.py` re-gates once per new `main` SHA (`last_stale_main_sha`) without counting against `MAX_RERUNS_PER_KEY = 2`.
- PR labels: `checked` if all remaining papers merged cleanly (`0` unmerged); `partial-merge` if `>= 1` paper merged via Design B and unmerged papers remain (paired with `needs-owner` if any unmerged paper is `need_owner` or hit post-merge duplicate); `needs-owner` if `0` merged and any `need_owner` exists; `suggestion` for `N = 1` `suggest`.

---

## 3. Merge Architecture: Design B (Trusted Bot Partial Merge)

Per owner ruling (`2026-12-10`), the gate adopts **Design B (Trusted Staging-Branch Partial Merge via Bot PR)** so passing papers land immediately without holding healthy entries behind a single failure or requiring owner hand-merges.

### 3.1 Direct Fast Path vs. Design B Bot Partial-Merge Path

- **100% clean pass (`verdict == "merge"`, `0` `already_merged`, `0` post-verify drops):** `merge` uses the existing direct SHA-pinned `PUT /repos/{repo}/pulls/{orig_pr}/merge` (`squash`) path. This keeps native GitHub PR-to-commit attribution and uses zero bot branches or bot PRs.
- **Partial pass (`verdict == "partial_merge"`, or `>= 1` `already_merged` path/folder, or `>= 1` paper dropped during fresh-`main` re-verify leaving `>= 1` passing paper):** `merge` executes **Design B** below without touching the contributor's fork branch. (`.github/workflows/paper_gate.yml:176` must accept both `merge` and `partial_merge` in `merge`'s `if:` condition.)
- **All `already_merged` (`0` non-`already_merged` folders remain):** `merge` verifies every PR-touched path matches `main` byte-for-byte, emits `merge_status = "already_merged"`, posts the final summary in `report`, and closes `#<orig_pr>` cleanly (zero diff to merge).

### 3.2 Exact Design B Push, Bot PR, Verification, and Merge Protocol

Today `paper_gate.yml:191-195` runs `merge` with `persist-credentials: false` and API-only `PUT /merge` (`scripts/_paper_gate/merge.py:350`). Building a tree for 25 papers via the Git Data API (~4 files/paper = ~100 blobs + tree + commit) would burn ~100+ content writes per partial merge. Instead, Design B constructs the commit locally from git index/tree objects and pushes using the credential pattern proven in `scripts/publish_trusted_verifications.py`:

1. **Re-verify `#<orig_pr>` & filter `merge_subset` on fresh `main`:**
   - `refresh_main_checkout` fetches `refs/heads/main` and detaches `repo_root` (`merge.py:51-64`).
   - Verify `#<orig_pr>` is `open`, non-draft, `base.ref == "main"`, `head.sha == checked_sha`, valid non-ghost `pr.user.id` / `pr.user.login`, and `commits <= MAX_PR_COMMITS`.
   - **Checker staleness check (`F3`, `F-e`):** Decode `summary_b64` (or read the verified `gate` artifact under `KAN-294`) and check `checker_main_sha`: if any file under `scripts/_paper_gate/`, `src/a4b/`, `schema/`, `registry/`, or `web/build.py` changed between `checker_main_sha` and fresh `main`, refuse the merge with `merge_status = "stale_checker"` so `sweep_paper_gate.py` re-gates without burning `MAX_RERUNS_PER_KEY`.
   - Re-run `classify_pr_files`, body rules (`check_body_rules`), and union-of-folders `fetch_and_verify_blobs` against `checked_sha`.
   - For every entry in `pass_pmcids`:
     - Skip per-path `already_merged` paths (`blob_sha(checked_sha, path) == blob_sha(main, path)`, Section 3.4);
     - Verify `tree_id == summary_b64.results[pmcid].tree_id`;
     - **Assert `kind` stability (`F-d`):** Verify the fresh-`main` re-classified `kind` equals `summary_b64.results[pmcid].kind` (if e.g. `new` became `edit` because another PR landed that PMCID first, drop that folder from `merge_subset`);
     - Re-check fresh-`main` rules (`new`/`new_with_data` `main` + intra-subset uniqueness and provenance; `edit`/`data_add`/`data_edit` ownership; `review_add`/`review_amend` slots/hashes; `reproduction_add` self-reproduction and `DATA_RECEIPT_CAP_PER_DAY` across `merged_24h + passing_reproductions`).
   - Any folder in `pass_pmcids` failing any check above is moved to `dropped_pmcids` (never merged); if `0` folders remain in `merge_subset`, `merge` exits cleanly without pushing a bot PR and `report` updates the sticky comment.

2. **Construct commit strictly from git index/tree objects (zero worktree checkout):**
   - Never check out contributor blobs into a working tree inside a write-token job. Using an isolated temporary index (`GIT_INDEX_FILE` inside `TemporaryDirectory`, initialized via `git read-tree HEAD` of fresh `main`), write **only** the verified `(path, blob_sha, mode=100644)` entries for `merge_subset` folders (`git update-index --add --cacheinfo 100644,<blob_sha>,<path>`), generate the tree (`git write-tree`), verify `git diff-tree --name-only -r HEAD <tree>` equals the exact set of `merge_subset` paths (no additions, deletions, or non-`100644` modes), and create commit (`git commit-tree`) as the App bot identity with parent `HEAD` and deterministic message containing the trusted attribution trailers (Section 3.3).

3. **Credential path & `git push`:**
   - Keep `persist-credentials: false` on `actions/checkout` (`paper_gate.yml:195`).
   - Pass the App installation token **only** via process-scoped `git` environment config, mirroring `scripts/publish_trusted_verifications.py:248-260, 313-314, 364-371`:
     - `GIT_CONFIG_COUNT=1`
     - `GIT_CONFIG_KEY_0=http.https://github.com/.extraheader`
     - `GIT_CONFIG_VALUE_0=AUTHORIZATION: basic <base64("x-access-token:" + app_token)>`
     - `git -c core.hooksPath=/dev/null -c core.fsmonitor=false push --force origin <commit_sha>:refs/heads/bot/batch-merge-<orig_pr>-<checked_sha[:12]>`
   - Target branch naming: `bot/batch-merge-<orig_pr>-<checked_sha[:12]>`.

4. **SHA-pinned bot PR creation, verification, retry, cleanup, and `PUT /merge`:**
   - Mirror `scripts/publish_trusted_verifications.py:330-343, 378-429`:
     - If `find_open_pr(bot_branch)` finds an existing stale bot PR from an interrupted attempt (`head.repo.full_name == api.repo`, `head.ref == bot_branch`, `user.id == APP_BOT_ID`) and the target diff is now empty/superseded, close the stale PR (`PATCH state=closed`) and delete `bot_branch`; otherwise force-push updates it and poll `get_pr` up to `PR_SYNC_ATTEMPTS = 3` until `head.sha == commit_sha`.
     - Otherwise create the bot PR (`POST /repos/{repo}/pulls`, `head=bot_branch`, `base="main"`).
   - Mirror `_verify_pr_for_merge` (`scripts/publish_trusted_verifications.py:263-288`, polling up to `PR_SYNC_ATTEMPTS = 3` on `changed_files`/`head.sha` sync lag) before calling `PUT /repos/{repo}/pulls/{bot_pr}/merge`:
     1. `pr["base"]["ref"] == "main"`;
     2. `pr["head"]["ref"] == bot_branch` and `pr["head"]["repo"]["full_name"] == api.repo`;
     3. `pr["head"]["sha"] == commit_sha`;
     4. `pr["user"]["id"] == APP_BOT_ID`, `pr["user"]["login"] == APP_BOT_LOGIN`, and `pr["user"]["type"] == "Bot"` (**only** the GitHub App's numeric bot ID is accepted; no `github-actions[bot]` fallback);
     5. `GET /pulls/{bot_pr}/files` (`len(files) == pr["changed_files"]`, non-empty) has **exact path set equality** (`{f["filename"] for f in files} == expected_merge_subset_paths`, zero `previous_filename`, zero extra paths).
   - Call `PUT /repos/{repo}/pulls/{bot_pr}/merge` with `{"merge_method": "squash", "sha": commit_sha, "commit_title": ..., "commit_message": ...}`. Retry on HTTP `405` (`Base branch was modified` / `not mergeable`) or HTTP `409` up to `MERGE_ATTEMPTS = 3` (re-fetching fresh `main`, rebuilding the index commit if still valid, force-pushing, re-verifying). On permanent failure or exhaustion, close any superseded bot PR and delete `bot_branch`.
   - On merge success, delete `refs/heads/bot/batch-merge-<orig_pr>-<checked_sha[:12]>`.

5. **Union-of-folders post-merge checks & dispatches:**
   - Run the post-merge commit diff check (`merge.py:376-432`) verifying `merge_commit.files` matches the **union** of `merge_subset` paths (no paths outside `merge_subset`).
   - Run post-merge `find_duplicate_ids_on_main` (`merge.py:434-455`) across every newly merged `new`/`new_with_data` folder, passing `exclude_folders={cls.folder for cls in merge_subset}` so sibling papers in the same merge commit do not self-collide.
   - Dispatch `pages.yml` and `trusted_verifications.yml` (`paper_ids` = space/comma-separated merged PMCIDs, `reconcile: "true"`), unless deduplicated against `on: push` triggers under the App token (Section 5.1).
   - Emit validated outputs (`merged_pmcids`, `dropped_pmcids`, `bot_pr_number`, `merge_sha`, `merge_status`) and leave `#<orig_pr>` **open**; `report` updates its sticky comment marking landed papers `merged (PR #<bot_pr>, <merge_sha12>)` and preserving the status of remaining `fail`/`not_checked`/`need_owner` papers.

**Bot PR exclusion from `sweep_paper_gate.py` and `paper_gate.yml` (`F-b`):**
Both `scripts/sweep_paper_gate.py` (around lines `645-677`, before `list_issue_comments` / `list_pr_files`) and `paper_gate.yml` (`pushbound` and `gate` entrypoints, **including `workflow_dispatch`**) must ignore same-repo bot merge PRs matching: `head.repo.full_name == repo`, `head.ref.startswith("bot/batch-merge-")`, and `user.id == APP_BOT_ID` (`user.type == "Bot"`). Otherwise a lingering bot PR touching `papers/` would pass the sweep's tooling filter and trigger noisy `workflow_dispatch` gate runs.

### 3.3 Repository Branch Ruleset & Trusted Attribution Trailer

**1. One-time owner/admin repository branch ruleset (hard prerequisite for Design B):**
Configure a GitHub repository branch ruleset matching `refs/heads/bot/batch-merge-*` restricting `create`, `update`, and `delete` exclusively to the **GitHub App actor alone** as the sole bypass actor (denying all human write-access users and `github-actions[bot]`). This closes the TOCTOU window between `git push` and `PUT /merge` against malicious or accidental writes by any write-access user or unrelated workflow.

**2. Why naive attribution fails:**
- Squash commit messages on `main` are **not** written exclusively by `merge`: `trusted_verifications.yml` bot PRs (`publish_trusted_verifications.py:414-419`) and owner UI squash merges also write squash commit messages on `main`.
- Dynamically reading the still-open `#<orig_pr>`'s file diff during later attribution is fragile: the contributor can later push or mutate files on `#<orig_pr>`.

**3. Safe `A4B-Source-PR` + `A4B-Contributor-Id` attribution protocol:**
Trusted `merge` writes **both** trailers into the bot PR's squash `commit_message`:

```text
Automated trusted paper gate partial merge (PR #142, 22 papers).

A4B-Source-PR: #142
A4B-Contributor-Id: 12345678
```

In `lookup_original_contributor_id(api, repo_root, path_or_folder)` (`validation.py:1429-1458`), when `merged_prs[0]` is a bot PR (must land before or with Ticket 5c):

1. Require the commit adding `paper.yaml` (or review) to lie on **first-parent `main`** (`git log --first-parent --follow -M100% --diff-filter=A --format=%H`).
2. Require `merged_prs[0]` to satisfy: `merged_at` non-null, `merge_commit_sha == commit_sha`, `base.ref == "main"`, `head.repo.full_name == api.repo`, **`head.ref.startswith("bot/batch-merge-")`** (excluding `trusted-verifications/update` and all human-created PRs), and **`user.id == APP_BOT_ID`** (`user.type == "Bot"`, **no `github-actions[bot]` fallback**).
3. Parse the unique `A4B-Contributor-Id: <int>` trailer from `commit_sha`'s commit message (`> 0`, `!= GHOST_USER_ID`, `!= APP_BOT_ID`, `!= GITHUB_ACTIONS_BOT_ID`).
4. Cross-check `A4B-Source-PR: #<orig_pr>` by confirming `api.get_pr(orig_pr)["user"]["id"] == contributor_id` (immutable PR creator ID; never reads `#<orig_pr>`'s mutable files).
5. On any missing/ambiguous/mismatched field, fail closed and return `None` (routing any dependent `edit`/`review_add` to `need_owner`).

### 3.4 Handling `need_owner` Papers, Per-Path `already_merged`, and Re-Pushes

- **Flagged (`need_owner`) papers alongside passing papers:** Excluded automatically from `merge_subset`. All passing papers merge via Design B with **zero owner hand-merge**. The contributor sees the `need_owner` folder(s) listed on `#<orig_pr>` and can fix them in place (e.g., trim claims below soft limits, add missing claims for `sparse_suggest`, resolve `Blocked (PMC<id>):`, or remove a third-party edit into an `N = 1` PR) or split them out via `a4b submit --split-failing`.
- **All-`need_owner` PR (or remaining `need_owner` only):** Contributor either fixes/splits the issue on `#<orig_pr>` so it auto-merges without owner intervention, or leaves only the genuinely owner-required `N = 1` exception for owner review. Batch hand-merges are never required.
- **Per-path `already_merged` on follow-up pushes (`F-a`):** When a contributor pushes fixes to `#<orig_pr>` without first pulling `main`, GitHub's PR diff still includes folders already landed by an earlier bot PR — and another contributor's `reviews/`, `data.yaml`, or `reproductions/` may have landed inside one of those folders on `main` in the meantime. Checking whole-folder tree equality would miss and classify the folder as `new`, failing on "already exists on main". Instead, `gate` and `merge` decide `already_merged` **per touched path**:
  - For each PR-touched path `p` inside folder `f`, if `p` exists on `refs/heads/trusted_main` as a regular `100644` blob and `blob_sha(head_sha, p) == blob_sha(main, p)`, mark path `p` as `already_merged` and exclude `p` from classification/checks/merge.
  - If **all** PR-touched paths in `f` are `already_merged`, classify folder `f` as `already_merged` (no-op; skip checks, skip re-merge, list as `already merged on main`).
  - Remaining non-`already_merged` paths in `f` (if any) classify normally against `main` (`edit`, `data_add`, `data_edit`, or `fail`).
  - Remaining passing folders merge via Design B (never direct PR merge while any `already_merged` path exists on `#<orig_pr>`, avoiding merge conflicts on `orig_pr` when the fork has not pulled `main`). Once a push leaves `0` non-`already_merged` folders, `merge`/`report` posts a final summary and closes `#<orig_pr>`.
- **Re-push re-check policy (`F9`):** When a contributor re-pushes to fix remaining non-`already_merged` papers, `already_merged` papers skip cleanly, while remaining unmerged papers (`fail`, `not_checked`, `need_owner`, or newly edited folders) are **re-checked in full (including Europe PMC calls)**. Hash-keyed verdict caching across pushes is explicitly deferred post-launch and only added if `KAN-292` / EPMC telemetry shows repeat-push EPMC load requires it.

---

## 4. Intra-Batch & Cross-Corpus Duplicate, Dependency, and Fairness Checks

### 4.1 `PMCID`, `PMID`, and `DOI` Uniqueness

1. **Single-pass `main` index (`O(M + N)` instead of `O(M * N)`):** Load `(pmcid -> folder, pmid -> folder, norm_doi -> folder)` **once** per `gate` and `merge` run from clean `main`, then check all batch `new` / `new_with_data` entries against it.
2. **Intra-batch `pmid` and normalized `doi` (`_norm_doi`) collisions:** Distinct folder names already enforce distinct `PMCID` values (`PMCID_RE` allows digits only). Check all `new` / `new_with_data` (and `edit` entries modifying `paper.yaml`) within the PR against one another for shared `pmid` or `_norm_doi(doi)`.
3. **Deterministic collision policy (fail both loudly):** If `PMC_A` and `PMC_B` in the same PR share a `pmid` or normalized `doi`, **both** receive per-paper verdict `fail` (`duplicate pmid/doi within batch: shared with PMC...`).

### 4.2 Open-PR Duplicate Policy

Checking `main` and intra-batch leaves one narrow window: two distinct open PRs proposing the same `PMCID`, `PMID`, or `DOI` at the same time. Under Design B, a collision with an earlier-merging open PR no longer holds back the other 24 papers (only the colliding folder drops to `fail` at `merge` fresh-`main` re-verify).

- **Policy:** `a4b submit --batch` checks open PRs (`gh pr list`) locally before pushing (Section 6.2). On the server side, `gate` **accepts** the open-PR race rather than scanning every open PR's body/files (which would add per-gate API calls and create false blocks from abandoned/failing PRs). `merge`'s fresh-`main` re-verify and post-merge `find_duplicate_ids_on_main` across the union of merged folders (`merge.py:434-455`) deterministically catch any concurrent landing.

### 4.3 `claim_id` and `association_key` Across Papers in a Batch

- **`qualified_id(paper_id, claim_id)` (`src/a4b/schema_v02.py:361`):** Unqualified `claim_id` values (`c1`, `c2`) are scoped per paper (`PMC111.c1` vs `PMC222.c1`). If a claim pre-qualifies its ID with another paper's prefix or collides on `qualified_id(paper_id, claim_id)` across the batch (or against `main`), fail the offending folder(s).
- **`association_key` (`src/a4b/schema_v02.py:936`):** Different papers sharing an `association_key` is expected and valid — `claims_map` (`src/a4b/site.py:2309`) aggregates evidence from multiple papers onto the same link, keyed internally by qualified `claim_id`. Cross-paper `association_key` overlap inside a batch MUST be allowed.

### 4.4 Cross-Folder Dependencies (`review` / `reproduction` / `data`)

- **Rule:** Every `edit`, `data_add`, `data_edit`, `reproduction_add`, `review_add`, and `review_amend` MUST target a paper folder already merged on `main`.
- Adding a new paper and its `review_add` or `reproduction_add` in the same PR is **refused** (`fail` on the `review_add`/`reproduction_add` folder, since self-review/self-reproduction is forbidden and `lookup_original_contributor_id` requires the paper's `main` merge commit).
- Adding a new paper together with its own `data.yaml` in one PR uses `new_with_data`.

### 4.5 Shared Mutable `main` State Across Concurrent Batches

Batches **cannot** collide on `registry/`, `concepts/`, `signatures/`, or `trusted_verifications/`, because `classify_pr_files` (`validation.py:294-317`) refuses any path outside `papers/` whenever `papers/` is touched (and refuses `trusted_verifications/` unconditionally). Across distinct `PMCID` folders, the **only** shared mutable `main` state consists of:

1. `PMCID` / `PMID` / `DOI` uniqueness for `new` and `new_with_data` entries;
2. A target paper's `reviews/` slots (`REVIEW_SLOTS = 2`, `REVIEW_MAX_FILES = 20`, one review per account) on `review_add`;
3. An author's daily reproduction receipt count (`DATA_RECEIPT_CAP_PER_DAY = 5`) for `reproduction_add`.

All three are re-checked atomically against fresh `main` inside `merge` (and serialized across concurrent batches by `KAN-294` before `N = 25` opens and before `N > 1` carries `edit`, `review_add`, `review_amend`, or `reproduction_add`).

### 4.6 Contributor & Rate-Limit Fairness Caps (`N = 25` Impact)

| Guard / Constant | Current Value | `N = 25` Behavior & Required Adjustment |
|---|---|---|
| `MAX_CONCURRENT_GATES_PER_AUTHOR` | `2` (`common.py:47`) | 2 concurrent batch PRs = up to `50` papers in flight per author. Keep `2` until turn-taking queue replaces it (`1` batch slot round-robin per waiting author). |
| `PUSH_TRIGGER_MAX_PER_AUTHOR_PER_HOUR` | `60` (`common.py:59`) | Counts PR workflow runs, not papers (60 runs/hr = up to `1,500` papers/hr at `N = 25`). Keep `60` until App token + turn-taking land. |
| `DATA_RECEIPT_CAP_PER_DAY` | `5` (`common.py:54`) | **Enforce across `merged_24h + passing_batch`:** `count_receipts_by_id(repo_root, author_id)` counts only receipts already on `main`. Both `gate` and `merge` must enforce `merged_24h + passing_batch_reproductions <= 5`, passing up to `5 - merged_24h` in sorted `PMCID` order and failing any excess with `reproduction cap reached`. Raise `MAX_RECEIPTS_SCANNED` (`common.py:56`) from `500` to `5_000`. |
| `REVIEW_SLOTS` / `REVIEW_MAX_FILES` | `2` / `20` per folder (`common.py:33-34`) | Distinct `PMCID` folders in a batch cannot collide intra-batch; cross-PR slot races are prevented by `KAN-294` serialization (hard prerequisite for `N = 25` and for batched `edit`/`review_*`/`reproduction_add`). |
| Failure pause (`KAN-207`) | Pending build | Count whole-PR failures (or >50% failing folders in a batch PR) rather than penalizing a 24/25 passing batch for 1 bad or timed-out paper. |

---

## 5. Integration with `KAN-291`, `KAN-292`, `KAN-294`, and `KAN-295`

### 5.1 Per-Job Token & Permission Table, Bot Identity, and Tier 2 Rate-Limit Budget

#### A. Per-Job Token, Permission, and Bot Identity Table (`N4` Option (a): Dedicated Read-Only App)

To ensure the write App's private key (`A4B_APP_ID` / `A4B_APP_PRIVATE_KEY`) **never** enters runner process memory in any job that pip-installs packages or parses contributor YAML (`paper_gate.yml:145-172`), isolate `500/hr` content-write budgets (`F-h`), and preserve existing sticky-comment/health-check bot identity checks:

- **Option (a) (Recommended Default): Two separate GitHub Apps:**
  1. **Read-only GitHub App (`A4B_READ_APP_ID` / `A4B_READ_APP_PRIVATE_KEY`):** Installed on the repository with **read-only permissions ONLY** (zero write permissions anywhere in its App installation; no `bot/batch-merge-*` bypass), used by `pushbound` and `gate` (`5,000/hr` read quota).
  2. **Write GitHub App (`A4B_APP_ID` / `A4B_APP_PRIVATE_KEY`, `APP_BOT_ID` / `APP_BOT_LOGIN`):** Installed with write permissions, with its private key exposed **strictly** in `merge` (and `KAN-294` `merge-worker`) — never in `gate` or `pushbound`.
- *(Fallback Option (b) is surfaced in Section 6.3 if the owner prefers managing only one App by keeping `gate`/`pushbound` on `GITHUB_TOKEN`.)*

| Workflow / Job | Token Used | Scoped Permissions | Bot / Actor Identity |
|---|---|---|---|
| `paper_gate.yml: preflight` | `GITHUB_TOKEN` (default) | `contents: read`, `pull-requests: read`, `actions: read` | `github-actions[bot]` (`41898282`) |
| `paper_gate.yml: pushbound` | **Read-only App token** (`A4B_READ_APP_ID`) | `contents: read`, `pull-requests: read`, `actions: read` (installation is strictly read-only) | Read-only App bot |
| `paper_gate.yml: gate` | **Read-only App token** (`A4B_READ_APP_ID`; write App key NEVER present) | `contents: read`, `pull-requests: read`, `metadata: read` (no `actions: read` needed; installation is strictly read-only) | Read-only App bot |
| `paper_gate.yml: merge` (replaced by `KAN-294` `merge-worker`) | **Write App token** (`A4B_APP_ID`; stdlib + `git` only; no contributor checkout) | `permission-contents: write`, `permission-pull-requests: write`, `permission-actions: write` (for `workflow_dispatch`; drop `actions: write` if `on: push` replaces dispatches) | **`APP_BOT_ID` / `APP_BOT_LOGIN` ONLY** (sole bypass actor on `bot/batch-merge-*` ruleset; **no** `github-actions[bot]` fallback) |
| `paper_gate.yml: report` | `GITHUB_TOKEN` (kept off App token to isolate write bucket) | `contents: read`, `pull-requests: write` | `github-actions[bot]` (`41898282`) |
| `paper_gate.yml: queue` | `GITHUB_TOKEN` (kept off App token; drops to 0 clean-merge writes post-`KAN-294`) | `contents: read`, `pull-requests: write`, `actions: write` | `github-actions[bot]` (`41898282`) |
| `paper_gate_sweep.yml: sweep` | `GITHUB_TOKEN` | `contents: read`, `pull-requests: read`, `actions: write` | `github-actions[bot]` (`41898282`) |
| `trusted_verifications.yml: verify` | `GITHUB_TOKEN` | `contents: read` | `github-actions[bot]` (`41898282`) |
| `trusted_verifications.yml: publish` | `GITHUB_TOKEN` | `contents: write`, `pull-requests: write`, `actions: write` | `github-actions[bot]` (`41898282`) |
| `pages.yml` (all jobs) | `GITHUB_TOKEN` | `contents: read` (`publish-*`: `contents: write`; `deploy`: `pages: write`, `id-token: write`) | `github-actions[bot]` (`41898282`) |
| `ci.yml` (all jobs) | `GITHUB_TOKEN` | `contents: read` | `github-actions[bot]` (`41898282`) |
| `health_check.yml: health-check` | `GITHUB_TOKEN` | `contents: read`, `issues: write` | `github-actions[bot]` (`41898282`) |

**Coupled bot-identity invariant (Ticket 5a):**
- `merge` / `merge-worker` (Design B `_verify_pr_for_merge`, `bot/batch-merge-*` ruleset bypass, and `lookup_original_contributor_id` trailer reader) accepts **only** `APP_BOT_ID` / `APP_BOT_LOGIN` and drops all `github-actions[bot]` fallbacks.
- Keeping `report`, `sweep`, `trusted_verifications`, and `health_check` on `GITHUB_TOKEN` preserves `GITHUB_ACTIONS_BOT_ID = 41898282` / `"github-actions[bot]"` across `_is_gate_bot` (`report.py:232-241`), `_is_trusted_bot` (`sweep_paper_gate.py:132-138`), `publish_trusted_verifications.py:34-35, 274` (`BOT_LOGIN`/`BOT_EMAIL` checked by login at `:274`, no numeric ID constant there), and `check_site_health.py:34-35, 453-456`, while keeping their writes out of the write App's `500/hr` write bucket. If `report`, `sweep`, or `health_check` is ever moved onto an App token later, **Ticket 5a explicitly requires updating `_is_gate_bot`, `_is_trusted_bot`, and `check_site_health.py:34-35` together in the same PR** so `sweep_paper_gate.py` never stops matching sticky comments and re-gates every open PR.

#### B. Tier 2 Hourly API, Write-Limit, Burst & Runner Concurrency Budget (`1,000 papers/hr` = `40` batches/hr)

**Assumptions (explicitly labelled):**
- **[Code]** `paper_gate.yml` per-PR counts read from `preflight.py`, `check.py`, `merge.py`, `report.py`, `validation.py`.
- **[Code]** `review_add` calls `lookup_original_contributor_id` (`validation.py:1444`, `1` `GET /commits/{sha}/pulls` each, plus `1` `GET /pulls/{orig_pr}` cross-check when the paper was added by a Design B bot PR) for the paper (`1` call, or `2` if Design B-added) plus every existing review file (`k` calls, `0 <= k <= REVIEW_MAX_FILES`, typically `0..1`) in `gate` (`validation.py:1628, 1675`) and **again** in `merge` (`merge.py:301`), totaling `2 * (1 + k)` to `2 * 2 * (1 + k)` read calls per review unless memoized by `commit_sha` / `orig_pr`.
- **[Tier 2 mix]** `85%` clean `new`/`new_with_data` batches (`34` PRs/hr, direct squash merge), `15%` mixed/partial/retry/review batches (`6` PRs/hr: `4` Design B partial merges, `2` `review_add` batches = `50` reviews/hr at `k = 1`, `~2` re-pushes/retries/hr).
- **[GitHub Docs]** `GITHUB_TOKEN`: `1,000` req/hr per repo; each GitHub App installation token: `5,000` req/hr; content-creating write limits: `500` writes/hr and `80` writes/min per user/installation; GitHub Free standard runners: `20` concurrent jobs.

| Token Bucket | Workflows / Jobs | Hourly API Calls (`40` batches/hr) | Hourly Content Writes | Notes |
|---|---|---|---|---|
| **Read-only App (`A4B_READ_APP_ID`)** (`5,000/hr` reads; `0` writes) | `pushbound` (`2` calls) + `gate` (`2` calls + `review_add` lookups) | `~260–360` steady (`~2,100` in uncached `100% review_add` bursts; `~600–1,100` if memoized) | `0` | Completely isolated from write App key and write limits. |
| **Write App (`A4B_APP_ID`)** (`5,000/hr` reads; `500/hr` writes) | `merge` / `KAN-294` `merge-worker` (direct `6` calls/`3` writes; Design B `~10–12` calls/`4–5` writes; `get_pr(orig_pr)` cross-checks on bot-added papers; `KAN-294` queue poll + artifact fetch) | `~280–450` steady (`~1,200–2,400` in `100% review_add` bursts if uncached) | `~128–140` (or `~48–60` if `on: push` replaces `merge`'s `80` `dispatch_*` calls) | `get_pr(orig_pr)` cross-checks are **reads** (`0` writes). Leaves `>= 360` writes/hr headroom under `500/hr`. |
| **`GITHUB_TOKEN`** (`1,000/hr` total; separate `500/hr` write bucket) | `report` (`200–240` calls / `80–100` writes) + `queue` (`0–40` calls / `0–40` writes) + `paper_gate_sweep.yml` (`KAN-295`: `~60–180` calls / `~6–24` writes) + `trusted_verifications.yml` (`~60–120` coalesced calls / `~30–60` writes) + `pages.yml` (`~50–100` calls / `~20–50` writes) + `ci.yml` (`~10–20` calls) + `health_check.yml` (`<1`) | `~420–690` (with `KAN-295` and `on: push` deduplicated) | `~136–274` (up to `~374` if `trusted_verifications` runs uncoalesced) | **Without `KAN-295`** sweeps burn `~1,056` calls/hr alone. **With `F10`/`m5` doubled `on: push` + dispatch runs** `trusted_verifications` + `pages` + `ci` would push `GITHUB_TOKEN` near `1,000/hr`; deduplicating dispatches when `on: push` fires under the write App token keeps `GITHUB_TOKEN` comfortably under `1,000/hr`. |

**Conclusions from the split-token Tier 2 budget:**

1. **`GITHUB_TOKEN` alone (`1,000/hr`) fails at Tier 2** (`~960–1,500+` combined calls/hr baseline before `review_add` bursts). Using Option (a) — **Read-only App (`A4B_READ_APP_ID`)** for `pushbound`/`gate` + **Write App (`A4B_APP_ID`)** strictly for `merge`/`merge-worker` + **`GITHUB_TOKEN`** for `report`/`queue`/`sweep`/`trusted_verifications`/`pages`/`ci`/`health_check` — gives each App its own `5,000/hr` quota, keeps the write key completely out of `gate`, and isolates `merge`'s write cap (`~128–140` writes/hr vs `500/hr`).
2. **`KAN-295` incremental sweep** is a **hard prerequisite** before Tier 2.
3. **Memoize `lookup_original_contributor_id` by `commit_sha` (and `get_pr(orig_pr)` by PR number)** inside `gate` and `merge` so `100% review_add` bursts use `<= 2,200` calls/hr instead of `4,000+`.
4. **Confirm & deduplicate `F10` / `m5` `on: push` triggers when the write App lands:** Because `merge` / `merge-worker` uses the write App token, merges to `main` will likely trigger `pages.yml:7-9`, `trusted_verifications.yml:8-12`, and `ci.yml:7-9` (no `paths-ignore` on `push`, serialized by `ci-${{ github.ref }}` at `ci.yml:16-18`) via `on: push` in addition to `merge.py:459, 469`'s `workflow_dispatch` calls. Confirm at App rollout and drop redundant dispatches if `on: push` fires reliably (saving `80` write-App writes/hr and cutting `GITHUB_TOKEN` `pages`/`trusted_verifications` runs in half, while noting `ci.yml` runs on `main` pushes).
5. **80-writes/min secondary burst limit:** Write-App writes come only from `merge` / `merge-worker` (`3–5` writes per merge, serialized under `KAN-294` -> `<= 10` writes/min); `GITHUB_TOKEN` writes (`2–4` per `report`/`queue`) across `<= 20` concurrent gates peak around `~20–35` writes/min, backed by exponential backoff on `403`/`429` in `GitHubAPI`.
6. **20-runner concurrency ceiling:** Under `KAN-291`, an average `gate` duration of `~4` min at `40` batches/hr averages `40 * 4 / 60 = 2.7` concurrent gate runners (leaving `~17` runners free for `pages.yml`, `trusted_verifications.yml`, `ci.yml`, and `sweep`). **Without `KAN-291`**, `~30` min gates at `40/hr` require `40 * 30 / 60 = 20` concurrent runners, saturating the entire 20-runner pool.

**`KAN-292` instrumentation update:** `KAN-292` logs `X-RateLimit-Used`/`Remaining` and counts content writes in `GitHubAPI`. For batches, `KAN-292` records `batch_size` (`1..25`) and `merged_count` (`0..25`) alongside job totals so `calls_per_paper` and `writes_per_paper` stay accurate.

### 5.2 Incremental Site-Export Dry Run (`KAN-291`)

`KAN-291` makes the gate's site-export dry-run `O(1)` in corpus size by checking only `only_dirs` against the cached `KAN-197` per-entry fingerprint index of `main`. For a batch of `<= 25` papers:

1. **Pre-staging main-state capture (once on clean `main`):**
   - For every folder already on `main` (`edit`, `data_add`, `data_edit`, `reproduction_add`, `review_add`, `review_amend`), compute `main_invalid_by_folder[folder]` via `contributor_claim_agreement` + `review_tally` (`check.py:175-185`) using a shared `main_history` cache.
   - For every `edit` folder, compute `main_disputed_by_folder[folder]` via `resolve_papers_verification_statuses(..., history_cache=main_history)` (`check.py:186-193`).
2. **Phase 1 (Isolated per-paper checks, process pool + isolated worktrees + `A4B_REGISTRY_INDEX`):**
   - Run YAML load (`_NoAliasLoader`, depth `<= 12`), raw-byte scan, `claims_hash` check, `check-paper`, `check-data`, `check_path_leaks.py`, review/reproduction/metadata rules, and prebuilt-index duplicate checks per folder within `phase1_cutoff`. Only papers passing Phase 1 (`candidates`) advance to Phase 2.
3. **Phase 2 (Dedicated `PHASE2_RESERVE_S = 420` s slice, preserved per-paper state, capped bisection):**
   - Stage all `candidates` folders together in one dedicated Phase-2 staging worktree on top of clean `main` (never touching `repo_root`) and run **one** `view_entry` per candidate + **one** incremental `export_site_data` + `web/build.py` `build_first_slice` dry-run with dynamic timeout `min(SITE_EXPORT_TIMEOUT_S, max(1, int(phase2_end - now)))` and:
     - `only_dirs = {(phase2_root / cls.folder).resolve() for cls in candidates}`
     - `allow_untracked_reviews = {(phase2_root / cls.folder / rel).resolve() for cls in candidates if cls.kind == "review_add" for rel in cls.files_by_name}` (preserving `check.py:349-353, 363` for `review_add` while keeping untracked-review strictness for all other folders).
   - **Per-paper post-export checks (`check.py:411-432`):**
     - Attribute each `export_summary["invalid_reviews"]` item back to its owning folder and fail only folders with newly introduced invalid reviews absent from `main_invalid_by_folder[folder]`.
     - For `edit` folders with non-empty `main_disputed_by_folder[folder]`, run `resolve_papers_verification_statuses` with a **fresh** `history_cache` over `{edit_folders}` and fail any folder where a previously `disputed` `qid` cleared.
   - **Fault isolation with capped bisection inside Phase-2 slice:** If the combined dry-run raises an exception or attributes an ambiguous failure, binary-split `candidates` across isolated Phase-2 dry-runs using `min(SITE_EXPORT_TIMEOUT_S, max(1, int(phase2_end - now)))`, capped at `BISECT_MAX_EXPORT_RUNS = 8` total export invocations and stopped if `phase2_end - now < MIN_BISECT_RUN_S` (`30` s). Any remaining unresolved candidates become `not_checked` cleanly with `>= EMIT_RESERVE_S` (`60` s) left to emit outputs and artifacts.

### 5.3 Merge Serialization & `KAN-294` Merge Queue Worker

**Live concurrency bug in `paper_gate.yml:184`:** Today `merge` uses `group: paper-gate-merge-${{ needs.gate.outputs.pmcid }}`. When `N > 1`, `pmcid == ""`, so every batch PR collapses onto `paper-gate-merge-`, cancelling older pending merges into `merge_cancelled` and hitting `sweep_paper_gate.py`'s `MAX_RERUNS_PER_KEY = 2` per 24h cap.

- **Interim concurrency key (Ticket 5d — preserves `N = 1` per-paper serialization):**
  Keep `paper-gate-merge-<pmcid>` whenever `N == 1` (`needs.gate.outputs.pmcid != ''`), and use the PR-number key **only** when `N > 1`:
  `group: ${{ needs.gate.outputs.pmcid != '' && format('paper-gate-merge-{0}', needs.gate.outputs.pmcid) || format('paper-gate-merge-pr-{0}', github.event.pull_request.number || github.event.issue.number || inputs.pr_number) }}` (`cancel-in-progress: false`).
  This preserves single-paper slot serialization on `review_add` / `new` PRs (`N = 1`) while preventing unrelated `N > 1` batches from cancelling each other.
- **`KAN-294` hard prerequisite for `N = 25` and for batched `edit`, `review_*`, and `reproduction_add`:** Because concurrent `N > 1` PRs keyed by PR number do not hit git `405` conflicts on separate `reviews/*.yaml` or `reproductions/*.yaml` files (and an `N > 1` `edit` could interleave with an `N = 1` `review_add` on the same paper), **`N > 1` batches carrying `edit`, `review_add`, `review_amend`, or `reproduction_add` are refused until `KAN-294` is active**, and **`KAN-294` (`Ticket 5e`) is a hard prerequisite before enabling `N = 25` (`Ticket 6`)**.
- **Complete `KAN-294` Serialized Merge Queue Worker Specification (Ticket 5e):**
  1. **Removes in-workflow `merge` job:** Ticket 5e removes the `merge` job from `.github/workflows/paper_gate.yml:174-214` so two mergers can never run simultaneously.
  2. **Queue discovery from GitHub REST API (never payload-only):** Single serialized worker workflow (`concurrency: group: merge-worker`, `cancel-in-progress: false`, stdlib + `git` only from `main`, write-scoped App token `A4B_APP_ID`) triggered on `gate` completion / dispatch / schedule. On each run, it builds its FIFO queue by listing open non-draft PRs (`GET /pulls?state=open&base=main`, excluding bot PRs) and matching recent successful `paper_gate.yml` runs (`GET /actions/workflows/paper_gate.yml/runs?status=completed`).
  3. **Trusted verdict source (NO sticky comments):** Reads `(pr_number, checked_sha, checker_main_sha, verdict, pass_pmcids, approval_comment_id, results[])` **exclusively from the `gate` run's uploaded workflow artifact** — never from the editable sticky PR comment, PR body, or labels. (`approval_comment_id` preserves `--comment-id` approval re-verification for `N = 1` `issue_comment` `a4b-approve` merges.) Before downloading/trusting an artifact:
     - Use run title (`display_title` / `name`) **only as an optional pre-filter** (since `issue_comment` runs do not include `head_sha` in `paper_gate.yml:5-6`);
     - Bind strictly on ALL of:
       - `workflow_run.path == ".github/workflows/paper_gate.yml"` (or exact workflow ID);
       - `workflow_run.event in ("pull_request_target", "workflow_dispatch", "issue_comment")` — never `pull_request`;
       - `workflow_run.head_branch == "main"` required for `workflow_dispatch` (preventing a write user from dispatching an edited workflow on another branch; confirm at build time what `head_branch` reports for `pull_request_target` / `issue_comment`), with `workflow_run.head_sha` on `main`;
       - `workflow_run.conclusion == "success"` and downloaded artifact JSON strictly matching `artifact["pr_number"] == pr["number"]` and `artifact["checked_sha"] == pr["head"]["sha"]`.
  4. **Merge-time re-verification & capped staleness refusal (`F-e`, `m4`):** For each queued PR, verify `pr.head.sha == checked_sha`, re-verify every passing folder's `tree_id` and re-classified `kind` against `checked_sha` (`F-d`), re-verify `approval_comment_id` when present, and check `checker_main_sha`: if any file under `scripts/_paper_gate/`, `src/a4b/`, `schema/`, `registry/`, or `web/build.py` changed on `main` since `checker_main_sha`, refuse the merge with **`merge_status = "stale_checker"`** (an uncounted status outside `RETRY_STATUSES` / `MAX_RERUNS_PER_KEY = 2`, **capped at at most 1 re-gate per new `main` SHA** per PR via `last_stale_main_sha` so frequent `src/a4b/` merges never loop EPMC calls).
  5. **Burst coalescing & accepted merge-time risk:** Runs one `refresh_main_checkout` per queued item, merges via direct squash (100% pass) or Design B bot PR (partial pass), and coalesces `pages.yml` into a single dispatch at burst drain (when not triggered by `on: push`). As an accepted risk, `merge` (stdlib-only) re-checks only `main`-state rules and does not re-run `export_site_data` / `web/build.py` at merge time; `pages.yml` and `ci.yml` surface cross-batch export/build issues on `main`.

### 5.4 Incremental Gate Sweep (`KAN-295`)

`KAN-295` caches `(head_sha, body_hash, labels, outcome)` per open PR so unchanged open PRs consume **0** comment/file API calls (`list_open_prs` only). With `N = 25`, 1,000 open papers occupy only `40` PRs (`1` `list_open_prs` page). Keeping the anchored sticky footer `_mode: batch · sha: <40-hex> · body: <12-hex>[ · status: <status>]_` preserves compatibility with `sweep_paper_gate.py`, updated to ignore same-repo `bot/batch-merge-*` App PRs (`F-b`), cap `status: stale_checker` retries at `1` per new `main` SHA (`last_stale_main_sha`, outside `MAX_RERUNS_PER_KEY = 2`, `F-e`/`m4`), and match `GATE_JOB_TIMEOUT_S = 30 * 60` (`N1`).

---

## 6. Contributor & Agent UX, Resolved Decisions, and Split Build Tickets

### 6.1 PR Body & Template Format (`.github/pull_request_template.md`, `docs/JOIN.md`)

`check_body_rules` (`validation.py:1033`) keeps full backward compatibility for `N = 1` (`Paper: PMC<id>`) while supporting batches cleanly:

- **Single paper (`N = 1`):** `Paper: PMC1234567` (unchanged).
- **Batch (`N > 1`):** Either `Papers: PMC1234567, PMC2345678, ...` (comma/space-separated, wrapping across `Papers:` continuation lines if desired) or repeated `Paper: PMC<id>` lines (`1..25` entries).
  - Exact set equality is required between the PMCIDs declared in the PR body and the `<= 25` touched `papers/<shard>/<PMCID>/` folders. Any mismatch sets `need_owner` (`subtype = blocked` / body rule) on the undeclared or missing folders (or PR-wide `need_owner` if no valid `Paper:`/`Papers:` header exists).
- **`Blocked:` rules (`BODY_BLOCKED_RE`, `common.py:99`):**
  - `Blocked: none` / `no` / empty: no block.
  - `Blocked: <step>, <heading>, <reason>`: blocks the entire PR (`need_owner` on all papers).
  - `Blocked (PMC<id>): <step>, <heading>, <reason>`: sets `need_owner` (`subtype = blocked`) on `PMC<id>` when `PMC<id>` is in the batch. **If `Blocked (PMC<id>):` names a PMCID not present in the batch's touched folders, block the entire PR** (`need_owner` on all papers) so a typo in `PMC<id>` cannot silently bypass a block.
- **Model refusal rule (`docs/JOIN.md`):** If a model declines a paper, stop on that paper at once, omit it from any ready batch PR, and do not bundle declined papers into ready submissions.

### 6.2 Contributor & Agent CLI UX (`a4b`)

- **`a4b check-paper` / `a4b check-review` / `a4b check-data`:** Unchanged per-folder checks during authoring.
- **`a4b submit` (`src/a4b/submit.py`):** Extend `detect_changed_paper_dir` (`submit.py:238`) with `--batch` (`1..25` folders against `origin/main`, refusing `> 25`):
  1. Runs `a4b check-paper` / `check-data` / `check-review` per folder (shared registry load).
  2. Runs local intra-batch checks (`pmid`, `_norm_doi`, `qualified_id`, `DATA_RECEIPT_CAP_PER_DAY` headroom) plus an advisory `gh pr list` duplicate check against open PRs before pushing.
  3. Commits only `papers/<shard>/<PMCID>/` paths onto a clean branch (`batch/<date>-<hash8>`), formats `Papers:` + `Agent:` + `Model:` in the PR body, and opens/updates the PR (`--draft` or `--ready`).
  4. Provides `a4b submit --split-failing <pr_number>` as an optional client helper for splitting out persistent `fail`/`need_owner` folders when a contributor prefers a clean single-paper PR.
- **`docs/JOIN.md` & `docs/playbooks/curate.md` batch mode:** Update multi-paper instructions to group completed, locally checked entries into batches of up to 25 (including mixed new papers + claim reviews + reproductions once `KAN-294` is active) on one branch/PR, while still checking open PRs or `a4b next` leases before starting each paper.

### 6.3 Owner Rulings in Force, Proposed Defaults, and Open Decisions

**Owner rulings in force (`2026-12-10`):**

1. **Merge policy:** **Design B** (partial merge of passing papers via bot PR, no owner hand-merge for batches) is adopted.
2. **Hard prerequisites for `N = 25`:** GitHub App token (`5,000/hr`) and `KAN-291` (incremental dry-run + measured budget) are hard prerequisites before `N = 25` opens.
3. **Single-author batches:** Adopted; `KAN-165` submit service requires its own separate design note.
4. **Flagged papers:** Contributor fixes or splits out flagged papers rather than owner hand-merging batches. *(Single-paper `N = 1` flagged PRs stay under existing owner policy unless separately changed outside `KAN-293`.)*
5. **Deferred batch classes & re-pushes (`N3`, `F9`):** Batches carrying `review_*` or `reproduction_add` stay single-paper until `KAN-294`, and re-pushes re-check remaining unmerged papers in full (`already_merged` paths skip cleanly; hash caching deferred post-launch).

**Proposed design defaults (recommended for sign-off with build tickets):**

- **Additional hard prerequisites before `N = 25` (`Ticket 6`):** Require `KAN-295` (incremental sweep) and `KAN-294` (`Ticket 5e`, serialized merge worker) before enabling `N = 25` (`Ticket 6`), and keep `edit` at `N = 1` until `KAN-294` lands (`m3`, `m4`). *(Note: `merge.py:450-455`'s post-merge duplicate scan remains as a defensive guard, while `KAN-294` prevents concurrent duplicate/slot races.)*
- **Mixed-mode Option C:** Auto-mergeable classes mix freely up to `N = 25` (once `KAN-294` lands); third-party suggestions (`a4b-approve`) stay `N = 1`.
- **Two-App isolation (`N4` Option (a)):** Dedicated read-only GitHub App (`A4B_READ_APP_ID`) for `pushbound`/`gate`; write App (`A4B_APP_ID`) + `bot/batch-merge-*` ruleset strictly inside `merge` / `KAN-294` `merge-worker`.
- **Proposed caps & deadline defaults:** `MAX_PR_COMMITS = 100`, `MAX_SUMMARY_B64_BYTES = 65_536`, `gate` `timeout-minutes: 30` (`GATE_JOB_TIMEOUT_S = 30 * 60` in `sweep_paper_gate.py:31`, `BATCH_JOB_LIMIT_S = 1_740` s from `JOB_START_EPOCH`, `PHASE2_RESERVE_S = 420` s, `EMIT_RESERVE_S = 60` s), `merge` `timeout-minutes: 10` (`15` under `KAN-294`), `DATA_RECEIPT_CAP_PER_DAY = 5` across `merged_24h + batch` (`MAX_RECEIPTS_SCANNED = 5_000`), Europe PMC concurrency `<= 4/job`, `severe_sparse_flag -> need_owner` (`subtype = sparse_suggest`), `KAN-207` failure pause on whole-PR / majority failure, and `stale_checker` capped at `1` re-gate per new `main` SHA (`last_stale_main_sha`).

**Open owner decisions & post-rollout confirmations:**

- **Decision (from `N4`) — Two Apps vs. `GITHUB_TOKEN` for `gate`/`pushbound`:** Approve recommended **Option (a)** (second, strictly read-only GitHub App `A4B_READ_APP_ID` for `pushbound`/`gate`, keeping write keys out of `gate` with full `5,000/hr` read headroom), OR choose **Option (b)** (manage only one write App and keep `gate`/`pushbound` on `GITHUB_TOKEN`, noting `GITHUB_TOKEN` already sits at `~420–690/hr` before `gate`/`pushbound` add `~160–260+/hr`).
- **Outside `KAN-293` (open policy):** Whether a future ticket should allow `a4b-approve <sha>` to release flagged `N = 1` PRs through trusted merge instead of manual hand-merge.
- **Post-App rollout checks:** Confirm Europe PMC REST bulk usage policy at `~1,000–2,000` checks/hr, and confirm whether `pages.yml:7-9`, `trusted_verifications.yml:8-12`, and `ci.yml:7-9` (`ci-${{ github.ref }}` at `:16-18`) fire via `on: push` under the write App token (deduplicating `merge.py:459, 469` dispatches if so, Section 5.1B).

### 6.4 Concrete Follow-Up Jira Build Tickets (`F-i`)

1. **Ticket 1 — Isolated Parallel Checker & Unified Deadline (`scripts/_paper_gate/check.py`, `validation.py`, `common.py`, `scripts/sweep_paper_gate.py`, `.github/workflows/paper_gate.yml`):**
   - Keep `BATCH_MAX_PAPERS = 1` here (raised only in Ticket 6). Build read-only `main` ID/index + pre-staging `main_invalid`/`main_disputed` maps once before workers start, pass `A4B_REGISTRY_INDEX` (`src/a4b/registry.py:10, 48`) to `ProcessPoolExecutor` workers using isolated detached git worktrees and `<= 4` EPMC semaphore, implement union-of-folders `fetch_and_verify_blobs`, enforce intra-batch `pmid`/`doi`/`qualified_id` uniqueness, record `JOB_START_EPOCH` in the first step of `gate`, enforce `BATCH_JOB_LIMIT_S = 1_740` s (`phase1_cutoff = 1_260` s with active worker-process-group `SIGTERM`/`SIGKILL` termination), run `KAN-291` Phase-2 dry-run inside `PHASE2_RESERVE_S = 420` s (`EMIT_RESERVE_S = 60` s, dynamic `SIGALRM` timeout, capped bisection `<= 8` runs, preserved `main_invalid`/`allow_untracked_reviews`/`main_disputed`), and raise `GATE_JOB_TIMEOUT_S = 30 * 60` (`sweep_paper_gate.py:31`) with `timeout-minutes: 30`.
   - *Prerequisites:* `KAN-291` (with measured `N = 25` timing and per-worker peak RSS budget).
2. **Ticket 2 — Batch Verdict Schema, Report & Telemetry (`scripts/_paper_gate/report.py`, `common.py`, `scripts/ci_paper_gate.py`, `.github/workflows/paper_gate.yml`):**
   - Emit `schema_version: 2` `summary_b64` (`65_536` B, `checker_main_sha`, optional `approval_comment_id`, per-folder `tree_id`, `claims_hash`) + upload matching `gate` verdict artifact, emit `pmcids`/`pass_pmcids` outputs, render fixed-vocabulary `Notes` Markdown table + `_safe_fence`/`_break_mentions` detail blocks + `KAN-295`-compatible footer, pass multi-PMCID `paper_ids` to `trusted_verifications.yml`, and emit `KAN-292` `batch_size`/`merged_count` metrics.
   - *Prerequisites:* Ticket 1 (plus `KAN-292` and `KAN-295` for Tier 2 observability and sweep efficiency).
3. **Ticket 3 — Batch Body Rules, Daily Receipt Cap & Fairness Guards (`scripts/_paper_gate/validation.py`, `common.py`):**
   - Support `Papers:` / repeated `Paper:` exact-set matching, `Blocked (PMC<id>):` with out-of-batch PMCID PR-wide block, `DATA_RECEIPT_CAP_PER_DAY = 5` across `main_24h + batch` (`MAX_RECEIPTS_SCANNED = 5_000`), `MAX_PR_COMMITS = 100`, `lookup_original_contributor_id` `commit_sha`/`orig_pr` memoization, and `KAN-207` batch failure-pause semantics.
   - *Prerequisites:* Ticket 2.
4. **Ticket 4 — Batch Contributor CLI & Documentation (`src/a4b/submit.py`, `src/a4b/_cli/curate.py`, `.github/pull_request_template.md`, `docs/JOIN.md`, `docs/playbooks/curate.md`):**
   - Add `a4b submit --batch` (`1..25` folders, intra-batch + advisory open-PR preflight, `Papers:` body generation, `--split-failing` helper), update PR template and batch curation playbooks, and add unit/integration tests.
   - *Prerequisites:* Tickets 1–3.
5. **Ticket 5a — Scoped Dual-App Token Wiring, Bot Identity Audit & Owner Ruleset (`.github/workflows/paper_gate.yml`, `scripts/_paper_gate/common.py`, `report.py`, `scripts/sweep_paper_gate.py`, `scripts/check_site_health.py`):**
   - Wire dedicated read-only App (`A4B_READ_APP_ID`) to `pushbound`/`gate` (Option (a)) and write App (`A4B_APP_ID`, `contents: write`, `pull-requests: write`, `actions: write`) strictly to `merge`/`merge-worker` (never in `gate`), keeping `report`/`queue`/`sweep`/`trusted_verifications`/`pages`/`ci`/`health_check` on `GITHUB_TOKEN` (`41898282`); add `APP_BOT_ID` / `APP_BOT_LOGIN` constants (updating/auditing `_is_gate_bot` at `report.py:232-241`, `_is_trusted_bot` at `sweep_paper_gate.py:132-138`, and `check_site_health.py:34-35` together if any of those jobs ever moves); confirm/deduplicate `F10`/`m5` `on: push` triggers across `pages.yml:7-9`, `trusted_verifications.yml:8-12`, and `ci.yml:7-9`; and configure the **one-time owner/admin repository branch ruleset** on `bot/batch-merge-*` with `APP_BOT_ID` as the sole bypass actor.
   - *Prerequisites:* Owner creates and installs the App(s) and configures the `bot/batch-merge-*` ruleset.
6. **Ticket 5b — Trusted Attribution Trailer Reader (`scripts/_paper_gate/validation.py`):**
   - Update `lookup_original_contributor_id` to resolve `A4B-Contributor-Id` + `A4B-Source-PR` trailers **only** on first-parent `main` commits from merged `bot/batch-merge-*` PRs authored by `APP_BOT_ID` (no `github-actions[bot]` fallback), cross-checked against immutable `api.get_pr(orig_pr)["user"]["id"]`. Must land before or with Ticket 5c.
   - *Prerequisites:* Ticket 5a.
7. **Ticket 5c — Design B Index-Only Partial Merge & Sweep/Gate Exclusions (`scripts/_paper_gate/merge.py`, `validation.py`, `common.py`, `report.py`, `scripts/sweep_paper_gate.py`, `.github/workflows/paper_gate.yml`):**
   - Enable `partial_merge` in `merge` job's `if:` (`paper_gate.yml:176`), implement index-only commit builder (`F-d`, zero worktree checkout), `kind` stability check (`F-d`), per-path `already_merged` (`F-a`), `http.extraheader` `git push` to `bot/batch-merge-<orig_pr>-<sha12>`, `_verify_pr_for_merge` (`APP_BOT_ID` only) + SHA-pinned `PUT /merge` with `405`/`409` retry & stale bot PR/branch cleanup (`F-b`), same-repo `bot/batch-merge-*` App PR exclusions in `sweep_paper_gate.py` & `paper_gate.yml` (`F-b`), `merge` -> `report` output schemas (`F-f`), `stale_checker` status (`F-e`, capped at `1` per new `main` SHA in `sweep_paper_gate.py`), `merge` `timeout-minutes: 10`, and union post-merge checks.
   - *Prerequisites:* Tickets 1–3, 5a, 5b.
8. **Ticket 5d — Interim `N > 1` Merge Concurrency Key (Optional Early-Pilot Bridge) (`.github/workflows/paper_gate.yml`, `scripts/_paper_gate/validation.py`):**
   - Keep `paper-gate-merge-${{ needs.gate.outputs.pmcid }}` when `N == 1`, use PR-number concurrency key when `N > 1`, and refuse `edit`/`review_add`/`review_amend`/`reproduction_add` in `N > 1` batches until Ticket 5e (`KAN-294`) lands.
   - *Prerequisites:* Ticket 5c.
9. **Ticket 5e (`KAN-294`) — Serialized Merge Queue Worker (`merge_worker.yml`, `.github/workflows/paper_gate.yml`, `scripts/_paper_gate/`):**
   - Remove the in-workflow `merge` job (`paper_gate.yml:174-214`), implement single-concurrency `merge-worker` draining FIFO from REST PR + `paper_gate.yml` run listings, bind strictly on event (`pull_request_target`/`workflow_dispatch`/`issue_comment`), workflow path (`.github/workflows/paper_gate.yml`), `head_branch == "main"` on `workflow_dispatch`, and artifact `pr_number`/`checked_sha` (title as pre-filter only), re-verify `tree_id`/`kind`/`checker_main_sha` (`stale_checker` capped at `1` per `main` SHA) and `approval_comment_id` (`N = 1` approvals), coalesce `pages.yml` on burst drain, and lift the `N > 1` restriction on `edit`/`review_add`/`review_amend`/`reproduction_add`. Supersedes Ticket 5d.
   - *Prerequisites:* Ticket 5c.
10. **Ticket 6 — Enable `BATCH_MAX_PAPERS = 25` (`scripts/_paper_gate/common.py`):**
    - Flip `BATCH_MAX_PAPERS` from `1` to `25` once all prerequisites are live and verified on `main`.
    - *Prerequisites:* Tickets 1–4, 5a–5c, **Ticket 5e (`KAN-294`)**, `KAN-291` (measured timing & RSS), `KAN-295`, and Europe PMC bulk-usage confirmation.
