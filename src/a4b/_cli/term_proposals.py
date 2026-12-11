"""Term-proposal submission subcommand (`suggest-term`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b._cli._common import CommandSpec
from a4b.paper_search import UPSTREAM_REPO


def _add_suggest_term(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_st = sub.add_parser(
        "suggest-term",
        help="Validate, deduplicate, and file a term-proposal GitHub issue (single-term or --from-paper)",
    )
    p_st.add_argument(
        "--from-paper",
        type=Path,
        default=None,
        help="Paper directory (papers/<shard>/PMC<id>) for consolidated per-paper proposals",
    )
    p_st.add_argument(
        "--proposals",
        type=Path,
        default=None,
        help="Optional YAML file with candidate_curie/reason overrides for --from-paper",
    )
    p_st.add_argument("--pmcid", default=None, help="PMCID (PMC[0-9]{1,12}) for single-term mode")
    p_st.add_argument(
        "--kind",
        default=None,
        help="Target kind (chemical, gene, rna, protein, disease, anatomy, cell_type, phenotype, organism, assay, ...)",
    )
    p_st.add_argument("--label", default=None, help="Exact surface label from the paper")
    p_st.add_argument(
        "--proposal-type",
        default=None,
        help=(
            "Proposal type (synonym_or_alias_for_existing_id, new_ontology_term, "
            "species_gene_table, map_inclusion_or_tier2_alias, protein_family_or_group)"
        ),
    )
    p_st.add_argument(
        "--candidate-id",
        "--candidate-curie",
        dest="candidate_curie",
        default=None,
        help="Proposed ontology/gene/family CURIE or NONE",
    )
    p_st.add_argument(
        "--uri",
        "--official-uri",
        dest="official_uri",
        default=None,
        help="Canonical HTTPS ontology/provider URI",
    )
    p_st.add_argument(
        "--taxon",
        default=None,
        help="NCBITaxon:<digits> (required for gene, rna, protein, species_gene_table)",
    )
    p_st.add_argument(
        "--reason",
        "--justification",
        dest="reason",
        default=None,
        help="Justification (never quote free_to_read_no_reuse papers)",
    )
    p_st.add_argument(
        "--quote",
        default=None,
        help="Disallowed in public GitHub issues under the No quotes rule (use --sentence-sha256 + --short-anchor)",
    )
    p_st.add_argument(
        "--sentence-sha256",
        default=None,
        help="Optional 64-hex sentence_sha256 for free_to_read_no_reuse papers",
    )
    p_st.add_argument(
        "--short-anchor",
        default=None,
        help="Optional <=8-word short_anchor for free_to_read_no_reuse papers",
    )
    p_st.add_argument(
        "--access-status",
        choices=["open_access_reuse", "free_to_read_no_reuse"],
        default=None,
        help="Override paper access_status when paper.yaml is absent (defaults fail-closed to free_to_read_no_reuse)",
    )
    p_st.add_argument(
        "--repo",
        default=UPSTREAM_REPO,
        help=f"Target GitHub OWNER/REPO (default: {UPSTREAM_REPO})",
    )
    p_st.add_argument(
        "--dry-run",
        action="store_true",
        help="Run all checks and print rendered payload without creating or commenting on issues",
    )
    p_st.add_argument(
        "--print-url",
        action="store_true",
        help="Print a pre-filled GitHub new-issue URL without invoking gh",
    )
    p_st.add_argument(
        "--comment-if-exists",
        action="store_true",
        help="Opt-in: append 'Seen in PMC<id>.' on an open duplicate issue if not already listed",
    )
    p_st.add_argument(
        "--force-reopen",
        action="store_true",
        help="Allow re-submitting a term previously closed as rejected/wontfix",
    )
    p_st.add_argument(
        "--offline-force",
        action="store_true",
        help="Allow proceeding if GitHub duplicate check cannot be reached",
    )
    p_st.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass the 15-minute local issue-index cache",
    )
    p_st.add_argument("--json", action="store_true", help="Print structured JSON output")
    return p_st


def _run_suggest_term(args: argparse.Namespace) -> int:
    from a4b.submit import SubmitError
    from a4b.term_proposals import (
        TermProposalError,
        assert_json_no_leaks,
        sanitize_error_message,
        suggest_term,
    )

    try:
        result = suggest_term(
            pmcid=args.pmcid,
            kind=args.kind,
            label=args.label,
            proposal_type=args.proposal_type,
            candidate_curie=args.candidate_curie,
            official_uri=args.official_uri,
            taxon=args.taxon,
            reason=args.reason,
            quote=args.quote,
            sentence_sha256=args.sentence_sha256,
            short_anchor=args.short_anchor,
            access_status=args.access_status,
            from_paper=args.from_paper,
            proposals_file=args.proposals,
            repo=args.repo,
            dry_run=args.dry_run,
            print_url=args.print_url,
            comment_if_exists=args.comment_if_exists,
            force_reopen=args.force_reopen,
            offline_force=args.offline_force,
            use_cache=not args.no_cache,
        )
        assert_json_no_leaks(result, "suggest-term stdout")
    except (TermProposalError, SubmitError) as exc:
        print(f"suggest-term failed: {sanitize_error_message(str(exc))}", file=sys.stderr)
        return getattr(exc, "exit_code", 1)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        status = result["status"]
        if status == "duplicate_open":
            print(
                f"Existing open issue #{result['existing_issue_number']}: "
                f"{result['existing_issue_url']} (key={result['dedup_key']})"
            )
        elif status == "print_url":
            print(result["issue_url"])
        elif status == "dry_run":
            print(f"[dry-run] {result['title']}\n\n{result['body']}")
        elif status == "no_eligible_proposals":
            print(
                f"No eligible proposals remaining for {result['pmcid']} "
                f"(filtered={len(result['filtered'])})"
            )
        else:
            print(f"Created term-proposal issue: {result.get('issue_url') or result.get('title')}")
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "suggest-term": (_add_suggest_term, _run_suggest_term),
}
