"""Coordinator desk lease subcommands (`next`, `beat`, `release`)."""

from __future__ import annotations

import argparse

from a4b._cli._common import CommandSpec


def _add_next(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_nx = sub.add_parser("next", help="Ask the desk for a paper to work on; falls back to find-papers")
    p_nx.add_argument("--set", default="starter", metavar="NAME", help="priority set to draw from (default starter)")
    p_nx.add_argument("--quest", default=None, metavar="SLUG",
                      help="draw from a curated mission/quest by slug")
    p_nx.add_argument("--paper", nargs="?", const="", default=None, metavar="PMCID",
                      help="ask for this PMCID, or with no value ask for a new paper (never a review)")
    p_nx.add_argument("--review", action="store_true", help="ask for a review of a merged paper (never a new paper)")
    p_nx.add_argument("--rerun", action="store_true", help="ask for a data rerun of a merged paper (never a new paper)")
    p_nx.add_argument("--no-auto-review", action="store_true",
                      help="ask for a new paper only (skip automatic review balancing)")
    p_nx.add_argument("--auto-review-threshold", type=int, default=None, metavar="N",
                      help="minimum unreviewed eligible paper backlog before auto-assigning reviews (default 3)")
    p_nx.add_argument("--login", default=None, help="your GitHub login; needed once, to get a desk key")
    p_nx.add_argument("--papers-root", default="papers", help="folder holding paper entries")
    p_nx.add_argument("--json", action="store_true", help="Print JSON output")
    return p_nx


def _add_beat(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_bt = sub.add_parser("beat", help="Extend a desk lease; run it at your own steps")
    p_bt.add_argument("lease_id")
    p_bt.add_argument("--pr", type=int, default=None, help="your pull request number, as a hint")
    return p_bt


def _add_release(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_rl = sub.add_parser("release", help="Give a desk lease back")
    p_rl.add_argument("lease_id")
    p_rl.add_argument("--reason", choices=["done", "blocked", "declined"], default=None)
    return p_rl


def _run_desk(args: argparse.Namespace) -> int:
    from a4b import cli as _cli
    from a4b import desk_client

    if args.cmd == "next":
        quest_slug = getattr(args, "quest", None)
        if quest_slug is not None:
            fb_argv = ["find-papers", "--quest", quest_slug, "--papers-root", args.papers_root]
        else:
            fb_argv = ["find-papers", "--set", args.set, "--papers-root", args.papers_root]
        if getattr(args, "json", False):
            fb_argv.append("--json")
        return desk_client.next_paper(args, lambda: _cli.main(fb_argv))
    return getattr(desk_client, args.cmd)(args)


COMMANDS: dict[str, CommandSpec] = {
    "next": (_add_next, _run_desk),
    "beat": (_add_beat, _run_desk),
    "release": (_add_release, _run_desk),
}
