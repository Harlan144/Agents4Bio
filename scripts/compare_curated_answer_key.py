"""Compare a Format 0.4 paper entry against a SIGNOR curated interaction TSV.

    python scripts/compare_curated_answer_key.py --entry-dir papers/PMC1072/PMC10724693 \\
        --signor-tsv /path/to/signor.tsv [--filter-by-pmid] [--json]

SIGNOR 3.0 data are licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from a4b._common import assert_no_symlink_components, read_regular_file
from a4b.answer_key import AnswerKeyError, compare_entry_with_signor, render_comparison
from a4b.registry import Registry

MAX_ID_MAP_BYTES = 8 * 1024 * 1024


def _load_id_map(path: str | Path) -> dict[str, Any]:
    p = Path(path)

    def _reject_constant(const: str) -> Any:
        raise ValueError(f"non-finite JSON constant {const!r} is not allowed")

    def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, val in pairs:
            if key in out:
                raise ValueError(f"duplicate JSON key {key!r}")
            out[key] = val
        return out

    try:
        assert_no_symlink_components(p)
        raw = read_regular_file(p, max_bytes=MAX_ID_MAP_BYTES, label=f"id_map ({p})", os_module=os)
        doc = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AnswerKeyError(f"id_map ({p}): {exc}") from exc
    if not isinstance(doc, dict):
        raise AnswerKeyError(f"id_map ({p}): expected JSON object mapping IDs")
    return doc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--entry-dir", required=True, help="Format 0.4 entry directory holding paper.yaml and claims.yaml")
    parser.add_argument("--signor-tsv", required=True, help="Path to SIGNOR TSV file (CC BY 4.0)")
    parser.add_argument("--pmid", help="Expected PubMed ID (validated against paper.yaml if both are set)")
    parser.add_argument(
        "--filter-by-pmid",
        action="store_true",
        help="Filter a multi-paper SIGNOR TSV to the entry's PMID instead of rejecting other PMIDs",
    )
    parser.add_argument("--id-map", help="Optional JSON mapping from UniProt/SIGNOR/label IDs to Ensembl IDs")
    parser.add_argument("--no-registry", action="store_true", help="Skip loading the local Registry SQLite index")
    parser.add_argument("--no-orthologs", action="store_true", help="Disable one2one ortholog expansion")
    parser.add_argument(
        "--require-direct-match",
        action="store_true",
        help="Treat direct vs indirect mismatches as direction_mismatch",
    )
    parser.add_argument("--json", action="store_true", help="Print full JSON result")
    args = parser.parse_args(argv)

    reg: Registry | None = None
    try:
        id_map = _load_id_map(args.id_map) if args.id_map else None
        if not args.no_registry:
            reg = Registry.load(Path(__file__).resolve().parents[1])
        result = compare_entry_with_signor(
            args.entry_dir,
            args.signor_tsv,
            reg=reg,
            id_map=id_map,
            pmid=args.pmid,
            filter_by_entry_pmid=args.filter_by_pmid,
            use_orthologs=not args.no_orthologs,
            require_direct_match=args.require_direct_match,
        )
    except AnswerKeyError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if reg is not None:
            reg.close()

    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(render_comparison(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
