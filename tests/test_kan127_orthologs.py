"""KAN-127: Registry.orthologs_of returns Ensembl Compara mouse-human orthologs in both directions.

The expected pairs come from tests/fixtures/kan127_pinned_source_lines.txt, which holds lines copied verbatim from
Compara.116.protein_default.homologies.tsv.gz (mus_musculus directory). The tests parse them without the builder's code.
"""

from __future__ import annotations

import gzip
from pathlib import Path
import shutil
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry

HUMAN, MOUSE = "NCBITaxon:9606", "NCBITaxon:10090"
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan127_pinned_source_lines.txt"
TSC2_MOUSE, TSC2_HUMAN = "ENSMUSG00000002496", "ENSG00000103197"
CKMT1_MOUSE = "ENSMUSG00000000308"
NO_ORTHOLOG = [("ENSMUSG00000086503", MOUSE), ("ENSMUSG00000092341", MOUSE), ("ENSMUSG00000000948", MOUSE),
               ("ENSG00000228630", HUMAN), ("ENSG00000064489", HUMAN)]  # Xist, Malat1, Gm38393, HOTAIR, BORCS8-MEF2B
SYMBOLS = {"Tsc1": "TSC1", "Akt1": "AKT1", "Rptor": "RPTOR", "Mtor": "MTOR", "Tsc2": "TSC2"}


def _pinned() -> list[dict[str, str]]:
    lines = [ln for ln in FIXTURE.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("##")]
    header = lines[0].split("\t")
    return [dict(zip(header, ln.split("\t"))) for ln in lines[1:]]


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg

def _by_target(rels: list[dict], predicate: str = "ortholog_of") -> dict[str, dict]:
    return {r["target"]: r for r in rels if r["predicate"] == predicate and "relation_type" in r}


def test_mouse_tsc2_reaches_human_tsc2(reg: Registry) -> None:
    pinned = [r for r in _pinned() if r["gene_stable_id"] == TSC2_MOUSE]
    assert [r["homology_gene_stable_id"] for r in pinned] == [TSC2_HUMAN]
    rel = _by_target(reg.orthologs_of(TSC2_MOUSE))
    assert set(rel) == {TSC2_HUMAN}
    r = rel[TSC2_HUMAN]
    assert r["relation_type"] == "one2one" and r["cardinality"] == "1:1"
    assert r["ensembl_homology_type"] == pinned[0]["homology_type"] == "ortholog_one2one"
    assert r["source"] == "Ensembl Compara" and r["release"] == "Ensembl 116"
    assert r["subject"] == TSC2_MOUSE and r["object"] == TSC2_HUMAN
    assert r["is_high_confidence"] is (pinned[0]["is_high_confidence"] == "1")
    assert r["goc_score"] == float(pinned[0]["goc_score"]) and r["wga_coverage"] == float(pinned[0]["wga_coverage"])


def test_human_tsc2_reaches_mouse_tsc2(reg: Registry) -> None:
    rel = _by_target(reg.orthologs_of(TSC2_HUMAN))
    mouse_rel = {tid: r for tid, r in rel.items() if reg.get(tid)["taxon"] == MOUSE}
    assert set(mouse_rel) == {TSC2_MOUSE}
    assert mouse_rel[TSC2_MOUSE]["relation_type"] == "one2one"
    assert mouse_rel[TSC2_MOUSE]["subject"] == TSC2_MOUSE and mouse_rel[TSC2_MOUSE]["object"] == TSC2_HUMAN


def test_one_to_many_case_is_labelled_from_each_side(reg: Registry) -> None:
    pinned = [r for r in _pinned() if r["gene_stable_id"] == CKMT1_MOUSE]
    humans = {r["homology_gene_stable_id"] for r in pinned}
    assert len(humans) == 2 and {r["homology_type"] for r in pinned} == {"ortholog_one2many"}
    from_mouse = _by_target(reg.orthologs_of(CKMT1_MOUSE))
    assert set(from_mouse) == humans
    for r in from_mouse.values():
        assert r["relation_type"] == "one2many" and r["cardinality"] == "1:n"
        assert r["ensembl_homology_type"] == "ortholog_one2many"
    for h in humans:
        back = _by_target(reg.orthologs_of(h))[CKMT1_MOUSE]
        assert back["relation_type"] == "many2one" and back["cardinality"] == "n:1"
        assert back["subject"] == CKMT1_MOUSE and back["object"] == h
    pinned_goc = {r["homology_gene_stable_id"]: float(r["goc_score"]) for r in pinned}
    assert {h: r["goc_score"] for h, r in from_mouse.items()} == pinned_goc


def test_human_to_mouse_for_mtor_pathway_genes(reg: Registry) -> None:
    by_mouse = {r["gene_stable_id"]: r for r in _pinned()}
    names = {m: reg.get(m)["name"] for m in by_mouse}
    assert {names[m] for m in names if names[m] in SYMBOLS} == set(SYMBOLS)
    for mouse_id, row in by_mouse.items():
        if names[mouse_id] not in SYMBOLS:
            continue
        human_id = row["homology_gene_stable_id"]
        assert reg.get(human_id)["name"] == SYMBOLS[names[mouse_id]]
        rel = {tid: r for tid, r in _by_target(reg.orthologs_of(human_id)).items()
               if reg.get(tid)["taxon"] == MOUSE}
        assert set(rel) == {mouse_id}, human_id
        assert rel[mouse_id]["relation_type"] == "one2one"
        assert reg.get(rel[mouse_id]["target"])["taxon"] == MOUSE


def test_gene_without_ortholog_is_kept_and_returns_empty(reg: Registry) -> None:
    for gid, taxon in NO_ORTHOLOG:
        term = reg.get(gid)
        assert term is not None and term["type"] == "gene" and term["taxon"] == taxon
        assert reg.orthologs_of(gid) == []


def test_unknown_id_returns_empty_list(reg: Registry) -> None:
    assert reg.orthologs_of("ENSMUSG99999999999") == []
    assert reg.orthologs_of("") == []


def test_seed_relations_still_come_back(reg: Registry) -> None:
    seed = yaml.safe_load((REPO_ROOT / "registry" / "seed_terms.yaml").read_text(encoding="utf-8"))["relations"]
    seed = [r for r in seed if r["predicate"] in {"ortholog_of", "encodes"}]
    assert len(seed) == 4
    for rel in seed:
        for me, other in ((rel["subject"], rel["object"]), (rel["object"], rel["subject"])):
            matches = [r for r in reg.orthologs_of(me) if r["target"] == other and r["predicate"] == rel["predicate"]]
            assert len(matches) == 1, (me, rel, matches)
            if rel["predicate"] == "ortholog_of" and any("relation_type" in r for r in matches):
                assert matches[0]["source"] == "Ensembl Compara"
            else:
                assert matches[0] == {"target": other, **rel}, (me, rel)


def test_counts_match_manifest(reg: Registry) -> None:
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    info = manifest["orthologs"]
    db = reg._db
    total_expected = info["relations"] + sum(
        e["orthologs"]["relations"] for e in manifest.get("species_files", {}).values() if e.get("orthologs")
    )
    assert db.execute("SELECT count(*) FROM orthologs").fetchone()[0] == total_expected
    assert db.execute(
        "SELECT count(*) FROM orthologs o JOIN terms m ON m.id = o.gene WHERE m.taxon = ?", (MOUSE,)
    ).fetchone()[0] == info["relations"]
    with gzip.open(REPO_ROOT / "registry" / info["file"], "rt", encoding="utf-8") as f:
        assert sum(1 for _ in f) - 1 == info["relations"]
    by_type = dict(db.execute(
        "SELECT o.relation_type, count(*) FROM orthologs o JOIN terms m ON m.id = o.gene WHERE m.taxon = ? GROUP BY 1",
        (MOUSE,),
    ))
    assert by_type == info["by_relation_type"] and sum(by_type.values()) == info["relations"]
    for taxon, species in ((MOUSE, "mouse"), (HUMAN, "human")):
        col = "gene" if species == "mouse" else "human_gene"
        n = db.execute(
            f"SELECT count(*) FROM terms WHERE type='gene' AND taxon=? AND id NOT IN "
            f"(SELECT o.{col} FROM orthologs o JOIN terms m ON m.id = o.gene WHERE m.taxon = ?)",
            (taxon, MOUSE),
        ).fetchone()[0]
        assert n == info["genes_without_ortholog"][species]
        total = db.execute("SELECT count(*) FROM terms WHERE type='gene' AND taxon=?", (taxon,)).fetchone()[0]
        assert n + info["genes_with_orthologs"][species] == total


def test_every_relation_joins_a_species_gene_to_a_human_gene(reg: Registry) -> None:
    bad = reg._db.execute(
        "SELECT count(*) FROM orthologs o JOIN ortholog_files f ON f.id = o.file_id "
        "LEFT JOIN terms m ON m.id = o.gene LEFT JOIN terms h ON h.id = o.human_gene "
        "WHERE m.type IS NOT 'gene' OR m.taxon IS NOT f.taxon OR f.taxon = ? OR h.type IS NOT 'gene' OR h.taxon IS NOT ?",
        (HUMAN, HUMAN),
    ).fetchone()[0]
    assert bad == 0
    taxa = [t for (t,) in reg._db.execute("SELECT taxon FROM ortholog_files")]
    assert len(taxa) == len(set(taxa)) and set(taxa) <= set(reg.gene_table_taxa()) - {HUMAN}


@pytest.mark.parametrize("name", ["registry_v1_orthologs.tsv.gz", "registry_v1_terms.jsonl.gz",
                                  "registry_v1_sources.yaml", "seed_terms.yaml"])
def test_symlinked_registry_file_is_refused(tmp_path: Path, name: str) -> None:
    root = tmp_path / "repo"
    (root / "registry").mkdir(parents=True)
    for p in (REPO_ROOT / "registry").iterdir():
        if p.is_file() and p.name != name:
            shutil.copy(p, root / "registry" / p.name)
    shutil.copytree(REPO_ROOT / "registry" / "species", root / "registry" / "species")
    (root / "registry" / name).symlink_to(REPO_ROOT / "registry" / name)
    with pytest.raises(RuntimeError, match="symlink"):
        Registry.load(root)
