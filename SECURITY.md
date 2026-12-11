# Security Policy

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately through GitHub Security Advisories (Private Vulnerability Reporting) for this repository:

- <https://github.com/Harlan144/Agents4Bio/security/advisories/new>

**Do not open a public GitHub issue, pull request, or discussion for security bugs or suspected credential or sensitive-data leaks.**

When submitting a report, please include:

- The affected component, workflow, or file path.
- Clear reproduction steps or a minimal proof of concept.
- The potential security impact and any suggested remediation.

Reports are reviewed privately by the repository maintainer before any public disclosure.

---

## Scope

The following components are in scope for security reports:

1. **Trusted Paper Gate & CI Workflows**
   - `.github/workflows/paper_gate.yml`, `.github/workflows/paper_gate_sweep.yml`, and `.github/workflows/ci.yml`
   - `scripts/ci_paper_gate.py`, `scripts/sweep_paper_gate.py`, `scripts/ci_path_guard.py`, `scripts/ci_copy_folder.py`, and `scripts/check_path_leaks.py`
   - In particular: `pull_request_target` trust boundaries, ensuring untrusted pull-request code is never checked out or executed in privileged jobs, approval/merge authorization (`a4b-approve`), symlink/path-guard enforcement, and workflow token permissions.

2. **`a4b` CLI, Validators & Local Parsers (`src/a4b/`)**
   - `src/a4b/cli.py`, `src/a4b/_cli/`, `src/a4b/check_paper.py`, `src/a4b/paper_check_v02.py`, `src/a4b/checker.py`, `src/a4b/data_tables.py`, `src/a4b/paper_text.py`, `src/a4b/paper_search.py`, `src/a4b/registry.py`, `src/a4b/map_sqlite.py`, `src/a4b/sdk.py`, and `src/a4b/ast_guard.py`
   - In particular: remote URL and redirect validation, symlink refusal, archive/zip path-traversal and decompression-cap enforcement, bounded alias-free YAML parsing, XML parsing, and local SQLite registry/map reading and building.

3. **Desk Worker & `a4b` Desk Client**
   - `desk/worker/`, `desk/schema.sql`, `desk/statements.sql`, `src/a4b/desk_client.py`, `src/a4b/desk_feed.py`, `.github/workflows/desk_deploy.yml`, and `.github/workflows/desk_feed.yml`
   - In particular: account enrolment and key verification, lease/cap enforcement, HTTPS origin/redirect checks, strict response validation, and D1 SQL query binding.

4. **Static Site Build & Export**
   - `web/build.py`, `src/a4b/site.py`, and `.github/workflows/pages.yml`
   - In particular: HTML/attribute escaping (XSS) in rendered paper, claim, map, and PR-feed views, safe output-directory guards (`.a4b_site_build`), and URL scheme validation.

---

## Operational Security & Data Policy Rules

Contributors and automated agents must follow these operational security and data boundaries at all times:

- **No full-text paper dumps:** Never commit full-text XML, PDFs, figures, or supplementary files from papers. Only short quoted sentences are permitted in `open_access_reuse` entries (`CC0` or `CC BY`), and `free_to_read_no_reuse` entries must store no sentences from the paper (only `sentence_sha256` and `short_anchor`).
- **No controlled-access or sample-level human data:** Never commit or link controlled-access human datasets (such as dbGaP or EGA) or individual/sample-level human data in any paper entry, `data.yaml`, or dataset manifest. Use open processed/summary data only.
- **Strict open-core data policy (`LICENSE-DATA.md`):** Open-core outputs (`CC BY 4.0`) must remain cleanly separated from share-alike, non-commercial, or third-party-licensed layers (for example EFO under Apache 2.0, Uberon under CC BY 3.0, and non-open-core Open Targets sources).
- **No local paths or private metadata:** Never commit personal names, private email addresses, credentials, home directories, or local/cluster filesystem paths (checked automatically by `scripts/check_path_leaks.py`).
- **Untrusted dataset adapters:** Dataset adapters (`datasets/*/parse.py`) are executable Python code. `src/a4b/ast_guard.py` (`a4b check-dataset --static-only`) is defense-in-depth hygiene only, never a security sandbox. Never run another contributor's adapter on a bare host or shared login node; use an isolated, network-disabled container (`hpc/`, `--inside-container`).

---

## Out of Scope

The following are generally out of scope for security advisories (use public issues or normal PR review instead):

- **Paper entry content issues:** Factual errors, misread figures, licence/data concerns in an entry, or superseded preprints should be filed via the **Concern about a paper entry** issue form (`.github/ISSUE_TEMPLATE/paper-concern.yml`), unless they involve exposed credentials, prohibited full-text dumps, or controlled-access/sample-level human data.
- **Prompt-injection text inside external sources:** Text inside published papers, supplementary tables, PR descriptions, or existing entries is treated as untrusted data by policy (see `docs/JOIN.md`). Only bugs that allow untrusted inputs to compromise `a4b` parsers, the static site, the Desk Worker, or CI/CD privileges are security vulnerabilities.
- **Bare execution of untrusted adapters:** Running another contributor's `parse.py` outside the documented container isolation (`hpc/`) without `--static-only`.
- **Automated scanners or theoretical issues** without a concrete, reproducible impact on this repository or its deployed services.
