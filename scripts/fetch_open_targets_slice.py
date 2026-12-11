"""Fetch one disease's slice of the Open Targets Platform as raw GraphQL responses.

The slice is: every associated target with its scores; for the top genes by overall score, a bounded sample of
evidence records per data source, with the total count per source; the disease's drugs with their mechanism
targets; and baseline expression for the top genes. Responses are saved verbatim, one file per request, under
<out-root>/<release>/<disease>/raw, with a manifest naming the release, the parameters and each file's sha256.
The folder is written under a temporary name and renamed when complete, and an existing folder is never
overwritten. Build the tables from it with `a4b ot-build-tables`.

    python scripts/fetch_open_targets_slice.py MONDO_0001734 --out-root <folder> --top-n 25 --evidence-per-source 25
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import time
import urllib.error
import urllib.request

try:
    from a4b._common import (
        USER_AGENT,
        classify_credible_set_study,
        compute_credible_set_pvalue,
        norm_biosample_curie,
    )
except ModuleNotFoundError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from a4b._common import (
        USER_AGENT,
        classify_credible_set_study,
        compute_credible_set_pvalue,
        norm_biosample_curie,
    )

API_URL = "https://api.platform.opentargets.org/api/v4/graphql"
ENABLE_INDIRECT = True
TRANSIENT_HTTP_CODES = frozenset({429, 502, 503, 504})

Q_META = "query { meta { apiVersion { x y z } dataVersion { year month iteration } } }"
Q_ASSOCIATIONS = """query($id: String!, $index: Int!, $size: Int!) { disease(efoId: $id) { id name
  associatedTargets(enableIndirect: %s, page: {index: $index, size: $size}) { count rows {
    target { id approvedSymbol } score datatypeScores { id score } datasourceScores { id score } } } } }""" % str(
    ENABLE_INDIRECT
).lower()
Q_ASSOCIATIONS_FILTERED = """query($id: String!, $bf: String!, $index: Int!, $size: Int!) { disease(efoId: $id) { id name
  associatedTargets(enableIndirect: %s, BFilter: $bf, page: {index: $index, size: $size}) { count rows {
    target { id approvedSymbol } score datatypeScores { id score } datasourceScores { id score } } } } }""" % str(
    ENABLE_INDIRECT
).lower()
Q_DRUGS = """query($id: String!) { disease(efoId: $id) { id drugAndClinicalCandidates { count rows {
  id maxClinicalStage
  drug { id name drugType maximumClinicalStage
    mechanismsOfAction { rows { mechanismOfAction actionType targets { id approvedSymbol } references { source ids } } } }
  clinicalReports { id source provider origin type clinicalStage url } } } } }"""
Q_EVIDENCE = """query($id: String!, $gene: String!, $ds: String!, $size: Int!) { disease(efoId: $id) {
  evidences(ensemblIds: [$gene], datasourceIds: [$ds], enableIndirect: %s, size: $size) { count rows {
    id datasourceId datatypeId score literature diseaseFromSourceMappedId studyId confidence } } } }""" % str(
    ENABLE_INDIRECT
).lower()
Q_EXPRESSION = """query($gene: String!, $index: Int!, $size: Int!) { target(ensemblId: $gene) { id approvedSymbol
  baselineExpression(page: {index: $index, size: $size}) { count rows {
    datasourceId datatypeId unit median
    tissueBiosample { biosampleId biosampleName } celltypeBiosample { biosampleId biosampleName }
    tissueBiosampleFromSource celltypeBiosampleFromSource } } } }"""
Q_CREDIBLE_SETS = """query($gene: String!, $index: Int!, $size: Int!) { target(ensemblId: $gene) { id approvedSymbol
  credibleSets(page: {index: $index, size: $size}) { count rows {
    studyLocusId studyId studyType
    variant { id chromosome position referenceAllele alternateAllele rsIds }
    beta pValueMantissa pValueExponent finemappingMethod confidence
    study { id projectId studyType condition pubmedId
      biosample { biosampleId biosampleName } } } } } }"""

def _filter_open_core_credible_sets_detailed(
    rows: list[dict],
) -> tuple[list[dict], dict[str, int], dict[str, list[str]]]:
    """Filter OT Target.credibleSets rows to allow-listed open_core studies and collect dropped examples."""
    kept: list[dict] = []
    dropped_counts: dict[str, int] = {}
    dropped_examples: dict[str, list[str]] = {}
    for row in rows:
        allowed, reason, meta = classify_credible_set_study(row)
        if not allowed:
            dropped_counts[reason] = dropped_counts.get(reason, 0) + 1
            examples = dropped_examples.setdefault(reason, [])
            if len(examples) < 10:
                examples.append(
                    f"{meta['study_id'] or meta['project_id']}:{row.get('studyLocusId') or ''}"
                )
            continue
        study = row.get("study") or {}
        biosample_raw = row.get("biosample") or study.get("biosample") or {}
        biosample = {
            "biosampleId": norm_biosample_curie(biosample_raw.get("biosampleId")),
            "biosampleName": biosample_raw.get("biosampleName"),
        }
        kept_row = {
            **row,
            "studyId": meta["study_id"],
            "projectId": meta["project_id"],
            "pValue": compute_credible_set_pvalue(row),
            "biosample": biosample,
            "original_source": meta["original_source"],
            "evidence_channel": meta["evidence_channel"],
            "licence": meta["licence"],
            "licence_layer": meta["licence_layer"],
        }
        kept.append(kept_row)
    return kept, dropped_counts, dropped_examples


def filter_open_core_credible_sets(rows: list[dict]) -> tuple[list[dict], dict[str, int]]:
    """Filter OT Target.credibleSets rows to allow-listed open_core studies and normalize key fields."""
    kept, dropped_counts, _examples = _filter_open_core_credible_sets_detailed(rows)
    return kept, dropped_counts


class Client:
    def __init__(self, pause_s: float, max_retries: int = 4):
        self.pause_s = pause_s
        self.max_retries = max_retries
        self.n_requests = 0

    def post(self, query: str, variables: dict) -> dict:
        body = json.dumps({"query": query, "variables": variables}).encode()
        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                time.sleep(min(30.0, float(2 ** attempt)))
            elif self.n_requests:
                time.sleep(self.pause_s)
            self.n_requests += 1
            req = urllib.request.Request(
                API_URL, data=body, headers={"Content-Type": "application/json", "User-Agent": USER_AGENT}
            )
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:
                    doc = json.load(resp)
            except urllib.error.HTTPError as exc:
                if exc.code in TRANSIENT_HTTP_CODES and attempt < self.max_retries:
                    continue
                raise
            except (urllib.error.URLError, TimeoutError):
                if attempt < self.max_retries:
                    continue
                raise
            if doc.get("errors"):
                raise RuntimeError(f"GraphQL errors for variables {variables}: {doc['errors']}")
            return doc
        raise AssertionError("unreachable")


def _check_count(rows: list, count: int, what: str) -> None:
    if len(rows) != count:
        raise RuntimeError(f"{what}: fetched {len(rows)} rows but the API reports count={count}")


def _fetch_associations(client: Client, disease_id: str, max_rows: int, record) -> tuple[list[dict], str]:
    variables = {"id": disease_id, "index": 0, "size": max_rows}
    doc = client.post(Q_ASSOCIATIONS, variables)
    if doc["data"]["disease"] is None:
        raise RuntimeError(f"Open Targets has no disease {disease_id}")
    at = doc["data"]["disease"]["associatedTargets"]
    total = at["count"]
    if total <= max_rows:
        _check_count(at["rows"], total, "associatedTargets (raise --max-rows)")
        if len({r["target"]["id"] for r in at["rows"]}) != len(at["rows"]):
            raise RuntimeError("associatedTargets: a target appears twice")
        record("associations", "associations.json", Q_ASSOCIATIONS, variables, doc)
        return at["rows"], "one page per list: paging over tied scores returned overlapping pages on 2026-12-01"

    head_vars = {"id": disease_id, "index": 0, "size": 0}
    head_doc = client.post(Q_ASSOCIATIONS, head_vars)
    record("associations", "associations_total.json", Q_ASSOCIATIONS, head_vars, head_doc)

    probe = client.post(Q_ASSOCIATIONS_FILTERED, {"id": disease_id, "bf": "ENSG00000", "index": 0, "size": 0})
    probe_count = probe["data"]["disease"]["associatedTargets"]["count"]
    prefix_base = "ENSG00000" if probe_count == total else "ENSG0000"
    stack = [f"{prefix_base}{d}" for d in range(9, -1, -1)]
    rows: list[dict] = []
    while stack:
        bf = stack.pop()
        v = {"id": disease_id, "bf": bf, "index": 0, "size": max_rows}
        pdoc = client.post(Q_ASSOCIATIONS_FILTERED, v)
        pat = pdoc["data"]["disease"]["associatedTargets"]
        if pat["count"] == 0:
            continue
        if pat["count"] > max_rows:
            if len(bf) >= 15:
                raise RuntimeError(f"associatedTargets {bf}: count {pat['count']} still exceeds max_rows={max_rows}")
            stack.extend(f"{bf}{d}" for d in range(9, -1, -1))
            continue
        _check_count(pat["rows"], pat["count"], f"associatedTargets {bf}")
        record("associations", f"associations_{bf}.json", Q_ASSOCIATIONS_FILTERED, v, pdoc)
        rows.extend(pat["rows"])

    _check_count(rows, total, "associatedTargets (partitioned by Ensembl ID prefix)")
    if len({r["target"]["id"] for r in rows}) != len(rows):
        raise RuntimeError("associatedTargets: a target appears twice")
    return rows, "partitioned by BFilter Ensembl ID prefix when count > max_rows"


def _fetch_target_credible_sets_detailed(
    client: Client, gene: str, max_rows: int
) -> tuple[dict, dict[str, int], dict[str, list[str]]]:
    page_idx = 0
    all_rows: list[dict] = []
    first_target: dict | None = None
    expected_total: int | None = None
    while True:
        variables = {"gene": gene, "index": page_idx, "size": max_rows}
        doc = client.post(Q_CREDIBLE_SETS, variables)
        target = doc["data"]["target"]
        if target is None:
            raise RuntimeError(f"Open Targets has no target {gene}")
        cs = target["credibleSets"]
        if first_target is None:
            first_target = target
            expected_total = cs["count"]
        batch = cs["rows"]
        all_rows.extend(batch)
        if len(all_rows) >= expected_total or not batch:
            break
        page_idx += 1
    _check_count(all_rows, expected_total or 0, f"credibleSets {gene}")
    kept, dropped, dropped_examples = _filter_open_core_credible_sets_detailed(all_rows)
    filtered_doc = {
        "data": {
            "target": {
                "id": first_target["id"],
                "approvedSymbol": first_target["approvedSymbol"],
                "credibleSets": {
                    "count": len(kept),
                    "rawCount": expected_total,
                    "rows": kept,
                },
            }
        }
    }
    return filtered_doc, dropped, dropped_examples


def _fetch_target_credible_sets(
    client: Client, gene: str, max_rows: int
) -> tuple[dict, dict[str, int]]:
    filtered_doc, dropped, _examples = _fetch_target_credible_sets_detailed(client, gene, max_rows)
    return filtered_doc, dropped


def fetch(
    disease_id: str,
    out_root: Path,
    top_n: int,
    evidence_per_source: int,
    max_rows: int,
    pause_s: float,
    *,
    include_credible_sets: bool = False,
) -> Path:
    if not re.fullmatch(r"[A-Za-z]+_\d+", disease_id):
        raise ValueError(f"Disease ID must look like MONDO_0001734, got {disease_id!r}")
    client = Client(pause_s)
    requests: list[dict] = []
    files: dict[str, dict] = {}

    def record(kind: str, name: str, query: str, variables: dict, doc: dict) -> None:
        files[name] = {"query": query, "variables": variables, "response": doc}
        requests.append({"kind": kind, "file": name, "variables": variables})

    meta = client.post(Q_META, {})
    dv = meta["data"]["meta"]["dataVersion"]
    release = f"{dv['year']}.{dv['month']}" + (f".{dv['iteration']}" if dv.get("iteration") else "")
    av = meta["data"]["meta"]["apiVersion"]
    record("meta", "meta.json", Q_META, {}, meta)

    final_dir = out_root / release / disease_id / "raw"
    if final_dir.exists() or final_dir.is_symlink():
        raise FileExistsError(f"{final_dir} already exists; refusing to overwrite a previous fetch")

    assoc_rows, paging_note = _fetch_associations(client, disease_id, max_rows, record)
    print(f"associations: {len(assoc_rows)} targets", file=sys.stderr)

    doc = client.post(Q_DRUGS, {"id": disease_id})
    dc = doc["data"]["disease"]["drugAndClinicalCandidates"]
    _check_count(dc["rows"], dc["count"], "drugAndClinicalCandidates")
    record("drugs", "drugs.json", Q_DRUGS, {"id": disease_id}, doc)
    print(f"drugs: {dc['count']} clinical candidates", file=sys.stderr)

    ranked = sorted(assoc_rows, key=lambda r: (-r["score"], r["target"]["id"]))[:top_n]
    top_genes = [r["target"]["id"] for r in ranked]
    cs_exclusions: dict[str, int] = {}
    cs_exclusion_examples: dict[str, list[str]] = {}
    for r in ranked:
        gene = r["target"]["id"]
        if not re.fullmatch(r"ENSG\d{11}", gene):
            raise ValueError(f"Unexpected target ID {gene!r}")
        for ds in sorted(s["id"] for s in r["datasourceScores"]):
            if not re.fullmatch(r"[A-Za-z0-9_]+", ds):
                raise ValueError(f"Unexpected datasource ID {ds!r}")
            variables = {"id": disease_id, "gene": gene, "ds": ds, "size": evidence_per_source}
            doc = client.post(Q_EVIDENCE, variables)
            ev = doc["data"]["disease"]["evidences"]
            if len(ev["rows"]) != min(ev["count"], evidence_per_source):
                raise RuntimeError(f"evidence {gene}/{ds}: {len(ev['rows'])} rows for count {ev['count']}")
            record("evidence", f"evidence_{gene}_{ds}.json", Q_EVIDENCE, variables, doc)

        variables = {"gene": gene, "index": 0, "size": max_rows}
        doc = client.post(Q_EXPRESSION, variables)
        be = doc["data"]["target"]["baselineExpression"]
        _check_count(be["rows"], be["count"], f"baselineExpression {gene} (raise --max-rows)")
        record("expression", f"expression_{gene}.json", Q_EXPRESSION, variables, doc)

        cs_note = ""
        if include_credible_sets:
            cs_doc, cs_dropped, cs_examples = _fetch_target_credible_sets_detailed(client, gene, max_rows)
            for reason, n in cs_dropped.items():
                cs_exclusions[reason] = cs_exclusions.get(reason, 0) + n
                merged_ex = cs_exclusion_examples.setdefault(reason, [])
                for ex in cs_examples.get(reason, []):
                    if len(merged_ex) < 10 and ex not in merged_ex:
                        merged_ex.append(ex)
            record(
                "credible_sets",
                f"credible_sets_{gene}.json",
                Q_CREDIBLE_SETS,
                {"gene": gene, "index": 0, "size": max_rows},
                cs_doc,
            )
            cs_note = f", {cs_doc['data']['target']['credibleSets']['count']} open_core credibleSets"

        print(f"{r['target']['approvedSymbol']}: evidence for {len(r['datasourceScores'])} sources, "
              f"{be['count']} expression rows{cs_note}", file=sys.stderr)

    final_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = final_dir.parent / f".raw.partial.{os.getpid()}"
    tmp_dir.mkdir()
    try:
        sha: dict[str, str] = {}
        for name, content in files.items():
            data = json.dumps(content, indent=1, sort_keys=True).encode()
            (tmp_dir / name).write_bytes(data)
            sha[name] = hashlib.sha256(data).hexdigest()
        manifest = {
            "disease_id": disease_id,
            "api_url": API_URL,
            "api_version": f"{av['x']}.{av['y']}.{av['z']}",
            "release": release,
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "enable_indirect": ENABLE_INDIRECT,
            "top_n": top_n,
            "evidence_per_source": evidence_per_source,
            "max_rows": max_rows,
            "paging": paging_note,
            "pause_s": pause_s,
            "user_agent": USER_AGENT,
            "n_requests": client.n_requests,
            "top_genes": top_genes,
            "requests": requests,
            "sha256": sha,
        }
        if include_credible_sets:
            manifest["include_credible_sets"] = True
            manifest["credible_sets_exclusions"] = cs_exclusions
            manifest["credible_sets_exclusion_examples"] = cs_exclusion_examples
        (tmp_dir / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        os.rename(tmp_dir, final_dir)
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir)
    return final_dir


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("disease_id", help="Open Targets disease ID, e.g. MONDO_0001734")
    ap.add_argument("--top-n", type=int, default=25, help="genes, by overall score, that get evidence and expression")
    ap.add_argument("--evidence-per-source", type=int, default=25, help="evidence records kept per gene and source")
    ap.add_argument("--max-rows", type=int, default=3000, help="rows per list (the API allows at most 3000); fails if a list is longer")
    ap.add_argument("--pause", type=float, default=1.0, help="seconds between requests")
    ap.add_argument("--include-credible-sets", action="store_true",
                    help="opt-in: fetch Target.credibleSets filtered to open_core studies (excludes FinnGen)")
    ap.add_argument("--out-root", type=Path, required=True, help="folder for raw responses, outside the repository")
    args = ap.parse_args(argv)
    out = fetch(
        args.disease_id,
        args.out_root,
        args.top_n,
        args.evidence_per_source,
        args.max_rows,
        args.pause,
        include_credible_sets=args.include_credible_sets,
    )
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
