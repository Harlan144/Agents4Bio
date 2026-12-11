"""KAN-130: Ensembl Compara orthologs replace matching seed pairs in Registry.orthologs_of."""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry

HUMAN = "NCBITaxon:9606"
MOUSE = "NCBITaxon:10090"
WORM = "NCBITaxon:6239"

ASNS_MOUSE, ASNS_HUMAN = "ENSMUSG00000029752", "ENSG00000070669"
ATF4_MOUSE, ATF4_HUMAN = "ENSMUSG00000042406", "ENSG00000128272"
ATF4_WORM = "WBGene00000221"
ASNS_UNIPROT = "UniProt:P08243"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return Registry.load(REPO_ROOT)


def _gz_bytes(path: Path, text: str) -> dict[str, str]:
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(text)
    return {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _mini_registry(tmp_path: Path, *, seed_relations: list[dict], compara_rows: list[str]) -> Registry:
    root = tmp_path / "repo"
    reg_dir = root / "registry"
    reg_dir.mkdir(parents=True)
    seed = {
        "registry_version": "test-kan130",
        "terms": [
            {"id": HUMAN, "type": "taxon", "name": "Homo sapiens", "synonyms": ["human"]},
            {"id": MOUSE, "type": "taxon", "name": "Mus musculus", "synonyms": ["mouse"]},
            {"id": WORM, "type": "taxon", "name": "Caenorhabditis elegans", "synonyms": ["worm"]},
            {"id": "ENSMUSG00000000001", "type": "gene", "taxon": MOUSE, "name": "G1", "synonyms": []},
            {"id": "ENSMUSG00000000002", "type": "gene", "taxon": MOUSE, "name": "G2", "synonyms": []},
            {"id": "ENSMUSG00000000003", "type": "gene", "taxon": MOUSE, "name": "G3", "synonyms": []},
            {"id": "ENSG00000000001", "type": "gene", "taxon": HUMAN, "name": "HG1", "synonyms": []},
            {"id": "ENSG00000000002", "type": "gene", "taxon": HUMAN, "name": "HG2", "synonyms": []},
            {"id": "ENSG00000000003", "type": "gene", "taxon": HUMAN, "name": "HG3", "synonyms": []},
            {"id": "ENSG00000000004", "type": "gene", "taxon": HUMAN, "name": "HG4", "synonyms": []},
            {"id": "WBGene00000001", "type": "gene", "taxon": WORM, "name": "wg1", "synonyms": []},
            {"id": "UniProt:P00001", "type": "protein", "name": "P1", "synonyms": []},
        ],
        "relations": seed_relations,
    }
    (reg_dir / "seed_terms.yaml").write_text(yaml.safe_dump(seed, sort_keys=False), encoding="utf-8")

    terms_block = _gz_bytes(
        reg_dir / "terms.jsonl.gz",
        "".join(json.dumps(t) + "\n" for t in seed["terms"] if t["type"] != "taxon"),
    )
    taxa = [
        {"id": HUMAN, "type": "taxon", "name": "Homo sapiens", "rank": "species", "synonyms": []},
        {"id": MOUSE, "type": "taxon", "name": "Mus musculus", "rank": "species", "synonyms": []},
        {"id": WORM, "type": "taxon", "name": "Caenorhabditis elegans", "rank": "species", "synonyms": []},
    ]
    taxa_block = _gz_bytes(reg_dir / "taxa.jsonl.gz", "".join(json.dumps(t) + "\n" for t in taxa))
    orth_header = "\t".join([
        "mouse_gene", "human_gene", "relation_type", "ensembl_homology_type",
        "member_type", "is_high_confidence", "goc_score", "wga_coverage",
    ])
    orth_text = "\n".join([orth_header, *compara_rows]) + "\n"
    orth_block = _gz_bytes(reg_dir / "orthologs.tsv.gz", orth_text)
    parents_block = _gz_bytes(reg_dir / "parents.tsv.gz", "child_id\tparent_id\trelation\n")
    manifest = {
        "snapshot": terms_block,
        "species_taxa": taxa_block,
        "parents": {**parents_block, "relations": 0},
        "orthologs": {
            **orth_block,
            "taxon": MOUSE,
            "source": "Ensembl Compara",
            "release": "Ensembl 116",
            "relations": len(compara_rows),
        },
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return Registry.load(root)


def test_committed_mouse_human_seed_pairs_replaced_by_compara(reg: Registry) -> None:
    """Asns and Atf4 mouse-human pairs return only the Ensembl Compara record, not the seed duplicate."""
    asns_from_mouse = [r for r in reg.orthologs_of(ASNS_MOUSE) if r["target"] == ASNS_HUMAN]
    assert len(asns_from_mouse) == 1
    assert asns_from_mouse[0]["source"] == "Ensembl Compara"
    assert asns_from_mouse[0]["relation_type"] == "one2one"

    asns_from_human = [r for r in reg.orthologs_of(ASNS_HUMAN) if r["target"] == ASNS_MOUSE]
    assert len(asns_from_human) == 1
    assert asns_from_human[0]["source"] == "Ensembl Compara"

    atf4_from_mouse = [r for r in reg.orthologs_of(ATF4_MOUSE) if r["target"] == ATF4_HUMAN]
    assert len(atf4_from_mouse) == 1
    assert atf4_from_mouse[0]["source"] == "Ensembl Compara"

    atf4_from_human = [r for r in reg.orthologs_of(ATF4_HUMAN) if r["target"] == ATF4_MOUSE]
    assert len(atf4_from_human) == 1
    assert atf4_from_human[0]["source"] == "Ensembl Compara"


def test_committed_non_compara_seed_relations_preserved_before_compara(reg: Registry) -> None:
    """encodes and worm-mouse ortholog_of seed relations have no Compara row and stay intact ahead of Compara."""
    human_asns = reg.orthologs_of(ASNS_HUMAN)
    assert human_asns[0] == {
        "target": ASNS_UNIPROT,
        "subject": ASNS_HUMAN,
        "predicate": "encodes",
        "object": ASNS_UNIPROT,
        "cardinality": "1:1",
        "source": "UniProt",
    }
    assert all(r["source"] != "Ensembl/DIOPT" for r in human_asns)

    mouse_atf4 = reg.orthologs_of(ATF4_MOUSE)
    assert mouse_atf4[0] == {
        "target": ATF4_WORM,
        "subject": ATF4_WORM,
        "predicate": "ortholog_of",
        "object": ATF4_MOUSE,
        "cardinality": "1:1",
        "source": "Ensembl/DIOPT",
    }
    assert len(mouse_atf4) == 2
    assert mouse_atf4[1]["target"] == ATF4_HUMAN and mouse_atf4[1]["source"] == "Ensembl Compara"

    worm_atf4 = reg.orthologs_of(ATF4_WORM)
    assert worm_atf4[0] == {
        "target": ATF4_MOUSE,
        "subject": ATF4_WORM,
        "predicate": "ortholog_of",
        "object": ATF4_MOUSE,
        "cardinality": "1:1",
        "source": "Ensembl/DIOPT",
    }


def test_compara_replaces_seed_ortholog_in_either_seed_direction(tmp_path: Path) -> None:
    """Both (non-human, human) and (human, non-human) seed ortholog_of pairs are replaced by Compara."""
    seed_relations = [
        {
            "subject": "ENSMUSG00000000001",
            "predicate": "ortholog_of",
            "object": "ENSG00000000001",
            "cardinality": "1:1",
            "source": "SeedForward",
        },
        {
            "subject": "ENSG00000000002",
            "predicate": "ortholog_of",
            "object": "ENSMUSG00000000002",
            "cardinality": "1:1",
            "source": "SeedReversed",
        },
        {
            "subject": "ENSMUSG00000000003",
            "predicate": "ortholog_of",
            "object": "ENSG00000000004",
            "cardinality": "1:1",
            "source": "SeedFallbackOnly",
        },
        {
            "subject": "WBGene00000001",
            "predicate": "ortholog_of",
            "object": "ENSMUSG00000000001",
            "cardinality": "1:1",
            "source": "SeedWormMouse",
        },
        {
            "subject": "ENSG00000000001",
            "predicate": "encodes",
            "object": "UniProt:P00001",
            "cardinality": "1:1",
            "source": "UniProt",
        },
    ]
    compara_rows = [
        "ENSMUSG00000000001\tENSG00000000001\tone2one\tortholog_one2one\tprotein\t1\t100.0\t100.0",
        "ENSMUSG00000000002\tENSG00000000002\tone2many\tortholog_one2many\tprotein\t0\t50.0\t25.0",
        "ENSMUSG00000000002\tENSG00000000003\tone2many\tortholog_one2many\tprotein\t1\t75.0\t60.0",
    ]
    reg = _mini_registry(tmp_path, seed_relations=seed_relations, compara_rows=compara_rows)
    try:
        m1 = reg.orthologs_of("ENSMUSG00000000001")
        assert [(r["target"], r["source"]) for r in m1] == [
            ("WBGene00000001", "SeedWormMouse"),
            ("ENSG00000000001", "Ensembl Compara"),
        ]

        h1 = reg.orthologs_of("ENSG00000000001")
        assert [(r["target"], r["predicate"], r["source"]) for r in h1] == [
            ("UniProt:P00001", "encodes", "UniProt"),
            ("ENSMUSG00000000001", "ortholog_of", "Ensembl Compara"),
        ]

        m2 = reg.orthologs_of("ENSMUSG00000000002")
        assert [(r["target"], r["source"], r["relation_type"], r["cardinality"]) for r in m2] == [
            ("ENSG00000000002", "Ensembl Compara", "one2many", "1:n"),
            ("ENSG00000000003", "Ensembl Compara", "one2many", "1:n"),
        ]

        h2 = reg.orthologs_of("ENSG00000000002")
        assert [(r["target"], r["source"], r["relation_type"], r["cardinality"]) for r in h2] == [
            ("ENSMUSG00000000002", "Ensembl Compara", "many2one", "n:1"),
        ]

        m3 = reg.orthologs_of("ENSMUSG00000000003")
        assert m3 == [{
            "target": "ENSG00000000004",
            "subject": "ENSMUSG00000000003",
            "predicate": "ortholog_of",
            "object": "ENSG00000000004",
            "cardinality": "1:1",
            "source": "SeedFallbackOnly",
        }]
    finally:
        reg.close()


def test_encodes_is_never_dropped_even_if_endpoints_match_compara(tmp_path: Path) -> None:
    """Only predicate=='ortholog_of' seed relations are candidates for replacement by Compara."""
    seed_relations = [
        {
            "subject": "ENSMUSG00000000001",
            "predicate": "encodes",
            "object": "ENSG00000000001",
            "cardinality": "1:1",
            "source": "SyntheticEncodes",
        },
        {
            "subject": "ENSMUSG00000000001",
            "predicate": "ortholog_of",
            "object": "ENSG00000000001",
            "cardinality": "1:1",
            "source": "SeedOrtholog",
        },
    ]
    compara_rows = [
        "ENSMUSG00000000001\tENSG00000000001\tone2one\tortholog_one2one\tprotein\t1\t100.0\t100.0",
    ]
    reg = _mini_registry(tmp_path, seed_relations=seed_relations, compara_rows=compara_rows)
    try:
        rels = reg.orthologs_of("ENSMUSG00000000001")
        assert [(r["predicate"], r["source"]) for r in rels] == [
            ("encodes", "SyntheticEncodes"),
            ("ortholog_of", "Ensembl Compara"),
        ]
    finally:
        reg.close()
