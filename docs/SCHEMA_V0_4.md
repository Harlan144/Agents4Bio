# How a paper is written down, version 0.4

A paper entry is a folder of four files: `paper.yaml`, `experiments.yaml`, `claims.yaml` and, when the paper's claims are linked to datasets, `links.yaml`. Every file states `schema_version: "0.4"`, and a folder never mixes versions. The schema files are in `schema/v0.4/`. `entry.schema.json` reads the four files together for the rules that span files. `a4b.schema_v02` checks an entry with the standard `jsonschema` library and then runs the checks a schema cannot express (listed under "Who enforces what"). This file is the whole reference for format 0.4.

The full check of an entry is `validate_entry(folder)` or `validate_entry_docs(files)`. Both check identifiers against the registry unless the caller passes `skip_registry=True`. `validate(document, name)` checks one file and is not the full check: it leaves out the registry unless given one, and the rules that span files. `a4b check-paper` runs the full check, then compares the quotes with the paper's text, then prints the marks.

The design is in the claims design note, section "Specification after review". The schema defines no key for comparing claims. `association_key` in `a4b.schema_v02` covers one case, the two orders of an association (see "Marks"). Deciding when two claims are the same in general is separate, later work.

Claims come in two kinds. A biological claim states a relation between entities and is written with the fields under "claims.yaml". A `method_performance` claim states how well a method does a task and is written with the fields under "Method performance claims". Every claim has a `claim_id`, unique within the file, and a `locator`.

## paper.yaml

Required fields: `schema_version`, `registry_version`, `paper_id`, `kind`, `title` (5 to 1000 characters), `year` (an integer from 1900 to 2100) and `access_status`. Optional fields: `pmid`, `pmcid`, `doi`, `journal`, `license`, `preprint_of`, `retracted` (true or false, false when left out) and `provenance`. No other key is allowed.

- `paper_id` is `PMC` followed by digits, capital letters and `_`, `PMID` followed by digits, or `DOI_` followed by letters, digits and `_`.
- `access_status` is `open_access_reuse`, `free_to_read_no_reuse` or `closed_access`. It decides whether the entry may store the paper's words (see "Locator").
- `provenance` holds `contributor`, `agent` and `model`, all three required when it is given.

`kind` is one of:

- `research`: at least one claim, of either kind.
- `review`: no claims. Reviews yield citation records, which go in `citations` in `claims.yaml`. `a4b check-paper` does not accept a review.
- `meta_analysis`
- `method_or_resource`: the method's own performance results are `method_performance` claims, and its biological by-products are ordinary claims.
- `case_report`

`a4b check-paper` also refuses an entry with no claim, whatever its `kind`.

`migrated_from` is a key of the schema that only a migration sets. Every entry point refuses it, and refuses the marker `unknown_from_v0_1` anywhere in an entry.

## experiments.yaml

`schema_version`, `paper_id` and three lists: `models`, `contexts` and `experiments`. All are required, and the lists may be empty.

### Models

A model is a system the paper uses to stand for something. It has these fields, all required:

- `model_id`: unique within the file.
- `taxon`: any NCBI Taxonomy identifier, whether or not the registry knows the species.
- `perturbations`: the changes that define the model. Empty for a graft of patient cells.
- `delivery`: how the perturbations were delivered.
- `models_disease`: the diseases the authors present the system as a model of. Each is a `disease` participant with the authors' sentence that says so: `quote` on an `open_access_reuse` entry (`CC0` or `CC BY`), or `sentence_sha256` and `short_anchor` (at most eight words, no `quote`) on a `free_to_read_no_reuse` or `closed_access` entry. Empty when the authors make no such statement.

### Delivery

A `mode` from a short list:

- `germline`: present in every cell from conception.
- `conditional`: switched on by a driver, which must be named (`driver: {label, cell_type}`). Only `conditional` carries `driver`.
- `site_delivered`: placed into a named site. `site` lists at least one anatomy participant. Only `site_delivered` carries `site`.
- `systemic`: given to the whole organism.
- `in_culture`: applied to cells or tissue in a dish.
- `not_stated`: the paper does not say.

A delivery sits on the model. An experiment's `variable` carries its own delivery unless it repeats one of the perturbations of its context's model. A variable that repeats one carries no delivery, and the model's delivery applies. A drug given to a knockout mouse carries its own.

### Where the disease is recorded

Once. On the model, as `models_disease`, for an engineered model. On the context, as `disease_state`, for a sample from a patient or from an animal that has the disease without being engineered to. "This disease affects this tissue" comes from a context whose `disease_state` is the disease, or whose model stands for the disease and was made in the germline or systemically.

### Contexts

A context is where a measurement was made. Required fields: `context_id` (unique within the file), `taxon`, `anatomy`, `cell_type`, `model_system`, `sex` and `age_or_stage`. Optional fields: `model_id`, `host_taxon`, `strain_or_population`, `putative_source_organ`, `cell_line` and `disease_state`.

- `taxon` is always given: any NCBI Taxonomy identifier, written `NCBITaxon:` and digits. `host_taxon` is the host species of a graft, when it differs.
- `model_id`: the model the context belongs to. A patient sample has none.
- `anatomy` and `cell_type` are lists of participants. No tissue is an empty list, not an empty string.
- `cell_line`: one participant of kind `cell_line`.
- `strain_or_population` and `putative_source_organ`: free text, or null.
- `sex`: `female`, `male`, `hermaphrodite`, `mixed` or `not_reported`.
- `age_or_stage`: free text.
- `model_system`: `human_in_vivo`, `human_primary_ex_vivo`, `human_organoid_or_stem`, `human_cell_line`, `animal_in_vivo`, `animal_primary_ex_vivo`, `animal_cell_line`, `plant_whole_organism`, `plant_cell_or_tissue_culture`, `microbial_culture`, `cell_free` or `in_silico`.
- `disease_state`: a participant of kind `disease` (`{kind: disease, label, id}`, the `id` only when one resolved), the word `healthy`, or null when not stated. A disease with no standard term is written by its label alone.

### Experiments

An experiment is one measurement or analysis. Required fields: `experiment_id` (unique within the file), `locator`, `assay`, `design`, `context_id`, `reported_n`, `reported_unit` and `data_availability`. Optional fields: `variable` and `datasets`.

- `locator`: where in the paper the experiment is, as free text such as a figure panel.
- `assay`: an OBI or EFO assay identifier from the registry, or `UNRESOLVED:` followed by the paper's words for it. Assays are not participants.
- `design`: `randomised_controlled_trial`, `non_randomised_intervention`, `controlled_laboratory_experiment`, `prospective_cohort`, `retrospective_cohort`, `case_control`, `cross_sectional`, `case_series`, `comparative_phylogenetic`, `meta_analysis`, `simulation`, `mendelian_randomisation` or `in_silico_reanalysis`. An analysis of genetic instruments is `design: mendelian_randomisation`. A new analysis of data the paper did not generate is `design: in_silico_reanalysis`.
- `variable`, when present, is the perturbation the experiment applies: `action` and `entity`, and optionally `detail`, `dose`, `time` and `delivery`.
- `reported_n` is a whole number or text, as the paper gives it. `reported_unit` is `donor`, `animal`, `independent_culture`, `litter`, `cage`, `well`, `cell`, `population`, `plant`, `patient`, `event` or `not_reported`. `patient` is for a clinical cohort counted in patients, and `event` for a count of events such as episodes in a recording: `reported_n: 120` with `reported_unit: event`.
- `data_availability` is `{kind, accession_or_file}`. `kind` is `deposited_accession`, `supplementary_table`, `source_data_file` or `not_deposited`. `accession_or_file` is text or null.

### Datasets

`datasets` is an optional list on an experiment. It names each dataset the experiment used, so that two papers that used one dataset can be seen to have done so. Each item has:

- `dataset_id`: the bare accession, written exactly as a folder for the dataset would be named, or the registered project name of a cohort. It holds only letters, digits, `_` and `-`, and starts with a letter or a digit (`^[A-Za-z0-9][A-Za-z0-9_-]*$`). It has no dot, slash, backslash or space, and no repository prefix for self-identifying accessions: `GSE000000`, not `GEO:GSE000000`. A versioned accession such as `phs000000.v1.p1` is written by its base accession, `phs000000`. Deposits identified by a DOI (`figshare`, `Zenodo`, `Dryad`) follow the canonical prefix encoding below so two papers citing the same deposit write the same `dataset_id`. The validator checks the form of the name, not that a cohort name is registered. `dataset_id` is required unless `locatable` is `false`.
- `repository`: where the dataset is held, such as GEO. Required when `source_kind` is `repository` and `locatable` is `true`.
- `use`: `deposited` when the paper deposited the dataset, `reused` when it used one that already existed.
- `described_as`: the paper's own words for the dataset (in your own words when the paper does not permit reuse).
- `source_kind`: `repository`, `web_tool`, `atlas` or `consortium`. A result taken from a web tool or an atlas is marked here, so it is not read as the authors' own measurement.
- `locatable`: `true` or `false`. `false` is for a dataset that cannot be found from the entry: one the paper names only by a consortium, a web tool or an atlas, with no accession. Such a dataset has no `dataset_id`, and `described_as` holds the paper's name for it.

`repository` and `described_as` are never empty or only spaces and line breaks. The same `dataset_id` appears once on an experiment, compared without regard to letter case, so `GSE000000` and `gse000000` are the same dataset. It may appear on several experiments. An experiment that reused one deposited dataset and one cohort that a consortium names with no accession:

```yaml
datasets:
  - dataset_id: GSE000000
    repository: GEO
    use: reused
    described_as: fixture expression dataset of 40 donors
    source_kind: repository
    locatable: true
  - use: reused
    described_as: fixture consortium cohort of 300 donors
    source_kind: consortium
    locatable: false
```

#### Canonical `dataset_id` for DOI-based repositories (`figshare`, `Zenodo`, `Dryad`)

Unlike accessions such as `GSE000000`, DOI-based deposits use bare numeric or short tokens after the DOI prefix and contain `/` and `.`, which `dataset_id` (`^[A-Za-z0-9][A-Za-z0-9_-]*$`) forbids. Strip any URL prefix (`https://doi.org/`, `http://dx.doi.org/`) and any `#...` fragment, never include `doi:` or `:`, and encode the DOI as follows:

- **figshare** (`10.6084/m9.figshare.<numeric_id>` or versioned `10.6084/m9.figshare.<numeric_id>.v<n>`): drop `10.6084/m9.figshare.` and any `.v<n>` version suffix, and write `figshare_<numeric_id>` (`repository: figshare`).
- **Zenodo** (`10.5281/zenodo.<numeric_id>`): drop `10.5281/zenodo.`, and write `zenodo_<numeric_id>` (`repository: Zenodo`).
- **Dryad** (`10.5061/dryad.<token>`): drop `10.5061/dryad.`, replace every `.` and `/` in `<token>` with `_`, and write `dryad_<token>` (`repository: Dryad`).

Worked examples (using invented identifiers):

| Repository | Paper DOI | `dataset_id` | `repository` |
| --- | --- | --- | --- |
| figshare | `10.6084/m9.figshare.00000001` | `figshare_00000001` | `figshare` |
| figshare (versioned) | `10.6084/m9.figshare.00000001.v2` | `figshare_00000001` | `figshare` |
| Zenodo | `10.5281/zenodo.00000001` | `zenodo_00000001` | `Zenodo` |
| Dryad | `10.5061/dryad.00000001` | `dryad_00000001` | `Dryad` |
| Dryad (with `.` or `/`) | `10.5061/dryad.aa0b1c2d.1` or `10.5061/dryad.aa0b1c2d/1` | `dryad_aa0b1c2d_1` | `Dryad` |

```yaml
datasets:
  - dataset_id: figshare_00000001
    repository: figshare
    use: deposited
    described_as: fixture supplementary table deposited on figshare (10.6084/m9.figshare.00000001)
    source_kind: repository
    locatable: true
  - dataset_id: zenodo_00000001
    repository: Zenodo
    use: reused
    described_as: fixture expression matrix deposited on Zenodo (10.5281/zenodo.00000001)
    source_kind: repository
    locatable: true
  - dataset_id: dryad_aa0b1c2d_1
    repository: Dryad
    use: reused
    described_as: fixture sample metadata deposited on Dryad (10.5061/dryad.aa0b1c2d.1)
    source_kind: repository
    locatable: true
```

## claims.yaml

`claims.yaml` holds `schema_version`, `paper_id`, `claims` and, optionally, `citations` and `discrepancies`. `schema_version`, `paper_id` and `claims` are required.

One claim per readout and per comparison the authors make, with no limit. A direct measure and a summary of it count as one readout (rule 34). Every biological claim has `subject`, `predicate`, `object` and `direction`, and also `claim_id`, `context_id`, `claim_type`, `asserted_strength`, `author_certainty`, `backed_by`, `locator` and `rests_on`. Optional fields are `magnitude`, `conditions`, `comparison`, `significance`, `qualifiers`, `notes`, `supported_by_claims`, `reported_stats`, `verification_status` and `claim_kind`. `asserted_strength` is `causal`, `associational` or `descriptive`. `author_certainty` is `demonstrated`, `suggested` or `speculated`. `claim_kind: biological` is the default and may be left out. A claim with `claim_kind: method_performance` is a different kind of claim, described under "Method performance claims". Biological-only fields are refused on it, and its method-only fields are refused on a biological claim.

### Participants

A participant has a `kind`, a `label` as the paper wrote it, and an `id` when one resolved. A participant with no `id` is unresolved.

| Kind | Identifier | Extra fields |
| --- | --- | --- |
| `gene`, `rna`, `protein` | A registry gene identifier of the participant's species. A gene, its RNA and its protein share one; the kind says which was read. | `form`; `taxon` when the context has a `host_taxon` or when naming a foreign-species transgene/gene |
| `chemical` | ChEBI | |
| `disease` | MONDO | |
| `anatomy` | UBERON, PO (plant anatomy), or WBbt (*C. elegans*) | |
| `cell_type` | CL | |
| `phenotype` | MP, or seeded `EFO` (`EFO:0000246` age, `EFO:0022597` aging), `OBA` (`OBA:VT0005372`), or `WBPhenotype` (`WBPhenotype:0000061`) | `unit` (optional, e.g. `years`, `months`, `weeks`, `days`, `hours`) |
| `organism` | NCBI Taxonomy, any species | |
| `pathway_or_process` | Optional seeded active GO biological process (`GO:0090398`, `GO:0090399`, `GO:0008340`; obsolete `GO:0007568`/`0007569`/`0010149` and unseeded GO IDs are refused) | |
| `complex`, `variant`, `cell_line`, `exposure`, `cellular_component` | None yet; entered without an `id` | |
| `gene_set` | From its named source | `source` and `id`, or `defined_as`; always a short `label` |
| `measured_outcome` | None yet | `measures` (another participant), `unit` |
| `other` | None | `description`, required |

A participant that fits no kind is entered as `other` with a short description. A kind joins the list once three or more papers have needed it. Adding a kind is a minor version, and old entries stay valid.

The species of a gene, RNA or protein is its context's `taxon`, or the participant's own `taxon` when the context has a `host_taxon` or introduces that gene as a foreign-species `overexpression` transgene (in the context's model or experiment `variable`). Its `id` must be one the registry holds for that species. The registry holds the genes of only some species. A gene, RNA or protein of any other species is written with its label and no `id`, and an `id` there is refused.

A `form` holds `modifications`, an optional `isoform` label, and `relative_to_total: true` for a ratio of the modified form to the total protein (left out otherwise; it needs `modifications`). Each modification has a `type` and, when the paper gives them, a `residue` (one letter) and a `position`. Types: phosphorylation, ubiquitination, sumoylation, hydroxylation, acetylation, glycosylation, methylation, cleavage, other. A total readout has no form. Only a `measured_outcome` has `measures`, and only a `measured_outcome` or `phenotype` has a `unit`.

### Perturbations

A perturbation is `{action, entity, detail, dose, time}`. The actions are `knockout`, `knockdown`, `overexpression`, `mutation`, `treatment` and `other`. `detail` is free text, such as which sites were mutated, and a `mutation` must have one. Genetic actions (`knockout`, `knockdown`, `overexpression`, `mutation`) act on a `gene`, or on an `rna` when the target is a non-coding RNA such as a long non-coding RNA or a microRNA. The schema cannot tell coding from non-coding, so it allows `gene` or `rna` and the writer chooses by that rule. `treatment` applies an agent or exposure, never a `gene`, `disease`, `phenotype`, `measured_outcome`, `gene_set`, `pathway_or_process`, `cellular_component` or `variant`.

### Doses and times

Wherever they appear, a dose or a time is `{value, unit}`, `{min, max, unit}` (with `min <= max`) or `{label}`. Numeric fields, including those inside `reported_stats`, accept only finite numbers (no `NaN` or `Inf`).

- How a treatment was given, its dose and its duration, goes on the perturbation: the subject, or the perturbation inside a condition.
- When the measurement was made, a time point or a phase, goes on `comparison.time`, on any type of comparison.
- A trend across doses or times carries its range on the comparison: `comparison.dose` on a `dose_response`, `comparison.time` on a `time_course`. `comparison.dose` appears on no other type.
- A dose range `{min, max, unit}` on a perturbation is allowed only in a claim whose comparison is a `dose_response`.
- A condition has no `dose` or `time` of its own.


### Author-stated open questions (`claim_type: open_question`, format 0.4+)

In version 0.4, `claim_type` adds `"open_question"` (refused in versions `0.2` and `0.3`). Use it only for unsolved questions explicitly posed by the paper's authors:

- **`direction` must be `"not_stated"`:** directional values (`increase`, `decrease`, `"null"`, `bidirectional`, `present`, `absent`) are refused on `open_question`, and `open_question` may use any biological predicate (effect, associational, or descriptive) with `direction: not_stated`.
- **No result fields:** `significance`, `reported_stats`, `magnitude`, and `comparison` are forbidden on `open_question`.
- **Both `subject` and `object` must be identified entities:** both participants must carry a real, non-placeholder resolved identifier (`id`, or `entity.id` for a perturbation) in a catalogued kind (and `organism` IDs must resolve in the registry/taxonomy; `gene_set` must carry a real `source` and `id`; `pathway_or_process` accepts a seeded active `GO:` biological process identifier). Vague filler, placeholder IDs (`TBD`, `N/A`, etc.), or unresolved entities without `id` are refused. Because `kind: method` is reserved for `method_performance` claims and identifierless kinds (`measured_outcome`, `cellular_component`, `other`) cannot act as identified ends, field-wide methods barriers cannot currently be entered as `open_question` claims; method comparisons remain `claim_kind: method_performance`.
- **Same grounding and zero-quote-leak rules:** provide `locator` text grounding (`quote` on `open_access_reuse`, or `sentence_sha256` and `short_anchor` on non-reuse entries) matching the paper's sentence, even when `rests_on: figure` or `both`; paraphrase any `notes` in your own words without verbatim paper sentences.
- **Limitations stay on findings:** study limitations (such as small sample size or single-sex cohorts) belong in `notes` on findings, never as `open_question` claims.
- **Map, disease views, and points:** open questions sit on the same edge as findings, are never counted as supporting evidence for directional findings or marked answered, show `"Later papers with claims on this edge: N"`, appear per disease, and earn `0` points.

### Predicates and directions

Predicates that state an effect or an association: increases, decreases, required_for, sufficient_for, no_effect_on, positively_associated_with, negatively_associated_with, differs_between, not_associated_with, associated_with, predicts, mediates, moderates, enriched_in.

Descriptive predicates, where nothing is compared: binds, modifies, localizes_to, marker_of, expressed_in, component_of, under_selection_in, conserved_across, gained_in, lost_in, precedes, occurs_in.

The association predicates are positively_associated_with, negatively_associated_with, not_associated_with and associated_with. `associated_with` is an association whose direction the paper does not state. Subject and object of an association can be swapped without changing what the claim says. With a `continuous` comparison the two are stored in alphabetical order of their labels, ignoring case, with a measured outcome that has `measures` placed by the label of the thing it measures (rule 18). The order is sorted by code, whichever way the entry gives it. The list is `$defs/association_predicates` in `claims.schema.json`.

Directions: increase, decrease, null, bidirectional, present, absent, not_stated. Write a null direction in quotes, `direction: "null"`. YAML reads an unquoted `null` as empty, and an unquoted `NO`, `yes` or `off` as false or true, so quote such words wherever they are meant as text.

Predicate and direction must agree where the pairing is determinate:

- `increases` and `positively_associated_with` take `direction: increase`.
- `decreases` and `negatively_associated_with` take `direction: decrease`.
- `associated_with` takes `direction: not_stated`.
- `no_effect_on` and `not_associated_with` take `direction: "null"`.
- `binds`, `component_of` and `expressed_in` take `direction: present`, or `direction: absent` when the authors looked for the relation and report it not there (rule 36).
- `marker_of`, `precedes` and `occurs_in` take `direction: present`. A marker defined by its absence, such as a cell type that lacks a surface protein, is written `expressed_in` with `direction: absent`. A count of zero in one group is `occurs_in` with `numerator: 0`.
- `localizes_to` takes `present` for "is found there", `absent` for "looked for and not found there", and `increase` or `decrease` for more or less of it there. It also takes `"null"`, for a form that did not move, as the design note writes that finding; only `bidirectional` is refused. Rule 14 lists only the first three, and the two are reconciled here by keeping `"null"`.
- `enriched_in` takes a gene set as subject and direction `increase`, `decrease` or `present`. Its object is a `pathway_or_process`, a `cellular_component` or a `gene_set` (rule 23). An enrichment of a set among the genes of the nucleus has `object: {kind: cellular_component, label: nucleus}`. Any other kind of object, such as a chemical, is refused.
- `differs_between`, `required_for`, `sufficient_for`, `modifies`, `mediates`, `moderates`, `predicts`, `under_selection_in`, `conserved_across`, `gained_in` and `lost_in` are left open: their direction depends on the finding. A `predicts` claim is written with `present`: the predicate is for a score, a classifier, or a single measured thing used as a biomarker, whose performance in a cohort is given as an AUC or a C-index (rule 19). The validator does not check it.

An enrichment is written in one of two ways (rule 23). An over-representation test asks whether a set holds more genes of the object than a background set does. Its comparator is the background set and its direction is `present`:

```yaml
subject: {kind: gene_set, label: genes higher in patients, defined_as: genes higher in patients than in healthy donors}
predicate: enriched_in
object: {kind: pathway_or_process, label: fixture process}
direction: present
comparison: {type: two_group, comparator: {label: all genes measured}}
```

A ranked test between two groups ranks every gene by its difference between the groups. The gene set's definition names the group of interest first, the comparator is the other group, and the direction says whether the object is enriched toward the group of interest (`increase`) or toward the comparator (`decrease`). `present` is not used for a ranked test. The validator does not check it.

```yaml
subject: {kind: gene_set, label: genes ranked in patients compared with healthy donors, defined_as: every measured gene ranked by expression in patients compared with healthy donors}
predicate: enriched_in
object: {kind: pathway_or_process, label: fixture process}
direction: increase
comparison: {type: two_group, comparator: {label: healthy donors}}
```

`precedes` and `occurs_in` write a number the paper gives for one group with nothing compared, as a relation between two named things (rule 24). The count goes in `reported_stats`. The object of `occurs_in` is the disease or the population the count was made in, never the unit that was counted. The counted unit is the experiment's `reported_unit`. The object of `precedes` is the thing that follows. A fixture sentence "30 of 40 episodes began with sign A" is:

```yaml
subject: {kind: phenotype, label: sign A}
predicate: precedes
object: {kind: phenotype, label: episode}
direction: present
significance: not_tested
reported_stats: {numerator: 30, denominator: 40}
```

A rate is not a part of a whole, so it never takes `numerator` and `denominator`: 120 events in 100 hours would be refused as a numerator above its denominator. The rate goes in `reported_stats` under a key that names its unit, and the experiment records the count of events as `reported_n: 120` with `reported_unit: event`. A fixture sentence "event A was recorded 120 times in 100 hours in patients with fixture disease B" is:

```yaml
subject: {kind: phenotype, label: event A}
predicate: occurs_in
object: {kind: disease, label: fixture disease B}
direction: present
significance: not_tested
reported_stats: {events_per_hour: 1.2}
```

`absent` is for a descriptive relation the authors looked for and report as not there: a gene product not detected in a cell type, a protein that does not bind another, a protein not found in a compartment (rule 36). It is written only with `expressed_in`, `binds`, `component_of` and `localizes_to`, and the schema refuses it with any other predicate. It is not `"null"`. `"null"` says a comparison found no change; `absent` says nothing was found, with nothing compared. A fixture sentence "FAKE_GENE_1 was not detected in fixture T cells" is:

```yaml
subject: {kind: protein, label: FAKE_GENE_1}
predicate: expressed_in
object: {kind: cell_type, label: fixture T cells}
direction: absent
significance: not_tested
claim_type: qualitative_result
asserted_strength: descriptive
```

The context says where the authors looked, and the experiment in `backed_by` says how. The absence holds there and nowhere else: the claim says nothing about other tissues, species or assays. A detection limit the paper gives goes in `reported_stats` under a key that names its unit.

`not_stated` is for a significant result whose direction the paper does not state. It is written only with `associated_with` or `differs_between`. `associated_with` takes no other direction, and the two signed association predicates keep their signed directions. With any other predicate `not_stated` is refused: by the schema where the predicate fixes its direction, and by `a4b.schema_v02` for the predicates left open. "FAKE_GENE_1 was significantly associated with FAKE_GENE_2", with no word on the sign, is `predicate: associated_with` with `direction: not_stated`. "FAKE_GENE_1 differed between patients and healthy donors (p = 0.01)", with no word on which group was higher, is `predicate: differs_between` with `direction: not_stated`.

Something applied is a perturbation. The subject of `increases`, `decreases`, `required_for`, `sufficient_for` or `no_effect_on` is never a bare participant of kind `chemical` or `exposure`. A bare participant stays allowed as the subject of an association or a descriptive predicate.

### Conditions

`conditions` is a set of the conditions under which a claim holds. Each has a `role` and an `entity` (a participant or a perturbation), and no dose or time of its own. In an `under`, `with`, `abolished_by` or `rescued_by` condition, something applied is a perturbation: a bare `chemical` or `exposure` is refused there. The roles:

- `requires`: the effect needs this.
- `abolished_by`: the effect is absent when this is present.
- `rescued_by`: the effect is restored by this.
- `only_in`: seen only in this background, cell line, genotype, population or sampling site.
- `under`: under this stimulus or exposure.
- `with`: together with this co-treatment.
- `via`: through this stated mediator.

`qualifiers` stays, for notes that do not change what the claim means. It never holds a key that has its own field: `dose`, `time`, `comparison`, `comparator`, `condition`, `conditions`, `requires`, `only_in`, `under`, `with`, `via`, `rescued_by`, `abolished_by`, `significance` or `form`, in any case. The list is `$defs/reserved_qualifier_keys` in `claims.schema.json`.

### Result claims, comparison and significance

A result claim is one of type `quantitative_result` or `qualitative_result`. The other types are `interpretation`, `hypothesis` and `method`.

- `significance` is required on a result claim. It takes one of six values:
  - `significant`: below the threshold the authors apply, after their correction when they make one.
  - `not_significant`: tested, and not below that threshold.
  - `nominal`: below the authors' unadjusted threshold and not below their corrected one. A fixture result of p = 0.03 where the authors correct for 40 tests and set the corrected threshold at 0.00125 is `nominal`. When the authors state no threshold for the test and print both a raw and an adjusted p value, both are recorded, as `p_value` and `p_adjust`, and the value is computed from them: `significant` if `p_adjust` is below 0.05, `nominal` if `p_value` is below 0.05 and `p_adjust` is not, and `not_significant` if `p_value` is 0.05 or more.
  - `asserted_without_test`: the authors call the result significant, and the paper names no test anywhere for that kind of comparison. A test the Methods name for that kind of comparison counts as named, and a Methods statement that names tests for comparisons between groups in general counts as a test named for every comparison between groups.
  - `not_tested`: the paper gives the result with no test at all, such as a count in one group.
  - `not_reported`: the paper says a test was run and does not give its result. A result with no star or p value beside it, where the Methods name the test, is `not_reported`, or `significant` if the authors call it significant. The authors call a result significant only in the sentence that states it or in the legend of its panel. A p value that can be read only off a plot's colour scale is `significant` when the whole range of the scale lies below the threshold the paper applies to that kind of test, whether the legend, the text or the Methods states it, and `not_reported` otherwise. A value printed in a panel that cannot be read at the supplied resolution is not a value: the result is `not_reported` unless the sentence or the legend calls it significant.
- `comparison` is required on a result claim with an effect or association predicate, and optional on a descriptive one. It has a `type`, and optionally a `comparator` and a `time` (when the measurement was made). A `dose_response` carries its `dose` range and a `time_course` its `time` range. A `two_group` comparison must name its comparator.
  - `two_group`: one named group against one named comparator. One arm of a design with many arms, and one phase against another, are each `two_group`.
  - `multi_level`: a trend across three or more ordered groups.
  - `time_course` and `dose_response`: a trend across three or more times or doses; requires a `time` or `dose` range (`{min, max, unit}` or `{label}`, not `{value, unit}`).
  - `continuous`: an association with a measured quantity.
  - `survival`: a difference in time to an event.
- A comparator is a participant, a perturbation, or `{label}` for a group such as untreated cells.
- `comparison.adjusted_for` lists the covariates of an adjusted model. It is left out for an unadjusted result, and when present it holds at least one covariate. Each is a participant or `{label}`, and a `{label}` is never only spaces. A participant's `id` is checked against the registry like any other. A univariable and a multivariable result are two claims (rule 21). A survival association adjusted for age and for a second measured gene is:

  ```yaml
  comparison:
    type: survival
    comparator: {label: patients with low FAKE_GENE_2}
    adjusted_for: [{label: age}, {kind: rna, label: FAKE_GENE_3}]
  ```

### Notes

`notes` is an optional string on a claim, in the contributor's own words, and never empty or only spaces and line breaks. It says what a reader of the claim needs to know and no field holds, such as that a value was read from a partly hidden label or that the paper does not name the comparator. `qualifiers` stays as it is, and entries that kept a note there remain valid.

```yaml
notes: The denominator was read from a partly hidden axis label.
```

### Reported statistics

`reported_stats` is free-form. These keys are defined, and `a4b.schema_v02` checks their types. Every other key stays allowed.

The keys are checked so that each statistic has one form and can be read by code without guessing. An entry that writes one of these keys in another form, such as `p_value: "<0.001"` or `stars: "***"`, or with a value the statistic cannot take, such as a p value of 1.5 or a confidence level of 0.95, is refused. The refusal says how to write the value. A `paper_id`, a `taxon`, a participant's `id` or a modified `residue` that ends in a line break, which a YAML block scalar can leave, is refused too.

- `p_value`: a number from 0 to 1, or `{value, relation}` with `value` from 0 to 1 and `relation` one of `below`, `equal` or `above`. "p < 0.001" is `{value: 0.001, relation: below}`, never the string `"<0.001"`. No p value is below 0 or above 1, so `{value: 0, relation: below}` and `{value: 1, relation: above}` are refused. A -log10 p value or a p value given as a percentage goes under another key.
- `stars`: the stars a figure prints, a whole number from 1 to 4. Three asterisks are written `3`, never `"***"`.
- `ci`: `{low, high, level}`, with `low` not above `high`. `level` is the confidence level as a percentage above 0 and below 100, such as 95, 99 or 90. A level of 1 or less reads as a fraction and is refused: a 95% interval has `level: 95`, never `0.95`. `level` is left out when the paper does not state it.
- `numerator` and `denominator`: whole numbers, zero or more, with the numerator not above the denominator when both are given.
- `read_from_figure` and `approximate`: `true` or `false`.

The writing rules name six more keys. They are free keys: the schema accepts them, and their types are not checked.

- `p_adjust`: a p value after the authors' correction for multiple tests, written like `p_value` (rule 22).
- `p_at_most` and `p_adjust_at_most`: the upper end of a colour scale that is the only place a raw or an adjusted p value can be read, with `approximate: true` and `read_from_figure: true` (rule 22). A fixture scale for the adjusted p that runs from 0.001 to 0.004 is `p_adjust_at_most: 0.004`.
- `threshold_p`: a threshold that applies to every item of a panel or an analysis, such as a legend key "P < 0.05" or a cut-off in the Methods (rule 28). It is not a statistic of one claim and is never written as `p_value`.
- `auc` and `c_index`: the AUC or the C-index of a score, classifier or biomarker. They are the statistics of a `predicts` claim, and `c_index` also goes on a survival association claim whose score has a hazard ratio (rule 19).

`claim_type` follows from `reported_stats` and is computed from it (rule 28). A result claim is `quantitative_result` when its statistics hold at least one number, a p value written as `{value, relation}`, or a confidence interval under a key other than `stars`, `threshold_p`, `read_from_figure`, `approximate` or a key ending `_at_most`. Otherwise it is `qualitative_result`.

A fixture hazard ratio read off a forest plot:

```yaml
reported_stats:
  hazard_ratio: 1.6
  ci: {low: 1.1, high: 2.3, level: 95}
  p_value: {value: 0.05, relation: below}
  stars: 1
  read_from_figure: true
  approximate: true
```

### What a claim rests on, and verification

- `rests_on` is required on every claim: `text`, `figure` or `both`.
- `verification_status` is set by the system (`unverified`, `machine_verified`, `reader_verified`, `disputed`) and stored outside contributor-editable files; a contributor's `claims.yaml` never sets it.

Machine grounding results for `open_access_reuse` (quote-grounded) and `free_to_read_no_reuse` (`sentence_sha256` and `short_anchor` hash-grounded) entries that pass `a4b check-paper --verifications-dir` against fetched or cached full text are written to `trusted_verifications/<paper_id>.claims.json`, keyed by `claims_content_sha256` (`closed_access` and `--text` runs never earn `machine_verified`; a failed or `not checked` run removes any existing machine verification artifact for that paper). A claim's status is derived with precedence `disputed` > `reader_verified` > `machine_verified` > `unverified`: `disputed` when any accepted review records `conflicts`, `overclaim: true`, or `data_supports: "no"`, surviving edits unless the claim's canonical content changed and a current review that caught its planted check explicitly supports it (`agrees` or `different_form`) without disputing it (and the paper gate automatically refuses edits that delete, rename, or split a `disputed` claim ID, since disputes stay until a reader re-reviews); `reader_verified` when at least one current accepted review that caught its planted check records `agrees` or `different_form` (reviews on papers with no planted-check candidate never count toward `reader_verified`); `machine_verified` when the trusted grounding artifact matches the current `claims_content_sha256` and the claim has a grounded `locator.quote` (`open_access_reuse`) or grounded `locator.sentence_sha256` and `locator.short_anchor` (`free_to_read_no_reuse`); and `unverified` otherwise.

### Locator

`locator` is required on every claim. `section` is required and says where in the paper the claim is stated. The other fields are `figure_or_table`, `quote`, `sentence_sha256` and `short_anchor`, each text or null. `a4b check-paper` applies these rules:

- A claim that rests on `text` or `both` has a `quote` or a `sentence_sha256`.
- A claim that rests on `figure` or `both` names its panel or table in `figure_or_table`.
- An entry whose `access_status` is `open_access_reuse` may store a `quote`, and the quote must be found in the paper.
- An entry with any other `access_status` stores no `quote`. It stores the `sentence_sha256` of the sentence and a `short_anchor` of at most eight words, and the anchor is stored only beside the hash.
- On an entry whose `access_status` is not `open_access_reuse`, `models_disease` items and discrepancy statements from the paper's text also store `sentence_sha256` and `short_anchor` (at most eight words) in place of `quote`; `citations` must be empty.
- `citations` is refused in every entry, since only a review holds citations and `a4b check-paper` does not accept a review.

### Conclusions

A conclusion the authors draw from their results is a claim of type `interpretation`. It names an entity or a concept as any claim does, and it lists in `supported_by_claims` the IDs of at least one result claim in the same file. Only interpretation claims carry this list. A conclusion that no result claim backs is not entered.

### Discrepancies

`discrepancies` is an optional list in `claims.yaml`, beside `claims`. It records a place where the paper disagrees with itself or with a repository record (rule 26). Each item has:

- `discrepancy_id`, unique within the file.
- `kind`: `within_paper` when two places in the paper disagree, and `paper_vs_repository` when the paper and a repository record disagree.
- `statements`: exactly two, and not the same statement twice. Each gives what the source states and where it came from. A statement from the paper's text has `quote` (accepted on `open_access_reuse` entries, which also accept `sentence_sha256` and `short_anchor`) or `sentence_sha256` and `short_anchor` (required on `free_to_read_no_reuse` and `closed_access` entries), together with a `locator` (`section`, and optionally `figure_or_table`). A statement from a repository has `quote`, `repository`, `accession` and `field`. A `within_paper` discrepancy has two statements from the paper. A `paper_vs_repository` discrepancy has one from the paper and one from a repository, in either order. A statement from the paper that says what a figure image shows, and so cannot be quoted from the paper's text, carries `read_from_figure: true`. Its `quote` is a description of the panel in the contributor's words, its locator names the panel in `figure_or_table`, and it is not expected to match the paper's text. When a sentence and a panel disagree on the direction or the significance of a result, the claim follows the sentence on direction, and on significance unless the panel prints a p value for the result, which then decides (rule 22). The `rests_on` follows rule 27. The panel's reading is such a statement (rule 26). A fixture statement of this kind is `{quote: bars higher in group A, locator: {section: Results, figure_or_table: "Figure 3C"}, read_from_figure: true}`.
- `claim_ids`: the claims the disagreement touches, each a claim in the same file and each named once. The list may be empty, because a discrepancy can concern something no claim was entered for, such as the number of samples.

`discrepancy_id`, each `quote`, `sentence_sha256`, `short_anchor`, and a statement's `locator.section` and `locator.figure_or_table` are never empty or only spaces and line breaks. An entry whose `access_status` is not `open_access_reuse` stores no `quote` on a statement from the paper's text (one with a `locator` and without `read_from_figure: true`): it stores `sentence_sha256` and `short_anchor` (at most eight words, obtained with `a4b sentence-locator`), and keeps `quote` only on `read_from_figure: true` statements (in the contributor's words) and `repository` statements.

A discrepancy has no field for a verdict, and any key not named here is refused. It says that two statements differ, not which is right.

```yaml
discrepancies:
  - discrepancy_id: FIX.d01
    kind: paper_vs_repository
    statements:
      - {quote: fixture sentence naming the tissue, locator: {section: Methods}}
      - {quote: fixture record naming another tissue, repository: GEO, accession: GSE000000, field: source name}
    claim_ids: [FIX.c01]
```

## Method performance claims

A `method_performance` claim states how well a method, model, normalization, classifier or assay does a task, alone or against a comparator. Rule 35 says when to use one. It is validated against `$defs/method_performance_claim` in `claims.schema.json`. Only the fields below are allowed.

| Field | Required | Type / Values |
| --- | --- | --- |
| `claim_id` | Yes | string (1 to 200 characters, unique across `claims[]`) |
| `claim_kind` | Yes | `"method_performance"` |
| `method` | Yes | `{kind: "method", label, version?, id?}` |
| `task` | Yes | `{label (1 to 500 characters), outcome_ref?, assay_ref?, target_entity?}` |
| `comparator` | Conditional | `{kind: "method", label, version?, id?}`. Required for `outperforms`, `underperforms`, `equivalent` and `mixed`. Forbidden for `standalone`. |
| `comparison_outcome` | Yes | `outperforms`, `underperforms`, `equivalent`, `mixed` or `standalone` |
| `metrics` | Yes | array of 1 to 20 metric objects |
| `significance` | Yes | one of the six values under "Result claims, comparison and significance" |
| `evaluation_split` | Yes | `held_out_external`, `held_out_internal`, `cross_validation`, `authors_own_data`, `synthetic_or_simulation` or `unclear` |
| `split_notes` | No | string (1 to 500 characters) |
| `is_authors_own_method` | No | true or false |
| `context_id` | Yes | string that resolves in `experiments.yaml -> contexts[]` |
| `backed_by` | Yes | non-empty array of `experiment_id`s, at least one in `context_id` |
| `dataset_count` | No | integer of 1 or more |
| `house_model_setting_ref` | No | array of 1 to 10 `{setting, relation, note?}` |
| `rests_on` | Yes | `text`, `figure` or `both` |
| `locator` | Yes | the `locator` object of biological claims |
| `notes` | No | string (1 to 2000 characters, never only spaces) |

The `method` and the `comparator` are participants of kind `method`. A participant of kind `method` is allowed only in these two fields and is refused anywhere else, including a biological claim and `task.target_entity`. Its `label` is required, one line of free text of 1 to 200 characters. Its `version` is optional, one line of 1 to 100 characters. Its `id` is optional and one line, and is never `UNRESOLVED:` or `PENDING:`. A contributor leaves `id` out, and it is not looked up in the registry.

In `task`, `outcome_ref` is a participant of kind `measured_outcome`, `assay_ref` is a registry assay identifier, and `target_entity` is any participant other than a method. `outcome_ref` and `target_entity` are checked against the registry like any participant, and `assay_ref` must be an assay in the registry.

### Metrics

Each metric requires `name` (free text of 1 to 100 characters, lowercase snake_case preferred) and `higher_is_better` (true or false). It also needs a numeric `method_value`, or a numeric `delta` when `method_value` is null. The optional fields are `comparator_value`, `delta`, `unit` (1 to 100 characters), `uncertainty`, `p_value`, `p_adjust`, `read_from_figure` and `approximate`. `uncertainty` is `{ci?, sd?, se?}`, and `ci` is `{low, high, level?}`. The numeric fields may be null.

`a4b.schema_v02` adds these checks:

- All numbers are finite.
- `p_value` and `p_adjust` follow the `reported_stats.p_value` rule: a number from 0 to 1, or `{value, relation}` with `relation` one of `below`, `equal` or `above`. `{value: 0, relation: below}` and `{value: 1, relation: above}` are refused.
- `uncertainty.ci` has `low` not above `high`. Its `level`, when given, is a percentage above 1 and below 100, so `95` and never `0.95`.
- When a metric gives both `method_value` and `comparator_value`, `higher_is_better` decides which one is better. If some metrics favour the method and others favour the comparator, `comparison_outcome` must be `mixed`. Among the metrics that give both values, a claim of `outperforms` needs at least one that favours the method, and a claim of `underperforms` needs at least one that favours the comparator.

### House model settings

`house_model_setting_ref` links a claim to a modelling choice the project records. Each item has a `setting`, a `relation` and an optional `note` of 1 to 500 characters. The `setting` is one of `models.count_normalization`, `models.log_transform`, `models.m0_unadjusted`, `models.m1_covariates`, `models.m2_composition`, `models.fdr_method`, `models.pseudobulk_aggregation` and `models.survival_model`. The `relation` is `supports`, `challenges` or `informs`.

A fixture comparison of two methods on a task, with the fields the rule decides (a real claim also has `claim_id`, `context_id` and `backed_by`):

```yaml
claim_kind: method_performance
method: {kind: method, label: fixture method A}
task: {label: separate fixture disease A from healthy donors}
comparator: {kind: method, label: fixture method B}
comparison_outcome: outperforms
metrics:
  - name: auc
    higher_is_better: true
    method_value: 0.91
    comparator_value: 0.84
    delta: 0.07
    uncertainty: {ci: {low: 0.87, high: 0.95, level: 95}}
significance: significant
evaluation_split: held_out_external
is_authors_own_method: true
rests_on: both
locator: {section: Results, figure_or_table: "Figure 4B"}
```

### Hard graph isolation

No `method_performance` claim ever becomes an edge between biological entities:

- `a4b.normaliser.read_entry` separates biological `claims` from `method_performance_claims`.
- `a4b.compiler.compile_map` writes only biological claims into `claims` and `claims_normalised`, and stores method claims in `method_performance_claims`, `method_performance_metrics` and `house_model_evidence`.
- `a4b.site.claims_map` and `a4b.disease_view` never emit biological edges from `method_performance` claims.
- `entry_marks` skips them.

## links.yaml

`schema_version`, `paper_id` and `links` are required. Each item of `links` requires:

- `claim_id`: a claim in `claims.yaml`.
- `contrast_id` and `feature_id`: text.
- `link_status`: `proposed`, `rubric_confirmed`, `proxy_only` or `disputed`.
- `link_type`: `same_experiment`, `same_paper_other_assay`, `independent_dataset`, `cross_species_ortholog` or `proxy`.
- `variable_match`: `exact`, `same_target_other_method` or `related`.
- `context_match`: `exact`, `parent_anatomy_or_bulk`, `sibling` or `ortholog_species`.
- `modality_match`: `same` or `different`.

`notes` is optional text or null.

## Who enforces what

The schema files enforce the fields, the fixed lists, the identifier pattern of each kind (with no line break at the end of an identifier, a taxon or a residue), the delivery rules by mode, actions against entity kinds, predicate against direction, the shapes of doses and times on comparisons and conditions, the rules that depend on a claim's type or predicate, and the research and review rule on the whole entry.

`a4b.schema_v02` adds, after the schema:

- finite numbers everywhere, including inside `reported_stats`;
- `migrated_from` and the migration marker refused in a contributor's entry, at every entry point;
- unique IDs (`model_id`, `context_id`, `experiment_id`, `claim_id`), and a `dataset_id` named once on an experiment, compared without regard to letter case;
- `paper_id` the same in every file, and every `context.model_id`, `experiment.context_id`, `claim.context_id`, `claim.backed_by` and `link.claim_id` resolving;
- each claim backed by at least one experiment in its own context;
- every ID in `supported_by_claims` a result claim in the same file, never the claim itself;
- `min <= max` in every range, and a dose range on a perturbation only in a `dose_response` claim;
- no key in `qualifiers` that has its own field;
- the types of the defined keys of `reported_stats`, a p value from 0 to 1, a confidence interval's `low` not above its `high` and its `level` a percentage, and a numerator not above its denominator;
- `direction: not_stated` only with `associated_with` or `differs_between`, for the predicates whose direction the schema leaves open;
- unique `discrepancy_id`, a discrepancy's `kind` matching where its two statements come from, two statements that differ, and every ID in a discrepancy's `claim_ids` a claim in the same file;
- a gene, RNA or protein participant carrying its own `taxon` where its claim's context has a `host_taxon`;
- an experiment's `variable` carrying a `delivery` unless it repeats a perturbation of its context's model;
- on a `method_performance` claim, the finite numbers, p value, interval and `comparison_outcome` checks under "Metrics";
- identifiers against the registry: each `id` is in the registry with the type its kind expects, a gene identifier belongs to the participant's species, no gene, RNA or protein of a species without a gene table has an `id`, and an assay identifier (an experiment's `assay` and a method task's `assay_ref`) is a registry assay. A participant of kind `method` outside a method claim's `method` and `comparator` is refused. An organism's NCBI Taxonomy identifier and every `taxon` are accepted for any species.

`a4b check-paper` adds, after the format check, what depends on the paper's text and `access_status`:

- no `review` and no entry with zero claims;
- the `locator` rules under "Locator", and quotes found in the paper;
- `models_disease` and paper-text discrepancy statements grounded in the paper (`quote` on `open_access_reuse` entries, or `sentence_sha256` and `short_anchor` with no `quote` when `access_status` is not `open_access_reuse`);
- `schema_version: "0.4"` in every file.

Only `validate_entry` and `validate_entry_docs` run all of the format checks. `validate` on one file runs the checks that need only that file, and the registry check only when given a registry.

Most refusals give the plain message of the `jsonschema` library when the schema makes them, such as `'present' was expected`, and a written reason when `a4b.schema_v02` makes them. The schema's refusals for the object of an enrichment, for a `dataset_id`, for a locatable dataset with no `dataset_id` or no repository, and for a field left blank carry a written reason.

## Marks

A mark names a claim a reader should look at again. It is not an error, and a marked entry still validates. `entry_marks(entry)` in `a4b.schema_v02` takes an entry that validates and returns a list of `(claim_id, mark, sentence)`. `a4b check-paper` prints each one as a MARK line. A `method_performance` claim carries no mark.

The effect predicates are `increases`, `decreases`, `required_for`, `sufficient_for` and `no_effect_on`, the list `$defs/applied_effect_predicates` in `claims.schema.json`. An experiment applied something when its `design` is `randomised_controlled_trial`, `non_randomised_intervention` or `controlled_laboratory_experiment`. Every other design, `mendelian_randomisation` and `in_silico_reanalysis` among them, applied nothing.

- `wording_beyond_design`: `asserted_strength` is `causal` and the predicate is not an effect predicate (rule 20). A Mendelian randomisation estimate written as `positively_associated_with` with `asserted_strength: causal` carries this mark, and so does a causal `differs_between`, `predicts` or `marker_of`.
- `effect_without_intervention`: the predicate is an effect predicate, the subject is not a perturbation, and no experiment in `backed_by` applied anything (rule 20). A claim whose subject is a perturbation counts as something applied, whatever the design.
- `group_difference_as_association`: the predicate is `positively_associated_with` or `negatively_associated_with` and the comparison is `two_group` (rule 17). A difference between two groups is written `differs_between`.
- `enrichment_not_associational`: the predicate is `enriched_in` and `asserted_strength` is not `associational` (rule 23). A causal enrichment also carries `wording_beyond_design`.
- `group_difference_without_direction`: the predicate is `differs_between` and the direction is not `increase`, `decrease` or `not_stated` (rule 17). The sentence tells the reader that a difference reported as absent, with nothing applied, is written `not_associated_with`.
- `same_association_twice`: two claims in the entry state the same association with subject and object in the opposite order (rule 18). Both claims are marked, and each sentence names the other.
- `possible_duplicate`: two claims in the entry fall in the same within-entry relation bucket (`predicate_family`, context, comparison, conditions, and direction) after applying map aliases and resolving label-only gene, RNA, or protein symbols against the registry (scoped by the context's `taxon`), when they do not already share `(predicate, association_key)`. Both claims are marked, and each sentence names the other claim and the resolved gene or alias match.
- `label_modification_without_form`: a gene, RNA or protein participant carries an explicit modification or cleavage cue in its `label` (such as `phospho-`, `pSer`/`pThr`/`pTyr`, `pS6`, `Ser473`, `acetylated`, `methylated`, `ubiquitinated`, or `cleaved`) without a structured `form` field (rule 12).
- `absent_with_perturbation`: `direction` is `absent` and the subject is a perturbation (rule 36). A loss caused by something applied is written `decreases`, not `absent`.
- `absent_with_comparison_or_stats`: `direction` is `absent` and the claim carries a `comparison`, a tested `significance` (`significant`, `not_significant`, `nominal` or `asserted_without_test`), or comparative/effect statistics in `reported_stats` (rule 36). Detection limits in `reported_stats` are unmarked.

`association_key(claim)` is the key behind `same_association_twice`, for code that counts claims. It is built from the predicate, the subject and the object, the context, the whole comparison and the conditions. Two claims whose comparisons differ in their time, dose or covariates have different keys. The conditions and the covariates in `adjusted_for` are sets, so their order does not change the key. With an association predicate the subject and the object are sorted, so the two orders give the same key. With any other predicate they keep their order. A participant with an `id` is compared by its `id` and not its label, and a `phenotype`'s `unit` is ignored in link comparison. The claim that FAKE_GENE_1 is positively associated with FAKE_GENE_2 and the claim that FAKE_GENE_2 is positively associated with FAKE_GENE_1, in one context with one comparison, have the same key.

## Writing rules

The procedure's first sixteen rules for writing each thing one way, with the same meaning. Rules 17 to 36 follow them, in short form. Each is marked: **schema** where the schema files refuse a breach, **second step** where `a4b.schema_v02` does, and **writer** where neither can tell, because the two records are both legal and only the paper says which is right. Many rules are partly checked; the mark says which part.

1. **A readout.** When what was measured is the amount of one gene product, the object is that gene, RNA or protein. Anything else is a measured outcome. When the outcome is a property of a named thing, such as the IC50 of a drug, the label is the property alone and the thing goes in `measures`. *Writer.* The schema allows `measures` only on a measured outcome and `unit` only on a measured outcome or phenotype, and cannot tell whether a label names a gene product or a property of a named thing.
2. **Something the experimenter applied** is a perturbation, never a bare participant. *Schema*, for a bare `chemical` or `exposure` as the subject of `increases`, `decreases`, `required_for`, `sufficient_for` or `no_effect_on`, and in an `under`, `with`, `abolished_by` or `rescued_by` condition. *Writer* for anything else applied, such as a mixture entered as `other`.
3. **A change to a gene.** One the experimenter made is a perturbation with the action `mutation` and a `detail`. One an organism carries is a participant of kind `variant`. *Schema*, for a `mutation` with no `detail`. *Writer*, for which of the two it is.
4. **The action** is one of knockout, knockdown, overexpression, mutation, treatment, other. Applying any chemical or agent is a treatment. *Schema*, for the list and for actions against entity kinds. *Writer*, for which action fits.
5. **A series of doses or times.** A trend the authors state is one claim with the range. Otherwise it is one claim per dose or time the authors report on its own. Rule 34 covers a series the authors sum up in one number. *Schema*, for a range on a `dose_response` or `time_course`. *Second step*, for a dose range on a perturbation outside a `dose_response`. *Writer*, for whether the authors state a trend.
6. **A trend and a null.** A direction that did not reach significance is entered, with its direction and marked not significant, only when the authors state the trend in the text or a legend. For a result that is not significant, an agent does not supply a direction the authors do not claim. A significant result shown in a figure and not spelled out in the text is a claim with `rests_on: figure`, when the panel labels the item and marks it significant (rule 29). A null that only a figure shows is one claim (rule 31). A result reported as no difference is `no_effect_on`. Rule 20 says when it is `not_associated_with` instead. *Schema*, for predicate against direction (`no_effect_on` takes `"null"`, `increases` takes `increase`). *Writer*, for what the authors state.
7. **Where a dose and a time go.** How a treatment was given, its dose and its duration, goes on the perturbation, whether that is the subject or sits inside a condition. When the measurement was made goes on the comparison. The comparison also carries the range when the claim is a trend. A condition has no dose or time of its own. *Schema*, for no dose or time on a condition, `comparison.dose` only on a `dose_response`, and a range on a trend. *Second step*, for a dose range on a perturbation. *Writer*, for whether a time says how a treatment was given or when the measurement was made.
8. **Which thing is the subject.** In an experiment, the perturbation. In an observation, the thing that was measured, with the disease or group as the object. Rules 17, 18 and 32 extend this. *Writer*, beyond what rule 2 refuses.
9. **The entity of a genetic perturbation** is the gene, except a non-coding RNA, which is written as the RNA. *Schema*, for `gene` or `rna` and nothing else. *Writer*, for coding against non-coding.
10. **A model or a variable.** An animal or a cell line that carries a lasting engineered change and is used across experiments is a model. Something applied within one experiment is that experiment's variable. A line changed by long exposure, with no engineered change, is not a model in this sense (rule 33). *Second step*, for a variable's delivery against its context's model. *Writer*, for which is which.
11. **A patient cohort's disease** is recorded on the context, as the state of the sample. A disease with no standard term is written by name with no identifier. *Schema*, for the shape of `disease_state`. *Writer*, for where the disease is recorded.
12. **A phospho readout** is the protein with its modification, never the gene and never a measured outcome. A ratio of phospho to total protein is the modified protein with its form marked `relative_to_total: true`. An antibody that reads phosphorylation with no named site gives the modification with no residue or position. *Schema*, for a form only on a gene, RNA or protein, `relative_to_total` only with modifications, `measures` only on a measured outcome, and a `unit` only on a measured outcome or phenotype. *Writer*, for the gene against the protein and a phospho readout written as an outcome.
13. **A rescue.** What lasts is the background, and what was applied is the subject. In "rapamycin rescued hypertrophy in Tsc2-knockout mice", the knockout is the model, rapamycin the subject, the claim that rapamycin decreases hypertrophy, and the comparison with untreated knockout mice. `rescued_by` is used only when both perturbations were applied within the same experiment. *Writer.*
14. **Where something is in the cell** is written with `localizes_to`: `present` for "is found there", `absent` for "looked for and not found there" (rule 36), `increase` or `decrease` for more or less of it there. *Schema*, which also keeps `"null"` for a form that did not move, as the design note writes it, and refuses `bidirectional`.
15. **The quantity** is the one the authors name in the quoted sentence. Stability is not rewritten as decay. *Writer.*
16. **`qualifiers` never hold a condition, a dose or a comparison.** Those have their own fields. *Second step*, for the keys listed under "Conditions".

Rules 17 to 36 are written in full in the procedure, which holds their wording. Each is given here by its title and by who enforces it. **Mark** means that `entry_marks` names the claim and the entry stays valid.

17. **A difference between groups** is `differs_between`, with the group of interest as the object, the other group as the comparator, and direction `increase`, `decrease` or `not_stated`. *Mark*, for any other direction, and for `positively_associated_with` or `negatively_associated_with` with a `two_group` comparison. *Writer*, for the order of the groups, and for any other predicate written for a difference between groups.
18. **A correlation between two measured things** is an association predicate with a `continuous` comparison, and `associated_with` when the paper does not state the direction. `not_associated_with` also writes a difference between groups reported as absent, with a `two_group` comparison (rule 17). *Schema*, for `associated_with` with `not_stated` and the signed predicates with their signs. With a `continuous` comparison the subject and the object are in alphabetical order of their labels, ignoring case, and code stores them so. *Mark*, for the same association entered in both orders. *Writer*, for the authors' causal reading in `asserted_strength`.
19. **Survival and prediction.** Survival has the endpoint as its object and an association predicate. A score, classifier or biomarker whose performance in a cohort is given as an AUC or a C-index is a `predicts` claim, one per cohort, with direction `present`; a separate survival panel with a hazard ratio is its own survival claim. *Writer.*
20. **Cause and association.** The design decides the predicate. *Mark*, for `asserted_strength: causal` on a predicate that is not an effect predicate, and for an effect predicate on a claim whose subject is not a perturbation and whose experiments applied nothing by their design. *Writer*, for whether something was applied in an experiment whose design does not say.
21. **An adjusted model** lists its covariates in `comparison.adjusted_for`. *Schema*, for the shape of the list. *Writer*, for entering the unadjusted and the adjusted result as two claims.
22. **Significance is what was tested.** *Schema*, for the six values. *Writer*, for which one fits.
23. **Enrichment.** *Schema*, for a gene set as subject, for a pathway or process, a cellular component or a gene set as object, and for the three directions. *Mark*, for an asserted strength other than `associational`. *Writer*, for the order of the groups in `defined_as`, the comparator and the direction.
24. **A number in one group, with nothing compared,** is written with `precedes` or `occurs_in`. The object of `occurs_in` is the disease or the population, never the counted unit. A count out of a whole takes `numerator` and `denominator`; a rate takes a key of its own. *Schema*, for direction `present`. *Second step*, for the numerator and the denominator. *Writer*, for the rest.
25. **How many claims.** *Writer.*
26. **A paper that disagrees with itself** is recorded in `discrepancies`. *Schema*, for the two statements and for no verdict. *Second step*, for the claims it names. *Writer*, for recording it at all.
27. **What a claim rests on.** *Writer.*
28. **Qualitative or quantitative.** The type is computed from `reported_stats`. *Writer*, for what is recorded there, and for a shared threshold as `threshold_p` and never `p_value`.
29. **Items a panel shows and the text does not name.** *Writer.*
30. **Membership of a set the paper derived** is not a claim, and neither is the set's size. Both go in `defined_as`. *Writer.*
31. **A null that only a figure shows** is one claim. *Writer.*
32. **Two perturbations in one comparison.** *Writer.*
33. **A line or strain derived by selection or long exposure.** *Mark*, for `asserted_strength: causal` on its `differs_between` (rule 20). *Writer*, for the rest.
34. **Several readouts of one experiment.** *Writer.*
35. **Method performance and method comparisons.** A comparison of methods, or a method's benchmark on a task, is a `method_performance` claim. A single biological score, classifier or biomarker whose performance is given as an AUC or a C-index is a `predicts` claim (rule 19). *Schema*, for the fields, the comparator rule and the metrics. *Second step*, for the numbers and `comparison_outcome` against the metrics. *Writer*, for which of the two kinds a result is.
36. **An absence.** A relation the authors looked for and report as not there is a claim with `direction: absent`. *Schema*, for `absent` only with `expressed_in`, `binds`, `component_of` and `localizes_to`, and never with `marker_of`. *Writer*, for whether the authors looked: a thing the paper does not mention is not an absence.

A disease is recorded once: on the model for an engineered model (`models_disease`), on the context for a sample that has the disease (`disease_state`). *Writer.*

### Worked examples of rules 17 to 34

Each example gives a fixture finding and the claim, or the claims, it is written as. Only the fields the rule decides are shown. A real claim also has `claim_id`, `context_id`, `claim_type`, `asserted_strength`, `author_certainty`, `backed_by`, `significance`, `rests_on` and `locator`. Rule 18 is written out under "Predicates and directions", rule 21 under "Result claims, comparison and significance", rules 23 and 24 under "Predicates and directions", and rule 26 under "Discrepancies".

**Rule 17, a difference between groups.** "FAKE_GENE_1 was higher in patients with fixture disease A than in healthy donors (p = 0.01)." The thing measured is the subject, the disease group is the object, the healthy donors are the comparator, and the direction says how the subject stands in the object group.

```yaml
subject: {kind: rna, label: FAKE_GENE_1}
predicate: differs_between
object: {kind: disease, label: fixture disease A}
direction: increase
comparison: {type: two_group, comparator: {label: healthy donors}}
reported_stats: {p_value: 0.01}
```

**Rule 19, survival.** "High FAKE_GENE_2 went with shorter overall survival (hazard ratio 1.8, 95% CI 1.2 to 2.7, p = 0.004)." The endpoint is the object, as a measured outcome. A hazard ratio above 1 is shorter survival, so the predicate is `negatively_associated_with` and the direction `decrease`. The object is never "risk of death".

```yaml
subject: {kind: rna, label: FAKE_GENE_2}
predicate: negatively_associated_with
object: {kind: measured_outcome, label: overall survival}
direction: decrease
comparison: {type: survival, comparator: {label: patients with low FAKE_GENE_2}}
reported_stats: {hazard_ratio: 1.8, ci: {low: 1.2, high: 2.7, level: 95}, p_value: 0.004}
```

**Rule 19, an endpoint named as an event.** "High FAKE_GENE_2 went with recurrence (hazard ratio 1.8)." The object is the time free of the event, recurrence-free survival, so a hazard ratio above 1 is `decrease`. The authors' word for the endpoint is kept in `notes`.

```yaml
subject: {kind: rna, label: FAKE_GENE_2}
predicate: negatively_associated_with
object: {kind: measured_outcome, label: recurrence-free survival}
direction: decrease
comparison: {type: survival, comparator: {label: patients with low FAKE_GENE_2}}
reported_stats: {hazard_ratio: 1.8}
notes: The paper names the endpoint as recurrence.
```

**Rule 25, how many claims.** "The fractions of fixture cell types A and B were each lower in patients (p = 0.01 and p = 0.03)." Each item has its own test, so each is a claim. A fraction of a cell type is a measured outcome that measures the cell type (rule 17). A sentence that says "several cell types were lower", with no number for any of them, is one claim.

```yaml
- subject: {kind: measured_outcome, label: fraction of cells, measures: {kind: cell_type, label: fixture cell type A}}
  predicate: differs_between
  object: {kind: disease, label: fixture disease A}
  direction: decrease
  comparison: {type: two_group, comparator: {label: healthy donors}}
  reported_stats: {p_value: 0.01}
- subject: {kind: measured_outcome, label: fraction of cells, measures: {kind: cell_type, label: fixture cell type B}}
  predicate: differs_between
  object: {kind: disease, label: fixture disease A}
  direction: decrease
  comparison: {type: two_group, comparator: {label: healthy donors}}
  reported_stats: {p_value: 0.03}
```

**Rule 25, a table whose rows each carry a test.** A fixture table gives twelve cytokines, each with a fold change and a p value, and the text says only "several were raised". Rows significant by the authors' threshold of 0.05 are one claim each. Three are, and FAKE_GENE_8 is one of them. The other rows are one null claim whose subject is the set of those rows, in the form of rule 31. A result given only in a table rests on `figure` (rule 27).

```yaml
- subject: {kind: protein, label: FAKE_GENE_8}
  predicate: differs_between
  object: {kind: disease, label: fixture disease A}
  direction: increase
  comparison: {type: two_group, comparator: {label: healthy donors}}
  rests_on: figure
  locator: {section: Results, figure_or_table: "Table 2"}
  reported_stats: {fold_change: 2.4, p_value: 0.003}
- subject: {kind: gene_set, label: nine cytokines of Table 2, defined_as: "the nine cytokines of Table 2 with p of 0.05 or more: FAKE_GENE_9 to FAKE_GENE_17"}
  predicate: not_associated_with
  object: {kind: disease, label: fixture disease A}
  direction: "null"
  comparison: {type: two_group, comparator: {label: healthy donors}}
  significance: not_significant
  rests_on: figure
  locator: {section: Results, figure_or_table: "Table 2"}
```

**Rule 27, what a claim rests on.** "Figure 2A shows FAKE_GENE_1, FAKE_GENE_2 and FAKE_GENE_3 in patients and donors." The sentence lists the items, and the result, FAKE_GENE_3 higher in patients with a star, is visible only in the panel. The claim rests on `figure`. Had the sentence said "FAKE_GENE_3 was higher in patients (Figure 2A)", it would rest on `both`.

```yaml
subject: {kind: rna, label: FAKE_GENE_3}
predicate: differs_between
object: {kind: disease, label: fixture disease A}
direction: increase
comparison: {type: two_group, comparator: {label: healthy donors}}
rests_on: figure
locator: {section: Results, figure_or_table: "Figure 2A"}
reported_stats: {stars: 1, read_from_figure: true}
```

**Rule 28, qualitative or quantitative.** "FAKE_GENE_1 was higher in patients (fold change 2.1, p = 0.02)." The paper gives a number for the result, so the claim is `quantitative_result`. "FAKE_GENE_1 was higher in patients", with no number anywhere, is `qualitative_result`.

```yaml
subject: {kind: rna, label: FAKE_GENE_1}
predicate: differs_between
object: {kind: disease, label: fixture disease A}
direction: increase
comparison: {type: two_group, comparator: {label: healthy donors}}
claim_type: quantitative_result
reported_stats: {fold_change: 2.1, p_value: 0.02}
```

**Rule 29, items a panel shows and the text does not name.** A panel of twelve genes labels each one and marks FAKE_GENE_4 with two stars. FAKE_GENE_4 is entered. The other eleven are labelled and unmarked, so they are not entered, and they are not a null either. A heat map of 200 genes is data and is not entered at all.

```yaml
subject: {kind: rna, label: FAKE_GENE_4}
predicate: differs_between
object: {kind: disease, label: fixture disease A}
direction: decrease
comparison: {type: two_group, comparator: {label: healthy donors}}
rests_on: figure
locator: {section: Results, figure_or_table: "Figure 3C"}
reported_stats: {stars: 2, read_from_figure: true}
```

**Rule 30, membership of a set the paper derived.** "Module 1 held FAKE_GENE_1, FAKE_GENE_2 and FAKE_GENE_3, and was enriched in fixture process A." That FAKE_GENE_1 belongs to module 1 is not a claim. The members go in the set's definition, on the claim that uses the set.

```yaml
subject: {kind: gene_set, label: module 1, defined_as: "co-expression module 1: FAKE_GENE_1, FAKE_GENE_2 and FAKE_GENE_3"}
predicate: enriched_in
object: {kind: pathway_or_process, label: fixture process A}
direction: present
comparison: {type: two_group, comparator: {label: all genes measured}}
```

**Rule 31, a null that only a figure shows.** Figure 3B shows FAKE_GENE_5, FAKE_GENE_6 and FAKE_GENE_7 marked "ns" between patients and donors, and the text says nothing of them. That is one claim that names the three, resting on the figure. Nothing was applied, so the predicate is `not_associated_with`.

```yaml
subject: {kind: gene_set, label: "FAKE_GENE_5, FAKE_GENE_6 and FAKE_GENE_7", defined_as: "the three genes Figure 3B marks ns: FAKE_GENE_5, FAKE_GENE_6 and FAKE_GENE_7"}
predicate: not_associated_with
object: {kind: disease, label: fixture disease A}
direction: "null"
comparison: {type: two_group, comparator: {label: healthy donors}}
significance: not_significant
rests_on: figure
locator: {section: Results, figure_or_table: "Figure 3B"}
```

**Rule 31, a null over a set of items that are not genes, for two measures.** "Patients and donors did not differ in five fixture traits, scored by an examiner and by a questionnaire." The subject is a set whose definition lists the five traits. A set of items that are not genes is a participant of kind `other`, with the list in its `description`. There is one claim for each measure, and each measure is its own experiment, so the two claims differ in `backed_by`.

```yaml
- subject: {kind: other, label: five fixture traits, description: "fixture traits A, B, C, D and E"}
  predicate: not_associated_with
  object: {kind: disease, label: fixture disease A}
  direction: "null"
  comparison: {type: two_group, comparator: {label: healthy donors}}
  significance: not_significant
  backed_by: [FIX.e01]
- subject: {kind: other, label: five fixture traits, description: "fixture traits A, B, C, D and E"}
  predicate: not_associated_with
  object: {kind: disease, label: fixture disease A}
  direction: "null"
  comparison: {type: two_group, comparator: {label: healthy donors}}
  significance: not_significant
  backed_by: [FIX.e02]
```

**Rule 32, two perturbations in one comparison.** "In a knockout screen under fixture drug A, losing FAKE_GENE_1 made cells resist the drug." The knockout differs between the arm and its comparator, so it is the subject. The drug both arms received is a condition.

```yaml
subject: {action: knockout, entity: {kind: gene, label: FAKE_GENE_1}}
predicate: increases
object: {kind: measured_outcome, label: resistance, measures: {kind: chemical, label: fixture drug A}}
direction: increase
conditions: [{role: under, entity: {action: treatment, entity: {kind: chemical, label: fixture drug A}}}]
comparison: {type: two_group, comparator: {label: cells with a non-targeting guide under fixture drug A}}
```

**Rule 33, a line derived by long exposure.** "Fixture line A made resistant by months in fixture drug A had more FAKE_GENE_1 than its parent line." The resistant line is the object group and the parent line the comparator. How the line was derived is recorded on its context.

```yaml
subject: {kind: rna, label: FAKE_GENE_1}
predicate: differs_between
object: {kind: cell_line, label: fixture line A resistant to fixture drug A}
direction: increase
comparison: {type: two_group, comparator: {kind: cell_line, label: fixture line A}}
```

**Rule 34, several readouts of one experiment.** "Fixture drug A lowered the viability of fixture line A across 0.1 to 10 µM (IC50 2 µM)." The authors state the result through viability, so that is the one claim. The IC50 is its statistic and is not entered as a second claim.

```yaml
subject: {action: treatment, entity: {kind: chemical, label: fixture drug A}}
predicate: decreases
object: {kind: measured_outcome, label: viability}
direction: decrease
comparison: {type: dose_response, dose: {min: 0.1, max: 10, unit: uM}}
reported_stats: {ic50_uM: 2}
```

## What version 0.4 cannot hold

These are left out on purpose. A contributor who meets one records it as not entered, with the reason.

- A claim with more than two core participants that conditions cannot express.
- Whole curves, distributions, clusterings and network analyses. They are data or methods. The edges of a network diagram are left out too, apart from those a sentence states.
- Predictions from network pharmacology, docking and simulation with no experiment behind them.
- Mechanistic narratives with no named entity.
- A description of the sample, a residual category, one patient's or one sample's trace or image shown as an example, a list of features with no count and no comparison, and a diagnostic plot of an analysis step. The procedure gives the list in full.
- Overall conclusions that no result claim in the entry backs.
- An observation that a patient or a sample carries a variant, with no experiment on what the variant does. An experiment on a variant's effect is an ordinary claim.

## Converting a 0.3 entry

Change `schema_version` to `"0.4"` in every file of the folder. A folder with mixed schema versions is refused. Stored `0.2` and `0.3` entries remain readable via the in-memory upgrades `a4b.schema_v02.upgrade_v02_to_v03` and `a4b.schema_v02.upgrade_v03_to_v04` (which never rewrite files on disk). `a4b check-paper` refuses a new entry that still states `"0.2"` or `"0.3"`.

## Converting a 0.2 entry

Change `schema_version` to `"0.3"` in every file of the folder. A folder with some files at `"0.2"` and some at `"0.3"` is refused. Biological claims need no other change, and `claim_kind: biological` may be added or left out. `a4b check-paper` refuses an entry that still states `"0.2"`. The in-memory upgrade `a4b.schema_v02.upgrade_v02_to_v03` is for reading a stored `0.2` entry and never rewrites its files.
