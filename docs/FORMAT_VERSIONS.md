# Format versions

Each entry states its format in `paper.yaml` as `schema_version`. The released versions are those in `VERSIONS` in
`src/a4b/normaliser.py`: "0.1", "0.2", "0.3" and "0.4". The Python files named below are in `src/a4b/`.

## The rule

New entries are written in the current version, 0.4, and every released version stays readable: an entry stored
today reads the same way after any later change to the code or the schema. **Additive changes need no new version:**
a new optional field, or a new allowed value. **Anything else needs a version bump and an upgrade step:** a renamed or
removed field, a new required field, or a field whose meaning changes. The upgrade step turns an entry of the old
version into the new one, in memory and losing nothing, each time the entry is read. The file is never rewritten on read. Stored `0.3` entries under `papers/` stay readable via `upgrade_v03_to_v04`; mixed folders across schema versions are refused.

## Where each version is read, and where the upgrade step goes

- **0.4 (and stored 0.2/0.3) in `a4b check-paper`:** `check_paper.py` hands the folder to `paper_check_v02.py`, which reads the files
  itself. New entries require `schema_version: "0.4"` immediately; `0.2` and `0.3` are refused for new entries. Stored `0.2` and `0.3`
  entries can be upgraded in memory via `upgrade_v02_to_v03` and `upgrade_v03_to_v04` when `allow_older_v02=True`. Check-paper does not call the normaliser.
- **0.2, 0.3 and 0.4 in the compile, the disease view and the claims map:** read through `load_entry` in `normaliser.py`,
  which chains `upgrade_v02_to_v03` and `upgrade_v03_to_v04` in memory on uniform `0.2`/`0.3` entries before `validate_entry_docs`.
- **0.1, not upgraded (kept for the frozen 0.1 test fixture and any legacy 0.1 folder):** Check-paper refuses a 0.1 entry as a new entry, and sends it to `check_paper_dir` in `checker.py` only when given `--stored-format-0.1`. The compile and the disease view read its files as they are, and the claims map counts its claims as left out (`V01_LEFT_OUT`). No stored entry under `papers/` uses version 0.1 any longer.

Both current read paths check the parsed files with `validate_entry_docs` in `schema_v02.py` against `schema/v0.4/`.
`upgrade_v02_to_v03` and `upgrade_v03_to_v04` work on the parsed files and are called before that check: in `check_entry` of
`paper_check_v02.py` (when `allow_older_v02=True`) and in `load_entry` of `normaliser.py`.

`tests/test_format_versions.py` is the guard, and each of its failures names this file. Each released version has a
frozen entry in `tests/fixtures/format_versions/<version>/`, and from 0.2 on its frozen normal claim rows, which the
entry read through any later upgrade step must still give. The test also reads every entry under `papers/`. It fails
on a folder it cannot read or with no `paper.yaml`, and on an older entry not listed in `STORED_IN_AN_OLDER_VERSION`.

## Adding version 0.5

1. Add `schema/v0.5/` and "0.5" to `VERSIONS`. `schema_v02.py` reads `schema/v0.4`; point it at the new schema.
2. Write the upgrade step from 0.4 to 0.5 and chain it after `upgrade_v03_to_v04` on both read paths above.
3. Update `CURRENT_VERSIONS` in `normaliser.py`, `_version` and `main` in `check_paper.py`, `_old_format` in
   `paper_check_v02.py`, and the schema_version check in `scripts/ci_paper_gate.py`.
4. Freeze a 0.5 entry, its `paper.txt` and its rows in `tests/fixtures/format_versions/0.5/`. List each stored 0.4
   entry in `STORED_IN_AN_OLDER_VERSION`. Leave the 0.2, 0.3 and 0.4 fixtures and their rows as they are.
