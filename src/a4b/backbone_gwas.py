"""NHGRI-EBI GWAS Catalog curated associations/studies importer (`open_core` owner-approved)."""

from __future__ import annotations

import collections
from collections.abc import Mapping
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
from typing import Any

import pyarrow as pa

from a4b._common import (
    assert_no_symlink_components,
    is_forbidden_backbone_filename,
    prepare_out_dir,
    require_open_core_source,
    require_upstream_release,
    sanitize_csv_cell,
    write_bytes_new,
)
from a4b.backbone_crosswalks import (
    MAX_BACKBONE_INPUT_BYTES,
    MAX_BACKBONE_LINE_BYTES,
    hash_regular_file,
    iter_bounded_lines,
    verify_file_sha256,
)
from a4b.imports import (
    BACKBONE_SCHEMAS,
    deduplicate_assertions,
    load_backbone_sources,
    normalise_curie,
    write_backbone_table,
)

GWAS_CATALOG_SOURCE_ID = "gwas_catalog"
GWAS_CATALOG_ASSOC_URL = "https://www.ebi.ac.uk/gwas/api/search/downloads/alternative"
GWAS_CATALOG_STUDIES_URL = "https://www.ebi.ac.uk/gwas/api/search/downloads/studies_alternative"

_GCST_RE = re.compile(r"^GCST[0-9]+$", re.IGNORECASE)
_ENSG_RE = re.compile(r"ENSG[0-9]{11}")
_RSID_RE = re.compile(r"^rs[0-9]+$", re.IGNORECASE)
_TRAIT_URI_RE = re.compile(r"(?:^|/)([A-Za-z][A-Za-z0-9]*)_([0-9A-Za-z]+)$")
_ALLELE_SNP_RE = re.compile(r"^rs[0-9]+-([ACGTNacgtn?]+)$")
_CHR_RE = re.compile(r"^(?:chr)?([0-9]{1,2}|X|Y|MT|M)$", re.IGNORECASE)
_CANON_CPRA_RE = re.compile(
    r"^(?:chr)?([0-9]{1,2}|X|Y|MT|M)_([0-9]+)_([ACGT]+)_([ACGT]+)(?:_b38)?$",
    re.IGNORECASE,
)
_MULTI_SNP_RE = re.compile(r"(?:\s+x\s+|×|[;,])", re.IGNORECASE)


def _det_id(prefix: str, *parts: Any) -> str:
    payload = "|".join("" if p is None else str(p) for p in parts).encode("utf-8")
    return prefix + hashlib.sha1(payload).hexdigest()[:20]


def normalise_gwas_trait_uris(raw_uri: str) -> list[str]:
    """Normalize GWAS Catalog MAPPED_TRAIT_URI entries into ontology CURIEs (e.g. EFO:0000270, MONDO:0001734)."""
    if not raw_uri or not raw_uri.strip():
        return []
    curies: list[str] = []
    for part in re.split(r"[,;\s]+", raw_uri.strip()):
        tok = part.strip()
        if not tok:
            continue
        m = _TRAIT_URI_RE.search(tok)
        if m:
            curie = f"{m.group(1).upper() if m.group(1).lower() in {'efo', 'mondo', 'hp', 'doid', 'oba', 'go', 'ncit'} else m.group(1)}:{m.group(2)}"
            if curie not in curies:
                curies.append(curie)
            continue
        norm = normalise_curie(tok)
        if norm and ":" in norm and not norm.startswith(("http:", "https:")):
            prefix, rest = norm.split(":", 1)
            if prefix.lower() in {"efo", "mondo", "hp", "doid", "oba", "go", "ncit", "orphanet"} and rest:
                canon = f"{'Orphanet' if prefix.lower() == 'orphanet' else prefix.upper()}:{rest}"
                if canon not in curies:
                    curies.append(canon)
    return curies


def _pick_primary_trait_curie(curies: list[str]) -> str | None:
    if not curies:
        return None
    for pref in ("MONDO:", "EFO:"):
        for c in curies:
            if c.startswith(pref):
                return c
    return curies[0]


def _normalise_pmid(raw_pmid: str | None) -> list[str]:
    if not raw_pmid:
        return []
    out: list[str] = []
    for tok in re.split(r"[,;\s|]+", raw_pmid.strip()):
        t = tok.strip()
        if not t:
            continue
        if t.isdigit():
            out.append(f"PMID:{t}")
        elif t.upper().startswith("PMID:"):
            out.append(f"PMID:{t.split(':', 1)[1].strip()}")
    return sorted(set(out))


def _parse_gwas_variant(row: Mapping[str, str]) -> tuple[str | None, str | None, str | None]:
    snps_raw = (row.get("SNPS") or "").strip()
    snp_cur = (row.get("SNP_ID_CURRENT") or "").strip()
    if snps_raw and _MULTI_SNP_RE.search(snps_raw):
        return None, None, "multi-SNP haplotype or interaction without single canonical variant ID"

    cpra_match = _CANON_CPRA_RE.fullmatch(snps_raw) if snps_raw else None
    if cpra_match:
        chrom = cpra_match.group(1).upper()
        if chrom == "M":
            chrom = "MT"
        cpra_id = f"{chrom}_{cpra_match.group(2)}_{cpra_match.group(3).upper()}_{cpra_match.group(4).upper()}"
        rsid_opt = f"rs{snp_cur}" if snp_cur.isdigit() else (snp_cur.lower() if _RSID_RE.fullmatch(snp_cur) else None)
        return cpra_id, rsid_opt, None

    rsid: str | None = None
    if snp_cur:
        if snp_cur.isdigit():
            rsid = f"rs{snp_cur}"
        elif _RSID_RE.fullmatch(snp_cur):
            rsid = snp_cur.lower()
    if rsid is None and snps_raw and _RSID_RE.fullmatch(snps_raw):
        rsid = snps_raw.lower()

    if rsid is not None:
        return rsid, rsid, None
    if not snps_raw and not snp_cur:
        return None, None, "missing variant identifier"
    return None, None, "non-canonical GWAS variant identifier (requires rsID or chrom_pos_ref_alt)"


_GENE_SYM_SPLIT_RE = re.compile(r"\s+-\s+|[,;\s]+")


def _extract_gwas_genes(
    row: Mapping[str, str],
    symbol_to_ensg: Mapping[str, str] | None = None,
) -> list[str]:
    found: list[str] = []
    for col in ("SNP_GENE_IDS", "UPSTREAM_GENE_ID", "DOWNSTREAM_GENE_ID"):
        val = (row.get(col) or "").strip()
        if not val:
            continue
        for gid in _ENSG_RE.findall(val):
            if gid not in found:
                found.append(gid)
    if found:
        return found
    if symbol_to_ensg:
        for col in ("MAPPED_GENE", "REPORTED GENE(S)"):
            val = (row.get(col) or "").strip()
            if not val:
                continue
            for sym in _GENE_SYM_SPLIT_RE.split(val):
                s = sym.strip()
                if s and s in symbol_to_ensg:
                    gid = symbol_to_ensg[s]
                    if gid not in found:
                        found.append(gid)
    return found


def _load_studies_index(
    studies_tsv: Path,
    *,
    expected_sha256: str | None,
    max_bytes: int,
    max_line_bytes: int,
) -> tuple[dict[str, dict[str, str]], str, int]:
    sp = assert_no_symlink_components(studies_tsv)
    if is_forbidden_backbone_filename(sp):
        raise ValueError(f"{sp}: forbidden backbone filename")
    sha, nbytes = verify_file_sha256(sp, expected_sha256, max_bytes=max_bytes)
    lines = iter_bounded_lines(sp, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
    reader = csv.DictReader(lines, delimiter="\t", quoting=csv.QUOTE_NONE)
    if not reader.fieldnames or "STUDY ACCESSION" not in reader.fieldnames:
        raise ValueError(f"{sp}: missing required column 'STUDY ACCESSION'")
    by_acc: dict[str, dict[str, str]] = {}
    for r in reader:
        acc = (r.get("STUDY ACCESSION") or "").strip().upper()
        if _GCST_RE.fullmatch(acc):
            by_acc[acc] = dict(r)
    return by_acc, sha, nbytes


def build_gwas_catalog_tables(
    associations_tsv: str | Path,
    out_dir: str | Path,
    *,
    upstream_release: str,
    studies_tsv: str | Path | None = None,
    symbol_to_ensg: Mapping[str, str] | None = None,
    max_p_value: float = 1.0,
    emit_assertions: bool = True,
    licence_table: str | Path | None = None,
    expected_associations_sha256: str | None = None,
    expected_studies_sha256: str | None = None,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
) -> dict[str, Any]:
    """Import NHGRI-EBI GWAS Catalog curated associations TSV into `variant_assertions.parquet` & `assertions.parquet`."""
    upstream_release = require_upstream_release(upstream_release, source_id=GWAS_CATALOG_SOURCE_ID)
    assoc_p = assert_no_symlink_components(associations_tsv)
    if is_forbidden_backbone_filename(assoc_p):
        raise ValueError(f"{assoc_p}: forbidden backbone filename")
    if not (0.0 < max_p_value <= 1.0) or not math.isfinite(max_p_value):
        raise ValueError(f"max_p_value must be finite in (0, 1], got {max_p_value!r}")

    sources = load_backbone_sources(licence_table) if licence_table is not None else load_backbone_sources()
    src_meta = require_open_core_source(GWAS_CATALOG_SOURCE_ID, sources, channel="gwas_curated_top_hit")

    assoc_sha, assoc_bytes = verify_file_sha256(assoc_p, expected_associations_sha256, max_bytes=max_bytes)
    studies_index: dict[str, dict[str, str]] = {}
    input_files = [{"role": "associations", "path": str(assoc_p), "sha256": assoc_sha, "bytes": assoc_bytes}]
    if studies_tsv is not None:
        sp = Path(studies_tsv)
        studies_index, s_sha, s_bytes = _load_studies_index(
            sp, expected_sha256=expected_studies_sha256, max_bytes=max_bytes, max_line_bytes=max_line_bytes
        )
        input_files.append({"role": "studies", "path": str(sp), "sha256": s_sha, "bytes": s_bytes})
    if symbol_to_ensg is not None:
        sym_payload = json.dumps(sorted(symbol_to_ensg.items()), sort_keys=True).encode("utf-8")
        input_files.append({
            "role": "symbol_to_ensg",
            "path": "<in-memory:symbol_to_ensg>",
            "sha256": hashlib.sha256(sym_payload).hexdigest(),
            "bytes": len(sym_payload),
        })

    out = prepare_out_dir(out_dir, ["variant_assertions.parquet", "assertions.parquet", "exclusions.csv", "build_summary.json"])

    lines_iter = iter_bounded_lines(assoc_p, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
    nonempty_lines = [ln for ln in lines_iter if ln.strip()]
    if not nonempty_lines:
        raise ValueError(f"{assoc_p}: empty GWAS Catalog TSV")
    total_data_lines = len(nonempty_lines) - 1
    reader = csv.DictReader(nonempty_lines, delimiter="\t", quoting=csv.QUOTE_NONE)
    required_cols = {"STUDY ACCESSION", "P-VALUE", "MAPPED_TRAIT_URI"}
    if not reader.fieldnames or not required_cols.issubset(set(reader.fieldnames)):
        missing = sorted(required_cols - set(reader.fieldnames or []))
        raise ValueError(f"{assoc_p}: missing required GWAS Catalog columns {missing}")

    excl_counts: collections.Counter[tuple[str, str]] = collections.Counter()
    excl_examples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)

    def record_excl(table_name: str, reason: str, example: str) -> None:
        key = (table_name, reason)
        excl_counts[key] += 1
        if len(excl_examples[key]) < 10:
            excl_examples[key].append(example)

    variant_candidates: list[dict[str, Any]] = []
    total_rows = 0
    accepted_input_rows = 0
    multi_gene_extra = 0

    for idx, row in enumerate(reader, 1):
        total_rows += 1
        raw_study = (row.get("STUDY ACCESSION") or "").strip().upper()
        if not _GCST_RE.fullmatch(raw_study):
            record_excl("variant_assertions", "invalid or missing GCST study accession", raw_study or f"row:{idx}")
            continue
        if studies_tsv is not None and raw_study not in studies_index:
            record_excl("variant_assertions", "study accession missing from studies TSV", raw_study)
            continue

        study_meta = studies_index.get(raw_study, {})
        raw_p = (row.get("P-VALUE") or "").strip()
        try:
            pval = float(raw_p)
        except ValueError:
            record_excl("variant_assertions", "invalid or missing p-value", f"{raw_study}:{raw_p!r}")
            continue
        if not math.isfinite(pval) or pval < 0.0 or pval > 1.0:
            record_excl("variant_assertions", "non-finite or out-of-range p-value", f"{raw_study}:{raw_p!r}")
            continue
        if pval > max_p_value:
            record_excl("variant_assertions", f"p-value above max_p_value ({max_p_value})", f"{raw_study}:{pval}")
            continue

        raw_effect = (row.get("OR or BETA") or "").strip()
        beta: float | None = None
        if raw_effect and raw_effect.upper() not in {"NR", "NA", "NULL", "-"}:
            try:
                eff_val = float(raw_effect)
            except ValueError:
                eff_val = math.nan
            if not math.isfinite(eff_val):
                record_excl("variant_assertions", "non-finite effect size (OR or BETA)", f"{raw_study}:{raw_effect!r}")
                continue
            beta = eff_val

        trait_uris = (row.get("MAPPED_TRAIT_URI") or "").strip() or (study_meta.get("MAPPED_TRAIT_URI") or "").strip()
        trait_curies = normalise_gwas_trait_uris(trait_uris)
        primary_trait = _pick_primary_trait_curie(trait_curies)
        if primary_trait is None:
            record_excl("variant_assertions", "missing or unparseable EFO/MONDO trait URI", f"{raw_study}:{trait_uris!r}")
            continue

        variant_id, rsid, var_err = _parse_gwas_variant(row)
        if variant_id is None:
            record_excl("variant_assertions", var_err or "missing variant identifier", f"{raw_study}:{(row.get('SNPS') or '').strip() or idx}")
            continue

        genes = _extract_gwas_genes(row, symbol_to_ensg=symbol_to_ensg)
        if not genes:
            record_excl("variant_assertions", "no mapped Ensembl gene ID", f"{raw_study}:{variant_id}")
            continue
        accepted_input_rows += 1
        if len(genes) > 1:
            multi_gene_extra += len(genes) - 1

        chr_raw = (row.get("CHR_ID") or "").strip().split(";")[0].strip()
        pos_raw = (row.get("CHR_POS") or "").strip().split(";")[0].strip()
        chr_m = _CHR_RE.fullmatch(chr_raw) if chr_raw else None
        coord_chrom = chr_m.group(1).upper() if chr_m else None
        if coord_chrom == "M":
            coord_chrom = "MT"
        coord_pos = int(pos_raw) if (coord_chrom and pos_raw.isdigit()) else None

        trait_name = (
            (row.get("MAPPED_TRAIT") or "").strip()
            or (row.get("DISEASE/TRAIT") or "").strip()
            or (study_meta.get("MAPPED_TRAIT") or "").strip()
            or primary_trait
        )
        pubs = _normalise_pmid((row.get("PUBMEDID") or "").strip() or study_meta.get("PUBMEDID"))
        mapped_syms = [
            s.strip() for s in _GENE_SYM_SPLIT_RE.split((row.get("MAPPED_GENE") or "").strip()) if s.strip()
        ]

        for g_idx, ensg_id in enumerate(genes):
            gene_sym = mapped_syms[g_idx] if g_idx < len(mapped_syms) and len(mapped_syms) == len(genes) else (
                mapped_syms[0] if len(mapped_syms) == 1 else None
            )
            detail = {
                "study_accession": raw_study,
                "disease_trait": (row.get("DISEASE/TRAIT") or "").strip() or None,
                "mapped_trait": (row.get("MAPPED_TRAIT") or "").strip() or None,
                "mapped_trait_curies": trait_curies,
                "strongest_snp_risk_allele": (row.get("STRONGEST SNP-RISK ALLELE") or "").strip() or None,
                "context": (row.get("CONTEXT") or "").strip() or None,
                "or_or_beta": raw_effect or None,
                "ci_95": (row.get("95% CI (TEXT)") or "").strip() or None,
                "date": (row.get("DATE") or study_meta.get("DATE") or "").strip() or None,
                "chrom": coord_chrom,
                "pos": coord_pos,
            }
            detail_json = json.dumps(detail, sort_keys=True)
            aid = _det_id("gw-v-", upstream_release, raw_study, variant_id, ensg_id, primary_trait, detail_json)
            variant_candidates.append({
                "assertion_id": aid,
                "variant_id": variant_id,
                "rsid": rsid,
                "subject_id": ensg_id,
                "subject_type": "gene",
                "subject_name": gene_sym,
                "object_id": primary_trait,
                "object_type": "disease",
                "object_name": trait_name,
                "relationship_source": "gwas_catalog.curated_association",
                "study_id": raw_study,
                "project_id": "GWAS_Catalog",
                "beta": beta,
                "p_value": pval,
                "finemapping_method": None,
                "confidence": None,
                "biosample_id": None,
                "biosample_name": None,
                "publication_ids": pubs,
                "original_source": GWAS_CATALOG_SOURCE_ID,
                "aggregator": "direct",
                "release": upstream_release,
                "upstream_release": upstream_release,
                "evidence_channel": "gwas_curated_top_hit",
                "source_detail": detail_json,
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
            })

    # Deduplicate variant assertions on (variant_id, subject_id, object_id, study_id), keeping lowest p-value.
    excluded_input_rows = sum(cnt for (tbl, _), cnt in excl_counts.items() if tbl == "variant_assertions")
    variant_candidates.sort(key=lambda r: (r["p_value"] if r["p_value"] is not None else 1.0, r["assertion_id"]))
    seen_vkeys: set[tuple[str, str, str, str]] = set()
    variant_rows: list[dict[str, Any]] = []
    for r in variant_candidates:
        vkey = (r["variant_id"], r["subject_id"], r["object_id"], r["study_id"])
        if vkey in seen_vkeys:
            record_excl("variant_assertions", "duplicate GWAS variant-gene-trait-study row collapsed", f"{r['study_id']}:{r['variant_id']}->{r['subject_id']}")
            continue
        seen_vkeys.add(vkey)
        variant_rows.append(r)

    variant_excl_total = sum(cnt for (tbl, _), cnt in excl_counts.items() if tbl == "variant_assertions")
    if total_rows != total_data_lines:
        raise ValueError(
            f"GWAS Catalog row count mismatch: read {total_rows} != data lines {total_data_lines}"
        )
    if accepted_input_rows + excluded_input_rows != total_data_lines:
        raise ValueError(
            f"GWAS Catalog accounting mismatch: {accepted_input_rows} + {excluded_input_rows} != {total_data_lines}"
        )
    if len(variant_rows) + variant_excl_total != total_data_lines + multi_gene_extra:
        raise ValueError(
            f"GWAS Catalog variant accounting mismatch: {len(variant_rows)} + {variant_excl_total} != {total_data_lines} + {multi_gene_extra}"
        )

    assertion_rows: list[dict[str, Any]] = []
    if emit_assertions:
        grouped_gene_trait: dict[tuple[str, str], list[dict[str, Any]]] = collections.defaultdict(list)
        for r in variant_rows:
            grouped_gene_trait[(r["subject_id"], r["object_id"])].append(r)
        raw_assertions: list[dict[str, Any]] = []
        for (ensg_id, trait_id), grp in sorted(grouped_gene_trait.items()):
            best = min(grp, key=lambda r: (r["p_value"], r["assertion_id"]))
            pubs = sorted({p for r in grp for p in r["publication_ids"]})
            studies = sorted({r["study_id"] for r in grp})
            min_p = best["p_value"]
            mlog_score = -math.log10(max(min_p, 1e-300))
            det = {
                "min_p_value": min_p,
                "lead_variant_id": best["variant_id"],
                "lead_rsid": best["rsid"],
                "study_ids": studies,
                "n_variant_associations": len(grp),
            }
            det_json = json.dumps(det, sort_keys=True)
            raw_assertions.append({
                "assertion_id": _det_id("gw-a-", upstream_release, ensg_id, trait_id, det_json),
                "subject_id": ensg_id,
                "subject_type": "gene",
                "subject_name": best["subject_name"],
                "object_id": trait_id,
                "object_type": "disease",
                "object_name": best["object_name"],
                "relationship_type": None,
                "relationship_source": "gwas_catalog.curated_association",
                "tissue_id": None,
                "cell_type_id": None,
                "original_source": GWAS_CATALOG_SOURCE_ID,
                "aggregator": "direct",
                "release": upstream_release,
                "score": float(mlog_score),
                "evidence_type": "gwas_curated_top_hit",
                "publication_ids": pubs,
                "source_detail": det_json,
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
                "evidence_channel": "gwas_curated_top_hit",
                "negated": False,
                "upstream_release": upstream_release,
            })
        assertion_rows, dedup_excl = deduplicate_assertions(raw_assertions)
        for rec in dedup_excl:
            record_excl("backbone_assertions", rec["reason"], "; ".join(rec["examples"]))

    exclusions = [
        {
            "table": tbl,
            "source": GWAS_CATALOG_SOURCE_ID,
            "reason": reason,
            "count": count,
            "examples": [sanitize_csv_cell(str(x)) for x in excl_examples[(tbl, reason)]],
        }
        for (tbl, reason), count in sorted(excl_counts.items())
    ]

    v_tbl = pa.Table.from_pylist(variant_rows, schema=BACKBONE_SCHEMAS["variant_assertions"])
    a_tbl = pa.Table.from_pylist(assertion_rows, schema=BACKBONE_SCHEMAS["backbone_assertions"])
    write_backbone_table(v_tbl, out / "variant_assertions.parquet", "variant_assertions", sources_table=sources)
    write_backbone_table(a_tbl, out / "assertions.parquet", "backbone_assertions", sources_table=sources)

    csv_buf = io.StringIO()
    w = csv.writer(csv_buf)
    w.writerow(["table", "source", "reason", "count", "examples"])
    for e in exclusions:
        examples_cell = sanitize_csv_cell("; ".join(sanitize_csv_cell(str(x)) for x in e["examples"]))
        w.writerow([e["table"], e["source"], e["reason"], e["count"], examples_cell])
    write_bytes_new(out / "exclusions.csv", csv_buf.getvalue().encode("utf-8"))

    if len(input_files) == 1:
        agg_sha, agg_bytes = assoc_sha, assoc_bytes
    else:
        h = hashlib.sha256()
        for f in sorted(input_files, key=lambda x: (x["role"], Path(x["path"]).name, x["sha256"], x["bytes"])):
            h.update(f"{f['role']}:{Path(f['path']).name}:{f['sha256']}:{f['bytes']}\n".encode("utf-8"))
        agg_sha = h.hexdigest()
        agg_bytes = sum(f["bytes"] for f in input_files)

    outputs_sha = {
        "variant_assertions.parquet": hash_regular_file(out / "variant_assertions.parquet")[0],
        "assertions.parquet": hash_regular_file(out / "assertions.parquet")[0],
        "exclusions.csv": hash_regular_file(out / "exclusions.csv")[0],
    }
    summary = {
        "source_id": GWAS_CATALOG_SOURCE_ID,
        "upstream_release": upstream_release,
        "input_sha256": agg_sha,
        "input_bytes": agg_bytes,
        "input_files": input_files,
        "outputs_sha256": outputs_sha,
        "total_input_rows": total_rows,
        "rows": {
            "variant_assertions": v_tbl.num_rows,
            "backbone_assertions": a_tbl.num_rows,
        },
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode("utf-8"))
    return summary
