# How a Paper Is Written Down: Design After the Trial and the Fit Test

Dec 2, 2026. A proposal for the owner. Nothing in it is built.

Two tests on Dec 2 showed the current record format does not hold what papers say. The owner accepted eight changes in outline. This note turns them into concrete choices, gives the alternatives and a recommendation for each, writes real lost findings in the proposed form, and says how the result will be tested on papers nobody has looked at.

**The main point first.** The proposal is a small core that two readers can agree on, with structured context around it, and not an open-ended graph. Whether that closes the gaps is a hypothesis. On the three papers entered again with no cap on claims, still none of 26 main findings went in without loss. One thing is already clear: this note's first draft of where a disease model is recorded would have failed again on the paper it was designed around (choice 1).

Each fact is marked **[checked]** when the orchestrating session ran or read it on Dec 2, and **[agent]** when it is an agent's report.

## What was checked

**The current format [checked]**

- A claim has a `subject` and an `object`, both free-form objects, one of 22 relationships, a direction, one `context_id`, a free-form `qualifiers` object, a claim type, the asserted strength, the author's certainty, the backing experiments, optional statistics and a located quote.
- No code reads `qualifiers`. Whatever an agent puts there is stored and never used.
- A context has one taxon, one `anatomy` string, an optional cell type and cell line, a model system and an optional `disease_state`.
- An experiment's `variable` is a free-form object.
- The contrast schema, which describes comparisons on data, lists six comparison types: two groups, several levels, continuous, time course, dose response, survival. A claim has no such field.
- The project's own validator supports types, required fields, enumerations and patterns. It has no references between definitions and no conditional rules.

**The one-disease trial [checked]:** 6 of 14 claims linked to the backbone and no "disease affects this tissue" row was produced (`docs/trial_tuberous_sclerosis.md`). The entry has three contexts and two ways of making the knockout: Cre electroporated into one brain region, and a tamoxifen-induced Cre under a neural stem cell promoter. The authors call only the first "a model of TSC hamartomas". The trial write-up said one model ran through all three contexts. That was wrong, and it matters for choice 1.

**The fit test on twelve papers [agent, counts re-derived from the entries]:** of 116 main findings, 0 were entered fully, 81 with loss and 35 not at all; 49% of identifier slots were unresolved (`docs/schema_fit_test_2026-12-02.md`).

**The re-run without a cap [agent, counts re-derived]:** three of those papers were entered again with no limit on claims. The entries grew from 12, 12 and 11 claims to 101, 56 and 82. Loss statements naming readouts that were left out fell from 12 of 30 to 5 of 26. The other reasons did not move, and no finding was entered fully. 174 of the 239 claims share their quote with another claim.

**Agreement between two agents today [checked, rough].** The capped and the uncapped entries for those three papers were made by different agents. Of the 35 claims in the capped entries, 7 have a counterpart in the other entry with the same subject, object, relationship and direction, by exact identifier or label, on an overlapping quote. In 23 more the relationship and direction match and the subject or object is written differently. The cases read so far are the same entity under two free-text labels, or two readouts of one sentence, and the count does not separate them. The two entries were also made under different instructions. So 7 of 35 is a floor on a crude measure, not a rate. What it does show is that a program cannot tell whether two readers agree while most participants are free text.

**The 23 near-matches, sorted by hand [checked, by one reader, from the two entries and not from the papers]:**

| What differed | Pairs |
| --- | --- |
| The same entity under two labels | 15 |
| A different entity chosen for the same finding | 5 |
| One agent merged readouts that the other split | 2 |
| Not the same finding | 1 |

- **In all 15 label pairs the registry has no term for the entity.** They are a herbal ingredient and its formula, two rat peptides, a T-cell subset, a proliferation index, drug sensitivities and two gene sets. Neither agent had an ID to find, so each wrote its own words.
- **The 5 different choices** were the disease against the measured outcome (3), and a phospho-form against the bare protein, once with the phase of the experiment as the subject in place of the drug (2).
- **The pair that is not the same finding** matched on a knockdown against an overexpression of one gene.
- **Four of the 7 exact matches** agreed on the ID or the label and differed in kind: gene against protein in three, and phenotype against process in one.

**Reasons seen in three or more of twelve papers**, by the fixed list the agents chose from: more than two parties or a conditional claim (6 papers), a quantity or statistic that cannot be expressed (5), a null or negative result (4), no relationship type that fits (4), an entity kind with nowhere to go (3).

**Prior art [checked in `docs/prior_art_indra_emmaa.md`]:** INDRA describes a participant as an agent with a name, identifiers, modifications (type, residue, position), mutations, a location, an activity and bound conditions. That is a worked-out model for protein forms.

**A neighbouring project's acceptance rule [checked on its published rules]:** a text claim counts when two of three blind readers give the same type, subject, object and direction with quotes that share 30 characters.

## The shape of the proposal

A claim keeps a **core**: who or what, the relationship, to whom or what, and the direction. Two readers working separately should produce the same core for the same sentence. Everything else is **context around the core**, in named fields: the form of each participant, the conditions under which the claim holds, what it was compared with, and when and at what dose.

Where each of the five recurring reasons goes:

| Reason (papers of 12) | Handled by |
| --- | --- |
| More than two parties, or conditional (6) | Choice 4, conditions; choice 7, a named comparator |
| A quantity or statistic that cannot be expressed (5) | Choice 7, time and dose; whole curves stay out |
| A null or negative result (4) | Choice 8 |
| No relationship type fits (4) | One new relationship in choice 6; method and network-prediction claims stay out |
| An entity kind with nowhere to go (3) | Choice 6 |

## Design choices

### 1. Where "this is a model of disease D" lives

*Lost case:* the Tsc2 paper. All 14 claims perturb Tsc2. The disease is on record for the one system the authors call a disease model.

- **Option A, keep it on the context and tell agents to copy it to every context.** No schema change. It depends on a rule the format does not enforce, and it cannot tell "a model of D" from "a sample from a patient with D".
- **Option B, a model record alone.** `experiments.yaml` gains a list of models: the organism, the perturbation that defines the model, how it is delivered (choice 3), and the disease it stands for with the supporting sentence. A context names its model. This was the first draft's recommendation. On the Tsc2 paper a careful agent writes two models, because there are two deliveries, and the authors' sentence attaches to one. The prediction is 6 of 14 again.
- **Option C, a model record plus the graded gene-only link (recommended).** As B, and a claim whose perturbed gene is itself associated with the disease in the backbone links at a weaker, separately named grade when no model statement covers it. The owner accepted that link on Dec 2. The stronger grade says "the authors present this system as a model of D". The weaker says "this perturbs a gene the backbone ties to D".
- `disease_state` stays on the context and means the state of the sample itself: tissue from a patient, or from an animal that has the disease.

*Prediction for the Tsc2 paper under C, written before any re-entry:* 6 claims at the stronger grade and 8 at the weaker. No "affects" row (see choice 3).

*Cost:* a new record, a migration of existing entries, and two grades of link to explain to a reader.

### 2. Several tissues, cell types and species in one context

*Lost cases:* two brain regions in one field; leaf and root in one plant study; human tumour cells in a mouse host.

- **Option A, one context per tissue.** No schema change. It multiplies contexts and loses the fact that one experiment covered both.
- **Option B, lists (recommended).** `anatomy` and `cell_type` become lists, each item resolved on its own. An absent tissue is an empty list, not an empty string. A context may name a `host_taxon` beside its `taxon`, for grafts.

*Cost:* every reader of a context has to handle a list, and a derived row is made per item.

### 3. How a perturbation was delivered, and what yields an "affects" row

*Lost case:* a knockout electroporated into one brain region would yield "the disease affects that region".

- **Option A, free text,** which is what exists. Nothing can be derived from it.
- **Option B, a structured `delivery` (recommended)** on the model record and on an experiment's variable: a mode from a short list (germline, conditional with the driver named, delivered to a named site, systemic, in culture) and the site or the driver's cell type as a resolved term where there is one.

What the view then derives:

- **"D affects this tissue or cell type"** comes only from a sample in the disease state: tissue from a patient or from an animal that has the disease, or a model that stands for the disease and was made in the germline or systemically. Where the disease is recorded in each case is set out under "Specification after review".
- **"D is modelled in this tissue or cell type"** comes from a perturbation the experimenter placed there. It is a different row and is labelled as such.

For the Tsc2 paper both deliveries are targeted, one by site and one by cell type, so it yields "modelled in" rows and no "affects" row. The trial's second outcome cannot be met by this paper under an honest rule. It has to be judged on a paper with patient tissue.

*Cost:* agents must classify delivery, and some papers will not say.

### 4. Conditions

*Lost cases:* an effect present under a stimulus and absent without it; an effect abolished by a co-treatment; a rescue in a knockout background; one RNA acting through a microRNA on a gene.

The plan already names five qualifier keys: `requires`, `abolished_by`, `only_in`, `dose`, `time_window` [checked]. They were never put in the schema.

- **Option A, an event graph:** a claim with any number of participants, each with a role. It can hold anything, and two readers will rarely build the same graph.
- **Option B, a typed list of conditions on the claim (recommended).** Each condition has a role and an entity. Seven roles: `requires`, `abolished_by`, `rescued_by`, `only_in` (a background, a cell line, a genotype), `under` (a stimulus or exposure), `with` (a co-treatment), `via` (a stated mediator).
- `qualifiers` stays for notes that do not change what the claim means.

*Cost:* seven roles is already a lot to apply alike. The held-out test measures whether two agents choose the same role and entity.

### 5. Several readouts in one result

*Evidence:* without a cap, agents entered each readout as its own claim, and this loss mostly went away. The owner expects many claims per paper.

- **Option A, a claim with a list of objects.** It makes the core ambiguous (does the direction apply to each?) and breaks agreement between readers.
- **Option B, one claim per readout, no limit (recommended).** No new structure. Claims that share a backing experiment and a quote are grouped when the map is compiled, for display and so that a verifier reads the sentence once. The group is derived, not entered.

*Cost:* entries of 50 to 100 claims for a paper with panels, and extraction costs more per paper.

### 6. Kinds of entity, and one new relationship

*Evidence:* the agents listed 100 unresolved terms across twelve papers. By their own labels: 23 phenotypes (many of them measured outcomes such as an imaging ratio or an IC50), 16 assays, 9 pathways or processes, 8 protein forms, 6 each of anatomy, cell lines and chemicals, 3 variants, 3 organisms.

- **Option A, leave participants free-form** and grow the registry. Agreement stays unmeasurable where a term is missing.
- **Option B, a declared kind from a fixed list (recommended).** The check knows which identifier sources each kind may use. Proposed kinds: gene, protein, RNA, chemical, complex, gene set, pathway or process, measured outcome, phenotype, cell type, anatomy, organism, variant, cell line, exposure. A perturbation is an action on one of these.
- **A form is the entity plus a structure, not a new term.** A phospho-protein is the protein with a modification: its type, and the residue and position when the paper gives them. This follows INDRA's agent model.
- **A gene set** is named by its source and identifier where it has one, or by how the paper defines it.
- **A measured outcome** is a label, what it measures, and a unit, with a term where one exists. Many will stay unresolved. That is acceptable if they are typed, because two readers can then be compared kind against kind.
- **One new relationship, `enriched_in`,** for a gene set and a process. It was the commonest missing relationship.
- **Assays are not participants.** The 16 unresolved assays sit on experiments. They are a gap in the registry's coverage, not in the format.
- **Which sources fill the new kinds is not decided here.** Each needs its licence read first.

*Cost:* a longer instruction, a kind chosen wrongly, and typed-but-unresolved entities that still cannot be joined.

### 7. Comparisons beyond two groups

*Lost cases:* a four-arm design entered as one pair; a seven-group design; a growth curve with suppression, plateau and recovery; a survival curve; dose-dependent lowering.

- **Option A, a claim that spans all arms.** It needs a list of groups and a direction per pair.
- **Option B, one claim per comparison the authors make, each naming its comparator (recommended).** A claim gains a `comparison` object: the type, from the six the contrast schema has, the comparator, and optional `time` and `dose`. Survival is a type, with the hazard ratio in the reported statistics. A time course is one claim per phase the authors describe.

*Cost:* a four-arm design becomes several claims, and the reader has to reassemble the design from them.

### 8. Null results

*Lost cases:* a non-significant trend; no activity against a panel of other targets; a negative mechanistic conclusion.

- **Option A, nothing new.** `no_effect_on` and the `null` direction exist. A trend cannot be written without overstating it.
- **Option B, a `significance` field (recommended)** with four values: significant, not significant, not tested, not reported. A trend is a direction with "not significant". A null over a named panel is one claim per member.

*Cost:* agents must find the test behind each sentence, and many papers mark significance only with stars in a figure.

### 9. Two fields other tickets need on the same record

- **What a claim rests on:** the authors' text, a figure the agent read, or both. Nine of twelve agents said key evidence was only in figures.
- **Verification status,** set by the system and never by the contributor.

Adding both now avoids a second migration. The alternative is to add each with its own ticket and migrate twice.

### 10. Kind of paper

One sampled paper was a review and one a method paper, both indexed as research articles.

- **Option A, exclude them** when the catalogue is built. The index's label cannot be trusted for that.
- **Option B, a kind on `paper.yaml` (recommended):** research, review, meta-analysis, method or resource, case report. A review yields citation records and no claims. A method paper's biological by-products are ordinary claims.

*Cost:* a method record and a citation record have to be designed later.

### 11. A stricter paper check

- **Option A, as now.** It passed a review with zero claims and entries that were 70% unresolved.
- **Option B (recommended):** a research entry with no claims fails, and the check reports the share of unresolved identifier slots and flags an entry above a threshold the owner sets.

*Cost:* a threshold that is wrong for fields the registry does not cover, such as plants.

### 12. The validator, the version and the migration

- **Per-kind rules need conditional validation.** Either extend the project's validator, which is small and has no dependencies, or adopt the standard `jsonschema` library. It is MIT-licensed and installed on the cluster [checked]. It brings four dependencies, one of them compiled, and the sandbox image installs a fixed list. **Recommended:** adopt it for the checker, which runs trusted, and keep the existing strictness tests as the guard.
- **A new version folder,** `schema/v0.2/`, with a migration script, as the plan's governance section requires. Entries state their version.
- **Code that reads the changed fields:** the checker, the compiler's claims table, the decoy packs, the quote grounder and the disease view.

### 13. Who assigns identifiers, and when two claims are the same

*Evidence:* the hand sort of the 23 near-matches above. Fifteen were one entity under two labels, and every one was a term the registry lacks. A better search would have fixed none of them. Half of all identifier slots in the fit test were unresolved.

- **Option A, as now.** The agent searches the registry, and writes `UNRESOLVED:` with its own words when it finds nothing. Two agents then write two labels, and a program cannot tell they mean one thing.
- **Option B (recommended), in three parts.**
  - **The agent gives the label and the kind, and a lookup gives the identifier.** The entry stores the identifier and the label as the paper wrote it. The check runs the same lookup and refuses or flags an unresolved term that the lookup resolves, as set out under "Specification after review". The lookup is the registry's own to begin with. A free-text grounding tool is a later step and is not decided here. The candidate, Gilda, returns gene identifiers in a different scheme from the registry's, covers human by default, and draws on term sources whose licences have not been read for this use.
  - **A missing term is registered once.** It goes into a shared list of pending terms with one label, its kind and the paper that first needed it. The lookup returns pending terms like any other, so the next agent reuses the label. A table of aliases maps other spellings to it. When a pending term is later given a real identifier, every record that used it resolves, and no record is edited.
  - **Two keys, computed from the entry and never typed in.** A core key for agreement and replication, and a full key for duplicates. Two definitions of them failed review. They are no longer part of this note (see "Specification after review").

*What this does not fix:* the 5 pairs where the agents chose different entities for one finding. Those need rules in the instructions, such as "the object is what was measured", and the form structure of choice 6. The 2 merged-readout pairs fall under choice 5.

*Cost:* the pending list is written by everyone, so two contributors can register one term at the same moment and a later step has to merge them. A wrong pending term spreads to every paper that reuses it until someone corrects it. And a shared list would let one reader see another's wording, which the held-out test must not allow (see below).

## Specification after review

An independent reviewer read this note twice on Dec 2, 2026, at commits `3581d03` and `87f5180`, and both times found it not safe to build the claims file from.

- **First review.** The two keys of choice 13 could not be computed as written and merged different findings. Two cases were reproduced from the entries [checked]: total RSK and RSK phosphorylated at S380 got one key, and so did the IC50s of two different drugs. Many fields had a name and no shape.
- **Second review.** The repaired keys still merged one real pair, and two of the repairs broke something else. Identifying an unresolved term by its label alone joined a drug and a disease that share an abbreviation. Accepting only a primary name as a match left one entity with two legal identities. Five worked cases contradicted the table of fields. The model, context, delivery and paper fields were found close to right.

This section defines the fields, gives one way to write each thing that could be written two ways, and takes the keys out of the note. Where it conflicts with a choice above, this section holds. Each item that changed something the owner had ruled on went back to him, and his answers are recorded under "The owner's rulings".

### The two keys leave this note

- **One exact key was doing three jobs:** finding duplicates inside an entry, scoring two readers against each other, and counting replication across papers. Each repair for one job broke another, twice.
- **Neither the schema nor the held-out test needs it.** The schema needs fields. The test compares two readers field by field (see "How this will be tested").
- **The key gets its own ticket,** with its own test on real pairs, when the compiler needs it.
- **Until then nothing is merged.** The check lists claims in one entry that share a predicate, a direction and both participants, as possible duplicates for a person to look at. A wrong match then costs nothing.
- **The first two parts of decision 18 stay:** a lookup gives the identifier, and a missing term is registered once.
- **The owner accepted this on Dec 2, 2026.** The third part of decision 18 is deferred to its own ticket.

### Identifiers

- **A participant** has a `kind`, a `label` as the paper wrote it, and an `id` when one resolved. A missing `id` means unresolved. The `UNRESOLVED:` prefix is gone.
- **A pending term is recorded by its kind and its folded label,** so a drug and a disease written with the same abbreviation are two terms. Folding is Unicode NFKC, case-folding, and runs of spaces to one space.
- **When the check refuses an unresolved term.** It is refused when its folded label equals the primary name of a registry term, within the sources its kind may use and, for a gene, within its species.
- **When the check flags one.** When the label equals a synonym of exactly one such term, the check names the candidate and flags the participant. The agent takes the identifier or keeps the label, and the flag stays visible either way. "AKT" is a synonym of AKT1 [checked], and a readout from an antibody against every AKT isoform should keep its label.
- **When two readers are compared,** a label and an identifier count as the same if the label is a name or a synonym of that identifier. A reader who took the candidate and a reader who kept the label then agree.
- **The species of a gene** is its context's `taxon`. A gene, RNA or protein participant carries its own `taxon` when its context has a `host_taxon`, because then two species are present.

### One way to write each choice

The reviewer found five things an agent could write in two legal ways, each giving a different record of one finding. Each now has one way.

1. **A readout.** When what was measured is the amount of one gene product, the object is that gene, RNA or protein, with its form. A `measured_outcome` is for everything else: a sensitivity, a volume, a score, a pharmacokinetic parameter. When the outcome is a property of a named entity, such as the IC50 of a drug or the half-life of a compound, the label is the property alone and `measures` is required.
2. **Something the experimenter applied** is a perturbation and never a bare participant: a drug, a decoction, low oxygen, a stimulus. A bare participant is the subject only where nothing was applied: a level that goes with an outcome, a marker, a binding partner.
3. **A change to a gene.** One the experimenter made is a perturbation with the action `mutation` and a `detail`. One an organism or a patient carries is a participant of kind `variant`.
4. **The action** is one of `knockout`, `knockdown`, `overexpression`, `mutation`, `treatment`, `other`. Applying any chemical or agent is a `treatment`, whatever it does to its target. An inhibitor of an RNA is a `knockdown`. A mimic is an `overexpression`.
5. **A series of doses or times.** When the authors state a trend across them, it is one claim of type `dose_response` or `time_course` with the range. Otherwise it is one claim for each dose or time the authors report on its own.

### Fields and fixed lists

The files keep the field name `predicate`. "Relationship" is the word this note uses for it. `direction` has the five values of version 0.1 and a sixth, `not_stated`, for a significant result whose direction the paper does not state. It is written only with `associated_with` or `differs_between`.

| Kind | Identifier source today | Extra fields |
| --- | --- | --- |
| `gene`, `rna`, `protein` | registry gene identifiers; the kind says which was read | `form`, `taxon` (see above) |
| `chemical` | ChEBI | |
| `disease` | MONDO | |
| `anatomy` | UBERON | |
| `cell_type` | CL | |
| `phenotype` | MP | |
| `organism` | NCBI Taxonomy | |
| `complex`, `variant`, `cell_line`, `exposure`, `pathway_or_process`, `cellular_component` | none yet | |
| `gene_set` | none yet | `source` and `id`, or `defined_as`; a short `label` in every case |
| `measured_outcome` | none yet | `measures` (a participant; required when the outcome is a property of a named entity), `unit` (optional) |
| `other` | none | `description` (required) |

- **`disease` is added to the list.** Three of the twelve papers had a disease as a participant of a claim, one of them typed as a disease state [checked]. That meets the rule the owner accepted for adding a kind, and models and contexts need it in any case.
- **`cellular_component` is added to the list.** The relationship `localizes_to` exists and its object, such as the nucleus, fitted none of the kinds. Two of twelve papers needed one [checked], which is under the three-paper rule, and the owner accepted adding it on Dec 2, 2026 because an existing relationship could not be written without it. Its identifier source is not chosen, so every compartment is a pending term for now.
- **`form`** is `{modifications: [{type, residue, position}], isoform}`. Modification types: phosphorylation, ubiquitination, sumoylation, hydroxylation, acetylation, glycosylation, methylation, cleavage, other. Residue and position are optional. `isoform` is an optional label. A total readout has no form.
- **A perturbation** is `{action, entity, detail, dose, time}`. The entity is a participant. `detail` is optional free text, such as which sites were mutated. `dose` and `time` are optional.
- **A condition** is `{role, entity, dose, time}`. The entity is a participant or a perturbation. `dose` and `time` are optional. Conditions are a set, and their order carries no meaning. `only_in` also covers a population or a sampling site.
- **`dose` and `time`,** wherever they appear, are each `{value, unit}`, `{min, max, unit}` or `{label}`.
- **A result claim** is one whose type is `quantitative_result` or `qualitative_result`. The types `interpretation`, `hypothesis` and `method` stay.
- **`comparison`** has a `type`: `two_group`, `multi_level`, `continuous`, `time_course`, `dose_response` or `survival`, as in the contrast schema.
  - It is required on a result claim whose predicate states an effect or an association: `increases`, `decreases`, `required_for`, `sufficient_for`, `no_effect_on`, `positively_associated_with`, `negatively_associated_with`, `differs_between`, `not_associated_with`, `associated_with`, `predicts`, `mediates`, `moderates`, `enriched_in`.
  - It is optional on a descriptive predicate, where nothing is compared: `binds`, `modifies`, `localizes_to`, `marker_of`, `expressed_in`, `component_of`, `under_selection_in`, `conserved_across`, `gained_in`, `lost_in`, `precedes`, `occurs_in`.
  - `two_group`: one named group against one named comparator. One arm of a design with many arms, and one phase against another, are each `two_group`.
  - `multi_level`: a trend the authors state across three or more ordered groups.
  - `time_course` and `dose_response`: a trend the authors state across three or more times or doses.
  - `continuous`: an association with a measured quantity.
  - `survival`: a difference in time to an event.
  - `comparator` is a participant, a perturbation, or `{label}` for a group such as untreated cells.
- **`significance`** is required on a result claim: `significant`, `not_significant`, `nominal`, `asserted_without_test`, `not_tested`, `not_reported`. Writing rule 22 of the procedure defines each.
  - A direction the authors state that did not reach significance is written with its direction and `not_significant`.
  - A result the authors report as no difference, with no direction, is `no_effect_on` when something was applied, and `not_associated_with` when nothing was, such as a difference between groups reported as absent.
- **`enriched_in`** takes a gene set as subject and a pathway or process, a cellular component or a gene set as object. Its direction is `present` for an over-representation test against a background set, and for nothing else. For a ranked test between two groups, the gene set's definition names the group of interest first, and the direction is `increase` for enrichment toward the group of interest and `decrease` for enrichment toward the comparator. Its asserted strength is `associational`.
- **`rests_on`** is required on every claim: `text`, `figure` or `both`.
- **`verification_status`** has the values the plan names: `unverified`, `machine_verified`, `reader_verified`, `disputed`. The schema refuses contributor-supplied `verification_status` (including `unverified`), and `a4b.schema_v02` validation refuses `qualifiers.verification_status` (compared without regard to case, spaces, or hyphens). The system sets every claim's status outside contributor-editable files: reviews on papers with no planted-check candidate never count toward `reader_verified`, and the paper gate automatically refuses edits that delete, rename, or split a `disputed` claim ID (disputes stay until re-reviewed).
- **`supported_by_claims`** is the list an interpretation claim must carry: the IDs of result claims in the same entry. It is not allowed on other claim types.
- **A model** has a `model_id`, a `taxon`, a list of `perturbations` (which may be empty, for a graft of patient cells), a `delivery`, and `models_disease`: a list, which may be empty, of `{disease, quote}` (or `{disease, sentence_sha256, short_anchor}` on non-reuse entries; see `docs/SCHEMA_V0_3.md`) with the disease a participant of kind `disease`. A context's `model_id` is optional. A patient sample has none.
- **`delivery`** has a `mode`: `germline`, `conditional`, `site_delivered`, `systemic`, `in_culture`, `not_stated`. It may also have a `site` (a list of anatomy participants) and a `driver` (`{label, cell_type}`, with `cell_type` a list). It sits on the model. An experiment's `variable` is a perturbation, and carries a `delivery` only when no model covers it.
- **A context** has a `taxon`, `anatomy` and `cell_type` as lists of participants, an optional `cell_line` (one participant), and an optional `host_taxon`.
- **A paper's `kind`** is `research`, `review`, `meta_analysis`, `method_or_resource` or `case_report`. A research entry needs at least one claim. A review entry must have none.
- **The share of unresolved terms** is reported by the check. Pending terms and participants of kind `other` count as unresolved. No threshold is set until the owner sets one.
- **Migration** never turns a free-text qualifier into a condition and never reads a form out of a label. It marks both as not carried over.

### Where the disease is recorded, once

Choice 3 said an "affects" row needs `disease_state` on the context even for a germline model, which would have the agent record the disease twice. It is recorded once:

- on the **model**, for an engineered model, as `models_disease`;
- on the **context**, as `disease_state`, for a sample from a patient or from an animal that has the disease without being engineered to.

An "affects" row comes from a context whose `disease_state` is the disease, or whose model stands for the disease and was made in the germline or systemically.

### Which backbone evidence earns the weaker link

The weaker grade was "the perturbed gene is associated with the disease in the backbone". In the trial's view that is 422 genes, and one of them is there through a mouse phenotype score alone. As written, a knockout of any of them in any paper would link to the disease. The weaker link needs the gene to have at least one curated genetic source for that disease in the layer being viewed, and not only a score from animal phenotypes or from text mining. The owner accepted this on Dec 2, 2026. Which sources count as curated genetic sources is to be listed when the link is built.

### Three findings the reviewer could not write

- **A phospho-protein moving to the nucleus under low oxygen, and another form not moving.** Written as `localizes_to` with the protein and its form as subject, the compartment as object, a `treatment` with low oxygen as an `under` condition, and direction `present`. The form that did not move is the same claim with direction `null`. The compartment is a participant of kind `cellular_component`.
- **A variant found in one patient, with no effect claimed.** This stays out, by the owner's ruling of Dec 2, 2026. The imported databases already carry such observations in bulk: for tuberous sclerosis the backbone source for clinical variants holds 13,888 evidence records for TSC2 and 5,876 for TSC1 [checked]. An experiment on what a variant does is an ordinary claim, written by rule 3 above.
- **A survival difference between patient groups defined by two RNAs.** Subject: the gene whose level defines the groups, or a gene set with `defined_as` when two define them. Predicate: `negatively_associated_with`. Object: a measured outcome, overall survival. Comparison type: `survival`.

### Corrections to earlier sections

- The worked cases use `predicate`, show identifiers that were resolved, and follow the rules above. Cases B, E, G, I and J were changed after the second review.
- Decisions and choices are numbered differently. Decisions 1 to 8 are choices 1 to 8. Decision 9 is in choice 6. Decision 10 has no choice section and is under "The owner's rulings". Decision 11 is choice 9, 12 is choice 10, 13 is choice 11, 14 and 15 are choice 12, 16 is "What stays out", 17 is "How this will be tested", and 18 is choice 13.

## Lost findings written in the proposed form

Each is a real finding from the tests. An identifier is shown where the Dec 2 entries resolved one. `…` stands for the fields left out here: direction (shown only in H), comparison and significance where they are not the point, quote, experiments, strength and certainty.

**A. Two models, one disease statement (choices 1 and 3).**

```yaml
models:
  - model_id: m_electroporation
    taxon: NCBITaxon:10090
    perturbations: [{action: knockout, entity: {kind: gene, id: ENSMUSG00000002496, label: Tsc2}}]
    delivery: {mode: site_delivered, site: [{kind: anatomy, id: UBERON:0004922, label: postnatal subventricular zone}]}
    models_disease: [{disease: {kind: disease, id: MONDO:0001734, label: tuberous sclerosis}, quote: "…a model of TSC hamartomas…"}]  # or {sentence_sha256, short_anchor} on non-reuse entries
  - model_id: m_nestin_cre
    taxon: NCBITaxon:10090
    perturbations: [{action: knockout, entity: {kind: gene, id: ENSMUSG00000002496, label: Tsc2}}]
    delivery: {mode: conditional, driver: {label: "Nestin-CreERT2, tamoxifen", cell_type: [{kind: cell_type, id: CL:0000047, label: neural stem cell}]}}
    models_disease: []
```

**B. Two regions in one context (choice 2).**

```yaml
- context_id: ctx_vsvz_striatum
  taxon: NCBITaxon:10090
  model_id: m_electroporation
  anatomy: [{kind: anatomy, id: UBERON:0004922, label: ventricular-subventricular zone}, {kind: anatomy, id: UBERON:0002435, label: striatum}]
  cell_type: []
```

**C. A rescue in a knockout background (choice 4).** The stemness phenotype of the knockout is restored by over-expressing a second gene.

```yaml
- subject: {action: knockout, entity: {kind: rna, id: ENSG00000278768, label: BACE1-AS}}
  predicate: decreases
  object: {kind: measured_outcome, label: tumour sphere formation}
  conditions:
    - {role: rescued_by, entity: {action: overexpression, entity: {kind: gene, id: ENSG00000143367, label: TUFT1}}}
```

**D. One RNA acting through a microRNA (choice 4).**

```yaml
- subject: {action: knockout, entity: {kind: rna, id: ENSG00000278768, label: BACE1-AS}}
  predicate: decreases
  object: {kind: gene, id: ENSG00000143367, label: TUFT1}
  conditions:
    - {role: via, entity: {kind: rna, label: miR-214-3p}}
```

**E. A stimulus and a co-treatment (choice 4).** The drug lowers a transmitter under stimulation, and not when a transporter blocker is present.

```yaml
- subject: {action: treatment, entity: {kind: chemical, label: soticlestat}}
  predicate: decreases
  object: {kind: measured_outcome, label: extracellular glutamate}
  conditions:
    - {role: under, entity: {action: treatment, entity: {kind: chemical, label: potassium chloride}, dose: {value: 100, unit: mM}}}
    - {role: abolished_by, entity: {action: treatment, entity: {kind: chemical, label: TBOA}, dose: {value: 10, unit: µM}}}
```

**F. Pre-treatment with one drug changes sensitivity to another (choices 4, 6 and 7).** This one does not fit cleanly. The outcome is itself about a second drug, and the first drug is present in every arm.

```yaml
- subject: {action: treatment, entity: {kind: chemical, id: CHEBI:44616, label: 4-hydroxytamoxifen}}
  predicate: decreases
  object: {kind: measured_outcome, label: IC50, measures: {kind: chemical, label: napabucasin}}
  comparison: {type: two_group, comparator: {label: cells never given tamoxifen}, time: {label: growth-impeded phase}}
  significance: significant
```

**G. One arm of a four-arm design (choice 7).**

```yaml
- subject: {action: treatment, entity: {kind: other, label: Gansui Banxia decoction, description: a herbal decoction of several plants}}
  predicate: increases
  object: {kind: measured_outcome, label: urine volume}
  comparison: {type: two_group, comparator: {label: the same decoction without kansui}}
```

**H. A non-significant trend (choice 8).**

```yaml
- subject: {action: treatment, entity: {kind: chemical, label: soticlestat}}
  predicate: increases
  direction: increase
  object: {kind: measured_outcome, label: Y-maze alternation}
  significance: not_significant
```

**I. A phospho-form under an exposure (choice 6).**

```yaml
- subject: {action: treatment, entity: {kind: exposure, label: hypoxia}}
  predicate: increases
  object:
    kind: protein
    label: AKT
    form: {modifications: [{type: phosphorylation, residue: S, position: 473}]}
```

**J. A gene set enriched for a process (choice 6).**

```yaml
- subject: {kind: gene_set, label: genes differing between the species, defined_as: genes differing between the two species in both environments}
  predicate: enriched_in
  object: {kind: pathway_or_process, label: photosynthetic electron transport}
```

What writing these out showed:

- Most participants above are still labels with no identifier. The form is cleaner and the resolution problem is untouched.
- In I the label AKT stays unresolved on purpose. The antibody reads every AKT isoform, and the registry lists "AKT" only as a synonym of AKT1.
- F needs three choices at once and is still awkward. The first draft also listed the subject's own drug as a `with` condition, which said nothing, and it is removed. Findings of that shape may belong in the stays-out list.
- A herbal decoction fits no kind and is entered as `other`. Mixtures will be the first candidate for a new kind.
- C and D both lean on the reader knowing which claim is the "main" one. Two agents may put the rescue as a condition, or as its own claim.

## What stays out

A format that can hold everything will be filled in differently by every agent. These are left out on purpose. An agent meeting one records it as not entered, with the reason, and it stays in the denominator of fit. This list is fixed before the held-out run.

- A claim with more than two core participants that conditions cannot express.
- Whole curves, distributions, clusterings and network analyses. They are data or methods.
- Predictions from network pharmacology, docking and simulation with no experiment behind them.
- Mechanistic narratives with no named entity.
- Claims about a method's performance, until a method record exists.
- An observation that a patient or a sample carries a variant, with no experiment on what the variant does.
- Overall conclusions that no result claim in the entry backs, such as "therapeutic potential". A conclusion that names a concept and lists the result claims under it goes in as an interpretation claim (see "The owner's rulings").

## How this will be tested

The first twelve papers are the worked cases above, so a format built from them will fit them. They are not the test.

- **A held-out sample.** Twelve more papers were drawn on Dec 2 with the same script and a new seed. The list has not been opened.
- **Two arms on the same papers.** Each held-out paper is entered under the current format and under the new one, with no cap, by fresh agents that see neither the other arm nor each other. The figures from the first twelve (0 of 97 entered fully, 49% unresolved) came from other papers under a cap, so they are not the baseline. The paired arm is.
- **Double entry.** The papers at positions 1, 7, 10 and 12 of the unopened list, picked by seed, are entered twice in each arm.
- **The lookup is the same in both arms, and no agent sees another's pending terms.** Both arms use the registry's own lookup and no grounding tool, so the arms differ in the format and its instructions only. Each agent starts with an empty pending list of its own. The run therefore measures the format, and not the shared list.

**Pass marks, after a dry run.** The owner accepted these on Dec 2, 2026 in place of the marks he first accepted as decision 17. Two earlier versions failed review. This one was first run on the entries that already exist: the twelve capped entries, and the three papers that were also entered with no cap [agent, Dec 2, 2026; scripts and outputs are kept with the fit test, outside the repository]. The held-out list is still unopened.

What the dry run showed:

- **Pairing claims on shared quote text works.** 32 of the 35 capped claims found a partner in the uncapped entry of the same paper, and none lost its partner to a rival.
- **Most fields cannot tell two formats apart.** On the 32 pairs, the predicate agreed in 30, the direction in 31, and the species and tissue of the context in all 32. The entity is where readers differ: the subject agreed in 19 and the object in 13. All four of subject, predicate, object and direction agreed in 7.
- **Those two entries were made under different instructions,** a cap of 12 against no cap, on three papers. The numbers show the instrument runs. They are not a rate of agreement between readers.
- **A rule on reasons fails any format.** "No reason named in three or more papers" was tried three ways on the twelve capped entries, and the current format failed all three, including with the kinds left out on purpose removed. A rule that every format fails measures nothing.
- **"Entered fully" never occurred.** None of the 116 capped findings and none of the 26 uncapped ones was marked entered fully.
- **The unresolved share reflects the registry more than the format.** It was 49% on the capped entries and ran from 7% to 100% between papers.

So three things are pass marks, and the rest are reported.

Pass marks:

- **Fit.** One list of main findings per paper is written by a separate agent before either arm runs, and it marks the overall conclusions. Both arms and both entries of a paper use it. Each entering agent marks every finding as entered fully, entered with loss, or not entered. Fit is the share entered fully on research articles. A finding on the stays-out list counts as not entered, and an overall conclusion is in neither the numerator nor the denominator. The new format must beat the current one on the same papers, and at least half of the findings must be entered fully. "Entered fully" is the entering agent's own judgment, which is the weakness of this mark.
- **Correctness.** The owner spot-checks 20 claims from the new-format entries, half of them drawn from claims that carry a condition or a comparator. More than 3 wrong is a failure.
- **The one-disease trial** is re-run on the Tsc2 paper, with no cap, by an agent that is not told how linking works and is not shown worked cases A and B. It passes if the agent writes two models with their two deliveries, records the disease on the electroporation model only, and gives the two brain regions as a list. It fails if the disease is on both models or on neither, or if a delivery is `not_stated`. The "affects" outcome is judged on a held-out paper with patient tissue, if the sample has one.

Reported, with no pass mark:

- **Agreement between two readers, field by field.** Claims are paired on shared quote text. Where one sentence gives several claims, the pairing is the one with the most agreeing fields. Each field is then scored on its own: each participant, its kind, its form, the predicate, the direction and the conditions. A label and an identifier are equal when the label is a name or a synonym of the identifier. The two formats cannot be scored with one instrument on every field, because the current one has no kind, no form and no conditions, so each arm's table is given beside the other and no line is drawn between them.
- **The reasons** given for every finding not entered fully, by paper.
- **The share of unresolved terms** in each arm, with pending terms and kind `other` counted as unresolved.
- **Possible duplicates** listed by the check in each entry.

More structure makes fit easier to pass and agreement harder. Both are reported together.

## Decisions for the owner

**How to carry out the eight changes already accepted**

| # | Change | Recommended |
| --- | --- | --- |
| 1 | Where a disease model is recorded | A model record, with the graded gene-only link for the rest |
| 2 | Several tissues and cell types | Lists, with an optional host species |
| 3 | Delivery of a perturbation | A structured field; "affects" only from diseased samples, "modelled in" from targeted perturbations |
| 4 | Conditions | A typed list of seven roles; no event graph |
| 5 | Several readouts | One claim per readout, no cap, grouped when compiled |
| 6 | Kinds of entity | A fixed list of kinds; a form is the entity plus a structure |
| 7 | Comparisons | One claim per comparison, each with a named comparator, time and dose |
| 8 | Null results | A significance field with four values |

**New decisions**

| # | Decision | Recommended |
| --- | --- | --- |
| 9 | A new relationship, `enriched_in` | Add it |
| 10 | Species beyond human and mouse | The owner's call; rat is the first candidate |
| 11 | What a claim rests on, and verification status | Add both fields now |
| 12 | Kind of paper | Add the field; reviews yield citations only |
| 13 | A stricter paper check | Fail an empty research entry; report the unresolved share |
| 14 | The validator | Adopt the standard library for the checker |
| 15 | Version and migration | `schema/v0.2/` with a migration script |
| 16 | What stays out | The list above |
| 17 | The test and its thresholds | As stated above |
| 18 | Who assigns identifiers, and when two claims are the same | A lookup gives the identifier; a missing term is registered once; two computed keys |

## The owner's rulings

On Dec 2, 2026 the owner ruled on the table above.

- **Decisions 1 to 9 and 11 to 18: the recommended option.** His message read "1: recommended; 2: recommended; … 18: recommended", with 10 marked "discuss first".
- **Decision 10, species: ruled later the same day.** He asked: "is there a way we can allow for many species? instead of just adding like 1 at a time?" Asked whether to accept any organism by taxonomy identifier, with gene tables built from a species list, he answered "Yes, do that". The species proposal below is therefore accepted. The other two proposals were ruled after that (see below).
- **Decision 16 carries a remark, and how to act on it was ruled later the same day.** He agreed with the list and added: "conclusions that rest on the data may be useful and worth including as concepts. like [a broad hallmark of ageing], if they had evidence for it. something broad like that i think might be worth including somehow if it was their conclusion and was backed up." A proposal follows.
- **On the kinds of entity** he commented: "i imagine we will need to have many more as the paper universe expands." A proposal follows, which he accepted later the same day.
- **The text of choice 13 was changed twice after he ruled on it, and both versions of its two keys failed review.** The keys are now out of this note, which is for him to confirm (see "Waiting for him after the review").

### Waiting for him after the review

The review of this note came back after he ruled. On Dec 2, 2026 he answered a checklist of five items, lettered G to K. His message read: "G (When two claims count as the same (decision 18, changed again)): recommended; H (A kind for a cellular compartment, such as the nucleus): recommended; I (A variant found in one patient, with no effect claimed): discuss first; J (Which database evidence earns the weaker link to a disease): recommended; K (Pass marks for the held-out test (decision 17, rewritten)): recommended."

- **H and J are accepted** and are written into "Specification after review".
- **G and K are not applied.** Both had been withdrawn before his answer arrived, because the second review found the key definition in G and the pass marks in K still wrong. What he accepted under those letters no longer exists.
- **I is open.** He wants to discuss it.

Later the same day he answered the three items still open. His message read: "L (The rule for when two claims are the same): recommended; I (A variant found in one patient): recommended; K (Pass marks for the held-out test (replaces decision 17)): recommended."

- **L:** the two keys leave this note for their own ticket, and until then possible duplicates are listed and nothing is merged.
- **I:** a variant found in one patient, with no experiment on its effect, stays out. An experiment on what a variant does is an ordinary claim.
- **K:** three pass marks (fit, his spot-check, the Tsc2 re-run), with agreement, reasons and unresolved terms reported and not marked.

Nothing in this note now waits for him.

### Proposals that follow from his remarks

All three are accepted. On the conclusions proposal and the kinds proposal his message read: "A (Conclusions backed by data): recommended; B (How the list of entity kinds grows): recommended".

**Species (decision 10, accepted): separate "any organism has an identifier" from "which species have a gene table".**

- *An organism.* Any NCBI Taxonomy identifier is accepted as a taxon, so a plant, a rat or a bacterium resolves at once. The taxonomy's licence has to be read before it is imported.
- *Genes.* The registry's build script names human and mouse in its code [checked]. It would take a list of species instead, each built from the same kind of source files as the two it has. A first list would hold the common model organisms. A species outside the list is added by one entry and a rebuild, not by new code. Which catalogues cover which species, and their sizes, have not been checked.
- *A species with no gene table.* Its taxon resolves and its genes are pending terms (choice 13).
- *Cost:* a larger registry and a slower index build, the same gene symbol in many species (the lookup already takes a taxon), and no sex markers for most species, which the check reports as not run. A link to a human disease exists only where a gene has a human ortholog, so for plants and microbes the claims are held and not joined to the disease map.

**Conclusions backed by data (decision 16, accepted): an interpretation claim that names the results under it.**

- The format already has a claim type `interpretation` [checked]. No code reads it.
- An overall conclusion is entered as a claim of that type when two things hold: it names an entity or a concept, and it lists the result claims in the same entry that back it. The list is a new field, separate from "what a claim rests on" in choice 9.
- A conclusion with no result claims under it stays out, as before. So the last line of "What stays out" becomes: overall conclusions that no result claim in the entry backs.
- The broad idea itself, such as cellular senescence, is a participant of kind "pathway or process" or "phenotype". Where the registry has no term it is a pending term, registered once.
- *Cost:* agents will differ on which results back a conclusion, and a conclusion can be backed weakly and still pass. The held-out test counts these claims separately from result claims, so they cannot lift the fit score.

**Kinds of entity (accepted): how the list grows.**

- A participant that fits no kind is entered with kind `other` and a short description. The check counts these and lists them.
- A kind is added to the list when three or more papers have needed it, the same rule this note used for reasons of loss. Adding a kind is a minor schema version, and old entries stay valid.

## Not in this note

The method record, the citation record for reviews, the sources that fill each new kind of entity, a kind for mixtures, and the wording of the agent instructions. Each follows the owner's ruling here.
