# Blind Second-Pass Extraction (`KAN-243`)

## Purpose

Sampled claim verification (`KAN-216`) checks whether claims already present in `claims.yaml` are supported by the paper, so it can catch errors of commission or overclaiming but cannot measure errors of omission. Blind second-pass extraction complements `KAN-216` by measuring how many distinct findings a primary contributor omitted from a merged paper.

## Workflow

1. **Blind extraction:** A second contributor agent receives only the paper source (PMCID / full text / figures, or the same open-access text permitted by `access_status`) and extracts claims *without reading* the existing `claims.yaml`, `experiments.yaml`, or `reviews/` in the merged paper folder.
2. **Candidate output:** The blind reader writes a candidate `claims.yaml` (following `schema/v0.3/claims.schema.json`) to an isolated staging path outside the merged entry.
3. **Deterministic comparison:** `a4b compare-blind <primary_claims_path> <blind_claims_path> [--json]` (backed by `a4b.blind_pass.compare_claim_sets`) pairs the merged primary claims against the blind candidate claims and reports `matched`, `direction_conflicts`, `primary_only`, `blind_only`, and summary metrics.
4. **No silent overwrite:** Blind-only findings are surfaced as candidate additions or informational omission counts. They do not automatically mutate the merged `claims.yaml`.

## Matching Rubric

Primary and blind claims are paired deterministically 1-to-1 within normalized finding keys:

1. **Normalized participant endpoints (`subject`, `object`):**
   - Preserve participant `kind` (`gene`, `rna`, `protein`, etc.) and any structured `form` field (such as phosphorylated vs total protein) without inferring a form cue from surface label text.
   - When a participant carries a resolved `id`, match on `(kind, id.strip().casefold())` so label synonyms and CURIE casing differences (`HGNC:11998` vs `hgnc:11998`) pair cleanly while distinct modalities (`rna` vs `protein`) stay separate.
   - When `id` is absent (unresolved entity), normalize `label` by trimming, collapsing internal whitespace, and casefolding (including nested `measures` and `defined_as` when present).
   - For perturbations, include the normalized `action` alongside the normalized target `entity`, excluding free-text `detail` and `description` as well as `dose`, `time`, `unit`, and `taxon` (while ignoring `context_id`, `comparison`, and `conditions`).
   - For symmetric association predicates (`associated_with`, `positively_associated_with`, `negatively_associated_with`, `not_associated_with`), order the two endpoints canonically so swapped subject/object order still pairs.
2. **Predicate family and direction normalization:**
   - Applied-effect predicates (`increases`, `decreases`, `no_effect_on`) share the `effect_on` finding family; association predicates and `differs_between` share the `associated_with` family (`comparison` is ignored when computing the blind-pass family); all other predicates keep their normalized predicate name.
   - Directions are normalized to canonical schema values (`increase`, `decrease`, `null`, `bidirectional`, `present`, `absent`, `not_stated`), inferring polarity from signed predicates when `direction` is omitted.
3. **Optional locator proximity tie-breaking:**
   - When multiple claims share the same `(subject, predicate_family, object)` tuple, candidate pairs prefer exact direction matches first, then rank by `locator.sentence_sha256` exact match, normalized `locator.short_anchor` overlap/match, and normalized `locator.section` match, breaking remaining ties deterministically by `(claim_id, index)`.
4. **Pair outcomes:**
   - `matched`: same normalized finding key and same normalized direction.
   - `direction_conflicts` (`different_direction`): same normalized finding key with conflicting direction (for example `increases` vs `decreases`, or `increase` vs `null`). Counted as a direction conflict, **not** as an omission.
   - `primary_only`: present only in the primary `claims.yaml`.
   - `blind_only`: present only in the blind candidate `claims.yaml` (omission by the primary pass).

## Contributor Omission Metric

For a set of papers attributed to a contributor:

```text
total_unique_findings = matched + direction_conflicts + primary_only + blind_only
omission_rate = blind_only / total_unique_findings   # 0.0 when total_unique_findings == 0
```

- **Informational only, never punitive:** Points remain outcome-blind (`KAN-178`). Omission rate reflects extraction completeness relative to an independent reader and never deducts points or triggers penalties.
- **Minimum paper threshold:** Per-contributor `omission_rate` is surfaced (`float`) only once a contributor has at least `min_papers` (default `5`) blind-compared papers; below that threshold `aggregate_contributor_omissions` returns `omission_rate: None`.

## Independence and Integrity Rules

- **Distinct numeric GitHub user ID:** The blind reader must differ by numeric GitHub user ID from the paper's original contributor (matching the numeric ID independence rule used in `KAN-216` reviews and `KAN-242` data reproductions). Self-comparisons fail loudly.
- **Model diversity (owner ruling 2026-12-06):** Record both primary and blind `model` / model family metadata; using a different model family from the primary extraction is preferred and tracked, without hard-blocking contributors when only one model family is available.
- **Fail loudly:** Non-mapping YAML documents, missing `claims` lists, non-mapping claim entries, invalid thresholds, or self-blind-pass IDs raise `BlindPassError` rather than emitting partial metrics.
