"""Registry and taxonomy release subcommands (`fetch-registry-index`, `build-registry-release`, `fetch-taxonomy`)."""

from __future__ import annotations

import argparse
import json
import sys

from a4b._cli._common import CommandSpec
from a4b.taxonomy_release import DEFAULT_GITHUB_REPO as TAXONOMY_GITHUB_REPO, TAXONOMY_RELEASE_TAG


def _add_fetch_registry_index(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_fri = sub.add_parser("fetch-registry-index", help="Download a checksum-checked prebuilt registry SQLite index or build locally")
    p_fri.add_argument("--repo", default="Harlan144/Agents4Bio", help="GitHub OWNER/REPO publishing registry releases")
    p_fri.add_argument("--tag", default="registry-index-latest", help="GitHub release tag to fetch from")
    p_fri.add_argument("--no-fallback", action="store_true", help="Fail instead of rebuilding locally if remote fetch fails")
    p_fri.add_argument("--json", action="store_true", help="Print JSON output")
    return p_fri


def _run_fetch_registry_index(args: argparse.Namespace) -> int:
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


def _add_build_registry_release(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_brr = sub.add_parser("build-registry-release", help="Build prebuilt registry_v1.sqlite.gz release bundle")
    p_brr.add_argument("--out-dir", required=True, help="Output folder for the release bundle")
    p_brr.add_argument("--built-at", default=None, help="Optional UTC ISO-8601 build stamp")
    p_brr.add_argument("--build-commit", default=None, help="Optional source commit SHA")
    p_brr.add_argument("--json", action="store_true", help="Print JSON output")
    return p_brr


def _run_build_registry_release(args: argparse.Namespace) -> int:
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


def _add_fetch_taxonomy(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_ft = sub.add_parser("fetch-taxonomy", help="Download and verify the external NCBI Taxonomy dump into the local cache")
    p_ft.add_argument("--repo", default=TAXONOMY_GITHUB_REPO, help="GitHub OWNER/REPO publishing taxonomy releases")
    p_ft.add_argument("--tag", default=TAXONOMY_RELEASE_TAG, help="GitHub release tag to fetch from")
    p_ft.add_argument("--out-dir", default=None, help="Target cache folder outside any git repository (default: user cache)")
    p_ft.add_argument("--force", action="store_true", help="Re-download even if a verified archive is already cached")
    p_ft.add_argument("--json", action="store_true", help="Print JSON output")
    return p_ft


def _run_fetch_taxonomy(args: argparse.Namespace) -> int:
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


COMMANDS: dict[str, CommandSpec] = {
    "fetch-registry-index": (_add_fetch_registry_index, _run_fetch_registry_index),
    "build-registry-release": (_add_build_registry_release, _run_build_registry_release),
    "fetch-taxonomy": (_add_fetch_taxonomy, _run_fetch_taxonomy),
}
