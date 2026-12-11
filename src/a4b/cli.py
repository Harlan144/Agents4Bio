"""Command-line interface (`a4b`) for contributor agents and containerized HPC runners.

Subcommand parsers and handlers live in domain-grouped modules under `a4b._cli/`.
This entry point preserves backwards-compatible symbol re-exports and propagates
attribute patches (e.g. pytest monkeypatch) to owning submodules.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import types
from typing import Any

from a4b import check_paper, paper_check_v02
from a4b._cli import _common as _cli_common
from a4b._cli import check as _cli_check
from a4b._cli import compiler as _cli_compiler
from a4b._cli import curate as _cli_curate
from a4b._cli import data_tables as _cli_data_tables
from a4b._cli import datasets as _cli_datasets
from a4b._cli import desk as _cli_desk
from a4b._cli import lookup as _cli_lookup
from a4b._cli import playbook as _cli_playbook
from a4b._cli import registry as _cli_registry
from a4b._cli import review as _cli_review
from a4b._cli import site as _cli_site
from a4b._cli import term_proposals as _cli_term_proposals
from a4b._cli._common import (
    FETCH_FIGURES_HELP,
    NOT_A_0_2_PHENOTYPE_ID,
    CommandSpec,
    _listed_curies,
    _review_paper_dir,
)
from a4b._cli.lookup import (
    _annotate_phenotype_ids,
    _format_compact_hit,
    _lookup_cmd,
    _matched_synonym,
    _parse_batch_query,
    _resolve_lookup_queries,
)
from a4b._common import (
    DATASETS_PACKAGES,
    INSTALL_DATASETS_HINT,
    LAYERS,
    MissingDatasetsDependencyError,
    import_datasets_module,
)
from a4b.ast_guard import lint_adapter_ast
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
    render_sets,
    search,
    search_from_file,
    upstream_notes,
)
from a4b.registry import Registry
from a4b.schema_v02 import id_pattern
from a4b.taxonomy_release import DEFAULT_GITHUB_REPO as TAXONOMY_GITHUB_REPO, TAXONOMY_RELEASE_TAG
from a4b.verify import generate_verification_pack

_SUBMODULES: tuple[types.ModuleType, ...] = (
    _cli_common,
    _cli_lookup,
    _cli_datasets,
    _cli_check,
    _cli_compiler,
    _cli_site,
    _cli_curate,
    _cli_desk,
    _cli_data_tables,
    _cli_review,
    _cli_registry,
    _cli_playbook,
    _cli_term_proposals,
)

# Preserve historical `a4b --help` subcommand ordering; any newly added module commands append after.
_COMMAND_ORDER: tuple[str, ...] = (
    "lookup",
    "lookup-taxon",
    "peek-file",
    "lint-ast",
    "check-paper",
    "sentence-locator",
    "check-dataset",
    "parse-dataset",
    "model-dataset",
    "run-dataset",
    "make-verify",
    "compile",
    "question-view",
    "ot-build-tables",
    "compile-edges",
    "ot-materialize-views",
    "ot-export-open-core-views",
    "disease-query",
    "disease-view",
    "build-site",
    "diseases",
    "sync-diseases",
    "export-site-data",
    "build-map-sqlite",
    "find-papers",
    "fetch-figures",
    "next",
    "beat",
    "release",
    "ingest-table",
    "check-data",
    "recompute-data",
    "reproduce-data",
    "review-sample",
    "check-review",
    "review-template",
    "submit",
    "compare-blind",
    "fetch-registry-index",
    "build-registry-release",
    "fetch-taxonomy",
    "prep-paper",
    "playbook",
    "suggest-term",
)


def _collect_commands() -> dict[str, CommandSpec]:
    commands: dict[str, CommandSpec] = {}
    for mod in _SUBMODULES:
        for cmd_name, spec in getattr(mod, "COMMANDS", {}).items():
            commands[cmd_name] = spec
    return commands


_COMMANDS = _collect_commands()
_HANDLERS = {cmd_name: run_fn for cmd_name, (_, run_fn) in _COMMANDS.items()}


def _build_symbol_modules() -> dict[str, tuple[types.ModuleType, ...]]:
    owners: dict[str, list[types.ModuleType]] = {}
    for mod in _SUBMODULES:
        for name in mod.__dict__:
            if name == "COMMANDS" or (name.startswith("__") and name.endswith("__")):
                continue
            owners.setdefault(name, []).append(mod)
    return {name: tuple(mods) for name, mods in owners.items()}


_SYMBOL_MODULES = _build_symbol_modules()


class _CliFacadeModule(types.ModuleType):
    """Propagate facade attribute patches (e.g. pytest monkeypatch) to owning submodules."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        for mod in _SYMBOL_MODULES.get(name, ()):
            setattr(mod, name, value)

    def __delattr__(self, name: str) -> None:
        super().__delattr__(name)
        for mod in _SYMBOL_MODULES.get(name, ()):
            if hasattr(mod, name):
                delattr(mod, name)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="a4b", description="Agents for Biology (a4b) verification toolkit")
    sub = parser.add_subparsers(dest="cmd", required=True)
    ordered = [c for c in _COMMAND_ORDER if c in _COMMANDS] + [c for c in _COMMANDS if c not in _COMMAND_ORDER]
    for cmd_name in ordered:
        register_fn, _ = _COMMANDS[cmd_name]
        register_fn(sub)
    return parser


def _dispatch(args: argparse.Namespace) -> int:
    handler = _HANDLERS.get(args.cmd)
    if handler is None:
        return 1
    return handler(args)


def main(argv: list[str] | None = None) -> int:
    if os.name == "nt":
        print("native Windows is not supported yet; use WSL2, see docs/JOIN.md", file=sys.stderr)
        return 2
    argv = sys.argv[1:] if argv is None else list(argv)
    # Parsed by a4b.check_paper itself: exit 0 means passed there, so wrong usage and --help exit 3, not argparse's 2 and 0.
    if argv[:1] == ["check-paper"]:
        return _cli_check.run_check_paper_early(argv[1:])
    if argv[:1] == ["fetch-figures"]:
        return _cli_curate.run_fetch_figures_early(argv[1:])
    if argv[:1] == ["prep-paper"]:
        return _cli_curate.run_prep_paper_early(argv[1:])

    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        return _dispatch(args)
    except MissingDatasetsDependencyError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ModuleNotFoundError as exc:
        package = (exc.name or "").split(".")[0]
        if package not in DATASETS_PACKAGES:
            raise
        print(f"a4b {args.cmd} requires optional dataset dependency {package!r}. "
              f"Install dataset dependencies with: {INSTALL_DATASETS_HINT} (error was: {exc})", file=sys.stderr)
        return 2


_self_mod = sys.modules.get(__name__)
if _self_mod is not None and isinstance(_self_mod, types.ModuleType):
    _self_mod.__class__ = _CliFacadeModule


if __name__ == "__main__":
    sys.exit(main())
