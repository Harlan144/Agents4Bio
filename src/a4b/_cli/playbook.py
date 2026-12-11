"""Playbook printing subcommand (`playbook`)."""

from __future__ import annotations

import argparse
import sys

from a4b._cli._common import CommandSpec


def _add_playbook(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_pb = sub.add_parser("playbook", help="Print a mode-specific playbook with commit SHA and SDK version check")
    p_pb.add_argument("name", nargs="?", default=None, help="Playbook name (curate, review, rerun, format-0.4-quickref)")
    p_pb.add_argument("--list", action="store_true", dest="list_playbooks", help="List available playbooks and stop")
    p_pb.add_argument("--json", action="store_true", help="Print JSON output")
    return p_pb


def _run_playbook(args: argparse.Namespace) -> int:
    from a4b.playbooks import PlaybookError, format_playbook_output

    try:
        if not args.list_playbooks and not args.name:
            print("playbook failed: specify a playbook name or pass --list", file=sys.stderr)
            return 2
        print(
            format_playbook_output(args.name, list_playbooks_flag=args.list_playbooks, as_json=args.json),
            end="",
        )
        return 0
    except PlaybookError as exc:
        print(f"playbook failed: {exc}", file=sys.stderr)
        return 1


COMMANDS: dict[str, CommandSpec] = {
    "playbook": (_add_playbook, _run_playbook),
}
