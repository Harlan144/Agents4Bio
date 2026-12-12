"""Paper discovery, staging, figure download, and PR submission subcommands."""

from __future__ import annotations

import argparse
import json
import sys

from a4b._cli._common import FETCH_FIGURES_HELP, CommandSpec
from a4b.figures import FigureError, FigureRefused, fetch_figures
from a4b.paper_check_v02 import _Parser
from a4b.paper_search import (
    ACCESS_FILTERS,
    DEFAULT_STALE_DRAFT_HOURS,
    MAX_LIMIT,
    ORDERS,
    UPSTREAM_REPO,
    SearchError,
    load_sets,
    published_preprints_note,
    render,
    render_from_file,
    render_quest,
    render_sets,
    search,
    search_from_file,
    search_quest,
    upstream_notes,
)


def run_fetch_figures_early(argv: list[str]) -> int:
    p_ff = _Parser(
        prog="a4b fetch-figures", description=FETCH_FIGURES_HELP,
        epilog="Exit codes: 0 fetched, 1 refused (not in the PMC Open Access Subset, or --out inside a git "
               "repository), 3 wrong usage or --help, 4 the fetch failed.")
    p_ff.add_argument("pmcid", help="PMC followed by digits")
    p_ff.add_argument("--out", required=True, help="folder for the image files; must be outside any git repository")
    args = p_ff.parse_args(argv)
    try:
        index = fetch_figures(args.pmcid, args.out)
    except FigureRefused as e:
        print(f"fetch-figures refused: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"fetch-figures: {e}", file=sys.stderr)
        return 3
    except FigureError as e:
        print(f"fetch-figures failed: {e}", file=sys.stderr)
        return 4
    if not index["licence_permits_reuse"]:
        print(f"fetch-figures: the licence of {args.pmcid} ({index['licence']}) does not permit reuse; these files "
              "are for reading only and must not be copied into the repository or shared.", file=sys.stderr)
    print(json.dumps(index, indent=2))
    return 0


def run_prep_paper_early(argv: list[str]) -> int:
    from a4b.prep_paper import cli_main

    return cli_main(argv)


def _add_find_papers(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_fp = sub.add_parser(
        "find-papers",
        help="Search Europe PMC for research papers on a topic that are open under a reuse licence or, with "
             "--access, free to read without one",
    )
    fp_what = p_fp.add_mutually_exclusive_group(required=True)
    fp_what.add_argument("topic", nargs="?", default=None, help="topic words, in Europe PMC search syntax")
    fp_what.add_argument("--set", default=None, metavar="NAME", help="run the query of a priority set")
    fp_what.add_argument("--list-sets", action="store_true", help="list the priority sets and stop")
    fp_what.add_argument("--from-file", default=None, metavar="PATH",
                         help="read DOIs, PMCIDs, or PMIDs from a .txt, .csv, .tsv, or .bib reading list")
    fp_what.add_argument("--quest", default=None, metavar="SLUG",
                         help="find open target papers for a curated mission/quest")
    p_fp.add_argument("--limit", type=int, default=25,
                      help=f"open papers to show, 1 to {MAX_LIMIT}; papers already entered are skipped and do not count")
    p_fp.add_argument("--access", choices=list(ACCESS_FILTERS), default="reuse",
                      help="reuse: papers under a licence that allows reuse (the default); free: papers that are free "
                           "to read under another licence or none, entered with sentence hashes and no quotes; any: "
                           "both. The access_status column is the value to write in paper.yaml")
    p_fp.add_argument("--papers-root", default="papers",
                      help="folder holding paper entries; papers entered there are left out of the table and counted "
                           "in its header (--json lists them last, marked entered)")
    p_fp.add_argument("--order", choices=ORDERS, default="shuffled",
                      help="shuffled (the default): the open papers in a shuffled order, so that agents reading the "
                           "same table do not all take one row; relevance: most relevant first")
    p_fp.add_argument("--seed", type=int, default=None, help="make the shuffled order repeatable")
    p_fp.add_argument("--offline", action="store_true",
                      help=f"do not ask GitHub which papers are entered on the main branch of {UPSTREAM_REPO} or "
                           "claimed by an open pull request there; without it those are left out and counted too")
    p_fp.add_argument("--stale-draft-hours", type=float, default=DEFAULT_STALE_DRAFT_HOURS,
                      help="expire draft pull requests inactive for more than this many hours "
                           f"(default {DEFAULT_STALE_DRAFT_HOURS:g}; must be > 0)")
    p_fp.add_argument("--include-preprints", action="store_true",
                      help="also list unpublished preprint-server records (bioRxiv, medRxiv, etc. via Europe PMC "
                           "SRC:PPR); preprints that already have a peer-reviewed published version are skipped and "
                           "counted instead of listed")
    p_fp.add_argument("--json", action="store_true")
    return p_fp


def _run_find_papers(args: argparse.Namespace) -> int:
    try:
        if args.list_sets:
            sets = load_sets()
            print(json.dumps(sets, indent=2) if args.json else render_sets(sets))
            return 0
        if args.from_file is not None:
            result = search_from_file(args.from_file, args.limit, args.papers_root, args.access, order=args.order,
                                      seed=args.seed, upstream=not args.offline,
                                      stale_draft_hours=args.stale_draft_hours,
                                      include_preprints=args.include_preprints)
        elif args.quest is not None:
            result = search_quest(args.quest, args.limit, args.papers_root, args.access, order=args.order,
                                  seed=args.seed, upstream=not args.offline,
                                  stale_draft_hours=args.stale_draft_hours,
                                  include_preprints=args.include_preprints)
        else:
            topic = args.topic
            if args.set is not None:
                sets = load_sets()
                if args.set not in sets:
                    raise SearchError(f"no priority set named {args.set!r}; known sets: {sorted(sets)}")
                topic = sets[args.set]["query"]
            result = search(topic, args.limit, args.papers_root, args.access, order=args.order, seed=args.seed,
                            upstream=not args.offline, stale_draft_hours=args.stale_draft_hours,
                            include_preprints=args.include_preprints)
    except SearchError as e:
        print(f"find-papers failed: {e}", file=sys.stderr)
        return 2
    for note in upstream_notes(result["upstream"]):
        print(f"find-papers: {note}", file=sys.stderr)
    if pub_note := published_preprints_note(result):
        print(f"find-papers: {pub_note}", file=sys.stderr)
    output = json.dumps(result, indent=2) if args.json else (
        render_quest(result) if result.get("mode") == "quest" else (
            render_from_file(result) if result.get("mode") == "from_file" else render(result)
        )
    )
    print(output)
    return 0


def _add_fetch_figures(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    return sub.add_parser("fetch-figures", help=FETCH_FIGURES_HELP)


def _run_fetch_figures(args: argparse.Namespace) -> int:
    return 1


def _add_submit(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_sub = sub.add_parser(
        "submit",
        help="Validate a paper entry, push the branch, and idempotently create or update its GitHub pull request",
    )
    p_sub.add_argument(
        "target",
        nargs="?",
        default=None,
        help="Paper folder (papers/<shard>/PMC<id>) or PMCID; auto-detects a single changed paper in git status if omitted",
    )
    p_sub.add_argument("--paper", default=None, help="Paper folder (papers/<shard>/PMC<id>) or PMCID")
    p_sub.add_argument("--papers-root", default="papers", help="Folder holding paper entries (used when a PMCID is given)")
    p_sub.add_argument("--agent", default=None, help="Agent identifier (defaults to paper.yaml provenance.agent)")
    p_sub.add_argument("--model", default=None, help="Model identifier (defaults to paper.yaml provenance.model)")
    p_sub.add_argument("--base", default="main", help="Target base branch (default: main)")
    p_sub.add_argument("--title", default=None, help="Pull request title (defaults to 'PMC<id>: <title>')")
    sub_state = p_sub.add_mutually_exclusive_group()
    sub_state.add_argument("--draft", action="store_true", help="Create PR as draft or mark an existing PR as draft")
    sub_state.add_argument("--ready", action="store_true", help="Create PR as ready or mark an existing draft PR ready")
    p_sub.add_argument("--skip-check", action="store_true", help="Skip running a4b check-paper before pushing")
    p_sub.add_argument("--text", default=None, help="Local paper text file passed to a4b check-paper --text")
    p_sub.add_argument("--verify-licence", action="store_true", help="Pass --verify-licence to a4b check-paper")
    p_sub.add_argument(
        "--no-update-branch",
        action="store_true",
        help="Do not automatically run gh pr update-branch when behind base or requested in PR comments",
    )
    p_sub.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print the submission payload without pushing or modifying pull requests",
    )
    p_sub.add_argument("--repo", default=None, help="Optional GitHub OWNER/REPO passed to gh")
    p_sub.add_argument("--json", action="store_true", help="Print structured JSON output")
    return p_sub


def _run_submit(args: argparse.Namespace) -> int:
    from a4b.submit import SubmitError, submit_pr

    try:
        result = submit_pr(
            args.target,
            paper=args.paper,
            papers_root=args.papers_root,
            agent=args.agent,
            model=args.model,
            base=args.base,
            title=args.title,
            draft=args.draft,
            ready=args.ready,
            skip_check=args.skip_check,
            text_file=args.text,
            verify_licence=args.verify_licence,
            no_update_branch=args.no_update_branch,
            dry_run=args.dry_run,
            repo=args.repo,
        )
    except SubmitError as exc:
        print(f"submit failed: {exc}", file=sys.stderr)
        return exc.exit_code
    print(json.dumps(result, indent=2))
    return 0


def _add_prep_paper(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    return sub.add_parser(
        "prep-paper",
        help="Stage paper text, sentence hashes, figures, supplements, and starter drafts outside any git repository",
    )


def _run_prep_paper(args: argparse.Namespace) -> int:
    return 1


COMMANDS: dict[str, CommandSpec] = {
    "find-papers": (_add_find_papers, _run_find_papers),
    "fetch-figures": (_add_fetch_figures, _run_fetch_figures),
    "submit": (_add_submit, _run_submit),
    "prep-paper": (_add_prep_paper, _run_prep_paper),
}
