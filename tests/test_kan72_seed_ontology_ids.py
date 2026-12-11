"""KAN-72: every non-worm ontology ID in registry/seed_terms.yaml resolves in registry_v1_terms.jsonl.gz
with a matching type and name, so no wrong-meaning IDs or label mismatches suppress v1 synonyms.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry

ONTOLOGY_TYPES = {"anatomy", "cell_type", "assay", "chemical", "disease", "phenotype", "pathway_or_process"}
# Seed-only ontology terms vetted against local OBO sources outside registry_v1_terms.jsonl.gz:
# WBPhenotype, OBA (oba-basic 2026-10-10), non-assay EFO (efo v3.96.0), and GO (go-basic 2026-07-26).
# Any new seed ontology term absent from registry_v1_terms.jsonl.gz fails until vetted and listed here.
SEED_ONLY_ONTOLOGY_TERMS = {
    "WBPhenotype:0000061": ("phenotype", "extended life span", "WormBase / uPheno"),
    "EFO:0000246": ("phenotype", "age", "efo.obo v3.96.0"),
    "EFO:0022597": ("phenotype", "aging", "efo.obo v3.96.0"),
    "OBA:VT0005372": ("phenotype", "life span determination trait", "oba-basic.obo 2026-10-10 / efo.obo v3.96.0"),
    "GO:0090398": ("pathway_or_process", "cellular senescence", "go-basic.obo 2026-07-26"),
    "GO:0090399": ("pathway_or_process", "replicative senescence", "go-basic.obo 2026-07-26"),
    "GO:0008340": ("pathway_or_process", "determination of adult lifespan", "go-basic.obo 2026-07-26"),
}
FIXED_WRONG_IDS = {
    "OBI:0000616",
    "EFO:0009026",
    "OBI:0002186",
    "MONDO:0005359",
    "UPHENO:0001001",
    "WBPhenotype:0000039",
}


@pytest.fixture(scope="module")
def seed_doc() -> dict:
    return yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def v1_ontology_terms() -> dict[str, dict]:
    terms: dict[str, dict] = {}
    with gzip.open(REPO_ROOT / "registry" / "registry_v1_terms.jsonl.gz", "rt", encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("type") in ONTOLOGY_TYPES:
                terms[rec["id"]] = rec
    return terms


@pytest.fixture(scope="module")
def reg() -> Registry:
    return Registry.load(REPO_ROOT)


def test_every_non_worm_ontology_seed_term_matches_v1_snapshot(seed_doc: dict, v1_ontology_terms: dict[str, dict]) -> None:
    checked = 0
    for term in seed_doc["terms"]:
        if term["type"] not in ONTOLOGY_TYPES:
            continue
        tid = term["id"]
        if tid in SEED_ONLY_ONTOLOGY_TERMS:
            expected_type, expected_name, _source = SEED_ONLY_ONTOLOGY_TERMS[tid]
            assert term["type"] == expected_type, f"{tid}: expected seed-only type {expected_type}, got {term['type']}"
            assert term["name"].lower() == expected_name.lower(), (
                f"{tid}: seed name {term['name']!r} != vetted source name {expected_name!r}"
            )
            continue
        checked += 1
        assert tid in v1_ontology_terms, f"{tid} ({term['name']}) is absent from registry_v1_terms.jsonl.gz"
        v1 = v1_ontology_terms[tid]
        assert v1["type"] == term["type"], f"{tid}: seed type {term['type']} != v1 type {v1['type']}"
        assert v1["name"].lower() == term["name"].lower(), (
            f"{tid}: seed name {term['name']!r} != v1 name {v1['name']!r} (label mismatch suppresses v1 synonyms)"
        )
    assert checked >= 15


def test_v1_synonyms_merged_and_searchable(seed_doc: dict, v1_ontology_terms: dict[str, dict], reg: Registry) -> None:
    for term in seed_doc["terms"]:
        if term["type"] not in ONTOLOGY_TYPES:
            continue
        tid = term["id"]
        if tid in SEED_ONLY_ONTOLOGY_TERMS:
            got = reg.get(tid)
            assert got is not None and got["name"] == term["name"]
            hits = [h["id"] for h in reg.lookup(term["name"], kind=term["type"])]
            assert tid in hits, f"{tid} not returned when looking up {term['name']!r}"
            continue
        assert tid not in reg._label_conflicts, f"{tid} is flagged as a label conflict"
        got = reg.get(tid)
        assert got is not None
        got_syns_lower = {s.lower() for s in got.get("synonyms", [])}
        for syn in v1_ontology_terms[tid].get("synonyms", []):
            assert syn.lower() in got_syns_lower or syn.lower() == got["name"].lower(), (
                f"{tid}: v1 synonym {syn!r} was not merged into Registry.get({tid!r})"
            )
        hits = [h["id"] for h in reg.lookup(term["name"], kind=term["type"])]
        assert tid in hits, f"{tid} not returned when looking up {term['name']!r}"


def test_seed_check_tsv_has_no_label_differs_or_absent_terms(seed_doc: dict) -> None:
    lines = (REPO_ROOT / "registry" / "registry_v1_seed_check.tsv").read_text(encoding="utf-8").splitlines()
    rows = [line.split("\t") for line in lines[1:] if line.strip()]
    seed_ids = [t["id"] for t in seed_doc["terms"]]
    assert [r[0] for r in rows] == seed_ids
    bad = [(r[0], r[3]) for r in rows if r[3] in {"label_differs", "absent_from_sources"}]
    assert bad == [], f"registry_v1_seed_check.tsv still reports mismatches/absences: {bad}"


def test_wrong_seed_ids_removed_and_relations_consistent(seed_doc: dict) -> None:
    seed_ids = {t["id"] for t in seed_doc["terms"]}
    assert not (seed_ids & FIXED_WRONG_IDS), f"wrong IDs still present in seed: {sorted(seed_ids & FIXED_WRONG_IDS)}"
    for rel in seed_doc.get("relations", []):
        assert rel["subject"] in seed_ids, f"relation subject {rel['subject']} missing from seed terms"
        assert rel["object"] in seed_ids, f"relation object {rel['object']} missing from seed terms"
