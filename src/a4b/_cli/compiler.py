"""Compilation, Open Targets edges/views, and disease query/view subcommands."""

from __future__ import annotations

import argparse
import json

from a4b._cli._common import CommandSpec
from a4b._common import LAYERS, import_datasets_module


def _add_compile(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_cm = sub.add_parser("compile", help="Compile Git YAML + Parquet vectors into SQLite database")
    p_cm.add_argument("--vectors-dir", required=True)
    p_cm.add_argument("--out-db", default="compiled/a4b.sqlite")
    p_cm.add_argument("--include-examples", action="store_true", help="Also compile the synthetic demo under examples/")
    return p_cm


def _run_compile(args: argparse.Namespace) -> int:
    compiler = import_datasets_module("a4b.compiler", "a4b compile")
    summary = compiler.compile_map(args.vectors_dir, args.out_db, include_examples=args.include_examples)
    print(json.dumps(summary, indent=2))
    return 0


def _add_question_view(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_qv = sub.add_parser("question-view", help="Render compiled Question & Sensitivity View")
    p_qv.add_argument("--db", default="compiled/a4b.sqlite")
    p_qv.add_argument("--gene", default=None)
    return p_qv


def _run_question_view(args: argparse.Namespace) -> int:
    compiler = import_datasets_module("a4b.compiler", "a4b question-view")
    print(compiler.render_question_view(args.db, target_feature_id=args.gene))
    return 0


def _add_ot_build_tables(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ot = sub.add_parser("ot-build-tables", help="Build assertions/evidence/levels Parquet tables from a fetched Open Targets slice")
    p_ot.add_argument("raw_dir")
    p_ot.add_argument("--out-dir", required=True)
    p_ot.add_argument("--release", default=None, help="Optional quarterly release string to validate/record")
    p_ot.add_argument("--chembl-crosswalk", default=None, help="Optional ChEMBL->ChEBI TSV/JSON crosswalk")
    p_ot.add_argument("--exclude-sources", nargs="*", default=None, help="Disallowed sources to exclude and record")
    p_ot.add_argument(
        "--include-restricted-sources",
        action="store_true",
        help="Include sources in the restricted licence layer (excluded by default)",
    )
    return p_ot


def _run_ot_build_tables(args: argparse.Namespace) -> int:
    imports = import_datasets_module("a4b.imports", "a4b ot-build-tables")
    print(json.dumps(
        imports.build_open_targets_tables(
            args.raw_dir,
            args.out_dir,
            chembl_to_chebi=args.chembl_crosswalk,
            disallowed_sources=args.exclude_sources,
            include_restricted_sources=args.include_restricted_sources,
            release_override=args.release,
        ),
        indent=2,
    ))
    return 0


def _add_compile_edges(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ce = sub.add_parser("compile-edges", help="Write one edges view per licence layer from the imported tables")
    p_ce.add_argument("--tables-dir", required=True)
    p_ce.add_argument("--out-dir", required=True)
    p_ce.add_argument("--contributed", nargs="*", default=[], help="Parquet files of the project's own rows, assertions layout")
    p_ce.add_argument("--combine", nargs="+", choices=LAYERS, default=None,
                      help="Also write edges_combined.sqlite from these layers, labelled with the most restrictive")
    return p_ce


def _run_compile_edges(args: argparse.Namespace) -> int:
    compiler = import_datasets_module("a4b.compiler", "a4b compile-edges")
    print(json.dumps(compiler.compile_edge_views(args.tables_dir, args.out_dir, args.contributed, args.combine),
                     indent=2))
    return 0


def _add_ot_materialize_views(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_mv_ot = sub.add_parser(
        "ot-materialize-views",
        help="Materialize ephemeral edges_open_core.sqlite from plain-text open-core Open Targets JSON views",
    )
    p_mv_ot.add_argument("src_dirs", nargs="+", help="one or more stored views folders")
    p_mv_ot.add_argument("--out-dir", required=True)
    return p_mv_ot


def _run_ot_materialize_views(args: argparse.Namespace) -> int:
    compiler = import_datasets_module("a4b.compiler", "a4b ot-materialize-views")
    print(json.dumps(compiler.materialize_open_core_views(args.src_dirs, args.out_dir), indent=2))
    return 0


def _add_ot_export_open_core_views(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ev_ot = sub.add_parser(
        "ot-export-open-core-views",
        help="Export strictly open_core rows from edges_open_core.sqlite to plain-text JSON views",
    )
    p_ev_ot.add_argument("--views-dir", required=True)
    p_ev_ot.add_argument("--out-dir", required=True)
    p_ev_ot.add_argument("--disease-id", required=True)
    p_ev_ot.add_argument("--release", required=True)
    return p_ev_ot


def _run_ot_export_open_core_views(args: argparse.Namespace) -> int:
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


def _add_disease_query(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_dq = sub.add_parser("disease-query", help="Genes, drugs and expression for one disease from one edges view")
    p_dq.add_argument("disease_id")
    p_dq.add_argument("--views-dir", required=True)
    p_dq.add_argument("--layer", default="open_core", choices=LAYERS + ("combined",))
    p_dq.add_argument("--drug", default=None, help="Filter drugs by ChEBI or ChEMBL ID")
    p_dq.add_argument("--top", type=int, default=10, help="genes to print")
    p_dq.add_argument("--json", action="store_true")
    return p_dq


def _run_disease_query(args: argparse.Namespace) -> int:
    compiler = import_datasets_module("a4b.compiler", "a4b disease-query")
    result = compiler.disease_query(args.views_dir, args.disease_id, layer=args.layer, drug_id=args.drug)
    print(json.dumps(result, indent=2) if args.json else compiler.render_disease_query(result, n_genes=args.top))
    return 0


def _add_disease_view(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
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
    return p_dv


def _run_disease_view(args: argparse.Namespace) -> int:
    dv = import_datasets_module("a4b.disease_view", "a4b disease-view")
    result = dv.disease_view(
        args.disease_id, args.papers_root, args.views_dir, layer=args.layer,
        vectors_dir=args.vectors_dir, preregistered_n_tests=args.preregistered_n_tests,
    )
    print(json.dumps(result, indent=2, default=str) if args.json else dv.render_disease_view(result, n_genes=args.top))
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "compile": (_add_compile, _run_compile),
    "question-view": (_add_question_view, _run_question_view),
    "ot-build-tables": (_add_ot_build_tables, _run_ot_build_tables),
    "compile-edges": (_add_compile_edges, _run_compile_edges),
    "ot-materialize-views": (_add_ot_materialize_views, _run_ot_materialize_views),
    "ot-export-open-core-views": (_add_ot_export_open_core_views, _run_ot_export_open_core_views),
    "disease-query": (_add_disease_query, _run_disease_query),
    "disease-view": (_add_disease_view, _run_disease_view),
}
