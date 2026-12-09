"""Package registry_v1_taxonomy.jsonl.gz, its .sha256 checksum, and release metadata for GitHub Releases.

    python scripts/build_taxonomy_release.py --source /path/to/registry_v1_taxonomy.jsonl.gz --out-dir /path/to/release

Writes registry_v1_taxonomy.jsonl.gz, registry_v1_taxonomy.jsonl.gz.sha256, and taxonomy_release_meta.json into
--out-dir (refusing symlinks and protected repository folders). By default checks the archive's SHA-256 against
registry/registry_v1_sources.yaml; pass --skip-manifest-check to package a custom build.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from a4b.taxonomy_release import (
    DEFAULT_GITHUB_REPO,
    TAXONOMY_RELEASE_TAG,
    TaxonomyReleaseError,
    build_taxonomy_release_bundle,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--source", required=True, help="Path to registry_v1_taxonomy.jsonl.gz")
    parser.add_argument("--out-dir", required=True, help="Output folder outside protected repository paths")
    parser.add_argument("--github-repo", default=DEFAULT_GITHUB_REPO, help="GitHub OWNER/REPO for download URLs")
    parser.add_argument("--release-tag", default=TAXONOMY_RELEASE_TAG, help="GitHub release tag (default: taxonomy-latest)")
    parser.add_argument("--built-at", default=None, help="Optional UTC ISO-8601 build stamp")
    parser.add_argument("--build-commit", default=None, help="Optional source commit SHA")
    parser.add_argument("--skip-manifest-check", action="store_true", help="Do not verify against registry/registry_v1_sources.yaml")
    parser.add_argument("--json", action="store_true", help="Print JSON summary")
    args = parser.parse_args(argv)
    try:
        result = build_taxonomy_release_bundle(
            args.source,
            args.out_dir,
            github_repo=args.github_repo,
            release_tag=args.release_tag,
            built_at=args.built_at,
            build_commit=args.build_commit,
            check_manifest=not args.skip_manifest_check,
        )
    except (TaxonomyReleaseError, OSError, RuntimeError) as exc:
        print(f"build_taxonomy_release failed: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"packaged {result['archive_path']} ({result['terms']} terms, "
            f"{result['bytes']} bytes, sha256={result['sha256']})"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
