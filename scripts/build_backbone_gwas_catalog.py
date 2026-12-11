#!/usr/bin/env python3
"""Build open_core variant_assertions.parquet & assertions.parquet from NHGRI-EBI GWAS Catalog curated TSVs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import urllib.error

from a4b.backbone_gwas import build_gwas_catalog_tables
from a4b.backbone_pins import download_pinned_https, load_source_pin, validate_sha256_hex


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--associations-tsv", type=Path, required=True, help="Path to GWAS Catalog associations TSV")
    ap.add_argument("--studies-tsv", type=Path, help="Optional path to GWAS Catalog studies TSV")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output folder (must not already hold outputs)")
    ap.add_argument("--max-p-value", type=float, default=1.0)
    ap.add_argument("--no-assertions", action="store_true", help="Emit only variant_assertions.parquet (empty assertions.parquet)")
    ap.add_argument("--upstream-release", required=True, help="Explicit upstream release stamp (e.g. gwas_catalog@2026-12-08)")
    ap.add_argument("--download", action="store_true", help="Download missing TSV(s) over HTTPS using pinned SHA-256")
    ap.add_argument("--expected-sha256", help="Pinned 64-hex SHA-256 for associations TSV")
    ap.add_argument("--expected-studies-sha256", help="Pinned 64-hex SHA-256 for studies TSV")
    ap.add_argument("--pins-file", type=Path, help="Optional pins YAML overriding backbone_sources_pins.yaml")
    args = ap.parse_args(argv)

    try:
        a_url, a_pin = load_source_pin("gwas_catalog_associations", args.pins_file)
        exp_a_sha = (
            validate_sha256_hex(args.expected_sha256, "--expected-sha256")
            if args.expected_sha256
            else a_pin
        )
        if not exp_a_sha:
            raise ValueError(
                "GWAS Catalog build requires a pinned SHA-256 (--expected-sha256 or pins file)"
            )
        if args.download and not args.associations_tsv.exists():
            download_pinned_https(args.associations_tsv, url=a_url, expected_sha256=exp_a_sha)

        exp_s_sha: str | None = None
        if args.studies_tsv is not None:
            s_url, s_pin = load_source_pin("gwas_catalog_studies", args.pins_file)
            exp_s_sha = (
                validate_sha256_hex(args.expected_studies_sha256, "--expected-studies-sha256")
                if args.expected_studies_sha256
                else s_pin
            )
            if not exp_s_sha:
                raise ValueError(
                    "GWAS Catalog studies build requires a pinned SHA-256 (--expected-studies-sha256 or pins file)"
                )
            if args.download and not args.studies_tsv.exists():
                download_pinned_https(args.studies_tsv, url=s_url, expected_sha256=exp_s_sha)

        summary = build_gwas_catalog_tables(
            args.associations_tsv,
            args.out_dir,
            studies_tsv=args.studies_tsv,
            max_p_value=args.max_p_value,
            emit_assertions=not args.no_assertions,
            upstream_release=args.upstream_release,
            expected_associations_sha256=exp_a_sha,
            expected_studies_sha256=exp_s_sha,
        )
    except (ValueError, TimeoutError, FileNotFoundError, FileExistsError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
