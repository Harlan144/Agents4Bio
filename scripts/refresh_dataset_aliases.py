#!/usr/bin/env python3
"""Offline refresh script for strict 1:1 SRA/ENA/BioProject/GEO dataset mirror aliases.

Reads unique dataset accessions from a Parquet file, TSV file, or papers directory,
queries ENA Portal API and NCBI E-utilities in polite batches, and writes sorted,
deduplicated 1:1 mappings to `registry/dataset_aliases.tsv`.

Umbrella BioProjects/studies mapping to >=2 distinct GSE series are never collapsed
into a single GSE.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping
import csv
import json
from pathlib import Path
import re
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

_SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))

from a4b.dataset_aliases import ALIAS_TSV_HEADER, normalize_dataset_accession

_E_GEOD_RE = re.compile(r"^E-GEOD-(\d+)$", flags=re.IGNORECASE)
_STUDY_RE = re.compile(r"^[ESD]RP\d+$", flags=re.IGNORECASE)
_BIOPROJECT_STRICT_RE = re.compile(r"^PRJ(?:NA|EB|DB)\d+$", flags=re.IGNORECASE)
_RUN_RE = re.compile(r"^[ESD]RR\d+$", flags=re.IGNORECASE)
_EXP_RE = re.compile(r"^[ESD]RX\d+$", flags=re.IGNORECASE)
_GSM_RE = re.compile(r"^GSM\d+$", flags=re.IGNORECASE)
_GDS_RE = re.compile(r"^GDS\d+$", flags=re.IGNORECASE)
_GSE_RE = re.compile(r"^GSE\d+$", flags=re.IGNORECASE)
_GSE_NUM_RE = re.compile(r"\b(\d+)\b")

ENA_SEARCH_URL = "https://www.ebi.ac.uk/ena/portal/api/search"
NCBI_ESEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
NCBI_ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"


def _default_fetch(url: str, *, timeout: float = 30.0, retries: int = 4, delay: float = 0.45) -> str:
    last_err: Exception | None = None
    for attempt in range(retries):
        if attempt > 0:
            time.sleep(delay * (2 ** attempt))
        else:
            time.sleep(delay)
        req = urllib.request.Request(url, headers={"User-Agent": "a4b-dataset-alias-refresh/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < retries:
                continue
            raise
        except urllib.error.URLError as exc:
            last_err = exc
            if attempt + 1 < retries:
                continue
            raise
    raise RuntimeError(f"Failed fetching {url}: {last_err}")


def _chunks(seq: list[str], size: int) -> Iterable[list[str]]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _extract_ids_from_value(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        if s.startswith("["):
            parsed = json.loads(s)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if x is not None and str(x).strip()]
        return [s]
    if isinstance(val, (list, tuple, set)):
        return [str(x).strip() for x in val if x is not None and str(x).strip()]
    return []


def collect_input_accessions(source: Path) -> set[str]:
    """Read unique raw dataset IDs from a Parquet file, TSV file, or papers directory."""
    if not source.exists():
        raise FileNotFoundError(f"Input source not found: {source}")
    ids: set[str] = set()
    suffix = source.suffix.lower()
    if source.is_file() and suffix == ".parquet":
        import pyarrow.parquet as pq

        pf = pq.ParquetFile(source)
        schema_names = set(pf.schema_arrow.names)
        cols = [
            c
            for c in ("dataset_ids_json", "dataset_ids", "named_dataset_ids", "entry_dataset_ids")
            if c in schema_names
        ]
        if not cols:
            raise ValueError(f"{source} has no recognized dataset ID column (found {sorted(schema_names)})")
        table = pf.read(columns=cols)
        for col in cols:
            for val in table[col].to_pylist():
                ids.update(_extract_ids_from_value(val))
        return ids

    if source.is_file() and suffix in (".tsv", ".txt", ".csv"):
        delim = "," if suffix == ".csv" else "\t"
        with source.open("r", encoding="utf-8") as fh:
            reader = csv.reader(fh, delimiter=delim)
            rows = list(reader)
        if not rows:
            return ids
        header = [h.strip() for h in rows[0]]
        id_cols = [
            i
            for i, name in enumerate(header)
            if name in ("dataset_id", "accession", "alias_id", "id", "dataset_ids", "dataset_ids_json")
        ]
        start_idx = 1 if id_cols else 0
        if not id_cols:
            id_cols = [0]
        for row in rows[start_idx:]:
            for i in id_cols:
                if i < len(row):
                    ids.update(_extract_ids_from_value(row[i]))
        return ids

    if source.is_dir():
        import yaml

        yaml_files = sorted(source.rglob("experiments.yaml"))
        if not yaml_files:
            raise ValueError(f"No experiments.yaml files found under {source}")
        for yf in yaml_files:
            doc = yaml.safe_load(yf.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue
            for exp in doc.get("experiments") or []:
                if not isinstance(exp, dict):
                    continue
                for ds in exp.get("datasets") or []:
                    if isinstance(ds, dict) and ds.get("dataset_id"):
                        ids.add(str(ds["dataset_id"]).strip())
                da = exp.get("data_availability")
                if isinstance(da, dict) and da.get("accession_or_file"):
                    ids.add(str(da["accession_or_file"]).strip())
        return ids

    raise ValueError(f"Unsupported input source: {source}")


def _parse_tsv_rows(text: str) -> list[dict[str, str]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if len(lines) <= 1:
        return []
    header = lines[0].split("\t")
    out: list[dict[str, str]] = []
    for line in lines[1:]:
        parts = line.split("\t")
        row = {header[i]: (parts[i].strip() if i < len(parts) else "") for i in range(len(header))}
        out.append(row)
    return out


def _query_ena_studies(
    bioprojects: list[str],
    studies: list[str],
    fetch: Callable[[str], str],
    *,
    batch_size: int = 40,
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    bp_to_sec: dict[str, set[str]] = defaultdict(set)
    sec_to_bp: dict[str, set[str]] = defaultdict(set)
    bp_to_gses: dict[str, set[str]] = defaultdict(set)
    sec_to_gses: dict[str, set[str]] = defaultdict(set)

    def _consume(rows: list[dict[str, str]]) -> None:
        for r in rows:
            bp = normalize_dataset_accession(r.get("study_accession", ""))
            sec = normalize_dataset_accession(r.get("secondary_study_accession", ""))
            alias = normalize_dataset_accession(r.get("study_alias", ""))
            if _BIOPROJECT_STRICT_RE.match(bp) and _STUDY_RE.match(sec):
                bp_to_sec[bp].add(sec)
                sec_to_bp[sec].add(bp)
            if _GSE_RE.match(alias):
                if _BIOPROJECT_STRICT_RE.match(bp):
                    bp_to_gses[bp].add(alias)
                if _STUDY_RE.match(sec):
                    sec_to_gses[sec].add(alias)

    for chunk in _chunks(sorted(set(bioprojects)), batch_size):
        q = " OR ".join(f"study_accession={acc}" for acc in chunk)
        url = f"{ENA_SEARCH_URL}?" + urllib.parse.urlencode(
            {
                "result": "study",
                "query": q,
                "fields": "study_accession,secondary_study_accession,study_alias",
                "format": "tsv",
                "limit": str(max(1000, len(chunk) * 5)),
            }
        )
        _consume(_parse_tsv_rows(fetch(url)))

    for chunk in _chunks(sorted(set(studies)), batch_size):
        q = " OR ".join(f"secondary_study_accession={acc}" for acc in chunk)
        url = f"{ENA_SEARCH_URL}?" + urllib.parse.urlencode(
            {
                "result": "study",
                "query": q,
                "fields": "study_accession,secondary_study_accession,study_alias",
                "format": "tsv",
                "limit": str(max(1000, len(chunk) * 5)),
            }
        )
        _consume(_parse_tsv_rows(fetch(url)))

    return bp_to_sec, sec_to_bp, bp_to_gses, sec_to_gses


def _query_ena_runs_and_exps(
    runs: list[str],
    exps: list[str],
    fetch: Callable[[str], str],
    *,
    batch_size: int = 40,
) -> tuple[dict[str, set[str]], dict[str, set[str]], dict[str, set[str]], dict[str, set[str]]]:
    run_to_sec: dict[str, set[str]] = defaultdict(set)
    run_to_bp: dict[str, set[str]] = defaultdict(set)
    exp_to_sec: dict[str, set[str]] = defaultdict(set)
    exp_to_bp: dict[str, set[str]] = defaultdict(set)

    for chunk in _chunks(sorted(set(runs)), batch_size):
        q = " OR ".join(f"run_accession={acc}" for acc in chunk)
        url = f"{ENA_SEARCH_URL}?" + urllib.parse.urlencode(
            {
                "result": "read_run",
                "query": q,
                "fields": "run_accession,experiment_accession,secondary_study_accession,study_accession",
                "format": "tsv",
                "limit": str(max(1000, len(chunk) * 5)),
            }
        )
        for r in _parse_tsv_rows(fetch(url)):
            run = normalize_dataset_accession(r.get("run_accession", ""))
            sec = normalize_dataset_accession(r.get("secondary_study_accession", ""))
            bp = normalize_dataset_accession(r.get("study_accession", ""))
            if _RUN_RE.match(run):
                if _STUDY_RE.match(sec):
                    run_to_sec[run].add(sec)
                if _BIOPROJECT_STRICT_RE.match(bp):
                    run_to_bp[run].add(bp)

    for chunk in _chunks(sorted(set(exps)), batch_size):
        q = " OR ".join(f"experiment_accession={acc}" for acc in chunk)
        url = f"{ENA_SEARCH_URL}?" + urllib.parse.urlencode(
            {
                "result": "read_experiment",
                "query": q,
                "fields": "experiment_accession,secondary_study_accession,study_accession",
                "format": "tsv",
                "limit": str(max(1000, len(chunk) * 5)),
            }
        )
        for r in _parse_tsv_rows(fetch(url)):
            exp = normalize_dataset_accession(r.get("experiment_accession", ""))
            sec = normalize_dataset_accession(r.get("secondary_study_accession", ""))
            bp = normalize_dataset_accession(r.get("study_accession", ""))
            if _EXP_RE.match(exp):
                if _STUDY_RE.match(sec):
                    exp_to_sec[exp].add(sec)
                if _BIOPROJECT_STRICT_RE.match(bp):
                    exp_to_bp[exp].add(bp)

    return run_to_sec, run_to_bp, exp_to_sec, exp_to_bp


def _ncbi_gds_search_all(term: str, fetch: Callable[[str], str], *, retmax: int = 500) -> list[str]:
    uids: list[str] = []
    retstart = 0
    while True:
        url = f"{NCBI_ESEARCH_URL}?" + urllib.parse.urlencode(
            {
                "db": "gds",
                "term": term,
                "retstart": str(retstart),
                "retmax": str(retmax),
                "retmode": "json",
            }
        )
        doc = json.loads(fetch(url))
        res = doc.get("esearchresult") or {}
        batch = [str(u) for u in (res.get("idlist") or [])]
        uids.extend(batch)
        total = int(res.get("count") or 0)
        retstart += len(batch)
        if not batch or retstart >= total:
            break
    return uids


def _ncbi_gds_esummary(uids: list[str], fetch: Callable[[str], str], *, batch_size: int = 200) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for chunk in _chunks(sorted(set(uids)), batch_size):
        url = f"{NCBI_ESUMMARY_URL}?" + urllib.parse.urlencode(
            {"db": "gds", "id": ",".join(chunk), "retmode": "json"}
        )
        doc = json.loads(fetch(url))
        result = doc.get("result") or {}
        for uid in result.get("uids") or []:
            rec = result.get(uid)
            if isinstance(rec, dict):
                records.append(rec)
    return records


def _query_ncbi_gds(
    bioprojects: list[str],
    studies: list[str],
    gsms: list[str],
    gdss: list[str],
    fetch: Callable[[str], str],
    *,
    batch_size: int = 40,
) -> tuple[
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
    dict[str, set[str]],
]:
    bp_to_gses: dict[str, set[str]] = defaultdict(set)
    gse_to_bps: dict[str, set[str]] = defaultdict(set)
    sec_to_gses: dict[str, set[str]] = defaultdict(set)
    gse_to_secs: dict[str, set[str]] = defaultdict(set)
    gsm_to_gses: dict[str, set[str]] = defaultdict(set)
    gds_to_gses: dict[str, set[str]] = defaultdict(set)

    study_uids: list[str] = []
    for chunk in _chunks(sorted(set(bioprojects)), batch_size):
        inner = " OR ".join(f"{acc}[BioProject]" for acc in chunk)
        study_uids.extend(_ncbi_gds_search_all(f"({inner}) AND gse[ETYP]", fetch))

    for chunk in _chunks(sorted(set(studies)), batch_size):
        inner = " OR ".join(f"{acc}[All Fields]" for acc in chunk)
        study_uids.extend(_ncbi_gds_search_all(f"({inner}) AND gse[ETYP]", fetch))

    for rec in _ncbi_gds_esummary(study_uids, fetch):
        if rec.get("entrytype") != "GSE":
            continue
        gse = normalize_dataset_accession(str(rec.get("accession") or ""))
        if not _GSE_RE.match(gse):
            continue
        bp = normalize_dataset_accession(str(rec.get("bioproject") or ""))
        if _BIOPROJECT_STRICT_RE.match(bp):
            bp_to_gses[bp].add(gse)
            gse_to_bps[gse].add(bp)
        for ext in rec.get("extrelations") or []:
            if not isinstance(ext, dict):
                continue
            target = normalize_dataset_accession(str(ext.get("targetobject") or ""))
            if _STUDY_RE.match(target):
                sec_to_gses[target].add(gse)
                gse_to_secs[gse].add(target)

    sample_uids: list[str] = []
    for chunk in _chunks(sorted(set(gsms)), batch_size):
        inner = " OR ".join(f"{acc}[Accession]" for acc in chunk)
        sample_uids.extend(_ncbi_gds_search_all(f"({inner}) AND gsm[ETYP]", fetch))
    for chunk in _chunks(sorted(set(gdss)), batch_size):
        inner = " OR ".join(f"{acc}[Accession]" for acc in chunk)
        sample_uids.extend(_ncbi_gds_search_all(f"({inner}) AND gds[ETYP]", fetch))

    for rec in _ncbi_gds_esummary(sample_uids, fetch):
        etype = rec.get("entrytype")
        acc = normalize_dataset_accession(str(rec.get("accession") or ""))
        gse_raw = str(rec.get("gse") or "").strip()
        gses = {f"GSE{num}" for num in _GSE_NUM_RE.findall(gse_raw)}
        if not gses:
            continue
        if etype == "GSM" and _GSM_RE.match(acc):
            gsm_to_gses[acc].update(gses)
        elif etype == "GDS" and _GDS_RE.match(acc):
            gds_to_gses[acc].update(gses)

    return bp_to_gses, gse_to_bps, sec_to_gses, gse_to_secs, gsm_to_gses, gds_to_gses


def build_strict_aliases(
    *,
    bp_to_gses: Mapping[str, set[str]],
    gse_to_bps: Mapping[str, set[str]],
    sec_to_gses: Mapping[str, set[str]],
    gse_to_secs: Mapping[str, set[str]],
    bp_to_sec: Mapping[str, set[str]],
    sec_to_bp: Mapping[str, set[str]],
    gsm_to_gses: Mapping[str, set[str]],
    gds_to_gses: Mapping[str, set[str]],
    run_to_sec: Mapping[str, set[str]],
    run_to_bp: Mapping[str, set[str]],
    exp_to_sec: Mapping[str, set[str]],
    exp_to_bp: Mapping[str, set[str]],
) -> tuple[list[tuple[str, str, str, str]], dict[str, int]]:
    """Build strict 1:1 alias rows and skip ambiguous many-to-one/many-to-many links."""
    rows_by_alias: dict[str, tuple[str, str, str, str]] = {}
    stats: dict[str, int] = defaultdict(int)

    # Identify umbrella BioProjects and studies linked to >=2 distinct GSE series.
    ambiguous_bps = {bp for bp, gses in bp_to_gses.items() if len(gses) >= 2}
    ambiguous_secs = {sec for sec, gses in sec_to_gses.items() if len(gses) >= 2}
    ambiguous_gses_bp = {gse for gse, bps in gse_to_bps.items() if len(bps) >= 2}
    ambiguous_gses_sec = {gse for gse, secs in gse_to_secs.items() if len(secs) >= 2}

    for bp, gses in sorted(bp_to_gses.items()):
        if len(gses) != 1:
            stats["ambiguous_bioproject_to_gse_skipped"] += 1
            continue
        gse = next(iter(gses))
        if gse in ambiguous_gses_bp:
            stats["ambiguous_gse_to_bioproject_skipped"] += 1
            continue
        rows_by_alias[bp] = (bp, gse, "ncbi_gds_ena", "bioproject_geo_mirror")
        stats["bioproject_to_gse"] += 1

    for sec, gses in sorted(sec_to_gses.items()):
        if len(gses) != 1:
            stats["ambiguous_study_to_gse_skipped"] += 1
            continue
        gse = next(iter(gses))
        if gse in ambiguous_gses_sec:
            stats["ambiguous_gse_to_study_skipped"] += 1
            continue
        rows_by_alias[sec] = (sec, gse, "ncbi_gds_ena", "study_geo_mirror")
        stats["study_to_gse"] += 1

    # Strict 1:1 study <-> BioProject mirrors when not colliding with ambiguous umbrella BioProjects.
    for sec, bps in sorted(sec_to_bp.items()):
        if sec in rows_by_alias or sec in ambiguous_secs or sec in sec_to_gses:
            continue
        if len(bps) != 1:
            stats["ambiguous_study_to_bioproject_skipped"] += 1
            continue
        bp = next(iter(bps))
        if bp in ambiguous_bps or len(bp_to_sec.get(bp, set())) != 1:
            stats["ambiguous_study_to_bioproject_skipped"] += 1
            continue
        if bp in rows_by_alias:
            target = rows_by_alias[bp][1]
            rows_by_alias[sec] = (sec, target, "ena_portal+ncbi_gds", "study_geo_mirror")
            stats["study_to_gse"] += 1
        else:
            rows_by_alias[sec] = (sec, bp, "ena_portal", "study_bioproject_mirror")
            stats["study_to_bioproject"] += 1

    for gsm, gses in sorted(gsm_to_gses.items()):
        if len(gses) != 1:
            stats["ambiguous_gsm_to_gse_skipped"] += 1
            continue
        rows_by_alias[gsm] = (gsm, next(iter(gses)), "ncbi_gds", "sample_to_series")
        stats["gsm_to_gse"] += 1

    for gds, gses in sorted(gds_to_gses.items()):
        if len(gses) != 1:
            stats["ambiguous_gds_to_gse_skipped"] += 1
            continue
        rows_by_alias[gds] = (gds, next(iter(gses)), "ncbi_gds", "dataset_to_series")
        stats["gds_to_gse"] += 1

    for kind, to_sec, to_bp, rel, stat_key in (
        ("run", run_to_sec, run_to_bp, "run_to_study", "run_to_study"),
        ("exp", exp_to_sec, exp_to_bp, "experiment_to_study", "exp_to_study"),
    ):
        all_accs = sorted(set(to_sec) | set(to_bp))
        for acc in all_accs:
            secs = to_sec.get(acc, set())
            bps = to_bp.get(acc, set())
            if len(secs) == 1:
                sec = next(iter(secs))
                if sec in ambiguous_secs:
                    stats[f"ambiguous_{kind}_skipped"] += 1
                    continue
                if sec in rows_by_alias or all(bp not in ambiguous_bps for bp in bps):
                    rows_by_alias[acc] = (acc, sec, "ena_portal", rel)
                    stats[stat_key] += 1
                else:
                    stats[f"ambiguous_{kind}_skipped"] += 1
            elif len(secs) == 0 and len(bps) == 1:
                bp = next(iter(bps))
                if bp in ambiguous_bps:
                    stats[f"ambiguous_{kind}_skipped"] += 1
                    continue
                rows_by_alias[acc] = (acc, bp, "ena_portal", rel)
                stats[stat_key] += 1
            else:
                stats[f"ambiguous_{kind}_skipped"] += 1

    rows = sorted(rows_by_alias.values(), key=lambda r: (r[0].casefold(), r[1].casefold()))
    return rows, dict(stats)


def refresh_aliases(
    source: Path,
    output: Path,
    *,
    fetch: Callable[[str], str] = _default_fetch,
    batch_size: int = 40,
) -> dict[str, Any]:
    """Query external APIs for accessions from `source` and write strict 1:1 TSV to `output`."""
    raw_ids = collect_input_accessions(source)
    e_geod_ids = sorted({acc for acc in raw_ids if _E_GEOD_RE.match(acc.strip())})

    normalized = {normalize_dataset_accession(acc) for acc in raw_ids}
    bioprojects = sorted(acc for acc in normalized if _BIOPROJECT_STRICT_RE.match(acc))
    studies = sorted(acc for acc in normalized if _STUDY_RE.match(acc))
    runs = sorted(acc for acc in normalized if _RUN_RE.match(acc))
    exps = sorted(acc for acc in normalized if _EXP_RE.match(acc))
    gsms = sorted(acc for acc in normalized if _GSM_RE.match(acc))
    gdss = sorted(acc for acc in normalized if _GDS_RE.match(acc))

    bp_to_sec, sec_to_bp, ena_bp_to_gses, ena_sec_to_gses = _query_ena_studies(
        bioprojects, studies, fetch, batch_size=batch_size
    )
    run_to_sec, run_to_bp, exp_to_sec, exp_to_bp = _query_ena_runs_and_exps(
        runs, exps, fetch, batch_size=batch_size
    )

    # Expand NCBI GSE lookup with studies and BioProjects discovered via ENA.
    all_bps = sorted(set(bioprojects) | set(bp_to_sec) | {b for s in run_to_bp.values() for b in s} | {b for s in exp_to_bp.values() for b in s})
    all_secs = sorted(set(studies) | set(sec_to_bp) | {s for vals in run_to_sec.values() for s in vals} | {s for vals in exp_to_sec.values() for s in vals})

    bp_to_gses, gse_to_bps, sec_to_gses, gse_to_secs, gsm_to_gses, gds_to_gses = _query_ncbi_gds(
        all_bps, all_secs, gsms, gdss, fetch, batch_size=batch_size
    )

    # Merge ENA study_alias GSE hits if any.
    for bp, gses in ena_bp_to_gses.items():
        bp_to_gses.setdefault(bp, set()).update(gses)
        for gse in gses:
            gse_to_bps.setdefault(gse, set()).add(bp)
    for sec, gses in ena_sec_to_gses.items():
        sec_to_gses.setdefault(sec, set()).update(gses)
        for gse in gses:
            gse_to_secs.setdefault(gse, set()).add(sec)

    rows, stats = build_strict_aliases(
        bp_to_gses=bp_to_gses,
        gse_to_bps=gse_to_bps,
        sec_to_gses=sec_to_gses,
        gse_to_secs=gse_to_secs,
        bp_to_sec=bp_to_sec,
        sec_to_bp=sec_to_bp,
        gsm_to_gses=gsm_to_gses,
        gds_to_gses=gds_to_gses,
        run_to_sec=run_to_sec,
        run_to_bp=run_to_bp,
        exp_to_sec=exp_to_sec,
        exp_to_bp=exp_to_bp,
    )

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write("\t".join(ALIAS_TSV_HEADER) + "\n")
        for row in rows:
            fh.write("\t".join(row) + "\n")

    ambiguous_skipped = sum(v for k, v in stats.items() if k.startswith("ambiguous_"))
    return {
        "input_unique_ids": len(raw_ids),
        "e_geod_deterministic_count": len(e_geod_ids),
        "queried_bioprojects": len(bioprojects),
        "queried_studies": len(studies),
        "queried_runs": len(runs),
        "queried_exps": len(exps),
        "queried_gsms": len(gsms),
        "queried_gdss": len(gdss),
        "total_aliases_written": len(rows),
        "ambiguous_skipped": ambiguous_skipped,
        "breakdown": stats,
        "output": str(output),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--input",
        type=Path,
        required=True,
        help="Input Parquet file, TSV/CSV file, or papers directory containing experiments.yaml files.",
    )
    ap.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).resolve().parent.parent / "registry" / "dataset_aliases.tsv",
        help="Destination TSV path (default: registry/dataset_aliases.tsv).",
    )
    ap.add_argument("--batch-size", type=int, default=40, help="Batch size for ENA/NCBI OR queries.")
    args = ap.parse_args(argv)
    if args.batch_size < 1:
        raise ValueError("--batch-size must be >= 1")
    summary = refresh_aliases(args.input, args.output, batch_size=args.batch_size)
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
