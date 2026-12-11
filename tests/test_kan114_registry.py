"""KAN-114: registry v1 resolves the dry-run genes and terms, checked against raw lines from the pinned sources.

The expected IDs come from tests/fixtures/kan114_pinned_source_lines.txt, which holds lines copied verbatim
(by grep) from the source files listed in registry/registry_v1_sources.yaml. The test parses them on its own,
without the builder's code.
"""

from __future__ import annotations

import collections
import gzip
import hashlib
import json
from pathlib import Path
import re
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.cli import main
from a4b.registry import Registry
from a4b.sdk import map_features

HUMAN, MOUSE = "NCBITaxon:9606", "NCBITaxon:10090"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan114_pinned_source_lines.txt"

MOUSE_GENES = ["Akt1", "Akt2", "Foxo1", "Tsc1", "Tsc2", "Rptor", "Mtor", "Rictor", "Il6", "Lgr5", "Glul", "Ddit3",
               "Becn1", "Atg7", "Lamp2", "Sparcl1", "Aldoc", "Ckb", "Serpina1a"]
HUMAN_GENES = ["SERPINA1", "ATP6AP1", "ATP6AP2", "ATP6V0D1", "ATP6V1C1", "ATF4", "ASNS"]
TERMS = [  # (query as a paper writes it, label in the source file, registry type)
    ("small intestine", "small intestine", "anatomy"),
    ("Paneth cell", "Paneth cell", "cell_type"),
    ("kidney", "kidney", "anatomy"),
    ("liver", "liver", "anatomy"),
    ("hepatocyte", "hepatocyte", "cell_type"),
    ("neural stem cell", "neural stem cell", "cell_type"),
    ("tamoxifen", "tamoxifen", "chemical"),
    ("sirolimus", "sirolimus", "chemical"),
    ("rapamycin", "sirolimus", "chemical"),
    ("immunofluorescence", "immunofluorescence assay", "assay"),
]


def _sections() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in FIXTURE.read_text(encoding="utf-8").splitlines():
        if line.startswith("## file: "):
            cur = line.split("## file: ", 1)[1].strip()
            out[cur] = []
        elif cur is not None and line:
            out[cur].append(line)
    return out


def _gtf_genes(lines: list[str]) -> dict[str, list[str]]:
    by_symbol: dict[str, list[str]] = {}
    for line in lines:
        cols = line.split("\t")
        assert cols[2] == "gene", line
        gid = re.search(r'gene_id "([^"]+)"', cols[8]).group(1)
        name = re.search(r'gene_name "([^"]+)"', cols[8]).group(1)
        by_symbol.setdefault(name, []).append(gid)
    return by_symbol


def _obo_terms(lines: list[str]) -> dict[str, dict]:
    terms: dict[str, dict] = {}
    cur: dict | None = None
    for line in lines:
        if line.startswith("id: "):
            tid = re.sub(r"^efo:EFO_(\d+)$", r"EFO:\1", line[4:].strip())  # efo.obo writes efo:EFO_nnnnnnn
            cur = {"id": tid, "synonyms": []}
            terms[cur["id"]] = cur
        elif line.startswith("name: ") and cur is not None:
            cur["name"] = line[6:].strip()
        elif line.startswith("synonym: ") and cur is not None:
            cur["synonyms"].append(line.split('"')[1])
    return terms


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg

@pytest.fixture(scope="module")
def pinned() -> dict[str, list[str]]:
    sections = _sections()
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    files = {s["file"] for s in manifest["sources"]}
    assert set(sections) <= files, f"fixture names files not in the manifest: {set(sections) - files}"
    return sections


def _one_id(by_symbol: dict[str, list[str]], symbol: str) -> str:
    ids = by_symbol.get(symbol)
    assert ids and len(ids) == 1, f"{symbol}: pinned GTF lines give {ids}"
    return ids[0]


@pytest.mark.parametrize("symbol,taxon,gtf", [(s, MOUSE, "Mus_musculus.GRCm39.116.gtf.gz") for s in MOUSE_GENES]
                         + [(s, HUMAN, "Homo_sapiens.GRCh38.116.gtf.gz") for s in HUMAN_GENES])
def test_dry_run_gene_resolves_to_pinned_id(reg: Registry, pinned: dict, symbol: str, taxon: str, gtf: str) -> None:
    """Ensembl 116 gives some symbols more than one gene ID (mouse Ddit3 has two); lookup must list all first."""
    expected = set(_gtf_genes(pinned[gtf]).get(symbol, []))
    assert expected, f"{symbol} is not in the pinned GTF lines"
    hits = [h["id"] for h in reg.lookup(symbol, taxon=taxon)]
    assert set(hits[: len(expected)]) == expected, f"{symbol}: lookup gave {hits}, source says {sorted(expected)}"
    for gid in expected:
        term = reg.get(gid)
        assert term["name"] == symbol and term["taxon"] == taxon and term["type"] == "gene"


def _obo_for(pinned: dict[str, list[str]]) -> dict[str, dict]:
    terms: dict[str, dict] = {}
    for name, lines in pinned.items():
        if name.endswith((".obo", ".obo.gz")):
            terms.update(_obo_terms(lines))
    return terms


@pytest.mark.parametrize("query,label,typ", TERMS)
def test_dry_run_term_resolves_to_pinned_id(reg: Registry, pinned: dict, query: str, label: str, typ: str) -> None:
    src = [t for t in _obo_for(pinned).values() if t.get("name", "").lower() == label.lower()]
    assert len(src) == 1, f"{label}: pinned stanzas give {src}"
    expected = src[0]["id"]
    if query.lower() != label.lower():
        assert query in src[0]["synonyms"] or query.lower() in label.lower()
    hits = reg.lookup(query)
    assert expected in [h["id"] for h in hits], f"{query}: lookup gave {[h['id'] for h in hits]}, source says {expected}"
    assert reg.get(expected)["type"] == typ
    assert reg.exists(expected, expected_types={typ})


def test_symbol_in_both_species_returns_both(reg: Registry, pinned: dict) -> None:
    mouse = _one_id(_gtf_genes(pinned["Mus_musculus.GRCm39.116.gtf.gz"]), "Akt1")
    human = _one_id(_gtf_genes(pinned["Homo_sapiens.GRCh38.116.gtf.gz"]), "AKT1")
    hits = {h["id"]: h.get("taxon") for h in reg.lookup("Akt1")}
    assert hits.get(mouse) == MOUSE and hits.get(human) == HUMAN


def test_human_transgene_reachable_from_mouse_symbol(reg: Registry, pinned: dict) -> None:
    human = _one_id(_gtf_genes(pinned["Homo_sapiens.GRCh38.116.gtf.gz"]), "SERPINA1")
    hits = reg.lookup("Serpina1")
    assert any(h["id"] == human and h["taxon"] == HUMAN for h in hits)
    assert reg.lookup("Serpina1", taxon=HUMAN)[0]["id"] == human
    mouse = _one_id(_gtf_genes(pinned["Mus_musculus.GRCm39.116.gtf.gz"]), "Serpina1a")
    assert mouse in [h["id"] for h in reg.lookup("Serpina1", taxon=MOUSE)]


def test_synonym_and_protein_name_resolve(reg: Registry, pinned: dict) -> None:
    rptor = _one_id(_gtf_genes(pinned["Mus_musculus.GRCm39.116.gtf.gz"]), "Rptor")
    info = [line.split("\t") for line in pinned["Mus_musculus.gene_info.gz"]]
    row = next(r for r in info if r[2] == "Rptor")
    assert "Raptor" in row[4].split("|") and f"Ensembl:{rptor}" in row[5]
    hits = reg.lookup("Raptor", taxon=MOUSE)
    assert rptor in [h["id"] for h in hits] and all(h.get("taxon") in (None, MOUSE) for h in hits)

    akt1 = _one_id(_gtf_genes(pinned["Mus_musculus.GRCm39.116.gtf.gz"]), "Akt1")
    row = next(r for r in info if r[2] == "Akt1")
    protein = row[13].split("|")[0]
    assert protein == "RAC-alpha serine/threonine-protein kinase"
    assert akt1 in [h["id"] for h in reg.lookup(protein, taxon=MOUSE)]

    up = [line.split("\t") for line in pinned["Homo_sapiens.GRCh38.116.uniprot.tsv.gz"]]
    gene, acc = next((r[0], r[3]) for r in up if r[4] == "Uniprot/SWISSPROT")
    assert gene in [h["id"] for h in reg.lookup(acc, taxon=HUMAN)]


def test_no_match_says_so(reg: Registry, capsys: pytest.CaptureFixture) -> None:
    assert reg.lookup("qqzx no such term") == []
    assert "No registry term matches 'qqzx no such term'" in capsys.readouterr().err
    assert main(["lookup", "qqzx no such term"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == [] and "No registry term matches" in captured.err


def test_seed_terms_kept(reg: Registry) -> None:
    seed = yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))
    for t in seed["terms"]:
        got = reg.get(t["id"])
        assert got["name"] == t["name"] and got["type"] == t["type"], t["id"]
        if t["name"].lower() != (reg._db_get(t["id"]) or t)["name"].lower():
            assert got == t, f"{t['id']}: seed label differs from the source, so v1 synonyms must not be merged"
    for tid, _, source_name, status in (line.split("\t") for line in
                                        (REPO_ROOT / "registry" / "registry_v1_seed_check.tsv").read_text().splitlines()[1:]):
        if status == "label_differs":
            assert tid not in [h["id"] for h in reg.lookup(source_name)], f"{source_name} must not find seed {tid}"
    assert reg.sex_marker_defaults == seed["sex_marker_defaults"]
    assert reg.orthologs_of("ENSMUSG00000029752")


def test_snapshot_matches_manifest() -> None:
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    snap = REPO_ROOT / "registry" / manifest["snapshot"]["file"]
    assert hashlib.sha256(snap.read_bytes()).hexdigest() == manifest["snapshot"]["sha256"]
    with gzip.open(snap, "rt", encoding="utf-8") as f:
        assert sum(1 for _ in f) == manifest["snapshot"]["terms"]
    for s in manifest["sources"]:
        assert s["licence"] and s["sha256"] and s["release"] and s["retrieved"], s["key"]


@pytest.mark.slow
def test_map_features_maps_each_unique_symbol_to_its_own_gene(reg: Registry) -> None:
    for taxon in (MOUSE, HUMAN):
        names: dict[str, list[str]] = {}
        for tid, t in reg.terms.items():
            if t["type"] == "gene" and t.get("taxon") == taxon:
                names.setdefault(t["name"], []).append(tid)
        lower = collections.Counter(n.lower() for n in names)
        unique = {n: ids[0] for n, ids in names.items() if len(ids) == 1 and lower[n.lower()] == 1}
        mapping, _ = map_features(list(unique), taxon, repo_root=REPO_ROOT)
        wrong = {n: mapping.get(n) for n, tid in unique.items() if mapping.get(n) != tid}
        assert not wrong, f"{taxon}: {len(wrong)} of {len(unique)} symbols map elsewhere, e.g. {list(wrong.items())[:5]}"


def test_map_features_prefers_the_ncbi_linked_gene_for_a_shared_symbol(reg: Registry, pinned: dict) -> None:
    ids = _gtf_genes(pinned["Mus_musculus.GRCm39.116.gtf.gz"])["Ddit3"]
    row = next(line.split("\t") for line in pinned["Mus_musculus.gene_info.gz"] if line.split("\t")[2] == "Ddit3")
    linked = [g for g in ids if f"Ensembl:{g}" in row[5]]
    assert len(ids) == 2 and len(linked) == 1
    assert map_features(["Ddit3"], MOUSE, repo_root=REPO_ROOT)[0]["Ddit3"] == linked[0]
