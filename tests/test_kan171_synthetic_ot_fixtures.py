"""KAN-171: verify tests/fixtures/kan123_open_targets_raw is 100% synthetic with valid manifest checksums."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import verify_ot_slice as vos  # noqa: E402
from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import LAYERS, build_open_targets_tables  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"

_SYNTH_ENSG_RE = re.compile(r"^ENSG999\d{8}$")
_SYNTH_MONDO_RE = re.compile(r"^MONDO[_:]9999\d{3}$")
_SYNTH_CHEMBL_RE = re.compile(r"^CHEMBL999\d{4}$")
_SYNTH_UBERON_RE = re.compile(r"^UBERON[_:]999\d{4}$")
_SYNTH_CL_RE = re.compile(r"^CL[_:]999\d{4}$")

_REAL_ID_PATTERNS = (
    ("real Ensembl gene ID", re.compile(r"\bENSG0\d{10}\b")),
    ("real mouse Ensembl gene ID", re.compile(r"\bENSMUSG0\d{10}\b")),
    ("real MONDO ID", re.compile(r"\bMONDO[_:]0\d{6}\b")),
    ("real EFO ID", re.compile(r"\bEFO[_:]0\d{6}\b")),
    ("real UBERON ID", re.compile(r"\bUBERON[_:]0\d{6}\b")),
    ("real CL ID", re.compile(r"\bCL[_:]0\d{6}\b")),
    ("real ChEMBL ID", re.compile(r"\bCHEMBL(?!999\d{4}\b)\d+\b")),
    ("real ClinVar RCV ID", re.compile(r"(?<!SYN_)\bRCV\d{6,}\b")),
    ("real NCT ID", re.compile(r"\bNCT\d{8}\b")),
    (
        "real external data URL",
        re.compile(
            r"https://(?:api\.platform\.opentargets\.org|clinicaltrials\.gov|dailymed\.nlm\.nih\.gov|"
            r"www\.ema\.europa\.eu|www\.pmda\.go\.jp|ttd\.idrblab\.cn)/"
        ),
    ),
)


pytestmark = pytest.mark.usefixtures("no_network")

def _walk_strings(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_walk_strings(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_walk_strings(v))
    return out


def test_kan171_fixture_passes_manifest_checksums_and_synthetic_metadata() -> None:
    summary = vos.verify_ot_slice(OT_FIXTURE, disease_id="MONDO_9999001")
    assert summary["disease_id"] == "MONDO_9999001"
    assert summary["file_count"] == 24

    manifest = json.loads((OT_FIXTURE / "manifest.json").read_text(encoding="utf-8"))
    meta = json.loads((OT_FIXTURE / "meta.json").read_text(encoding="utf-8"))
    assert manifest.get("synthetic") is True
    assert meta.get("synthetic") is True
    assert "synthetic" in meta.get("provenance", "").lower()
    assert "synthetic" in manifest.get("fixture_note", "").lower()
    assert all(_SYNTH_ENSG_RE.fullmatch(g) for g in manifest["top_genes"])


def test_kan171_fixture_contains_no_real_identifiers_or_real_subsource_rows() -> None:
    for path in sorted(OT_FIXTURE.glob("*.json")):
        raw_text = path.read_text(encoding="utf-8")
        for label, pat in _REAL_ID_PATTERNS:
            assert not pat.search(raw_text), f"{path.name} contains {label}: {pat.search(raw_text).group(0)}"

        doc = json.loads(raw_text)
        if path.name == "associations.json":
            disease = doc["response"]["data"]["disease"]
            assert _SYNTH_MONDO_RE.fullmatch(disease["id"])
            for row in disease["associatedTargets"]["rows"]:
                assert _SYNTH_ENSG_RE.fullmatch(row["target"]["id"])
                assert row["target"]["approvedSymbol"].startswith("SYNTH_GENE_")
        elif path.name == "drugs.json":
            for cand in doc["response"]["data"]["disease"]["drugAndClinicalCandidates"]["rows"]:
                drug = cand["drug"]
                assert _SYNTH_CHEMBL_RE.fullmatch(drug["id"])
                assert drug["name"].startswith("SYNTHDRUG ")
                for rep in cand["clinicalReports"]:
                    assert rep["id"].startswith("syn-")
                    assert rep["url"].startswith("https://example.org/synthetic/")
                for m in (drug.get("mechanismsOfAction") or {}).get("rows") or []:
                    for t in m["targets"]:
                        assert _SYNTH_ENSG_RE.fullmatch(t["id"])
                    for ref in m.get("references") or []:
                        if ref["source"] == "PubMed":
                            assert all(int(pid) >= 99999000 for pid in ref["ids"])
        elif path.name.startswith("evidence_"):
            assert doc["synthetic"] is True
            assert _SYNTH_ENSG_RE.fullmatch(doc["variables"]["gene"])
            assert _SYNTH_MONDO_RE.fullmatch(doc["variables"]["id"])
            for row in doc["response"]["data"]["disease"]["evidences"]["rows"]:
                assert row["id"].startswith("syn-ev-")
                assert _SYNTH_MONDO_RE.fullmatch(row["diseaseFromSourceMappedId"])
                assert all(p == "" or int(p) >= 99999000 for p in row["literature"])
        elif path.name.startswith("expression_"):
            assert doc["synthetic"] is True
            target = doc["response"]["data"]["target"]
            assert _SYNTH_ENSG_RE.fullmatch(target["id"])
            for row in target["baselineExpression"]["rows"]:
                if row["tissueBiosample"]:
                    assert _SYNTH_UBERON_RE.fullmatch(row["tissueBiosample"]["biosampleId"])
                if row["celltypeBiosample"]:
                    assert _SYNTH_CL_RE.fullmatch(row["celltypeBiosample"]["biosampleId"])


def test_kan171_fixture_exercises_all_four_licence_layers(tmp_path: Path) -> None:
    tables_dir = tmp_path / "tables"
    views_dir = tmp_path / "views"
    summary = build_open_targets_tables(OT_FIXTURE, tables_dir, include_restricted_sources=True)
    assert summary["disease_id"] == "MONDO:9999001"
    assert set(summary["rows_by_layer"]["assertions"]) == set(LAYERS)

    views = compile_edge_views(tables_dir, views_dir, combine=list(LAYERS))
    for layer in LAYERS:
        assert views["views"][f"edges_{layer}.sqlite"]["n_edges"] > 0
