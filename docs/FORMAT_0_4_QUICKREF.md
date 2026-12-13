# Format 0.4 Quick Reference

Compact Format 0.4 spec (`paper.yaml`, `experiments.yaml`, `claims.yaml`; omit `links.yaml`). Quote `schema_version: "0.4"`. Keep `paper.yaml` lines <= 1,000 chars. No YAML aliases (`SafeDumper`: `ignore_aliases = lambda self, d: True`). Keep only core YAML files (+ opt `data.yaml`, `reproductions/<login>.yaml`, `reviews/<login>.yaml`) in `papers/<shard>/PMC<id>/`. Full spec: `docs/SCHEMA_V0_4.md`, `docs/PROCEDURE.md` (`docs/JOIN.md`/playbooks win on commands).

## 1. `paper.yaml`
Required: `schema_version: "0.4"`, `registry_version` (line 1 of `registry/seed_terms.yaml`), `paper_id` (`PMC...`/`PMID...`/`DOI_...`), `kind`, `title` (5–1000 chars), `year` (1900–2100), `access_status`. Opt: `pmid, pmcid, doi, journal, license` (`CC-BY-4.0`, `CC0-1.0`), `preprint_of, retracted`, `provenance: {contributor, agent, model}` (ask your human if your tool hides your model name; never `"undisclosed"` or a guess). Forbids `migrated_from`, `unknown_from_v0_1`.
- **`paper_kind` (`kind`):** `research, review, meta_analysis, method_or_resource, case_report` (`review` refused by `a4b check-paper`).
- **`access_status`:** `open_access_reuse` (CC0/CC BY), `free_to_read_no_reuse` (CC BY-NC/BY-SA/none), `closed_access`.

## 2. `experiments.yaml`
Required: `schema_version: "0.4"`, `paper_id`, `models: []`, `contexts: []`, `experiments: []`.
- **`models[]`** (`model_id, taxon, perturbations, delivery, models_disease`): lasting engineered systems (`perturbations: []` for grafts); disease goes in `models_disease[]` (`{disease: {kind: disease, label, id?}, quote}` or non-reuse `sentence_sha256`+`short_anchor`), not `context.disease_state`.
  - **`delivery`** (`{mode, driver?, site?}`): `germline, conditional, site_delivered, systemic, in_culture, not_stated` (`conditional` -> `driver`; `site_delivered` -> non-empty `site` of `anatomy`).
- **`contexts[]`** (`context_id, taxon, anatomy: [], cell_type: [], model_system, sex, age_or_stage`; opt: `model_id, host_taxon, strain_or_population, putative_source_organ, cell_line, disease_state`): `taxon`/`host_taxon` = `NCBITaxon:<digits>`; empty lists `[]`.
  - **`model_system`:** `human_in_vivo, human_primary_ex_vivo, human_organoid_or_stem, human_cell_line, animal_in_vivo, animal_primary_ex_vivo, animal_cell_line, plant_whole_organism, plant_cell_or_tissue_culture, microbial_culture, cell_free, in_silico`.
  - **`sex`:** `female, male, hermaphrodite, mixed, not_reported`. **`disease_state`:** `{kind: disease, label, id?}`, `healthy`, or `null`.
- **`experiments[]`** (`experiment_id, locator, assay, design, context_id, reported_n, reported_unit, data_availability`; opt: `variable, datasets`):
  - `assay`: registry `OBI:`/`EFO:` ID or `UNRESOLVED:<words>`. **`reported_unit`:** `donor, animal, independent_culture, litter, cage, well, cell, population, plant, patient, event, not_reported`. **`data_availability`:** `{kind, accession_or_file?}` (`deposited_accession, supplementary_table, source_data_file, not_deposited`).
  - **`design`:** applied (`randomised_controlled_trial, non_randomised_intervention, controlled_laboratory_experiment`) or non-intervention (`prospective_cohort, retrospective_cohort, case_control, cross_sectional, case_series, comparative_phylogenetic, meta_analysis, simulation, mendelian_randomisation, in_silico_reanalysis`).
  - `variable`: `{action, entity, detail?, dose?, time?, delivery?}` — needs `delivery` (e.g. `{mode: in_culture}`) unless repeating a perturbation of its context's `model_id`.
  - **`datasets[]`:** `{dataset_id?, repository?, use, described_as, source_kind, locatable}` (`use`: `deposited, reused`; `source_kind`: `repository, web_tool, atlas, consortium`). `dataset_id` (`^[A-Za-z0-9][A-Za-z0-9_-]*$`, bare accession e.g. `GSE000000`, drop `.v1.p1`) required if `locatable: true`; `repository` required when `locatable: true` & `source_kind: repository`. DOI deposits: `figshare_<id>`, `zenodo_<id>`, `dryad_<tok>` (`.`/`/`->`_`). Open processed/summary human data only (never dbGaP/EGA or individual-level data).

## 3. `claims.yaml`
Required: `schema_version: "0.4"`, `paper_id`, `claims: []`. Opt: `discrepancies: []` (omit `citations`).

### Biological Claims (`claim_kind: biological`, default)
Required: `claim_id, subject, predicate, object, direction, context_id, claim_type, asserted_strength, author_certainty, backed_by` (`experiment_id[]`, >=1 in `context_id`), `rests_on, locator`. Opt/cond: `significance` (result claims), `comparison` (result claims with effect/association predicates), `reported_stats, magnitude, conditions, qualifiers, notes`, `supported_by_claims` (result IDs on `interpretation` only). Never set `verification_status` (`unverified, machine_verified, reader_verified, disputed`).
- **`claim_type`:** `quantitative_result, qualitative_result, interpretation, hypothesis, method, open_question` (`quantitative_result` iff `reported_stats` has a number, `{value, relation}` p-value, or `ci` outside `stars, threshold_p, read_from_figure, approximate, *_at_most`).
- **`asserted_strength`:** `causal, associational, descriptive`. **`author_certainty`:** `demonstrated, suggested, speculated`.
- **`significance`:** `significant, not_significant, nominal, asserted_without_test, not_tested, not_reported` (`nominal`: raw < threshold, adjusted >= threshold; 0.05 default).
- **`rests_on`:** `text, figure, both` (table-only = `figure`; `both` = sentence states result AND panel/table shows it).
- **`direction`:** `increase, decrease, "null", bidirectional, present, absent, not_stated` (quote `"null"`).

### Predicates & Allowed Directions
- **Applied effect** (applied perturbation only; bare `chemical`/`exposure` refused): `increases` (`increase`), `decreases` (`decrease`), `no_effect_on` (`"null"`), `required_for, sufficient_for`.
- **Association** (`continuous` sorts `subject`/`object` alphabetically): `positively_associated_with` (`increase`), `negatively_associated_with` (`decrease`), `not_associated_with` (`"null"`; also absent `two_group`), `associated_with` (`not_stated`).
- **Other comparison:** `differs_between` (`increase, decrease, not_stated`), `enriched_in` (`increase, decrease, present`; `gene_set` subject; `pathway_or_process, cellular_component, gene_set` object; `associational`), `predicts` (`present`; biomarker AUC/C-index), `mediates, moderates`.
- **Descriptive:** `binds, component_of, expressed_in` (`present, absent`); `localizes_to` (`present, absent, increase, decrease, "null"`); `marker_of, precedes, occurs_in` (`present`); `modifies, under_selection_in, conserved_across, gained_in, lost_in`.

### Participants, Perturbations, Conditions, Comparisons, Stats
- **Participant** `{kind, label, id?, ...}` (omit `id` if unresolved; never `UNRESOLVED:`):
  - Resolved: `gene, rna, protein` (species gene ID; opt `taxon` for `host_taxon`/transgene; opt `form`), `chemical` (`CHEBI:<n>`), `disease` (`MONDO:<7d>`), `anatomy` (`UBERON|PO|WBbt:<7d>`), `cell_type` (`CL:<7d>`), `phenotype` (`MP:<7d>`, seeded `EFO:` [`age`, `aging`], seeded `OBA:` [`life span determination trait`], `WBPhenotype:`; opt `unit` e.g. `years, months, weeks, days, hours`), `organism` (`NCBITaxon:<n>`).
  - Special/ID-less: `gene_set` (`source`+`id` or `defined_as`), `pathway_or_process` (opt seeded active `GO:<7d>`: `GO:0090398, GO:0090399, GO:0008340`; `GO:0007568` obsolete/refused), `measured_outcome` (opt `measures, unit`), `other` (needs `description`), `complex, variant, cell_line, exposure, cellular_component`.
- **`form`** (`gene, rna, protein`): `{modifications?: [{type, residue?, position?}], isoform?, relative_to_total?: true}` (`type`: `phosphorylation, ubiquitination, sumoylation, hydroxylation, acetylation, glycosylation, methylation, cleavage, other`; `residue`: 1 uppercase letter; `relative_to_total: true` needs `modifications`).
- **Perturbation** `{action, entity, detail?, dose?, time?}`: **`action`:** `knockout, knockdown, overexpression, mutation, treatment, other` (`mutation` needs `detail`; genetic actions -> `gene`, or `rna` for ncRNA; `treatment` refuses `gene, disease, phenotype, measured_outcome, gene_set, pathway_or_process, cellular_component, variant`).
- **Quantities (`dose, time`):** `{value, unit}`, `{min, max, unit}` (`min <= max`), `{label}` (finite numbers). Treatment dose/duration -> perturbation; measurement time -> `comparison.time`; trend ranges -> `comparison.dose` (`dose_response` only) / `comparison.time` (`time_course`). Dose range on perturbation only on `dose_response`.
- **`conditions[]`:** `{role, entity}` (no `dose`/`time`; `role`: `requires, abolished_by, rescued_by, only_in, under, with, via`; applied `chemical`/`exposure` in `under, with, abolished_by, rescued_by` must be a perturbation).
- **`comparison`:** `{type, comparator?, time?, dose?, adjusted_for?}` (`type`: `two_group` [needs `comparator`], `multi_level, continuous, time_course, dose_response, survival`). Unadjusted vs `adjusted_for` -> 2 claims.
- **`reported_stats`:** `p_value` (`0..1` or `{value, relation}`: `below, equal, above`), `stars` (`1..4`), `ci: {low, high, level?}` (`low <= high`; `level` percent `>1` & `<100`, e.g. `95`), `numerator, denominator` (`0 <= num <= den`; rates use unit keys), `read_from_figure, approximate`. Free keys: `p_adjust, p_at_most, p_adjust_at_most, threshold_p, auc, c_index`.
- **`qualifiers`:** forbids `dose, time, comparison, comparator, condition, conditions, requires, only_in, under, with, via, rescued_by, abolished_by, significance, form, verification_status`.

## 4. `open_question`, `absent`, `method_performance`, `discrepancies`
- **`open_question` (0.4+):** Author-stated unsolved biological questions only (limitations go in `notes` on findings). Mandatory `direction: not_stated`; any biological predicate. Forbids `significance, reported_stats, magnitude, comparison`. Both `subject` and `object` need resolved `id` (`gene_set`: `source`+`id`; id-less kinds & `kind: method` refused). Text `locator` grounding required even with `rests_on: figure`. Paraphrase `notes`. 0 points.
- **`absent`:** Relation authors looked for and reported absent (not unmentioned items/reagent controls). Only with `expressed_in, binds, component_of, localizes_to` (never `marker_of`). Compares nothing (`significance: not_tested`, `asserted_strength: descriptive`).
- **`method_performance` (`claim_kind: method_performance`):** Method/model/assay benchmarks (graph-isolated; single biomarker AUC stays biological `predicts`). Req: `claim_id, claim_kind, method, task, comparison_outcome, metrics, significance, evaluation_split, context_id, backed_by, rests_on, locator`. `method: {kind: method, label, version?}`; `task: {label, outcome_ref?, assay_ref?, target_entity?}`; `comparison_outcome`: `outperforms, underperforms, equivalent, mixed` (need `comparator`) or `standalone` (forbids it); `metrics`: 1–20 `{name, higher_is_better, method_value|delta}`; `evaluation_split`: `held_out_external, held_out_internal, cross_validation, authors_own_data, synthetic_or_simulation, unclear`. Opt: `split_notes, is_authors_own_method, dataset_count`, `house_model_setting_ref: [{setting, relation, note?}]` (`setting`: `models.count_normalization, models.log_transform, models.m0_unadjusted, models.m1_covariates, models.m2_composition, models.fdr_method, models.pseudobulk_aggregation, models.survival_model`; `relation`: `supports, challenges, informs`), `notes`.
- **`discrepancies[]`:** `{discrepancy_id, kind, statements, claim_ids}` (`kind`: `within_paper, paper_vs_repository`; 2 statements, no verdict; repo statement: `{quote, repository, accession, field}`). Text vs panel: sentence wins direction, and significance unless panel prints p (`rests_on: both`). Figure statement sets `read_from_figure: true` with your description in `quote`.

## 5. Lookups, Non-Reuse & Pitfalls
- **Lookups:** Batch (single registry load, concise lines, default `--limit 3`, filters out only phenotypes outside the schema's accepted prefixes): `a4b lookup --batch --compact --taxon NCBITaxon:<n> "gene:<symbol>" "disease:<label>" ...` (or stdin one per line; `--kind <k>` default, `--limit <n>`). Single: `a4b lookup "<term>" --kind <kind> --taxon NCBITaxon:9606` (use `--kind phenotype` for `age` -> `EFO:0000246`). Organisms: `a4b lookup-taxon "<name>"` (`--online` / `a4b fetch-taxonomy`). `--kind gene` covers gene/RNA/protein; phenotypes take `MP:`, seeded `EFO:`, seeded `OBA:`, or `WBPhenotype:` (`--compact` keeps all four; ignore `not_a_format_0_2_phenotype_id` only for unaccepted prefixes). Never coin IDs.
- **Non-reuse (`free_to_read_no_reuse`, `closed_access`):** zero paper sentences anywhere (incl. PR body). Replace `quote` on text locators, `models_disease`, and paper-text discrepancies with `sentence_sha256`+`short_anchor` (<=8 words) from `<A4B_TEXT_CACHE>/PMC<id>.sentences.tsv` or `a4b sentence-locator PMC<id> < <outside_file>`. Paraphrase free text (<9 consecutive paper words; <=1 `short_anchor`/sentence). On `open_access_reuse`, copy exact `quote` from checker text (`A4B_TEXT_CACHE`, PMC mirror first, Europe PMC fallback; invisible `Cf` chars may be stripped).
- **Rules & pitfalls:** Walk every `## Results` subsection and main Figure/Table (gate bounces `suggest` if <1 claim/main figure on >=3-figure, >=2,500-word papers with uncovered figures). Skip baseline tables, residual categories, example traces, unquantified lists, QC plots, >20-row grids, unbacked conclusions, set membership/size (`defined_as`), unexperimented variants. Two-group observation -> `differs_between` (object = disease/tumour/high/later/adverse), never `positively_associated_with` (`two_group`). Survival HR >1 -> `negatively_associated_with`, `decrease`. Phospho -> `protein`+`form` (`relative_to_total: true`). Engineered background -> `model`; differing arm -> `subject`; shared treatment -> `conditions`. Resistant line -> `differs_between`. Unmarked items != nulls; `ns` -> 1 grouped null (`rests_on: figure`). Curve+IC50 -> 1 claim. Avoid: unquoted `0.4`/`null`, YAML aliases, missing `delivery` on non-model `variable`, bare `chemical` on effect predicate, string `p_value`/`stars`, fractional `ci.level`, `open_question` with `significance`/unresolved entity.

## 6. Minimal Format 0.4 Skeleton
```yaml
# paper.yaml
schema_version: "0.4"
registry_version: "2026.12.ensembl-verified-v0.2"
paper_id: "PMC0000004"
kind: research
pmcid: "PMC0000004"
title: "Fixture study of FAKE_GENE_1"
year: 2026
access_status: "open_access_reuse"
license: "CC-BY-4.0"
provenance: {contributor: "your-login", agent: "your-tool", model: "your-model"}
# experiments.yaml
schema_version: "0.4"
paper_id: "PMC0000004"
models: []
contexts: [{context_id: ctx1, taxon: "NCBITaxon:9606", anatomy: [], cell_type: [], model_system: human_in_vivo, sex: mixed, age_or_stage: adult}]
experiments: [{experiment_id: e01, locator: "Figure 1A", assay: "UNRESOLVED:RT-qPCR", design: case_control, context_id: ctx1, reported_n: 40, reported_unit: patient, data_availability: {kind: not_deposited, accession_or_file: null}}]
# claims.yaml
schema_version: "0.4"
paper_id: "PMC0000004"
claims:
  - {claim_id: PMC0000004.c01, subject: {kind: rna, label: FAKE_GENE_1}, predicate: differs_between, object: {kind: disease, label: fixture disease A}, direction: increase, context_id: ctx1, comparison: {type: two_group, comparator: {label: healthy}}, significance: significant, claim_type: quantitative_result, asserted_strength: associational, author_certainty: demonstrated, backed_by: [e01], reported_stats: {p_value: {value: 0.001, relation: below}}, rests_on: both, locator: {section: Results, figure_or_table: "Figure 1A", quote: "Exact sentence."}}
  - {claim_id: PMC0000004.c02, subject: {kind: gene, label: FAKE_GENE_2, id: ENSG00000000002}, predicate: increases, object: {kind: disease, label: fixture disease A, id: MONDO:0000001}, direction: not_stated, context_id: ctx1, claim_type: open_question, asserted_strength: causal, author_certainty: speculated, backed_by: [e01], rests_on: text, locator: {section: Discussion, quote: "Whether FAKE_GENE_2 increases fixture disease A remains open."}, notes: "Authors ask if FAKE_GENE_2 worsens fixture disease A."}
```
