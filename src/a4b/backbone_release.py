"""Global open_core backbone release builder (`a4b_backbone.sqlite` + Zstd Parquet + manifest)."""

from __future__ import annotations

import collections
import csv
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any

from a4b._common import (
    BACKBONE_LICENCE_TABLE,
    EVIDENCE_CHANNELS,
    FORBIDDEN_OPEN_CORE_CHANNELS,
    GO_OPEN_CORE_CODES,
    JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST,
    JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST,
    JENSEN_TISSUE_EXPERIMENTS_EXCLUDED,
    VARIANT_ONLY_SOURCES,
    assert_no_symlink_components,
    classify_credible_set_study,
    compute_credible_set_pvalue,
    is_forbidden_backbone_filename,
    load_backbone_sources,
    prepare_out_dir,
    read_regular_file,
    require_open_core_source,
    sanitize_csv_cell,
    write_bytes_new,
)
from a4b._sqlite import sqlite3  # must precede pyarrow

import pyarrow as pa

from a4b.imports import (
    BACKBONE_SCHEMAS,
    deduplicate_assertions,
    normalise_curie,
    read_backbone_table,
    read_table,
    write_backbone_table,
)

BACKBONE_FORMAT = "a4b_backbone_v1"
BACKBONE_RELEASE_FILES = (
    "a4b_backbone.sqlite",
    "assertions.parquet",
    "levels.parquet",
    "variant_assertions.parquet",
    "phylogenetic_iba.parquet",
    "exclusions.csv",
    "build_summary.json",
    "LICENSE-DATA.md",
)

JENSEN_ROOT_TERMS = frozenset({"GO:0005575", "GO:0003674", "GO:0008150", "BTO:0000000"})


def check_jensen_source_file(path: str | Path) -> Path:
    """Refuse symlinks (including parent dirs) and forbidden *_textmining_* / *_integrated_* / *_predictions_* paths."""
    p = assert_no_symlink_components(path)
    if is_forbidden_backbone_filename(p):
        raise ValueError(f"{p}: forbidden backbone filename (textmining/integrated/predictions refused)")
    return p


def is_allowed_jensen_tissue_experiment_source(source_dataset: str) -> bool:
    """Allow only HPA, HPA-RNA, and RNA-seq in human_tissue_experiments_full.tsv."""
    ds = source_dataset.strip()
    if ds in JENSEN_TISSUE_EXPERIMENTS_EXCLUDED:
        return False
    return ds in JENSEN_TISSUE_EXPERIMENTS_ALLOWLIST


def should_keep_jensen_knowledge_row(
    evidence_code: str,
    term_id: str,
    score: float,
    *,
    min_score: float = 3.0,
    source_db: str | None = None,
    allowed_codes: frozenset[str] = JENSEN_COMPARTMENTS_KNOWLEDGE_CODE_ALLOWLIST,
    allowed_source_dbs: frozenset[str] | None = None,
) -> tuple[bool, str | None]:
    """Filter Jensen knowledge TSV rows using strict evidence-code and source_db allow-lists."""
    code = evidence_code.strip().upper()
    if evidence_code.strip().upper() == "IEA":
        return False, "excluded electronic_iea (IEA) in Jensen knowledge"
    if code == "IBA":
        return False, "excluded phylogenetic_iba (IBA) in Jensen knowledge"
    if code not in allowed_codes:
        return False, f"excluded disallowed evidence code {code!r} in Jensen knowledge"
    if allowed_source_dbs is not None and (not isinstance(source_db, str) or source_db.strip() not in allowed_source_dbs):
        return False, f"excluded unreviewed source_db {source_db!r} in Jensen knowledge"
    if term_id.strip() in JENSEN_ROOT_TERMS:
        return False, f"uninformative root ontology term {term_id.strip()}"
    if not math.isfinite(score) or score < min_score:
        return False, f"Jensen knowledge confidence below {min_score}"
    return True, None


def _id(prefix: str, *parts: Any) -> str:
    payload = "|".join("" if p is None else str(p) for p in parts).encode("utf-8")
    return prefix + hashlib.sha1(payload).hexdigest()[:20]


def _ingest_direct_source_dir(
    src_dir: Path,
    expected_source_id: str,
    table_specs: tuple[tuple[str, str], ...],
    sources_table: dict[str, dict[str, str]],
    *,
    artifact_label: str | None = None,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    src_dir = assert_no_symlink_components(src_dir)
    if not src_dir.is_dir():
        raise ValueError(f"{src_dir} must be a real directory (symlinks refused)")
    if is_forbidden_backbone_filename(src_dir):
        raise ValueError(f"{src_dir}: forbidden backbone filename (textmining/integrated/predictions refused)")
    label = artifact_label or expected_source_id
    excl_path = src_dir / "exclusions.csv"
    summary_path = src_dir / "build_summary.json"
    req_names = [fname for fname, _ in table_specs] + ["exclusions.csv", "build_summary.json"]
    for name in req_names:
        req_path = src_dir / name
        if req_path.is_symlink() or not req_path.exists():
            raise ValueError(f"{src_dir}: missing required {label} artifact {name}")

    tables_rows: dict[str, list[dict[str, Any]]] = {}
    for fname, schema_key in table_specs:
        tbl = read_backbone_table(src_dir / fname, schema_key, require_open_core=True, sources_table=sources_table)
        rows = tbl.to_pylist()
        for r in rows:
            if r["original_source"] != expected_source_id:
                raise ValueError(
                    f"{src_dir / fname}: unexpected original_source {r['original_source']!r}, expected {expected_source_id!r}"
                )
        tables_rows[schema_key] = rows

    excl_text = read_regular_file(excl_path).decode("utf-8")
    exclusions: list[dict[str, Any]] = []
    for r in csv.DictReader(io.StringIO(excl_text)):
        cnt = int(r["count"])
        if cnt < 0:
            raise ValueError(f"{excl_path}: negative exclusion count {cnt}")
        exclusions.append({
            "table": r["table"],
            "source": r["source"],
            "reason": r["reason"],
            "count": cnt,
            "examples": [x.strip() for x in r["examples"].split(";") if x.strip()],
        })

    summary = json.loads(read_regular_file(summary_path).decode("utf-8"))
    if not isinstance(summary, dict) or not isinstance(summary.get("rows"), dict):
        raise ValueError(f"{summary_path}: malformed {label} build_summary.json")
    if summary.get("source_id") != expected_source_id:
        raise ValueError(
            f"{summary_path}: source_id {summary.get('source_id')!r} != expected {expected_source_id!r}"
        )
    for _, schema_key in table_specs:
        exp_count = summary["rows"].get(schema_key)
        got_count = len(tables_rows[schema_key])
        if got_count != exp_count:
            raise ValueError(f"{summary_path}: {label} {schema_key} row count mismatch ({got_count} vs {exp_count})")

    summary_excl = summary.get("exclusions")
    if not isinstance(summary_excl, list):
        raise ValueError(f"{summary_path}: missing exclusions list in {label} build_summary.json")
    csv_sig = [(e["table"], e["source"], e["reason"], e["count"]) for e in exclusions]
    sum_sig = [
        (str(e["table"]), str(e["source"]), str(e["reason"]), int(e["count"]))
        for e in summary_excl
    ]
    if csv_sig != sum_sig:
        raise ValueError(f"{excl_path}: {label} exclusions.csv diverges from build_summary.json")

    input_sha = summary.get("input_sha256")
    input_bytes = summary.get("input_bytes")
    if not isinstance(input_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", input_sha):
        raise ValueError(f"{summary_path}: missing or invalid {label} input_sha256")
    if not isinstance(input_bytes, int) or isinstance(input_bytes, bool) or input_bytes < 0:
        raise ValueError(f"{summary_path}: missing or invalid {label} input_bytes")

    outputs_sha = summary.get("outputs_sha256")
    if not isinstance(outputs_sha, dict):
        raise ValueError(f"{summary_path}: missing or invalid {label} outputs_sha256")
    for fname in [f for f, _ in table_specs] + ["exclusions.csv"]:
        exp_out_sha = outputs_sha.get(fname)
        if not isinstance(exp_out_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", exp_out_sha):
            raise ValueError(f"{summary_path}: invalid outputs_sha256[{fname!r}]")
        actual_out_sha = hashlib.sha256(read_regular_file(src_dir / fname)).hexdigest()
        if actual_out_sha != exp_out_sha:
            raise ValueError(f"{src_dir / fname}: sha256 mismatch against {summary_path}")

    input_meta = {expected_source_id: {"input_sha256": input_sha, "input_bytes": input_bytes}}
    return tables_rows, exclusions, input_meta


def _ingest_goa_dir(
    goa_dir: Path,
    sources_table: dict[str, dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    tables_rows, exclusions, input_meta = _ingest_direct_source_dir(
        goa_dir,
        "goa_human",
        (("assertions.parquet", "backbone_assertions"), ("phylogenetic_iba.parquet", "phylogenetic_iba")),
        sources_table,
        artifact_label="GOA",
    )
    return tables_rows["backbone_assertions"], tables_rows["phylogenetic_iba"], exclusions, input_meta


def _ingest_ot_tables_dir(
    tdir: Path,
    sources_table: dict[str, dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    tdir = assert_no_symlink_components(tdir)
    if not tdir.is_dir():
        raise ValueError(f"{tdir} must be a real directory (symlinks refused)")
    a_tbl = read_table(tdir / "assertions.parquet", "assertions")
    l_tbl = read_table(tdir / "levels.parquet", "levels")

    dropped_counts: collections.Counter[tuple[str, str, str]] = collections.Counter()
    dropped_examples: dict[tuple[str, str, str], list[str]] = collections.defaultdict(list)
    kept_assertions: list[dict[str, Any]] = []
    for row in a_tbl.to_pylist():
        src = row["original_source"]
        layer = row["licence_layer"]
        if layer != "open_core":
            key = ("backbone_assertions", src, f"filtered non-open_core OT row ({layer})")
            dropped_counts[key] += 1
            if len(dropped_examples[key]) < 10:
                dropped_examples[key].append(row["assertion_id"])
            continue
        meta = require_open_core_source(src, sources_table)
        if src in VARIANT_ONLY_SOURCES:
            raise ValueError(f"OT assertions row {row['assertion_id']!r} uses variant-only source {src!r}")
        allowed_licences = {meta["licence_as_read"]}
        if src == "open_targets" and meta.get("note"):
            allowed_licences.add(meta["note"])
        if row.get("licence") not in allowed_licences:
            raise ValueError(
                f"OT assertions row {row['assertion_id']!r} ({src}) has licence {row.get('licence')!r}, "
                f"expected registry {meta['licence_as_read']!r}"
            )
        if src == "open_targets":
            detail_raw = row.get("source_detail")
            if not isinstance(detail_raw, str):
                raise ValueError(f"open_targets row {row['assertion_id']!r} missing source_detail string")
            try:
                detail = json.loads(detail_raw)
            except ValueError as exc:
                raise ValueError(f"open_targets row {row['assertion_id']!r} invalid source_detail JSON: {exc}") from exc
            if not isinstance(detail, dict):
                raise ValueError(f"open_targets row {row['assertion_id']!r} source_detail must be a JSON object")
            combines = detail.get("combines_datasources")
            if not isinstance(combines, list) or not combines or not all(isinstance(ds, str) for ds in combines):
                raise ValueError(
                    f"open_targets row {row['assertion_id']!r} combines_datasources must be a non-empty list[str]"
                )
            if "open_targets" in combines:
                raise ValueError(
                    f"open_targets row {row['assertion_id']!r} combines_datasources cannot reference 'open_targets'"
                )
            for ds in combines:
                if ds in VARIANT_ONLY_SOURCES:
                    raise ValueError(
                        f"open_targets row {row['assertion_id']!r} combines variant-only source {ds!r}"
                    )
                require_open_core_source(ds, sources_table)
        kept_assertions.append({
            **row,
            "licence": meta["licence_as_read"],
            "evidence_channel": meta["evidence_channel"],
            "negated": False,
            "upstream_release": f"open_targets@{row['release']}",
        })

    kept_levels: list[dict[str, Any]] = []
    for row in l_tbl.to_pylist():
        src = row["original_source"]
        layer = row["licence_layer"]
        if layer != "open_core":
            key = ("backbone_levels", src, f"filtered non-open_core OT level ({layer})")
            dropped_counts[key] += 1
            if len(dropped_examples[key]) < 10:
                dropped_examples[key].append(row["level_id"])
            continue
        meta = require_open_core_source(src, sources_table)
        if src in VARIANT_ONLY_SOURCES:
            raise ValueError(f"OT levels row {row['level_id']!r} uses variant-only source {src!r}")
        if row.get("licence") != meta["licence_as_read"]:
            raise ValueError(
                f"OT levels row {row['level_id']!r} ({src}) has licence {row.get('licence')!r}, "
                f"expected registry {meta['licence_as_read']!r}"
            )
        kept_levels.append({
            **row,
            "evidence_channel": meta["evidence_channel"],
            "upstream_release": f"open_targets@{row['release']}",
        })

    exclusions = [
        {"table": tbl, "source": src, "reason": reason, "count": cnt, "examples": dropped_examples[(tbl, src, reason)]}
        for (tbl, src, reason), cnt in sorted(dropped_counts.items())
    ]
    return kept_assertions, kept_levels, exclusions


def _ingest_ot_credible_sets_dir(
    raw_dir: Path,
    sources_table: dict[str, dict[str, str]],
    *,
    seen_ids: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    raw_dir = assert_no_symlink_components(raw_dir)
    if not raw_dir.is_dir():
        raise ValueError(f"{raw_dir} must be a real directory (symlinks refused)")
    manifest = json.loads(read_regular_file(raw_dir / "manifest.json").decode("utf-8"))
    release = manifest["release"]

    rows_out: list[dict[str, Any]] = []
    dropped_counts: collections.Counter[tuple[str, str]] = collections.Counter()
    dropped_examples: dict[tuple[str, str], list[str]] = collections.defaultdict(list)
    if seen_ids is None:
        seen_ids = set()

    if manifest.get("include_credible_sets") and "credible_sets_exclusions" not in manifest:
        raise ValueError(f"{raw_dir / 'manifest.json'}: missing credible_sets_exclusions")
    fetch_exclusions = manifest.get("credible_sets_exclusions")
    if fetch_exclusions is None:
        fetch_exclusions = {}
    if not isinstance(fetch_exclusions, dict):
        raise ValueError(f"{raw_dir / 'manifest.json'}: credible_sets_exclusions must be a JSON object")
    fetch_examples = manifest.get("credible_sets_exclusion_examples")
    if fetch_examples is None:
        fetch_examples = {}
    if not isinstance(fetch_examples, dict):
        raise ValueError(f"{raw_dir / 'manifest.json'}: credible_sets_exclusion_examples must be a JSON object")
    for reason, raw_cnt in sorted(fetch_exclusions.items()):
        if type(raw_cnt) is not int or raw_cnt < 0:
            raise ValueError(
                f"{raw_dir / 'manifest.json'}: credible_sets_exclusions[{reason!r}] must be a non-negative int"
            )
        if raw_cnt > 0:
            key = ("open_targets", str(reason))
            dropped_counts[key] += raw_cnt
            ex_list = fetch_examples.get(reason)
            if ex_list is not None:
                if not isinstance(ex_list, list) or not all(isinstance(x, str) for x in ex_list):
                    raise ValueError(
                        f"{raw_dir / 'manifest.json'}: credible_sets_exclusion_examples[{reason!r}] must be list[str]"
                    )
                for ex in ex_list:
                    if len(dropped_examples[key]) < 10:
                        dropped_examples[key].append(ex)

    for req in manifest["requests"]:
        if req.get("kind") != "credible_sets":
            continue
        fname = req["file"]
        if is_forbidden_backbone_filename(fname):
            raise ValueError(f"{raw_dir / fname}: forbidden filename")
        data = read_regular_file(raw_dir / fname)
        if hashlib.sha256(data).hexdigest() != manifest["sha256"][fname]:
            raise ValueError(f"{raw_dir / fname}: sha256 mismatch")
        doc = json.loads(data.decode("utf-8"))["response"]
        target = doc["data"]["target"]
        gene_id = target["id"]
        gene_sym = target.get("approvedSymbol")
        for cs in (target.get("credibleSets") or {}).get("rows") or []:
            allowed, reason, meta = classify_credible_set_study(cs)
            if not allowed:
                key = ("open_targets", reason)
                dropped_counts[key] += 1
                if len(dropped_examples[key]) < 10:
                    dropped_examples[key].append(f"{gene_id}:{meta.get('project_id') or meta.get('study_id')}")
                continue
            src_id = meta["original_source"]
            src_meta = require_open_core_source(src_id, sources_table, channel=meta["evidence_channel"])
            variant = cs.get("variant") or {}
            variant_id = variant.get("id") or cs.get("studyLocusId") or ""
            rsids = variant.get("rsIds") or []
            rsid = rsids[0] if rsids else None
            study = cs.get("study") or {}
            biosample = cs.get("biosample") or study.get("biosample") or {}
            biosample_id = normalise_curie(biosample.get("biosampleId"))
            biosample_name = biosample.get("biosampleName")
            pubmed_id = study.get("pubmedId")
            pubs = [str(pubmed_id)] if pubmed_id else []
            pval = compute_credible_set_pvalue(cs)
            beta = float(cs["beta"]) if cs.get("beta") is not None else None
            if beta is not None and not math.isfinite(beta):
                raise ValueError(f"non-finite beta in credible set {cs.get('studyLocusId')!r}")
            if pval is not None and not math.isfinite(pval):
                raise ValueError(f"non-finite pValue in credible set {cs.get('studyLocusId')!r}")

            is_gwas = src_id == "ot_credible_sets_gwas"
            if is_gwas:
                study_diseases = [d for d in (study.get("diseaseIds") or []) if isinstance(d, str) and d.strip()]
                if study_diseases:
                    obj_id = normalise_curie(study_diseases[0])
                    obj_type = "disease"
                else:
                    obj_id = meta["study_id"]
                    obj_type = "study"
                obj_name = study.get("condition") or study.get("traitFromSource") or biosample_name or meta["study_id"]
                rel_source = "Target.credibleSets.gwas"
            else:
                obj_id = biosample_id or meta["study_id"]
                obj_type = "tissue" if biosample_id else "study"
                obj_name = biosample_name or study.get("condition") or study.get("traitFromSource") or meta["study_id"]
                rel_source = "Target.credibleSets.qtl"
            detail = {
                "studyLocusId": cs.get("studyLocusId"),
                "projectId": meta["project_id"],
                "studyType": cs.get("studyType") or study.get("studyType"),
                "pValueMantissa": cs.get("pValueMantissa"),
                "pValueExponent": cs.get("pValueExponent"),
                "finemappingMethod": cs.get("finemappingMethod"),
                "confidence": cs.get("confidence"),
            }
            aid = _id(
                "ot-cs-", release, src_id, variant_id, gene_id, str(obj_id), meta["study_id"], cs.get("studyLocusId")
            )
            if aid in seen_ids:
                dup_key = (src_id, "duplicate credible set assertion")
                dropped_counts[dup_key] += 1
                if len(dropped_examples[dup_key]) < 10:
                    dropped_examples[dup_key].append(f"{gene_id}:{meta['study_id']}:{cs.get('studyLocusId') or variant_id}")
                continue
            seen_ids.add(aid)
            rows_out.append({
                "assertion_id": aid,
                "variant_id": str(variant_id),
                "rsid": rsid,
                "subject_id": gene_id,
                "subject_type": "gene",
                "subject_name": gene_sym,
                "object_id": str(obj_id),
                "object_type": obj_type,
                "object_name": obj_name,
                "relationship_source": rel_source,
                "study_id": meta["study_id"],
                "project_id": meta["project_id"] or None,
                "beta": beta,
                "p_value": pval,
                "finemapping_method": cs.get("finemappingMethod"),
                "confidence": cs.get("confidence"),
                "biosample_id": biosample_id,
                "biosample_name": biosample_name,
                "publication_ids": pubs,
                "original_source": src_id,
                "aggregator": "open_targets",
                "release": release,
                "upstream_release": f"open_targets@{release}",
                "evidence_channel": meta["evidence_channel"],
                "source_detail": json.dumps(detail, sort_keys=True),
                "source_tier": "T0",
                "licence": src_meta["licence_as_read"],
                "licence_layer": src_meta["licence_layer"],
            })

    exclusions = [
        {
            "table": "variant_assertions",
            "source": src,
            "reason": reason,
            "count": count,
            "examples": dropped_examples[(src, reason)],
        }
        for (src, reason), count in sorted(dropped_counts.items())
    ]
    return rows_out, exclusions


def _render_license_data_md(
    active_sources: list[str],
    sources_table: dict[str, dict[str, str]],
    releases_by_source: dict[str, list[str]],
) -> str:
    lines = [
        "# Data Licences and Attributions (open_core backbone)",
        "",
        "Every record in this `a4b_backbone` release belongs strictly to the `open_core` licence layer.",
        "GO `IBA` annotations remain in the separate `phylogenetic_iba` channel/table (`CC BY 4.0`, `open_core` layer) and are excluded from default `assertions`.",
        "Each upstream source retains its own licence and attribution requirements:",
        "",
    ]
    for sid in active_sources:
        meta = sources_table[sid]
        rels = ", ".join(releases_by_source.get(sid) or []) or "unspecified"
        note = (meta.get("note") or "").strip()
        note_suffix = f" Note: {note}" if note else ""
        lines.append(
            f"- **{meta['name_on_licence_page']} (`{sid}`)** — `{meta['licence_as_read']}` "
            f"(channel: `{meta['evidence_channel']}`, release: `{rels}`, URL: {meta['upstream_url']}): "
            f"{meta['attribution_text']}{note_suffix}"
        )
    lines.append("")
    return "\n".join(lines)


def _write_backbone_sqlite(
    db_path: Path,
    *,
    assertions_rows: list[dict[str, Any]],
    levels_rows: list[dict[str, Any]],
    variant_rows: list[dict[str, Any]],
    iba_rows: list[dict[str, Any]],
    exclusions: list[dict[str, Any]],
    meta_rows: list[tuple[str, str]],
    attribution_rows: list[tuple[Any, ...]],
) -> None:
    fd, tmp_str = tempfile.mkstemp(dir=db_path.parent, prefix=f".{db_path.name}.")
    os.close(fd)
    tmp_path = Path(tmp_str)
    try:
        conn = sqlite3.connect(tmp_path)
        try:
            for tbl_name, schema_key, rows in (
                ("assertions", "backbone_assertions", assertions_rows),
                ("levels", "backbone_levels", levels_rows),
                ("variant_assertions", "variant_assertions", variant_rows),
                ("phylogenetic_iba", "phylogenetic_iba", iba_rows),
            ):
                schema = BACKBONE_SCHEMAS[schema_key]
                cols = schema.names
                sql_types = {
                    f.name: (
                        "REAL" if pa.types.is_floating(f.type)
                        else "INTEGER" if (pa.types.is_integer(f.type) or pa.types.is_boolean(f.type))
                        else "TEXT"
                    )
                    for f in schema
                }
                conn.execute(f"CREATE TABLE {tbl_name} (" + ", ".join(f"{c} {sql_types[c]}" for c in cols) + ")")
                serialised = []
                for r in rows:
                    vals = []
                    for c in cols:
                        v = r[c]
                        if c == "publication_ids":
                            v = ";".join(v or [])
                        elif c == "negated":
                            v = 1 if v else 0
                        vals.append(v)
                    serialised.append(tuple(vals))
                conn.executemany(
                    f"INSERT INTO {tbl_name} VALUES ({', '.join('?' * len(cols))})",
                    serialised,
                )

            conn.executescript(
                """
                CREATE INDEX idx_assertions_subj ON assertions(subject_id);
                CREATE INDEX idx_assertions_obj ON assertions(object_id);
                CREATE INDEX idx_assertions_src ON assertions(original_source);
                CREATE INDEX idx_assertions_chan ON assertions(evidence_channel);
                CREATE INDEX idx_levels_feat ON levels(feature_id);
                CREATE INDEX idx_var_subj ON variant_assertions(subject_id);
                CREATE INDEX idx_var_vid ON variant_assertions(variant_id);
                CREATE INDEX idx_iba_subj ON phylogenetic_iba(subject_id);
                CREATE TABLE backbone_meta (key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE source_attributions (
                    source_id TEXT PRIMARY KEY,
                    name_on_licence_page TEXT,
                    licence_as_read TEXT,
                    licence_layer TEXT,
                    evidence_channel TEXT,
                    upstream_url TEXT,
                    upstream_release TEXT,
                    attribution_text TEXT,
                    input_sha256 TEXT,
                    input_bytes INTEGER
                );
                CREATE TABLE exclusions (
                    table_name TEXT,
                    source TEXT,
                    reason TEXT,
                    count INTEGER,
                    examples TEXT
                );
                """
            )
            conn.executemany("INSERT INTO backbone_meta VALUES (?, ?)", meta_rows)
            conn.executemany(
                "INSERT INTO source_attributions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                attribution_rows,
            )
            conn.executemany(
                "INSERT INTO exclusions VALUES (?, ?, ?, ?, ?)",
                [
                    (
                        e["table"],
                        e["source"],
                        e["reason"],
                        int(e["count"]),
                        sanitize_csv_cell("; ".join(sanitize_csv_cell(str(x)) for x in e["examples"])),
                    )
                    for e in exclusions
                ],
            )
            conn.commit()

            for tbl in ("assertions", "levels", "variant_assertions", "phylogenetic_iba"):
                bad_layers = {
                    r[0] for r in conn.execute(f"SELECT DISTINCT licence_layer FROM {tbl}")
                } - {"open_core"}
                if bad_layers:
                    raise RuntimeError(f"{tbl} contains non-open_core layers {sorted(bad_layers)}")
                bad_chans = {
                    r[0] for r in conn.execute(f"SELECT DISTINCT evidence_channel FROM {tbl}")
                } & FORBIDDEN_OPEN_CORE_CHANNELS
                if bad_chans:
                    raise RuntimeError(f"{tbl} contains forbidden open_core channels {sorted(bad_chans)}")
        finally:
            conn.close()
        os.chmod(tmp_path, 0o644)
        os.link(tmp_path, db_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink()


def build_backbone_release(
    out_dir: str | Path,
    *,
    goa_dir: str | Path | None = None,
    jensen_compartments_dir: str | Path | None = None,
    jensen_tissues_dir: str | Path | None = None,
    gwas_catalog_dir: str | Path | None = None,
    gtex_eqtl_dirs: list[str | Path] | None = None,
    ot_tables_dirs: list[str | Path] | None = None,
    ot_raw_dirs: list[str | Path] | None = None,
    extra_assertions_files: list[str | Path] | None = None,
    extra_levels_files: list[str | Path] | None = None,
    extra_variant_files: list[str | Path] | None = None,
    release: str = "backbone-v1",
    licence_table: str | Path | None = None,
) -> dict[str, Any]:
    """Build the verified open_core `a4b_backbone.sqlite` + Zstd Parquet bundle + SHA-256 manifest."""
    if not any([
        goa_dir,
        jensen_compartments_dir,
        jensen_tissues_dir,
        gwas_catalog_dir,
        gtex_eqtl_dirs,
        ot_tables_dirs,
        ot_raw_dirs,
        extra_assertions_files,
        extra_levels_files,
        extra_variant_files,
    ]):
        raise ValueError(
            "provide at least one input source (goa_dir, jensen_*, gwas_catalog_dir, gtex_eqtl_dirs, "
            "ot_tables_dirs, ot_raw_dirs, or extra tables)"
        )

    sources_table = load_backbone_sources(licence_table) if licence_table is not None else load_backbone_sources()
    out = prepare_out_dir(out_dir, [*BACKBONE_RELEASE_FILES, "manifest.json"])

    assertions_rows: list[dict[str, Any]] = []
    levels_rows: list[dict[str, Any]] = []
    variant_rows: list[dict[str, Any]] = []
    iba_rows: list[dict[str, Any]] = []
    exclusions: list[dict[str, Any]] = []
    input_meta_by_source: dict[str, dict[str, Any]] = {}

    if goa_dir is not None:
        g_assert, g_iba, g_excl, g_inputs = _ingest_goa_dir(Path(goa_dir), sources_table)
        assertions_rows.extend(g_assert)
        iba_rows.extend(g_iba)
        exclusions.extend(g_excl)
        input_meta_by_source.update(g_inputs)

    if jensen_compartments_dir is not None:
        jc_tbls, jc_excl, jc_inputs = _ingest_direct_source_dir(
            Path(jensen_compartments_dir),
            "jensen_compartments",
            (("assertions.parquet", "backbone_assertions"),),
            sources_table,
        )
        assertions_rows.extend(jc_tbls["backbone_assertions"])
        exclusions.extend(jc_excl)
        input_meta_by_source.update(jc_inputs)

    if jensen_tissues_dir is not None:
        jt_tbls, jt_excl, jt_inputs = _ingest_direct_source_dir(
            Path(jensen_tissues_dir),
            "jensen_tissues",
            (("assertions.parquet", "backbone_assertions"), ("levels.parquet", "backbone_levels")),
            sources_table,
        )
        assertions_rows.extend(jt_tbls["backbone_assertions"])
        levels_rows.extend(jt_tbls["backbone_levels"])
        exclusions.extend(jt_excl)
        input_meta_by_source.update(jt_inputs)

    if gwas_catalog_dir is not None:
        gw_tbls, gw_excl, gw_inputs = _ingest_direct_source_dir(
            Path(gwas_catalog_dir),
            "gwas_catalog",
            (("variant_assertions.parquet", "variant_assertions"), ("assertions.parquet", "backbone_assertions")),
            sources_table,
        )
        variant_rows.extend(gw_tbls["variant_assertions"])
        assertions_rows.extend(gw_tbls["backbone_assertions"])
        exclusions.extend(gw_excl)
        input_meta_by_source.update(gw_inputs)

    if gtex_eqtl_dirs:
        gtex_inputs_list: list[dict[str, Any]] = []
        for gd in gtex_eqtl_dirs:
            gx_tbls, gx_excl, gx_inputs = _ingest_direct_source_dir(
                Path(gd),
                "gtex_v10_eqtl",
                (("assertions.parquet", "backbone_assertions"), ("variant_assertions.parquet", "variant_assertions")),
                sources_table,
            )
            assertions_rows.extend(gx_tbls["backbone_assertions"])
            variant_rows.extend(gx_tbls["variant_assertions"])
            exclusions.extend(gx_excl)
            gtex_inputs_list.append(gx_inputs["gtex_v10_eqtl"])
        if len(gtex_inputs_list) == 1:
            input_meta_by_source["gtex_v10_eqtl"] = gtex_inputs_list[0]
        else:
            gh = hashlib.sha256()
            for item in sorted(gtex_inputs_list, key=lambda x: (x["input_sha256"], x["input_bytes"])):
                gh.update(f"{item['input_sha256']}:{item['input_bytes']}\n".encode("utf-8"))
            input_meta_by_source["gtex_v10_eqtl"] = {
                "input_sha256": gh.hexdigest(),
                "input_bytes": sum(item["input_bytes"] for item in gtex_inputs_list),
            }

    for td in ot_tables_dirs or []:
        o_assert, o_levels, o_excl = _ingest_ot_tables_dir(Path(td), sources_table)
        assertions_rows.extend(o_assert)
        levels_rows.extend(o_levels)
        exclusions.extend(o_excl)

    seen_cs_ids: set[str] = set()
    for rd in ot_raw_dirs or []:
        v_rows, v_excl = _ingest_ot_credible_sets_dir(Path(rd), sources_table, seen_ids=seen_cs_ids)
        variant_rows.extend(v_rows)
        exclusions.extend(v_excl)

    for path in extra_assertions_files or []:
        tbl = read_backbone_table(path, "backbone_assertions", require_open_core=True, sources_table=sources_table)
        assertions_rows.extend(tbl.to_pylist())
    for path in extra_levels_files or []:
        tbl = read_backbone_table(path, "backbone_levels", require_open_core=True, sources_table=sources_table)
        levels_rows.extend(tbl.to_pylist())
    for path in extra_variant_files or []:
        tbl = read_backbone_table(path, "variant_assertions", require_open_core=True, sources_table=sources_table)
        variant_rows.extend(tbl.to_pylist())

    direct_sources = {
        r["original_source"]
        for r in assertions_rows
        if r["aggregator"] == "direct" and r["original_source"] != "jensen_compartments"
    }
    assertions_rows, dedup_exclusions = deduplicate_assertions(assertions_rows, direct_sources=direct_sources)
    exclusions.extend(dedup_exclusions)

    iba_rows, iba_dedup_excl = deduplicate_assertions(iba_rows)
    for e in iba_dedup_excl:
        exclusions.append({**e, "table": "phylogenetic_iba"})

    assertions_tbl = pa.Table.from_pylist(assertions_rows, schema=BACKBONE_SCHEMAS["backbone_assertions"])
    levels_tbl = pa.Table.from_pylist(levels_rows, schema=BACKBONE_SCHEMAS["backbone_levels"])
    variant_tbl = pa.Table.from_pylist(variant_rows, schema=BACKBONE_SCHEMAS["variant_assertions"])
    iba_tbl = pa.Table.from_pylist(iba_rows, schema=BACKBONE_SCHEMAS["phylogenetic_iba"])

    write_backbone_table(
        assertions_tbl, out / "assertions.parquet", "backbone_assertions",
        require_open_core=True, sources_table=sources_table, compression="zstd",
    )
    write_backbone_table(
        levels_tbl, out / "levels.parquet", "backbone_levels",
        require_open_core=True, sources_table=sources_table, compression="zstd",
    )
    write_backbone_table(
        variant_tbl, out / "variant_assertions.parquet", "variant_assertions",
        require_open_core=True, sources_table=sources_table, compression="zstd",
    )
    write_backbone_table(
        iba_tbl, out / "phylogenetic_iba.parquet", "phylogenetic_iba",
        require_open_core=True, sources_table=sources_table, compression="zstd",
    )

    all_rows = assertions_rows + levels_rows + variant_rows + iba_rows
    active_sources = sorted({r["original_source"] for r in all_rows})
    active_channels = sorted({r["evidence_channel"] for r in all_rows})
    releases_by_source: dict[str, list[str]] = collections.defaultdict(list)
    for r in all_rows:
        sid = r["original_source"]
        urel = r["upstream_release"]
        if urel not in releases_by_source[sid]:
            releases_by_source[sid].append(urel)

    counts = {
        "assertions": len(assertions_rows),
        "levels": len(levels_rows),
        "variant_assertions": len(variant_rows),
        "phylogenetic_iba": len(iba_rows),
    }

    attribution_rows = [
        (
            sid,
            sources_table[sid]["name_on_licence_page"],
            sources_table[sid]["licence_as_read"],
            sources_table[sid]["licence_layer"],
            sources_table[sid]["evidence_channel"],
            sources_table[sid]["upstream_url"],
            ",".join(sorted(releases_by_source[sid])),
            sources_table[sid]["attribution_text"],
            input_meta_by_source.get(sid, {}).get("input_sha256"),
            input_meta_by_source.get(sid, {}).get("input_bytes"),
        )
        for sid in active_sources
    ]
    meta_rows = [
        ("format", BACKBONE_FORMAT),
        ("layer", "open_core"),
        ("release", release),
        ("sources", ",".join(active_sources)),
        ("channels", ",".join(active_channels)),
        ("n_assertions", str(counts["assertions"])),
        ("n_levels", str(counts["levels"])),
        ("n_variant_assertions", str(counts["variant_assertions"])),
        ("n_phylogenetic_iba", str(counts["phylogenetic_iba"])),
    ]
    _write_backbone_sqlite(
        out / "a4b_backbone.sqlite",
        assertions_rows=assertions_rows,
        levels_rows=levels_rows,
        variant_rows=variant_rows,
        iba_rows=iba_rows,
        exclusions=exclusions,
        meta_rows=meta_rows,
        attribution_rows=attribution_rows,
    )

    csv_buf = io.StringIO()
    w = csv.writer(csv_buf)
    w.writerow(["table", "source", "reason", "count", "examples"])
    for e in exclusions:
        examples_cell = sanitize_csv_cell("; ".join(sanitize_csv_cell(str(x)) for x in e["examples"]))
        w.writerow([e["table"], e["source"], e["reason"], int(e["count"]), examples_cell])
    write_bytes_new(out / "exclusions.csv", csv_buf.getvalue().encode("utf-8"))

    license_md = _render_license_data_md(active_sources, sources_table, releases_by_source)
    write_bytes_new(out / "LICENSE-DATA.md", license_md.encode("utf-8"))

    summary = {
        "format": BACKBONE_FORMAT,
        "layer": "open_core",
        "release": release,
        "sources": active_sources,
        "channels": active_channels,
        "rows": counts,
        "channels_by_table": {
            "assertions": dict(collections.Counter(r["evidence_channel"] for r in assertions_rows)),
            "levels": dict(collections.Counter(r["evidence_channel"] for r in levels_rows)),
            "variant_assertions": dict(collections.Counter(r["evidence_channel"] for r in variant_rows)),
            "phylogenetic_iba": dict(collections.Counter(r["evidence_channel"] for r in iba_rows)),
        },
        "releases_by_source": {k: sorted(v) for k, v in sorted(releases_by_source.items())},
        "inputs": input_meta_by_source,
        "exclusions": exclusions,
    }
    write_bytes_new(out / "build_summary.json", (json.dumps(summary, indent=2) + "\n").encode("utf-8"))

    sha_map = {
        fname: hashlib.sha256(read_regular_file(out / fname)).hexdigest()
        for fname in BACKBONE_RELEASE_FILES
    }
    manifest = {
        "format": BACKBONE_FORMAT,
        "layer": "open_core",
        "release": release,
        "sources": active_sources,
        "channels": active_channels,
        "counts": counts,
        "files": list(BACKBONE_RELEASE_FILES),
        "sha256": sha_map,
    }
    write_bytes_new(out / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))
    return {**summary, "out_dir": str(out), "sha256": sha_map}
