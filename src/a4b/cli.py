"""Command-line interface (`a4b`) for contributor agents and containerized HPC runners."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from a4b import check_paper, paper_check_v02
from a4b._common import (
    DATASETS_PACKAGES, INSTALL_DATASETS_HINT, LAYERS, MissingDatasetsDependencyError, import_datasets_module,
)
from a4b.ast_guard import lint_adapter_ast
from a4b.figures import FigureError, FigureRefused, fetch_figures
from a4b.paper_check_v02 import _Parser
from a4b.paper_search import (ACCESS_FILTERS, DEFAULT_STALE_DRAFT_HOURS, MAX_LIMIT, ORDERS, UPSTREAM_REPO, SearchError,
                              load_sets, published_preprints_note, render, render_from_file, render_sets, search,
                              search_from_file, upstream_notes)
from a4b.registry import Registry
from a4b.schema_v02 import id_pattern
from a4b.taxonomy_release import DEFAULT_GITHUB_REPO as TAXONOMY_GITHUB_REPO, TAXONOMY_RELEASE_TAG
from a4b.verify import generate_verification_pack

FETCH_FIGURES_HELP = "Download the figure images of an open-access paper into a folder outside any repository"
NOT_A_0_2_PHENOTYPE_ID = "not_a_format_0_2_phenotype_id"


def _listed_curies() -> list[str]:
    from a4b.diseases import load_disease_curies

    return load_disease_curies(".")


def main(argv: list[str] | None = None) -> int:
    if os.name == "nt":
        print("native Windows is not supported yet; use WSL2, see docs/JOIN.md", file=sys.stderr)
        return 2
    argv = sys.argv[1:] if argv is None else list(argv)
    # Parsed by a4b.check_paper itself: exit 0 means passed there, so wrong usage and --help exit 3, not argparse's 2 and 0.
    if argv[:1] == ["check-paper"]:
        return check_paper.main(argv[1:])
    if argv[:1] == ["fetch-figures"]:
        p_ff = _Parser(
            prog="a4b fetch-figures", description=FETCH_FIGURES_HELP,
            epilog="Exit codes: 0 fetched, 1 refused (not in the PMC Open Access Subset, or --out inside a git "
                   "repository), 3 wrong usage or --help, 4 the fetch failed.")
        p_ff.add_argument("pmcid", help="PMC followed by digits")
        p_ff.add_argument("--out", required=True, help="folder for the image files; must be outside any git repository")
        args = p_ff.parse_args(argv[1:])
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
    if argv[:1] == ["prep-paper"]:
        from a4b.prep_paper import cli_main

        return cli_main(argv[1:])

    parser = argparse.ArgumentParser(prog="a4b", description="Agents for Biology (a4b) verification toolkit")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_lu = sub.add_parser("lookup", help="Fuzzy-search canonical Registry IDs")
    p_lu.add_argument("queries", nargs="*", help="term to search (or multiple queries / '-' for stdin with --batch)")
    p_lu.add_argument("--taxon", default=None)
    p_lu.add_argument("--kind", default=None,
                      help="return only terms of this registry type (gene, chemical, disease, anatomy, cell_type, "
                           "phenotype, assay, ...; an unknown one is refused with the full list); --limit then counts "
                           "terms of that type alone. A gene, a transcript and a protein are all found with gene; "
                           "organisms are found with lookup-taxon")
    p_lu.add_argument("--limit", type=int, default=None,
                      help="maximum candidates per query (default: 10, or 3 with --compact)")
    p_lu.add_argument("--batch", action="store_true",
                      help="look up multiple queries from positional arguments or stdin (one per line) using a "
                           "single registry load; supports optional kind:term prefixes")
    p_lu.add_argument("--compact", action="store_true",
                      help="print concise '<id> | <type> | <name>' lines (default limit 3) and omit phenotype IDs "
                           "refused by format 0.2")
    p_lu.add_argument("--taxonomy-dir", default=None, help="folder holding registry_v1_taxonomy.jsonl.gz (or A4B_TAXONOMY_DIR)")

    p_lt = sub.add_parser("lookup-taxon", help="Find an organism by NCBI Taxonomy ID, name or synonym")
    p_lt.add_argument("query")
    p_lt.add_argument("--limit", type=int, default=10)
    p_lt.add_argument("--taxonomy-dir", default=None, help="folder holding registry_v1_taxonomy.jsonl.gz (or A4B_TAXONOMY_DIR)")
    p_lt.add_argument(
        "--online",
        action="store_true",
        help="fall back to NCBI E-utilities over HTTPS when local/cached taxonomy has no match (off by default)",
    )

    p_pk = sub.add_parser("peek-file", help="Inspect a staged local file's headers, SHA256, and 10-row sample preview")
    p_pk.add_argument("filepath")

    p_ast = sub.add_parser("lint-ast", help="Run Stage-1 Python AST hygiene guard on parse.py")
    p_ast.add_argument("parse_py")

    sub.add_parser(
        "check-paper",
        help=f"Check a paper entry in format {check_paper.NEWEST}: format, identifiers, quotes against the paper, marks",
    )

    p_sl = sub.add_parser(
        "sentence-locator",
        help="Print the sentence_sha256 and short_anchor of one sentence of a paper, read from standard input",
    )
    p_sl.add_argument("pmcid")
    p_sl.add_argument("--text", type=Path, default=None, help="the paper's text, as a file; used instead of a fetch")

    p_cd = sub.add_parser(
        "check-dataset",
        help="Validate dataset schemas, AST, and SHA256 (static by default; pass --i-wrote-this-adapter or --inside-container to execute parse.py)",
    )
    p_cd.add_argument("dataset_dir")
    p_cd.add_argument("--input-dir", default=None)
    p_cd.add_argument("--static-only", action="store_true", help="Run only static schema, AST, and SHA256 checks (default)")
    p_cd.add_argument("--i-wrote-this-adapter", action="store_true", help="Execute your own local parse.py outside a container")
    p_cd.add_argument("--inside-container", action="store_true", help="Set by isolated Apptainer/Docker worker")

    p_pd = sub.add_parser(
        "parse-dataset",
        help="Step 1 (untrusted): run parse.py and write samples/matrix Parquet plus tables_record.json",
    )
    p_pd.add_argument("dataset_dir")
    p_pd.add_argument("--input-dir", default=None)
    p_pd.add_argument("--tables-dir", required=True)
    p_pd.add_argument("--i-wrote-this-adapter", action="store_true", help="Execute your own local parse.py outside a container")
    p_pd.add_argument("--inside-container", action="store_true", help="Set by isolated Apptainer/Docker worker")

    p_md = sub.add_parser(
        "model-dataset",
        help="Step 2 (trusted): validate step-1 tables, run checks and m0/m1/m2 models; never imports parse.py",
    )
    p_md.add_argument("dataset_dir")
    p_md.add_argument("--tables-dir", required=True)
    p_md.add_argument("--out-dir", required=True)

    p_rd = sub.add_parser("run-dataset", help="Run step 1 then step 2: m0/m1/m2 house models and float32 Parquet vectors")
    p_rd.add_argument("dataset_dir")
    p_rd.add_argument("--input-dir", default=None)
    p_rd.add_argument("--out-dir", required=True)
    p_rd.add_argument("--i-wrote-this-adapter", action="store_true", help="Execute your own local parse.py outside a container")
    p_rd.add_argument("--inside-container", action="store_true", help="Set by isolated Apptainer/Docker worker")

    p_mv = sub.add_parser("make-verify", help="Generate asymmetric decoy-seeded verification bundle from a staging directory")
    p_mv.add_argument("staging_paper_dir")
    p_mv.add_argument("--allow-public-demo", action="store_true")

    p_cm = sub.add_parser("compile", help="Compile Git YAML + Parquet vectors into SQLite database")
    p_cm.add_argument("--vectors-dir", required=True)
    p_cm.add_argument("--out-db", default="compiled/a4b.sqlite")
    p_cm.add_argument("--include-examples", action="store_true", help="Also compile the synthetic demo under examples/")

    p_qv = sub.add_parser("question-view", help="Render compiled Question & Sensitivity View")
    p_qv.add_argument("--db", default="compiled/a4b.sqlite")
    p_qv.add_argument("--gene", default=None)

    p_ot = sub.add_parser("ot-build-tables", help="Build assertions/evidence/levels Parquet tables from a fetched Open Targets slice")
    p_ot.add_argument("raw_dir")
    p_ot.add_argument("--out-dir", required=True)

    p_ce = sub.add_parser("compile-edges", help="Write one edges view per licence layer from the imported tables")
    p_ce.add_argument("--tables-dir", required=True)
    p_ce.add_argument("--out-dir", required=True)
    p_ce.add_argument("--contributed", nargs="*", default=[], help="Parquet files of the project's own rows, assertions layout")
    p_ce.add_argument("--combine", nargs="+", choices=LAYERS, default=None,
                      help="Also write edges_combined.sqlite from these layers, labelled with the most restrictive")

    p_mv_ot = sub.add_parser(
        "ot-materialize-views",
        help="Materialize ephemeral edges_open_core.sqlite from plain-text open-core Open Targets JSON views",
    )
    p_mv_ot.add_argument("src_dirs", nargs="+", help="one or more stored views folders")
    p_mv_ot.add_argument("--out-dir", required=True)

    p_ev_ot = sub.add_parser(
        "ot-export-open-core-views",
        help="Export strictly open_core rows from edges_open_core.sqlite to plain-text JSON views",
    )
    p_ev_ot.add_argument("--views-dir", required=True)
    p_ev_ot.add_argument("--out-dir", required=True)
    p_ev_ot.add_argument("--disease-id", required=True)
    p_ev_ot.add_argument("--release", required=True)

    p_dq = sub.add_parser("disease-query", help="Genes, drugs and expression for one disease from one edges view")
    p_dq.add_argument("disease_id")
    p_dq.add_argument("--views-dir", required=True)
    p_dq.add_argument("--layer", default="open_core", choices=LAYERS + ("combined",))
    p_dq.add_argument("--top", type=int, default=10, help="genes to print")
    p_dq.add_argument("--json", action="store_true")

    p_dv = sub.add_parser("disease-view", help="Five-part disease view: paper claims linked by rule to one edges view")
    p_dv.add_argument("disease_id")
    p_dv.add_argument("--papers-root", required=True, help="folder holding paper entries (paper.yaml and its files)")
    p_dv.add_argument("--views-dir", required=True, help="folder written by compile-edges")
    p_dv.add_argument("--vectors-dir", default=None, help="optional folder of recomputed contrast Parquet vectors and receipt.json")
    p_dv.add_argument(
        "--preregistered-n-tests", type=int, default=None,
        help="optional caller-specified Bonferroni test count for unpinned contrasts (cannot override a pinned contrast)",
    )
    p_dv.add_argument("--layer", default="open_core", choices=LAYERS + ("combined",))
    p_dv.add_argument("--top", type=int, default=10, help="associated genes to print besides those with linked claims")
    p_dv.add_argument("--json", action="store_true")

    p_bs = sub.add_parser("build-site", help="Write the static preview site (one page per disease) to a local folder")
    p_bs.add_argument("disease_ids", nargs="*", help="disease CURIEs; default: the listed diseases")
    p_bs.add_argument("--papers-root", required=True, help="folder holding paper entries (paper.yaml and its files)")
    p_bs.add_argument("--views-dir", required=True, help="folder written by compile-edges")
    p_bs.add_argument("--out-dir", required=True)
    p_bs.add_argument("--include-share-alike", action="store_true", help="Add a labelled block of share-alike rows")
    p_bs.add_argument("--catalogue", default=None, help="CSV or parquet of papers; builds the Papers page")

    p_ls = sub.add_parser("diseases", help="Print the validated disease list (imports/open_targets_open_core/diseases.txt)")
    p_ls.add_argument("--root", default=".", help="repository root")
    p_ls.add_argument("--curie", action="store_true", help="print CURIEs (MONDO:0000000) instead of folder IDs")

    p_sd = sub.add_parser("sync-diseases", help="Select disease views from papers/ claims map and optionally update diseases.txt")
    p_sd.add_argument("--root", default=".", help="repository root")
    p_sd.add_argument("--papers-root", default=None, help="papers directory (default: <root>/papers)")
    p_sd.add_argument("--min-papers", type=int, default=2, help="minimum distinct papers in claims map (default: 2)")
    p_sd.add_argument("--max-diseases", type=int, default=25, help="maximum disease views to keep (default: 25)")
    p_sd.add_argument("--no-keep-existing", action="store_true", help="select purely by claims-map paper count")
    p_sd.add_argument("--write", action="store_true", help="verify view folders exist and write generated diseases.txt")
    p_sd.add_argument("--only-folders", action="store_true", help="print selected folder IDs one per line")
    p_sd.add_argument("--json", action="store_true", help="print JSON summary")

    p_ex = sub.add_parser("export-site-data", help="Write the checked page data for each disease as JSON")
    p_ex.add_argument("disease_ids", nargs="*", help="disease CURIEs; default: the listed diseases")
    p_ex.add_argument("--papers-root", required=True, help="folder holding paper entries (paper.yaml and its files)")
    p_ex.add_argument("--views-dir", required=True, help="folder written by compile-edges")
    p_ex.add_argument("--out-dir", required=True)
    p_ex.add_argument("--include-share-alike", action="store_true", help="Add share-alike rows, each marked")
    p_ex.add_argument("--release-dir", default=None, help="Optional output folder for a4b_map.sqlite release bundle")
    p_ex.add_argument("--github-repo", default="Harlan144/Agents4Bio", help="GitHub OWNER/REPO for release download URL")
    p_ex.add_argument("--release-tag", default="map-latest", help="GitHub release tag for a4b_map.sqlite")
    p_ex.add_argument("--cache-dir", default=None, help="Optional content-addressed directory for cached validated entries")

    p_ms = sub.add_parser("build-map-sqlite", help="Build a4b_map.sqlite release bundle from exported site data")
    p_ms.add_argument("--export-dir", required=True, help="folder written by export-site-data")
    p_ms.add_argument("--release-dir", required=True, help="output folder for a4b_map.sqlite and release metadata")
    p_ms.add_argument("--papers-root", default=None, help="optional papers folder to enrich paper DOI/PMID/method claims")
    p_ms.add_argument("--github-repo", default="Harlan144/Agents4Bio", help="GitHub OWNER/REPO for release download URL")
    p_ms.add_argument("--release-tag", default="map-latest", help="GitHub release tag for a4b_map.sqlite")
    p_ms.add_argument("--built-at", default=None, help="optional UTC ISO timestamp override")
    p_ms.add_argument("--build-commit", default=None, help="optional git commit SHA override")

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

    sub.add_parser("fetch-figures", help=FETCH_FIGURES_HELP)

    p_nx = sub.add_parser("next", help="Ask the desk for a paper to work on; falls back to find-papers")
    p_nx.add_argument("--set", default="starter", metavar="NAME", help="priority set to draw from (default starter)")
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
    p_bt = sub.add_parser("beat", help="Extend a desk lease; run it at your own steps")
    p_bt.add_argument("lease_id")
    p_bt.add_argument("--pr", type=int, default=None, help="your pull request number, as a hint")
    p_rl = sub.add_parser("release", help="Give a desk lease back")
    p_rl.add_argument("lease_id")
    p_rl.add_argument("--reason", choices=["done", "blocked", "declined"], default=None)

    p_it = sub.add_parser(
        "ingest-table",
        help="Run Stage 1 declarative table ingest (CSV/TSV/XLSX) and emit canonical SHA-256 fingerprints",
    )
    p_it.add_argument("spec_yaml", help="YAML file containing a declarative Stage 1 table_spec")
    p_it.add_argument("input_file", help="Local table file (.csv, .tsv, .txt, .xlsx, .gz, .zip)")
    p_it.add_argument("--claim-evidence", default=None, help="Optional YAML file listing claim_evidence[] rows")
    p_it.add_argument("--out", default=None, help="Optional path to write the resulting table record YAML")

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

    p_rcd = sub.add_parser(
        "recompute-data",
        help="Recompute data.yaml from the Europe PMC copy of the authors' files (prints JSON)",
    )
    p_rcd.add_argument("paper_dir", help="Directory containing data.yaml")
    p_rcd.add_argument("--holder-id", type=int, required=True, help="Numeric GitHub user ID bound into holder_proof")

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

    p_rs = sub.add_parser("review-sample", help="List the claims you must check in another contributor's paper entry")
    p_rs.add_argument("paper", help="Paper folder or PMCID")
    p_rs.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the reviewer")
    p_rs.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")

    p_ckr = sub.add_parser("check-review", help="Validate a reviews/<login>.yaml file; exits 1 on any problem")
    p_ckr.add_argument("review_file", help="Review file inside papers/<prefix>/<PMCID>/reviews/")

    p_rt = sub.add_parser("review-template", help="Write a review skeleton with the claim ids you must check")
    p_rt.add_argument("paper", help="Paper folder or PMCID")
    p_rt.add_argument("--reviewer", required=True, help="GitHub login of the reviewer")
    p_rt.add_argument("--reviewer-id", type=int, required=True, help="Numeric GitHub user ID of the reviewer")
    p_rt.add_argument(
        "--model",
        required=True,
        help="Model name (ask the person running you if your tool does not tell you; do not write 'undisclosed' or a guess)",
    )
    p_rt.add_argument("--papers-root", default="papers", help="folder holding paper entries (used when PAPER is a PMCID)")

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

    p_cb = sub.add_parser("compare-blind", help="Compare primary claims.yaml against a blind second-pass claims.yaml")
    p_cb.add_argument("primary_claims_path", help="Path to primary claims.yaml")
    p_cb.add_argument("blind_claims_path", help="Path to blind second-pass claims.yaml")
    p_cb.add_argument("--json", action="store_true", help="Print JSON output")

    p_fri = sub.add_parser("fetch-registry-index", help="Download a checksum-checked prebuilt registry SQLite index or build locally")
    p_fri.add_argument("--repo", default="Harlan144/Agents4Bio", help="GitHub OWNER/REPO publishing registry releases")
    p_fri.add_argument("--tag", default="registry-index-latest", help="GitHub release tag to fetch from")
    p_fri.add_argument("--no-fallback", action="store_true", help="Fail instead of rebuilding locally if remote fetch fails")
    p_fri.add_argument("--json", action="store_true", help="Print JSON output")

    p_brr = sub.add_parser("build-registry-release", help="Build prebuilt registry_v1.sqlite.gz release bundle")
    p_brr.add_argument("--out-dir", required=True, help="Output folder for the release bundle")
    p_brr.add_argument("--built-at", default=None, help="Optional UTC ISO-8601 build stamp")
    p_brr.add_argument("--build-commit", default=None, help="Optional source commit SHA")
    p_brr.add_argument("--json", action="store_true", help="Print JSON output")

    p_ft = sub.add_parser("fetch-taxonomy", help="Download and verify the external NCBI Taxonomy dump into the local cache")
    p_ft.add_argument("--repo", default=TAXONOMY_GITHUB_REPO, help="GitHub OWNER/REPO publishing taxonomy releases")
    p_ft.add_argument("--tag", default=TAXONOMY_RELEASE_TAG, help="GitHub release tag to fetch from")
    p_ft.add_argument("--out-dir", default=None, help="Target cache folder outside any git repository (default: user cache)")
    p_ft.add_argument("--force", action="store_true", help="Re-download even if a verified archive is already cached")
    p_ft.add_argument("--json", action="store_true", help="Print JSON output")

    sub.add_parser(
        "prep-paper",
        help="Stage paper text, sentence hashes, figures, supplements, and starter drafts outside any git repository",
    )

    p_pb = sub.add_parser("playbook", help="Print a mode-specific playbook with commit SHA and SDK version check")
    p_pb.add_argument("name", nargs="?", default=None, help="Playbook name (curate, review, rerun, format-0.4-quickref)")
    p_pb.add_argument("--list", action="store_true", dest="list_playbooks", help="List available playbooks and stop")
    p_pb.add_argument("--json", action="store_true", help="Print JSON output")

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


def _review_paper_dir(paper: str, papers_root: str) -> Path:
    if re.fullmatch(r"PMC[0-9]{1,12}", paper):
        return Path(papers_root) / paper[:7] / paper
    return Path(paper)


def _annotate_phenotype_ids(hits: list[dict], pattern: str) -> list[dict]:
    msg = (f"format 0.2 takes only an id matching {pattern} for a phenotype; "
           "take such a term or write the label with no id")
    return [{**h, NOT_A_0_2_PHENOTYPE_ID: msg}
            if h["type"] == "phenotype" and not re.search(pattern, h["id"]) else h for h in hits]


def _matched_synonym(hit: dict, query: str) -> str | None:
    name = str(hit.get("name", ""))
    name_low = name.strip().lower()
    explicit = hit.get("matched_synonym")
    if explicit:
        ms = str(explicit).strip()
        return ms if ms and ms.lower() != name_low else None
    q = query.strip().lower()
    if not q:
        return None
    tid_low = str(hit.get("id", "")).strip().lower()
    if q == tid_low or q == name_low:
        return None
    syns = [str(s) for s in hit.get("synonyms", []) if isinstance(s, str) and str(s).strip()]
    for syn in syns:
        if syn.lower() == q and syn.lower() != name_low:
            return syn
    if name_low.startswith(q) or tid_low.startswith(q):
        return None
    prefix_matches = [s for s in syns if s.lower().startswith(q) and s.lower() != name_low]
    if prefix_matches:
        return min(prefix_matches, key=lambda s: (len(s), s.lower()))
    if q in name_low or q in tid_low:
        return None
    sub_matches = [s for s in syns if q in s.lower() and s.lower() != name_low]
    if sub_matches:
        return min(sub_matches, key=lambda s: (len(s), s.lower()))
    return None


def _format_compact_hit(hit: dict, query: str) -> str:
    line = f"{hit['id']} | {hit['type']} | {hit['name']}"
    matched = _matched_synonym(hit, query)
    if matched:
        line += f" | matched: {matched}"
    return line


def _parse_batch_query(raw_q: str, default_kind: str | None, valid_kinds: set[str]) -> tuple[str | None, str]:
    if ":" in raw_q:
        prefix, rest = raw_q.split(":", 1)
        if prefix in valid_kinds:
            return prefix, rest.strip()
    return default_kind, raw_q


def _resolve_lookup_queries(args: argparse.Namespace) -> list[str]:
    if not args.batch:
        if len(args.queries) != 1:
            raise ValueError("a4b lookup requires exactly one query unless --batch is set")
        return [args.queries[0]]
    if not args.queries or args.queries == ["-"]:
        queries = [line.strip() for line in sys.stdin if line.strip()]
    else:
        queries = [q.strip() for q in args.queries if q.strip()]
    if not queries:
        raise ValueError("a4b lookup --batch requires at least one non-empty query")
    return queries


def _lookup_cmd(args: argparse.Namespace) -> int:
    limit = args.limit if args.limit is not None else (3 if args.compact else 10)
    if limit < 1:
        print("a4b lookup --limit must be at least 1", file=sys.stderr)
        return 2
    try:
        queries = _resolve_lookup_queries(args)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2

    reg = Registry.load(taxonomy_dir=args.taxonomy_dir)
    pattern = id_pattern("phenotype")

    if args.batch:
        valid_kinds_list = reg.term_types()
        valid_kinds = set(valid_kinds_list)
        if args.kind == "taxon":
            print("kind cannot be taxon; organisms are found with lookup-taxon", file=sys.stderr)
            return 2
        if args.kind is not None and args.kind not in valid_kinds:
            print(f"kind must be one of {', '.join(valid_kinds_list)}, got {args.kind!r}", file=sys.stderr)
            return 2
        query_specs = [(raw_q, *_parse_batch_query(raw_q, args.kind, valid_kinds)) for raw_q in queries]
    else:
        query_specs = [(queries[0], args.kind, queries[0])]

    batch_results: list[dict] = []
    for raw_q, effective_kind, term in query_specs:
        fetch_limit = max(limit * 4, 25) if args.compact and effective_kind in (None, "phenotype") else limit
        try:
            hits = reg.lookup(term, taxon=args.taxon, limit=fetch_limit, kind=effective_kind)
        except ValueError as e:
            print(e, file=sys.stderr)
            return 2
        hits = _annotate_phenotype_ids(hits, pattern)
        if args.compact:
            valid_hits = [h for h in hits if NOT_A_0_2_PHENOTYPE_ID not in h][:limit]
            if args.batch:
                print(f"# {raw_q}")
            if not valid_hits:
                print("(no matches)")
            else:
                for h in valid_hits:
                    print(_format_compact_hit(h, term))
        elif args.batch:
            batch_results.append({"query": raw_q, "kind": effective_kind, "hits": hits})
        else:
            print(json.dumps(hits, indent=2))
            return 0

    if args.batch and not args.compact:
        print(json.dumps(batch_results, indent=2))
    return 0


def _dispatch(args: argparse.Namespace) -> int:
    if args.cmd == "lookup":
        return _lookup_cmd(args)

    if args.cmd == "lookup-taxon":
        from a4b.taxonomy_release import (
            TaxonomyOnlineError,
            TaxonomyReleaseError,
            lookup_taxon_online,
            open_cached_taxonomy_db,
        )

        use_explicit_tax = args.taxonomy_dir is not None or bool(os.environ.get("A4B_TAXONOMY_DIR", "").strip())
        tax_db = None
        if use_explicit_tax:
            reg = Registry.load(taxonomy_dir=args.taxonomy_dir)
        else:
            try:
                tax_db = open_cached_taxonomy_db()
            except TaxonomyReleaseError as exc:
                print(f"lookup-taxon failed: {exc}", file=sys.stderr)
                return 2
            reg = Registry.load(taxonomy_db=tax_db) if tax_db is not None else Registry.load()
        try:
            if not args.online:
                print(json.dumps(reg.lookup_taxon(args.query, limit=args.limit), indent=2))
                return 0
            hits = reg.lookup_taxon(args.query, limit=args.limit, emit_notices=False)
            if hits or not args.query.strip():
                for n in hits.notices:
                    print(n, file=sys.stderr)
                print(json.dumps(hits, indent=2))
                return 0
            try:
                online_hits = lookup_taxon_online(args.query, limit=args.limit)
            except TaxonomyOnlineError as exc:
                print(f"lookup-taxon --online failed: {exc}", file=sys.stderr)
                return 2
            if not online_hits:
                for n in hits.notices:
                    print(n, file=sys.stderr)
            print(json.dumps(online_hits, indent=2))
            return 0
        finally:
            if tax_db is not None:
                tax_db.close()

    if args.cmd == "peek-file":
        sdk = import_datasets_module("a4b.sdk", "a4b peek-file")
        print(json.dumps(sdk.peek_local_file(args.filepath), indent=2))
        return 0

    if args.cmd == "lint-ast":
        errs = lint_adapter_ast(Path(args.parse_py))
        if errs:
            print(json.dumps({"passed": False, "errors": errs}, indent=2))
            return 1
        print(json.dumps({"passed": True, "errors": []}, indent=2))
        return 0

    if args.cmd == "sentence-locator":
        return paper_check_v02.print_sentence_locator(args.pmcid, args.text)

    if args.cmd == "check-dataset":
        checker = import_datasets_module("a4b.checker", "a4b check-dataset")
        exec_ok = (args.i_wrote_this_adapter or args.inside_container) and not args.static_only
        res, _ = checker.check_dataset_dir(
            args.dataset_dir, input_dir=args.input_dir, execute_untrusted=exec_ok, static_only=args.static_only
        )
        print(json.dumps(res.__dict__, indent=2))
        return 0 if res.passed else 1

    if args.cmd == "parse-dataset":
        checker = import_datasets_module("a4b.checker", "a4b parse-dataset")
        exec_ok = args.i_wrote_this_adapter or args.inside_container
        record = checker.parse_dataset_to_tables(
            args.dataset_dir, args.tables_dir, input_dir=args.input_dir, execute_untrusted=exec_ok
        )
        print(json.dumps(record, indent=2))
        return 0

    if args.cmd == "model-dataset":
        checker = import_datasets_module("a4b.checker", "a4b model-dataset")
        models = import_datasets_module("a4b.models", "a4b model-dataset")
        receipt = models.run_models_from_tables(
            args.dataset_dir, args.tables_dir, args.out_dir, checker.hash_tables(args.tables_dir)
        )
        print(json.dumps(receipt, indent=2))
        return 0

    if args.cmd == "run-dataset":
        models = import_datasets_module("a4b.models", "a4b run-dataset")
        exec_ok = args.i_wrote_this_adapter or args.inside_container
        receipt = models.run_dataset_models(
            args.dataset_dir, out_dir=args.out_dir, input_dir=args.input_dir, execute_untrusted=exec_ok
        )
        print(json.dumps(receipt, indent=2))
        return 0

    if args.cmd == "make-verify":
        bundle, _ = generate_verification_pack(args.staging_paper_dir, allow_public_demo=args.allow_public_demo)
        print(json.dumps(bundle, indent=2))
        return 0

    if args.cmd == "compile":
        compiler = import_datasets_module("a4b.compiler", "a4b compile")
        summary = compiler.compile_map(args.vectors_dir, args.out_db, include_examples=args.include_examples)
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "question-view":
        compiler = import_datasets_module("a4b.compiler", "a4b question-view")
        print(compiler.render_question_view(args.db, target_feature_id=args.gene))
        return 0

    if args.cmd == "ot-build-tables":
        imports = import_datasets_module("a4b.imports", "a4b ot-build-tables")
        print(json.dumps(imports.build_open_targets_tables(args.raw_dir, args.out_dir), indent=2))
        return 0

    if args.cmd == "compile-edges":
        compiler = import_datasets_module("a4b.compiler", "a4b compile-edges")
        print(json.dumps(compiler.compile_edge_views(args.tables_dir, args.out_dir, args.contributed, args.combine),
                         indent=2))
        return 0

    if args.cmd == "ot-materialize-views":
        compiler = import_datasets_module("a4b.compiler", "a4b ot-materialize-views")
        print(json.dumps(compiler.materialize_open_core_views(args.src_dirs, args.out_dir), indent=2))
        return 0

    if args.cmd == "ot-export-open-core-views":
        compiler = import_datasets_module("a4b.compiler", "a4b ot-export-open-core-views")
        print(json.dumps(
            compiler.export_open_core_views(
                args.views_dir,
                args.out_dir,
                disease_id=args.disease_id,
                release=args.release,
            ),
            indent=2,
        ))
        return 0

    if args.cmd == "disease-query":
        compiler = import_datasets_module("a4b.compiler", "a4b disease-query")
        result = compiler.disease_query(args.views_dir, args.disease_id, layer=args.layer)
        print(json.dumps(result, indent=2) if args.json else compiler.render_disease_query(result, n_genes=args.top))
        return 0

    if args.cmd == "disease-view":
        dv = import_datasets_module("a4b.disease_view", "a4b disease-view")
        result = dv.disease_view(
            args.disease_id, args.papers_root, args.views_dir, layer=args.layer,
            vectors_dir=args.vectors_dir, preregistered_n_tests=args.preregistered_n_tests,
        )
        print(json.dumps(result, indent=2, default=str) if args.json else dv.render_disease_view(result, n_genes=args.top))
        return 0

    if args.cmd == "diseases":
        from a4b import diseases as disease_list

        load = disease_list.load_disease_curies if args.curie else disease_list.load_disease_folders
        try:
            print("\n".join(load(args.root)))
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.cmd == "sync-diseases":
        from a4b import diseases as disease_list

        try:
            result = disease_list.select_target_diseases(
                args.root,
                min_papers=args.min_papers,
                max_diseases=args.max_diseases,
                keep_existing=not args.no_keep_existing,
                papers_root=args.papers_root,
                allow_unlisted=args.write,
            )
            if args.write:
                list_path = disease_list.write_diseases_txt(args.root, result["selected"])
                result["written_to"] = str(list_path)
        except (ValueError, FileNotFoundError) as exc:
            print(f"sync-diseases failed: {exc}", file=sys.stderr)
            return 1
        if result.get("cut"):
            print(
                f"sync-diseases: {len(result['cut'])} qualifying candidate(s) cut by --max-diseases={args.max_diseases}: "
                + ", ".join(result["cut"]),
                file=sys.stderr,
            )
        if args.only_folders:
            print("\n".join(result["selected"]))
        elif args.json:
            print(json.dumps(result, indent=2))
        else:
            added_str = ", ".join(result["added"]) if result["added"] else "none"
            print(f"selected {len(result['selected'])} disease view(s): {', '.join(result['selected'])} (added: {added_str})")
        return 0

    if args.cmd == "export-site-data":
        site = import_datasets_module("a4b.site", "a4b export-site-data")
        summary = site.export_site_data(
            args.disease_ids or _listed_curies(),
            args.papers_root,
            args.views_dir,
            args.out_dir,
            include_share_alike=args.include_share_alike,
            release_dir=args.release_dir,
            github_repo=args.github_repo,
            release_tag=args.release_tag,
            cache_dir=args.cache_dir,
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "build-map-sqlite":
        from a4b.map_sqlite import build_map_sqlite_release

        summary = build_map_sqlite_release(
            args.export_dir,
            args.release_dir,
            papers_root=args.papers_root,
            built_at=args.built_at,
            build_commit=args.build_commit,
            github_repo=args.github_repo,
            release_tag=args.release_tag,
        )
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "build-site":
        site = import_datasets_module("a4b.site", "a4b build-site")
        summary = site.build_site(args.disease_ids or _listed_curies(), args.papers_root, args.views_dir, args.out_dir,
                                  include_share_alike=args.include_share_alike, catalogue=args.catalogue)
        print(json.dumps(summary, indent=2))
        return 0

    if args.cmd == "find-papers":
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
            render_from_file(result) if result.get("mode") == "from_file" else render(result)
        )
        print(output)
        return 0

    if args.cmd in ("next", "beat", "release"):
        from a4b import desk_client

        if args.cmd == "next":
            fb_argv = ["find-papers", "--set", args.set, "--papers-root", args.papers_root]
            if getattr(args, "json", False):
                fb_argv.append("--json")
            return desk_client.next_paper(args, lambda: main(fb_argv))
        return getattr(desk_client, args.cmd)(args)

    if args.cmd == "ingest-table":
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

    if args.cmd == "check-data":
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

    if args.cmd == "recompute-data":
        from a4b.data_tables import recompute_data_dir

        res = recompute_data_dir(args.paper_dir, args.holder_id)
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "ok" else 1

    if args.cmd == "reproduce-data":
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

    if args.cmd == "review-sample":
        from a4b.reviews import ReviewError, sample_claims

        shown = ("subject", "predicate", "object", "direction", "significance", "claim_type", "asserted_strength",
                 "comparison", "context_id", "reported_stats", "notes", "claim_kind", "method", "task", "comparator",
                 "comparison_outcome", "metrics", "evaluation_split", "data")
        try:
            claims = sample_claims(_review_paper_dir(args.paper, args.papers_root), args.reviewer_id)
        except ReviewError as exc:
            print(f"review-sample failed: {exc}", file=sys.stderr)
            return 1
        for c in claims:
            print(c["claim_id"])
            print("  " + json.dumps({k: c[k] for k in shown if k in c}, separators=(",", ":")))
        return 0

    if args.cmd == "check-review":
        from a4b.reviews import check_review

        review = Path(args.review_file)
        problems = check_review(review.resolve().parent.parent, review)
        for p in problems:
            print(f"ERROR   {p}")
        print("RESULT: passed" if not problems else f"RESULT: refused ({len(problems)} problem(s))")
        return 1 if problems else 0

    if args.cmd == "review-template":
        import datetime

        import yaml as _yaml
        from a4b.claims_hash import claims_content_sha256
        from a4b.reviews import MAX_CLAIMS_YAML_BYTES, ReviewError, _load_yaml, claim_ids_of, data_evidence, review_task

        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", args.reviewer):
            print(f"review-template failed: --reviewer {args.reviewer!r} is not a valid GitHub login", file=sys.stderr)
            return 1
        pdir = _review_paper_dir(args.paper, args.papers_root)
        out = pdir / "reviews" / (args.reviewer.lower() + ".yaml")
        try:
            raw, doc = _load_yaml(pdir / "claims.yaml", MAX_CLAIMS_YAML_BYTES)
            backed = data_evidence(pdir, set(claim_ids_of(doc)))
            sample = [c["claim_id"] for c in review_task(pdir.resolve().name, args.reviewer_id, doc["claims"])]
        except ReviewError as exc:
            print(f"review-template failed: {exc}", file=sys.stderr)
            return 1
        if out.exists() or out.is_symlink():
            print(f"review-template failed: {out} already exists; it is never overwritten", file=sys.stderr)
            return 1
        skeleton = {
            "schema_version": "review-0.1",
            "paper_id": pdir.resolve().name,
            "claims_sha256": hashlib.sha256(raw).hexdigest(),
            "claims_content_sha256": claims_content_sha256(raw),
            "provenance": {"reviewer": args.reviewer, "reviewer_id": args.reviewer_id, "model": args.model,
                           "reviewed_at": datetime.date.today().isoformat()},
            "verdicts": [{"claim_id": c, "verdict": "TODO", **({"data_supports": "TODO"} if c in backed else {})}
                         for c in sample],
        }
        out.parent.mkdir(exist_ok=True)
        header = ("# Replace each TODO with agrees, different_form, conflicts or cannot_check.\n"
                  "# agrees, different_form, conflicts: add quote and where. conflicts, cannot_check: add note.\n"
                  "# different_form may add overclaim: true, with a note.\n"
                  "# open_question: verify the paper itself poses the question as open (author-stated, not inferred).\n"
                  "# data_supports (claims with a table): yes, no or unclear; no and unclear need a note.\n")
        out.write_text(header + _yaml.safe_dump(skeleton, sort_keys=False), encoding="utf-8")
        print(out)
        return 0

    if args.cmd == "submit":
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

    if args.cmd == "compare-blind":
        from a4b.blind_pass import BlindPassError, compare_claims_files, render_comparison

        try:
            result = compare_claims_files(Path(args.primary_claims_path), Path(args.blind_claims_path))
        except BlindPassError as exc:
            print(f"compare-blind failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(result, indent=2, default=str, allow_nan=False) if args.json else render_comparison(result))
        return 0

    if args.cmd == "fetch-registry-index":
        import http.client
        from a4b.registry_release import RegistryReleaseError, download_registry_index

        try:
            result = download_registry_index(
                github_repo=args.repo,
                release_tag=args.tag,
                fallback_build=not args.no_fallback,
            )
        except (RegistryReleaseError, http.client.HTTPException, OSError, RuntimeError) as exc:
            print(f"fetch-registry-index failed: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"registry index {result['status']}: {result['index_path']}")
        return 0

    if args.cmd == "build-registry-release":
        from a4b.registry_release import RegistryReleaseError, build_registry_release_bundle

        try:
            result = build_registry_release_bundle(
                args.out_dir,
                built_at=args.built_at,
                build_commit=args.build_commit,
            )
        except (RegistryReleaseError, OSError, RuntimeError) as exc:
            print(f"build-registry-release failed: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"built {result['archive_path']} ({result['gz_size_bytes']} bytes, sha256={result['gz_sha256']})")
        return 0

    if args.cmd == "fetch-taxonomy":
        import http.client
        from a4b.taxonomy_release import TaxonomyReleaseError, download_taxonomy

        try:
            result = download_taxonomy(
                out_dir=args.out_dir,
                github_repo=args.repo,
                release_tag=args.tag,
                force=args.force,
            )
        except (TaxonomyReleaseError, http.client.HTTPException, OSError, RuntimeError) as exc:
            print(f"fetch-taxonomy failed: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print(f"taxonomy {result['status']}: {result['taxonomy_path']}")
        return 0

    if args.cmd == "playbook":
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

    return 1


if __name__ == "__main__":
    sys.exit(main())
