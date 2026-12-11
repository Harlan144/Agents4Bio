"""Jensen Lab COMPARTMENTS and TISSUES importers (`open_core`, CC BY 4.0 + HPA)."""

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
    GO_OPEN_CORE_CODES,
    JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST,
    JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST,
    JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST,
    JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST,
    JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST,
    assert_no_symlink_components,
    prepare_out_dir,
    require_open_core_source,
    require_upstream_release,
    sanitize_csv_cell,
    write_bytes_new,
)
from a4b.backbone_crosswalks import (
    MAX_BACKBONE_INPUT_BYTES,
    MAX_BACKBONE_LINE_BYTES,
    BtoCrosswalk,
    EnspGeneResolver,
    GoOntology,
    hash_regular_file,
    iter_bounded_lines,
    verify_file_sha256,
)
from a4b.backbone_release import (
    JENSEN_ROOT_TERMS,
    check_jensen_source_file,
    is_allowed_jensen_tissue_experiment_source,
    should_keep_jensen_knowledge_row,
)
from a4b.imports import (
    BACKBONE_SCHEMAS,
    deduplicate_assertions,
    load_backbone_sources,
    write_backbone_table,
)

JENSEN_COMPARTMENTS_SOURCE_ID = "jensen_compartments"
JENSEN_TISSUES_SOURCE_ID = "jensen_tissues"

JENSEN_COMPARTMENTS_KNOWLEDGE_URL = "https://download.jensenlab.org/human_compartment_knowledge_full.tsv"
JENSEN_COMPARTMENTS_EXPERIMENTS_URL = "https://download.jensenlab.org/human_compartment_experiments_full.tsv"
JENSEN_TISSUES_KNOWLEDGE_URL = "https://download.jensenlab.org/human_tissue_knowledge_full.tsv"
JENSEN_TISSUES_EXPERIMENTS_URL = "https://download.jensenlab.org/human_tissue_experiments_full.tsv"

_JENSEN_TISSUES_KNOWLEDGE_CODES = JENSEN_TISSUES_KNOWLEDGE_CODE_ALLOWLIST

_GO_ID_RE = re.compile(r"^GO:[0-9]{7}$")
_EXPR_VALUE_UNIT_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-z0-9_/%.-]+)?\s*$")


def _det_id(prefix: str, *parts: Any) -> str:
    payload = "|".join("" if p is None else str(p) for p in parts).encode("utf-8")
    return prefix + hashlib.sha1(payload).hexdigest()[:20]


def _resolve_ensp_provider(
    *,
    resolver: EnspGeneResolver | None,
    ensp_tsv: str | Path | None,
    gtf_path: str | Path | None,
    registry_db: str | Path | None,
    max_bytes: int,
    max_line_bytes: int,
) -> EnspGeneResolver:
    if resolver is not None:
        return resolver
    if ensp_tsv is not None:
        return EnspGeneResolver.from_tsv(ensp_tsv, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
    if gtf_path is not None:
        return EnspGeneResolver.from_gtf(gtf_path, max_bytes=max_bytes, max_line_bytes=max_line_bytes)
    if registry_db is not None:
        return EnspGeneResolver.from_sqlite(registry_db)
    raise ValueError("provide resolver, ensp_tsv, gtf_path, or registry_db to resolve ENSP -> ENSG")


def _combined_inputs_provenance(inputs: list[tuple[str, Path, str, int]]) -> tuple[str, int, list[dict[str, Any]]]:
    """Compute a deterministic, path-independent aggregate SHA-256 and total bytes across 1..N input files."""
    if len(inputs) == 1:
        label, p, sha, nbytes = inputs[0]
        return sha, nbytes, [{"role": label, "path": str(p), "sha256": sha, "bytes": nbytes}]
    h = hashlib.sha256()
    total = 0
    files_meta: list[dict[str, Any]] = []
    for label, p, sha, nbytes in sorted(inputs, key=lambda item: (item[0], item[1].name, item[2], item[3])):
        h.update(f"{label}:{p.name}:{sha}:{nbytes}\n".encode("utf-8"))
        total += nbytes
        files_meta.append({"role": label, "path": str(p), "sha256": sha, "bytes": nbytes})
    return h.hexdigest(), total, files_meta


def _write_exclusions_csv(path: Path, exclusions: list[dict[str, Any]]) -> None:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["table", "source", "reason", "count", "examples"])
    for e in exclusions:
        examples_cell = sanitize_csv_cell("; ".join(sanitize_csv_cell(str(x)) for x in e["examples"]))
        w.writerow([e["table"], e["source"], e["reason"], int(e["count"]), examples_cell])
    write_bytes_new(path, buf.getvalue().encode("utf-8"))


def _append_mapping_skipped_exclusions(
    exclusions: list[dict[str, Any]],
    source_id: str,
    *objs: Any,
) -> None:
    for obj in objs:
        for reason, count in sorted(getattr(obj, "skipped_counts", {}).items()):
            if count > 0:
                examples = list(getattr(obj, "skipped_examples", {}).get(reason, []))
                exclusions.append({
                    "table": "mapping_input",
                    "source": source_id,
                    "reason": reason,
                    "count": count,
                    "examples": [sanitize_csv_cell(str(x)) for x in examples],
                })


def _is_jensen_header(cols: list[str]) -> bool:
    if len(cols) < 7:
        return False
    c0 = cols[0].strip().lower()
    c2 = cols[2].strip().lower()
    return c0 in {"protein", "protein_id", "ensp", "ensembl_protein_id", "#protein"} or c2 in {
        "go_id", "bto_id", "term_id", "term", "compartment_id", "tissue_id",
    }


def _parse_jensen_evidence_qualifier(ev_code: str) -> tuple[bool, str | None]:
    tokens = [t.strip() for t in ev_code.split("|") if t.strip()]
    negated = any(t.upper() == "NOT" for t in tokens)
    rel_tokens = [t.upper() for t in tokens if t.upper() != "NOT"]
    if not rel_tokens:
        return negated, None
    return negated, "|".join(rel_tokens)


def _parse_finite_float(raw: str, *, context: str) -> float:
    try:
        val = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{context}: invalid numeric score {raw!r}") from exc
    if not math.isfinite(val):
        raise ValueError(f"{context}: non-finite numeric score {raw!r}")
    return val


def build_jensen_compartments_tables(
    out_dir: str | Path,
    *,
    upstream_release: str,
    knowledge_tsv: str | Path | None = None,
    experiments_tsv: str | Path | None = None,
    resolver: EnspGeneResolver | None = None,
    ensp_tsv: str | Path | None = None,
    gtf_path: str | Path | None = None,
    registry_db: str | Path | None = None,
    go_ontology: GoOntology | None = None,
    go_obo: str | Path | None = None,
    min_knowledge_score: float = 3.0,
    min_experiment_score: float = 2.0,
    licence_table: str | Path | None = None,
    expected_knowledge_sha256: str | None = None,
    expected_experiments_sha256: str | None = None,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
) -> dict[str, Any]:
    """Import Jensen COMPARTMENTS knowledge (GO_OPEN_CORE_CODES + allowlisted source_db) and HPA experiments."""
    upstream_release = require_upstream_release(upstream_release, source_id=JENSEN_COMPARTMENTS_SOURCE_ID)
    if knowledge_tsv is None and experiments_tsv is None:
        raise ValueError("provide at least one of knowledge_tsv or experiments_tsv")
    if expected_knowledge_sha256 is not None and knowledge_tsv is None:
        raise ValueError("expected_knowledge_sha256 provided without knowledge_tsv")
    if expected_experiments_sha256 is not None and experiments_tsv is None:
        raise ValueError("expected_experiments_sha256 provided without experiments_tsv")

    sources = load_backbone_sources(licence_table) if licence_table is not None else load_backbone_sources()
    src_meta = require_open_core_source(JENSEN_COMPARTMENTS_SOURCE_ID, sources, channel="curated_knowledge")

    ensp_res = _resolve_ensp_provider(
        resolver=resolver, ensp_tsv=ensp_tsv, gtf_path=gtf_path, registry_db=registry_db,
        max_bytes=max_bytes, max_line_bytes=max_line_bytes,
    )
    go_onto = go_ontology or (
        GoOntology.from_obo(go_obo, max_bytes=max_bytes, max_line_bytes=max_line_bytes) if go_obo is not None else None
    )

    inputs_meta: list[tuple[str, Path, str, int]] = []
    if knowledge_tsv is not None:
        kp = check_jensen_source_file(knowledge_tsv)
        k_sha, k_bytes = verify_file_sha256(kp, expected_knowledge_sha256, max_bytes=max_bytes)
        inputs_meta.append(("knowledge", kp, k_sha, k_bytes))
    if experiments_tsv is not None:
        ep = check_jensen_source_file(experiments_tsv)
        e_sha, e_bytes = verify_file_sha256(ep, expected_experiments_sha256, max_bytes=max_bytes)
        inputs_meta.append(("experiments", ep, e_sha, e_bytes))
    if ensp_tsv is not None:
        ep_map = assert_no_symlink_components(ensp_tsv)
        m_sha, m_bytes = verify_file_sha256(ep_map, max_bytes=max_bytes)
        inputs_meta.append(("ensp_tsv", ep_map, m_sha, m_bytes))
    elif gtf_path is not None:
        gp_map = assert_no_symlink_components(gtf_path)
        m_sha, m_bytes = verify_file_sha256(gp_map, max_bytes=max_bytes)
        inputs_meta.append(("gtf", gp_map, m_sha, m_bytes))
    elif registry_db is not None:
        rp_map = assert_no_symlink_components(registry_db)
        m_sha, m_bytes = verify_file_sha256(rp_map, max_bytes=None)
        inputs_meta.append(("registry_db", rp_map, m_sha, m_bytes))
    else:
        m_sha, m_bytes = ensp_res.content_sha256()
        inputs_meta.append(("ensp_resolver", Path("<in-memory:EnspGeneResolver>"), m_sha, m_bytes))
    if go_obo is not None:
        gob_p = assert_no_symlink_components(go_obo)
        g_sha, g_bytes = verify_file_sha256(gob_p, max_bytes=max_bytes)
        inputs_meta.append(("go_obo", gob_p, g_sha, g_bytes))
    elif go_ontology is not None:
        g_sha, g_bytes = go_onto.content_sha256()
        inputs_meta.append(("go_ontology", Path("<in-memory:GoOntology>"), g_sha, g_bytes))

    out = prepare_out_dir(out_dir, ["assertions.parquet", "exclusions.csv", "build_summary.json"])

    excl_counts: collections.Counter[str] = collections.Counter()
    excl_examples: dict[str, list[str]] = collections.defaultdict(list)

    def record_excl(reason: str, example: str) -> None:
        excl_counts[reason] += 1
        if len(excl_examples[reason]) < 10:
            excl_examples[reason].append(example)

    candidate_rows: list[dict[str, Any]] = []
    total_input_rows = 0

    def _emit_row(
        *,
        channel_file: str,
        ensp: str,
        raw_symbol: str,
        raw_go_id: str,
        raw_go_name: str,
        source_db: str,
        ev_or_raw: str,
        score: float,
        negated: bool = False,
        raw_qualifier: str | None = None,
    ) -> None:
        if go_onto is not None:
            go_id, go_reason = go_onto.resolve_id(raw_go_id)
            if go_reason is not None or go_id is None:
                record_excl(go_reason or "invalid GO term", f"{ensp}->{raw_go_id}")
                return
            go_name = go_onto.term_name(go_id) or raw_go_name or None
        else:
            go_id = raw_go_id.strip()
            if not _GO_ID_RE.fullmatch(go_id):
                record_excl("invalid GO ID format", f"{ensp}->{raw_go_id}")
                return
            if go_id in JENSEN_ROOT_TERMS:
                record_excl(f"uninformative root ontology term {go_id}", f"{ensp}->{go_id}")
                return
            go_name = raw_go_name or None

        resolved = ensp_res.resolve_ensp(ensp)
        if resolved is None:
            reason = (
                "ambiguous ENSP protein ID (maps to multiple human Ensembl genes)"
                if ensp_res.is_ambiguous(ensp)
                else "unresolved ENSP protein ID"
            )
            record_excl(reason, f"{ensp} ({raw_symbol})")
            return

        ensg_id, reg_symbol = resolved
        detail: dict[str, Any] = {
            "channel_file": channel_file,
            "source_db": source_db,
            "ensp_id": ensp,
        }
        if channel_file == "knowledge":
            detail["evidence_code"] = ev_or_raw
            if raw_qualifier and raw_qualifier != ev_or_raw:
                detail["qualifier"] = raw_qualifier
            ev_type = ev_or_raw
        else:
            detail["source_score"] = ev_or_raw
            ev_type = source_db
        detail_json = json.dumps(detail, sort_keys=True)
        rel_source = "NOT|located_in" if negated else "located_in"
        rel_type = None if negated else "localizes_to"

        candidate_rows.append({
            "assertion_id": _det_id(
                "jc-a-", upstream_release, JENSEN_COMPARTMENTS_SOURCE_ID, ensg_id, rel_source, go_id, detail_json
            ),
            "subject_id": ensg_id,
            "subject_type": "gene",
            "subject_name": reg_symbol or raw_symbol or None,
            "object_id": go_id,
            "object_type": "cellular_component",
            "object_name": go_name,
            "relationship_type": rel_type,
            "relationship_source": rel_source,
            "tissue_id": None,
            "cell_type_id": None,
            "original_source": JENSEN_COMPARTMENTS_SOURCE_ID,
            "aggregator": "direct",
            "release": upstream_release,
            "score": float(score),
            "evidence_type": ev_type,
            "publication_ids": [],
            "source_detail": detail_json,
            "source_tier": "T0",
            "licence": src_meta["licence_as_read"],
            "licence_layer": src_meta["licence_layer"],
            "evidence_channel": "curated_knowledge",
            "negated": negated,
            "upstream_release": upstream_release,
        })

    if knowledge_tsv is not None:
        kp = Path(knowledge_tsv)
        for lineno, line in enumerate(iter_bounded_lines(kp, max_bytes=max_bytes, max_line_bytes=max_line_bytes), 1):
            if not line.strip():
                continue
            cols = line.split("\t")
            if lineno == 1 and _is_jensen_header(cols):
                continue
            if len(cols) != 7:
                raise ValueError(f"{kp}:{lineno}: expected 7 tab-separated columns, got {len(cols)}")
            total_input_rows += 1
            ensp, symbol, go_id, go_name, source_db, ev_code, score_raw = [c.strip() for c in cols]
            score = _parse_finite_float(score_raw, context=f"{kp}:{lineno}")
            negated, clean_ev = _parse_jensen_evidence_qualifier(ev_code)
            if clean_ev is None:
                record_excl("invalid or bare NOT evidence qualifier in Jensen knowledge", f"{ensp}->{go_id} ({ev_code})")
                continue
            keep, reason = should_keep_jensen_knowledge_row(
                clean_ev,
                go_id,
                score,
                min_score=min_knowledge_score,
                source_db=source_db,
                allowed_codes=JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST,
                allowed_source_dbs=JENSEN_COMPARTMENTS_KNOWLEDGE_SOURCE_ALLOWLIST,
            )
            if not keep:
                record_excl(reason or "filtered Jensen knowledge row", f"{ensp}->{go_id} ({source_db}:{ev_code})")
                continue
            _emit_row(
                channel_file="knowledge",
                ensp=ensp,
                raw_symbol=symbol,
                raw_go_id=go_id,
                raw_go_name=go_name,
                source_db=source_db,
                ev_or_raw=clean_ev,
                score=score,
                negated=negated,
                raw_qualifier=ev_code,
            )

    if experiments_tsv is not None:
        ep = Path(experiments_tsv)
        for lineno, line in enumerate(iter_bounded_lines(ep, max_bytes=max_bytes, max_line_bytes=max_line_bytes), 1):
            if not line.strip():
                continue
            cols = line.split("\t")
            if lineno == 1 and _is_jensen_header(cols):
                continue
            if len(cols) != 7:
                raise ValueError(f"{ep}:{lineno}: expected 7 tab-separated columns, got {len(cols)}")
            total_input_rows += 1
            ensp, symbol, go_id, go_name, source_db, source_score, conf_raw = [c.strip() for c in cols]
            score = _parse_finite_float(conf_raw, context=f"{ep}:{lineno}")
            if source_db not in JENSEN_COMPARTMENTS_EXPERIMENTS_ALLOWLIST:
                record_excl(f"excluded non-HPA compartment experiment source {source_db!r}", f"{ensp}->{go_id}")
                continue
            if go_id in JENSEN_ROOT_TERMS:
                record_excl(f"uninformative root ontology term {go_id}", f"{ensp}->{go_id}")
                continue
            if score < min_experiment_score:
                record_excl(f"Jensen experiment confidence below {min_experiment_score}", f"{ensp}->{go_id}")
                continue
            _emit_row(
                channel_file="experiments",
                ensp=ensp,
                raw_symbol=symbol,
                raw_go_id=go_id,
                raw_go_name=go_name,
                source_db=source_db,
                ev_or_raw=source_score,
                score=score,
            )

    # Sort descending by score so deduplicate_assertions retains the highest-confidence assertion deterministically.
    candidate_rows.sort(key=lambda r: (-(r["score"] or 0.0), r["assertion_id"]))
    deduped, dedup_excl = deduplicate_assertions(candidate_rows)

    exclusions: list[dict[str, Any]] = [
        {
            "table": "backbone_assertions",
            "source": JENSEN_COMPARTMENTS_SOURCE_ID,
            "reason": reason,
            "count": count,
            "examples": excl_examples[reason],
        }
        for reason, count in sorted(excl_counts.items())
    ]
    for rec in dedup_excl:
        exclusions.append({**rec, "source": JENSEN_COMPARTMENTS_SOURCE_ID})
    _append_mapping_skipped_exclusions(exclusions, JENSEN_COMPARTMENTS_SOURCE_ID, ensp_res)

    tbl = pa.Table.from_pylist(deduped, schema=BACKBONE_SCHEMAS["backbone_assertions"])
    write_backbone_table(tbl, out / "assertions.parquet", "backbone_assertions", sources_table=sources)
    _write_exclusions_csv(out / "exclusions.csv", exclusions)

    agg_sha, agg_bytes, files_meta = _combined_inputs_provenance(inputs_meta)
    outputs_sha = {
        "assertions.parquet": hash_regular_file(out / "assertions.parquet")[0],
        "exclusions.csv": hash_regular_file(out / "exclusions.csv")[0],
    }
    summary = {
        "source_id": JENSEN_COMPARTMENTS_SOURCE_ID,
        "upstream_release": upstream_release,
        "input_sha256": agg_sha,
        "input_bytes": agg_bytes,
        "input_files": files_meta,
        "outputs_sha256": outputs_sha,
        "total_input_rows": total_input_rows,
        "rows": {"backbone_assertions": tbl.num_rows},
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode("utf-8"))
    return summary


def _parse_expr_value_and_unit(raw_expr: str, fallback_score: float) -> tuple[float, str, str]:
    m = _EXPR_VALUE_UNIT_RE.fullmatch(raw_expr)
    if m:
        val = float(m.group(1))
        if math.isfinite(val):
            unit = m.group(2) or "expression_unit"
            return val, unit, "expression_value"
    return float(fallback_score), "jensen_confidence_score", "confidence_score"


def build_jensen_tissues_tables(
    out_dir: str | Path,
    *,
    upstream_release: str,
    knowledge_tsv: str | Path | None = None,
    experiments_tsv: str | Path | None = None,
    resolver: EnspGeneResolver | None = None,
    ensp_tsv: str | Path | None = None,
    gtf_path: str | Path | None = None,
    registry_db: str | Path | None = None,
    bto_crosswalk: BtoCrosswalk | None = None,
    bto_obo: str | Path | None = None,
    uberon_obo: str | Path | None = None,
    cl_obo: str | Path | None = None,
    crosswalk_tsv: str | Path | None = None,
    min_knowledge_score: float = 3.0,
    min_experiment_score: float = 0.0,
    licence_table: str | Path | None = None,
    expected_knowledge_sha256: str | None = None,
    expected_experiments_sha256: str | None = None,
    max_bytes: int = MAX_BACKBONE_INPUT_BYTES,
    max_line_bytes: int = MAX_BACKBONE_LINE_BYTES,
) -> dict[str, Any]:
    """Import Jensen TISSUES knowledge (`assertions.parquet`) and HPA/RNA-seq experiments (`levels.parquet`)."""
    upstream_release = require_upstream_release(upstream_release, source_id=JENSEN_TISSUES_SOURCE_ID)
    if knowledge_tsv is None and experiments_tsv is None:
        raise ValueError("provide at least one of knowledge_tsv or experiments_tsv")
    if expected_knowledge_sha256 is not None and knowledge_tsv is None:
        raise ValueError("expected_knowledge_sha256 provided without knowledge_tsv")
    if expected_experiments_sha256 is not None and experiments_tsv is None:
        raise ValueError("expected_experiments_sha256 provided without experiments_tsv")

    sources = load_backbone_sources(licence_table) if licence_table is not None else load_backbone_sources()
    src_meta = require_open_core_source(JENSEN_TISSUES_SOURCE_ID, sources, channel="baseline_expression")

    ensp_res = _resolve_ensp_provider(
        resolver=resolver, ensp_tsv=ensp_tsv, gtf_path=gtf_path, registry_db=registry_db,
        max_bytes=max_bytes, max_line_bytes=max_line_bytes,
    )
    cw = bto_crosswalk or BtoCrosswalk.from_files(
        bto_obo=bto_obo, uberon_obo=uberon_obo, cl_obo=cl_obo, crosswalk_tsv=crosswalk_tsv,
        max_bytes=max_bytes, max_line_bytes=max_line_bytes,
    )

    inputs_meta: list[tuple[str, Path, str, int]] = []
    if knowledge_tsv is not None:
        kp = check_jensen_source_file(knowledge_tsv)
        k_sha, k_bytes = verify_file_sha256(kp, expected_knowledge_sha256, max_bytes=max_bytes)
        inputs_meta.append(("knowledge", kp, k_sha, k_bytes))
    if experiments_tsv is not None:
        ep = check_jensen_source_file(experiments_tsv)
        e_sha, e_bytes = verify_file_sha256(ep, expected_experiments_sha256, max_bytes=max_bytes)
        inputs_meta.append(("experiments", ep, e_sha, e_bytes))
    if ensp_tsv is not None:
        ep_map = assert_no_symlink_components(ensp_tsv)
        m_sha, m_bytes = verify_file_sha256(ep_map, max_bytes=max_bytes)
        inputs_meta.append(("ensp_tsv", ep_map, m_sha, m_bytes))
    elif gtf_path is not None:
        gp_map = assert_no_symlink_components(gtf_path)
        m_sha, m_bytes = verify_file_sha256(gp_map, max_bytes=max_bytes)
        inputs_meta.append(("gtf", gp_map, m_sha, m_bytes))
    elif registry_db is not None:
        rp_map = assert_no_symlink_components(registry_db)
        m_sha, m_bytes = verify_file_sha256(rp_map, max_bytes=None)
        inputs_meta.append(("registry_db", rp_map, m_sha, m_bytes))
    else:
        m_sha, m_bytes = ensp_res.content_sha256()
        inputs_meta.append(("ensp_resolver", Path("<in-memory:EnspGeneResolver>"), m_sha, m_bytes))
    if bto_crosswalk is not None:
        c_sha, c_bytes = cw.content_sha256()
        inputs_meta.append(("bto_crosswalk", Path("<in-memory:BtoCrosswalk>"), c_sha, c_bytes))
    else:
        for role, p_arg in (
            ("bto_obo", bto_obo),
            ("uberon_obo", uberon_obo),
            ("cl_obo", cl_obo),
            ("crosswalk_tsv", crosswalk_tsv),
        ):
            if p_arg is not None:
                mp = assert_no_symlink_components(p_arg)
                c_sha, c_bytes = verify_file_sha256(mp, max_bytes=max_bytes)
                inputs_meta.append((role, mp, c_sha, c_bytes))

    out = prepare_out_dir(out_dir, ["assertions.parquet", "levels.parquet", "exclusions.csv", "build_summary.json"])

    excl_counts: collections.Counter[tuple[str, str]] = collections.Counter()
    excl_examples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)

    def record_excl(table_name: str, reason: str, example: str) -> None:
        key = (table_name, reason)
        excl_counts[key] += 1
        if len(excl_examples[key]) < 10:
            excl_examples[key].append(example)

    assertion_candidates: list[dict[str, Any]] = []
    level_candidates: list[dict[str, Any]] = []
    total_input_rows = 0

    if knowledge_tsv is not None:
        kp = Path(knowledge_tsv)
        for lineno, line in enumerate(iter_bounded_lines(kp, max_bytes=max_bytes, max_line_bytes=max_line_bytes), 1):
            if not line.strip():
                continue
            cols = line.split("\t")
            if lineno == 1 and _is_jensen_header(cols):
                continue
            if len(cols) != 7:
                raise ValueError(f"{kp}:{lineno}: expected 7 tab-separated columns, got {len(cols)}")
            total_input_rows += 1
            ensp, symbol, bto_id, bto_name, source_db, ev_code, score_raw = [c.strip() for c in cols]
            score = _parse_finite_float(score_raw, context=f"{kp}:{lineno}")
            negated, clean_ev = _parse_jensen_evidence_qualifier(ev_code)
            if clean_ev is None:
                record_excl("backbone_assertions", "invalid or bare NOT evidence qualifier in Jensen knowledge", f"{ensp}->{bto_id} ({ev_code})")
                continue
            keep, reason = should_keep_jensen_knowledge_row(
                clean_ev,
                bto_id,
                score,
                min_score=min_knowledge_score,
                source_db=source_db,
                allowed_codes=_JENSEN_TISSUES_KNOWLEDGE_CODES,
                allowed_source_dbs=JENSEN_TISSUES_KNOWLEDGE_SOURCE_ALLOWLIST,
            )
            if not keep:
                record_excl("backbone_assertions", reason or "filtered Jensen knowledge row", f"{ensp}->{bto_id} ({ev_code})")
                continue

            mapped = cw.resolve(bto_id)
            if mapped is None:
                record_excl("backbone_assertions", cw.explain_unmapped(bto_id), f"{ensp}->{bto_id} ({bto_name})")
                continue

            resolved = ensp_res.resolve_ensp(ensp)
            if resolved is None:
                r_reason = (
                    "ambiguous ENSP protein ID (maps to multiple human Ensembl genes)"
                    if ensp_res.is_ambiguous(ensp)
                    else "unresolved ENSP protein ID"
                )
                record_excl("backbone_assertions", r_reason, f"{ensp} ({symbol})")
                continue

            ensg_id, reg_symbol = resolved
            detail = {
                "channel_file": "knowledge",
                "source_db": source_db,
                "evidence_code": clean_ev,
                "ensp_id": ensp,
                "bto_id": mapped.canonical_bto_id,
                "bto_name": mapped.bto_name or bto_name or None,
                "crosswalk_provenance": mapped.provenance,
            }
            if negated:
                detail["qualifier"] = ev_code
            detail_json = json.dumps(detail, sort_keys=True)
            is_cell = mapped.target_type == "cell_type"
            rel_source = "NOT|expressed_in" if negated else "expressed_in"
            assertion_candidates.append({
                "assertion_id": _det_id(
                    "jt-a-", upstream_release, JENSEN_TISSUES_SOURCE_ID, ensg_id, rel_source,
                    mapped.target_id, detail_json,
                ),
                "subject_id": ensg_id,
                "subject_type": "gene",
                "subject_name": reg_symbol or symbol or None,
                "object_id": mapped.target_id,
                "object_type": mapped.target_type,
                "object_name": mapped.target_name or bto_name or None,
                "relationship_type": None,
                "relationship_source": rel_source,
                "tissue_id": None if is_cell else mapped.target_id,
                "cell_type_id": mapped.target_id if is_cell else None,
                "original_source": JENSEN_TISSUES_SOURCE_ID,
                "aggregator": "direct",
                "release": upstream_release,
                "score": float(score),
                "evidence_type": clean_ev,
                "publication_ids": [],
                "source_detail": detail_json,
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
                "evidence_channel": "baseline_expression",
                "negated": negated,
                "upstream_release": upstream_release,
            })

    if experiments_tsv is not None:
        ep = Path(experiments_tsv)
        for lineno, line in enumerate(iter_bounded_lines(ep, max_bytes=max_bytes, max_line_bytes=max_line_bytes), 1):
            if not line.strip():
                continue
            cols = line.split("\t")
            if lineno == 1 and _is_jensen_header(cols):
                continue
            if len(cols) != 7:
                raise ValueError(f"{ep}:{lineno}: expected 7 tab-separated columns, got {len(cols)}")
            total_input_rows += 1
            ensp, symbol, bto_id, bto_name, source_ds, raw_expr, conf_raw = [c.strip() for c in cols]
            conf_score = _parse_finite_float(conf_raw, context=f"{ep}:{lineno}")

            if not is_allowed_jensen_tissue_experiment_source(source_ds):
                record_excl(
                    "backbone_levels",
                    f"excluded legacy/unlisted tissue experiment source {source_ds!r}",
                    f"{ensp}->{bto_id} ({source_ds})",
                )
                continue
            if bto_id in JENSEN_ROOT_TERMS:
                record_excl("backbone_levels", f"uninformative root ontology term {bto_id}", f"{ensp}->{bto_id}")
                continue
            if conf_score < min_experiment_score:
                record_excl(
                    "backbone_levels",
                    f"Jensen experiment confidence below {min_experiment_score}",
                    f"{ensp}->{bto_id}",
                )
                continue

            mapped = cw.resolve(bto_id)
            if mapped is None:
                record_excl("backbone_levels", cw.explain_unmapped(bto_id), f"{ensp}->{bto_id} ({bto_name})")
                continue

            resolved = ensp_res.resolve_ensp(ensp)
            if resolved is None:
                r_reason = (
                    "ambiguous ENSP protein ID (maps to multiple human Ensembl genes)"
                    if ensp_res.is_ambiguous(ensp)
                    else "unresolved ENSP protein ID"
                )
                record_excl("backbone_levels", r_reason, f"{ensp} ({symbol})")
                continue

            ensg_id, reg_symbol = resolved
            val, unit, stat_name = _parse_expr_value_and_unit(raw_expr, conf_score)
            is_cell = mapped.target_type == "cell_type"
            from_source_str = f"{bto_id}|{bto_name}" if bto_name else bto_id
            level_candidates.append({
                "_conf_score": conf_score,
                "level_id": _det_id(
                    "jt-l-", upstream_release, ensg_id, mapped.target_id, source_ds, raw_expr, conf_score
                ),
                "feature_id": ensg_id,
                "feature_name": reg_symbol or symbol or None,
                "tissue_id": None if is_cell else mapped.target_id,
                "tissue_name": None if is_cell else (mapped.target_name or bto_name or None),
                "tissue_from_source": None if is_cell else from_source_str,
                "cell_type_id": mapped.target_id if is_cell else None,
                "cell_type_name": (mapped.target_name or bto_name or None) if is_cell else None,
                "cell_type_from_source": from_source_str if is_cell else None,
                "value": float(val),
                "statistic": stat_name,
                "unit": unit,
                "datatype_id": source_ds,
                "original_source": JENSEN_TISSUES_SOURCE_ID,
                "aggregator": "direct",
                "release": upstream_release,
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
                "evidence_channel": "baseline_expression",
                "upstream_release": upstream_release,
            })

    assertion_candidates.sort(key=lambda r: (-(r["score"] or 0.0), r["assertion_id"]))
    assertions_deduped, dedup_excl = deduplicate_assertions(assertion_candidates)

    # Collapse duplicate level rows on (feature_id, tissue_id, cell_type_id, datatype_id) keeping highest confidence.
    level_candidates.sort(key=lambda r: (-r["_conf_score"], -r["value"], r["level_id"]))
    seen_level_keys: set[tuple[Any, ...]] = set()
    levels_deduped: list[dict[str, Any]] = []
    for row in level_candidates:
        lkey = (row["feature_id"], row["tissue_id"], row["cell_type_id"], row["datatype_id"])
        if lkey in seen_level_keys:
            record_excl("backbone_levels", "duplicate Jensen tissue level row collapsed", f"{row['feature_id']}->{row['tissue_id'] or row['cell_type_id']}")
            continue
        seen_level_keys.add(lkey)
        clean_row = {k: v for k, v in row.items() if k != "_conf_score"}
        levels_deduped.append(clean_row)

    exclusions: list[dict[str, Any]] = [
        {
            "table": tbl_name,
            "source": JENSEN_TISSUES_SOURCE_ID,
            "reason": reason,
            "count": count,
            "examples": excl_examples[(tbl_name, reason)],
        }
        for (tbl_name, reason), count in sorted(excl_counts.items())
    ]
    for rec in dedup_excl:
        exclusions.append({**rec, "source": JENSEN_TISSUES_SOURCE_ID})
    _append_mapping_skipped_exclusions(exclusions, JENSEN_TISSUES_SOURCE_ID, ensp_res, cw)

    a_tbl = pa.Table.from_pylist(assertions_deduped, schema=BACKBONE_SCHEMAS["backbone_assertions"])
    l_tbl = pa.Table.from_pylist(levels_deduped, schema=BACKBONE_SCHEMAS["backbone_levels"])
    write_backbone_table(a_tbl, out / "assertions.parquet", "backbone_assertions", sources_table=sources)
    write_backbone_table(l_tbl, out / "levels.parquet", "backbone_levels", sources_table=sources)
    _write_exclusions_csv(out / "exclusions.csv", exclusions)

    agg_sha, agg_bytes, files_meta = _combined_inputs_provenance(inputs_meta)
    outputs_sha = {
        "assertions.parquet": hash_regular_file(out / "assertions.parquet")[0],
        "levels.parquet": hash_regular_file(out / "levels.parquet")[0],
        "exclusions.csv": hash_regular_file(out / "exclusions.csv")[0],
    }
    summary = {
        "source_id": JENSEN_TISSUES_SOURCE_ID,
        "upstream_release": upstream_release,
        "input_sha256": agg_sha,
        "input_bytes": agg_bytes,
        "input_files": files_meta,
        "outputs_sha256": outputs_sha,
        "total_input_rows": total_input_rows,
        "rows": {
            "backbone_assertions": a_tbl.num_rows,
            "backbone_levels": l_tbl.num_rows,
        },
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", json.dumps(summary, indent=2).encode("utf-8"))
    return summary
