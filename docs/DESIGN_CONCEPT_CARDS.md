# Concept Cards (`KAN-160`)

Design note for shared biological concept cards (`CONCEPT:<slug>`), reusing the existing `KAN-116` / `KAN-238` proposal and reconciliation pipeline, ahead of Phase 2 schema and code changes.

---

## 1. Goal and Relationship to Existing Repo Artifacts

### Why Concept Cards Exist

In `schema/v0.4/claims.schema.json`, a claim's `subject` and `object` must pick one of 18 participant kinds (`gene`, `rna`, `protein`, `chemical`, `disease`, `anatomy`, `cell_type`, `phenotype`, `organism`, `complex`, `variant`, `cell_line`, `exposure`, `pathway_or_process`, `cellular_component`, `gene_set`, `measured_outcome`, `other`). None of those kinds captures general-biology theories, evolutionary principles, or cross-pathway conceptual frameworks:

- `pathway_or_process` resolves only to active Gene Ontology (`GO:`) biological process terms.
- `phenotype` resolves only to `MP:`, `EFO:`, `OBA:`, or `WBPhenotype:` trait/phenotype terms.
- `gene_set` represents a concrete list of genes (`source` + `id` or `defined_as`).
- `other` carries no shared identifier and is intentionally scoped to a single paper by `a4b.claim_identity.claim_node` (`<paper_id>:other:<key>`), so two papers naming the same principle as `other` never join across the map (`a4b.site.claims_map`).

**Scope:** Concept cards cover **general biology** across evolutionary, cellular, genetic, physiological, and systems biology—not a single disease or subfield. Every concept card and worked example must come from **published work**; unpublished hypotheses or internal drafts are never eligible (`docs/JOIN.md`).

### Alignment with Existing Artifacts

This design builds directly on four pieces already present on `main`:

1. **`concepts/` and `registry/seed_terms.yaml`:** The repository already contains `concepts/mtor_atf4_stress.yaml` defining `CONCEPT:ATF4_STRESS_AXIS`, operational definition `DEF:ATF4_MEAN_Z_V1`, and signature `SIG:ATF4_TARGETS_V1`. Today `scripts/build_seed_registry.py` hardcodes that single `CONCEPT:ATF4_STRESS_AXIS` entry into `registry/seed_terms.yaml` with `"type": "concept"` and relation `DEF:ATF4_MEAN_Z_V1 operationalizes CONCEPT:ATF4_STRESS_AXIS`, while `src/a4b/registry.py` reads `registry/seed_terms.yaml` without scanning `concepts/*.yaml` (only `src/a4b/models.py` reads `concepts/*.yaml` today, solely to map `signature_ref` to `definition_id`). Dynamically loading `concepts/*.yaml` into `Registry` / registry builds is Phase 2 work.
2. **Existing ID guardrails:** `src/a4b/server/node_ids.py` (`_STRICT_ONTOLOGY_PATTERNS`) and `web/assets/map_network.js` (`STRICT_ENTITY_CURIE_PATTERNS`) already validate `^(?:CONCEPT|DEF|SIG):[A-Za-z0-9_.-]{1,40}$` as strict canonical identifiers; `node_ids.py` additionally reserves `CONCEPT:`, `DEF:`, and `SIG:` in `_RESERVED_COLON_PREFIX_RE`, while `isValidEntityCurie` in `web/assets/map_network.js` rejects all unknown colon-containing IDs (`val.indexOf(':') >= 0` outside `STRICT_ENTITY_CURIE_PATTERNS`).
3. **Conclusions in `docs/SCHEMA_V0_4.md`:** The `Conclusions` section already specifies: *"A conclusion the authors draw from their results is a claim of type `interpretation`. It names an entity or a concept as any claim does, and it lists in `supported_by_claims` the IDs of at least one result claim in the same file. Only interpretation claims carry this list. A conclusion that no result claim backs is not entered."* Enforced today by `a4b.schema_v02.check_supported_by_claims`.
4. **Milestone 4 target in `docs/PROJECT_PLAN.md`:** Shared concept cards (`KAN-160`) feed dedicated `/concepts/` pages alongside `claims_map.json` (`src/a4b/site.py`) and FTS search (`src/a4b/server/fts.py`).

### Result Claims vs. Theory / Conclusion Claims

Concept cards separate empirical measurements from theoretical framing without losing the link between them:

- **Direct empirical findings (`quantitative_result`, `qualitative_result`):** Experiments measuring genes, chemicals, phenotypes, or `measured_outcome` readouts keep their concrete biological participant kinds. A result claim names a `CONCEPT:<slug>` only when the paper tests an operationalized definition listed in the card's `testable_definition` / `definitions[]` (for example, scoring `DEF:ATF4_MEAN_Z_V1` on a dataset).
- **Author conclusions (`interpretation`) and hypotheses (`hypothesis`):** When authors argue that empirical results illustrate or support a general biological principle (such as **antagonistic pleiotropy** or **synthetic lethality**), that statement is entered as `claim_type: interpretation` with `subject` or `object` of `kind: concept`, and `supported_by_claims` pointing to the backing `quantitative_result` / `qualitative_result` claim IDs in the same `claims.yaml`. Unbacked conceptual statements remain refused.

---

## 2. Concept ID Format, Kind Semantics, Namespace, and Schema Compatibility

### Identifier Format and Strict Separation

- **Canonical concept ID:** `CONCEPT:<SLUG>`, matching `^CONCEPT:[A-Z0-9][A-Z0-9_.-]{1,39}$` (within the 40-character suffix limit already enforced by `a4b.server.node_ids._STRICT_ONTOLOGY_PATTERNS`). Uppercase ASCII `SNAKE_CASE` (`A-Z`, `0-9`, `_`) is standard—for example `CONCEPT:ANTAGONISTIC_PLEIOTROPY`, `CONCEPT:SYNTHETIC_LETHALITY`, `CONCEPT:ATF4_STRESS_AXIS`.
- **File mapping:** Each canonical card lives at `concepts/<slug_lower>.yaml`, matching its `concept_id` 1-to-1 (for example, `CONCEPT:ANTAGONISTIC_PLEIOTROPY` in `concepts/antagonistic_pleiotropy.yaml`).
- **Namespace separation:**
  - `CONCEPT:` identifies shared biological concepts only (`kind: concept`, registry `type: concept`).
  - `DEF:` (`type: operational_definition`) and `SIG:` (`type: signature`) remain separate namespaces inside `concepts/` / `signatures/` and never act as participant `id` values in `claims.yaml`.
  - Ontology and gene namespaces (`GO:`, `MONDO:`, `MP:`, `EFO:`, `OBA:`, `CHEBI:`, `HGNC:`, `ENS*G`, etc.) stay strictly confined to their own participant kinds; Phase 2 updates both `a4b.schema_v02.REGISTRY_TYPE_BY_KIND` (`dict[str, set[str]]`, adding `"concept": {"concept"}` so cross-kind ID mismatches fail loudly in `a4b.schema_v02._check_entity_in_registry`) and `a4b.term_proposals.REGISTRY_TYPE_BY_KIND` (`dict[str, str]`, adding `"concept": "concept"` for `scripts/triage_term_proposals.py`).
  - **Strict-kind & label-resolution invariant (`src/a4b/claim_identity.py`):** Because `CLAIM_STRICT_ID_KINDS` (`src/a4b/claim_identity.py:114`) is derived directly from `(*REGISTRY_TYPE_BY_KIND, "gene_set")` minus `CLAIM_OPTIONAL_ID_KINDS`, adding `"concept"` to `schema_v02.REGISTRY_TYPE_BY_KIND` automatically places `"concept"` in `CLAIM_STRICT_ID_KINDS`. In `claim_thing` (`claim_identity.py:305, 324`), any unresolved strict-kind participant receives `per_paper=True`, which skips `surface_aliases` (`if use_aliases and not per_paper`); furthermore, `validate_map_aliases_doc` (`src/a4b/map_postprocess.py:262-263`) forbids `_ID_KIND_SET` kinds in `registry/map_aliases.yaml`. Phase 2 therefore keeps `"concept"` in `CLAIM_STRICT_ID_KINDS` (so uncurated labels remain paper-scoped) AND adds an explicit **label-to-concept resolver** `_resolve_concept_label_ids(reg, label)` gated by `resolve_concept_labels: bool = False` in `claim_identity.py` (analogous to `_resolve_gene_label_ids` / `resolve_gene_labels` at lines 175–237 and 290–297) that runs **before** `per_paper=True` is assigned.
  - `UNRESOLVED:` and `PENDING:` remain banned inside participant `id` fields (`claims.schema.json`, `schema_v02.py`, `node_ids.py`).

### Schema Rules for `kind: concept` in `claims.yaml`

Adding `"concept"` to `$defs/kind` in `schema/v0.4/claims.schema.json` (and syncing `FORMAT_0_4_QUICKREF.md`, `SCHEMA_V0_4.md`, `src/a4b/schema_v02.py`, `src/a4b/claim_identity.py`, `src/a4b/term_proposals.py` [`TARGET_KINDS`, `ID_KINDS`, `PROPOSAL_TYPES`, `REGISTRY_TYPE_BY_KIND`], `src/a4b/site.py`, and `tests/test_kan278_docs_and_playbooks.py`) follows these participant rules:

| Position / Field | Allowed for `kind: concept`? | Rule / Rationale |
| --- | --- | --- |
| `claim.subject` / `claim.object` (biological claims) | **Yes** | Primary place a claim names a concept (`interpretation`, `hypothesis`, operationalized result, or `open_question` when accepted). |
| `perturbation.entity` (`subject`, `conditions`, `comparator`) | **No** | An abstract theory or conceptual principle cannot be physically knocked out, mutated, or administered as a treatment. |
| `conditions[].entity` (bare participant) | **Discouraged / No in v1** | Conditions describe experimental backgrounds (`only_in`, `with`, `via`); keep conditions tied to physical entities, cell types, or exposures. |
| `measured_outcome.measures` | **No** | Measurements target physical entities, biological processes, or phenotypes, not theories. |
| `method_performance` (`method`, `comparator`, `task.target_entity`) | **No** | Reserved for `kind: method` and concrete biological benchmark targets. |
| Participant extra fields (`form`, `taxon`, `unit`, `measures`, `source`, `defined_as`, `description`) | **Forbidden** | Same exclusion pattern already enforced in `claims.schema.json` `$defs/participant`. |
| `claim_type: open_question` | **Only when `id` is an accepted `CONCEPT:<SLUG>`** | Consistent with `SCHEMA_V0_4.md`, unresolved concept labels without an accepted `id` are refused on `open_question`. |

**Kind-admission rule (`docs/SCHEMA_V0_4.md:179` & `$defs/kind`):** Both `docs/SCHEMA_V0_4.md` (line 179) and `schema/v0.4/claims.schema.json` (`$defs/kind`) currently state that a participant fitting no existing kind is entered as `other`, and a new kind joins `$defs/kind` once **three or more papers** have needed it (with adding a kind treated as a minor version in which old entries stay valid). Because `other` is intentionally paper-scoped (`<paper_id>:other:<key>`), cannot carry `CONCEPT:<SLUG>` identifiers, and cannot link to the `DEF:`/`SIG:` operational definitions already seeded in `concepts/mtor_atf4_stress.yaml` and `registry/seed_terms.yaml`, the Dec 3 `KAN-160` scoping ruling grants `kind: concept` an explicit exception to the 3-paper `other` threshold (documented directly in `SCHEMA_V0_4.md` and `$defs/kind` in Phase 2)—or, if the owner prefers to preserve the threshold strictly, Phase 2 waits until 3 extracted papers requiring concepts are staged (Decision #3).

Per `docs/FORMAT_VERSIONS.md`, adding `"concept"` to `$defs/kind` with optional-or-catalogued `id` is additive in principle; however, both the `SCHEMA_V0_4.md:179` minor-version rule for new kinds and the new `perturbation.entity` / `conditions` exclusions (plus `FORMAT_0_4_QUICKREF.md` enum sync enforced by `tests/test_kan278_docs_and_playbooks.py`) point toward a minor version bump. Open Owner Decisions (#3) records whether Phase 2 lands additively on `0.4` or bumps to `0.5`.

---

## 3. Concept Card File Schema (`concepts/<slug>.yaml`)

Each file in `concepts/` defines one concept card using strict YAML (no aliases/anchors, regular files only, UTF-8, bounded file size matching `MAX_ENTRY_FILE_BYTES`).

### Required and Optional Fields

| Field | Required | Shape & Constraints | Notes |
| --- | --- | --- | --- |
| `concept_id` | Yes | String matching `^CONCEPT:[A-Z0-9][A-Z0-9_.-]{1,39}$` | Immutable once `accepted`; matches filename `<slug_lower>.yaml`. |
| `name` | Yes | One-line string, `3..120` chars, no control/bidi chars | Unique casefolded primary name across `concepts/`. |
| `short_definition` | Yes | Plain-text string, `20..600` chars | Concise 1–3 sentence definition in original project wording (never copy-pasted from `free_to_read_no_reuse` papers or the cited `source` paper/abstract). See compatibility migration note below for `concepts/mtor_atf4_stress.yaml`. |
| `source` | Yes | Mapping `{citation, identifier, identifier_type, year}` (or non-empty list) | Must point to a **published** paper/monograph (`doi`, `pmcid`, or `pmid`, plus bibliographic citation and year). Unpublished manuscripts are refused. |
| `status` | Yes | Enum: `proposed` \| `accepted` \| `deprecated` | Only `accepted` cards resolve to canonical `CONCEPT:<SLUG>` in the released registry index. `deprecated` cards must carry `superseded_by: CONCEPT:<OTHER>` and are never deleted. |
| `synonyms` | No | List of unique one-line strings (`5..120` chars) | Subject to `BLOCKLIST_TERMS`, `SHORT_TOKEN_MAX_LEN` (`<= 4`-char rejection), and `_edit_distance_1` collision guards (`src/a4b/map_postprocess.py`), plus `CURATED_SYNONYM_BLOCKLIST` (`src/a4b/registry.py`, aliased as `COMPARATOR_BLOCKLIST` in `src/a4b/term_proposals.py`). |
| `applicable_modalities` | No | List of `OBI:` / `EFO:` assay CURIEs | Preserved directly from `concepts/mtor_atf4_stress.yaml`. |
| `testable_definition` | No | Mapping `{falsification_criterion, directional_expectations, benchmark_datasets}` | Optional structured link stating what empirical pattern supports or falsifies the concept across datasets/assays. |
| `definitions` | No | List of `{definition_id: DEF:..., version, signature_ref: SIG:..., method, required_controls}` | Preserved directly from `concepts/mtor_atf4_stress.yaml` for quantitative operationalization. |
| `provenance` | Yes | Mapping `{proposed_in_paper, proposed_by, proposal_issue, created_at}` | Tracks the first `PMC<id>` paper, contributor handle, and `term-proposal` issue number (`KAN-238`). |

### Migration / Exemption for Existing `concepts/mtor_atf4_stress.yaml`

`concepts/mtor_atf4_stress.yaml` predates this design and fails four requirements of the schema above: it uses `summary` instead of `short_definition`, omits `source`, `status`, and `provenance`, gives an internal operationalized description rather than a single published concept-coining source, and uses filename `mtor_atf4_stress.yaml` rather than `atf4_stress_axis.yaml` (for `CONCEPT:ATF4_STRESS_AXIS`). Phase 2 must resolve it explicitly (Decision #4):

- **Recommended (Migrate in Phase 2):** Rename `summary` -> `short_definition`, set `status: "accepted"`, add a verified published `source` (`doi`/`pmid`/`pmcid`, citation, year for a foundational published ATF4/ISR paper), add `provenance` (`proposed_in_paper: "seed"`, `proposed_by: "seed"`, `proposal_issue: 0`, `created_at`), and either allowlist `mtor_atf4_stress.yaml` as a grandfathered filename or rename it to `atf4_stress_axis.yaml` (preserving `CONCEPT:ATF4_STRESS_AXIS`).
- **Alternative (Grandfathered seed exemption):** Keep `concepts/mtor_atf4_stress.yaml` under an explicit `seed_grandfathered: true` validator exemption for `CONCEPT:ATF4_STRESS_AXIS` alone while enforcing all required fields and `<slug_lower>.yaml` filename parity strictly on every new card.

### Provenance, Licensing, Source Checks, and Immutability Rules

- **Inbound licence:** Consistent with `docs/JOIN.md` and `.github/pull_request_template.md`, all files under `concepts/` are contributed under **CC BY 4.0** (`LICENSE-DATA.md`).
- **Immutability after acceptance:** Once a card reaches `status: accepted`, its `concept_id` and core semantic scope in `short_definition` are frozen so historical `claims.yaml` entries never silently change meaning. Additive changes (adding `synonyms`, appending a new `definitions[]` version such as `DEF:..._V2`, or enriching `testable_definition`) keep the existing `concept_id`. If a concept splits into two distinct meanings, a new `CONCEPT:<NEW_SLUG>` card is minted and the ambiguous card is marked `deprecated` with explicit guidance.
- **Source identifier existence check:** `a4b suggest-term` and Phase 2 concept-card CI validate that `source.identifier` (`doi`, `pmcid`, or `pmid`) resolves via CrossRef, Europe PMC, or PubMed and matches `source.year` (while unit tests remain mocked under `@no_network`), rejecting nonexistent identifiers and unpublished preprints or drafts.
- **Originality checks against proposing paper and cited `source`:** Card `short_definition` and `testable_definition` (`falsification_criterion`, `directional_expectations`) must be written in original neutral wording and checked with the >=9-word contiguous overlap guard (`check_non_reuse_quote_safety` in `src/a4b/term_proposals.py`) against **both**: (1) any `free_to_read_no_reuse` proposing paper's full text, and (2) the cited `source` paper's abstract (returned by CrossRef / Europe PMC) and full text when open access (or available in the PMC mirror), plus `scripts/check_path_leaks.py`. When the cited `source` is closed-access and full text is unavailable, abstract overlap is still enforced automatically and full-text checkability is flagged for review.
- **`provenance.proposed_by` visibility:** `provenance.proposed_by` (contributor handle) is stored in `concepts/<slug>.yaml` for Git audit provenance only and is **omitted from rendered `/concepts/` and `/concepts/<slug>/` HTML pages by default** (keeping contributor handles on `/contributors/` and Git history unless the owner rules otherwise in Decision #7).

### Worked General-Biology Examples (Published Sources Only)

#### Example 1 (Primary Test Case): `concepts/antagonistic_pleiotropy.yaml`

```yaml
concept_id: "CONCEPT:ANTAGONISTIC_PLEIOTROPY"
name: "Antagonistic pleiotropy"
short_definition: "Evolutionary genetic principle in which a single allele or gene variant confers a fitness benefit in one trait, life stage, or environment while imposing a fitness cost in another."
status: "accepted"
source:
  citation: "Williams, G. C. (1957). Pleiotropy, Natural Selection, and the Evolution of Senescence. Evolution, 11(4), 398-411."
  identifier_type: "doi"
  identifier: "10.1111/j.1558-5646.1957.tb02911.x"
  year: 1957
synonyms:
  - "antagonistic pleiotropic trade-off"
  - "pleiotropic fitness trade-off"
testable_definition:
  falsification_criterion: "Falsified for a candidate locus when the beneficial and deleterious phenotypes segregate to independent linked loci rather than one pleiotropic allele, or when both traits change in the same fitness direction across backgrounds."
  directional_expectations:
    - "Single genetic variant or perturbation exhibits opposite-sign fitness or physiological effects across two measured traits or environments (e.g., pathogen resistance vs. cellular or organismal pathology)."
provenance:
  proposed_in_paper: "PMC0000000"
  proposed_by: "example_contributor"
  proposal_issue: 1
  created_at: "2026-12-03"
```

In a paper's `claims.yaml`, empirical trait measurements (e.g., variant effect on pathogen resistance and variant effect on a hematological phenotype) are recorded as `quantitative_result` / `qualitative_result` claims with concrete `variant`, `disease`, or `phenotype` IDs. The authors' evolutionary conclusion linking that opposing pair to antagonistic pleiotropy is recorded as an `interpretation` claim:

```yaml
- claim_id: "PMC0000000.c03"
  context_id: "ctx1"
  claim_type: "interpretation"
  asserted_strength: "associational"
  author_certainty: "suggested"
  subject:
    kind: "variant"
    label: "example pleiotropic allele"
  predicate: "associated_with"
  object:
    kind: "concept"
    id: "CONCEPT:ANTAGONISTIC_PLEIOTROPY"
    label: "Antagonistic pleiotropy"
  direction: "not_stated"
  backed_by: ["exp1", "exp2"]
  supported_by_claims: ["PMC0000000.c01", "PMC0000000.c02"]
  rests_on: "text"
  locator:
    section: "Discussion"
    sentence_sha256: "<64-hex-sha256>"
    short_anchor: "opposing trait effects reflect pleiotropic trade-off"
```

#### Example 2 (Second Published General-Biology Case): `concepts/synthetic_lethality.yaml`

```yaml
concept_id: "CONCEPT:SYNTHETIC_LETHALITY"
name: "Synthetic lethality"
short_definition: "Genetic interaction in which perturbation of either of two genes or pathways alone preserves cell or organism viability, whereas simultaneous perturbation of both causes lethality."
status: "accepted"
source:
  citation: "Hartwell, L. H., Szankasi, P., Roberts, C. J., Murray, A. W., & Friend, S. H. (1997). Integrating genetic approaches into the discovery of anticancer drugs. Science, 278(5340), 1064-1068."
  identifier_type: "doi"
  identifier: "10.1126/science.278.5340.1064"
  year: 1997
synonyms:
  - "synthetic lethal interaction"
testable_definition:
  falsification_criterion: "Falsified if single perturbation of either target alone produces the same magnitude of viability loss, or if combined perturbation fails to exceed an additive/Bliss expectation."
  directional_expectations:
    - "Single perturbations: viability preserved (no_effect_on or mild decrease); double perturbation: viability strongly decreases."
provenance:
  proposed_in_paper: "PMC0000000"
  proposed_by: "example_contributor"
  proposal_issue: 2
  created_at: "2026-12-03"
```

---

## 4. Proposal and Reuse Lifecycle (Reusing `KAN-116` / `KAN-238`)

Per the Dec 3 ruling, concept cards **must reuse the single existing term-proposal and reconciliation pipeline** (`KAN-116` and `KAN-238`: `a4b suggest-term`, `.github/ISSUE_TEMPLATE/term_proposal.yml`, `scripts/triage_term_proposals.py`, `unresolved_term_candidates` in `a4b_map.sqlite`, and `Registry` lookup/deprecation aliases). **No second parallel proposal queue or CLI command is introduced.**

```text
  Paper extraction
         │
         ▼
  a4b lookup "<label>" --kind concept
         │
         ├─── Found accepted CONCEPT:<SLUG> ──▶ Write {kind: concept, id: CONCEPT:<SLUG>, label}
         │
         └─── Not in accepted registry ──▶ Write {kind: concept, label} (no id; or see Decision #2)
                                                   │
                                                   ▼
                                      a4b suggest-term --from-paper <dir>
                                      (target_kind: concept, proposal_type: new_concept_card)
                                                   │
                      ┌────────────────────────────┴────────────────────────────┐
                      ▼                                                         ▼
         Duplicate open/closed issue?                               New concept proposal
         (key: concept:<normalized_label>)                          Opens labelled `term-proposal`
         ──▶ Appends PMCID sighting comment                         GitHub issue (with leak + 9-word checks)
                      │                                                         │
                      └────────────────────────────┬────────────────────────────┘
                                                   ▼
                                   scripts/triage_term_proposals.py
                                   (ranks `term-proposal` issues + SQLite `unresolved_term_candidates`)
                                                   │
                      ┌────────────────────────────┴────────────────────────────┐
                      ▼                                                         ▼
       Automated concept gate (Decision #1)                        Owner review fallback
       (>=2 independent papers + schema, leak,                     (1-paper fast-tracks, edits,
        9-word paper/source overlap, DOI checks)                    deprecations, flagged checks)
                      │                                                         │
                      └────────────────────────────┬────────────────────────────┘
                                                   ▼
                                   Merge `concepts/<slug>.yaml` (`status: accepted`)
                                   with curated `name` + `synonyms` loaded into `Registry`
                                                   │
                                                   ▼
                         Merged `papers/` entries resolve via `_resolve_concept_label_ids`
                         at compile/export without editing merged `claims.yaml` (`KAN-116`)
```

### Concrete Steps in the Lifecycle

1. **Lookup before entry (`a4b lookup`):**
   - *Phase 2 implementation work:* Today `scripts/build_seed_registry.py` hardcodes `CONCEPT:ATF4_STRESS_AXIS` in `registry/seed_terms.yaml` and `src/a4b/registry.py` reads `registry/seed_terms.yaml` / `registry_v1` without reading `concepts/*.yaml`. Phase 2 updates `Registry` (and `scripts/build_seed_registry.py` / `scripts/build_registry_v1.py`) to load `concepts/*.yaml` dynamically so `accepted` cards resolve via `a4b lookup "<term>" --kind concept` and `a4b lookup --batch`.
   - `a4b lookup` also surfaces open `proposed` concept cards (or pending `term-proposal` entries) clearly marked as pending/proposed so a second paper reuses the exact normalized canonical label instead of coining a variant spelling.
2. **Representing an unpromoted concept in `claims.yaml`:**
   - Under `schema/v0.4` (`KAN-116` / `KAN-238`), participant `id` fields forbid `PENDING:` and `UNRESOLVED:` strings. Therefore, the **recommended** representation in `claims.yaml` when no accepted `CONCEPT:<SLUG>` exists yet is `{kind: concept, label: "<canonical label>"}` with `id` omitted. Because `"concept"` sits in `CLAIM_STRICT_ID_KINDS` (`src/a4b/claim_identity.py`), uncurated labels stay paper-scoped until an accepted card with matching `name` or `synonyms` is merged.
   - Whether `PENDING:CONCEPT:<SLUG>` is synthesized only as an internal registry/proposal key (`dedup_key` / SQLite handle) or permitted explicitly in `claims.yaml` is recorded in **Open Owner Decisions** (#2) so the owner can rule before Phase 2 schema edits.
3. **Deterministic normalization & duplicate-card check (`src/a4b/term_proposals.py`):**
   - Extend `TARGET_KINDS`, `ID_KINDS` (required for `extract_unresolved_from_paper` / `_collect_entity_candidates` at `term_proposals.py:1481`), `PROPOSAL_TYPES` (adding `"new_concept_card"`), and `REGISTRY_TYPE_BY_KIND` (`"concept": "concept"`), mirroring `TARGET_KINDS` and `PROPOSAL_TYPES` in `.github/ISSUE_TEMPLATE/term_proposal.yml`.
   - Reuse `normalize_term_label` and `compute_dedup_keys("concept", surface_label, candidate_curie)` so `"Antagonistic pleiotropy"`, `"antagonistic-pleiotropy"`, and `"  antagonistic   pleiotropy "` collapse to one deterministic key: `concept:antagonistic pleiotropy`.
   - Extend `suggest_term` checks for `new_concept_card`:
     - Refuse if `surface_label` matches an accepted card's `name` or `synonyms` (`already_resolved_in_registry`).
     - Refuse blocklisted generic terms (`COMPARATOR_BLOCKLIST` / `CURATED_SYNONYM_BLOCKLIST` in `src/a4b/term_proposals.py` and `BLOCKLIST_TERMS` in `src/a4b/map_postprocess.py`), extend `<= 4`-char short-token rejection (currently enforced only on `GENE_KINDS` in `term_proposals.py` and `scripts/triage_term_proposals.py`, and globally via `SHORT_TOKEN_MAX_LEN` in `map_postprocess.py`) to `concept` proposals, and require both a published `source` citation (`DOI`/`PMCID`/`PMID`, verified via CrossRef/Europe PMC/PubMed) and a short candidate definition (`short_definition`) inside the proposal payload.
     - Enforce `assert_no_leaks` and `check_non_reuse_quote_safety` (>=9-word overlap guard) against both any `free_to_read_no_reuse` proposing paper and the cited `source` abstract/open-access text.
     - Match open/closed `term-proposal` issues on `concept:<normalized_label>` (and optional `concept:CONCEPT:<SLUG>`), appending a `PMCID` sighting comment on duplicates instead of opening a second issue.
4. **Gate boundary & promotion without breaking merged entries:**
   - `.github/workflows/paper_gate.yml` continues to auto-merge only single-folder `papers/<shard>/PMC<id>/` PRs (`docs/PROJECT_PLAN.md`). Under Decision #1, a deterministic concept-card gate auto-merges `new_concept_card` PRs under `concepts/` once `>= 2` independent papers (`INDEPENDENCE`) have needed the term and all automated checks (strict schema, `_NoAliasLoader`, leak check, 9-word paper/source overlap, and DOI/PMCID/PMID existence) pass, while 1-paper fast-tracks, edits to `short_definition`/`definitions[]`, `deprecated` changes, or flagged checks route to owner review.
   - `scripts/triage_term_proposals.py` aggregates `target_kind: concept` issues together with `unresolved_term_candidates` (`kind = 'concept'`) from `a4b_map.sqlite` in the same triage output.
   - Once `concepts/<slug>.yaml` (`status: accepted`) is merged and loaded into `Registry`, `a4b compile` and `a4b export-site-data` (`site.claims_map`) resolve previously merged `{kind: concept, label: ...}` entries to `concept:CONCEPT:<SLUG>` automatically via the new `_resolve_concept_label_ids` helper (`resolve_concept_labels=True`) in `src/a4b/claim_identity.py` using exact normalized `name` and curated `synonyms`—without using `registry/map_aliases.yaml` and without ever rewriting merged `papers/` files (`KAN-116` invariant).

---

## 5. Map/Site Compilation and `/concepts/` Pages

### Separating Concept Cards from `concept_group` Soft Links

`src/a4b/map_postprocess.py` (`_build_concept_groups`) currently emits `concept_group:<surface>` soft links when an identifierless `measured_outcome` and `pathway_or_process` share canonicalized text. Real Concept Cards (`kind: concept`, `CONCEPT:<SLUG>`) are **distinct**, curated, first-class nodes (`concept:CONCEPT:<SLUG>`), not heuristic `concept_group` groupings. Both remain cleanly separated in `claims_map.json` and `a4b_map.sqlite`.

### Compilation & `claims_map` Interaction (`claim_identity.py`, `site.py`, `compiler.py`, `site_export.schema.json`)

- **Node mapping & label resolution (`a4b.claim_identity.claim_thing` / `claim_node`, imported by `site.py` as `_thing` / `_node`):**
  - Add `"concept": "concept"` to `CLAIM_NODE_KINDS` (`claim_identity.py:102-112`) and `"concept": "concept"` to `CLAIM_NODE_KIND_LABELS` (`claim_identity.py:116-125`), which `src/a4b/site.py` imports as `NODE_KINDS` and `NODE_KIND_LABELS` (without `"concept"` in `CLAIM_NODE_KINDS`, `claim_node` falls back to `"other"` at `claim_identity.py:356`), and add `"concept"` to the `nodes[].kind` enum in `src/a4b/site_export.schema.json` (line 243).
  - An accepted `CONCEPT:<SLUG>` (explicit `id` in `claims.yaml`) resolves in `Registry` (`has_registry_id: true`, `per_paper: false`) and emits node ID `concept:CONCEPT:<SLUG>`, joining claims across all papers.
  - Adding `"concept"` to `schema_v02.REGISTRY_TYPE_BY_KIND` puts `"concept"` in `CLAIM_STRICT_ID_KINDS` (`claim_identity.py:114`). Therefore, Phase 2 adds `_resolve_concept_label_ids(reg, label)` gated by `resolve_concept_labels: bool = False` in `claim_thing` / `claim_node` / `_resolve_end` (mirroring `_resolve_gene_label_ids` / `resolve_gene_labels`, and enabled with `resolve_concept_labels=True` in `site.claims_map` and `compiler.py` when `reg is not None`). **Before** `per_paper=True` is assigned at line 305, an unresolved `{kind: concept, label: ...}` whose normalized `label` unambiguously matches one accepted card's `name` or curated `synonyms` (`len(hits) == 1`, rejecting blocklisted/`<=4`-char tokens) resolves to `concept:CONCEPT:<SLUG>` (`has_registry_id: true`, `per_paper: false`). Otherwise (no accepted card, `proposed` only, or ambiguous hit), `CLAIM_STRICT_ID_KINDS` assigns `per_paper=True`, keeping the node paper-scoped (`<paper_id>:concept:<folded_label>`, `has_registry_id: false`) so uncurated free text cannot silently form cross-paper edges (see Open Owner Decisions #2). `registry/map_aliases.yaml` is not used (`validate_map_aliases_doc` rejects `_ID_KIND_SET` kinds and `claim_thing` skips `surface_aliases` when `per_paper=True`).
- **Conceptual backing vs. direct mechanistic edges:**
  - Every link in `claims_map.json` touching a `concept` node preserves per-claim `claim_type` (`interpretation`, `hypothesis`, `quantitative_result`, `qualitative_result`, `open_question`) and carries an explicit conceptual marker (`is_conceptual: true` or `node.kind == "concept"`).
  - `/map/` filters and node inspectors render conceptual links with a distinct visual/semantic badge (`Theory / Interpretation` vs. `Direct Empirical Edge`), so a link like `variant -> CONCEPT:ANTAGONISTIC_PLEIOTROPY` is never conflated with a direct molecular or genetic edge (`gene -> gene` or `perturbation -> phenotype`).
  - **Independence rules:** Links terminating at `concept:CONCEPT:<SLUG>` use the exact same `INDEPENDENCE` check (`different_datasets` first, then `different_paper_ids`) in `site.claims_map`. Open questions (`claim_type: open_question`) remain excluded from `n_claims`, `n_papers`, and `edge` promotion (`SCHEMA_V0_4.md`). Whether pure `interpretation` claims from two independent papers earn `status: "edge"` or remain tagged `conceptual_backing` until empirical/operationalized claims back them is flagged in Open Owner Decisions (#5).

### `/concepts/` Concept Pages (`web/build.py`, Milestone 4)

- **`/concepts/` index:** Lists all `accepted` concept cards sorted by linked paper count descending then `name` ascending, displaying `concept_id`, `name`, `short_definition`, published `source` citation, linked paper/claim counts, and whether structured `testable_definition` / `definitions[]` operationalizations exist. `provenance.proposed_by` (contributor handle) is omitted from `/concepts/` and `/concepts/<slug>/` HTML pages by default (Decision #7).
- **`/concepts/<slug>/` detail page:** Groups all cross-paper evidence naming `CONCEPT:<SLUG>` into three separated panels:
  1. **Empirical / operationalized results** (`quantitative_result`, `qualitative_result`, plus linked `data.yaml` observation rows when a `DEF:`/`SIG:` operational definition applies).
  2. **Author interpretations & conclusions** (`interpretation`), displaying each conclusion alongside its backing `supported_by_claims` result claims from the same `claims.yaml` and dataset-independence status.
  3. **Hypotheses & open questions** (`hypothesis`, `open_question`), plus co-occurring genes, variants, diseases, phenotypes, and contexts across the linked papers.
- All quotes obey `quote_permitted` / `open_access_reuse` stripping rules (`docs/SITE.md`): `free_to_read_no_reuse` entries display `sentence_sha256` and `short_anchor` / `locator`, never raw paper quotes.

### Search, Hostile-YAML, and Escaping Guardrails

- **FTS search (`src/a4b/server/fts.py`, `src/a4b/map_sqlite.py`):** Index `concept:CONCEPT:<SLUG>`, `name`, `short_definition`, and `synonyms` in the existing FTS index. While `a4b.server.node_ids.is_valid_node_id` already accepts bare `CONCEPT:<SLUG>` (`^(?:CONCEPT|DEF|SIG):[A-Za-z0-9_.-]{1,40}$`), Phase 2 must add `"concept"` to `node_ids._PARTICIPANT_KINDS` (so full `concept:CONCEPT:<SLUG>` node IDs pass `is_full_node_id` / `is_valid_node_id`) and to `ALLOWED_SEARCH_KINDS` and `_NODE_KIND_SET` in `src/a4b/server/fts.py`.
- **Hostile-YAML protection:** Load `concepts/*.yaml` exclusively via `_NoAliasLoader` (`a4b.yaml_bounds.BoundedSafeLoader` as aliased in `src/a4b/paper_check_v02.py`, which rejects YAML aliases/anchors, deep nesting, and oversized integer scalars—unlike `a4b.schema_v02.safe_yaml_load`, which bounds flow nesting only), paired with `lstat` symlink/non-regular-file checks, `MAX_ENTRY_FILE_BYTES` size bounds, and single-line validation against control, tab, CR, and bidi/format Unicode characters (`_has_forbidden_chars` in `src/a4b/submit.py`, matching `src/a4b/term_proposals.py`).
- **HTML/JSON escaping & path hygiene:** `web/build.py` renders every concept card field through HTML escaping / `textContent` and `<script>`-safe JSON encoding (`docs/SITE.md`), and CI runs `scripts/check_path_leaks.py` across `concepts/`.

### Phase 2 Implementation Touch List

- **Schemas, cards, & synced docs:** `schema/v0.4/claims.schema.json` (or `schema/v0.5/`), `schema/` concept-card schema, `concepts/mtor_atf4_stress.yaml` (migrate or grandfather), `docs/SCHEMA_V0_4.md`, `docs/FORMAT_0_4_QUICKREF.md`, `tests/test_kan278_docs_and_playbooks.py` (quickref/schema enum sync).
- **Validation & registry:** `src/a4b/schema_v02.py` (`REGISTRY_TYPE_BY_KIND`, perturbation/condition exclusions, concept-card validation reusing `_NoAliasLoader`, `MAX_ENTRY_FILE_BYTES`, and `src/a4b/submit.py:_has_forbidden_chars`), `src/a4b/registry.py`, `scripts/build_seed_registry.py`, and `scripts/build_registry_v1.py` (replace the hardcoded `CONCEPT:ATF4_STRESS_AXIS` seed entry with dynamic loading of `concepts/*.yaml`).
- **Label resolution & proposals:** `src/a4b/claim_identity.py` (`CLAIM_NODE_KINDS`, `CLAIM_NODE_KIND_LABELS`, `_resolve_concept_label_ids` + `resolve_concept_labels` in `claim_thing` / `claim_node` / `_resolve_end`), `src/a4b/term_proposals.py` (`TARGET_KINDS`, `ID_KINDS`, `PROPOSAL_TYPES`, `REGISTRY_TYPE_BY_KIND`, `<= 4`-char guard, DOI/PMCID/PMID existence + source-text 9-word originality checks), `.github/ISSUE_TEMPLATE/term_proposal.yml`, `scripts/triage_term_proposals.py`, and concept-card gate CI (Decision #1).
- **Map, SQLite, FTS, & site:** `src/a4b/site.py`, `src/a4b/compiler.py` (`resolve_concept_labels=True`, conceptual edge tiers/markers), `src/a4b/site_export.schema.json` (`nodes[].kind`), `src/a4b/server/node_ids.py`, `src/a4b/server/fts.py`, `src/a4b/map_sqlite.py`, `web/build.py` (`/concepts/` pages), and `web/assets/map_network.js`.

---

## 6. Open Owner Decisions (Before Phase 2 Schema/Code Build)

| # | Decision | Options | Default Recommendation |
| --- | --- | --- | --- |
| 1 | **Approval gate for `proposed -> accepted` cards** | (A) Automated concept-card gate auto-merges `new_concept_card` PRs once `>= 2` independent papers (`INDEPENDENCE`) need the term and schema, leak, 9-word paper/source overlap, and DOI/PMCID/PMID existence checks pass, with owner review only for 1-paper fast-tracks, `short_definition`/`definitions[]` edits, deprecations, or check failures; (B) Owner-only manual PR merge on `concepts/` + `registry/`; (C) Owner or designated domain-editor manual review | **(A) Automated gate acceptance at `>= 2` independent papers with owner-review fallback** (avoids manual owner bottleneck while protecting card quality via deterministic source and originality checks) |
| 2 | **Unpromoted concept representation & `/map/` visibility** | (A) Omit `id` in `claims.yaml` (`{kind: concept, label}`), keeping unaccepted labels paper-scoped via `CLAIM_STRICT_ID_KINDS` and resolving unambiguously at compile/export via `_resolve_concept_label_ids` once accepted; (B) Same `claims.yaml` rule, but render unresolved concepts on `/map/` with a `pending` tag; (C) Permit explicit `PENDING:CONCEPT:<SLUG>` IDs in `claims.yaml` | **(A) Omit `id` in `claims.yaml`**, keeping unaccepted labels paper-scoped until resolved via `_resolve_concept_label_ids` (preserves `v0.4` `PENDING:` ban and `KAN-116` no-rewrite invariant) |
| 3 | **Kind-admission threshold (`SCHEMA_V0_4.md:179`) & schema versioning** | (A) Waive the 3-paper `other` threshold per the Dec 3 `KAN-160` ruling (documented in `SCHEMA_V0_4.md` / `$defs/kind`) and land additively on `schema/v0.4/`; (B) Waive the 3-paper threshold and bump to `schema/v0.5/` per `docs/FORMAT_VERSIONS.md`; (C) Hold Phase 2 until `>= 3` extracted papers need `kind: concept`, then bump to `0.5` | **(B) Waive the 3-paper threshold and bump to `0.5`** if new `perturbation.entity` / `conditions` restrictions tighten existing rules; otherwise **(A)** |
| 4 | **Concept vs. `pathway_or_process` / `phenotype` / `gene_set` boundary & `mtor_atf4_stress.yaml` migration** | (A) Require `GO:`/`MP:`/`EFO:`/`SIG:` whenever an exact term exists; migrate `concepts/mtor_atf4_stress.yaml` (`summary` -> `short_definition`, add `status`, verified `source`, `provenance`, filename parity/allowlist); (B) Same boundary rule, with an explicit `seed_grandfathered: true` validator exemption for `mtor_atf4_stress.yaml` | **(A)** Clear boundary rule in `FORMAT_0_4_QUICKREF.md` / `SCHEMA_V0_4.md` and migrate `mtor_atf4_stress.yaml` to the v1 card schema |
| 5 | **`claims_map` `status: "edge"` rule for `interpretation` claims** | (A) Two independent papers with `interpretation` claims on a concept promote to `status: "edge"` tagged `is_conceptual: true`; (B) Keep pure `interpretation` links in a `conceptual_backing` tier and reserve `status: "edge"` for operationalized result claims | **(B) Distinct `conceptual_backing` tier** (prevents theoretical agreement from looking identical to replicated empirical measurements) |
| 6 | **Points rule for concept-naming claims** | (A) Keep current `site._entry_claim_counts` (scored within the 100-claim cap, `open_question` = 0); (B) Exclude `interpretation` claims from claim points | **(A) Keep existing `site.py` rule** (`interpretation` already requires `supported_by_claims` result backing) |
| 7 | **Contributor handle visibility on `/concepts/`** | (A) Omit `provenance.proposed_by` from rendered `/concepts/` and `/concepts/<slug>/` HTML pages (keep in `concepts/*.yaml` and Git history only); (B) Display `provenance.proposed_by` on `/concepts/<slug>/` | **(A) Omit `provenance.proposed_by` from `/concepts/` HTML** (keeps contributor attribution on `/contributors/` and Git history) |
