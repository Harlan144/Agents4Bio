"""Stage-1 declarative data table subcommands (`ingest-table`, `check-data`, `recompute-data`, `reproduce-data`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b._cli._common import CommandSpec


def _add_ingest_table(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_it = sub.add_parser(
        "ingest-table",
        help="Run Stage 1 declarative table ingest (CSV/TSV/XLSX) and emit canonical SHA-256 fingerprints",
    )
    p_it.add_argument("spec_yaml", help="YAML file containing a declarative Stage 1 table_spec")
    p_it.add_argument("input_file", help="Local table file (.csv, .tsv, .txt, .xlsx, .gz, .zip)")
    p_it.add_argument("--claim-evidence", default=None, help="Optional YAML file listing claim_evidence[] rows")
    p_it.add_argument("--out", default=None, help="Optional path to write the resulting table record YAML")
    return p_it


def _run_ingest_table(args: argparse.Namespace) -> int:
    import yaml as _yaml
    from a4b.data_tables import DataTableError, ingest_table

    try:
        spec = _yaml.safe_load(Path(args.spec_yaml).read_text(encoding="utf-8"))
        ce = None
        if args.claim_evidence:
            ce = _yaml.safe_load(Path(args.claim_evidence).read_text(encoding="utf-8"))
        record = ingest_table(spec, args.input_file, claim_evidence=ce)
    except (DataTableError, OSError, KeyError, ValueError) as exc:
        print(f"ingest-table failed: {exc}", file=sys.stderr)
        return 1
    if args.out:
        Path(args.out).write_text(_yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    print(json.dumps(record, indent=2))
    return 0


def _add_check_data(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ckd = sub.add_parser(
        "check-data",
        help="Validate Stage 1 data.yaml, reproductions/*.yaml, slice hashes, and compile-time verification status",
    )
    p_ckd.add_argument("paper_dir", help="Paper directory containing data.yaml (and optional reproductions/)")
    p_ckd.add_argument(
        "--verify-sources",
        action="store_true",
        help="Fetch Europe PMC fullTextXML (read-only) to verify supplement filenames and repository accessions",
    )
    p_ckd.add_argument("--json", action="store_true", help="Print JSON output")
    return p_ckd


def _run_check_data(args: argparse.Namespace) -> int:
    from a4b.data_tables import check_data_entry

    res = check_data_entry(args.paper_dir, verify_sources=args.verify_sources)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        for err in res["errors"]:
            print(f"ERROR   {err}")
        for warn in res["warnings"]:
            print(f"WARN    {warn}")
        if res.get("not_checked"):
            print(f"RESULT: not checked: {res.get('reason') or 'source verification unavailable'}")
        elif res["passed"]:
            print("RESULT: passed")
        else:
            print(f"RESULT: refused ({len(res['errors'])} error(s))")
    if res.get("not_checked"):
        return 2
    return 0 if res["passed"] else 1


def _add_recompute_data(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rcd = sub.add_parser(
        "recompute-data",
        help="Recompute data.yaml from the Europe PMC copy of the authors' files (prints JSON)",
    )
    p_rcd.add_argument("paper_dir", help="Directory containing data.yaml")
    p_rcd.add_argument("--holder-id", type=int, required=True, help="Numeric GitHub user ID bound into holder_proof")
    return p_rcd


def _run_recompute_data(args: argparse.Namespace) -> int:
    from a4b.data_tables import recompute_data_dir

    res = recompute_data_dir(args.paper_dir, args.holder_id)
    print(json.dumps(res, indent=2))
    return 0 if res["status"] == "ok" else 1


def _add_reproduce_data(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rpd = sub.add_parser(
        "reproduce-data",
        help="Re-run Stage 1 declarative ingest for a paper's data.yaml and write reproductions/<login>.yaml",
    )
    p_rpd.add_argument("paper_dir", help="Paper directory containing data.yaml")
    p_rpd.add_argument("--contributor", required=True, help="GitHub login of the independent reproducer")
    p_rpd.add_argument("--contributor-id", type=int, required=True, help="Numeric GitHub user ID of the reproducer")
    p_rpd.add_argument("--agent", default="a4b-cli", help="Agent identifier")
    p_rpd.add_argument(
        "--model",
        default="unknown",
        help="Model identifier (ask the person running you if your tool does not tell you; do not write 'undisclosed' or a guess)",
    )
    p_rpd.add_argument(
        "--table-file",
        action="append",
        default=[],
        metavar="TABLE_ID=PATH",
        help="Local table file for a table_id (may be repeated)",
    )
    p_rpd.add_argument("--fetch", action="store_true", help="Fetch missing tables from upstream (Europe PMC supplementary files for pmc_supplement, else the allowlisted source_uri)")
    p_rpd.add_argument("--dry-run", action="store_true", help="Compute receipt without writing to reproductions/")
    return p_rpd


def _run_reproduce_data(args: argparse.Namespace) -> int:
    from a4b.data_tables import DataTableError, reproduce_data_entry

    table_files: dict[str, Path] = {}
    for item in args.table_file:
        if "=" not in item:
            print(f"reproduce-data: --table-file must be TABLE_ID=PATH, got {item!r}", file=sys.stderr)
            return 2
        tid, fpath = item.split("=", 1)
        table_files[tid] = Path(fpath)
    try:
        receipt, out_path = reproduce_data_entry(
            args.paper_dir,
            contributor=args.contributor,
            contributor_id=args.contributor_id,
            agent=args.agent,
            model=args.model,
            table_files=table_files,
            fetch_remote=args.fetch,
            write_receipt=not args.dry_run,
        )
    except (DataTableError, OSError, ValueError) as exc:
        print(f"reproduce-data failed: {exc}", file=sys.stderr)
        return 1
    all_matched = all(t.get("status") == "match" for t in receipt["tables"])
    print(json.dumps({
        "receipt": receipt,
        "receipt_path": str(out_path) if out_path else None,
        "all_matched": all_matched,
    }, indent=2))
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "ingest-table": (_add_ingest_table, _run_ingest_table),
    "check-data": (_add_check_data, _run_check_data),
    "recompute-data": (_add_recompute_data, _run_recompute_data),
    "reproduce-data": (_add_reproduce_data, _run_reproduce_data),
}
