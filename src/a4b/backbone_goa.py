"""Direct Gene Ontology Annotation (goa_human.gaf.gz, CC BY 4.0) GAF 2.2 parser and assertion builder."""

from __future__ import annotations

import collections
from collections.abc import Iterator, Mapping
import csv
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from a4b._common import (
    BACKBONE_LICENCE_TABLE,
    GO_CLASSICAL_EXPERIMENTAL,
    GO_CURATED_KNOWLEDGE_CODES,
    GO_ELECTRONIC_CODES,
    GO_EXPERIMENTAL_CODES,
    GO_HTP_EXPERIMENTAL,
    GO_OPEN_CORE_CODES,
    GO_PHYLOGENETIC_CODES,
    prepare_out_dir,
    read_regular_file,
    require_open_core_source,
    write_bytes_new,
)
from a4b._sqlite import sqlite3  # must precede pyarrow

import pyarrow as pa

from a4b.imports import (
    BACKBONE_SCHEMAS,
    deduplicate_assertions,
    load_backbone_sources,
    write_backbone_table,
)

GOA_SOURCE_ID = "goa_human"
GOA_UPSTREAM_URL = "https://current.geneontology.org/annotations/goa_human.gaf.gz"
GOA_LICENCE = "CC BY 4.0"
HUMAN_TAXON_GAF = "taxon:9606"

GO_ROOT_TERMS = frozenset({"GO:0005575", "GO:0003674", "GO:0008150"})

GO_TO_ECO: dict[str, str] = {
    "EXP": "ECO:0000269",
    "IDA": "ECO:0000314",
    "IPI": "ECO:0000353",
    "IMP": "ECO:0000315",
    "IGI": "ECO:0000316",
    "IEP": "ECO:0000270",
    "HTP": "ECO:0006056",
    "HDA": "ECO:0007005",
    "HMP": "ECO:0007001",
    "HGI": "ECO:0007003",
    "HEP": "ECO:0007007",
    "TAS": "ECO:0000304",
    "IC": "ECO:0000305",
    "IBA": "ECO:0000318",
}

ASPECT_TO_OBJECT_TYPE = {
    "C": "cellular_component",
    "P": "pathway_or_process",
    "F": "molecular_function",
}

_GO_ID_RE = re.compile(r"^GO:[0-9]{7}$")


def _open_regular_text_stream(path: Path) -> tuple[Any, Any]:
    """Open a regular file (or gzipped regular file) for streaming without following symlinks."""
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        raw_fh = os.fdopen(fd, "rb")
    except Exception:
        os.close(fd)
        raise

    magic = raw_fh.peek(2)[:2]
    if magic == b"\x1f\x8b":
        gz = gzip.GzipFile(fileobj=raw_fh, mode="rb")
        text_fh = io.TextIOWrapper(gz, encoding="utf-8")
        return text_fh, (text_fh, gz, raw_fh)
    text_fh = io.TextIOWrapper(raw_fh, encoding="utf-8")
    return text_fh, (text_fh, raw_fh)


class UniProtGeneResolver:
    """Resolves UniProtKB accessions to human Ensembl gene IDs (and optional GO term names)."""

    def __init__(
        self,
        uniprot_map: Mapping[str, tuple[str, str] | str],
        *,
        ambiguous: set[str] | frozenset[str] = frozenset(),
        go_terms: Mapping[str, str] | None = None,
    ):
        self._map: dict[str, tuple[str, str | None]] = {}
        for acc, val in uniprot_map.items():
            key = acc.strip().lower()
            if isinstance(val, tuple):
                self._map[key] = (val[0], val[1])
            else:
                self._map[key] = (val, None)
        self._ambiguous = {a.strip().lower() for a in ambiguous}
        self._go_terms = dict(go_terms or {})

    @classmethod
    def from_sqlite(
        cls,
        db_path: str | Path,
        *,
        go_terms: Mapping[str, str] | None = None,
    ) -> "UniProtGeneResolver":
        path = Path(db_path)
        if path.is_symlink():
            raise ValueError(f"{path} is a symlink; refused")
        if not path.is_file():
            raise FileNotFoundError(f"registry sqlite database is missing: {path}")
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            by_acc: dict[str, set[tuple[str, str | None]]] = collections.defaultdict(set)
            sql = (
                "SELECT k.key, t.id, json_extract(t.record, '$.name') "
                "FROM keys k JOIN terms t ON t.seq = k.seq "
                "WHERE k.key LIKE 'uniprot:%' AND t.taxon = 'NCBITaxon:9606'"
            )
            for key, ensg_id, name in conn.execute(sql):
                acc = key.split(":", 1)[1].lower()
                by_acc[acc].add((ensg_id, name))

            resolved: dict[str, tuple[str, str | None]] = {}
            ambiguous: set[str] = set()
            for acc, targets in by_acc.items():
                gene_ids = {t[0] for t in targets}
                if len(gene_ids) == 1:
                    resolved[acc] = next(iter(targets))
                else:
                    ambiguous.add(acc)

            db_go_terms: dict[str, str] = {}
            for gid, gname in conn.execute(
                "SELECT id, json_extract(record, '$.name') FROM terms WHERE id LIKE 'GO:%'"
            ):
                if isinstance(gname, str) and gname:
                    db_go_terms[gid] = gname
            if go_terms:
                db_go_terms.update(go_terms)
        finally:
            conn.close()
        return cls(resolved, ambiguous=ambiguous, go_terms=db_go_terms)

    def resolve_uniprot(self, accession: str) -> tuple[str, str | None] | None:
        key = accession.strip().lower()
        if key in self._ambiguous:
            return None
        return self._map.get(key)

    def is_ambiguous(self, accession: str) -> bool:
        return accession.strip().lower() in self._ambiguous

    def go_name(self, go_id: str) -> str | None:
        return self._go_terms.get(go_id)


def parse_gaf_stream(
    gaf_path: str | Path,
) -> tuple[dict[str, str], Iterator[dict[str, str]]]:
    """Stream-parse GAF 2.2 headers and 17-column records; refuses symlinks and malformed lines."""
    path = Path(gaf_path)
    text_fh, handles = _open_regular_text_stream(path)
    headers: dict[str, str] = {}
    first_data_line: str | None = None

    try:
        for raw_line in text_fh:
            line = raw_line.rstrip("\r\n")
            if not line:
                continue
            if line.startswith("!"):
                if ":" in line[1:]:
                    k, v = line[1:].split(":", 1)
                    headers[k.strip().lower()] = v.strip()
                continue
            first_data_line = line
            break
        if headers.get("gaf-version") != "2.2":
            raise ValueError(
                f"{path}: GAF header must declare '!gaf-version: 2.2', got {headers.get('gaf-version')!r}"
            )
        if not headers.get("date-generated"):
            raise ValueError(f"{path}: GAF header missing required '!date-generated:'")
    except Exception:
        for h in handles:
            h.close()
        raise

    def _iter_rows() -> Iterator[dict[str, str]]:
        try:
            lines = ([first_data_line] if first_data_line is not None else [])
            for line in lines:
                yield _parse_gaf_line(line)
            for raw_line in text_fh:
                line = raw_line.rstrip("\r\n")
                if not line or line.startswith("!"):
                    continue
                yield _parse_gaf_line(line)
        finally:
            for h in handles:
                h.close()

    return headers, _iter_rows()


def _parse_gaf_line(line: str) -> dict[str, str]:
    cols = line.split("\t")
    if len(cols) != 17:
        raise ValueError(f"GAF 2.2 line has {len(cols)} tab-separated columns, expected 17: {line[:120]!r}")
    return {
        "db": cols[0].strip(),
        "db_object_id": cols[1].strip(),
        "db_object_symbol": cols[2].strip(),
        "qualifier": cols[3].strip(),
        "go_id": cols[4].strip(),
        "db_reference": cols[5].strip(),
        "evidence_code": cols[6].strip(),
        "with_or_from": cols[7].strip(),
        "aspect": cols[8].strip(),
        "db_object_name": cols[9].strip(),
        "db_object_synonym": cols[10].strip(),
        "db_object_type": cols[11].strip(),
        "taxon": cols[12].strip(),
        "date": cols[13].strip(),
        "assigned_by": cols[14].strip(),
        "annotation_extension": cols[15].strip(),
        "gene_product_form_id": cols[16].strip(),
    }


def _build_upstream_release(headers: dict[str, str], override: str | None) -> str:
    if override:
        return override
    date_gen = (headers.get("date-generated") or "").split("T", 1)[0].strip()
    go_ver = (headers.get("go-version") or "").replace("releases/", "").strip()
    parts = [f"goa_human@{date_gen}" if date_gen else "goa_human@unknown"]
    if go_ver:
        parts.append(f"go:{go_ver}")
    return ";".join(parts)


def _channel_for_evidence(evidence_code: str) -> str | None:
    if evidence_code in GO_CLASSICAL_EXPERIMENTAL:
        return "curated_experimental"
    if evidence_code in GO_HTP_EXPERIMENTAL:
        return "high_throughput_experimental"
    if evidence_code in GO_CURATED_KNOWLEDGE_CODES:
        return "curated_knowledge"
    if evidence_code in GO_PHYLOGENETIC_CODES:
        return "phylogenetic_iba"
    return None


def _map_qualifier(qualifier: str, aspect: str) -> tuple[bool, str | None, str]:
    tokens = [t.strip() for t in qualifier.split("|") if t.strip()]
    negated = any(t.upper() == "NOT" for t in tokens)
    rel_tokens = [t for t in tokens if t.upper() != "NOT"]
    if negated and not rel_tokens:
        raise ValueError(f"GAF 2.2 qualifier {qualifier!r} has bare NOT without a relation term")
    rel_source = qualifier or {"C": "located_in", "F": "enables", "P": "involved_in"}.get(aspect, "annotated_to")
    if negated:
        rel_type: str | None = None
    elif "located_in" in rel_tokens or "is_active_in" in rel_tokens:
        rel_type = "localizes_to"
    elif "part_of" in rel_tokens:
        rel_type = "component_of"
    else:
        rel_type = None
    return negated, rel_type, rel_source


def _hash_regular_file(path: Path) -> tuple[str, int]:
    if path.is_symlink():
        raise ValueError(f"{path} is a symlink; refused")
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path} is not a regular file; refused")
        h = hashlib.sha256()
        nbytes = 0
        with os.fdopen(fd, "rb", closefd=False) as fh:
            while chunk := fh.read(1 << 20):
                h.update(chunk)
                nbytes += len(chunk)
        return h.hexdigest(), nbytes
    finally:
        os.close(fd)


def _assertion_id(prefix: str, *parts: Any) -> str:
    payload = "|".join("" if p is None else str(p) for p in parts).encode("utf-8")
    return prefix + hashlib.sha1(payload).hexdigest()[:20]


def build_goa_tables(
    gaf_path: str | Path,
    out_dir: str | Path,
    *,
    resolver: UniProtGeneResolver | None = None,
    registry_db: str | Path | None = None,
    go_terms: Mapping[str, str] | None = None,
    upstream_release: str | None = None,
    licence_table: str | Path | None = None,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Stream-parse `goa_human.gaf.gz` into `assertions.parquet`, `phylogenetic_iba.parquet`, and `exclusions.csv`."""
    if resolver is None:
        if registry_db is None:
            raise ValueError("provide either resolver or registry_db to resolve UniProt:* -> ENSG")
        resolver = UniProtGeneResolver.from_sqlite(registry_db, go_terms=go_terms)

    gaf_p = Path(gaf_path)
    input_sha256, input_bytes = _hash_regular_file(gaf_p)
    if expected_sha256 is not None:
        exp = expected_sha256.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{64}", exp):
            raise ValueError(f"expected_sha256 must be 64 hex chars, got {expected_sha256!r}")
        if input_sha256 != exp:
            raise ValueError(f"{gaf_p}: sha256 mismatch (expected {exp}, got {input_sha256})")

    sources = load_backbone_sources(licence_table) if licence_table is not None else load_backbone_sources()
    src_meta = require_open_core_source(GOA_SOURCE_ID, sources)
    out = prepare_out_dir(
        out_dir,
        ["assertions.parquet", "phylogenetic_iba.parquet", "exclusions.csv", "build_summary.json"],
    )

    headers, row_iter = parse_gaf_stream(gaf_p)
    release_str = _build_upstream_release(headers, upstream_release)

    excl_counts: collections.Counter[tuple[str, str]] = collections.Counter()
    excl_examples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)

    def record_excl(table_name: str, reason: str, example: str) -> None:
        key = (table_name, reason)
        excl_counts[key] += 1
        if len(excl_examples[key]) < 10:
            excl_examples[key].append(example)

    open_core_rows: list[dict[str, Any]] = []
    iba_rows: list[dict[str, Any]] = []
    total_rows = 0
    negated_count = 0

    for g in row_iter:
        total_rows += 1
        primary_taxon = g["taxon"].split("|", 1)[0]
        if primary_taxon != HUMAN_TAXON_GAF:
            record_excl("backbone_assertions", f"non-human taxon {primary_taxon!r}", g["db_object_id"])
            continue

        ev = g["evidence_code"]
        if ev in GO_ELECTRONIC_CODES:
            record_excl("backbone_assertions", "excluded electronic_iea (IEA)", f"{g['db_object_id']}->{g['go_id']}")
            continue

        channel = _channel_for_evidence(ev)
        if channel is None:
            record_excl(
                "backbone_assertions",
                f"excluded non-open_core GO evidence code {ev}",
                f"{g['db_object_id']}->{g['go_id']} ({ev})",
            )
            continue

        target_table = "phylogenetic_iba" if channel == "phylogenetic_iba" else "backbone_assertions"
        go_id = g["go_id"]
        if not _GO_ID_RE.fullmatch(go_id):
            record_excl(target_table, "invalid GO ID format", go_id)
            continue
        if go_id in GO_ROOT_TERMS:
            record_excl(target_table, "uninformative root GO term", f"{g['db_object_id']}->{go_id}")
            continue
        if g["aspect"] not in ASPECT_TO_OBJECT_TYPE:
            record_excl(target_table, f"unknown GO aspect {g['aspect']!r}", f"{g['db_object_id']}->{go_id}")
            continue

        if g["db"] != "UniProtKB":
            record_excl(target_table, f"non-UniProtKB DB {g['db']!r}", f"{g['db']}:{g['db_object_id']}")
            continue

        acc = g["db_object_id"]
        resolved = resolver.resolve_uniprot(acc)
        if resolved is None:
            reason = (
                "ambiguous UniProt accession (maps to multiple human Ensembl genes)"
                if resolver.is_ambiguous(acc)
                else "unresolved UniProt accession in registry_v1"
            )
            record_excl(target_table, reason, f"UniProt:{acc} ({g['db_object_symbol']})")
            continue

        ensg_id, reg_symbol = resolved
        negated, rel_type, rel_source = _map_qualifier(g["qualifier"], g["aspect"])
        if negated:
            negated_count += 1
        pubs = sorted({p.strip() for p in g["db_reference"].split("|") if p.strip()})
        detail: dict[str, Any] = {
            "evidence_code": ev,
            "eco_id": GO_TO_ECO[ev],
            "aspect": g["aspect"],
            "uniprot_id": acc,
            "assigned_by": g["assigned_by"],
            "date": g["date"],
        }
        if g["with_or_from"]:
            detail["with_or_from"] = g["with_or_from"]
        if g["annotation_extension"]:
            detail["annotation_extension"] = g["annotation_extension"]
        detail_json = json.dumps(detail, sort_keys=True)

        row = {
            "assertion_id": _assertion_id(
                "goa-a-", release_str, GOA_SOURCE_ID, ensg_id, rel_source, go_id, detail_json
            ),
            "subject_id": ensg_id,
            "subject_type": "gene",
            "subject_name": reg_symbol or g["db_object_symbol"] or None,
            "object_id": go_id,
            "object_type": ASPECT_TO_OBJECT_TYPE[g["aspect"]],
            "object_name": resolver.go_name(go_id),
            "relationship_type": rel_type,
            "relationship_source": rel_source,
            "tissue_id": None,
            "cell_type_id": None,
            "original_source": GOA_SOURCE_ID,
            "aggregator": "direct",
            "release": release_str,
            "score": None,
            "evidence_type": ev,
            "publication_ids": pubs,
            "source_detail": detail_json,
            "source_tier": "T0",
            "licence": src_meta["licence_as_read"],
            "licence_layer": src_meta["licence_layer"],
            "evidence_channel": channel,
            "negated": negated,
            "upstream_release": release_str,
        }
        if channel == "phylogenetic_iba":
            iba_rows.append(row)
        else:
            open_core_rows.append(row)

    open_core_deduped, dedup_excl_oc = deduplicate_assertions(open_core_rows)
    iba_deduped, dedup_excl_iba = deduplicate_assertions(iba_rows)

    exclusions: list[dict[str, Any]] = []
    for (tbl, reason), count in sorted(excl_counts.items()):
        exclusions.append({
            "table": tbl,
            "source": GOA_SOURCE_ID,
            "reason": reason,
            "count": count,
            "examples": excl_examples[(tbl, reason)],
        })
    for rec in dedup_excl_oc:
        exclusions.append({**rec, "source": GOA_SOURCE_ID})
    for rec in dedup_excl_iba:
        exclusions.append({**rec, "table": "phylogenetic_iba", "source": GOA_SOURCE_ID})

    oc_table = pa.Table.from_pylist(open_core_deduped, schema=BACKBONE_SCHEMAS["backbone_assertions"])
    iba_table = pa.Table.from_pylist(iba_deduped, schema=BACKBONE_SCHEMAS["phylogenetic_iba"])
    write_backbone_table(oc_table, out / "assertions.parquet", "backbone_assertions", sources_table=sources)
    write_backbone_table(iba_table, out / "phylogenetic_iba.parquet", "phylogenetic_iba", sources_table=sources)

    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(["table", "source", "reason", "count", "examples"])
    for e in exclusions:
        writer.writerow([e["table"], e["source"], e["reason"], e["count"], "; ".join(e["examples"])])
    write_bytes_new(out / "exclusions.csv", csv_buf.getvalue().encode("utf-8"))
    outputs_sha256 = {
        "assertions.parquet": _hash_regular_file(out / "assertions.parquet")[0],
        "phylogenetic_iba.parquet": _hash_regular_file(out / "phylogenetic_iba.parquet")[0],
        "exclusions.csv": _hash_regular_file(out / "exclusions.csv")[0],
    }

    summary = {
        "gaf_path": str(gaf_p),
        "input_sha256": input_sha256,
        "input_bytes": input_bytes,
        "outputs_sha256": outputs_sha256,
        "source_id": GOA_SOURCE_ID,
        "upstream_release": release_str,
        "gaf_headers": headers,
        "total_gaf_rows": total_rows,
        "rows": {
            "backbone_assertions": oc_table.num_rows,
            "phylogenetic_iba": iba_table.num_rows,
        },
        "negated_rows_in_input": negated_count,
        "negated_rows_kept": {
            "backbone_assertions": sum(1 for r in open_core_deduped if r["negated"]),
            "phylogenetic_iba": sum(1 for r in iba_deduped if r["negated"]),
        },
        "channels": {
            "backbone_assertions": dict(collections.Counter(r["evidence_channel"] for r in open_core_deduped)),
            "phylogenetic_iba": dict(collections.Counter(r["evidence_channel"] for r in iba_deduped)),
        },
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode("utf-8"))
    return summary
