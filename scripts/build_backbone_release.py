#!/usr/bin/env python3
"""Build a unified verified open_core a4b_backbone_v1 release directory from Phase 1 and Phase 2 source outputs."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from a4b.backbone_release import build_backbone_release


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--goa-dir", type=Path)
    ap.add_argument("--jensen-compartments-dir", type=Path)
    ap.add_argument("--jensen-tissues-dir", type=Path)
    ap.add_argument("--gwas-catalog-dir", type=Path)
    ap.add_argument("--gtex-eqtl-dir", type=Path, action="append", default=[])
    ap.add_argument("--ot-tables-dir", type=Path, action="append", default=[])
    ap.add_argument("--ot-raw-dir", type=Path, action="append", default=[])
    ap.add_argument("--release", default="backbone-v1")
    args = ap.parse_args(argv)

    try:
        summary = build_backbone_release(
            args.out_dir,
            goa_dir=args.goa_dir,
            jensen_compartments_dir=args.jensen_compartments_dir,
            jensen_tissues_dir=args.jensen_tissues_dir,
            gwas_catalog_dir=args.gwas_catalog_dir,
            gtex_eqtl_dirs=args.gtex_eqtl_dir or None,
            ot_tables_dirs=args.ot_tables_dir or None,
            ot_raw_dirs=args.ot_raw_dir or None,
            release=args.release,
        )
    except (ValueError, FileNotFoundError, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
