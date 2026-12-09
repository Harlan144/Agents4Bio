# Preview site

`a4b build-site` writes a static preview of the disease view to a local folder. Nothing is published by this command.
The page is a working prototype of the disease page in `docs/WEBSITE_PLAN.md` (branch `website-design-plan`): the
stratified column map, palette Option A with a dark scheme from Option C, and the data separated from the page. Its
styling is a first pass and will change when the front end is built.

## Build locally

```
a4b build-site [MONDO:0001734 ...] \
  --papers-root <folder of paper entries> \
  --views-dir <folder written by compile-edges> \
  --out-dir <new folder> \
  [--include-share-alike] [--catalogue papers.csv]
```

Disease IDs are optional in `build-site` and `export-site-data` (and `--diseases` in `web/build.py`). Left out, they
default to the list in `imports/open_targets_open_core/diseases.txt`; `a4b diseases [--curie]` prints the validated list.

Open `<out-dir>/index.html` in a browser. The output holds `index.html`, one page per disease, `robots.txt` (disallows
everything) and, with `--catalogue`, `papers.html`. Existing files with the same names are overwritten. Each page is one
file with inline CSS, inline JavaScript and inline data, and loads nothing from the network. Every page carries the
"Preview · unverified" mark and `<meta name="robots" content="noindex, nofollow">`.

## The export (the main output) and the reference page

`a4b export-site-data` is the only step that reads compiled views and paper entries. It runs the demo guard, checks the
layer of every row of every part and the licence-table entry of every source, and writes one JSON file per disease and
`index.json` into `--out-dir`:

```
a4b export-site-data [MONDO:0001734 ...] --papers-root <folder> --views-dir <folder> --out-dir <new folder> \
  [--include-share-alike]
```

The data are structured, not pre-formatted: lists and numbers, with each raw code beside a plain-language label. Every
row carries `layer` (`open_core`, or `share_alike` in a share-alike build) and `layer_label`, so a renderer can check it
again. Genes carry their sources as `{source, source_name, layer, licence, score}` and their linked claims with link
grade and status; claims carry the sentence, claim type, asserted strength, author certainty, qualifiers and locator,
and either `quote` (only when the paper's licence is CC BY or CC0) or `quote_withheld` saying why; regulation rows
carry their qualifiers; tissues and cell types keep "affected", "modelled in" and "studied, no effect found" apart
(the disease view does not yet record "modelled in", so that list is empty and says so); drugs carry each target and
each disease link with its source, layer and trial stages; the map carries the nodes and edges of the column diagram
with their coordinates. The format is described by `src/a4b/site_export.schema.json` (`schema_version` 0.1), which
allows only the open and share-alike layers. Effect sizes are optional and absent until they are recomputed from
deposited data; no number is filled in.

Beside the disease files, the export writes `claims_map.json` (`site.claims_map`, described by `$defs/claimsMap` in
the same schema file) and names it in `index.json`. It holds every biological claim (format 0.4, and any 0.2/0.3 entry upgraded in memory), independent of any disease page,
built from the rows that `a4b compile` writes to the table `claims_normalised`. A node is a thing a claim names, of
the kind the entry wrote (two kinds never share a node), with the number of claims and papers that name it. An ID the
registry resolves joins papers (`has_registry_id`), and so does a gene set's source and ID. A kind that takes an ID,
written without one or with one the registry does not hold, and the kind `other`, are scoped to their paper. A kind
with no identifier source yet (a measured outcome, a pathway or process, a cellular component) joins papers by its
label, compared without case. A link holds the claims that state one relation between the same two nodes, so a link
with an end scoped to a paper is scoped to that paper. It lists every paper that holds a claim on it, the direction
and significance of each claim as normalised, and whether the directions agree. A link is `edge` when two of its
claims, from different papers, are independent and agree in direction, and `claim` otherwise. Two claims count as
independent when the experiments behind both name their datasets by ID and share none; when the data behind one are
not all named, when no dataset ID named behind either is shared or appears anywhere in the other paper's entry; and
when neither names a dataset ID (different paper IDs). Each link says which rule made it an edge. Version 0.1 claims
are left out and listed with the reason.

The export also writes `points.json` (`site.contributor_points`, described by `$defs/contributorPoints` in
`src/a4b/site_export.schema.json`) and names it in `index.json`. It holds one row per `provenance.contributor` across
format 0.4 (and upgraded 0.2/0.3) entries under `papers/`, with papers entered, scored finding claims entered, and points computed from `site.POINT_WEIGHTS`
and `site.MAX_CLAIM_POINTS_PER_PAPER` (`10` points per paper plus `1` point per claim, capped at `100` claim points per
paper, while `claims` keeps total claims entered), sorted by points descending then contributor name, plus
`counts.entries_left_out` for entries under `papers/` that are not in format 0.4/0.3/0.2 (shown in one sentence under the table
when non-zero).
Contributor names are compared without case (`casefold`), showing the spelling of the first entry in sorted paper order,
while non-printable names and names matching the reserved no-contributor label are refused. Entries with no
`provenance.contributor` are grouped into one `No contributor recorded` row. Claims are not yet verified, so points
count entries rather than correctness.

On a disease page, a biological claim that observes a gene in the disease (a difference between groups, an
association or an occurrence, with no perturbation) links to the gene with the type `observed_in_disease`, shown as
"measured in patients, samples or models with this disease, not an experiment on this gene", with its direction and
significance. On the map its link from the paper to the gene is kept apart from perturbation claims (`observed`).

`a4b build-site` renders the same data (`site.site_data`) into a self-contained reference page with
`site.render_disease_page`, which reads nothing else. A separate presentation layer can render the JSON instead.

## What a disease page shows

A top bar; a hero with the disease, a caveat that this is research material and not medical advice, five stat tiles
(genes associated, claims from papers, papers read, drugs, tissues and cell types) and a bar for the share of associated
genes with a claim from a paper; the map; then tables for genes, what perturbing them does, tissues and cell types,
drugs, claims, papers, and sources and licences.

The map is a left-to-right column diagram: the disease; tissues and cell types; genes; drugs, with drugs that carry a
share-alike row in a tinted inset naming the source and its licence; and a last column for readouts (what a perturbed
gene changes) and papers. Each node type has its own shape or colour (tissues and cell types share a colour, and the disease and genes are circles of different sizes and colours), and there are four kinds of link: association from databases, claim from a paper, drug acting
on a gene, and drug linked to the disease. It draws every gene with a claim from a paper, every associated gene a listed
drug acts on, and then the strongest genes up to 40 associated genes, in the order the disease view states; a "more
genes" node links to the gene table. Positions are computed in Python (`site.layout`) and are the same for the same
input. A ring layout (`site.layout_radial`) stays available by setting `site.LAYOUT = "radial"`. Hovering or focusing
a node highlights the nodes and links within two steps of it, not passing through the disease, and dims the rest.
Selecting a node or a link opens its evidence in a panel. Pan, zoom, search, filter chips and keyboard use are
plain JavaScript in `site.SCRIPT`. Without scripts the map is a static picture, and every fact in it is also in the
tables. The page has not been run in a browser by its tests; they check the script against the markup it uses.

## Licence layers

- Default build: the open layer only. The disease view is built from a staged copy of `edges_open_core.sqlite` alone.
- `--include-share-alike`: counts and tables still come from the open view; the combined view adds only its
  share-alike rows. On the map they have a separate link style and a legend entry naming the source and its licence;
  in the tables they carry a "Share-alike" mark.
- Before anything is written, every row of every part of each view is checked: a layer the build may not show stops
  the build, and so does a source missing from `src/a4b/open_targets_sources.tsv`.

The sources table names every source that contributed to the page with its own terms. The project's own contributions
in the open layer are CC BY 4.0; imported sources keep their own terms.

The regulation table has an "Effect size" column for effect sizes recomputed from deposited data. None is recomputed
for this disease yet, so the column says so, and the export has no `effect` field.

## Claims

A claim is shown as a sentence built from its fields, with its qualifiers, a "not yet verified" mark, its claim type,
asserted strength and author certainty. An interpretation, hypothesis or speculation is introduced as such, and a
predicate that disagrees with its recorded direction is marked. The quote is shown only when the paper's licence is
CC BY or CC0; otherwise the page gives where the claim is in the paper. Internal values reach the reader only through
the plain-language tables in `site.py`; a value with no entry stops the build.

## Demo entries

The build refuses any paper entry under the repository's `examples/` folder (found from the package, not the working
directory), any entry with a demo entry's paper ID, and any entry whose contributor is `demo_seed`.

## Papers page

`--catalogue` takes a CSV or parquet file with `paper_id` and `title` columns (and optionally `year`) and lists those
papers. Titles have markup removed. The real catalogue is not used in this round; the tests use
`tests/fixtures/kan99_catalogue.csv`.

## Agentic submission front end (`web/`)

`web/build.py` renders the first slice of the multi-page preview site (`Home`, `Claims map`, `Walkthrough`, `Desk`,
`Points`, `Join`, and `join.txt` served verbatim from `docs/JOIN.md`) from the JSON written by `a4b export-site-data` on the Smoky
Electric layout with the five-colour palette (`#0B0C10` page ground, `#1F2833` surfaces, `#C5C6C7` text, `#66FCF1`
primary aqua accent, `#45A29E` secondary teal accent, with all extra tints derived strictly from those five colours).
Above the fold on Home sit a quiet drifting graph background behind the hero only, the one-line copy box
(`Read <site>/join.txt and follow it.`), and a slim scrolling strip of agents at work (reading open and recently merged
pull requests once per session from GitHub's public REST API when `--github-repo` is configured, parsing
`Paper: PMC<id>`, `Agent: <tool>`, and `Model: <model>` from PR descriptions, and showing a plain notice with nothing
invented if unreachable; sample specimens use non-PMC `SAMPLE-104`..`SAMPLE-123` IDs). Variable `.woff2` fonts
(`Newsreader`, `Inter`, and `JetBrains Mono`) and their SIL Open Font License files ship locally in
`web/assets/fonts/` with zero external CDN calls.

When `claims_map.json` is present in the export folder, `map/index.html` renders a quiet focal hub graph and a
searchable, filterable ledger of compiled claim links where multi-paper edges (`status: "edge"`, 2+ independent papers)
stand apart from single-paper claims (`status: "claim"`), undirected links (`directed: false`) are marked
`association (no direction)`, and each link opens to its papers and claims. Disease-page observed edges
(`observed: true`) also render with their plain label
(`"Measured in patients, samples or models with this disease, not an experiment on this gene."`).

To emit `claims_map.html`, `home.html`, and `walkthrough.html` as self-contained single-file `.html` specimens (with
fonts, CSS, and JS inlined for phone or desktop viewing):

```
python web/build.py --views-dir <views_dir> --papers-root papers --build-specimens site_specimens_v3
```

Or build the multi-page directory from an `a4b export-site-data` folder:

```
a4b export-site-data [MONDO:0001734 ...] --papers-root papers --views-dir <views_dir> --out-dir <export_dir>
python web/build.py --export-dir <export_dir> --out-dir web/dist
```

`.github/workflows/pages.yml` rebuilds and deploys the static site to GitHub Pages on `push` to `main` only (gated to
`github.repository == 'Harlan144/Agents4Bio'`, split into a read-only `build` job with `contents: read`, `pages: read`
and a separate `deploy` job with `needs: build` and `pages: write`, `id-token: write`, requiring
`Settings -> Pages -> Source: GitHub Actions` in the repository settings and never executing pull-request code). It
verifies and reads the stored, checksummed Open Targets views in `imports/open_targets_open_core/<disease>/` (refreshed weekly
via pull request by `.github/workflows/refresh_ot_slice.yml`, with no live Open Targets API call during deploys).
`web/build.py` writes a `.a4b_site_build` marker file into `--out-dir` and refuses to overwrite any non-empty directory
lacking that marker, re-validates `index.json`, every `<disease>.json`, optional `claims_map.json`, and optional
`points.json` against the export schemas and `src/a4b/open_targets_sources.tsv`, strips any verbatim `quote` fields from
real paper entries before rendering, renders contributor points on `points/index.html` (linked from `People` in the
navigation) and in the `#contributors` section on `Home` (showing a plain notice instead of an empty table when no
format 0.4 entries exist), shows `Not available yet` wherever `a4b export-site-data` does not yet carry a count, check
verdict, or open queue, keeps sign-in gated behind `enable_alpha_service=False` until the alpha submit service is live,
and validates the invented walkthrough fixture (`tests/fixtures/kan163_walkthrough_entry/`) at build time. All pages
carry `noindex, nofollow` and `robots.txt` disallows crawlers.

## Adding a disease

1. Weekly refreshes select `MONDO:` diseases present in at least 2 distinct papers under `papers/` (`OT_MIN_PAPERS=2`, via claim subjects/objects, `context.disease`, `models_disease`, perturbation entities, or `contexts[].disease_state`).
2. Existing listed views under `imports/open_targets_open_core/diseases.txt` are always kept; new qualifying diseases are added up to `OT_MAX_DISEASES=25`, ranked by distinct paper count descending then disease ID ascending (any cut candidates are logged and recorded).
3. Each listed disease has a stored views folder `imports/open_targets_open_core/<MONDO_0000000>/` (four files and a manifest) matching `diseases.txt` 1-to-1; the paper gate, `pages.yml` and the health check refuse otherwise.
4. All listed diseases must come from the same Open Targets release. If an existing listed disease fails during refresh, the workflow fails; if a newly qualifying disease fails, it is skipped and recorded in `exclusions.tsv`.
