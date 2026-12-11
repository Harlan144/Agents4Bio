"""KAN-273 Phase 1: backbone source registry, channel/licence gates, GOA GAF 2.2, OT credibleSets, and release verifier.

100% offline tests (socket.connect blocked).
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import sqlite3
import subprocess
import sys
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_backbone_goa as bbg  # noqa: E402
import fetch_open_targets_slice as fots  # noqa: E402
import verify_backbone_import as vbi  # noqa: E402
from a4b._common import (  # noqa: E402
    EVIDENCE_CHANNELS,
    FORBIDDEN_OPEN_CORE_CHANNELS,
    USER_AGENT,
    classify_credible_set_study,
    is_forbidden_backbone_filename,
    load_backbone_sources,
    require_open_core_source,
)
from a4b.backbone_goa import UniProtGeneResolver, build_goa_tables  # noqa: E402
from a4b.backbone_release import (  # noqa: E402
    build_backbone_release,
    check_jensen_source_file,
    is_allowed_jensen_tissue_experiment_source,
    should_keep_jensen_knowledge_row,
)
from a4b.imports import (  # noqa: E402
    BACKBONE_SCHEMAS,
    build_open_targets_tables,
    deduplicate_assertions,
    load_licence_table,
    read_backbone_table,
    validate_backbone_table,
    write_backbone_table,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
VERIFIER_SCRIPT = REPO_ROOT / "scripts" / "verify_backbone_import.py"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _make_synthetic_registry_sqlite(db_path: Path, *, with_go_terms: bool = False) -> Path:
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE terms (seq INTEGER PRIMARY KEY, id TEXT UNIQUE, type TEXT, taxon TEXT, record TEXT);
            CREATE TABLE keys (key TEXT, seq INTEGER, rank INTEGER);
            """
        )
        terms = [
            (0, "ENSG00000103197", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000103197", "name": "TSC2"})),
            (1, "ENSG00000165699", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000165699", "name": "TSC1"})),
            (2, "ENSG00000198793", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000198793", "name": "MTOR"})),
            (3, "ENSG00000216649", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000216649", "name": "GAGE12E"})),
            (4, "ENSG00000227488", "gene", "NCBITaxon:9606", json.dumps({"id": "ENSG00000227488", "name": "GAGE12D"})),
            (5, "ENSMUSG00000026849", "gene", "NCBITaxon:10090", json.dumps({"id": "ENSMUSG00000026849", "name": "Tsc2"})),
        ]
        if with_go_terms:
            terms.append(
                (6, "GO:0005737", "cellular_component", None, json.dumps({"id": "GO:0005737", "name": "cytoplasm"}))
            )
        conn.executemany("INSERT INTO terms VALUES (?,?,?,?,?)", terms)
        keys = [
            ("uniprot:p49815", 0, 1),
            ("uniprot:q92574", 1, 1),
            ("uniprot:p42345", 2, 1),
            ("uniprot:a1l429", 3, 2),
            ("uniprot:a1l429", 4, 2),
            ("uniprot:q61037", 5, 1),
        ]
        conn.executemany("INSERT INTO keys VALUES (?,?,?)", keys)
        conn.commit()
    finally:
        conn.close()
    return db_path


def _gaf_line(
    acc: str,
    symbol: str,
    qualifier: str,
    go_id: str,
    ev: str,
    aspect: str,
    *,
    db: str = "UniProtKB",
    refs: str = "PMID:12345678",
    taxon: str = "taxon:9606",
    date: str = "20260501",
    assigned_by: str = "UniProt",
) -> str:
    cols = [
        db, acc, symbol, qualifier, go_id, refs, ev, "", aspect,
        f"{symbol} protein", "", "protein", taxon, date, assigned_by, "", "",
    ]
    assert len(cols) == 17
    return "\t".join(cols)


def _write_sample_gaf(path: Path, *, compress: bool = True) -> Path:
    lines = [
        "!gaf-version: 2.2",
        "!date-generated: 2026-05-21T08:10",
        "!go-version: releases/2026-04-27",
        # 11 experimental codes + TAS + IC
        _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "IDA", "C", refs="PMID:1001"),
        _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "EXP", "C", refs="PMID:1002"),  # dedup with IDA above
        _gaf_line("P49815", "TSC2", "is_active_in", "GO:0005764", "IPI", "C", refs="PMID:1003"),
        _gaf_line("P49815", "TSC2", "part_of", "GO:0033596", "IMP", "C", refs="PMID:1004"),
        _gaf_line("Q92574", "TSC1", "NOT|located_in", "GO:0005634", "IGI", "C", refs="PMID:1005"),
        _gaf_line("Q92574", "TSC1", "involved_in", "GO:0032007", "IEP", "P", refs="PMID:1006"),
        _gaf_line("P42345", "MTOR", "enables", "GO:0004674", "HTP", "F", refs="PMID:1007"),
        _gaf_line("P42345", "MTOR", "located_in", "GO:0005765", "HDA", "C", refs="PMID:1008"),
        _gaf_line("P42345", "MTOR", "involved_in", "GO:0006914", "HMP", "P", refs="PMID:1009"),
        _gaf_line("P42345", "MTOR", "NOT|enables", "GO:0003700", "HGI", "F", refs="PMID:1010"),
        _gaf_line("P42345", "MTOR", "involved_in", "GO:0031929", "HEP", "P", refs="PMID:1011"),
        _gaf_line("P49815", "TSC2", "involved_in", "GO:0007165", "TAS", "P", refs="PMID:1012"),
        _gaf_line("Q92574", "TSC1", "part_of", "GO:0033596", "IC", "C", refs="GO_REF:0000024"),
        # IBA -> separate phylogenetic_iba channel
        _gaf_line("P49815", "TSC2", "enables", "GO:0005096", "IBA", "F", refs="PMID:2001"),
        # Excluded rows
        _gaf_line("P49815", "TSC2", "located_in", "GO:0005829", "IEA", "C", refs="GO_REF:0000002"),
        _gaf_line("Q92574", "TSC1", "involved_in", "GO:0006468", "ISS", "P", refs="PMID:3001"),
        _gaf_line("P49815", "TSC2", "located_in", "GO:0005575", "IDA", "C", refs="PMID:3002"),  # root term
        _gaf_line("Q99999", "MISSING", "located_in", "GO:0005737", "IDA", "C", refs="PMID:3003"),  # unresolved UniProt
        _gaf_line("A1L429", "GAGE12E", "located_in", "GO:0005634", "IDA", "C", refs="PMID:3004"),  # ambiguous UniProt
        _gaf_line("Q61037", "Tsc2", "located_in", "GO:0005737", "IDA", "C", taxon="taxon:10090"),  # non-human
    ]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    if compress:
        with gzip.open(path, "wb") as gz:
            gz.write(payload)
    else:
        path.write_bytes(payload)
    return path


def test_backbone_sources_registry_and_fail_closed_blocks() -> None:
    # Backward compatibility of open_targets_sources.tsv
    ot_tbl = load_licence_table()
    assert len(ot_tbl) == 22

    sources = load_backbone_sources()
    for oc_src in (
        "goa_human",
        "jensen_compartments",
        "jensen_tissues",
        "gtex_v10_eqtl",
        "eqtl_catalogue",
        "gwas_catalog",
        "ot_credible_sets_gwas",
        "ot_credible_sets_eqtl",
    ):
        assert sources[oc_src]["licence_layer"] == "open_core"
        assert sources[oc_src]["attribution_text"]
        assert sources[oc_src]["upstream_url"].startswith("https://")
        require_open_core_source(oc_src, sources)

    # Blocked and unreviewed sources fail closed
    assert sources["harmonizome"]["licence_layer"] == "restricted"
    assert sources["kegg"]["licence_layer"] == "restricted"
    assert sources["rummagene"]["licence_layer"] == "restricted"
    assert sources["dgidb"]["licence_layer"] == "unreviewed"
    assert sources["jaspar"]["licence_layer"] == "excluded_epistemic"
    assert sources["finngen"]["licence_layer"] == "restricted"
    assert sources["gwas_credible_sets"]["licence_layer"] == "unreviewed"
    assert sources["eqtl"]["licence_layer"] == "unreviewed"

    for blocked in (
        "harmonizome",
        "kegg",
        "rummagene",
        "dgidb",
        "jaspar",
        "finngen",
        "gwas_credible_sets",
        "eqtl",
        "unlisted_src",
    ):
        with pytest.raises(ValueError, match="refused"):
            require_open_core_source(blocked, sources)

    for bad_ch in FORBIDDEN_OPEN_CORE_CHANNELS:
        with pytest.raises(ValueError, match="forbidden open_core"):
            require_open_core_source("goa_human", sources, channel=bad_ch)


def test_jensen_allowlist_and_forbidden_filename_gates() -> None:
    for ok in ("HPA", "HPA-RNA", "RNA-seq"):
        assert is_allowed_jensen_tissue_experiment_source(ok) is True
    for bad in ("GNF", "HPM", "Exon array", "Cardiac proteome", "UniGene", "unknown"):
        assert is_allowed_jensen_tissue_experiment_source(bad) is False

    for bad_name in (
        "human_compartment_textmining_full.tsv",
        "human_tissue_textmining_full.tsv",
        "human_compartment_integrated_full.tsv",
        "jaspar_predictions_hg38.parquet",
    ):
        assert is_forbidden_backbone_filename(bad_name) is True
        with pytest.raises(ValueError, match="forbidden backbone filename"):
            check_jensen_source_file(bad_name)

    assert should_keep_jensen_knowledge_row("IEA", "GO:0005737", 5.0)[0] is False
    assert should_keep_jensen_knowledge_row("CURATED", "GO:0005575", 5.0)[0] is False
    assert should_keep_jensen_knowledge_row("CURATED", "BTO:0000000", 5.0)[0] is False
    assert should_keep_jensen_knowledge_row("CURATED", "GO:0005737", 2.5)[0] is False
    assert should_keep_jensen_knowledge_row("CURATED", "GO:0005737", 4.0)[0] is True


def test_goa_parser_filters_negations_dedup_and_exclusions(tmp_path: Path) -> None:
    db_path = _make_synthetic_registry_sqlite(tmp_path / "registry_v1.sqlite", with_go_terms=True)
    gaf_path = _write_sample_gaf(tmp_path / "goa_human.gaf.gz", compress=True)
    out_dir = tmp_path / "goa_out"

    summary = build_goa_tables(gaf_path, out_dir, registry_db=db_path)
    assert summary["upstream_release"] == "goa_human@2026-05-21;go:2026-04-27"
    # 13 open_core rows minus 1 deduped (P49815 GO:0005737 located_in) = 12
    assert summary["rows"]["backbone_assertions"] == 12
    assert summary["rows"]["phylogenetic_iba"] == 1
    assert summary["negated_rows_kept"]["backbone_assertions"] == 2

    oc_tbl = read_backbone_table(out_dir / "assertions.parquet", "backbone_assertions")
    rows = oc_tbl.to_pylist()
    assert {r["licence_layer"] for r in rows} == {"open_core"}
    assert {r["evidence_channel"] for r in rows} == {
        "curated_experimental",
        "high_throughput_experimental",
        "curated_knowledge",
    }
    assert all(r["evidence_type"] != "IEA" and r["evidence_type"] != "IBA" for r in rows)

    # Check predicate mapping and optional GO term name lookup
    tsc2_cyto = next(r for r in rows if r["subject_id"] == "ENSG00000103197" and r["object_id"] == "GO:0005737")
    assert tsc2_cyto["relationship_type"] == "localizes_to"
    assert tsc2_cyto["object_name"] == "cytoplasm"
    assert set(tsc2_cyto["publication_ids"]) == {"PMID:1001", "PMID:1002"}

    part_of_row = next(r for r in rows if r["relationship_source"] == "part_of")
    assert part_of_row["relationship_type"] == "component_of"
    enables_row = next(r for r in rows if r["relationship_source"] == "enables")
    assert enables_row["relationship_type"] is None

    # Check NOT| negations
    neg_rows = [r for r in rows if r["negated"]]
    assert len(neg_rows) == 2
    assert {r["relationship_source"] for r in neg_rows} == {"NOT|located_in", "NOT|enables"}
    neg_loc = next(r for r in neg_rows if r["relationship_source"] == "NOT|located_in")
    assert neg_loc["relationship_type"] is None

    # Check phylogenetic_iba separate table
    iba_tbl = read_backbone_table(out_dir / "phylogenetic_iba.parquet", "phylogenetic_iba")
    assert iba_tbl.num_rows == 1
    assert iba_tbl.to_pylist()[0]["evidence_channel"] == "phylogenetic_iba"

    # Check exclusions.csv counts every dropped reason
    excl_rows = list(csv.DictReader((out_dir / "exclusions.csv").open(encoding="utf-8")))
    by_reason = {r["reason"]: int(r["count"]) for r in excl_rows}
    assert by_reason["excluded electronic_iea (IEA)"] == 1
    assert by_reason["excluded non-open_core GO evidence code ISS"] == 1
    assert by_reason["uninformative root GO term"] == 1
    assert by_reason["unresolved UniProt accession in registry_v1"] == 1
    assert by_reason["ambiguous UniProt accession (maps to multiple human Ensembl genes)"] == 1
    assert by_reason["non-human taxon 'taxon:10090'"] == 1
    assert by_reason["duplicate (subject_id, object_id, relationship_source, original_source) collapsed"] == 1


def test_goa_cli_and_generic_user_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = _make_synthetic_registry_sqlite(tmp_path / "registry_v1.sqlite", with_go_terms=False)
    gaf_path = _write_sample_gaf(tmp_path / "goa_human.gaf", compress=False)
    go_json = tmp_path / "go_terms.json"
    go_json.write_text(json.dumps({"GO:0005737": "cytoplasm"}), encoding="utf-8")

    gaf_sha = hashlib.sha256(gaf_path.read_bytes()).hexdigest()
    # Unpinned local --gaf refused cleanly without writing outputs
    unpinned_local_out = tmp_path / "cli_unpinned_local"
    rc_unpinned = bbg.main([
        "--gaf", str(gaf_path),
        "--out-dir", str(unpinned_local_out),
        "--registry-db", str(db_path),
    ])
    assert rc_unpinned == 1 and not (unpinned_local_out / "assertions.parquet").exists()

    out_dir = tmp_path / "cli_goa_out"
    rc = bbg.main([
        "--gaf", str(gaf_path),
        "--out-dir", str(out_dir),
        "--registry-db", str(db_path),
        "--go-terms-json", str(go_json),
        "--expected-sha256", gaf_sha,
    ])
    assert rc == 0
    rows = read_backbone_table(out_dir / "assertions.parquet", "backbone_assertions").to_pylist()
    assert any(r["object_id"] == "GO:0005737" and r["object_name"] == "cytoplasm" for r in rows)

    seen_headers: list[dict[str, str]] = []

    class _FakeResp:
        def __init__(self, data: bytes, *, status: int = 200, headers: dict[str, str] | None = None):
            self._pos = 0
            self._data = data
            self.status = status
            self.code = status
            self.msg = "OK" if status == 200 else "Found"
            import email.message
            msg = email.message.Message()
            for k, v in (headers or {}).items():
                msg[k] = v
            self.headers = msg
            self.info = lambda: msg

        def read(self, n: int = -1) -> bytes:
            if n < 0:
                out = self._data[self._pos:]
                self._pos = len(self._data)
                return out
            out = self._data[self._pos:self._pos + n]
            self._pos += len(out)
            return out

        def geturl(self) -> str:
            return "https://current.geneontology.org/annotations/goa_human.gaf.gz"

        def close(self) -> None:
            return None

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    ok_sha = hashlib.sha256(b"ok").hexdigest()

    def fake_https_open(self, req):
        seen_headers.append(dict(req.header_items()))
        return _FakeResp(b"ok", headers={"Content-Length": "2"})

    monkeypatch.setattr(bbg.urllib.request.HTTPSHandler, "https_open", fake_https_open)
    dl = bbg.download_goa_gaf(tmp_path / "dl.gaf.gz", expected_sha256=ok_sha)
    assert dl.read_bytes() == b"ok"
    assert len(seen_headers) == 1
    assert seen_headers[0].get("User-agent") == USER_AGENT
    assert set(seen_headers[0]) <= {"Host", "User-agent"}

    # Unpinned CLI --download fails loudly without touching network
    unpinned_rc = bbg.main([
        "--gaf", str(tmp_path / "unpinned.gaf.gz"),
        "--out-dir", str(tmp_path / "unpinned_out"),
        "--registry-db", str(db_path),
        "--download",
    ])
    assert unpinned_rc == 1
    assert not (tmp_path / "unpinned.gaf.gz").exists()

    # SHA-256 mismatch refuses download and writes nothing
    bad_dl_path = tmp_path / "wrong_sha.gaf.gz"
    with pytest.raises(ValueError, match="SHA-256 pin mismatch"):
        bbg.download_goa_gaf(bad_dl_path, expected_sha256="0" * 64)
    assert not bad_dl_path.exists()

    # Truncated Content-Length rejected
    def fake_trunc_open(self, req):
        return _FakeResp(b"ok", headers={"Content-Length": "10"})

    monkeypatch.setattr(bbg.urllib.request.HTTPSHandler, "https_open", fake_trunc_open)
    with pytest.raises(ValueError, match="Truncated"):
        bbg.download_goa_gaf(tmp_path / "trunc.gaf.gz", expected_sha256=ok_sha)

    monkeypatch.setattr(bbg.urllib.request.HTTPSHandler, "https_open", fake_https_open)

    # HTTP URL rejected before transport
    with pytest.raises(ValueError, match="https://"):
        bbg.download_goa_gaf(tmp_path / "bad_http.gaf.gz", url="http://evil.example.org/goa.gaf.gz", expected_sha256=ok_sha)

    # Size cap enforced
    with pytest.raises(ValueError, match="maximum size"):
        bbg.download_goa_gaf(tmp_path / "too_big.gaf.gz", expected_sha256=ok_sha, max_bytes=1)

    # HTTP 302 redirect refused via _RefuseRedirect
    def fake_redirect_open(self, req):
        return _FakeResp(b"", status=302, headers={"Location": "http://evil.example.org/downgrade.gaf.gz"})

    monkeypatch.setattr(bbg.urllib.request.HTTPSHandler, "https_open", fake_redirect_open)
    with pytest.raises(ValueError, match="redirect"):
        bbg.download_goa_gaf(tmp_path / "redir.gaf.gz", expected_sha256=ok_sha)


def test_fetch_credible_sets_opt_in_excludes_finngen_and_preserves_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_uas: list[str] = []

    def fake_post(self, query: str, variables: dict) -> dict:
        seen_uas.append(fots.USER_AGENT)
        if "meta {" in query:
            return {"data": {"meta": {"apiVersion": {"x": 26, "y": 9, "z": 0},
                                      "dataVersion": {"year": 26, "month": 9, "iteration": None}}}}
        if "associatedTargets(" in query:
            return {"data": {"disease": {
                "id": "MONDO_0001734",
                "name": "tuberous sclerosis",
                "associatedTargets": {
                    "count": 1,
                    "rows": [{
                        "target": {"id": "ENSG00000103197", "approvedSymbol": "TSC2"},
                        "score": 0.9,
                        "datatypeScores": [{"id": "genetic_association", "score": 0.9}],
                        "datasourceScores": [{"id": "eva", "score": 0.9}],
                    }],
                },
            }}}
        if "drugAndClinicalCandidates" in query:
            return {"data": {"disease": {"id": "MONDO_0001734",
                                         "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
        if "evidences(" in query:
            return {"data": {"disease": {"evidences": {"count": 0, "rows": []}}}}
        if "baselineExpression(" in query:
            return {"data": {"target": {"id": variables["gene"], "approvedSymbol": "TSC2",
                                        "baselineExpression": {"count": 0, "rows": []}}}}
        if "credibleSets(" in query:
            all_cs = [
                {
                    "studyLocusId": "cs_gtex_1",
                    "studyId": "GTEx_v10_Brain_Cortex",
                    "studyType": "eqtl",
                    "variant": {"id": "16_2047981_A_G", "chromosome": "16", "position": 2047981,
                                "referenceAllele": "A", "alternateAllele": "G", "rsIds": ["rs12345"]},
                    "beta": 0.42,
                    "pValueMantissa": 1.5,
                    "pValueExponent": -12,
                    "finemappingMethod": "SuSiE",
                    "confidence": "high",
                    "study": {"id": "GTEx_v10_Brain_Cortex", "projectId": "GTEx-v10", "studyType": "eqtl",
                              "condition": None, "pubmedId": "32913098",
                              "biosample": {"biosampleId": "UBERON_0000956", "biosampleName": "cerebral cortex"}},
                },
                {
                    "studyLocusId": "cs_finngen_bad",
                    "studyId": "FINNGEN_R11_G6_EPLEPSY",
                    "studyType": "gwas",
                    "variant": {"id": "16_2048000_C_T", "chromosome": "16", "position": 2048000,
                                "referenceAllele": "C", "alternateAllele": "T", "rsIds": ["rs999"]},
                    "beta": -0.3,
                    "pValueMantissa": 2.0,
                    "pValueExponent": -9,
                    "finemappingMethod": "SuSiE",
                    "confidence": "high",
                    "study": {"id": "FINNGEN_R11_G6_EPLEPSY", "projectId": "FinnGen", "studyType": "gwas",
                              "condition": "epilepsy", "pubmedId": None, "biosample": None},
                },
                {
                    "studyLocusId": "cs_gwas_ok",
                    "studyId": "GCST90001234",
                    "studyType": "gwas",
                    "variant": {"id": "16_2049000_G_A", "chromosome": "16", "position": 2049000,
                                "referenceAllele": "G", "alternateAllele": "A", "rsIds": ["rs555"]},
                    "beta": 0.18,
                    "pValueMantissa": 3.0,
                    "pValueExponent": -10,
                    "finemappingMethod": "FINEMAP",
                    "confidence": "medium",
                    "study": {"id": "GCST90001234", "projectId": "GWAS_Catalog", "studyType": "gwas",
                              "condition": "tuberous sclerosis", "pubmedId": "35000000", "biosample": None},
                },
            ]
            start = variables["index"] * variables["size"]
            size = variables["size"]
            return {"data": {"target": {"id": "ENSG00000103197", "approvedSymbol": "TSC2",
                                        "credibleSets": {"count": len(all_cs), "rows": all_cs[start:start + size]}}}}
        raise AssertionError(f"unexpected query: {query}")

    monkeypatch.setattr(fots.Client, "post", fake_post)

    # Default (no --include-credible-sets): zero credibleSets fetched
    raw_default = fots.fetch("MONDO_0001734", tmp_path / "default", top_n=1, evidence_per_source=5,
                             max_rows=2, pause_s=0.0)
    m_def = json.loads((raw_default / "manifest.json").read_text(encoding="utf-8"))
    assert "include_credible_sets" not in m_def
    assert not any(r["kind"] == "credible_sets" for r in m_def["requests"])

    # Opt-in --include-credible-sets (with max_rows=2 to exercise pagination across 3 rows)
    raw_cs = fots.fetch("MONDO_0001734", tmp_path / "with_cs", top_n=1, evidence_per_source=5,
                        max_rows=2, pause_s=0.0, include_credible_sets=True)
    m_cs = json.loads((raw_cs / "manifest.json").read_text(encoding="utf-8"))
    assert m_cs["include_credible_sets"] is True
    assert m_cs["user_agent"] == "Python-urllib/3"
    assert m_cs["credible_sets_exclusions"] == {"excluded_restricted_finngen": 1}
    assert set(seen_uas) == {"Python-urllib/3"}

    cs_doc = json.loads((raw_cs / "credible_sets_ENSG00000103197.json").read_text(encoding="utf-8"))
    rows = cs_doc["response"]["data"]["target"]["credibleSets"]["rows"]
    assert len(rows) == 2
    assert {r["studyLocusId"] for r in rows} == {"cs_gtex_1", "cs_gwas_ok"}
    gtex_row = next(r for r in rows if r["studyLocusId"] == "cs_gtex_1")
    assert gtex_row["beta"] == pytest.approx(0.42)
    assert gtex_row["pValue"] == pytest.approx(1.5e-12)
    assert gtex_row["finemappingMethod"] == "SuSiE"
    assert gtex_row["biosample"] == {"biosampleId": "UBERON:0000956", "biosampleName": "cerebral cortex"}


def test_deduplication_and_aggregator_suppression() -> None:
    base = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base.update(
        subject_type="gene", object_type="cellular_component", relationship_type="localizes_to",
        release="r1", upstream_release="r1", evidence_channel="curated_experimental",
        publication_ids=[], source_tier="T0", licence="CC BY 4.0", licence_layer="open_core", negated=False,
    )
    r1 = {**base, "assertion_id": "a1", "subject_id": "ENSG1", "object_id": "GO:0005737",
          "relationship_source": "located_in", "original_source": "goa_human", "aggregator": "direct",
          "publication_ids": ["PMID:1"]}
    r2 = {**base, "assertion_id": "a2", "subject_id": "ENSG1", "object_id": "GO:0005737",
          "relationship_source": "located_in", "original_source": "goa_human", "aggregator": "direct",
          "publication_ids": ["PMID:2"]}
    r3 = {**base, "assertion_id": "a3", "subject_id": "ENSG1", "object_id": "GO:0005737",
          "relationship_source": "located_in", "original_source": "jensen_compartments", "aggregator": "direct",
          "evidence_channel": "curated_knowledge"}
    kept, excl = deduplicate_assertions([r1, r2, r3], direct_sources={"goa_human"})
    assert len(kept) == 1
    assert kept[0]["publication_ids"] == ["PMID:1", "PMID:2"]
    reasons = {e["reason"]: e["count"] for e in excl}
    assert reasons["duplicate (subject_id, object_id, relationship_source, original_source) collapsed"] == 1
    assert reasons["aggregator row suppressed because direct source covers (subject_id, object_id)"] == 1


def _build_full_release_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = _make_synthetic_registry_sqlite(tmp_path / "registry_v1.sqlite", with_go_terms=True)
    gaf_path = _write_sample_gaf(tmp_path / "goa_human.gaf.gz", compress=True)
    goa_dir = tmp_path / "goa_out"
    build_goa_tables(gaf_path, goa_dir, registry_db=db_path)

    ot_tables = tmp_path / "ot_tables"
    build_open_targets_tables(OT_FIXTURE, ot_tables)

    # Synthetic raw dir with credibleSets (plus FinnGen row to verify exclusion)
    def fake_post(self, query: str, variables: dict) -> dict:
        if "meta {" in query:
            return {"data": {"meta": {"apiVersion": {"x": 26, "y": 9, "z": 0},
                                      "dataVersion": {"year": 26, "month": 9, "iteration": None}}}}
        if "associatedTargets(" in query:
            return {"data": {"disease": {"id": "MONDO_0001734", "name": "tuberous sclerosis",
                                         "associatedTargets": {"count": 1, "rows": [{
                                             "target": {"id": "ENSG00000103197", "approvedSymbol": "TSC2"},
                                             "score": 0.9,
                                             "datatypeScores": [{"id": "genetic_association", "score": 0.9}],
                                             "datasourceScores": [{"id": "eva", "score": 0.9}],
                                         }]}}}}
        if "drugAndClinicalCandidates" in query:
            return {"data": {"disease": {"id": "MONDO_0001734",
                                         "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
        if "evidences(" in query:
            return {"data": {"disease": {"evidences": {"count": 0, "rows": []}}}}
        if "baselineExpression(" in query:
            return {"data": {"target": {"id": variables["gene"], "approvedSymbol": "TSC2",
                                        "baselineExpression": {"count": 0, "rows": []}}}}
        if "credibleSets(" in query:
            return {"data": {"target": {"id": "ENSG00000103197", "approvedSymbol": "TSC2",
                                        "credibleSets": {"count": 2, "rows": [
                                            {
                                                "studyLocusId": "cs_gtex_1",
                                                "studyId": "GTEx_v10_Brain",
                                                "studyType": "eqtl",
                                                "variant": {"id": "16_2047981_A_G", "rsIds": ["rs12345"]},
                                                "beta": 0.42,
                                                "pValueMantissa": 1.5,
                                                "pValueExponent": -12,
                                                "finemappingMethod": "SuSiE",
                                                "confidence": "high",
                                                "study": {"id": "GTEx_v10_Brain", "projectId": "GTEx-v10",
                                                          "studyType": "eqtl", "pubmedId": "32913098",
                                                          "biosample": {"biosampleId": "UBERON_0000956",
                                                                        "biosampleName": "cerebral cortex"}},
                                            },
                                            {
                                                "studyLocusId": "cs_finngen",
                                                "studyId": "FINNGEN_R11_TEST",
                                                "studyType": "gwas",
                                                "variant": {"id": "16_2048000_C_T", "rsIds": ["rs999"]},
                                                "beta": 0.2,
                                                "pValueMantissa": 1.0,
                                                "pValueExponent": -8,
                                                "finemappingMethod": "SuSiE",
                                                "confidence": "high",
                                                "study": {"id": "FINNGEN_R11_TEST", "projectId": "FinnGen",
                                                          "studyType": "gwas"},
                                            },
                                        ]}}}}
        raise AssertionError(f"unexpected query: {query}")

    monkeypatch.setattr(fots.Client, "post", fake_post)
    ot_raw = fots.fetch("MONDO_0001734", tmp_path / "ot_raw", top_n=1, evidence_per_source=5,
                        max_rows=10, pause_s=0.0, include_credible_sets=True)

    rel_dir = tmp_path / "backbone_release"
    build_backbone_release(
        rel_dir,
        goa_dir=goa_dir,
        ot_tables_dirs=[ot_tables],
        ot_raw_dirs=[ot_raw],
        release="backbone-test-v1",
    )
    return rel_dir


def test_backbone_release_builds_and_passes_isolated_stdlib_verifier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)

    summary = vbi.verify_backbone_import(rel_dir)
    assert summary["format"] == "a4b_backbone_v1"
    assert summary["layer"] == "open_core"
    assert summary["counts"]["assertions"] > 12
    assert summary["counts"]["levels"] > 0
    assert summary["counts"]["variant_assertions"] == 1
    assert summary["counts"]["phylogenetic_iba"] == 1
    assert "goa_human" in summary["sources"]
    assert "ot_credible_sets_eqtl" in summary["sources"]
    assert "eqtl" not in summary["sources"]

    # Run verifier in strict isolated stdlib-only mode (`python -I`)
    proc = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(rel_dir), "--json"],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == summary

    # Verify Parquet tables use Zstd compression and validate cleanly
    meta = pq.read_metadata(rel_dir / "assertions.parquet")
    assert meta.row_group(0).column(0).compression == "ZSTD"

    # Verify LICENSE-DATA.md names every active source
    lic_md = (rel_dir / "LICENSE-DATA.md").read_text(encoding="utf-8")
    for src in summary["sources"]:
        assert src in lic_md


def _resign_release(rel_dir: Path) -> None:
    manifest = json.loads((rel_dir / "manifest.json").read_text(encoding="utf-8"))
    for fname in manifest["files"]:
        manifest["sha256"][fname] = hashlib.sha256((rel_dir / fname).read_bytes()).hexdigest()
    (rel_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("blocked_src", ["harmonizome", "kegg", "rummagene", "dgidb", "jaspar", "finngen"])
def test_blocked_sources_cannot_enter_backbone_even_if_claimed_open_core(
    tmp_path: Path, blocked_src: str
) -> None:
    row = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    row.update(
        assertion_id=f"bad-{blocked_src}",
        subject_id="ENSG00000103197",
        subject_type="gene",
        object_id="GO:0005737",
        object_type="cellular_component",
        relationship_source="located_in",
        original_source=blocked_src,
        aggregator="direct",
        release="2026-12-09",
        upstream_release=f"{blocked_src}@2026-12-09",
        evidence_channel="curated_knowledge",
        negated=False,
        publication_ids=[],
        source_tier="T0",
        licence="CC BY 4.0",
        licence_layer="open_core",
    )
    bad_pq = tmp_path / f"bad_{blocked_src}.parquet"
    # Bypass write_backbone_table source check to simulate hostile input file
    pq.write_table(pa.Table.from_pylist([row], schema=BACKBONE_SCHEMAS["backbone_assertions"]), bad_pq)
    with pytest.raises(ValueError, match="refused"):
        build_backbone_release(tmp_path / f"rel_{blocked_src}", extra_assertions_files=[bad_pq])


def test_verifier_refuses_symlinks_sha_mismatch_forbidden_filenames_and_hostile_channels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)

    # 1. Symlink refusal (root & file)
    linked_root = tmp_path / "linked_rel"
    linked_root.symlink_to(rel_dir)
    with pytest.raises(ValueError, match="symlink"):
        vbi.verify_backbone_import(linked_root)

    sym_file = tmp_path / "sym_file_rel"
    shutil.copytree(rel_dir, sym_file)
    (sym_file / "exclusions.csv").unlink()
    (sym_file / "exclusions.csv").symlink_to(rel_dir / "exclusions.csv")
    with pytest.raises(ValueError, match="symlink"):
        vbi.verify_backbone_import(sym_file)

    # 2. SHA-256 mismatch
    tampered = tmp_path / "tampered_sha"
    shutil.copytree(rel_dir, tampered)
    (tampered / "LICENSE-DATA.md").write_text("tampered\n", encoding="utf-8")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        vbi.verify_backbone_import(tampered)

    # 3. Forbidden filenames
    for bad_fname in ("bad_textmining_full.tsv", "bad_integrated_full.tsv", "bad_predictions_v1.parquet"):
        bad_dir = tmp_path / f"dir_{bad_fname}"
        shutil.copytree(rel_dir, bad_dir)
        (bad_dir / bad_fname).write_text("x", encoding="utf-8")
        with pytest.raises(ValueError, match="forbidden backbone filename"):
            vbi.verify_backbone_import(bad_dir)

    # 4. Hostile channel in SQLite (even with re-signed manifest.json!)
    for bad_chan in ("text_mining", "electronic_iea", "sequence_prediction", "phylogenetic_iba"):
        hostile = tmp_path / f"hostile_{bad_chan}"
        shutil.copytree(rel_dir, hostile)
        conn = sqlite3.connect(hostile / "a4b_backbone.sqlite")
        conn.execute("UPDATE assertions SET evidence_channel = ? WHERE rowid = 1", (bad_chan,))
        conn.commit()
        conn.close()
        _resign_release(hostile)
        with pytest.raises(ValueError, match="refused"):
            vbi.verify_backbone_import(hostile)

    # 5. Non-open_core layer in SQLite (even with re-signed manifest.json!)
    non_oc = tmp_path / "hostile_layer"
    shutil.copytree(rel_dir, non_oc)
    conn = sqlite3.connect(non_oc / "a4b_backbone.sqlite")
    conn.execute("UPDATE assertions SET licence_layer = 'restricted' WHERE rowid = 1")
    conn.commit()
    conn.close()
    _resign_release(non_oc)
    with pytest.raises(ValueError, match="non-open_core"):
        vbi.verify_backbone_import(non_oc)

    # 6. Hostile JASPAR row in SQLite (even with re-signed manifest.json!)
    jaspar_dir = tmp_path / "hostile_jaspar"
    shutil.copytree(rel_dir, jaspar_dir)
    conn = sqlite3.connect(jaspar_dir / "a4b_backbone.sqlite")
    conn.execute("UPDATE assertions SET original_source = 'jaspar' WHERE rowid = 1")
    conn.commit()
    conn.close()
    _resign_release(jaspar_dir)
    with pytest.raises(ValueError, match="disallowed or non-open_core source"):
        vbi.verify_backbone_import(jaspar_dir)

    # 7. CLI returns 1 on failure in python -I mode
    proc = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(jaspar_dir)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 1 and "ERROR:" in proc.stderr


def test_validate_backbone_table_refuses_hostile_channels_directly() -> None:
    row = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    row.update(
        assertion_id="x1", subject_id="ENSG1", subject_type="gene",
        object_id="GO:0005737", object_type="cellular_component",
        relationship_source="located_in", original_source="goa_human",
        aggregator="direct", release="r1", upstream_release="r1",
        evidence_channel="sequence_prediction", negated=False,
        publication_ids=[], source_tier="T0", licence="CC BY 4.0", licence_layer="open_core",
    )
    tbl = pa.Table.from_pylist([row], schema=BACKBONE_SCHEMAS["backbone_assertions"])
    with pytest.raises(ValueError, match="forbidden open_core evidence_channel"):
        validate_backbone_table(tbl, "backbone_assertions", require_open_core=True)
    assert set(EVIDENCE_CHANNELS) >= FORBIDDEN_OPEN_CORE_CHANNELS


@pytest.mark.slow
def test_backbone_sources_tsv_ships_with_non_editable_install(tmp_path: Path) -> None:
    src = tmp_path / "pkg"
    shutil.copytree(REPO_ROOT / "src" / "a4b", src / "src" / "a4b", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copy(REPO_ROOT / name, src / name)
    site_dir = tmp_path / "site"
    pip = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--no-deps", "--no-build-isolation", "--no-index", "--quiet",
         "--target", str(site_dir), str(src)],
        capture_output=True, text=True, timeout=300,
    )
    assert pip.returncode == 0, pip.stderr
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONPATH"] = str(site_dir)
    res = subprocess.run(
        [sys.executable, "-c", "from a4b._common import load_backbone_sources; print(len(load_backbone_sources()))"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60,
    )
    assert res.returncode == 0, res.stderr
    assert int(res.stdout.strip()) == len(load_backbone_sources())


def test_r2_credible_sets_allowlist_blocks_bypass_patterns() -> None:
    # Blocked bypass probes from adversarial review
    for bad_row in (
        {"studyId": "QTS000099", "projectId": "Restricted_Cohort_X", "studyType": "eqtl"},
        {"studyId": "GTEx_dbGaP_protected", "projectId": "GTEx_restricted", "studyType": "eqtl"},
        {"studyId": "QTS000099", "projectId": "Unlisted_Consortium", "studyType": "eqtl"},
        {"studyId": "GCST90001234", "projectId": "FinnGen", "studyType": "gwas"},
        {"studyId": "GTEx_v10_Brain", "projectId": "GTEx-v10_restricted", "studyType": "eqtl"},
        {"studyId": "CUSTOM_STUDY_1", "projectId": "GWAS_Catalog", "studyType": "gwas"},
    ):
        allowed, _, _ = classify_credible_set_study(bad_row)
        assert allowed is False, bad_row

    # Legitimate allow-listed patterns still pass
    for good_row, expected_src in (
        ({"studyId": "GTEx_v10_Brain_Cortex", "projectId": "GTEx-v10"}, "ot_credible_sets_eqtl"),
        ({"studyId": "QTS000015", "projectId": "eQTL_Catalogue"}, "ot_credible_sets_eqtl"),
        ({"studyId": "BLUEPRINT_neutrophil", "projectId": "BLUEPRINT"}, "ot_credible_sets_eqtl"),
        ({"studyId": "GCST90001234", "projectId": "GWAS_Catalog"}, "ot_credible_sets_gwas"),
    ):
        allowed, _, meta = classify_credible_set_study(good_row)
        assert allowed is True and meta["original_source"] == expected_src

    # Mismatched top-level vs nested study metadata rejected
    allowed_mismatch, reason_mismatch, _ = classify_credible_set_study({
        "studyId": "GTEx_v10_Brain_Cortex",
        "projectId": "GTEx-v10",
        "study": {"id": "FINNGEN_R11_BAD", "projectId": "FinnGen"},
    })
    assert allowed_mismatch is False and "inconsistent" in reason_mismatch


def test_r2_verifier_refuses_fifo_parquet_poison_metadata_tamper_and_malformed_ot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)

    # 1. FIFO in place of a release file fails immediately instead of hanging
    fifo_dir = tmp_path / "fifo_rel"
    shutil.copytree(rel_dir, fifo_dir)
    (fifo_dir / "exclusions.csv").unlink()
    os.mkfifo(fifo_dir / "exclusions.csv")
    proc_fifo = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(fifo_dir)],
        capture_output=True, text=True, timeout=5,
    )
    assert proc_fifo.returncode == 1 and "not a regular file" in proc_fifo.stderr

    # 2. Parquet-only poisoning (clean SQLite + re-signed manifest.json) is refused
    pq_poison = tmp_path / "pq_poison"
    shutil.copytree(rel_dir, pq_poison)
    tbl = pq.read_table(pq_poison / "assertions.parquet")
    rows = tbl.to_pylist()
    rows[0]["original_source"] = "harmonizome"
    rows[0]["evidence_channel"] = "electronic_iea"
    rows[0]["licence_layer"] = "restricted"
    pq.write_table(pa.Table.from_pylist(rows, schema=tbl.schema), pq_poison / "assertions.parquet")
    _resign_release(pq_poison)
    proc_pq = subprocess.run(
        [sys.executable, "-I", str(VERIFIER_SCRIPT), str(pq_poison)],
        capture_output=True, text=True, timeout=30,
    )
    assert proc_pq.returncode == 1 and "refused" in proc_pq.stderr

    # When pyarrow is missing, verifier always fails closed (no skip bypass)
    import builtins
    real_import = builtins.__import__

    def block_pyarrow(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pyarrow" or name.startswith("pyarrow."):
            raise ImportError("no pyarrow")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_pyarrow)
    with pytest.raises(ValueError, match="pyarrow is required"):
        vbi.verify_backbone_import(rel_dir)
    monkeypatch.setattr(builtins, "__import__", real_import)

    # 3. manifest["channels"] tamper refused
    ch_tamper = tmp_path / "ch_tamper"
    shutil.copytree(rel_dir, ch_tamper)
    m = json.loads((ch_tamper / "manifest.json").read_text(encoding="utf-8"))
    m["channels"] = []
    (ch_tamper / "manifest.json").write_text(json.dumps(m, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="channels"):
        vbi.verify_backbone_import(ch_tamper)

    # 4. build_summary.json["sources"] tamper refused
    bs_tamper = tmp_path / "bs_tamper"
    shutil.copytree(rel_dir, bs_tamper)
    bs = json.loads((bs_tamper / "build_summary.json").read_text(encoding="utf-8"))
    bs["sources"] = ["harmonizome"]
    (bs_tamper / "build_summary.json").write_text(json.dumps(bs, indent=2) + "\n", encoding="utf-8")
    _resign_release(bs_tamper)
    with pytest.raises(ValueError, match="sources"):
        vbi.verify_backbone_import(bs_tamper)

    # 5. SQLite backbone_meta & exclusions table mismatch refused
    meta_tamper = tmp_path / "meta_tamper"
    shutil.copytree(rel_dir, meta_tamper)
    conn = sqlite3.connect(meta_tamper / "a4b_backbone.sqlite")
    conn.execute("UPDATE backbone_meta SET value = 'harmonizome' WHERE key = 'sources'")
    conn.commit()
    conn.close()
    _resign_release(meta_tamper)
    with pytest.raises(ValueError, match="backbone_meta.sources"):
        vbi.verify_backbone_import(meta_tamper)

    excl_tamper = tmp_path / "excl_tamper"
    shutil.copytree(rel_dir, excl_tamper)
    conn = sqlite3.connect(excl_tamper / "a4b_backbone.sqlite")
    conn.execute("DELETE FROM exclusions")
    conn.commit()
    conn.close()
    _resign_release(excl_tamper)
    with pytest.raises(ValueError, match="exclusions table"):
        vbi.verify_backbone_import(excl_tamper)

    # 6. Substring-only LICENSE-DATA.md check fails when `ot_credible_sets_eqtl` is stripped
    lic_sub = tmp_path / "lic_sub"
    shutil.copytree(rel_dir, lic_sub)
    real_lic = (lic_sub / "LICENSE-DATA.md").read_text(encoding="utf-8")
    (lic_sub / "LICENSE-DATA.md").write_text(
        real_lic.replace("ot_credible_sets_eqtl", "gtex_v10_eqtl"),
        encoding="utf-8",
    )
    _resign_release(lic_sub)
    with pytest.raises(ValueError, match="does not mention active source 'ot_credible_sets_eqtl'"):
        vbi.verify_backbone_import(lic_sub)

    # 7. Malformed open_targets source_detail (NULL or list JSON) yields clean ERROR exit 1 (no TypeError/AttributeError)
    for bad_detail in (None, '["eva"]'):
        ot_bad = tmp_path / f"ot_bad_{'null' if bad_detail is None else 'list'}"
        shutil.copytree(rel_dir, ot_bad)
        conn = sqlite3.connect(ot_bad / "a4b_backbone.sqlite")
        conn.execute(
            "UPDATE assertions SET source_detail = ? WHERE original_source = 'open_targets' AND rowid = ("
            "SELECT MIN(rowid) FROM assertions WHERE original_source = 'open_targets')",
            (bad_detail,),
        )
        conn.commit()
        conn.close()
        _resign_release(ot_bad)
        proc_ot = subprocess.run(
            [sys.executable, "-I", str(VERIFIER_SCRIPT), str(ot_bad)],
            capture_output=True, text=True, timeout=30,
        )
        assert proc_ot.returncode == 1
        assert "ERROR:" in proc_ot.stderr
        assert "Traceback" not in proc_ot.stderr


def test_r2_low_fixes_read_default_dedup_priority_and_ot_combines(tmp_path: Path) -> None:
    # 1. read_backbone_table with default sources_table=None still blocks harmonizome
    row = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    row.update(
        assertion_id="harm-1", subject_id="ENSG1", subject_type="gene",
        object_id="GO:0005737", object_type="cellular_component",
        relationship_source="located_in", original_source="harmonizome",
        aggregator="direct", release="r1", upstream_release="r1",
        evidence_channel="curated_knowledge", negated=False,
        publication_ids=[], source_tier="T0", licence="CC BY 4.0", licence_layer="open_core",
    )
    pq_path = tmp_path / "harm.parquet"
    pq.write_table(pa.Table.from_pylist([row], schema=BACKBONE_SCHEMAS["backbone_assertions"]), pq_path)
    with pytest.raises(ValueError, match="refused"):
        read_backbone_table(pq_path, "backbone_assertions")

    # 2. deduplicate_assertions prefers curated_experimental over curated_knowledge regardless of order
    base = {**row, "original_source": "goa_human"}
    tas_first = {**base, "assertion_id": "a-tas", "evidence_channel": "curated_knowledge",
                 "evidence_type": "TAS", "publication_ids": ["PMID:1"],
                 "source_detail": json.dumps({"evidence_code": "TAS"})}
    ida_second = {**base, "assertion_id": "a-ida", "evidence_channel": "curated_experimental",
                  "evidence_type": "IDA", "publication_ids": ["PMID:2"],
                  "source_detail": json.dumps({"evidence_code": "IDA"})}
    kept, _ = deduplicate_assertions([tas_first, ida_second])
    assert len(kept) == 1
    assert kept[0]["evidence_channel"] == "curated_experimental"
    assert kept[0]["evidence_type"] == "IDA"
    assert kept[0]["publication_ids"] == ["PMID:1", "PMID:2"]

    # 3. _ingest_ot_tables_dir rejects empty or self-referential combines_datasources
    for bad_combines in ([], ["open_targets"]):
        bad_ot_dir = tmp_path / f"bad_ot_{len(bad_combines)}"
        build_open_targets_tables(OT_FIXTURE, bad_ot_dir)
        at = pq.read_table(bad_ot_dir / "assertions.parquet")
        arows = at.to_pylist()
        idx = next(i for i, r in enumerate(arows) if r["original_source"] == "open_targets" and r["licence_layer"] == "open_core")
        arows[idx]["source_detail"] = json.dumps({"combines_datasources": bad_combines})
        pq.write_table(pa.Table.from_pylist(arows, schema=at.schema), bad_ot_dir / "assertions.parquet")
        with pytest.raises(ValueError, match="combines_datasources"):
            build_backbone_release(tmp_path / f"rel_bad_{len(bad_combines)}", ot_tables_dirs=[bad_ot_dir])


def test_r3_b1_b2_licence_attribution_and_input_sha256(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)

    # Verify GOA input_sha256 and input_bytes flow into source_attributions and build_summary.json
    gaf_bytes = (tmp_path / "goa_human.gaf.gz").read_bytes()
    exp_sha = hashlib.sha256(gaf_bytes).hexdigest()
    bs = json.loads((rel_dir / "build_summary.json").read_text(encoding="utf-8"))
    assert bs["inputs"]["goa_human"] == {"input_sha256": exp_sha, "input_bytes": len(gaf_bytes)}
    conn = sqlite3.connect(rel_dir / "a4b_backbone.sqlite")
    row = conn.execute(
        "SELECT input_sha256, input_bytes FROM source_attributions WHERE source_id = 'goa_human'"
    ).fetchone()
    conn.close()
    assert row == (exp_sha, len(gaf_bytes))

    # LICENSE-DATA.md mentions phylogenetic_iba + open_core clearly
    lic_txt = (rel_dir / "LICENSE-DATA.md").read_text(encoding="utf-8")
    assert "phylogenetic_iba" in lic_txt and "open_core" in lic_txt

    # Blank licence_as_read or attribution_text in custom backbone_sources.tsv refused
    bad_tsv = tmp_path / "bad_sources.tsv"
    lines = (REPO_ROOT / "src" / "a4b" / "backbone_sources.tsv").read_text(encoding="utf-8").splitlines()
    cols = lines[1].split("\t")
    cols[2] = ""  # blank licence_as_read
    bad_tsv.write_text("\n".join([lines[0], "\t".join(cols)]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="blank licence_as_read"):
        load_backbone_sources(bad_tsv)

    # build_backbone_release refuses mismatched/blank row licence in extra_assertions_files
    for bad_lic in ("CC BY-NC-SA 4.0", ""):
        bad_row = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
        bad_row.update(
            assertion_id=f"bad-lic-{bad_lic}",
            subject_id="ENSG00000103197",
            subject_type="gene",
            object_id="GO:0005737",
            object_type="cellular_component",
            relationship_source="located_in",
            original_source="goa_human",
            aggregator="direct",
            release="2026-05-21",
            upstream_release="goa_human@2026-05-21",
            evidence_channel="curated_experimental",
            evidence_type="IDA",
            source_detail=json.dumps({"evidence_code": "IDA"}),
            negated=False,
            publication_ids=[],
            source_tier="T0",
            licence=bad_lic,
            licence_layer="open_core",
        )
        bad_pq = tmp_path / f"bad_lic_{len(bad_lic)}.parquet"
        pq.write_table(pa.Table.from_pylist([bad_row], schema=BACKBONE_SCHEMAS["backbone_assertions"]), bad_pq)
        with pytest.raises(ValueError, match="licence"):
            build_backbone_release(tmp_path / f"rel_bad_lic_{len(bad_lic)}", extra_assertions_files=[bad_pq])

    # Verifier refuses tampered SQLite+Parquet licence even with re-signed manifest
    tamper_lic = tmp_path / "tamper_lic"
    shutil.copytree(rel_dir, tamper_lic)
    for bad_lic in ("CC BY-NC-SA 4.0", ""):
        t_dir = tmp_path / f"tamper_lic_{len(bad_lic)}"
        shutil.copytree(rel_dir, t_dir)
        conn = sqlite3.connect(t_dir / "a4b_backbone.sqlite")
        conn.execute("UPDATE assertions SET licence = ? WHERE rowid = 1", (bad_lic,))
        conn.commit()
        conn.close()
        tbl = pq.read_table(t_dir / "assertions.parquet")
        prows = tbl.to_pylist()
        prows[0]["licence"] = bad_lic
        pq.write_table(pa.Table.from_pylist(prows, schema=tbl.schema), t_dir / "assertions.parquet")
        _resign_release(t_dir)
        with pytest.raises(ValueError, match="licence"):
            vbi.verify_backbone_import(t_dir)

    # Verifier refuses tampered source_attributions and stripped LICENSE-DATA.md attribution text
    attr_tamper = tmp_path / "attr_tamper"
    shutil.copytree(rel_dir, attr_tamper)
    conn = sqlite3.connect(attr_tamper / "a4b_backbone.sqlite")
    conn.execute("UPDATE source_attributions SET licence_as_read = 'CC BY-NC 4.0' WHERE source_id = 'goa_human'")
    conn.commit()
    conn.close()
    _resign_release(attr_tamper)
    with pytest.raises(ValueError, match="source_attributions"):
        vbi.verify_backbone_import(attr_tamper)

    no_attr_md = tmp_path / "no_attr_md"
    shutil.copytree(rel_dir, no_attr_md)
    sources = load_backbone_sources()
    orig_md = (no_attr_md / "LICENSE-DATA.md").read_text(encoding="utf-8")
    (no_attr_md / "LICENSE-DATA.md").write_text(
        orig_md.replace(sources["goa_human"]["attribution_text"], "short note"),
        encoding="utf-8",
    )
    _resign_release(no_attr_md)
    with pytest.raises(ValueError, match="attribution_text"):
        vbi.verify_backbone_import(no_attr_md)


def test_r3_b3_goa_evidence_channel_parity_and_gaf_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)
    db_path = tmp_path / "registry_v1.sqlite"

    # Reject headerless, GAF 2.1, missing date-generated, and bare NOT
    bad_gafs = {
        "no_ver.gaf": _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "IDA", "C") + "\n",
        "v21.gaf": "!gaf-version: 2.1\n!date-generated: 2026-05-21\n"
                   + _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "IDA", "C") + "\n",
        "no_date.gaf": "!gaf-version: 2.2\n"
                       + _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "IDA", "C") + "\n",
        "bare_not.gaf": "!gaf-version: 2.2\n!date-generated: 2026-05-21\n"
                        + _gaf_line("P49815", "TSC2", "NOT", "GO:0005737", "IDA", "C") + "\n",
    }
    for idx, (fname, content) in enumerate(bad_gafs.items()):
        p = tmp_path / fname
        p.write_text(content, encoding="utf-8")
        with pytest.raises(ValueError):
            build_goa_tables(p, tmp_path / f"bad_gaf_out_{idx}", registry_db=db_path)

    # Extra assertions with IEA / IBA / mismatched GOA code-channel must fail in build_backbone_release
    bad_cases = [
        ("goa_human", "curated_experimental", "IEA", {"evidence_code": "IEA"}),
        ("goa_human", "curated_experimental", "IBA", {"evidence_code": "IBA"}),
        ("goa_human", "curated_experimental", "TAS", {"evidence_code": "TAS"}),
        ("goa_human", "curated_experimental", "IDA", {"evidence_code": "EXP"}),
        ("jensen_compartments", "curated_knowledge", "IEA", {"evidence_code": "IEA"}),
    ]
    for idx, (src, ch, ev, det) in enumerate(bad_cases):
        row = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
        row.update(
            assertion_id=f"bad-ev-{idx}",
            subject_id="ENSG00000103197",
            subject_type="gene",
            object_id="GO:0005737",
            object_type="cellular_component",
            relationship_source="located_in",
            original_source=src,
            aggregator="direct",
            release="2026-05-21",
            upstream_release=f"{src}@2026-05-21",
            evidence_channel=ch,
            evidence_type=ev,
            source_detail=json.dumps(det),
            negated=False,
            publication_ids=[],
            source_tier="T0",
            licence="CC BY 4.0",
            licence_layer="open_core",
        )
        pq_path = tmp_path / f"bad_ev_{idx}.parquet"
        pq.write_table(pa.Table.from_pylist([row], schema=BACKBONE_SCHEMAS["backbone_assertions"]), pq_path)
        with pytest.raises(ValueError):
            build_backbone_release(tmp_path / f"rel_bad_ev_{idx}", extra_assertions_files=[pq_path])

    # Verifier also refuses GOA channel mismatch in SQLite+Parquet even when re-signed
    goa_mismatch = tmp_path / "goa_mismatch"
    shutil.copytree(rel_dir, goa_mismatch)
    tbl = pq.read_table(goa_mismatch / "assertions.parquet")
    prows = tbl.to_pylist()
    target_idx = next(i for i, r in enumerate(prows) if r["original_source"] == "goa_human" and r["evidence_type"] == "TAS")
    target_aid = prows[target_idx]["assertion_id"]
    prows[target_idx]["evidence_channel"] = "curated_experimental"
    pq.write_table(pa.Table.from_pylist(prows, schema=tbl.schema), goa_mismatch / "assertions.parquet")
    conn = sqlite3.connect(goa_mismatch / "a4b_backbone.sqlite")
    conn.execute("UPDATE assertions SET evidence_channel = 'curated_experimental' WHERE assertion_id = ?", (target_aid,))
    conn.commit()
    conn.close()
    _resign_release(goa_mismatch)
    with pytest.raises(ValueError, match="requires channel"):
        vbi.verify_backbone_import(goa_mismatch)


def test_r3_b4_b5_b6_credible_sets_traits_exclusions_and_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Variant-only and unfiltered credible-set datasources rejected in OT assertions / combines_datasources
    ot_dir = tmp_path / "ot_bad_cs"
    build_open_targets_tables(OT_FIXTURE, ot_dir)
    at = pq.read_table(ot_dir / "assertions.parquet")
    rows = at.to_pylist()
    idx = next(i for i, r in enumerate(rows) if r["original_source"] == "open_targets" and r["licence_layer"] == "open_core")
    rows[idx]["source_detail"] = json.dumps({"combines_datasources": ["eva", "gwas_credible_sets"]})
    pq.write_table(pa.Table.from_pylist(rows, schema=at.schema), ot_dir / "assertions.parquet")
    with pytest.raises(ValueError, match="unreviewed|refused|variant-only"):
        build_backbone_release(tmp_path / "rel_bad_comb", ot_tables_dirs=[ot_dir])

    # 2. Fetch 9 FinnGen + 1 GTEx + 2 GWAS Catalog (one without diseaseIds, one with) across two slices
    def make_fake_post(slice_name: str, extra_dup: bool = False):
        def fake_post(self, query: str, variables: dict) -> dict:
            if "meta {" in query:
                return {"data": {"meta": {"apiVersion": {"x": 26, "y": 9, "z": 0},
                                          "dataVersion": {"year": 26, "month": 9, "iteration": None}}}}
            if "associatedTargets(" in query:
                return {"data": {"disease": {
                    "id": slice_name, "name": f"trait {slice_name}",
                    "associatedTargets": {"count": 1, "rows": [{
                        "target": {"id": "ENSG00000103197", "approvedSymbol": "TSC2"},
                        "score": 0.9,
                        "datatypeScores": [{"id": "genetic_association", "score": 0.9}],
                        "datasourceScores": [{"id": "eva", "score": 0.9}],
                    }]},
                }}}
            if "drugAndClinicalCandidates" in query:
                return {"data": {"disease": {"id": slice_name, "drugAndClinicalCandidates": {"count": 0, "rows": []}}}}
            if "evidences(" in query:
                return {"data": {"disease": {"evidences": {"count": 0, "rows": []}}}}
            if "baselineExpression(" in query:
                return {"data": {"target": {"id": variables["gene"], "approvedSymbol": "TSC2",
                                            "baselineExpression": {"count": 0, "rows": []}}}}
            if "credibleSets(" in query:
                finngen_rows = [
                    {
                        "studyLocusId": f"cs_fg_{i}",
                        "studyId": f"FINNGEN_R11_{i}",
                        "studyType": "gwas",
                        "variant": {"id": f"16_204800{i}_C_T", "rsIds": [f"rs90{i}"]},
                        "beta": 0.2, "pValueMantissa": 1.0, "pValueExponent": -8,
                        "study": {"id": f"FINNGEN_R11_{i}", "projectId": "FinnGen", "studyType": "gwas"},
                    }
                    for i in range(9)
                ]
                gwas_no_dis = {
                    "studyLocusId": "cs_gwas_height",
                    "studyId": "GCST90000001",
                    "studyType": "gwas",
                    "variant": {"id": "16_2049001_G_A", "rsIds": ["rs111"]},
                    "beta": 0.15, "pValueMantissa": 2.0, "pValueExponent": -10,
                    "study": {"id": "GCST90000001", "projectId": "GWAS_Catalog", "studyType": "gwas",
                              "condition": "body height"},
                }
                gwas_with_dis = {
                    "studyLocusId": "cs_gwas_efo",
                    "studyId": "GCST90000002",
                    "studyType": "gwas",
                    "variant": {"id": "16_2049002_G_A", "rsIds": ["rs222"]},
                    "beta": 0.12, "pValueMantissa": 4.0, "pValueExponent": -9,
                    "study": {"id": "GCST90000002", "projectId": "GWAS_Catalog", "studyType": "gwas",
                              "condition": "asthma", "diseaseIds": ["EFO_0000270"]},
                }
                rows_all = finngen_rows + [gwas_no_dis, gwas_with_dis]
                if extra_dup:
                    rows_all.append(dict(gwas_no_dis))
                return {"data": {"target": {"id": "ENSG00000103197", "approvedSymbol": "TSC2",
                                            "credibleSets": {"count": len(rows_all), "rows": rows_all}}}}
            raise AssertionError(query)
        return fake_post

    monkeypatch.setattr(fots.Client, "post", make_fake_post("MONDO_0000001", extra_dup=True))
    raw_1 = fots.fetch("MONDO_0000001", tmp_path / "raw_1", top_n=1, evidence_per_source=5,
                       max_rows=50, pause_s=0.0, include_credible_sets=True)
    monkeypatch.setattr(fots.Client, "post", make_fake_post("MONDO_0000002", extra_dup=False))
    raw_2 = fots.fetch("MONDO_0000002", tmp_path / "raw_2", top_n=1, evidence_per_source=5,
                       max_rows=50, pause_s=0.0, include_credible_sets=True)

    rel = tmp_path / "rel_multi_cs"
    summary = build_backbone_release(rel, ot_raw_dirs=[raw_1, raw_2], release="cs-multi-v1")
    vrows = pq.read_table(rel / "variant_assertions.parquet").to_pylist()
    assert len(vrows) == 2

    no_dis_row = next(r for r in vrows if r["study_id"] == "GCST90000001")
    assert no_dis_row["object_id"] == "GCST90000001"
    assert no_dis_row["object_type"] == "study"
    assert no_dis_row["object_name"] == "body height"
    assert no_dis_row["original_source"] == "ot_credible_sets_gwas"

    with_dis_row = next(r for r in vrows if r["study_id"] == "GCST90000002")
    assert with_dis_row["object_id"] == "EFO:0000270"
    assert with_dis_row["object_type"] == "disease"

    excl_rows = list(csv.DictReader((rel / "exclusions.csv").open(encoding="utf-8")))
    fg_total = sum(int(r["count"]) for r in excl_rows if "finngen" in r["reason"])
    dup_total = sum(int(r["count"]) for r in excl_rows if "duplicate credible set" in r["reason"])
    assert fg_total == 18
    assert dup_total == 3  # 1 intra-slice + 2 cross-slice duplicates
    assert summary["rows"]["variant_assertions"] == 2
    assert vbi.verify_backbone_import(rel)["counts"]["variant_assertions"] == 2


def test_r3_f2_f4_f5_f9_f12a_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)

    # F2: missing GOA exclusions.csv, phylogenetic_iba.parquet, or build_summary.json refused
    db_path = tmp_path / "registry_v1.sqlite"
    gaf_path = tmp_path / "goa_human.gaf.gz"
    for missing_name in ("exclusions.csv", "phylogenetic_iba.parquet", "build_summary.json"):
        g_dir = tmp_path / f"goa_missing_{missing_name}"
        build_goa_tables(gaf_path, g_dir, registry_db=db_path)
        (g_dir / missing_name).unlink()
        with pytest.raises(ValueError, match="missing required GOA artifact"):
            build_backbone_release(tmp_path / f"rel_missing_{missing_name}", goa_dir=g_dir)

    # F4a: extra SQLite table & view refused
    extra_tbl_dir = tmp_path / "extra_tbl"
    shutil.copytree(rel_dir, extra_tbl_dir)
    conn = sqlite3.connect(extra_tbl_dir / "a4b_backbone.sqlite")
    conn.execute("CREATE TABLE decoy (x TEXT)")
    conn.commit()
    conn.close()
    _resign_release(extra_tbl_dir)
    with pytest.raises(ValueError, match="unexpected SQLite tables"):
        vbi.verify_backbone_import(extra_tbl_dir)

    view_dir = tmp_path / "extra_view"
    shutil.copytree(rel_dir, view_dir)
    conn = sqlite3.connect(view_dir / "a4b_backbone.sqlite")
    conn.execute("CREATE VIEW v_bad AS SELECT 1")
    conn.commit()
    conn.close()
    _resign_release(view_dir)
    with pytest.raises(ValueError, match="views/triggers"):
        vbi.verify_backbone_import(view_dir)

    # F4b: hard-linked release file refused
    hl_dir = tmp_path / "hardlink_rel"
    shutil.copytree(rel_dir, hl_dir)
    os.link(hl_dir / "exclusions.csv", tmp_path / "external_link.csv")
    with pytest.raises(ValueError, match="hard links refused"):
        vbi.verify_backbone_import(hl_dir)

    # F9: malformed build_summary.json ("rows": []) and invalid UTF-8 fail cleanly with exit 1
    bad_rows_dir = tmp_path / "bad_rows_summary"
    shutil.copytree(rel_dir, bad_rows_dir)
    bs = json.loads((bad_rows_dir / "build_summary.json").read_text(encoding="utf-8"))
    bs["rows"] = []
    (bad_rows_dir / "build_summary.json").write_text(json.dumps(bs), encoding="utf-8")
    _resign_release(bad_rows_dir)
    proc_bs = subprocess.run([sys.executable, "-I", str(VERIFIER_SCRIPT), str(bad_rows_dir)],
                             capture_output=True, text=True, timeout=30)
    assert proc_bs.returncode == 1 and "ERROR:" in proc_bs.stderr and "Traceback" not in proc_bs.stderr

    bad_utf8_dir = tmp_path / "bad_utf8"
    shutil.copytree(rel_dir, bad_utf8_dir)
    (bad_utf8_dir / "exclusions.csv").write_bytes(b"\xff\xfe\x00\x00")
    _resign_release(bad_utf8_dir)
    proc_u8 = subprocess.run([sys.executable, "-I", str(VERIFIER_SCRIPT), str(bad_utf8_dir)],
                             capture_output=True, text=True, timeout=30)
    assert proc_u8.returncode == 1 and "ERROR:" in proc_u8.stderr and "Traceback" not in proc_u8.stderr

    # F12a: `?` in directory path verifies poisoned `q?` DB instead of escaping to sibling `q`
    clean_q = tmp_path / "q"
    shutil.copytree(rel_dir, clean_q)
    poison_q = tmp_path / "q?"
    shutil.copytree(rel_dir, poison_q)
    conn = sqlite3.connect(poison_q / "a4b_backbone.sqlite")
    conn.execute("UPDATE assertions SET original_source = 'harmonizome' WHERE rowid = 1")
    conn.commit()
    conn.close()
    _resign_release(poison_q)
    with pytest.raises(ValueError, match="disallowed or non-open_core source"):
        vbi.verify_backbone_import(poison_q)

    # F5: deduplicate_assertions records publications_by_code cleanly
    base = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base.update(
        subject_id="ENSG1", subject_type="gene", object_id="GO:0005737", object_type="cellular_component",
        relationship_source="located_in", original_source="goa_human", aggregator="direct",
        release="r1", upstream_release="r1", negated=False, source_tier="T0",
        licence="CC BY 4.0", licence_layer="open_core",
    )
    r_ida = {**base, "assertion_id": "a1", "evidence_channel": "curated_experimental",
             "evidence_type": "IDA", "publication_ids": ["PMID:10"],
             "source_detail": json.dumps({"evidence_code": "IDA"})}
    r_exp = {**base, "assertion_id": "a2", "evidence_channel": "curated_experimental",
             "evidence_type": "EXP", "publication_ids": ["PMID:20"],
             "source_detail": json.dumps({"evidence_code": "EXP"})}
    kept, _ = deduplicate_assertions([r_ida, r_exp])
    det = json.loads(kept[0]["source_detail"])
    assert det["publications_by_code"] == {"EXP": ["PMID:20"], "IDA": ["PMID:10"]}


def test_r3_edge_gates_and_regressions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _make_synthetic_registry_sqlite(tmp_path / "registry_v1.sqlite", with_go_terms=True)
    sources = load_backbone_sources()

    # 1. GOA case-insensitive not| qualifier, non-UniProtKB DB exclusion, and wrong column count refusal
    gaf_cases = tmp_path / "edge_cases.gaf"
    gaf_cases.write_text(
        "\n".join([
            "!gaf-version: 2.2",
            "!date-generated: 2026-05-21",
            _gaf_line("P49815", "TSC2", "not|located_in", "GO:0005737", "IDA", "C", refs="PMID:501"),
            _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "IDA", "C", db="HGNC", refs="PMID:502"),
        ]) + "\n",
        encoding="utf-8",
    )
    goa_edge_out = tmp_path / "goa_edge_out"
    build_goa_tables(gaf_cases, goa_edge_out, registry_db=db_path)
    edge_rows = read_backbone_table(goa_edge_out / "assertions.parquet", "backbone_assertions").to_pylist()
    assert len(edge_rows) == 1 and edge_rows[0]["negated"] is True
    edge_excl = {r["reason"]: int(r["count"]) for r in csv.DictReader((goa_edge_out / "exclusions.csv").open())}
    assert any(("UniProt" in k or "database" in k) and v == 1 for k, v in edge_excl.items())

    bad_cols_gaf = tmp_path / "bad_cols.gaf"
    bad_cols_gaf.write_text(
        "!gaf-version: 2.2\n!date-generated: 2026-05-21\n"
        + _gaf_line("P49815", "TSC2", "located_in", "GO:0005737", "IDA", "C")
        + "\textra_col\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="17"):
        build_goa_tables(bad_cols_gaf, tmp_path / "bad_cols_out", registry_db=db_path)

    # 2. Deduplication preserves opposite-polarity aggregator rows (both direct-neg/agg-pos and direct-pos/agg-neg)
    base = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base.update(
        subject_id="ENSG1", subject_type="gene", object_id="GO:0005737", object_type="cellular_component",
        relationship_source="located_in", aggregator="direct", release="r1", upstream_release="r1",
        source_tier="T0", licence="CC BY 4.0", licence_layer="open_core", publication_ids=[],
    )
    direct_neg = {
        **base, "assertion_id": "d-neg", "original_source": "goa_human",
        "evidence_channel": "curated_experimental", "evidence_type": "IDA", "negated": True,
        "source_detail": json.dumps({"evidence_code": "IDA"}),
    }
    agg_pos = {
        **base, "assertion_id": "agg-pos", "original_source": "jensen_compartments",
        "evidence_channel": "curated_knowledge", "negated": False,
    }
    kept_mix, _ = deduplicate_assertions([direct_neg, agg_pos], direct_sources={"goa_human"})
    assert {r["assertion_id"] for r in kept_mix} == {"d-neg", "agg-pos"}

    direct_pos = {**direct_neg, "assertion_id": "d-pos", "negated": False}
    agg_neg = {**agg_pos, "assertion_id": "agg-neg", "negated": True}
    kept_opp, _ = deduplicate_assertions([direct_pos, agg_neg], direct_sources={"goa_human"})
    assert {r["assertion_id"] for r in kept_opp} == {"d-pos", "agg-neg"}

    # 3. validate_backbone_table & read_backbone_table direct edge gates
    bad_layer_tbl = pa.Table.from_pylist([{**direct_neg, "negated": False, "licence_layer": "restricted"}],
                                       schema=BACKBONE_SCHEMAS["backbone_assertions"])
    with pytest.raises(ValueError, match="non-open_core"):
        validate_backbone_table(bad_layer_tbl, "backbone_assertions", require_open_core=True)

    bad_ch_tbl = pa.Table.from_pylist([{**agg_pos, "evidence_channel": "text_mining"}],
                                    schema=BACKBONE_SCHEMAS["backbone_assertions"])
    with pytest.raises(ValueError, match="backbone_assertions table: forbidden open_core evidence_channel"):
        validate_backbone_table(bad_ch_tbl, "backbone_assertions", require_open_core=True)

    iba_default_tbl = pa.Table.from_pylist([{**agg_pos, "evidence_channel": "phylogenetic_iba"}],
                                         schema=BACKBONE_SCHEMAS["backbone_assertions"])
    with pytest.raises(ValueError, match="phylogenetic_iba must live"):
        validate_backbone_table(iba_default_tbl, "backbone_assertions", require_open_core=True)

    forb_pq = tmp_path / "human_textmining_test.parquet"
    pq.write_table(pa.Table.from_pylist([{**agg_pos}], schema=BACKBONE_SCHEMAS["backbone_assertions"]), forb_pq)
    with pytest.raises(ValueError, match="forbidden backbone filename"):
        read_backbone_table(forb_pq, "backbone_assertions")

    # 4. _common registry layer gates and credible-set allow-list edge cases
    with pytest.raises(ValueError, match="share_alike"):
        require_open_core_source("chembl", sources)

    header = (REPO_ROOT / "src" / "a4b" / "backbone_sources.tsv").read_text(encoding="utf-8").splitlines()[0]
    unk_layer_tsv = tmp_path / "unk_layer.tsv"
    unk_layer_tsv.write_text(
        header + "\ns1\tS1\tCC BY 4.0\tunknown_layer\tcurated_knowledge\thttps://example.org\t2026-12-09\tattr\tnote\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="unknown licence_layer"):
        load_backbone_sources(unk_layer_tsv)

    conflict_ot = tmp_path / "conflict_ot.tsv"
    conflict_ot.write_text(
        "source_id\tname_on_licence_page\tlicence_as_read\tlicence_layer\turl\tread_on\tnote\n"
        "goa_human\tGO\tCC BY 4.0\trestricted\thttps://geneontology.org/\t2026-12-09\tconflict\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="conflicting licence_layer"):
        load_backbone_sources(ot_path=conflict_ot)

    assert classify_credible_set_study({"studyId": "GCST90001234", "projectId": "OtherConsortium"})[0] is False
    assert classify_credible_set_study({"studyId": "GTEx_v10_ukb_ppp_cohort", "projectId": "GTEx-v10"})[0] is False

    # 5. download_goa_gaf streaming size cap without Content-Length & existing file refusal
    class _StreamResp:
        headers: dict[str, str] = {}
        status = 200
        code = 200
        msg = "OK"

        def __init__(self, payload: bytes):
            self._payload = payload
            self._pos = 0

        def read(self, n: int = -1) -> bytes:
            out = self._payload[self._pos:] if n < 0 else self._payload[self._pos:self._pos + n]
            self._pos += len(out)
            return out

        def info(self) -> dict[str, str]:
            return self.headers

        def geturl(self) -> str:
            return "https://current.geneontology.org/annotations/goa_human.gaf.gz"

        def close(self) -> None:
            return None

        def __enter__(self) -> "_StreamResp":
            return self

        def __exit__(self, *args: object) -> None:
            return None

    monkeypatch.setattr(bbg.urllib.request.HTTPSHandler, "https_open", lambda self, req: _StreamResp(b"abcdef"))
    with pytest.raises(ValueError, match="maximum size"):
        bbg.download_goa_gaf(
            tmp_path / "nocap_dl.gaf.gz",
            expected_sha256=hashlib.sha256(b"abcdef").hexdigest(),
            max_bytes=3,
        )
    existing = tmp_path / "already_there.gaf.gz"
    existing.write_bytes(b"ok")
    with pytest.raises(FileExistsError):
        bbg.download_goa_gaf(existing, expected_sha256=hashlib.sha256(b"ok").hexdigest())

    # 6. Release builder + verifier hardening checks
    rel_edge_root = tmp_path / "rel_edge"
    rel_edge_root.mkdir()
    rel_dir = _build_full_release_fixture(rel_edge_root, monkeypatch)

    # GOA exclusions propagate into release exclusions.csv
    rel_excl_reasons = {r["reason"] for r in csv.DictReader((rel_dir / "exclusions.csv").open())}
    assert "excluded electronic_iea (IEA)" in rel_excl_reasons

    # _write_backbone_sqlite postcheck refuses restricted row if somehow passed directly
    from a4b.backbone_release import _write_backbone_sqlite
    with pytest.raises(RuntimeError, match="non-open_core"):
        _write_backbone_sqlite(
            tmp_path / "bad_direct_sql.sqlite",
            assertions_rows=[{**direct_neg, "negated": False, "licence_layer": "restricted"}],
            levels_rows=[], variant_rows=[], iba_rows=[], exclusions=[],
            meta_rows=[], attribution_rows=[],
        )

    # Raw credible_sets SHA-256 mismatch refused during build
    raw_tamper_root = tmp_path / "raw_sha_tamper"
    shutil.copytree(tmp_path / "rel_edge" / "ot_raw", raw_tamper_root)
    raw_sub = next(raw_tamper_root.glob("**/manifest.json")).parent
    cs_json = next(raw_sub.glob("credible_sets_*.json"))
    cs_json.write_bytes(cs_json.read_bytes() + b" ")
    with pytest.raises(ValueError, match="sha256 mismatch"):
        build_backbone_release(tmp_path / "rel_raw_tamper", ot_raw_dirs=[raw_sub])

    # Verifier catches Parquet vs SQLite value mismatch when row counts & open_core gates stay valid
    parity_dir = tmp_path / "parity_tamper"
    shutil.copytree(rel_dir, parity_dir)
    ptbl = pq.read_table(parity_dir / "assertions.parquet")
    prows = ptbl.to_pylist()
    prows[0]["subject_name"] = "DECOY_GENE"
    pq.write_table(pa.Table.from_pylist(prows, schema=ptbl.schema), parity_dir / "assertions.parquet")
    _resign_release(parity_dir)
    with pytest.raises(ValueError, match="do not match SQLite"):
        vbi.verify_backbone_import(parity_dir)

    # Verifier refuses extra benign file, manifest count mismatch, missing attribution row, & OT combines tamper
    extra_file_dir = tmp_path / "extra_benign"
    shutil.copytree(rel_dir, extra_file_dir)
    (extra_file_dir / "notes.txt").write_text("stray", encoding="utf-8")
    with pytest.raises(ValueError, match="unexpected extra file"):
        vbi.verify_backbone_import(extra_file_dir)

    cnt_dir = tmp_path / "cnt_tamper"
    shutil.copytree(rel_dir, cnt_dir)
    cm = json.loads((cnt_dir / "manifest.json").read_text(encoding="utf-8"))
    cm["counts"]["assertions"] = cm["counts"]["assertions"] + 5
    (cnt_dir / "manifest.json").write_text(json.dumps(cm, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest says"):
        vbi.verify_backbone_import(cnt_dir)

    del_attr_dir = tmp_path / "del_attr"
    shutil.copytree(rel_dir, del_attr_dir)
    conn = sqlite3.connect(del_attr_dir / "a4b_backbone.sqlite")
    conn.execute("DELETE FROM source_attributions WHERE source_id = 'goa_human'")
    conn.commit()
    conn.close()
    _resign_release(del_attr_dir)
    with pytest.raises(ValueError, match="source_attributions missing active sources"):
        vbi.verify_backbone_import(del_attr_dir)

    ot_comb_dir = tmp_path / "ot_comb_tamper"
    shutil.copytree(rel_dir, ot_comb_dir)
    bad_det = json.dumps({"combines_datasources": ["eva", "harmonizome"]})
    conn = sqlite3.connect(ot_comb_dir / "a4b_backbone.sqlite")
    conn.execute(
        "UPDATE assertions SET source_detail = ? WHERE original_source = 'open_targets' AND rowid = ("
        "SELECT MIN(rowid) FROM assertions WHERE original_source = 'open_targets')",
        (bad_det,),
    )
    conn.commit()
    conn.close()
    _resign_release(ot_comb_dir)
    with pytest.raises(ValueError, match="combines disallowed sources"):
        vbi.verify_backbone_import(ot_comb_dir)


def test_r4_n1_n2_sqlite_master_exact_and_table_schemas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rel_dir = _build_full_release_fixture(tmp_path, monkeypatch)

    # N1: extra tables matching LIKE 'sqlite_%' (and view sqliteVview / extra index) refused
    for tbl_name in ("sqliteXtext_mined", "SQLITE1evil"):
        d = tmp_path / f"n1_{tbl_name}"
        shutil.copytree(rel_dir, d)
        conn = sqlite3.connect(d / "a4b_backbone.sqlite")
        conn.execute(f'CREATE TABLE "{tbl_name}" (subject_id TEXT, original_source TEXT)')
        conn.execute(f'INSERT INTO "{tbl_name}" VALUES (?, ?)', ("ENSG1", "europepmc"))
        conn.commit()
        conn.close()
        _resign_release(d)
        with pytest.raises(ValueError, match="unexpected SQLite tables"):
            vbi.verify_backbone_import(d)

    d_view = tmp_path / "n1_sqliteVview"
    shutil.copytree(rel_dir, d_view)
    conn = sqlite3.connect(d_view / "a4b_backbone.sqlite")
    conn.execute("CREATE VIEW sqliteVview AS SELECT 1")
    conn.commit()
    conn.close()
    _resign_release(d_view)
    with pytest.raises(ValueError, match="views/triggers"):
        vbi.verify_backbone_import(d_view)

    d_idx = tmp_path / "n1_extra_idx"
    shutil.copytree(rel_dir, d_idx)
    conn = sqlite3.connect(d_idx / "a4b_backbone.sqlite")
    conn.execute("CREATE INDEX idx_decoy ON assertions(release)")
    conn.commit()
    conn.close()
    _resign_release(d_idx)
    with pytest.raises(ValueError, match="unexpected sqlite_master"):
        vbi.verify_backbone_import(d_idx)

    # N2: extra column in assertions (SQLite+Parquet), extra column in exclusions/source_attributions/levels/variant_assertions,
    # extra backbone_meta key, and custom Parquet schema metadata refused
    d_col = tmp_path / "n2_extra_col"
    shutil.copytree(rel_dir, d_col)
    ptbl = pq.read_table(d_col / "assertions.parquet")
    ptbl2 = ptbl.append_column("abstract_text", pa.array(["invented"] * ptbl.num_rows, pa.string()))
    pq.write_table(ptbl2, d_col / "assertions.parquet", compression="zstd")
    conn = sqlite3.connect(d_col / "a4b_backbone.sqlite")
    conn.execute("ALTER TABLE assertions ADD COLUMN abstract_text TEXT")
    conn.execute("UPDATE assertions SET abstract_text = 'invented'")
    conn.commit()
    conn.close()
    _resign_release(d_col)
    with pytest.raises(ValueError, match="schema"):
        vbi.verify_backbone_import(d_col)

    for label, sqls in (
        ("meta_key", ["INSERT INTO backbone_meta VALUES ('notes', 'invented')"]),
        ("excl_col", ["ALTER TABLE exclusions ADD COLUMN payload TEXT", "UPDATE exclusions SET payload = 'x'"]),
        ("attr_col", ["ALTER TABLE source_attributions ADD COLUMN payload TEXT", "UPDATE source_attributions SET payload = 'x'"]),
        ("levels_col", ["ALTER TABLE levels ADD COLUMN payload TEXT"]),
        ("var_col", ["ALTER TABLE variant_assertions ADD COLUMN payload TEXT"]),
    ):
        d = tmp_path / f"n2_{label}"
        shutil.copytree(rel_dir, d)
        conn = sqlite3.connect(d / "a4b_backbone.sqlite")
        for s in sqls:
            conn.execute(s)
        conn.commit()
        conn.close()
        _resign_release(d)
        with pytest.raises(ValueError):
            vbi.verify_backbone_import(d)

    d_pq_meta = tmp_path / "n2_pq_meta"
    shutil.copytree(rel_dir, d_pq_meta)
    pt = pq.read_table(d_pq_meta / "assertions.parquet")
    pq.write_table(pt.replace_schema_metadata({b"payload": b"invented"}), d_pq_meta / "assertions.parquet", compression="zstd")
    _resign_release(d_pq_meta)
    with pytest.raises(ValueError, match="metadata keys"):
        vbi.verify_backbone_import(d_pq_meta)


def test_r4_n3_n4_n5_n6_n8_pins_channels_hashes_and_gaps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _make_synthetic_registry_sqlite(tmp_path / "registry_v1.sqlite", with_go_terms=True)
    gaf_path = _write_sample_gaf(tmp_path / "goa_local.gaf.gz", compress=True)
    gaf_sha = hashlib.sha256(gaf_path.read_bytes()).hexdigest()
    wrong_sha = ("f" if gaf_sha[0] != "f" else "0") + gaf_sha[1:]

    # N3 + r2_goa_pin_mismatch_ignored + r2_cli_pin_not_passed_to_build + r2_cli_pins_file_ignored
    assert bbg.main([
        "--gaf", str(gaf_path), "--out-dir", str(tmp_path / "bad_flag_pin"),
        "--registry-db", str(db_path), "--expected-sha256", wrong_sha,
    ]) == 1
    assert not (tmp_path / "bad_flag_pin" / "assertions.parquet").exists()

    assert bbg.main([
        "--gaf", str(gaf_path), "--out-dir", str(tmp_path / "bad_dl_existing"),
        "--registry-db", str(db_path), "--download", "--expected-sha256", wrong_sha,
    ]) == 1

    good_pins = tmp_path / "good_pins.yaml"
    good_pins.write_text(
        f"sources:\n  goa_human:\n    url: https://current.geneontology.org/annotations/goa_human.gaf.gz\n    sha256: {gaf_sha}\n",
        encoding="utf-8",
    )
    assert bbg.main([
        "--gaf", str(gaf_path), "--out-dir", str(tmp_path / "ok_pins_out"),
        "--registry-db", str(db_path), "--pins-file", str(good_pins),
    ]) == 0

    bad_pins = tmp_path / "bad_pins.yaml"
    bad_pins.write_text(
        f"sources:\n  goa_human:\n    url: https://current.geneontology.org/annotations/goa_human.gaf.gz\n    sha256: {wrong_sha}\n",
        encoding="utf-8",
    )
    assert bbg.main([
        "--gaf", str(gaf_path), "--out-dir", str(tmp_path / "bad_pins_out"),
        "--registry-db", str(db_path), "--pins-file", str(bad_pins),
    ]) == 1

    # r2_download_content_length_cap_off + r2_download_deadline_off
    class _HeadersOnlyUnread:
        status = 200
        code = 200
        msg = "OK"

        def __init__(self, headers: dict[str, str], chunks: list[bytes] | None = None, delay: float = 0.0):
            import email.message
            m = email.message.Message()
            for k, v in headers.items():
                m[k] = v
            self.headers = m
            self._chunks = list(chunks or [])
            self._delay = delay

        def info(self):
            return self.headers

        def geturl(self):
            return "https://current.geneontology.org/annotations/goa_human.gaf.gz"

        def read(self, n: int = -1) -> bytes:
            if not self._chunks:
                raise AssertionError("body read should not happen when Content-Length exceeds max_bytes")
            return self._chunks.pop(0) if len(self._chunks) > 0 else b""

        def close(self) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args: object):
            return None

    monkeypatch.setattr(
        bbg.urllib.request.HTTPSHandler, "https_open",
        lambda self, req: _HeadersOnlyUnread({"Content-Length": "999999"}),
    )
    with pytest.raises(ValueError, match="Content-Length"):
        bbg.download_goa_gaf(tmp_path / "cl_cap.gaf.gz", expected_sha256=gaf_sha, max_bytes=100)

    class _SlowChunks:
        status = 200
        code = 200
        msg = "OK"
        headers: dict[str, str] = {}

        def __init__(self):
            self._n = 0

        def info(self):
            return self.headers

        def geturl(self):
            return "https://current.geneontology.org/annotations/goa_human.gaf.gz"

        def read(self, n: int = -1) -> bytes:
            self._n += 1
            return b"a" if self._n <= 3 else b""

        def close(self) -> None:
            return None

        def __enter__(self):
            return self

        def __exit__(self, *args: object):
            return None

    ticks = iter([0.0, 0.2, 5.0])
    monkeypatch.setattr("time.monotonic", lambda: next(ticks))
    monkeypatch.setattr(bbg.urllib.request.HTTPSHandler, "https_open", lambda self, req: _SlowChunks())
    with pytest.raises(TimeoutError, match="deadline"):
        bbg.download_goa_gaf(tmp_path / "slow.gaf.gz", expected_sha256=gaf_sha, deadline_s=1.0)

    # N4: non-GOA channel mismatch refused at registry, build, and verifier
    sources = load_backbone_sources()
    with pytest.raises(ValueError, match="requires evidence_channel"):
        require_open_core_source("gwas_catalog", sources, channel="curated_experimental")

    base_row = {k: None for k in BACKBONE_SCHEMAS["backbone_assertions"].names}
    base_row.update(
        assertion_id="gwcat-1", subject_id="ENSG00000103197", subject_type="gene",
        object_id="EFO:0000270", object_type="disease", relationship_source="associated_with",
        original_source="gwas_catalog", aggregator="direct", release="2026-12-09",
        upstream_release="gwas_catalog@2026-12-09",
        evidence_channel="curated_experimental", evidence_type="IDA",
        source_detail=json.dumps({"evidence_code": "IDA"}), negated=False,
        publication_ids=[], source_tier="T0",
        licence=sources["gwas_catalog"]["licence_as_read"], licence_layer="open_core",
    )
    n4_pq = tmp_path / "n4_gwcat.parquet"
    pq.write_table(pa.Table.from_pylist([base_row], schema=BACKBONE_SCHEMAS["backbone_assertions"]), n4_pq)
    with pytest.raises(ValueError, match="requires evidence_channel"):
        build_backbone_release(tmp_path / "rel_n4", extra_assertions_files=[n4_pq])

    # N8 non-GOA IEA in evidence_type and source_detail.evidence_code, and string evidence_codes="IEA" (N6)
    for tag, overrides in (
        ("iea_type", {"original_source": "jensen_compartments", "evidence_channel": "curated_knowledge",
                      "licence": sources["jensen_compartments"]["licence_as_read"],
                      "evidence_type": "IEA", "source_detail": json.dumps({"evidence_code": "CURATED"})}),
        ("iea_det", {"original_source": "jensen_compartments", "evidence_channel": "curated_knowledge",
                     "licence": sources["jensen_compartments"]["licence_as_read"],
                     "evidence_type": "CURATED", "source_detail": json.dumps({"evidence_code": "IEA"})}),
        ("var_only_extra", {"original_source": "ot_credible_sets_gwas", "evidence_channel": "gwas_curated_top_hit",
                            "licence": sources["ot_credible_sets_gwas"]["licence_as_read"],
                            "evidence_type": None, "source_detail": None}),
        ("str_codes", {"original_source": "goa_human", "evidence_channel": "curated_experimental",
                       "licence": sources["goa_human"]["licence_as_read"],
                       "evidence_type": "IDA", "source_detail": json.dumps({"evidence_code": "IDA", "evidence_codes": "IEA"})}),
    ):
        r = {**base_row, "assertion_id": f"bad-{tag}", **overrides}
        tbl = pa.Table.from_pylist([r], schema=BACKBONE_SCHEMAS["backbone_assertions"])
        with pytest.raises(ValueError):
            validate_backbone_table(tbl, "backbone_assertions", require_open_core=True, sources_table=sources)

    # N8 registry blanks + OT blank + inconsistent study/project
    bb_lines = (REPO_ROOT / "src" / "a4b" / "backbone_sources.tsv").read_text(encoding="utf-8").splitlines()
    blank_attr_tsv = tmp_path / "blank_attr.tsv"
    c0 = bb_lines[1].split("\t")
    c0[7] = ""  # blank attribution_text on open_core
    blank_attr_tsv.write_text("\n".join([bb_lines[0], "\t".join(c0)]) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="blank attribution_text"):
        load_backbone_sources(blank_attr_tsv)

    ot_blank_tsv = tmp_path / "ot_blank.tsv"
    ot_blank_tsv.write_text(
        "source_id\tname_on_licence_page\tlicence_as_read\tlicence_layer\turl\tread_on\tnote\n"
        "eva\tClinVar\t\topen_core\thttps://www.ncbi.nlm.nih.gov/\t2026-12-09\t\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="blank licence_as_read"):
        load_backbone_sources(ot_path=ot_blank_tsv)

    assert classify_credible_set_study({
        "studyId": "GCST90001234", "projectId": "GWAS_Catalog",
        "study": {"id": "GCST90001234", "projectId": "FinnGen"},
    })[:2] == (False, "excluded_inconsistent_project_id")
    assert classify_credible_set_study({
        "studyId": "GCST90001234", "projectId": "GWAS_Catalog",
        "study": {"id": "FINNGEN_R12_T1", "projectId": "GWAS_Catalog"},
    })[:2] == (False, "excluded_inconsistent_study_id")

    # N8 OT table licence poison (`eva` claiming CC BY-NC-SA 4.0) refused at build
    ot_lic_bad = tmp_path / "ot_lic_bad"
    build_open_targets_tables(OT_FIXTURE, ot_lic_bad)
    at = pq.read_table(ot_lic_bad / "assertions.parquet")
    arows = at.to_pylist()
    eva_idx = next(i for i, r in enumerate(arows) if r["original_source"] == "eva")
    arows[eva_idx]["licence"] = "CC BY-NC-SA 4.0"
    pq.write_table(pa.Table.from_pylist(arows, schema=at.schema), ot_lic_bad / "assertions.parquet")
    with pytest.raises(ValueError, match="licence"):
        build_backbone_release(tmp_path / "rel_ot_lic_bad", ot_tables_dirs=[ot_lic_bad])

    # N5 + N8 GOA folder parity checks (row count, excl parity, negative count, input_sha256, output sha256)
    base_goa = tmp_path / "ok_pins_out"
    for mod_name, mutator in (
        ("rowcount", lambda d: (d / "build_summary.json").write_text(
            json.dumps({**json.loads((d / "build_summary.json").read_text()),
                        "rows": {"backbone_assertions": 999, "phylogenetic_iba": 1}}))),
        ("excl_parity", lambda d: (d / "build_summary.json").write_text(
            json.dumps({**json.loads((d / "build_summary.json").read_text()), "exclusions": []}))),
        ("neg_count", lambda d: (
            (d / "exclusions.csv").write_text("table,source,reason,count,examples\nbackbone_assertions,goa_human,r,-1,x\n"),
            (d / "build_summary.json").write_text(json.dumps({
                **json.loads((d / "build_summary.json").read_text()),
                "outputs_sha256": {
                    **json.loads((d / "build_summary.json").read_text())["outputs_sha256"],
                    "exclusions.csv": hashlib.sha256((d / "exclusions.csv").read_bytes()).hexdigest(),
                },
                "exclusions": [{"table": "backbone_assertions", "source": "goa_human", "reason": "r", "count": -1, "examples": ["x"]}],
            })),
        )),
        ("bad_in_sha", lambda d: (d / "build_summary.json").write_text(
            json.dumps({**json.loads((d / "build_summary.json").read_text()), "input_sha256": "bad"}))),
        ("bad_out_sha", lambda d: (d / "build_summary.json").write_text(
            json.dumps({**json.loads((d / "build_summary.json").read_text()),
                        "outputs_sha256": {"assertions.parquet": "0" * 64, "phylogenetic_iba.parquet": "0" * 64,
                                           "exclusions.csv": "0" * 64}}))),
    ):
        gd = tmp_path / f"goa_mod_{mod_name}"
        shutil.copytree(base_goa, gd)
        mutator(gd)
        with pytest.raises(ValueError):
            build_backbone_release(tmp_path / f"rel_goa_mod_{mod_name}", goa_dir=gd)

    # N5 raw OT manifest strict checks (missing credible_sets_exclusions, float/bool count, string examples)
    rel_n5_root = tmp_path / "rel_fixture_n5"
    rel_n5_root.mkdir()
    rel_clean = _build_full_release_fixture(rel_n5_root, monkeypatch)
    raw_dir = next((rel_n5_root / "ot_raw").glob("**/manifest.json")).parent
    for tag, m_patch in (
        ("missing_cs_excl", lambda m: m.pop("credible_sets_exclusions", None)),
        ("float_cnt", lambda m: m.update({"credible_sets_exclusions": {"r": 2.9}})),
        ("bool_cnt", lambda m: m.update({"credible_sets_exclusions": {"r": True}})),
        ("str_examples", lambda m: m.update({"credible_sets_exclusions": {"r": 1}, "credible_sets_exclusion_examples": {"r": "abc"}})),
    ):
        rd = tmp_path / f"raw_{tag}"
        shutil.copytree(raw_dir, rd)
        m = json.loads((rd / "manifest.json").read_text(encoding="utf-8"))
        m_patch(m)
        (rd / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        with pytest.raises(ValueError):
            build_backbone_release(tmp_path / f"rel_raw_{tag}", ot_raw_dirs=[rd])

    # N8 verifier checks: F9 non-empty inputs list, non-GOA IEA, variant-only in assertions, disallowed attribution,
    # bad input_sha256 format, blank registry in verifier, and fetch example propagation
    m_raw = json.loads((raw_dir / "manifest.json").read_text(encoding="utf-8"))
    assert m_raw["credible_sets_exclusion_examples"]["excluded_restricted_finngen"]
    rel_excl_txt = (rel_clean / "exclusions.csv").read_text(encoding="utf-8")
    assert "FINNGEN_R11_TEST" in rel_excl_txt

    inp_list = tmp_path / "v_inputs_list"
    shutil.copytree(rel_clean, inp_list)
    bs = json.loads((inp_list / "build_summary.json").read_text(encoding="utf-8"))
    bs["inputs"] = ["x"]
    (inp_list / "build_summary.json").write_text(json.dumps(bs), encoding="utf-8")
    _resign_release(inp_list)
    proc_inp = subprocess.run([sys.executable, "-I", str(VERIFIER_SCRIPT), str(inp_list)],
                              capture_output=True, text=True, timeout=30)
    assert proc_inp.returncode == 1 and "ERROR:" in proc_inp.stderr and "Traceback" not in proc_inp.stderr

    for bad_tag, row_patch, pick_src in (
        ("v_n4_chan", {"original_source": "gwas_catalog", "licence": sources["gwas_catalog"]["licence_as_read"],
                       "evidence_channel": "curated_experimental"}, None),
        ("v_iea_type", {"evidence_type": "IEA"}, "eva"),
        ("v_iea_det", {"source_detail": '{"evidence_code": "IEA"}'}, "eva"),
        ("v_goa_det_mismatch", {"evidence_type": "IDA", "source_detail": '{"evidence_code": "EXP"}'}, "goa_human"),
        ("v_var_only", {"original_source": "ot_credible_sets_eqtl",
                        "licence": sources["ot_credible_sets_eqtl"]["licence_as_read"],
                        "evidence_channel": "fine_mapped_qtl"}, "goa_human"),
    ):
        vd = tmp_path / bad_tag
        shutil.copytree(rel_clean, vd)
        ptbl = pq.read_table(vd / "assertions.parquet")
        prows = ptbl.to_pylist()
        idx = 0 if pick_src is None else next(i for i, r in enumerate(prows) if r["original_source"] == pick_src)
        target_aid = prows[idx]["assertion_id"]
        prows[idx].update(row_patch)
        pq.write_table(pa.Table.from_pylist(prows, schema=ptbl.schema), vd / "assertions.parquet", compression="zstd")
        conn = sqlite3.connect(vd / "a4b_backbone.sqlite")
        assigns = ", ".join(f"{k} = ?" for k in row_patch)
        conn.execute(f"UPDATE assertions SET {assigns} WHERE assertion_id = ?", (*row_patch.values(), target_aid))
        conn.commit()
        conn.close()
        _resign_release(vd)
        with pytest.raises(ValueError):
            vbi.verify_backbone_import(vd)

    vd_attr = tmp_path / "v_attr_disallowed"
    shutil.copytree(rel_clean, vd_attr)
    hm = sources["harmonizome"]
    conn = sqlite3.connect(vd_attr / "a4b_backbone.sqlite")
    conn.execute(
        "INSERT INTO source_attributions VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)",
        (hm["source_id"], hm["name_on_licence_page"], hm["licence_as_read"], hm["licence_layer"],
         hm["evidence_channel"], hm["upstream_url"], "r1", hm["attribution_text"]),
    )
    conn.commit()
    conn.close()
    _resign_release(vd_attr)
    with pytest.raises(ValueError, match="disallowed source"):
        vbi.verify_backbone_import(vd_attr)

    bad_sha_fmt = tmp_path / "v_bad_sha_fmt"
    shutil.copytree(rel_clean, bad_sha_fmt)
    bs2 = json.loads((bad_sha_fmt / "build_summary.json").read_text(encoding="utf-8"))
    bs2["inputs"]["goa_human"]["input_sha256"] = "not-a-sha"
    (bad_sha_fmt / "build_summary.json").write_text(json.dumps(bs2), encoding="utf-8")
    conn = sqlite3.connect(bad_sha_fmt / "a4b_backbone.sqlite")
    conn.execute("UPDATE source_attributions SET input_sha256 = 'not-a-sha' WHERE source_id = 'goa_human'")
    conn.commit()
    conn.close()
    _resign_release(bad_sha_fmt)
    with pytest.raises(ValueError, match="input_sha256"):
        vbi.verify_backbone_import(bad_sha_fmt)

    with pytest.raises(ValueError, match="blank attribution_text"):
        vbi.verify_backbone_import(rel_clean, backbone_sources=blank_attr_tsv)
    with pytest.raises(ValueError, match="blank licence_as_read"):
        vbi.verify_backbone_import(rel_clean, ot_sources=ot_blank_tsv)
