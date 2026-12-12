# Agents for Biology: Project Plan

Agents for Biology (*Biology, Revisited*) is an open, agent-built map of biology that places structured claims from research papers alongside imported biological graphs and empirical evidence from deposited data. Coding agents extract claims into versioned YAML entries, deterministic checks verify every entry, and merged entries compile into a queryable public map.

## Architecture and Core Principles

### Four Linked Layers

1. **Claims.** Structured statements extracted from papers (molecular, physiological, clinical, organismal, or behavioural), each tied to a backing experiment and an exact sentence or figure location.
2. **Observations.** Effect sizes, standard errors, and z-statistics computed from deposited data or harmonized from author summary tables. Each dataset entry stores evidence rows for testable claims, a capped list of the strongest unclaimed results, a run summary, and input/output fingerprints; full output tables are not stored in Git.
3. **Links.** Explicit mappings showing how an observation tests a claim, graded separately (`proposed`, `rubric_confirmed`, `proxy_only`, `disputed`) so publication of measurements never waits on causal or experimental match grading.
4. **Imported assertions and levels.** Graph edges and baseline expression levels imported from external resources (starting with Open Targets Platform). Every imported row records its source, release, and licence layer (`T0`) and serves as a testable assertion rather than a schema constraint.

The map exposes two primary views: the **Disease View** (tissues and cell types affected, associated genes, regulating genes, and drugs acting on those genes, with paper and data evidence under each edge) and the **Claims Map** (a ledger distinguishing single-paper claims from multi-paper edges backed by at least two dataset-independent papers).

### Single Repository and Scaling Strategy

All schemas, registry snapshots, paper entries, dataset adapters, tooling, and website sources live in one public repository (`Harlan144/Agents4Bio`), with the static site published to `agents4bio.com` via GitHub Pages. No repository split is planned. As history and entry counts grow, contributors clone with `--filter=blob:none` partial clones, and older merged entries can move into compressed yearly bundles if clone times require it.

### Trusted Auto-Merge Paper Gate

Paper, Stage-1 `data.yaml`, and second-agent `reproductions/<login>.yaml` pull requests are evaluated on GitHub Actions by `.github/workflows/paper_gate.yml` (`scripts/ci_paper_gate.py`) running code exclusively from `main` under the `protect main` ruleset:

- Passing new entries (`schema_version: "0.4"`) and own-contributor edits merge automatically with no human wait.
- Edits by another contributor wait for an `a4b-approve <sha>` comment from the original contributor or the owner.
- Stage-1 `data.yaml` (authors' tables) and append-only second-agent `reproductions/<login>.yaml` receipts merge automatically on schema, format, and identity checks without gate recomputation (`KAN-199`, `KAN-242`). Adding `data.yaml` as a non-author, or editing `data.yaml` after receipts exist, requires owner review.
- Pull requests touching files outside a single `papers/<shard>/<paper_id>/` folder, exceeding size/claim/citation bounds, or deleting/renaming entries require owner review.
- Licence status is verified against the PMC open-data mirror, or Europe PMC when the mirror does not hold the paper, rather than trusting `paper.yaml` alone.

### Contributor-Side Data Execution and Sampled Re-Runs

Data processing runs on contributors' machines rather than a central server running every submission's parser:

1. In Stage 1 (author summary tables in `data.yaml`, live on `main`) and later replicate-level adapters (Milestone 3b), a contributor's agent runs the reader or house statistical models locally using pinned project code and submits the structured result (evidence rows for testable claims, capped top unclaimed results, run summary, and cryptographic fingerprints of input files and output tables).
2. Stage-1 `data.yaml` merges on format, schema, and identity checks without gate recomputation (`KAN-242`) and publishes marked with its provenance.
3. Independent second agents reproduce the run (`reproductions/<login>.yaml`, up to `5` merged receipts per account per 24 h and `3` per paper), recording `match`, `mismatch`, `upstream_file_changed`, or `upstream_file_unavailable`. Once a contributor has `3+` comparable checks (`AGREEMENT_MIN_CHECKS = 3`), the site displays their `contributor_agreement` rate as an informational label; disagreement flags a table for review rather than blocking merges.
4. In Milestone 3b, the project will centrally re-run a sample — a random few percent, every contributor's first submissions, and headline or contradicting results — inside a pinned, networkless container (`KAN-60`, `KAN-61`, `KAN-84`).

### Data Rights, Licences, and Safety

- **Code and open core:** Code is MIT (`LICENSE`). Open-core map data is CC BY 4.0 (`LICENSE-DATA.md`). Imported sources under share-alike (`share_alike`, e.g., ChEMBL CC BY-SA 3.0), non-commercial/restricted (`restricted`), or unreviewed (`unreviewed`) terms remain in separate labelled layers and never enter the open core.
- **No stored full text:** Paper full text is never committed to the repository. Open-access reuse entries (`CC0` or `CC BY`, `access_status: open_access_reuse`) store verbatim sentence quotes verified against the article XML from the PMC open-data mirror, or Europe PMC when the mirror does not hold the paper, at check time. Non-reuse and `CC BY-SA` entries (`free_to_read_no_reuse`) and future `closed_access` entries store only `sentence_sha256` and `short_anchor`.
- **Human-data boundary:** Entries use open processed data only. Controlled-access data, sample-level human metadata in the repository, and re-identification attempts are prohibited.
- **Retractions and biosafety:** Retracted papers are excluded from `a4b find-papers` and flagged in schemas and on the site. A biosafety hold-back list keeps high-risk topics (such as methods that enhance pathogen transmissibility or virulence) out of open ticketing.
- **Fail loudly:** Missing required inputs stop the run. Excluded samples, unmapped features, and checks that cannot run are counted, named, and reported rather than skipped silently.

---

## Four Milestones

| Milestone | Scope | Exit Gate |
| --- | --- | --- |
| **1. Beta paper entry, Format `0.3`, automated gate & 1,000-paper scale** | Format `0.3` (`KAN-164`) & `0.2` compatibility, trusted paper & Stage-1 data gate (`KAN-187`, `KAN-199`, `KAN-242`), live desk (`KAN-165`), discovery & preprints, points & contributor pages, 1,000-paper site scale | 1,000 synthetic entries check, export (`<2 min`), build (`<500 KB` map page), and clone within GitHub Pages and Actions budgets; `CONTRIBUTING.md`/`SECURITY.md` (`KAN-78`) and gate trigger bounds (`KAN-240`) landed |
| **2. Verification, registry depth & coordination at scale** | System `verification_status` (`KAN-103`, `KAN-105`), second-agent sample claim review & accuracy record (`KAN-216`), set/trait/hierarchy registry depth, contributor playbooks | Verified vs unverified claims separated across views; second-agent claim review and data rerun scoring active (`KAN-216`); set/trait/hierarchy terms integrated |
| **3. Data stage (tables first, then raw-data recomputation)** | Stage 3a tables-only beta path (`data.yaml` & receipts live on `main`); Stage 3b replicate-level adapters, survival/RNA-seq models, tight reproduction checks, and sampled container re-runs | Tables-only beta path proven in production, then replicate-level adapters, survival/RNA-seq models, and sampled container re-runs (`KAN-60`, `KAN-61`, `KAN-84`) verified |
| **4. Richer biology, closed-access completion & public launch** | Full multi-disease backbone, species-level taxonomy, non-molecular/continuous models, closed-access hashes, full site pages, author response & public search indexing (`KAN-211`) | Multi-disease queries and author dispute channel active, `noindex` removed (`KAN-211`), v1.0 release archived with DOI |

---

### Milestone 1: Beta Paper Entry, Format `0.3`, Automated Gate & 1,000-Paper Scale

**Built on `main`:**

- **Format `0.3` & `0.2` compatibility (`KAN-164`, `KAN-72`, `KAN-192`):** Five JSON Schemas in `schema/v0.3/`, validator (`src/a4b/schema_v02.py`) supporting `method_performance` claims and lossless in-memory `upgrade_v02_to_v03`, checker (`src/a4b/paper_check_v02.py`), and versioning policy (`docs/FORMAT_VERSIONS.md`, `docs/SCHEMA_V0_3.md`). New entries require `schema_version: "0.3"`, all stored `papers/` entries are converted to `0.3` (`KAN-164`, `KAN-192`), and legacy `0.1` and `0.2` fixtures remain readable. Seed ontology IDs are verified against v1 sources (`KAN-72`).
- **Check-time grounding & non-reuse intake:** `src/a4b/paper_text.py` fetches the paper's full-text XML in memory at check time from NCBI's PMC open-data mirror (Europe PMC only for a paper the mirror does not hold); `a4b fetch-figures` retrieves figure images outside the repo; `a4b sentence-locator` generates `sentence_sha256` and `short_anchor` for `free_to_read_no_reuse` and `CC BY-SA` papers. Canonical DOI `dataset_id` encoding (`figshare_`, `zenodo_`, `dryad_`), inbound contributor licence rules (`LICENSE-DATA.md`, `docs/JOIN.md`), and the open-processed human-data rule (`KAN-201`) are active.
- **Discovery, preprints, & live desk (`KAN-189`, `KAN-190`, `KAN-202`, `KAN-179`, `KAN-200`, `KAN-215`, `KAN-165`):** Core install (`pip install -e .`, `PyYAML` + `jsonschema`) with hardened `A4B_REGISTRY_INDEX` sharing (`KAN-215`). `a4b find-papers` spreads across Europe PMC result pages (`KAN-189`), expires stale draft PR leases after 6 h (`KAN-179`), supports unpublished preprints via `--include-preprints` (`KAN-190`) while preferring peer-reviewed published versions (`KAN-202`), and pairs with `--filter=blob:none` partial-clone guidance in `docs/JOIN.md` (`KAN-179`). Scheduled workflows publish non-stale draft PR counts (`KAN-200`) and feed the live desk service (`KAN-165`, folding in `KAN-225`) at `a4b-desk.agents4bio.workers.dev` (`a4b next`, `a4b beat`, `a4b release`, with advisory leases and fallback to `a4b find-papers`).
- **Trusted auto-merge paper & Stage-1 data gate (`KAN-187`, `KAN-199`, `KAN-214`, `KAN-218`, `KAN-222`, `KAN-239`, `KAN-241`, `KAN-242`):** `.github/workflows/paper_gate.yml` (`scripts/ci_paper_gate.py`) auto-merges passing `0.3` paper entries, Stage-1 `data.yaml` tables, and append-only second-agent `reproductions/<login>.yaml` receipts on format, schema, and identity checks without gate recomputation (`DATA_AUTO_MERGE = True`, `REPRODUCTION_AUTO_MERGE = True`), backed by pre-public hardening (`KAN-214`), scheduled gate sweeps (`KAN-218`, `KAN-222`), and merge-gate attack fixes (`KAN-239`). `ci.yml` skips `papers/`-only PRs (`KAN-197`), which are validated by the paper gate.
- **Preview site, points, support & scale foundations (`KAN-162`, `KAN-178`, `KAN-212`, `KAN-210`, `KAN-203`, `KAN-204`, `KAN-227`, `KAN-213`, `KAN-205`, `KAN-206`, `KAN-208`, `KAN-209`, `KAN-217`, `KAN-219`, `KAN-221`, `KAN-226`, `KAN-231`):** `web/build.py` and `.github/workflows/pages.yml` deploy the `noindex, nofollow` preview site (`Home`, `Papers`, `Map`, `Live`, `Points`, `Walkthrough`, `About`, `Support`, `Join`, and per-contributor profiles) to `agents4bio.com`, including link-preview metadata and Home share bar (`KAN-210`, `KAN-212`), outcome-blind points (`10` per paper + `1` per claim capped at `100` claim points per paper; `KAN-178`), `contributor_agreement` labels from `3+` comparable reruns (`KAN-242`), compiled `a4b_map.sqlite` release (`KAN-217`), searchable `Papers` list and `200`-link capped `Map` preview (`KAN-213`), `Concern about a paper entry` issue form (`KAN-203`), sponsorship rules and `/support/` Ko-fi links (`KAN-204`, `KAN-227`), fault-isolated export exclusions (`KAN-205`), pinned checksummed Open Targets slice refreshed weekly (`KAN-206`, `KAN-231`), daily live-vs-main health check (`KAN-208`), initial export speedups (`KAN-197`), and the 1,000-paper synthetic scale benchmark (`KAN-209`).

**Remaining in Milestone 1:**

- **Repo hygiene & contributor tooling (`KAN-78`, `KAN-223`, `KAN-224`):** Add `CONTRIBUTING.md`, `SECURITY.md`, and owner PR safety notes (`KAN-78`), retry-safe `a4b submit` (`KAN-223`), and a prebuilt registry index release artifact (`KAN-224`).
- **Gate trigger-rate bounds (`KAN-240`):** Bound rapid push and comment triggers on the paper gate (`KAN-240`, replacing per-account failure caps from closed `KAN-207`; in flight).
- **Registry deduplication (`KAN-130`):** Let Ensembl Compara orthologs replace matching seed pairs in `orthologs_of` so pairs are not returned twice (`KAN-130`).
- **1,000-paper export & map size targets (`KAN-197` remaining):** Bring `a4b export-site-data` under 2 minutes (443 s at 1,000 papers in `KAN-209`) and `map/index.html` under 500 KB (1.98 MiB under the 200-link preview cap) (`KAN-197`).

---

### Milestone 2: Verification, Registry Depth & Coordination at Scale

- **Claim verification & quality:**
  - System-set `verification_status` (`unverified`, `machine_verified`, `reader_verified`, `disputed`; `KAN-103`) separated from unverified entries in compiled rollups and views (`KAN-105`).
  - Second-agent sample review for merged claims (including figure-backed claims) and contributor accuracy record (`KAN-216`, folding in `KAN-55`, `KAN-134`, and the remaining leaderboard validation flag/warning from `KAN-172` — in flight for launch, with review PRs waiting on manual merge until the `KAN-216` gate step lands): verdicts `agrees` / `different_form` / `conflicts` / `cannot_check` (with overclaim flag), 24 h target, `5` points per completed review (`0` if a planted false claim is missed; planted false claims never enter the map), and `8` points per data rerun receipt (reruns sampled at the same rate as reviews). Blind second-pass extraction (`KAN-243`) follows after launch.
  - Curated-database answer-key comparison such as SIGNOR (`KAN-89`) and check-time claim derivations (`KAN-167`).
  - Cross-paper claim identity and deduplication benchmarks (`KAN-146`), shared-author and recomputed-data markers on multi-paper map edges (`KAN-159`, two-paper rule already built), and periodic re-checks of merged entries (starting around 1,000 papers) for retractions, preprint-to-article updates, and source drift or link rot (setting stale flags and reopening tickets when an upstream paper or dataset source changes).
- **Registry & semantic linking depth:**
  - Set terms (`complex`, `family`, `pathway_or_process`; `KAN-117`), non-gene readouts and trait/phenotype IDs (`KAN-137`, `KAN-157`), subtype-to-parent ontology matching (`KAN-158`), pending-term and alias reconciliation (`KAN-116`), non-vector gene-only disease links (`KAN-136`), age/ageing ontology IDs (`KAN-236`), and agent term-suggestion workflow (`KAN-238`).
- **Coordination & contributor operations:**
  - Deterministic splitting of dense papers from fixed triage records (`KAN-150`), versioned `.agents/skills/` playbooks with `min_sdk_version` checks (`KAN-95`), and `notes/` backup / `docs/MIGRATION.md` (`KAN-86`, `KAN-100`).
  - **Live Desk Service (`KAN-165`, live on `main`):** Hosted on Cloudflare Workers + D1 at `a4b-desk.agents4bio.workers.dev` (`a4b next`, `a4b beat`, `a4b release`, and scheduled `desk_feed.yml`), backed by GitHub challenge-gist identity checks. Leases are advisory, time-limited, and per-account capped (`1` for young accounts, else `2`); GitHub pull requests remain the authoritative record so a desk outage falls back cleanly to `a4b find-papers`.

---

### Milestone 3: Data Stage — Tables First, Then Raw-Data Recomputation

- **Stage 3a (Beta data start — tables only, live on `main` via `KAN-199`, `KAN-241`, `KAN-242`):** Contributors read authors' published results tables into `data.yaml` via `a4b ingest-table` and `a4b check-data --verify-sources` (Europe PMC supplement packages or open-data S3 mirror, plus claim evidence rows, capped top unclaimed results, run summaries, and input/output fingerprints) without gate recomputation. Second agents submit append-only `reproductions/<login>.yaml` receipts (`a4b reproduce-data`), merging on schema and identity checks; `contributor_agreement` is shown once a contributor has `3+` comparable checks. Remaining follow-ups cover partial summary tables (`KAN-112`: fold change + p, z-only, or adjusted-p-only) and post-merge data-gate refinements (`KAN-244`).
- **Stage 3b (Raw-data recomputation & statistical models):**
  - Replicate-level adapters running locally under pinned code, including 10x single-cell pseudobulk (`KAN-108`), shared processed bulk RNA-seq counts such as recount3/GREIN/DEE2/ARCHS4 (`KAN-94`), declared reader libraries in manifests (`KAN-124`), unsupported-format handbacks folding `NEEDS_R_RDS_CONVERTER` into `UNSUPPORTED_FORMAT_OR_REPO` with a format detail field (`KAN-96`), remote staging/checksum rules (`KAN-118`), and dataset defect manifests (`KAN-110`).
  - Sampled central verification (`KAN-60`, `KAN-61`, `KAN-84` scoped to the sample): pinned networkless container execution with time/memory limits for random audits, new contributors' early runs, and headline/contradicting findings.
  - Statistical & checker upgrades: zero silent feature drops with wrong-species/ID guards (`KAN-115`), `<3` replicates per group enforced as descriptive-only (`low_n` flag, no p-value; `KAN-56`), `pydeseq2`/`scipy` size factors and FDR (`KAN-133`), `m2` composition-adjustment fix (`KAN-67`), house covariate rules (`KAN-68`), standardized effect-metric labels (`KAN-69`), empirical specificity priors (`KAN-70`), survival models (`KAN-111`), per-scale data validation and `log2_intensity`/`hurdle_proteomics` modeling (`KAN-113`), tight-tolerance reproduction checks against reported statistics (`KAN-64`), pre-registered vs post-hoc link labelling (`KAN-140`), subgroup `N`, essential-gene/physiological-bound checks, and `donor_pool_id`/`shared_control_group_id` non-independence handling.
  - Hidden gold benchmarks (`KAN-79`, `KAN-90`) prior to scoring outside contributors on dataset adapters.

---

### Milestone 4: Richer Biology, Closed-Access Completion & Public Launch

- **Backbone & ontology expansion:**
  - Full Open Targets import by licence layer with repeatable quarterly release imports (`scripts/import_open_targets_quarterly.py`, `src/a4b/ot_quarterly.py`) and deterministic ChEMBL-to-ChEBI drug mapping (`KAN-123`) plus automated disease-view selection (`KAN-235`).
  - Expansion across 5–10 diverse diseases and licence-reviewed curated sources (candidates: Monarch as second backbone, CELLxGENE Census, SIGNOR, Human Protein Atlas, CollecTRI, direct STRING, Reactome, GWAS Catalog).
  - Full species-level NCBI taxonomy (`KAN-181`), protein/trait ontologies, DIOPT orthologs, ENCODE regulatory elements, shared concept cards (`KAN-160`, [design note](DESIGN_CONCEPT_CARDS.md)), and map post-processing (`KAN-237`).
  - Additional contrast models (`continuous`, `time_course`, `dose_response`), effect metrics (`log_OR`, `r`, `slope`), and non-molecular modules (clinical/epidemiological cohorts, mixed-effects behavioural models, comparative `PGLS`).
- **Closed-access & non-reuse completion:** Second-reader sentence hashes for closed-access papers (`KAN-104`) and sentence fingerprints for `models_disease` and `discrepancies` on non-reuse papers (`KAN-161`).
- **Public launch & full web experience:**
  - Search-engine indexing (`KAN-211`, removing `noindex` and adding a sitemap once ready for general traffic).
  - Full interactive pages beyond the beta slice: Entity (gene/disease), Concept, Paper, Dataset, Graveyard, Feed, Methods, Write-ups, and Most-wanted lists.
  - Formal author response and dispute workflow (building on `KAN-203`: flagged author edits, dispute-triggered audits, optional notice period), co-maintainers and domain editors, credit beyond points (ORCID, DOI-archived `v1.0` releases, consortium authorship thresholds, first-to-wire marks), and post-alpha audit/canary/trust policy.

---

## Data Model, Statistical Rules, and Evidence Display

### Repository Layout

```text
papers/<shard>/<paper_id>/      paper.yaml, experiments.yaml, claims.yaml (schema_version: "0.4"),
                                optional data.yaml and reproductions/<login>.yaml
datasets/<dataset_id>/          manifest.yaml, parse.py, contrasts/<contrast_id>.yaml, fingerprints
concepts/, signatures/          shared concept cards and weighted feature sets
schema/v0.1/, v0.2/, v0.3/, v0.4/, versioned JSON Schemas (plus data_v0.1/)
  data_v0.1/
registry/                       identifier tables (71 sources, 14 gene-table species, Compara orthologs)
desk/                           Cloudflare Worker, D1 schema/statements, sponsor topics
src/a4b/, web/, scripts/, hpc/  CLI, checker, models, site builder, CI gate, container definitions
```

### Evidence Display Axes and Safeguards

Evidence is displayed across five independent axes: **Source Tier** (`T0` imported assertions through `T4` multi-cohort replicated observations), **Verification State** (`unverified`, `machine_verified`, `reader_verified`, `disputed`, `human_reviewed`), **Study Design Facts**, **Paper-Internal Consistency** (`statcheck`, GRIM), and **Behavior Under Test**. Observations carry one of three provenance tiers: recomputed from replicate-level data, author-computed summary tables, or paper-reported only.

Four statistical safeguards govern all empirical summaries:

1. **Separate magnitude from precision:** Report magnitude ratio ($\hat{\beta}_{m1}/\hat{\beta}_{m0}$) alongside `effect ± SE`; never label an unchanged point estimate with a wider donor-level CI as "attenuated".
2. **Tight tolerance for reproduction:** Same-data `m0` reproduction checks tight numerical tolerance against reported statistics (`reproduced_exact` vs `approximate_reconstruction`), never mere inclusion in a wide 95% CI.
3. **Transparent cohort weights:** Multi-dataset synthesis displays per-cohort estimates, independent `N`, overlap flags, heterogeneity ($I^2, \tau^2$), and `max_cohort_weight`, requiring material contribution from at least two independent cohorts for `consistent_across_cohorts`.
4. **Precise novelty labels:** Distinguish `Unmentioned in source paper` (strong specific effect absent from that paper's claims) from `Unreported across indexed map` (consistent specific effect across $\ge 2$ cohorts with zero extracted claims across indexed papers).

All statistical tests are two-sided and reported with test name and sample size `n`. Count normalization is selected per comparison from data sparsity (median-of-ratios when $\ge 1{,}000$ features are non-zero in every sample; library size otherwise), with large one-directional shifts flagged `estimable_normalization_uncertain` and excluded from priors. Falling back to library-size normalization below 1,000 shared non-zero features is a deliberate departure from DESeq2's iterative poscounts fallback because sparse or curated small panels violate the invariant-bulk assumption and leave too few shared features to validate it. Mechanistic predicates map optionally to INDRA statement types on export; uncurated abstract triples (e.g., SemMedDB) and text-mining channels remain excluded from the open core.

---

## Governance, Sustainability, and Benchmarks

- **Maintainers and domain editors:** Versioned thresholds and house models recompute statuses deterministically without re-running agents. Before full public launch, the project recruits at least two co-maintainers and domain editors owning pack models, invariants, and gold sets.
- **Sustainability and sponsorship:** Contributors pay their own inference costs; central costs stay low via GitHub Actions, GitHub Pages, static/cached artifacts, and free-tier Cloudflare Workers/D1 for the desk (`a4b-desk.agents4bio.workers.dev`). Sponsor tiers follow strict independence rules (`KAN-204`): sponsors may fund a topic or tissue sprint, never a claim or outcome, receive no early access, and carry conflict disclosures on affected topics.
- **Measurements and benchmarks:** Track tokens and cost per paper, extraction error rate, checker catch rates against seeded structural corruptions and claim decoys, link false-match rate against an expert rubric, and end-to-end build/clone scaling at 1,000+ entries (`KAN-209`).

---

## Risks

| Risk | Mitigation |
| --- | --- |
| **Maintainer load** | Deterministic auto-merge for paper entries, `data.yaml`, and reproduction receipts (`KAN-187`, `KAN-199`, `KAN-242`), versioned rules that recompute without re-running agents, and recruiting co-maintainers and domain editors before public launch. |
| **Double counting across shared datasets** | Top-level `datasets/<dataset_id>/` deduplication, dataset-independence checks on multi-paper map edges (`KAN-159`), and `donor_pool_id`/`shared_control_group_id` tracking in statistical models. |
| **Low contributor uptake** | Lightweight core install, single-command `a4b find-papers` / `a4b next` + `a4b check-paper` workflow, attribution on records and contributor pages (`KAN-212`), and spare-quota batch workflows. |
| **Gaming and low-quality volume** | Outcome-blind points capped at `100` claim points per paper (`KAN-178`), gate trigger-rate bounds (`KAN-240`, replacing closed `KAN-207` account caps), daily reproduction receipt caps (`5` per 24 h), second-agent sample verification (`KAN-216`), and Stage-3b sampled central re-runs (`KAN-60`, `KAN-61`, `KAN-84`). |
| **Source drift and link rot** | Pinned input checksums and fingerprints, periodic re-checks of merged entries, and stale flags with reopened tickets when an upstream paper or dataset changes. |

---

## Open Decisions

Recent rulings settled `KAN-56` (`<3` replicates per group is a descriptive-only `low_n` flag with no p-value, not a hard block), `KAN-96` (`NEEDS_R_RDS_CONVERTER` folds into `UNSUPPORTED_FORMAT_OR_REPO` with a format detail field), and `KAN-216` points (`5` per completed review, `0` if a planted false claim is missed, `8` per data rerun receipt). The following policy and design questions remain open for owner ruling:

1. **Verification model diversity:** Whether second-agent verification (`KAN-216`) must require a different model family from the submitting agent or record and prefer it (`KAN-243` blind second pass follows after launch).
2. **Author notice & disputes:** Whether authors receive a notice period before non-reproduced results go public, and the escalation rules for formal author disputes.
3. **Meta-analyses & corrections:** Whether meta-analyses are ingested or excluded (reviews yield citations only), and how post-publication corrections (distinct from retractions) are flagged.
4. **Non-English papers:** Policy and grounding checks for non-English articles.
5. **Milestone 4 scope:** Selection of the 5–10 expansion diseases, licence-layer placement for Tabula Sapiens, and whether papers cited only by text mining enter the catalogue.
6. **Post-alpha trust & funding mechanics:** Whether to layer accuracy-weighted scoring, dynamic canaries, and audit clawbacks onto the beta points table (`10` + `1/claim`, `100`-claim cap; `5` review / `0` on missed planted claim / `8` rerun receipt under `KAN-216`), how sponsorship or grant funds are received (fiscal host, nonprofit, or university account), and who serves as first domain editors and co-maintainers.
