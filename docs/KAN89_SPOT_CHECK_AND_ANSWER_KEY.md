# KAN-89: Pilot Claim Spot-Check and Curated-Database Answer Key (SIGNOR)

## 1. Dec 2, 2026 Owner Spot-Check Result

### Sampling and protocol
On Dec 1, 2026, four isolated dry-run extractions produced 52 draft claims across four pilot papers (`docs/dry_run_2026-12-01.md`). Before any claim was read, 15 claims were sampled at random within each paper using seed `20261201`:

| Paper | Draft claims | Sampled claims (`n = 15`) | Verified current status (`papers/` and `public_snapshot/papers/`) |
| --- | --- | --- | --- |
| `PMC13690743` (PMID `42918758`) | 15 | `c03, c04, c14, c15` (4) | Not merged (dry-run draft only) |
| `PMC13543902` (PMID `42248552`) | 15 | `c02, c03, c04, c13` (4) | Not merged (dry-run draft only) |
| `PMC12769673` (PMID `41339359`) | 8 | `c02, c03, c04` (3) | Not merged (dry-run draft only) |
| `PMC10724693` (PMID `38107199`) | 14 | `c01, c03, c08, c10` (4) | Merged in Format `0.4` in both `papers/PMC1072/PMC10724693/` and `public_snapshot/papers/PMC1072/PMC10724693/` (identical; 14 claims) |

For each sampled claim, the owner read the extracted fields (relationship, direction, qualifiers, backing experiment, and sample size) alongside its quoted source sentence.

### Counts and confidence interval
- **Right:** `15 / 15`
- **Wrong:** `0 / 15`
- **Right but incomplete:** `0 / 15`
- **Observed error rate:** `0.0%` (`0 / 15`)
- **Two-sided 95% Clopper-Pearson CI:** `0–21.8%` (`[0.0000, 0.2180]`)

### Explicit limits
1. **Quote and extracted fields only:** The check compared each claim's extracted fields against its quoted sentence; full article text and figures were not re-read.
2. **Identifiers excluded:** Most participants in the Dec 1 drafts carried `UNRESOLVED:` placeholders, so identifier grounding was excluded and checked separately upon re-entry of `PMC10724693`.
3. **Measures precision, not omission:** A spot-check of extracted claims detects errors in what was extracted; it does not measure recall (claims or figures missed by the extractor).
4. **Statistical bound:** With `n = 15` and zero observed errors, the two-sided 95% Clopper-Pearson interval (`0–21.8%`) rules out a high error rate (>21.8%) but does not establish a low error rate.

---

## 2. Standing Curated-Database Answer Key: SIGNOR (CC BY 4.0)

### Attribution and data handling
Curated interaction records were queried read-only from **SIGNOR 3.0** (*SIGnaling Network Open Resource*, University of Rome Tor Vergata, `https://signor.uniroma2.it/`), licensed under **CC BY 4.0** (`https://creativecommons.org/licenses/by/4.0/`).

- Live TSV fetched read-only to local scratch on Dec 12, 2026: `https://signor.uniroma2.it/releases/getLatestRelease.php` (October 2026 release: `43,727` interaction rows across `14,333` unique PMIDs) and cross-checked against `https://signor.uniroma2.it/getData.php` (`43,851` rows across `14,367` unique column-21 `PMID` values; `statistics.php` reports `43,999` curated relations and `14,433` curated publications).
- No raw SIGNOR bulk dump is committed to git; only this report and compact synthetic test fixtures under `tests/` are stored in the repository.

### Live SIGNOR vs. merged corpus PMID sweep
Using `src/a4b/answer_key.py` (`scripts/compare_curated_answer_key.py --filter-by-pmid`) and `Registry` normalization (`UniProt` -> `ENSG`/`ENSMUSG` + `one2one` orthologs), we checked whether SIGNOR curates any paper currently in `papers/` or `public_snapshot/papers/`:

| Corpus slice | Entries | Total claims | Entries with `pmid` in `paper.yaml` | Missing `pmid` resolved via Europe PMC | Entries curated in SIGNOR by PMID |
| --- | --- | --- | --- | --- | --- |
| `papers/` (`origin/main`) | 21 | 1,307 | 17 | 4 (`PMC13255847`, `PMC13719796`, `PMC13799533`, `PMC13831616`) | **`0 / 21`** |
| `public_snapshot/papers/` | 211 | 9,940 | 188 | 23 | **`0 / 211`** |
| Dec 1 dry-run pilot papers | 4 | 52 | 4 (`42918758`, `42248552`, `41339359`, `38107199`) | 0 | **`0 / 4`** |

Why overlap is zero: SIGNOR's 14,433 curated publications focus on canonical molecular signaling literature (only 77 of 14,333 PMIDs in the Oct 2026 release have `PMID >= 38000000`), whereas our merged corpus consists primarily of recent 2024–2026 open-access PMC articles plus ~20 earlier longevity, immunology, FAP, and TSC papers that fall outside SIGNOR's curated PMID set.

### Concrete per-paper runs on real merged entries
Running `scripts/compare_curated_answer_key.py --filter-by-pmid` against the live October 2026 SIGNOR TSV on merged Format `0.4` entries yields:

| Entry (`paper_id`, PMID) | Curated SIGNOR rows | Entry biological claims | `matched` | `direction_mismatch` | `curated_only_missed` (omitted) | `entry_only` (outside SIGNOR scope) | Recall |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `PMC10724693` (PMID `38107199`) | 0 | 14 | 0 | 0 | 0 | 14 | n/a |
| `PMC4041451` (PMID `24748662`) | 0 | 77 | 0 | 0 | 0 | 77 | n/a |
| `PMC5730846` (PMID `29127155`) | 0 | 121 | 0 | 0 | 0 | 121 | n/a |
| `PMC13562413` (PMID `42729655`) | 0 | 104 | 0 | 0 | 0 | 104 | n/a |
| All 17 PMID-bearing `papers/` entries | 0 | 1,150 | 0 | 0 | 0 | 1,150 | n/a |

**Interpretation rule (non-invention):** Curated-database comparison measures **omission/recall** against curated interactions (`matched`, `direction_mismatch`, `curated_only_missed`). Claims in `entry_only` reflect phenotypes, physiological measurements, or molecular relationships outside SIGNOR's curation scope and are **never** penalized as inventions or false positives.

### Cross-PMID entity-pair sanity check with `Registry`
To verify `UniProt` -> Ensembl -> `one2one` ortholog normalization on real merged Format `0.4` claims, we also checked `PMC5730846` against SIGNOR's curated `TSC2 -> TSC1` interaction (`SIGNOR-77400`, PMID `10807585`, `TSC2 P49815 -[up-regulates activity | binding]-> TSC1 Q92574`, `DIRECT=t`) using `Registry`:
- `curated_total = 1`, `entry_total = 121`, `matched = 0`, `direction_mismatch = 1` (`PMC5730846.c34`: `TSC1 binds TSC2`, `directness_status = direct_match`, `mismatch_reason = up_vs_complex`), `curated_only_missed = 0`, `entry_only = 120`.
- This surfaces an expected schema difference: SIGNOR encodes complex/co-chaperone binding with a signed activity effect (`up-regulates activity` + `mechanism=binding`), whereas Format `0.4` represents physical association with the unsigned predicate `binds` (`direction: present`).

### Open-access SIGNOR-curated candidate papers for recall benchmarking
To run positive-denominator (`curated_total > 0`) recall benchmarks as bulk extraction expands, the following open-access PMC articles (`isOpenAccess=Y` in Europe PMC) have verified SIGNOR curation in the October 2026 release:

| PMCID | PMID | Year | SIGNOR rows | Scope / Topic |
| --- | --- | --- | --- | --- |
| `PMC4982440` | `27451907` | 2016 | 2 | TSC2 phosphorylation by SGK1 (`Ser1130`, `Ser1132`) |
| `PMC7468253` | `31235817` | 2019 | 1 | TSC2 phosphorylation by PRKAA1 (`AMPK`) |
| `PMC6698386` | `30397315` | 2018 | 40 | Non-canonical SWI/SNF complex interactions |
| `PMC7190357` | `32917631` | 2020 | 75 | CDK12/CDK13 transcriptional regulation |

---

## 3. Offline Comparison Tooling

- Module: `src/a4b/answer_key.py` (`parse_signor_tsv`, `load_format_04_entry`, `compare_entry_with_signor`, `render_comparison`)
  - Enforces regular, non-symlink file reads (`O_NOFOLLOW`, `O_NONBLOCK`, bounded file size, strict UTF-8, YAML alias refusal).
  - Fails loudly on missing required columns, malformed rows, non-`0.4` schemas, `paper_id` mismatches, or mismatched PMIDs.
  - Normalizes `UniProt`, `ChEBI`, `SIGNOR`, and Ensembl IDs via `Registry` (including `one2one` ortholog expansion) or explicit `id_map`, and handles loss-of-function polarity inversion (`knockout`/`knockdown`) vs overexpression/treatment, undirected `form complex`/`binds`, and `DIRECT` flags.
- Standalone CLI: `scripts/compare_curated_answer_key.py`
- Unit tests: `tests/test_kan89_answer_key.py`
