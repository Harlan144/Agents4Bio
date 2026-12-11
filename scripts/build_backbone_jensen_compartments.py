#!/usr/bin/env python3
"""Build open_core assertions.parquet from Jensen Lab COMPARTMENTS TSVs (CC BY 4.0 + HPA)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import urllib.error

from a4b.backbone_jensen import build_jensen_compartments_tables
from a4b.backbone_pins import download_pinned_https, load_source_pin, validate_sha256_hex


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--knowledge-tsv", type=Path, help="Path to human_compartment_knowledge_full.tsv")
    ap.add_argument("--experiments-tsv", type=Path, help="Path to human_compartment_experiments_full.tsv")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output folder (must not already hold outputs)")
    ap.add_argument("--ensp-tsv", type=Path, help="TSV mapping ENSP -> ENSG")
    ap.add_argument("--gtf", type=Path, help="Ensembl GTF(.gz) for ENSP -> ENSG resolution")
    ap.add_argument("--registry-db", type=Path, help="SQLite DB with ensp_to_ensg or keys(ensp:*)")
    ap.add_argument("--go-obo", type=Path, help="Optional go-basic.obo for GO term validation and alt_id resolution")
    ap.add_argument("--min-knowledge-score", type=float, default=3.0)
    ap.add_argument("--min-experiment-score", type=float, default=2.0)
    ap.add_argument("--upstream-release", required=True, help="Explicit upstream release stamp (e.g. jensen_compartments@2026-11-27)")
    ap.add_argument("--download", action="store_true", help="Download missing TSV(s) over HTTPS using pinned SHA-256")
    ap.add_argument("--expected-knowledge-sha256", help="Pinned 64-hex SHA-256 for knowledge TSV")
    ap.add_argument("--expected-experiments-sha256", help="Pinned 64-hex SHA-256 for experiments TSV")
    ap.add_argument("--pins-file", type=Path, help="Optional pins YAML overriding backbone_sources_pins.yaml")
    args = ap.parse_args(argv)

    try:
        if args.knowledge_tsv is None and args.experiments_tsv is None:
            raise ValueError("provide --knowledge-tsv and/or --experiments-tsv")

        exp_k_sha: str | None = None
        if args.knowledge_tsv is not None:
            k_url, k_pin = load_source_pin("jensen_compartments_knowledge", args.pins_file)
            exp_k_sha = (
                validate_sha256_hex(args.expected_knowledge_sha256, "--expected-knowledge-sha256")
                if args.expected_knowledge_sha256
                else k_pin
            )
            if not exp_k_sha:
                raise ValueError(
                    "COMPARTMENTS knowledge build requires a pinned SHA-256 (--expected-knowledge-sha256 or pins file)"
                )
            if args.download and not args.knowledge_tsv.exists():
                download_pinned_https(args.knowledge_tsv, url=k_url, expected_sha256=exp_k_sha)

        exp_e_sha: str | None = None
        if args.experiments_tsv is not None:
            e_url, e_pin = load_source_pin("jensen_compartments_experiments", args.pins_file)
            exp_e_sha = (
                validate_sha256_hex(args.expected_experiments_sha256, "--expected-experiments-sha256")
                if args.expected_experiments_sha256
                else e_pin
            )
            if not exp_e_sha:
                raise ValueError(
                    "COMPARTMENTS experiments build requires a pinned SHA-256 (--expected-experiments-sha256 or pins file)"
                )
            if args.download and not args.experiments_tsv.exists():
                download_pinned_https(args.experiments_tsv, url=e_url, expected_sha256=exp_e_sha)

        summary = build_jensen_compartments_tables(
            args.out_dir,
            knowledge_tsv=args.knowledge_tsv,
            experiments_tsv=args.experiments_tsv,
            ensp_tsv=args.ensp_tsv,
            gtf_path=args.gtf,
            registry_db=args.registry_db,
            go_obo=args.go_obo,
            min_knowledge_score=args.min_knowledge_score,
            min_experiment_score=args.min_experiment_score,
            upstream_release=args.upstream_release,
            expected_knowledge_sha256=exp_k_sha,
            expected_experiments_sha256=exp_e_sha,
        )
    except (ValueError, TimeoutError, FileNotFoundError, FileExistsError, urllib.error.URLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
