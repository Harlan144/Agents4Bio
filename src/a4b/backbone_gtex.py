"""GTEx v10 aggregate open-access eGenes & cis-eQTL summary importer (`open_core`, CC BY 4.0)."""

from __future__ import annotations

import collections
from collections.abc import Mapping, Sequence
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
    GtexTissueMapper,
    hash_regular_file,
    iter_bounded_lines,
    verify_file_sha256,
)
from a4b.imports import (
    BACKBONE_SCHEMAS,
    deduplicate_assertions,
    load_backbone_sources,
    write_backbone_table,
)

GTEX_SOURCE_ID = "gtex_v10_eqtl"
GTEX_PORTAL_URL = "https://gtexportal.org/home/downloads/adult-gtex/qtl"

_FORBIDDEN_GTEX_EXTS = (
    ".vcf", ".vcf.gz", ".bcf", ".bed", ".bim", ".fam", ".bgen", ".pgen", ".psam", ".pvar", ".ped", ".map",
)
_FORBIDDEN_GTEX_NAME_RE = re.compile(
    r"(dbgap|phs000424|genotype|individual|subject_level|sample_level|controlled|protected|dosage|phased)",
    re.IGNORECASE,
)
_FORBIDDEN_GTEX_COLS = frozenset({
    "subjid", "sampid", "iid", "fid", "pat", "mat", "genotype", "gt", "dosage", "ds", "format",
})
_GTEX_DONOR_OR_SAMPLE_RE = re.compile(
    r"(?<![A-Za-z0-9])GTEX-[A-Z0-9]{4,}(?:-[0-9]{4}-SM-[A-Z0-9]+)?(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_VCF_GENOTYPE_RE = re.compile(r"(?:^|[\s,;])(?:\.[/|]\.|[0-9][/|][0-9](?::[^\s,;]*)?)(?:$|[\s,;])")
_DBGAP_TEXT_RE = re.compile(r"(?:dbgap|phs000424)", re.IGNORECASE)
_ENSG_RE = re.compile(r"^(ENSG[0-9]{11})(?:\.[0-9]+)?$")
_RSID_RE = re.compile(r"^rs[0-9]+$", re.IGNORECASE)
_GTEX_NON_B38_RE = re.compile(r"(?:^|_)(?:b(?!38(?:$|_))[0-9]+|hg1[89]|grch37)(?:$|_)", re.IGNORECASE)
_GTEX_VAR_RE = re.compile(r"^(?:chr)?([0-9]{1,2}|X|Y|MT|M)_([0-9]+)_([ACGTN]+)_([ACGTN]+)(?:_b38)?$", re.IGNORECASE)


def _det_id(prefix: str, *parts: Any) -> str:
    payload = "|".join("" if p is None else str(p) for p in parts).encode("utf-8")
    return prefix + hashlib.sha1(payload).hexdigest()[:20]


def check_gtex_source_file(path: str | Path) -> Path:
    """Refuse symlinks, forbidden filenames, and any dbGaP/individual-level genotype files."""
    p = assert_no_symlink_components(path)
    if is_forbidden_backbone_filename(p):
        raise ValueError(f"{p}: forbidden backbone filename (textmining/integrated/predictions refused)")
    name_low = p.name.lower()
    if any(name_low.endswith(ext) for ext in _FORBIDDEN_GTEX_EXTS):
        raise ValueError(f"{p}: individual-level genotype file extension refused (open_core aggregate only)")
    anchor = p.anchor
    for part in p.parts:
        if part and part != anchor and _FORBIDDEN_GTEX_NAME_RE.search(part):
            raise ValueError(f"{p}: dbGaP / individual-level genotype path component {part!r} refused")
    return p


def _assert_no_dbgap_or_genotypes_in_header(fieldnames: Sequence[str], path: Path) -> None:
    for col in fieldnames:
        c = col.strip()
        clow = c.lower()
        if clow in _FORBIDDEN_GTEX_COLS:
            raise ValueError(f"{path}: individual-level/genotype column {c!r} refused (dbGaP prohibited)")
        if _GTEX_DONOR_OR_SAMPLE_RE.search(c):
            raise ValueError(f"{path}: GTEx individual donor/sample column {c!r} refused (dbGaP prohibited)")
        if _DBGAP_TEXT_RE.search(c):
            raise ValueError(f"{path}: dbGaP identifier in header {c!r} refused")


def _assert_no_dbgap_or_genotypes_in_row(row: Mapping[Any, Any], path: Path, lineno: int) -> None:
    for k, raw_v in row.items():
        if raw_v is None:
            continue
        vals = raw_v if isinstance(raw_v, list) else [raw_v]
        for item in vals:
            if not isinstance(item, str):
                continue
            val = item.strip()
            if not val:
                continue
            if _GTEX_DONOR_OR_SAMPLE_RE.search(val):
                raise ValueError(f"{path}:{lineno}: GTEx individual donor/sample ID {val!r} refused (dbGaP prohibited)")
            if _VCF_GENOTYPE_RE.search(val):
                raise ValueError(
                    f"{path}:{lineno}: individual genotype call {val!r} in {k!r} refused (dbGaP prohibited)"
                )
            if _DBGAP_TEXT_RE.search(val):
                raise ValueError(f"{path}:{lineno}: dbGaP reference {val!r} refused")
    if None in row:
        raise ValueError(f"{path}:{lineno}: malformed TSV row with extra tab-separated columns")


def _infer_tissue_from_filename(path: Path) -> str | None:
    name = path.name
    for suffix in (".gz", ".bz2", ".txt", ".tsv"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    m = re.match(r"^(.+?)\.(?:v[0-9]+|signif_variant_gene_pairs|eGenes|egenes|eqtls|cis_eqtl)", name, re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def _normalise_gtex_variant(raw_vid: str) -> str:
    vid = raw_vid.strip()
    if _GTEX_NON_B38_RE.search(vid):
        raise ValueError(f"non-GRCh38 GTEx variant build refused (only _b38 allowed): {vid!r}")
    m = _GTEX_VAR_RE.fullmatch(vid)
    if m:
        chrom = m.group(1).upper()
        if chrom == "M":
            chrom = "MT"
        return f"{chrom}_{m.group(2)}_{m.group(3).upper()}_{m.group(4).upper()}"
    raise ValueError(f"malformed or non-b38 GTEx variant_id refused (expected chrom_pos_ref_alt[_b38]): {vid!r}")


def _extract_rsid(row: Mapping[str, str]) -> str | None:
    for key in row:
        klow = key.lower()
        if klow in {"rsid", "rs_id"} or klow.startswith("rs_id_dbsnp"):
            val = (row.get(key) or "").strip()
            if _RSID_RE.fullmatch(val):
                return val.lower()
    return None


def _first_present(row: Mapping[str, str], candidates: Sequence[str]) -> str | None:
    lower_map = {k.lower(): v for k, v in row.items()}
    for c in candidates:
        v = lower_map.get(c.lower())
        if v is not None and str(v).strip() != "":
            return str(v).strip()
    return None


def build_gtex_eqtl_tables(
    out_dir: str | Path,
    *,
    upstream_release: str,
    egenes_files: Sequence[str | Path] | None = None,
    signif_pairs_files: Sequence[str | Path] | None = None,
    tissue_mapper: GtexTissueMapper | None = None,
    tissue_crosswalk_tsv: str | Path | None = None,
    tissue_override: str | None = None,
    max_qval: float = 0.05,
    max_pval: float = 1.0,
    emit_lead_variants_from_egenes: bool = True,
    licence_table: str | Path | None = None,
    expected_sha256_by_file: Mapping[str, str] | None = None,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
) -> dict[str, Any]:
    """Import GTEx v10 aggregate eGenes & cis-eQTL summary tables into `assertions.parquet` & `variant_assertions.parquet`."""
    upstream_release = require_upstream_release(upstream_release, source_id=GTEX_SOURCE_ID)
    eg_paths = [check_gtex_source_file(p) for p in (egenes_files or [])]
    sp_paths = [check_gtex_source_file(p) for p in (signif_pairs_files or [])]
    if not eg_paths and not sp_paths:
        raise ValueError("provide at least one file in egenes_files or signif_pairs_files")
    if not (0.0 < max_qval <= 1.0) or not math.isfinite(max_qval):
        raise ValueError(f"max_qval must be finite in (0, 1], got {max_qval!r}")
    if not (0.0 < max_pval <= 1.0) or not math.isfinite(max_pval):
        raise ValueError(f"max_pval must be finite in (0, 1], got {max_pval!r}")

    sources = load_backbone_sources(licence_table) if licence_table is not None else load_backbone_sources()
    src_meta = require_open_core_source(GTEX_SOURCE_ID, sources, channel="cis_eqtl_summary")

    mapper = tissue_mapper or (
        GtexTissueMapper.from_tsv(tissue_crosswalk_tsv, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
        if tissue_crosswalk_tsv is not None
        else GtexTissueMapper()
    )

    exp_map = {str(k): v for k, v in (expected_sha256_by_file or {}).items()}
    input_files: list[dict[str, Any]] = []
    for role, plist in (("egenes", eg_paths), ("signif_pairs", sp_paths)):
        for p in plist:
            exp_sha = exp_map.get(str(p)) or exp_map.get(p.name)
            sha, nbytes = verify_file_sha256(p, exp_sha, max_bytes=max_bytes)
            input_files.append({"role": role, "path": str(p), "sha256": sha, "bytes": nbytes})
    if tissue_crosswalk_tsv is not None:
        tc_p = assert_no_symlink_components(tissue_crosswalk_tsv)
        tc_sha, tc_bytes = verify_file_sha256(tc_p, exp_map.get(str(tc_p)) or exp_map.get(tc_p.name), max_bytes=max_bytes)
        input_files.append({"role": "tissue_crosswalk_tsv", "path": str(tc_p), "sha256": tc_sha, "bytes": tc_bytes})
    elif tissue_mapper is not None:
        tm_sha, tm_bytes = mapper.content_sha256()
        input_files.append({"role": "tissue_mapper", "path": "<in-memory:GtexTissueMapper>", "sha256": tm_sha, "bytes": tm_bytes})

    out = prepare_out_dir(out_dir, ["assertions.parquet", "variant_assertions.parquet", "exclusions.csv", "build_summary.json"])

    excl_counts: collections.Counter[tuple[str, str]] = collections.Counter()
    excl_examples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)

    def record_excl(table_name: str, reason: str, example: str) -> None:
        key = (table_name, reason)
        excl_counts[key] += 1
        if len(excl_examples[key]) < 10:
            excl_examples[key].append(example)

    assertion_candidates: list[dict[str, Any]] = []
    variant_candidates: list[dict[str, Any]] = []
    total_rows = 0
    total_egenes_lines = 0
    total_sp_lines = 0
    emitted_lead_variants = 0

    def _resolve_row_tissue(row: Mapping[str, str], file_tissue: str | None) -> tuple[str, str, str, str] | None:
        raw_t = tissue_override or _first_present(row, ("tissue", "tissue_id", "smtsd", "biosample")) or file_tissue
        if not raw_t:
            return None
        return mapper.resolve(raw_t)

    for p in eg_paths:
        file_tissue = _infer_tissue_from_filename(p)
        raw_lines = [ln for ln in iter_bounded_lines(p, max_bytes=max_bytes, max_line_bytes=max_line_bytes) if ln.strip()]
        if not raw_lines:
            raise ValueError(f"{p}: empty header")
        total_egenes_lines += len(raw_lines) - 1
        reader = csv.DictReader(raw_lines, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not reader.fieldnames:
            raise ValueError(f"{p}: empty header")
        _assert_no_dbgap_or_genotypes_in_header(reader.fieldnames, p)
        cols_low = {c.lower() for c in reader.fieldnames}
        if not (cols_low & {"gene_id", "phenotype_id"}):
            raise ValueError(f"{p}: missing required gene_id/phenotype_id column")
        if not (cols_low & {"qval", "pval_beta", "pval_nominal"}):
            raise ValueError(f"{p}: missing required qval/pval_beta/pval_nominal column")

        for lineno, row in enumerate(reader, 2):
            total_rows += 1
            _assert_no_dbgap_or_genotypes_in_row(row, p, lineno)
            raw_gene = _first_present(row, ("gene_id", "phenotype_id")) or ""
            gm = _ENSG_RE.fullmatch(raw_gene)
            if not gm:
                record_excl("backbone_assertions", "invalid or non-Ensembl gene_id", raw_gene or f"{p.name}:{lineno}")
                continue
            ensg_id = gm.group(1)

            raw_tissue_token = tissue_override or _first_present(row, ("tissue", "tissue_id", "smtsd", "biosample")) or file_tissue
            if not raw_tissue_token:
                raise ValueError(f"{p}:{lineno}: cannot determine GTEx tissue from row or filename {p.name!r}")
            tmap = _resolve_row_tissue(row, file_tissue)
            if tmap is None:
                record_excl("backbone_assertions", "unmapped GTEx tissue to UBERON/CL", raw_tissue_token)
                continue
            t_code, bio_id, bio_name, bio_type = tmap

            qval_raw = _first_present(row, ("qval",))
            pbeta_raw = _first_present(row, ("pval_beta",))
            pnom_raw = _first_present(row, ("pval_nominal",))
            qval: float | None = None
            pval: float | None = None
            try:
                if qval_raw is not None:
                    qval = float(qval_raw)
                p_pick = pbeta_raw if pbeta_raw is not None else pnom_raw
                if p_pick is not None:
                    pval = float(p_pick)
            except ValueError:
                record_excl("backbone_assertions", "invalid numeric qval/pval in eGenes", f"{ensg_id}@{t_code}")
                continue
            if (qval is not None and (not math.isfinite(qval) or qval < 0.0 or qval > 1.0)) or (
                pval is not None and (not math.isfinite(pval) or pval < 0.0 or pval > 1.0)
            ):
                record_excl("backbone_assertions", "non-finite or out-of-range qval/pval", f"{ensg_id}@{t_code}")
                continue
            if qval is None and pval is None:
                record_excl("backbone_assertions", "missing qval, pval_beta, and pval_nominal in eGenes", f"{ensg_id}@{t_code}")
                continue
            if qval is not None and qval > max_qval:
                record_excl("backbone_assertions", f"eGene qval above {max_qval}", f"{ensg_id}@{t_code} (q={qval})")
                continue
            if pval is not None and pval > max_pval:
                record_excl("backbone_assertions", f"eGene pval above {max_pval}", f"{ensg_id}@{t_code} (p={pval})")
                continue

            slope_raw = _first_present(row, ("slope",))
            slope: float | None = None
            if slope_raw is not None:
                try:
                    slope = float(slope_raw)
                except ValueError:
                    slope = math.nan
                if not math.isfinite(slope):
                    record_excl("backbone_assertions", "non-finite eGene slope", f"{ensg_id}@{t_code}")
                    continue

            gene_name = _first_present(row, ("gene_name", "gene_symbol"))
            lead_var_raw = _first_present(row, ("variant_id",))
            lead_var = _normalise_gtex_variant(lead_var_raw) if lead_var_raw else None
            rsid = _extract_rsid(row)
            detail = {
                "tissue_code": t_code,
                "qval": qval,
                "pval_beta": float(pbeta_raw) if pbeta_raw is not None else None,
                "pval_nominal": float(pnom_raw) if pnom_raw is not None else None,
                "slope": slope,
                "lead_variant_id": lead_var,
                "rsid": rsid,
                "genome_build": "GRCh38",
            }
            detail_json = json.dumps(detail, sort_keys=True)
            is_cell = bio_type == "cell_type"
            score_val = qval if qval is not None else pval
            assertion_candidates.append({
                "assertion_id": _det_id("gtex-a-", upstream_release, ensg_id, bio_id, t_code, detail_json),
                "subject_id": ensg_id,
                "subject_type": "gene",
                "subject_name": gene_name,
                "object_id": bio_id,
                "object_type": bio_type,
                "object_name": bio_name,
                "relationship_type": None,
                "relationship_source": "gtex_v10.egene",
                "tissue_id": None if is_cell else bio_id,
                "cell_type_id": bio_id if is_cell else None,
                "original_source": GTEX_SOURCE_ID,
                "aggregator": "direct",
                "release": upstream_release,
                "score": float(score_val) if score_val is not None else None,
                "evidence_type": "egene_qval" if qval is not None else "egene_pval",
                "publication_ids": [],
                "source_detail": detail_json,
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
                "evidence_channel": "cis_eqtl_summary",
                "negated": False,
                "upstream_release": upstream_release,
            })

            if emit_lead_variants_from_egenes and lead_var is not None:
                emitted_lead_variants += 1
                p_var = float(pnom_raw) if pnom_raw is not None else pval
                study_id = f"GTEx_v10_{t_code}"
                v_det = json.dumps({
                    "tissue_code": t_code,
                    "qval": qval,
                    "pval_beta": detail["pval_beta"],
                    "from_egenes_lead": True,
                }, sort_keys=True)
                variant_candidates.append({
                    "assertion_id": _det_id("gtex-v-", upstream_release, study_id, lead_var, ensg_id, bio_id, v_det),
                    "variant_id": lead_var,
                    "rsid": rsid,
                    "subject_id": ensg_id,
                    "subject_type": "gene",
                    "subject_name": gene_name,
                    "object_id": bio_id,
                    "object_type": bio_type,
                    "object_name": bio_name,
                    "relationship_source": "gtex_v10.cis_eqtl",
                    "study_id": study_id,
                    "project_id": "GTEx-v10",
                    "beta": slope,
                    "p_value": p_var,
                    "finemapping_method": None,
                    "confidence": None,
                    "biosample_id": bio_id,
                    "biosample_name": bio_name,
                    "publication_ids": [],
                    "original_source": GTEX_SOURCE_ID,
                    "aggregator": "direct",
                    "release": upstream_release,
                    "upstream_release": upstream_release,
                    "evidence_channel": "cis_eqtl_summary",
                    "source_detail": v_det,
                    "source_tier": "T0",
                    "licence": src_meta["licence_as_read"],
                    "licence_layer": src_meta["licence_layer"],
                })

    for p in sp_paths:
        file_tissue = _infer_tissue_from_filename(p)
        raw_lines = [ln for ln in iter_bounded_lines(p, max_bytes=max_bytes, max_line_bytes=max_line_bytes) if ln.strip()]
        if not raw_lines:
            raise ValueError(f"{p}: empty header")
        total_sp_lines += len(raw_lines) - 1
        reader = csv.DictReader(raw_lines, delimiter="\t", quoting=csv.QUOTE_NONE)
        if not reader.fieldnames:
            raise ValueError(f"{p}: empty header")
        _assert_no_dbgap_or_genotypes_in_header(reader.fieldnames, p)
        cols_low = {c.lower() for c in reader.fieldnames}
        required_sp = {"variant_id", "gene_id", "pval_nominal", "slope"}
        if not required_sp.issubset(cols_low):
            missing = sorted(required_sp - cols_low)
            raise ValueError(f"{p}: missing required GTEx signif_pairs columns {missing}")

        for lineno, row in enumerate(reader, 2):
            total_rows += 1
            _assert_no_dbgap_or_genotypes_in_row(row, p, lineno)
            raw_gene = _first_present(row, ("gene_id",)) or ""
            gm = _ENSG_RE.fullmatch(raw_gene)
            if not gm:
                record_excl("variant_assertions", "invalid or non-Ensembl gene_id", raw_gene or f"{p.name}:{lineno}")
                continue
            ensg_id = gm.group(1)

            raw_vid = _first_present(row, ("variant_id",))
            if not raw_vid:
                record_excl("variant_assertions", "missing variant_id", f"{ensg_id}@{p.name}:{lineno}")
                continue
            variant_id = _normalise_gtex_variant(raw_vid)

            raw_tissue_token = tissue_override or _first_present(row, ("tissue", "tissue_id", "smtsd", "biosample")) or file_tissue
            if not raw_tissue_token:
                raise ValueError(f"{p}:{lineno}: cannot determine GTEx tissue from row or filename {p.name!r}")
            tmap = _resolve_row_tissue(row, file_tissue)
            if tmap is None:
                record_excl("variant_assertions", "unmapped GTEx tissue to UBERON/CL", raw_tissue_token)
                continue
            t_code, bio_id, bio_name, bio_type = tmap

            try:
                pval = float(_first_present(row, ("pval_nominal",)) or "")
                slope = float(_first_present(row, ("slope",)) or "")
            except ValueError:
                record_excl("variant_assertions", "invalid numeric pval_nominal/slope", f"{variant_id}->{ensg_id}")
                continue
            if not math.isfinite(pval) or pval < 0.0 or pval > 1.0 or not math.isfinite(slope):
                record_excl("variant_assertions", "non-finite or out-of-range pval_nominal/slope", f"{variant_id}->{ensg_id}")
                continue
            if pval > max_pval:
                record_excl("variant_assertions", f"cis-eQTL pval above {max_pval}", f"{variant_id}->{ensg_id}")
                continue

            gene_name = _first_present(row, ("gene_name", "gene_symbol"))
            rsid = _extract_rsid(row)
            study_id = f"GTEx_v10_{t_code}"
            detail = {
                "tissue_code": t_code,
                "tss_distance": _first_present(row, ("tss_distance",)),
                "maf": _first_present(row, ("maf",)),
                "slope_se": _first_present(row, ("slope_se",)),
                "pval_nominal_threshold": _first_present(row, ("pval_nominal_threshold",)),
                "genome_build": "GRCh38",
            }
            detail_json = json.dumps(detail, sort_keys=True)
            variant_candidates.append({
                "assertion_id": _det_id("gtex-v-", upstream_release, study_id, variant_id, ensg_id, bio_id, detail_json),
                "variant_id": variant_id,
                "rsid": rsid,
                "subject_id": ensg_id,
                "subject_type": "gene",
                "subject_name": gene_name,
                "object_id": bio_id,
                "object_type": bio_type,
                "object_name": bio_name,
                "relationship_source": "gtex_v10.cis_eqtl",
                "study_id": study_id,
                "project_id": "GTEx-v10",
                "beta": slope,
                "p_value": pval,
                "finemapping_method": None,
                "confidence": None,
                "biosample_id": bio_id,
                "biosample_name": bio_name,
                "publication_ids": [],
                "original_source": GTEX_SOURCE_ID,
                "aggregator": "direct",
                "release": upstream_release,
                "upstream_release": upstream_release,
                "evidence_channel": "cis_eqtl_summary",
                "source_detail": detail_json,
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
            })

    assertion_candidates.sort(key=lambda r: (r["score"] if r["score"] is not None else 1.0, r["assertion_id"]))
    assertion_rows, a_dedup_excl = deduplicate_assertions(assertion_candidates)
    for rec in a_dedup_excl:
        record_excl("backbone_assertions", rec["reason"], "; ".join(rec["examples"]))

    # Collapse duplicate variant rows (e.g., signif_pairs + lead variant from eGenes) keeping smallest p_value.
    variant_candidates.sort(key=lambda r: (
        r["p_value"] if r["p_value"] is not None else 1.0,
        json.loads(r["source_detail"]).get("from_egenes_lead", False),
        r["assertion_id"],
    ))
    seen_vkeys: set[tuple[str, str, str, str]] = set()
    variant_rows: list[dict[str, Any]] = []
    for r in variant_candidates:
        vkey = (r["variant_id"], r["subject_id"], r["object_id"], r["study_id"])
        if vkey in seen_vkeys:
            record_excl("variant_assertions", "duplicate GTEx variant-gene-tissue row collapsed", f"{r['study_id']}:{r['variant_id']}->{r['subject_id']}")
            continue
        seen_vkeys.add(vkey)
        variant_rows.append(r)

    assertion_excl_total = sum(cnt for (tbl, _), cnt in excl_counts.items() if tbl == "backbone_assertions")
    variant_excl_total = sum(cnt for (tbl, _), cnt in excl_counts.items() if tbl == "variant_assertions")
    if total_rows != total_egenes_lines + total_sp_lines:
        raise ValueError(
            f"GTEx row count mismatch: {total_rows} != {total_egenes_lines + total_sp_lines}"
        )
    if len(assertion_rows) + assertion_excl_total != total_egenes_lines:
        raise ValueError(
            f"GTEx eGenes accounting mismatch: {len(assertion_rows)} + {assertion_excl_total} != {total_egenes_lines}"
        )
    if len(variant_rows) + variant_excl_total != total_sp_lines + emitted_lead_variants:
        raise ValueError(
            f"GTEx variant accounting mismatch: {len(variant_rows)} + {variant_excl_total} != {total_sp_lines} + {emitted_lead_variants}"
        )

    exclusions = [
        {
            "table": tbl,
            "source": GTEX_SOURCE_ID,
            "reason": reason,
            "count": count,
            "examples": [sanitize_csv_cell(str(x)) for x in excl_examples[(tbl, reason)]],
        }
        for (tbl, reason), count in sorted(excl_counts.items())
    ]
    for reason, count in sorted(mapper.skipped_counts.items()):
        if count > 0:
            exclusions.append({
                "table": "mapping_input",
                "source": GTEX_SOURCE_ID,
                "reason": reason,
                "count": count,
                "examples": [sanitize_csv_cell(str(x)) for x in mapper.skipped_examples.get(reason, [])],
            })

    a_tbl = pa.Table.from_pylist(assertion_rows, schema=BACKBONE_SCHEMAS["backbone_assertions"])
    v_tbl = pa.Table.from_pylist(variant_rows, schema=BACKBONE_SCHEMAS["variant_assertions"])
    write_backbone_table(a_tbl, out / "assertions.parquet", "backbone_assertions", sources_table=sources)
    write_backbone_table(v_tbl, out / "variant_assertions.parquet", "variant_assertions", sources_table=sources)

    csv_buf = io.StringIO()
    w = csv.writer(csv_buf)
    w.writerow(["table", "source", "reason", "count", "examples"])
    for e in exclusions:
        examples_cell = sanitize_csv_cell("; ".join(sanitize_csv_cell(str(x)) for x in e["examples"]))
        w.writerow([e["table"], e["source"], e["reason"], e["count"], examples_cell])
    write_bytes_new(out / "exclusions.csv", csv_buf.getvalue().encode("utf-8"))

    if len(input_files) == 1:
        agg_sha, agg_bytes = input_files[0]["sha256"], input_files[0]["bytes"]
    else:
        h = hashlib.sha256()
        for f in sorted(input_files, key=lambda x: (x["role"], Path(x["path"]).name, x["sha256"], x["bytes"])):
            h.update(f"{f['role']}:{Path(f['path']).name}:{f['sha256']}:{f['bytes']}\n".encode("utf-8"))
        agg_sha = h.hexdigest()
        agg_bytes = sum(f["bytes"] for f in input_files)

    outputs_sha = {
        "assertions.parquet": hash_regular_file(out / "assertions.parquet")[0],
        "variant_assertions.parquet": hash_regular_file(out / "variant_assertions.parquet")[0],
        "exclusions.csv": hash_regular_file(out / "exclusions.csv")[0],
    }
    summary = {
        "source_id": GTEX_SOURCE_ID,
        "upstream_release": upstream_release,
        "input_sha256": agg_sha,
        "input_bytes": agg_bytes,
        "input_files": input_files,
        "outputs_sha256": outputs_sha,
        "total_input_rows": total_rows,
        "rows": {
            "backbone_assertions": a_tbl.num_rows,
            "variant_assertions": v_tbl.num_rows,
        },
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode("utf-8"))
    return summary
