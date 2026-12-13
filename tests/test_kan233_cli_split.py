"""KAN-233: verify modular split of src/a4b/cli.py preserves behavior, monkeypatches, and light-install isolation."""

from __future__ import annotations

import importlib
import os
from pathlib import Path
import re
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
CLI_FILE = SRC_DIR / "a4b" / "cli.py"
CLI_PKG_DIR = SRC_DIR / "a4b" / "_cli"

if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b import cli  # noqa: E402
from a4b._common import DATASETS_PACKAGES  # noqa: E402


EXPECTED_SUBMODULES: tuple[str, ...] = (
    "_common",
    "lookup",
    "datasets",
    "check",
    "compiler",
    "site",
    "curate",
    "desk",
    "data_tables",
    "review",
    "registry",
    "playbook",
    "term_proposals",
)

EXPECTED_COMMAND_GROUPS: dict[str, tuple[str, ...]] = {
    "lookup": ("lookup", "lookup-taxon"),
    "datasets": (
        "peek-file",
        "lint-ast",
        "check-dataset",
        "parse-dataset",
        "model-dataset",
        "run-dataset",
        "fetch-dataset-member",
        "route-c-fetch",
        "check-route-c",
    ),
    "check": ("check-paper", "sentence-locator", "sentence-hash", "make-verify", "compare-blind", "handback-summary", "ground-claims"),
    "compiler": (
        "compile",
        "question-view",
        "ot-build-tables",
        "compile-edges",
        "ot-materialize-views",
        "ot-export-open-core-views",
        "disease-query",
        "disease-view",
    ),
    "site": ("build-site", "diseases", "sync-diseases", "export-site-data", "build-map-sqlite", "freeze-quests"),
    "curate": ("find-papers", "fetch-figures", "submit", "prep-paper"),
    "desk": ("next", "beat", "release"),
    "data_tables": ("ingest-table", "check-data", "recompute-data", "reproduce-data"),
    "review": (
        "review-sample",
        "check-review",
        "review-template",
        "confirm-sample",
        "confirm-template",
        "check-confirmation",
        "confirm-claim",
    ),
    "registry": ("fetch-registry-index", "build-registry-release", "fetch-taxonomy"),
    "playbook": ("playbook",),
    "term_proposals": ("suggest-term",),
}

# Pinned verbatim against origin/main (a83f8d78) before splitting src/a4b/cli.py.
PINNED_COMMAND_ORDER: tuple[str, ...] = (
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

APPENDED_MODULE_COMMANDS: tuple[str, ...] = (
    "fetch-dataset-member",
    "route-c-fetch",
    "check-route-c",
    "sentence-hash",
    "handback-summary",
)
ALL_EXPECTED_COMMAND_ORDER: tuple[str, ...] = PINNED_COMMAND_ORDER + APPENDED_MODULE_COMMANDS

PINNED_HELP_EXPECTATIONS: dict[str, tuple[int, tuple[str, ...]]] = {
    "lookup": (0, ("--taxon", "--kind", "--limit", "--batch", "--compact", "--taxonomy-dir")),
    "lookup-taxon": (0, ("query", "--limit", "--taxonomy-dir", "--online")),
    "peek-file": (0, ("filepath",)),
    "lint-ast": (0, ("parse_py",)),
    "check-paper": (3, ("paper_dir", "--text", "--no-fetch", "--verify-licence", "--json", "--verifications-dir")),
    "sentence-locator": (0, ("pmcid", "--text", "--canonical", "--no-canonical")),
    "sentence-hash": (0, ()),
    "check-dataset": (0, ("dataset_dir", "--input-dir", "--static-only", "--i-wrote-this-adapter", "--inside-container")),
    "parse-dataset": (0, ("dataset_dir", "--input-dir", "--tables-dir", "--i-wrote-this-adapter", "--inside-container")),
    "model-dataset": (0, ("dataset_dir", "--tables-dir", "--out-dir")),
    "run-dataset": (0, ("dataset_dir", "--input-dir", "--out-dir", "--i-wrote-this-adapter", "--inside-container")),
    "make-verify": (0, ("staging_paper_dir", "--allow-public-demo")),
    "compile": (0, ("--vectors-dir", "--out-db", "--include-examples")),
    "question-view": (0, ("--db", "--gene")),
    "ot-build-tables": (0, ("raw_dir", "--out-dir")),
    "compile-edges": (0, ("--tables-dir", "--out-dir", "--contributed", "--combine")),
    "ot-materialize-views": (0, ("src_dirs", "--out-dir")),
    "ot-export-open-core-views": (0, ("--views-dir", "--out-dir", "--disease-id", "--release")),
    "disease-query": (0, ("disease_id", "--views-dir", "--layer", "--top", "--json")),
    "disease-view": (0, ("disease_id", "--papers-root", "--views-dir", "--vectors-dir", "--preregistered-n-tests", "--layer", "--top", "--json")),
    "build-site": (0, ("disease_ids", "--papers-root", "--views-dir", "--out-dir", "--include-share-alike", "--catalogue")),
    "diseases": (0, ("--root", "--curie")),
    "sync-diseases": (0, ("--root", "--papers-root", "--min-papers", "--max-diseases", "--no-keep-existing", "--write", "--only-folders", "--json")),
    "export-site-data": (0, ("disease_ids", "--papers-root", "--views-dir", "--out-dir", "--include-share-alike", "--release-dir", "--github-repo", "--release-tag", "--cache-dir")),
    "build-map-sqlite": (0, ("--export-dir", "--release-dir", "--papers-root", "--github-repo", "--release-tag", "--built-at", "--build-commit")),
    "find-papers": (0, ("--set", "--list-sets", "--from-file", "--limit", "--access", "--papers-root", "--order", "--seed", "--offline", "--stale-draft-hours", "--include-preprints", "--json")),
    "fetch-figures": (3, ("pmcid", "--out")),
    "next": (0, ("--set", "--paper", "--review", "--rerun", "--no-auto-review", "--auto-review-threshold", "--login", "--papers-root", "--json")),
    "beat": (0, ("lease_id", "--pr")),
    "release": (0, ("lease_id", "--reason")),
    "ingest-table": (0, ("spec_yaml", "input_file", "--claim-evidence", "--out")),
    "check-data": (0, ("paper_dir", "--verify-sources", "--json")),
    "recompute-data": (0, ("paper_dir", "--holder-id")),
    "reproduce-data": (0, ("paper_dir", "--contributor", "--contributor-id", "--agent", "--model", "--table-file", "--fetch", "--dry-run")),
    "review-sample": (0, ("paper", "--reviewer-id", "--papers-root")),
    "check-review": (0, ("review_file",)),
    "review-template": (0, ("paper", "--reviewer", "--reviewer-id", "--model", "--papers-root")),
    "submit": (0, ("--paper", "--papers-root", "--agent", "--model", "--base", "--title", "--draft", "--ready", "--skip-check", "--text", "--verify-licence", "--no-update-branch", "--dry-run", "--repo", "--json")),
    "compare-blind": (0, ("primary_claims_path", "blind_claims_path", "--json")),
    "fetch-registry-index": (0, ("--repo", "--tag", "--no-fallback", "--json")),
    "build-registry-release": (0, ("--out-dir", "--built-at", "--build-commit", "--json")),
    "fetch-taxonomy": (0, ("--repo", "--tag", "--out-dir", "--force", "--json")),
    "prep-paper": (3, ("pmcid", "--out", "--papers-root", "--repo", "--skip-pr-check", "--write-paper-yaml", "--json")),
    "playbook": (0, ("--list", "--json")),
    "suggest-term": (
        0,
        (
            "--from-paper",
            "--proposals",
            "--pmcid",
            "--kind",
            "--label",
            "--proposal-type",
            "--candidate-id",
            "--uri",
            "--taxon",
            "--reason",
            "--quote",
            "--sentence-sha256",
            "--short-anchor",
            "--access-status",
            "--repo",
            "--dry-run",
            "--print-url",
            "--comment-if-exists",
            "--force-reopen",
            "--offline-force",
            "--no-cache",
            "--json",
        ),
    ),
    "handback-summary": (0, ("--papers-root", "--json")),
    "fetch-dataset-member": (
        0,
        ("--dataset-dir", "--input-dir", "--local-name", "--url", "--member", "--out", "--sha256", "--max-bytes"),
    ),
    "route-c-fetch": (
        0,
        ("dataset_dir", "--input-dir", "--tables-dir", "--out-dir", "--resource-path", "--max-bytes", "--timeout", "--json"),
    ),
    "check-route-c": (
        0,
        ("dataset_dir", "--input-dir", "--resource-path", "--static-only", "--out-dir", "--json"),
    ),
}


def test_cli_module_decomposition_and_packaging() -> None:
    assert (CLI_PKG_DIR / "__init__.py").is_file()
    for name in EXPECTED_SUBMODULES:
        assert (CLI_PKG_DIR / f"{name}.py").is_file(), f"missing src/a4b/_cli/{name}.py"

    facade_lines = CLI_FILE.read_text(encoding="utf-8").splitlines()
    assert len(facade_lines) < 260, f"src/a4b/cli.py should be a thin facade, got {len(facade_lines)} lines"

    from setuptools import find_packages

    pkgs = find_packages(where=str(SRC_DIR))
    assert "a4b._cli" in pkgs

    seen_cmds: set[str] = set()
    for mod_name, expected_cmds in EXPECTED_COMMAND_GROUPS.items():
        mod = importlib.import_module(f"a4b._cli.{mod_name}")
        cmds = getattr(mod, "COMMANDS")
        assert tuple(cmds) == expected_cmds
        for cmd in expected_cmds:
            assert cmd in cli._COMMANDS
            assert cmd in cli._HANDLERS
            assert cli._COMMANDS[cmd] == cmds[cmd]
            seen_cmds.add(cmd)

    assert seen_cmds == set(ALL_EXPECTED_COMMAND_ORDER) | {
        "ground-claims",
        "freeze-quests",
        "confirm-sample",
        "confirm-template",
        "check-confirmation",
        "confirm-claim",
    }
    assert set(cli._COMMANDS) == seen_cmds


def test_cli_facade_reexports_all_expected_symbols() -> None:
    required_attrs = (
        "argparse",
        "hashlib",
        "json",
        "os",
        "Path",
        "re",
        "sys",
        "check_paper",
        "paper_check_v02",
        "DATASETS_PACKAGES",
        "INSTALL_DATASETS_HINT",
        "LAYERS",
        "MissingDatasetsDependencyError",
        "import_datasets_module",
        "lint_adapter_ast",
        "FigureError",
        "FigureRefused",
        "fetch_figures",
        "_Parser",
        "ACCESS_FILTERS",
        "DEFAULT_STALE_DRAFT_HOURS",
        "MAX_LIMIT",
        "ORDERS",
        "UPSTREAM_REPO",
        "SearchError",
        "load_sets",
        "published_preprints_note",
        "render",
        "render_from_file",
        "render_sets",
        "search",
        "search_from_file",
        "upstream_notes",
        "Registry",
        "id_pattern",
        "TAXONOMY_GITHUB_REPO",
        "TAXONOMY_RELEASE_TAG",
        "generate_verification_pack",
        "FETCH_FIGURES_HELP",
        "NOT_A_0_2_PHENOTYPE_ID",
        "_listed_curies",
        "_review_paper_dir",
        "_annotate_phenotype_ids",
        "_matched_synonym",
        "_format_compact_hit",
        "_parse_batch_query",
        "_resolve_lookup_queries",
        "_lookup_cmd",
        "_dispatch",
        "main",
    )
    for attr in required_attrs:
        assert hasattr(cli, attr), f"missing attribute {attr!r} on a4b.cli"

    assert cli.main.__module__ == "a4b.cli"
    assert cli._dispatch.__module__ == "a4b.cli"
    assert cli._listed_curies.__module__ == "a4b._cli._common"
    assert cli._review_paper_dir.__module__ == "a4b._cli._common"
    assert cli._lookup_cmd.__module__ == "a4b._cli.lookup"


def test_cli_facade_monkeypatch_propagates_and_restores(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    common_mod = importlib.import_module("a4b._cli._common")
    lookup_mod = importlib.import_module("a4b._cli.lookup")
    curate_mod = importlib.import_module("a4b._cli.curate")
    check_mod = importlib.import_module("a4b._cli.check")
    site_mod = importlib.import_module("a4b._cli.site")
    review_mod = importlib.import_module("a4b._cli.review")

    orig_registry = cli.Registry
    orig_search = cli.search
    orig_render = cli.render
    orig_upstream_notes = cli.upstream_notes
    orig_pub_note = cli.published_preprints_note
    orig_listed_curies = cli._listed_curies
    orig_review_dir = cli._review_paper_dir
    orig_fetch_figures = cli.fetch_figures

    class FakeRegistry:
        @classmethod
        def load(cls, **kwargs: Any) -> "FakeRegistry":
            return cls()

        def lookup(self, term: str, **kwargs: Any) -> list[dict[str, Any]]:
            return [{"id": "HGNC:1", "type": "gene", "name": f"fake:{term}", "synonyms": []}]

    monkeypatch.setattr(cli, "Registry", FakeRegistry)
    assert lookup_mod.Registry is FakeRegistry
    assert cli.main(["lookup", "TP53"]) == 0
    assert '"fake:TP53"' in capsys.readouterr().out

    seen_lookup_args: list[Any] = []
    monkeypatch.setattr(cli, "_lookup_cmd", lambda args: seen_lookup_args.append(args.queries) or 7)
    assert cli.main(["lookup", "BRCA1"]) == 7
    assert seen_lookup_args == [["BRCA1"]]

    monkeypatch.setattr(cli, "search", lambda *a, **k: {"upstream": {}, "mode": "search"})
    monkeypatch.setattr(cli, "upstream_notes", lambda u: [])
    monkeypatch.setattr(cli, "published_preprints_note", lambda r: None)
    monkeypatch.setattr(cli, "render", lambda r: "FAKE_TABLE")
    assert curate_mod.search is cli.search
    assert curate_mod.render is cli.render
    assert cli.main(["find-papers", "fake", "--offline"]) == 0
    assert capsys.readouterr().out.strip() == "FAKE_TABLE"

    monkeypatch.setattr(cli, "fetch_figures", lambda pmcid, out: {"pmcid": pmcid, "out": out, "licence_permits_reuse": True})
    assert curate_mod.fetch_figures is cli.fetch_figures
    assert cli.main(["fetch-figures", "PMC1234567", "--out", "/nonexistent/outside"]) == 0
    assert '"PMC1234567"' in capsys.readouterr().out

    fake_check_paper = SimpleNamespace(NEWEST="0.4", main=lambda argv: 42 if argv == ["dummy"] else 3)
    monkeypatch.setattr(cli, "check_paper", fake_check_paper)
    assert check_mod.check_paper is fake_check_paper
    assert cli.main(["check-paper", "dummy"]) == 42

    monkeypatch.setattr(cli, "_listed_curies", lambda: ["MONDO:0000001"])
    assert common_mod._listed_curies() == ["MONDO:0000001"]
    assert site_mod._listed_curies() == ["MONDO:0000001"]

    monkeypatch.setattr(cli, "_review_paper_dir", lambda p, r: Path("/custom") / p)
    assert common_mod._review_paper_dir("PMC123", "papers") == Path("/custom/PMC123")
    assert review_mod._review_paper_dir("PMC123", "papers") == Path("/custom/PMC123")

    from a4b import desk_client

    seen_fallback: list[list[str]] = []
    monkeypatch.setattr(desk_client, "next_paper", lambda args, fallback: fallback())
    real_cli_main = cli.main
    monkeypatch.setattr(cli, "main", lambda argv: seen_fallback.append(argv) or 0)
    assert real_cli_main(["next", "--set", "starter", "--papers-root", "papers"]) == 0
    assert seen_fallback == [["find-papers", "--set", "starter", "--papers-root", "papers"]]
    assert real_cli_main(["next", "--set", "starter", "--papers-root", "papers", "--json", "--no-auto-review", "--auto-review-threshold", "5"]) == 0
    assert seen_fallback[-1] == ["find-papers", "--set", "starter", "--papers-root", "papers", "--json"]

    monkeypatch.undo()
    assert lookup_mod.Registry is orig_registry
    assert curate_mod.search is orig_search
    assert curate_mod.render is orig_render
    assert curate_mod.upstream_notes is orig_upstream_notes
    assert curate_mod.published_preprints_note is orig_pub_note
    assert curate_mod.fetch_figures is orig_fetch_figures
    assert common_mod._listed_curies is orig_listed_curies
    assert site_mod._listed_curies is orig_listed_curies
    assert common_mod._review_paper_dir is orig_review_dir
    assert review_mod._review_paper_dir is orig_review_dir


def test_cli_facade_delattr_propagates_and_restores(monkeypatch: pytest.MonkeyPatch) -> None:
    common_mod = importlib.import_module("a4b._cli._common")
    lookup_mod = importlib.import_module("a4b._cli.lookup")
    curate_mod = importlib.import_module("a4b._cli.curate")

    orig_const = cli.NOT_A_0_2_PHENOTYPE_ID
    orig_load_sets = cli.load_sets

    with monkeypatch.context() as m:
        m.delattr(cli, "NOT_A_0_2_PHENOTYPE_ID")
        m.delattr(cli, "load_sets")
        assert not hasattr(cli, "NOT_A_0_2_PHENOTYPE_ID")
        assert not hasattr(common_mod, "NOT_A_0_2_PHENOTYPE_ID")
        assert not hasattr(lookup_mod, "NOT_A_0_2_PHENOTYPE_ID")
        assert not hasattr(cli, "load_sets")
        assert not hasattr(curate_mod, "load_sets")

    assert cli.NOT_A_0_2_PHENOTYPE_ID == orig_const
    assert common_mod.NOT_A_0_2_PHENOTYPE_ID == orig_const
    assert lookup_mod.NOT_A_0_2_PHENOTYPE_ID == orig_const
    assert cli.load_sets is orig_load_sets
    assert curate_mod.load_sets is orig_load_sets

    # Submodule-private COMMANDS dicts must not be registered for facade delattr propagation.
    with monkeypatch.context() as m:
        m.setattr(cli, "COMMANDS", {"dummy": None}, raising=False)
    for mod_name in EXPECTED_COMMAND_GROUPS:
        mod = importlib.import_module(f"a4b._cli.{mod_name}")
        assert hasattr(mod, "COMMANDS") and isinstance(mod.COMMANDS, dict)


def test_cli_help_and_unknown_dispatch(capsys: pytest.CaptureFixture[str]) -> None:
    extra_commands = (
        "ground-claims",
        "freeze-quests",
        "confirm-sample",
        "confirm-template",
        "check-confirmation",
        "confirm-claim",
    )
    extra_help = {
        "ground-claims": (0, ("paper_dir", "--text-cache", "--sentences", "--claims", "--out", "--dry-run", "--json")),
        "freeze-quests": (0, ("--papers-root", "--quests-file", "--completions-file", "--cache-dir", "--json")),
        "confirm-sample": (0, ("paper", "--reviewer-id", "--papers-root")),
        "confirm-template": (0, ("paper", "--reviewer", "--reviewer-id", "--model", "--papers-root")),
        "check-confirmation": (0, ("confirmation_file", "--contributor-id", "--json")),
        "confirm-claim": (0, ("paper", "--claim-id", "--reviewer", "--reviewer-id", "--model", "--sentence", "--sentence-stdin", "--sentence-sha256", "--short-anchor", "--status", "--note", "--section", "--contributor-id", "--papers-root", "--json")),
    }
    expected_order = ALL_EXPECTED_COMMAND_ORDER + extra_commands
    all_help = {**PINNED_HELP_EXPECTATIONS, **extra_help}
    assert cli._COMMAND_ORDER == PINNED_COMMAND_ORDER
    assert set(PINNED_HELP_EXPECTATIONS) == set(ALL_EXPECTED_COMMAND_ORDER)

    parser = cli._build_parser()
    sub_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
    assert len(sub_actions) == 1
    assert tuple(sub_actions[0].choices.keys()) == expected_order

    assert cli._dispatch(SimpleNamespace(cmd="no-such-command")) == 1

    with pytest.raises(SystemExit) as exc_top:
        cli.main(["--help"])
    assert exc_top.value.code == 0
    top_out = capsys.readouterr().out
    assert "Agents for Biology (a4b) verification toolkit" in top_out
    assert "{" + ",".join(expected_order) + "}" in top_out
    last_pos = -1
    subcmd_section = top_out.split("positional arguments:", 1)[1]
    for cmd in expected_order:
        m = re.search(rf"(?m)^    {re.escape(cmd)}(?: |\n)", subcmd_section)
        assert m is not None and m.start() > last_pos, f"subcommand {cmd!r} out of pinned order in --help output"
        last_pos = m.start()

    for cmd in expected_order:
        expected_code, expected_tokens = all_help[cmd]
        if cmd == "prep-paper":
            assert cli.main([cmd, "--help"]) == expected_code
        else:
            with pytest.raises(SystemExit) as exc:
                cli.main([cmd, "--help"])
            assert exc.value.code == expected_code, f"{cmd} --help exited with {exc.value.code}"
        captured = capsys.readouterr()
        help_text = captured.out + captured.err
        assert f"usage: a4b {cmd}" in help_text, f"missing usage header for {cmd}"
        for tok in expected_tokens:
            assert tok in help_text, f"missing {tok!r} in `a4b {cmd} --help`"


def test_cli_subprocess_entrypoint_and_exit_codes() -> None:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(SRC_DIR),
        "COLUMNS": "80",
    }

    def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "a4b.cli", *args],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(REPO_ROOT),
            timeout=30,
        )

    top = run_cli("--help")
    assert top.returncode == 0, top.stderr
    assert "{" + ",".join(
        ALL_EXPECTED_COMMAND_ORDER
        + ("ground-claims", "freeze-quests", "confirm-sample", "confirm-template", "check-confirmation", "confirm-claim")
    ) + "}" in top.stdout

    nxt = run_cli("next", "--help")
    assert nxt.returncode == 0, nxt.stderr
    for tok in ("usage: a4b next", "--no-auto-review", "--auto-review-threshold N", "--json"):
        assert tok in nxt.stdout

    for early_cmd in ("check-paper", "fetch-figures", "prep-paper"):
        proc = run_cli(early_cmd, "--help")
        assert proc.returncode == 3, f"{early_cmd} --help returned {proc.returncode}: {proc.stderr}"
        assert f"usage: a4b {early_cmd}" in proc.stdout

    bad = run_cli("no-such-command")
    assert bad.returncode == 2
    assert "invalid choice: 'no-such-command'" in bad.stderr


def test_cli_submodules_import_without_datasets_stack() -> None:
    mods = ["a4b.cli", *(f"a4b._cli.{m}" for m in EXPECTED_SUBMODULES)]
    code = (
        "import importlib, sys\n"
        f"sys.path.insert(0, {str(SRC_DIR)!r})\n"
        f"for pkg in {sorted(DATASETS_PACKAGES)!r}:\n"
        "    sys.modules[pkg] = None\n"
        f"for mod in {mods!r}:\n"
        "    importlib.import_module(mod)\n"
        "print('OK')\n"
    )
    res = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr + res.stdout
    assert res.stdout.strip() == "OK"
