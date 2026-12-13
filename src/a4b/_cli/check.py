"""Paper checking and verification subcommands (`check-paper`, `sentence-locator`, `sentence-hash`, `ground-claims`, `make-verify`, `compare-blind`, `handback-summary`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b import check_paper, paper_check_v02
from a4b._cli._common import CommandSpec
from a4b.verify import generate_verification_pack


def run_check_paper_early(argv: list[str]) -> int:
    return check_paper.main(argv)


def _add_check_paper(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    return sub.add_parser(
        "check-paper",
        help=f"Check a paper entry in format {check_paper.NEWEST}: format, identifiers, quotes against the paper, marks",
    )


def _run_check_paper(args: argparse.Namespace) -> int:
    return 1


def _add_sentence_locator(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_sl = sub.add_parser(
        "sentence-locator",
        help="Print the sentence_sha256 and short_anchor of one sentence of a paper, read from standard input",
    )
    p_sl.add_argument("pmcid")
    p_sl.add_argument("--text", type=Path, default=None, help="the paper's text, as a file; used instead of a fetch")
    p_sl.add_argument(
        "--canonical",
        dest="canonical",
        action="store_true",
        default=True,
        help="apply canonical PDF-vs-HTML normalization (default: on)",
    )
    p_sl.add_argument(
        "--no-canonical",
        dest="canonical",
        action="store_false",
        help="disable canonical PDF-vs-HTML normalization and use legacy normalize_text hashing",
    )
    return p_sl


def _run_sentence_locator(args: argparse.Namespace) -> int:
    return paper_check_v02.print_sentence_locator(args.pmcid, args.text, canonical=args.canonical)


def _add_sentence_hash(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    return sub.add_parser(
        "sentence-hash",
        help="Print canonical PDF/HTML-normalized sentence_sha256 and short_anchor of a sentence on standard input",
    )


def _run_sentence_hash(_args: argparse.Namespace) -> int:
    return paper_check_v02.print_sentence_hash()


def _add_make_verify(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_mv = sub.add_parser("make-verify", help="Generate asymmetric decoy-seeded verification bundle from a staging directory")
    p_mv.add_argument("staging_paper_dir")
    p_mv.add_argument("--allow-public-demo", action="store_true")
    return p_mv


def _run_make_verify(args: argparse.Namespace) -> int:
    bundle, _ = generate_verification_pack(args.staging_paper_dir, allow_public_demo=args.allow_public_demo)
    print(json.dumps(bundle, indent=2))
    return 0


def _add_compare_blind(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cb = sub.add_parser("compare-blind", help="Compare primary claims.yaml against a blind second-pass claims.yaml")
    p_cb.add_argument("primary_claims_path", help="Path to primary claims.yaml")
    p_cb.add_argument("blind_claims_path", help="Path to blind second-pass claims.yaml")
    p_cb.add_argument("--json", action="store_true", help="Print JSON output")
    return p_cb


def _run_compare_blind(args: argparse.Namespace) -> int:
    from a4b.blind_pass import BlindPassError, compare_claims_files, render_comparison

    try:
        result = compare_claims_files(Path(args.primary_claims_path), Path(args.blind_claims_path))
    except BlindPassError as exc:
        print(f"compare-blind failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, default=str, allow_nan=False) if args.json else render_comparison(result))
    return 0


def _add_handback_summary(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_hs = sub.add_parser(
        "handback-summary",
        help="Validate relay.jsonl handbacks and count blocked papers by file_ext and repo_domain",
    )
    p_hs.add_argument(
        "--papers-root",
        default="papers",
        help="Root folder containing paper directories with relay.jsonl files (default: papers)",
    )
    p_hs.add_argument("--json", action="store_true", help="Print JSON output")
    return p_hs


def _run_handback_summary(args: argparse.Namespace) -> int:
    from a4b.relay import format_handback_summary, summarize_relay_handbacks

    try:
        summary = summarize_relay_handbacks(args.papers_root)
    except (OSError, ValueError) as exc:
        print(f"handback-summary failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2) if args.json else format_handback_summary(summary))
    return 0


def _add_ground_claims(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_gc = sub.add_parser(
        "ground-claims",
        help="Expand draft sentence_ids, sentence_id, or [S42] references in claims.yaml from <PMCID>.sentences.tsv",
    )
    p_gc.add_argument("paper_dir", type=Path, help="Paper folder containing paper.yaml and claims.yaml")
    src_group = p_gc.add_mutually_exclusive_group()
    src_group.add_argument(
        "--text-cache",
        type=Path,
        default=None,
        help="Text cache folder outside any git repository holding <PMCID>.sentences.tsv (defaults to A4B_TEXT_CACHE)",
    )
    src_group.add_argument(
        "--sentences",
        type=Path,
        default=None,
        help="Explicit path to <PMCID>.sentences.tsv or sentences.tsv outside any git repository",
    )
    p_gc.add_argument("--claims", type=Path, default=None, help="Draft claims.yaml path (default: <paper_dir>/claims.yaml)")
    p_gc.add_argument("--out", type=Path, default=None, help="Output claims.yaml path (default: update input in place)")
    p_gc.add_argument("--dry-run", action="store_true", help="Validate and resolve sentence IDs without writing output")
    p_gc.add_argument("--json", action="store_true", help="Print JSON output")
    return p_gc


def _run_ground_claims(args: argparse.Namespace) -> int:
    from a4b.sentence_grounding import SentenceGroundingError, ground_claims

    try:
        summary = ground_claims(
            args.paper_dir,
            text_cache=args.text_cache,
            sentences_file=args.sentences,
            claims_file=args.claims,
            out_file=args.out,
            dry_run=args.dry_run,
        )
    except (SentenceGroundingError, OSError) as exc:
        print(f"ground-claims failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        mode = " (dry-run)" if summary["dry_run"] else ""
        print(
            f"ground-claims{mode}: grounded {summary['grounded_claims']} claim(s) and "
            f"{summary['grounded_discrepancy_statements']} discrepancy statement(s) "
            f"[{summary['access_status']}] -> {summary['out_path']}"
        )
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "check-paper": (_add_check_paper, _run_check_paper),
    "sentence-locator": (_add_sentence_locator, _run_sentence_locator),
    "sentence-hash": (_add_sentence_hash, _run_sentence_hash),
    "make-verify": (_add_make_verify, _run_make_verify),
    "compare-blind": (_add_compare_blind, _run_compare_blind),
    "handback-summary": (_add_handback_summary, _run_handback_summary),
    "ground-claims": (_add_ground_claims, _run_ground_claims),
}
