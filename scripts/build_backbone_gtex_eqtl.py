#!/usr/bin/env python3
"""Build open_core assertions.parquet & variant_assertions.parquet from GTEx v10 aggregate eGenes/cis-eQTL tables."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b.backbone_gtex import build_gtex_eqtl_tables
from a4b.backbone_pins import validate_sha256_hex


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--egenes", type=Path, action="append", default=[], help="GTEx v10 eGenes file (.txt.gz/.tsv)")
    ap.add_argument("--signif-pairs", type=Path, action="append", default=[], help="GTEx v10 signif_variant_gene_pairs file")
    ap.add_argument("--out-dir", type=Path, required=True, help="Output folder (must not already hold outputs)")
    ap.add_argument("--tissue-crosswalk-tsv", type=Path, help="Optional custom GTEx tissue -> UBERON/CL TSV")
    ap.add_argument("--tissue", help="Optional tissue override when single file lacks tissue prefix/column")
    ap.add_argument("--max-qval", type=float, default=0.05)
    ap.add_argument("--max-pval", type=float, default=1.0)
    ap.add_argument("--upstream-release", required=True, help="Explicit upstream release stamp (e.g. gtex_v10_eqtl@2024-11)")
    ap.add_argument(
        "--expected-sha256",
        action="append",
        default=[],
        help="Pinned SHA-256 mapping as PATH=SHA256 (or single 64-hex SHA256 when one input file is given)",
    )
    args = ap.parse_args(argv)

    try:
        all_files = [*args.egenes, *args.signif_pairs]
        if not all_files:
            raise ValueError("provide at least one --egenes or --signif-pairs file")
        sha_map: dict[str, str] = {}
        for item in args.expected_sha256:
            if "=" in item:
                k, v = item.split("=", 1)
                sha_map[k] = validate_sha256_hex(v, f"--expected-sha256 ({k})")
            elif len(all_files) == 1:
                sha_map[str(all_files[0])] = validate_sha256_hex(item, "--expected-sha256")
            else:
                raise ValueError("multiple input files require PATH=SHA256 entries in --expected-sha256")
        resolved_pins: dict[str, str] = {}
        used_keys: set[str] = set()
        for p in all_files:
            matches = [k for k in (str(p), p.name) if k in sha_map]
            if not matches:
                raise ValueError(f"GTEx build requires pinned --expected-sha256 for: {p}")
            if len({sha_map[m] for m in matches}) > 1:
                raise ValueError(f"Conflicting --expected-sha256 entries for {p}")
            resolved_pins[str(p)] = sha_map[matches[0]]
            used_keys.update(matches)
        unused = sorted(set(sha_map) - used_keys)
        if unused:
            raise ValueError(f"Unknown --expected-sha256 key(s) do not match any input file: {unused}")

        summary = build_gtex_eqtl_tables(
            args.out_dir,
            egenes_files=args.egenes,
            signif_pairs_files=args.signif_pairs,
            tissue_crosswalk_tsv=args.tissue_crosswalk_tsv,
            tissue_override=args.tissue,
            max_qval=args.max_qval,
            max_pval=args.max_pval,
            upstream_release=args.upstream_release,
            expected_sha256_by_file=resolved_pins,
        )
    except (ValueError, FileNotFoundError, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
