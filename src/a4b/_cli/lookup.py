"""Registry lookup subcommands (`lookup`, `lookup-taxon`)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

from a4b._cli._common import NOT_A_0_2_PHENOTYPE_ID, CommandSpec
from a4b.registry import Registry
from a4b.schema_v02 import id_pattern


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


def _add_lookup(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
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
    return p_lu


def _run_lookup(args: argparse.Namespace) -> int:
    return _lookup_cmd(args)


def _add_lookup_taxon(sub: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p_lt = sub.add_parser("lookup-taxon", help="Find an organism by NCBI Taxonomy ID, name or synonym")
    p_lt.add_argument("query")
    p_lt.add_argument("--limit", type=int, default=10)
    p_lt.add_argument("--taxonomy-dir", default=None, help="folder holding registry_v1_taxonomy.jsonl.gz (or A4B_TAXONOMY_DIR)")
    p_lt.add_argument(
        "--online",
        action="store_true",
        help="fall back to NCBI E-utilities over HTTPS when local/cached taxonomy has no match (off by default)",
    )
    return p_lt


def _run_lookup_taxon(args: argparse.Namespace) -> int:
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


COMMANDS: dict[str, CommandSpec] = {
    "lookup": (_add_lookup, _run_lookup),
    "lookup-taxon": (_add_lookup_taxon, _run_lookup_taxon),
}
