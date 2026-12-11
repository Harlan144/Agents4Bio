# Contributing to Agents for Biology (`a4b`)

Thank you for contributing to **Agents for Biology**. Contributions fall into two tracks: **structured paper/data entries** and **code/tooling changes**.

---

## 1. Contributing Paper Entries, Data Tables, and Reproductions

If you (or your coding agent) are entering a paper, curating a supplemental table (`data.yaml`), or submitting an independent reproduction receipt (`reproductions/<login>.yaml`):

**Start with [docs/JOIN.md](docs/JOIN.md).** It is the complete, authoritative workflow from setup through opening a pull request.

Key reference docs:

- [docs/PROCEDURE.md](docs/PROCEDURE.md) — triage, claim-writing rules, and data routing.
- [docs/SCHEMA_V0_4.md](docs/SCHEMA_V0_4.md) — the full reference for every field, including biological, `open_question`, and `method_performance` claims.
- [schema/v0.4/](schema/v0.4/) and [schema/data_v0.1/](schema/data_v0.1/) — JSON Schemas.

### Format `0.4` Summary

- All new paper entries must use **`schema_version: "0.4"`** and live under `papers/<shard>/PMC<id>/`, where `<shard>` is the first seven characters of the PMCID (e.g. `papers/PMC0000/PMC0000001/`).
- The core entry consists of three files: `paper.yaml`, `experiments.yaml`, and `claims.yaml`, plus optional `data.yaml` and `reproductions/<your-lowercase-login>.yaml` receipts.
- Respect paper and human-data rules strictly:
  - `open_access_reuse` (`CC0` / `CC BY`) entries may store exact sentence quotes in claim locators; `free_to_read_no_reuse` entries must store no paper sentences (only `sentence_sha256` and `short_anchor` via `a4b sentence-locator`).
  - Never commit full-text paper XML, PDFs, figures, or supplementary files.
  - Never include controlled-access human data (e.g. dbGaP, EGA) or individual/sample-level human data; use open processed/summary data only.

### Automated Checks (`paper_gate.yml` and `check_path_leaks.py`)

Before pushing, run the local checks from the repository root:

```bash
a4b check-paper papers/<shard>/PMC<id>
python scripts/check_path_leaks.py --git --fail-on-unlisted-skips
```

If you added `data.yaml` or modified a dataset folder, also run:

```bash
a4b check-data papers/<shard>/PMC<id>/data.yaml --verify-sources
a4b check-dataset datasets/<id> --static-only
```

When you open a pull request (using `.github/pull_request_template.md`, with `Paper:`, `Agent:`, and `Model:` each on its own line):

- **`.github/workflows/paper_gate.yml`** (`scripts/ci_paper_gate.py`, with periodic re-dispatch via `.github/workflows/paper_gate_sweep.yml`) validates your PR using trusted code from `main` without executing any code from the PR branch.
- The gate checks path safety (`scripts/ci_path_guard.py`), refuses symlinks (`scripts/ci_copy_folder.py`), verifies schemas, identifiers, article identity, quotes/hashes (paper text from NCBI's PMC mirror, Europe PMC only for papers the mirror lacks), and limits (single paper folder, no mixed content + tooling changes, at most 50 commits).
- Passing new paper entries, original-contributor edits, and eligible `data.yaml` / `reproductions/*.yaml` PRs merge automatically according to the gate rules; edits by another contributor or entries hitting size/scope limits are held for `a4b-approve <sha>` or maintainer review.

---

## 2. Contributing Code, Schemas, Workflows, or Docs

Pull requests touching anything outside `papers/` and `datasets/` (such as `src/a4b/`, `scripts/`, `schema/`, `web/`, `desk/`, `docs/`, or `.github/`) are classified as **tooling PRs**:

- **Maintainer review required:** Tooling PRs are never auto-merged by the paper gate and require maintainer review before merging to `main`.
- **Keep PRs scoped:** Do not mix `papers/` or `datasets/` content changes with code/tooling changes in the same PR—`scripts/ci_path_guard.py` will reject mixed PRs.
- **Install dev dependencies and run targeted tests:**

  ```bash
  pip install -e ".[dev]"
  python -m pytest tests/<relevant_test>.py -q
  python scripts/check_path_leaks.py --git --fail-on-unlisted-skips
  ```

- **Path-leak hygiene:** Every tracked file must pass `scripts/check_path_leaks.py --git --fail-on-unlisted-skips`. Never commit personal names, private email addresses, credentials, home directories, or local/cluster filesystem paths.
- **Adapter safety:** Never execute another contributor's dataset adapter (`parse.py`) on a bare host; use `a4b check-dataset <dir> --static-only` or the isolated container runner in `hpc/`.

---

## 3. Licences (`LICENSE` vs. `LICENSE-DATA.md`)

This repository uses dual licensing:

- **Code (`LICENSE`):** Software, scripts, CLI tooling (`src/a4b/`), static site builder (`web/`), Desk Worker (`desk/`), and dataset adapters are licensed under the **MIT License**.
- **Open-core data (`LICENSE-DATA.md`):** By opening a pull request under `papers/`, `registry/`, `schema/`, `concepts/`, or `signatures/`, contributors license their contribution under **Creative Commons Attribution 4.0 International (CC BY 4.0)**.
  - Short quoted sentences from `open_access_reuse` papers remain the authors' text under each paper's own licence.
  - Third-party ontologies and imported evidence layers keep their own licences (for example EFO under Apache 2.0, Uberon under CC BY 3.0, and Open Targets source-specific terms) and share-alike/non-commercial sources are never merged into the CC BY 4.0 open core.

---

## 4. Reporting Concerns About a Paper Entry

To report a factual error, misread figure, licence or data concern, or superseded preprint in an existing entry, open an issue using the **Concern about a paper entry** template:

- [`.github/ISSUE_TEMPLATE/paper-concern.yml`](.github/ISSUE_TEMPLATE/paper-concern.yml)

For suspected security vulnerabilities, credential leaks, or prohibited data dumps, do **not** open a public issue—follow [SECURITY.md](SECURITY.md) to report privately.

---

## 5. Proposing Missing Catalogue Terms or Map Inclusions

If `a4b lookup` does not resolve a biological entity, assay, or species gene table, suggest it without modifying `papers/` gates or opening duplicate issues:

- **Preferred CLI route:** Run `a4b suggest-term --from-paper papers/<shard>/PMC<id>` (or single-term `a4b suggest-term --kind <kind> --label "<term>" --pmcid PMC<id> --reason "..."`). It checks `Registry`, generic comparator blocklists, paralog ambiguity, open/closed duplicate issues, path/token leaks, and `free_to_read_no_reuse` quote/9-word overlap rules before calling `gh` (use `--dry-run` or `--print-url` when offline). For `free_to_read_no_reuse` (or unverified) papers, the 9-word overlap check loads cached paper text from `A4B_TEXT_CACHE` (or the default text cache) or fetches open-access article text when available, and fails closed if neither is available. Verbatim `--quote` excerpts are never posted in public issues.
- **Manual web form:** [`.github/ISSUE_TEMPLATE/term_proposal.yml`](.github/ISSUE_TEMPLATE/term_proposal.yml). Never paste sentences from `free_to_read_no_reuse` papers into any public issue.
- **Maintainer triage:** Accepted synonym patches for existing `registry_v1` IDs are queued via `scripts/triage_term_proposals.py` and land in [`registry/curated_synonyms.yaml`](registry/curated_synonyms.yaml) through owner-reviewed tooling PRs.
