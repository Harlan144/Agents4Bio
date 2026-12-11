"""Site export, disease list, and map SQLite release subcommands."""

from __future__ import annotations

import argparse
import json
import sys

from a4b._cli._common import CommandSpec, _listed_curies
from a4b._common import import_datasets_module


def _add_build_site(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_bs = sub.add_parser("build-site", help="Write the static preview site (one page per disease) to a local folder")
    p_bs.add_argument("disease_ids", nargs="*", help="disease CURIEs; default: the listed diseases")
    p_bs.add_argument("--papers-root", required=True, help="folder holding paper entries (paper.yaml and its files)")
    p_bs.add_argument("--views-dir", required=True, help="folder written by compile-edges")
    p_bs.add_argument("--out-dir", required=True)
    p_bs.add_argument("--include-share-alike", action="store_true", help="Add a labelled block of share-alike rows")
    p_bs.add_argument("--catalogue", default=None, help="CSV or parquet of papers; builds the Papers page")
    return p_bs


def _run_build_site(args: argparse.Namespace) -> int:
    site = import_datasets_module("a4b.site", "a4b build-site")
    summary = site.build_site(args.disease_ids or _listed_curies(), args.papers_root, args.views_dir, args.out_dir,
                              include_share_alike=args.include_share_alike, catalogue=args.catalogue)
    print(json.dumps(summary, indent=2))
    return 0


def _add_diseases(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ls = sub.add_parser("diseases", help="Print the validated disease list (imports/open_targets_open_core/diseases.txt)")
    p_ls.add_argument("--root", default=".", help="repository root")
    p_ls.add_argument("--curie", action="store_true", help="print CURIEs (MONDO:0000000) instead of folder IDs")
    return p_ls


def _run_diseases(args: argparse.Namespace) -> int:
    from a4b import diseases as disease_list

    load = disease_list.load_disease_curies if args.curie else disease_list.load_disease_folders
    try:
        print("\n".join(load(args.root)))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _add_sync_diseases(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_sd = sub.add_parser("sync-diseases", help="Select disease views from papers/ claims map and optionally update diseases.txt")
    p_sd.add_argument("--root", default=".", help="repository root")
    p_sd.add_argument("--papers-root", default=None, help="papers directory (default: <root>/papers)")
    p_sd.add_argument("--min-papers", type=int, default=2, help="minimum distinct papers in claims map (default: 2)")
    p_sd.add_argument("--max-diseases", type=int, default=25, help="maximum disease views to keep (default: 25)")
    p_sd.add_argument("--no-keep-existing", action="store_true", help="select purely by claims-map paper count")
    p_sd.add_argument("--write", action="store_true", help="verify view folders exist and write generated diseases.txt")
    p_sd.add_argument("--only-folders", action="store_true", help="print selected folder IDs one per line")
    p_sd.add_argument("--json", action="store_true", help="print JSON summary")
    return p_sd


def _run_sync_diseases(args: argparse.Namespace) -> int:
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


def _add_export_site_data(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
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
    return p_ex


def _run_export_site_data(args: argparse.Namespace) -> int:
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


def _add_build_map_sqlite(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ms = sub.add_parser("build-map-sqlite", help="Build a4b_map.sqlite release bundle from exported site data")
    p_ms.add_argument("--export-dir", required=True, help="folder written by export-site-data")
    p_ms.add_argument("--release-dir", required=True, help="output folder for a4b_map.sqlite and release metadata")
    p_ms.add_argument("--papers-root", default=None, help="optional papers folder to enrich paper DOI/PMID/method claims")
    p_ms.add_argument("--github-repo", default="Harlan144/Agents4Bio", help="GitHub OWNER/REPO for release download URL")
    p_ms.add_argument("--release-tag", default="map-latest", help="GitHub release tag for a4b_map.sqlite")
    p_ms.add_argument("--built-at", default=None, help="optional UTC ISO timestamp override")
    p_ms.add_argument("--build-commit", default=None, help="optional git commit SHA override")
    return p_ms


def _run_build_map_sqlite(args: argparse.Namespace) -> int:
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


def _add_freeze_quests(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_fq = sub.add_parser(
        "freeze-quests",
        help="Freeze newly completed active quests into the immutable completion ledger",
    )
    p_fq.add_argument("--papers-root", default="papers", help="folder holding paper entries (default: papers)")
    p_fq.add_argument("--quests-file", default=None, help="optional path to quests.yaml")
    p_fq.add_argument("--completions-file", default=None, help="optional path to quest_completions.yaml")
    p_fq.add_argument("--cache-dir", default=None, help="Optional content-addressed directory for cached validated entries")
    p_fq.add_argument("--json", action="store_true", help="print JSON summary")
    return p_fq


def _run_freeze_quests(args: argparse.Namespace) -> int:
    from a4b.quests import QuestError

    site = import_datasets_module("a4b.site", "a4b freeze-quests")
    try:
        summary = site.freeze_quests(
            args.papers_root,
            cache_dir=args.cache_dir,
            quests_path=args.quests_file,
            completions_path=args.completions_file,
        )
    except (QuestError, FileNotFoundError, ValueError) as exc:
        print(f"freeze-quests failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(summary, indent=2))
    elif summary["frozen_now"]:
        print(f"froze {len(summary['frozen_now'])} quest(s): {', '.join(summary['frozen_now'])}")
    else:
        print(f"no newly completed quests ({summary['total_frozen']} frozen in ledger)")
    return 0


COMMANDS: dict[str, CommandSpec] = {
    "build-site": (_add_build_site, _run_build_site),
    "diseases": (_add_diseases, _run_diseases),
    "sync-diseases": (_add_sync_diseases, _run_sync_diseases),
    "export-site-data": (_add_export_site_data, _run_export_site_data),
    "build-map-sqlite": (_add_build_map_sqlite, _run_build_map_sqlite),
    "freeze-quests": (_add_freeze_quests, _run_freeze_quests),
}
