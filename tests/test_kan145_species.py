"""KAN-145: genes of any listed species, orthologs to human, and any organism by NCBI Taxonomy ID.

The registry is built from a few lines copied verbatim from the pinned sources
(tests/fixtures/kan145_pinned_source_lines.txt): human, mouse, rat and Arabidopsis genes, rat-human and mouse-human
Compara rows, and NCBI Taxonomy nodes. The test writes them to the file names the builder expects, builds with
scripts/build_registry_v1.py into a temporary folder and loads that folder. No network and no large file.
"""

from __future__ import annotations

import ast
import gzip
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import sys
import zipfile

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.registry import Registry

spec = importlib.util.spec_from_file_location("build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
builder = importlib.util.module_from_spec(spec)
sys.modules["build_registry_v1"] = builder
spec.loader.exec_module(builder)

FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan145_pinned_source_lines.txt"
CORE_EXTRACT = REPO_ROOT / "tests" / "fixtures" / "kan145_core_extract.txt"
CORE_EXPECTED = REPO_ROOT / "tests" / "fixtures" / "kan145_core_expected.jsonl"
HUMAN, MOUSE, RAT, ARA = "NCBITaxon:9606", "NCBITaxon:10090", "NCBITaxon:10116", "NCBITaxon:3702"
ZEBRAFISH, ECOLI, ECOLI_K12 = "NCBITaxon:7955", "NCBITaxon:562", "NCBITaxon:83333"
YEAST, YEAST_S288C, RATTUS = "NCBITaxon:4932", "NCBITaxon:559292", "NCBITaxon:10114"
XENOPUS_LAEVIS = "NCBITaxon:8355"
BY_SPECIES = ("each species' best candidate first, species in the order of the species list, then each species' "
              "second best, and so on")
WEAKER = "Weaker matches (prefix, substring) exist and were not searched."
TIE_A, TIE_B = "NCBITaxon:900001", "NCBITaxon:900002"
TSC2_H, TSC2_M, TSC2_R = "ENSG00000103197", "ENSMUSG00000002496", "ENSRNOG00000011375"
CES2_H = "ENSG00000172831"
CES2_RAT = {"ENSRNOG00000036571", "ENSRNOG00000011330", "ENSRNOG00000048039"}
FLC = "AT5G10140"
YEAST_NOTE = "NCBITaxon:559292 is the strain S288C; its genes sit under the species NCBITaxon:4932."
YEAST_LICENCE_NOTE = "Gene set imported by the test from a curated database; its own terms were not read."
OBO = "format-version: 1.2\ndata-version: test\n\n[Term]\nid: {id}\nname: {name}\n{extra}\n"


def _sections(path: Path = FIXTURE) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    cur = None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("## file: "):
            cur = line.split("## file: ", 1)[1].strip()
            out[cur] = []
        elif cur is not None and line:
            out[cur].append(line)
    return out


def _compara_rows(lines: list[str]) -> list[dict[str, str]]:
    header = lines[0].split("\t")
    return [dict(zip(header, ln.split("\t"))) for ln in lines[1:]]


def _gz(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _species_config() -> dict:
    ens = "https://ftp.example.org/release-116"
    def sp(key, taxon, name, ens_name, core, gtf, assembly="ASM", **extra):
        return {"key": key, "taxon": taxon, "scientific_name": name, "ensembl_name": ens_name, "core": core,
                "assembly": assembly, "release": "Ensembl 116", "provider": "ensembl", "gtf": f"{ens}/{gtf}", **extra}
    dumps = lambda d: {"urls": [f"{ens}/homologies/{d}/Compara.116.protein_default.homologies.tsv.gz",
                                f"{ens}/homologies/{d}/Compara.116.ncrna_default.homologies.tsv.gz"]}
    return {
        "ortholog_reference": "human",
        "taxonomy": {"url": "https://ftp.example.org/taxdmp_2026-12-01.zip"},
        "taxon_aliases": [{"taxon": YEAST_S288C, "species": "budding_yeast", "note": YEAST_NOTE}],
        "species": [
            sp("human", HUMAN, "Homo sapiens", "homo_sapiens", True, "Homo_sapiens.GRCh38.116.gtf.gz", "GRCh38",
               uniprot=f"{ens}/Homo_sapiens.GRCh38.116.uniprot.tsv.gz", ncbi_gene_info=f"{ens}/Homo_sapiens.gene_info.gz",
               ncbi_id_from=["Ensembl"], ncbi_nomenclature_xrefs=["HGNC"], orthologs=dumps("homo_sapiens")),
            sp("mouse", MOUSE, "Mus musculus", "mus_musculus", True, "Mus_musculus.GRCm39.116.gtf.gz", "GRCm39",
               uniprot=f"{ens}/Mus_musculus.GRCm39.116.uniprot.tsv.gz", ncbi_gene_info=f"{ens}/Mus_musculus.gene_info.gz",
               ncbi_id_from=["Ensembl"], ncbi_nomenclature_xrefs=["MGI"],
               orthologs={"file": "registry_v1_orthologs.tsv.gz", **dumps("mus_musculus")}),
            sp("rat", RAT, "Rattus norvegicus", "rattus_norvegicus", False, "Rattus_norvegicus.GRCr8.116.gtf.gz",
               uniprot=f"{ens}/Rattus_norvegicus.GRCr8.116.uniprot.tsv.gz",
               ncbi_gene_info=f"{ens}/Rattus_norvegicus.gene_info.gz", ncbi_id_from=["Ensembl"],
               ncbi_nomenclature_xrefs=["RGD"], orthologs=dumps("rattus_norvegicus")),
            sp("arabidopsis", ARA, "Arabidopsis thaliana", "arabidopsis_thaliana", False,
               "Arabidopsis_thaliana.TAIR10.63.gtf.gz", provider="ensembl_plants",
               ncbi_gene_info=f"{ens}/Arabidopsis_thaliana.gene_info.gz", ncbi_id_from="locus_tag"),
            sp("budding_yeast", YEAST, "Saccharomyces cerevisiae", "saccharomyces_cerevisiae", False,
               "Saccharomyces_cerevisiae.R64-1-1.63.gtf.gz", licence_note=YEAST_LICENCE_NOTE),
        ],
    }


def _write_sources(sources: Path, cfg: dict) -> None:
    sec = _sections()
    raw = sources / "raw"
    for name, lines in sec.items():
        if name.startswith("taxdmp"):
            continue
        _gz(raw / name, lines)
    ncrna_header = [sec["compara/homo_sapiens/Compara.116.protein_default.homologies.tsv.gz"][0]]
    for d in ("homo_sapiens", "mus_musculus", "rattus_norvegicus"):
        _gz(raw / "compara" / d / "Compara.116.ncrna_default.homologies.tsv.gz", ncrna_header)
    tie = [(900001, "Beta tie species"), (900002, "Alpha tie species")]  # synthetic: ID order against name order
    nodes = sec["taxdmp nodes.dmp"] + [f"{i}\t|\t1\t|\tspecies\t|\t\t|\t0\t|" for i, _ in tie]
    names = sec["taxdmp names.dmp"] + [f"{i}\t|\t{n}\t|\t\t|\tscientific name\t|" for i, n in tie] \
        + [f"{i}\t|\ttie species\t|\t\t|\tcommon name\t|" for i, _ in tie]
    with zipfile.ZipFile(raw / "taxdmp_2026-12-01.zip", "w") as z:
        z.writestr("nodes.dmp", "\n".join(nodes) + "\n")
        z.writestr("names.dmp", "\n".join(names) + "\n")
    onto = {"uberon-basic.obo": ("UBERON:0000001", "test organ", ""),
            "po.obo": ("PO:0025131", "plant anatomical entity", ""),
            "wbbt.obo": ("WBbt:0005745", "pseudocoelom", ""),
            "cl-basic.obo": ("CL:0000001", "test cell", ""),
            "mondo.obo": ("MONDO:0000001", "test disease", ""), "mp.obo": ("MP:0000001", "test phenotype", ""),
            "obi.obo": ("OBI:0000001", "test assay", "is_a: OBI:0000070"),
            "efo.obo": ("EFO:0000001", "test efo assay", "is_a: OBI:0000070")}
    for name, (tid, label, extra) in onto.items():
        (raw / name).write_text(OBO.format(id=tid, name=label, extra=extra), encoding="utf-8")
    with gzip.open(raw / "chebi.obo.gz", "wt", encoding="utf-8") as f:
        f.write(
            OBO.format(id="CHEBI:1", name="test chemical", extra="subset: 3:STAR")
            + "\n[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n"
            + "\n[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n"
        )
    log = {src["key"]: {"retrieved": "2026-12-02", "bytes": 1, "sha256": builder.sha256(builder._path(sources, src))}
           for src in builder.all_sources(cfg)}
    (sources / "downloads.json").write_text(json.dumps(log), encoding="utf-8")


@pytest.fixture(scope="module")
def built(tmp_path_factory) -> dict:
    tmp = tmp_path_factory.mktemp("kan145")
    cfg = _species_config()
    sources, out = tmp / "sources", tmp / "registry"
    _write_sources(sources, cfg)
    out.mkdir()
    builder.build(sources, cfg, out)
    shutil.copy2(REPO_ROOT / "registry" / "curated_synonyms.yaml", out / "curated_synonyms.yaml")
    return {"out": out, "cfg": cfg, "sources": sources, "tmp": tmp}


@pytest.fixture(scope="module")
def reg(built) -> Registry:
    return Registry.load(REPO_ROOT, data_dir=built["out"])


def _committed_gene(gene_id: str) -> dict:
    with gzip.open(REPO_ROOT / "registry" / "registry_v1_terms.jsonl.gz", "rt", encoding="utf-8") as f:
        for line in f:
            if f'"id":"{gene_id}"' in line:
                return json.loads(line)
    raise AssertionError(gene_id)


def test_rat_gene_by_symbol_with_taxon(reg: Registry) -> None:
    hits = reg.lookup("Tsc2", taxon=RAT)
    assert hits[0]["id"] == TSC2_R and hits[0]["taxon"] == RAT and hits[0]["type"] == "gene"
    assert all(h.get("taxon") in (None, RAT) for h in hits)
    syns = hits[0]["synonyms"]
    assert "tuberin" in syns and "RGD:3908" in syns and "NCBIGene:24855" in syns
    assert hits[0]["source"] == "Ensembl 116"
    assert "UniProt:O70631" in reg.get("ENSRNOG00000036571")["synonyms"]


def test_arabidopsis_gene_by_symbol_with_taxon(reg: Registry) -> None:
    hits = reg.lookup("FLC", taxon=ARA)
    assert hits[0]["id"] == FLC and hits[0]["taxon"] == ARA
    assert "FLOWERING LOCUS C" in hits[0]["synonyms"]
    assert reg.lookup("AT5G10140", taxon=ARA)[0]["id"] == FLC


def test_rat_to_human_ortholog_with_grade(reg: Registry) -> None:
    pinned = [r for r in _compara_rows(_sections()["compara/homo_sapiens/Compara.116.protein_default.homologies.tsv.gz"])
              if r["homology_gene_stable_id"] == TSC2_R]
    assert len(pinned) == 1
    rel = [r for r in reg.orthologs_of(TSC2_R) if "relation_type" in r]
    assert [r["target"] for r in rel] == [TSC2_H]
    r = rel[0]
    assert r["relation_type"] == "one2one" and r["cardinality"] == "1:1"
    assert r["ensembl_homology_type"] == pinned[0]["homology_type"] == "ortholog_one2one"
    assert r["is_high_confidence"] is True and r["goc_score"] == float(pinned[0]["goc_score"]) == 100.0
    assert r["wga_coverage"] == float(pinned[0]["wga_coverage"]) and r["member_type"] == "protein"
    assert r["subject"] == TSC2_R and r["object"] == TSC2_H and r["source"] == "Ensembl Compara"
    back = {x["target"]: x for x in reg.orthologs_of(TSC2_H) if "relation_type" in x}
    assert set(back) == {TSC2_R, TSC2_M} and back[TSC2_R]["subject"] == TSC2_R


def test_rat_one_to_many_is_labelled_from_each_side(reg: Registry) -> None:
    from_human = {x["target"]: x for x in reg.orthologs_of(CES2_H) if "relation_type" in x}
    assert set(from_human) == CES2_RAT
    assert {x["relation_type"] for x in from_human.values()} == {"one2many"}
    for gid in CES2_RAT:
        (rel,) = [x for x in reg.orthologs_of(gid) if "relation_type" in x]
        assert rel["relation_type"] == "many2one" and rel["target"] == CES2_H
        assert rel["is_high_confidence"] is False


def test_arbitrary_organism_resolves_by_taxonomy_id(reg: Registry) -> None:
    ecoli = reg.get(ECOLI)
    assert ecoli["type"] == "taxon" and ecoli["name"] == "Escherichia coli" and ecoli["rank"] == "species"
    assert {"E. coli", "Bacillus coli", "Escherichia/Shigella coli"} <= set(ecoli["synonyms"])
    assert not any("Migula" in s or "neotype" in s or s.startswith("bacterium") for s in ecoli["synonyms"])
    assert reg.exists(ECOLI, {"taxon"}) and reg.exists(ECOLI_K12, {"taxon"})
    assert reg.get(ECOLI_K12)["rank"] == "strain" and reg.get(ECOLI_K12)["name"] == "Escherichia coli K-12"
    assert [t["id"] for t in reg.lookup_taxon("e. coli")] == [ECOLI]
    assert reg.lookup_taxon("Escherichia coli K")[0]["id"] == ECOLI_K12
    assert reg.get("NCBITaxon:99999999") is None and not reg.exists("NCBITaxon:99999999")


def test_taxa_stay_out_of_term_search_and_iteration(reg: Registry) -> None:
    assert reg.lookup("Escherichia coli") == []
    assert ECOLI not in dict(reg.terms.items())
    assert ARA not in {tid for tid, _ in reg.terms.items()}
    assert reg.get(ARA)["name"] == "Arabidopsis thaliana" and "mouse-ear cress" in reg.get(ARA)["synonyms"]


def test_seed_taxon_keeps_seed_synonyms_and_gains_ncbi_ones(reg: Registry) -> None:
    mouse = reg.get(MOUSE)
    assert "C57BL/6J" in mouse["synonyms"] and "house mouse" in mouse["synonyms"] and mouse["name"] == "Mus musculus"


def test_species_without_gene_table(reg: Registry, capsys) -> None:
    zf = reg.get(ZEBRAFISH)
    assert zf["name"] == "Danio rerio" and "zebrafish" in zf["synonyms"]
    assert not reg.has_gene_table(ZEBRAFISH) and reg.has_gene_table(RAT) and reg.has_gene_table(ARA)
    assert reg.lookup("sox19a", taxon=ZEBRAFISH) == []
    err = capsys.readouterr().err
    assert "no gene table" in err and "Danio rerio" in err and "No registry term matches" in err
    assert reg.lookup("zzzznothing", taxon="NCBITaxon:99999999") == []
    assert "not an NCBI Taxonomy ID" in capsys.readouterr().err
    assert reg.lookup("zzzznothing", taxon=RAT) == []
    assert "no gene table" not in capsys.readouterr().err


def test_symbol_without_taxon_returns_every_species(reg: Registry) -> None:
    hits = reg.lookup("tsc2")
    assert [h["id"] for h in hits if h["type"] == "gene"] == [TSC2_H, TSC2_M, TSC2_R]
    assert {h["taxon"] for h in hits if h["type"] == "gene"} == {HUMAN, MOUSE, RAT}


def test_symbol_without_taxon_says_when_it_cuts_candidates(reg: Registry, capsys) -> None:
    hits = reg.lookup("tsc2", limit=2)
    err = capsys.readouterr().err
    assert [h["taxon"] for h in hits] == [HUMAN, MOUSE]
    assert hits.notices == [
        f"'tsc2' has more than 2 candidates; showing 2, {BY_SPECIES}. Found but not shown for: Rattus norvegicus. "
        "Raise limit or pass a taxon to see the rest."]
    assert err == hits.notices[0] + "\n"
    hits = reg.lookup("tsc2", taxon=RAT, limit=1)
    assert hits.notices == [] and capsys.readouterr().err == ""
    hits = reg.lookup("ens", limit=3)
    assert [h["taxon"] for h in hits] == [HUMAN, MOUSE, RAT]
    assert "more than 3 candidates" in hits.notices[0] and "Found but not shown" not in hits.notices[0]


def test_human_and_mouse_records_equal_the_committed_registry(reg: Registry, built) -> None:
    def normal(t: dict) -> dict:
        t = dict(t)
        t["synonyms"] = sorted(set(t["synonyms"]) | set(t.pop("ambiguous_synonyms", [])))
        return t

    for gid in (TSC2_H, TSC2_M, CES2_H):
        assert normal(reg.get(gid)) == normal(_committed_gene(gid)), gid
    committed = {}
    with gzip.open(REPO_ROOT / "registry" / "registry_v1_orthologs.tsv.gz", "rt", encoding="utf-8") as f:
        header = f.readline().rstrip("\n")
        for line in f:
            if line.startswith(f"{TSC2_M}\t"):
                committed[line.split("\t")[0]] = line.rstrip("\n")
    with gzip.open(built["out"] / "registry_v1_orthologs.tsv.gz", "rt", encoding="utf-8") as f:
        assert f.readline().rstrip("\n") == header
        mine = [line.rstrip("\n") for line in f]
    assert mine == list(committed.values())


def test_core_terms_hold_only_ontologies_and_core_genes(built) -> None:
    with gzip.open(built["out"] / "registry_v1_terms.jsonl.gz", "rt", encoding="utf-8") as f:
        terms = [json.loads(line) for line in f]
    assert {t["taxon"] for t in terms if t["type"] == "gene"} == {HUMAN, MOUSE}
    assert {t["type"] for t in terms} >= {"anatomy", "cell_type", "disease", "assay", "chemical", "phenotype", "gene"}
    with gzip.open(built["out"] / "species" / "rat.terms.jsonl.gz", "rt", encoding="utf-8") as f:
        assert {json.loads(line)["taxon"] for line in f} == {RAT}


def test_dropped_records_are_counted_and_written(built) -> None:
    with gzip.open(built["out"] / "registry_v1_exclusions.tsv.gz", "rt", encoding="utf-8") as f:
        rows = [line.rstrip("\n").split("\t") for line in f][1:]
    dropped = [r for r in rows if r[1] == "ENSG00000106346->ENSRNOG00000001059"]
    assert len(dropped) == 1 or [r for r in rows if r[1] == "ENSRNOG00000001059->ENSG00000106346"]
    assert any("not in the registry gene set" in r[2] for r in rows)
    manifest = yaml.safe_load((built["out"] / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    n = sum(v for k, v in manifest["exclusions"].items() if k.startswith("compara_protein_human: gene not in the registry"))
    assert n == 1
    assert manifest["species_files"]["rat"]["orthologs"]["relations"] == 4
    assert manifest["taxonomy"]["terms"] == 15


def test_build_fails_on_missing_or_corrupt_source(built, tmp_path: Path) -> None:
    cfg = built["cfg"]
    sources = tmp_path / "sources"
    shutil.copytree(built["sources"], sources)
    out = tmp_path / "out"
    out.mkdir()
    (sources / "raw" / "Rattus_norvegicus.GRCr8.116.gtf.gz").unlink()
    with pytest.raises(FileNotFoundError, match="Rattus_norvegicus"):
        builder.build(sources, cfg, out)
    (sources / "raw" / "Rattus_norvegicus.GRCr8.116.gtf.gz").write_bytes(b"not a gzip file")
    with pytest.raises(RuntimeError, match=r"Rattus_norvegicus.GRCr8.116.gtf.gz.*has sha256"):
        builder.build(sources, cfg, out)
    log = json.loads((sources / "downloads.json").read_text(encoding="utf-8"))
    del log["ensembl_gtf_rat"]["sha256"]
    (sources / "downloads.json").write_text(json.dumps(log), encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"Rattus_norvegicus.GRCr8.116.gtf.gz.*no recorded sha256"):
        builder.build(sources, cfg, out)
    pins = {"ensembl_gtf_rat": "0" * 64}
    with pytest.raises(RuntimeError, match=r"Rattus_norvegicus.GRCr8.116.gtf.gz.*the pinned manifest records"):
        builder.build(sources, cfg, out, pins=pins)


def test_build_fails_when_ncbi_gene_links_nothing_or_taxonomy_disagrees(built, tmp_path: Path) -> None:
    bad = json.loads(json.dumps(built["cfg"]))
    rat = next(s for s in bad["species"] if s["key"] == "rat")
    rat["ncbi_id_from"] = ["FLYBASE"]
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(RuntimeError, match="links no NCBI Gene record"):
        builder.build(built["sources"], bad, out)
    bad = json.loads(json.dumps(built["cfg"]))
    next(s for s in bad["species"] if s["key"] == "rat")["scientific_name"] = "Rattus rattus"
    with pytest.raises(RuntimeError, match="Rattus rattus"):
        builder.build(built["sources"], bad, out)


def test_loader_refuses_changed_or_missing_species_file(built, tmp_path: Path) -> None:
    for how in ("changed", "missing"):
        data = tmp_path / how
        shutil.copytree(built["out"], data)
        target = data / "species" / "rat.terms.jsonl.gz"
        if how == "changed":
            _gz(target, ['{"id":"X","type":"gene","taxon":"NCBITaxon:10116","name":"x","synonyms":[]}'])
            with pytest.raises(RuntimeError, match="sha256"):
                Registry.load(REPO_ROOT, data_dir=data)
        else:
            target.unlink()
            with pytest.raises(FileNotFoundError, match="rat.terms"):
                Registry.load(REPO_ROOT, data_dir=data)


def test_new_species_file_forces_a_reindex(built, tmp_path: Path) -> None:
    data = tmp_path / "data"
    shutil.copytree(built["out"], data)
    first = Registry.load(REPO_ROOT, data_dir=data)
    assert first.has_gene_table(RAT) and first.get(TSC2_R)
    manifest_path = data / "registry_v1_sources.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    del manifest["species_files"]["arabidopsis"]
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    second = Registry.load(REPO_ROOT, data_dir=data)
    assert not second.has_gene_table(ARA) and second.get(FLC) is None and second.has_gene_table(RAT)


def test_build_script_names_no_species_in_its_logic() -> None:
    tree = ast.parse((REPO_ROOT / "scripts" / "build_registry_v1.py").read_text(encoding="utf-8"))
    docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                  if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    words = ("mouse", "human", "rat", "zebrafish", "arabidopsis", "sapiens", "musculus")
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            low = node.value.lower()
            assert not any(w.lower() in low for w in words if w != "rat") and " rat " not in f" {low} ", node.value


def test_dump_of_another_species_does_not_override_a_pair_it_does_not_own(built, tmp_path: Path) -> None:
    sources = tmp_path / "sources"
    shutil.copytree(built["sources"], sources)
    rat_dump = sources / "raw" / "compara" / "rattus_norvegicus" / "Compara.116.protein_default.homologies.tsv.gz"
    with gzip.open(rat_dump, "rt", encoding="utf-8") as f:
        lines = f.read().splitlines()
    conflicting = ["ENSG00000103197", "ENSP00000219476", "homo_sapiens", "90", "ortholog_one2one", TSC2_M,
                   "ENSMUSP00000153869", "mus_musculus", "90", "NULL", "NULL", "0", "0.00", "0", "1"]
    _gz(rat_dump, [*lines, "\t".join(conflicting)])
    log = json.loads((sources / "downloads.json").read_text(encoding="utf-8"))
    log["compara_protein_rat"]["sha256"] = builder.sha256(rat_dump)
    (sources / "downloads.json").write_text(json.dumps(log), encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    builder.build(sources, built["cfg"], out)
    shutil.copy2(REPO_ROOT / "registry" / "curated_synonyms.yaml", out / "curated_synonyms.yaml")
    data = Registry.load(REPO_ROOT, data_dir=out)
    (rel,) = [r for r in data.orthologs_of(TSC2_M) if "relation_type" in r]
    assert rel["is_high_confidence"] is True and rel["goc_score"] == 100.0


@pytest.fixture(scope="module")
def default_reg() -> Registry:
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("A4B_TAXONOMY_DIR", raising=False)
        yield Registry.load(REPO_ROOT)


def test_default_registry_resolves_rat_and_arabidopsis_genes(default_reg: Registry) -> None:
    assert len(default_reg.gene_table_taxa()) == 15
    assert {HUMAN, MOUSE, RAT, ARA, ZEBRAFISH} <= set(default_reg.gene_table_taxa())

    rat_hits = default_reg.lookup("Tsc2", taxon=RAT)
    assert rat_hits[0]["id"] == TSC2_R and rat_hits[0]["taxon"] == RAT and rat_hits[0]["type"] == "gene"
    assert {"tuberin", "RGD:3908", "NCBIGene:24855"} <= set(rat_hits[0]["synonyms"])

    ara_hits = default_reg.lookup("FLC", taxon=ARA)
    assert ara_hits[0]["id"] == FLC and ara_hits[0]["taxon"] == ARA and ara_hits[0]["type"] == "gene"
    assert "FLOWERING LOCUS C" in ara_hits[0]["synonyms"]

    bare_hits = default_reg.lookup("Tsc2")
    assert {HUMAN, MOUSE, RAT} <= {h["taxon"] for h in bare_hits if h["type"] == "gene"}


def test_default_registry_returns_rat_to_human_ortholog_with_grade(default_reg: Registry) -> None:
    rel = [r for r in default_reg.orthologs_of(TSC2_R) if "relation_type" in r]
    assert [r["target"] for r in rel] == [TSC2_H]
    r = rel[0]
    assert r["relation_type"] == "one2one" and r["cardinality"] == "1:1"
    assert r["ensembl_homology_type"] == "ortholog_one2one" and r["member_type"] == "protein"
    assert r["is_high_confidence"] is True and r["goc_score"] == 100.0
    assert r["subject"] == TSC2_R and r["object"] == TSC2_H and r["source"] == "Ensembl Compara"
    back = {x["target"]: x for x in default_reg.orthologs_of(TSC2_H) if "relation_type" in x}
    assert {TSC2_M, TSC2_R} <= set(back)


def test_human_and_mouse_committed_files_match_exact_sha256() -> None:
    expected = {
        "registry_v1_terms.jsonl.gz": "dde0debe1f98a0f68817fc7c8bf6f5a20c660ee3ed3392a61448d35451248e97",
        "registry_v1_orthologs.tsv.gz": "9939909ee616bf13148feed687f4451c2875167e42732899c5b76d811f04b25c",
    }
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    for name, want in expected.items():
        got = hashlib.sha256((REPO_ROOT / "registry" / name).read_bytes()).hexdigest()
        assert got == want, name
    assert manifest["snapshot"]["sha256"] == expected["registry_v1_terms.jsonl.gz"]
    assert manifest["orthologs"]["sha256"] == expected["registry_v1_orthologs.tsv.gz"]


def test_optional_and_external_taxonomy_dir(built, tmp_path: Path, monkeypatch, capsys) -> None:
    no_tax = tmp_path / "no_tax"
    shutil.copytree(built["out"], no_tax, ignore=shutil.ignore_patterns("build"))
    tax_file = no_tax / "registry_v1_taxonomy.jsonl.gz"
    ext_tax = tmp_path / "ext_tax"
    ext_tax.mkdir()
    shutil.move(str(tax_file), str(ext_tax / tax_file.name))

    monkeypatch.delenv("A4B_TAXONOMY_DIR", raising=False)
    r_no_tax = Registry.load(REPO_ROOT, data_dir=no_tax)
    assert not r_no_tax.taxonomy_loaded()
    assert r_no_tax.lookup("Tsc2", taxon=RAT)[0]["id"] == TSC2_R
    assert r_no_tax.lookup("dnaA", taxon=ECOLI) == []
    err = capsys.readouterr().err
    assert "no gene table" in err and "NCBI Taxonomy is not loaded" in err

    r_ext = Registry.load(REPO_ROOT, data_dir=no_tax, taxonomy_dir=ext_tax)
    assert r_ext.taxonomy_loaded()
    assert r_ext.get(ECOLI)["name"] == "Escherichia coli"
    assert r_ext.lookup("dnaA", taxon=ECOLI) == []
    err = capsys.readouterr().err
    assert "no gene table" in err and "Escherichia coli" in err
    assert (no_tax / "build" / "registry_v1.sqlite").is_file()
    assert (no_tax / "build" / "registry_v1_with_taxonomy.sqlite").is_file()

    monkeypatch.setenv("A4B_TAXONOMY_DIR", str(ext_tax))
    r_env = Registry.load(REPO_ROOT, data_dir=no_tax)
    assert r_env.taxonomy_loaded() and r_env.get(ECOLI)["name"] == "Escherichia coli"

    empty_dir = tmp_path / "empty_tax"
    empty_dir.mkdir()
    with pytest.raises(FileNotFoundError, match="registry_v1_taxonomy.jsonl.gz"):
        Registry.load(REPO_ROOT, data_dir=no_tax, taxonomy_dir=empty_dir)

    bad_dir = tmp_path / "bad_tax"
    bad_dir.mkdir()
    _gz(bad_dir / tax_file.name, ['{"id":"NCBITaxon:1","type":"taxon","name":"root","rank":"no rank","synonyms":[]}'])
    with pytest.raises(RuntimeError, match="sha256"):
        Registry.load(REPO_ROOT, data_dir=no_tax, taxonomy_dir=bad_dir)


SPECIES_LIST = builder.load_species(REPO_ROOT / "registry" / "species.yaml")
LISTED_TEXT = ("Homo sapiens (NCBITaxon:9606), Mus musculus (NCBITaxon:10090), Rattus norvegicus (NCBITaxon:10116), "
               "Arabidopsis thaliana (NCBITaxon:3702), Saccharomyces cerevisiae (NCBITaxon:4932)")


@pytest.fixture(scope="module")
def no_tax(built, tmp_path_factory) -> Registry:
    data = tmp_path_factory.mktemp("no_tax") / "registry"
    shutil.copytree(built["out"], data, ignore=shutil.ignore_patterns("build", "registry_v1_taxonomy.jsonl.gz"))
    with pytest.MonkeyPatch.context() as mp:
        mp.delenv("A4B_TAXONOMY_DIR", raising=False)
        yield Registry.load(REPO_ROOT, data_dir=data)


def test_human_and_mouse_gene_records_equal_the_committed_snapshot(tmp_path: Path) -> None:
    """The extract holds closed sets of human and mouse genes (every gene sharing a name or synonym with one of
    them is in it), so the build's normalising and ambiguity rules give the records the committed snapshot has."""
    cfg = builder.load_species(REPO_ROOT / "registry" / "species.yaml")
    cfg["species"] = [sp for sp in cfg["species"] if sp["core"]]
    assert [sp["key"] for sp in cfg["species"]] == ["human", "mouse"]
    by_key = {src["key"]: src for src in builder.species_sources(cfg)}
    for name, lines in _sections(CORE_EXTRACT).items():
        _gz(tmp_path / "raw" / name, lines)
    meta = {k: {} for k in by_key}
    excl = builder.Exclusions()
    genes: dict[str, dict] = {}
    for sp in cfg["species"]:
        genes.update(builder.load_species_genes(tmp_path, sp, by_key, meta, excl))
    builder.mark_ambiguous(genes)
    built_lines = list(builder._term_lines(builder.gene_order(genes)))
    expected = CORE_EXPECTED.read_text(encoding="utf-8").splitlines(keepends=True)
    assert [json.loads(x)["id"] for x in built_lines] == [json.loads(x)["id"] for x in expected]
    for got, want in zip(built_lines, expected):
        assert got == want, json.loads(want)["id"]
    records = [json.loads(x) for x in expected]
    assert sum(1 for r in records if r.get("ambiguous_synonyms")) >= 40 and len(records) >= 50
    ids = {r["id"] for r in records}
    committed: dict[str, str] = {}
    with gzip.open(REPO_ROOT / "registry" / "registry_v1_terms.jsonl.gz", "rt", encoding="utf-8") as f:
        for line in f:
            gid = line[7:line.index('"', 7)]
            if gid in ids:
                committed[gid] = line
    assert [committed[r["id"]] for r in records] == expected


def test_species_taxa_file_lists_species_in_order_with_the_alias(built) -> None:
    with gzip.open(built["out"] / "registry_v1_species_taxa.jsonl.gz", "rt", encoding="utf-8") as f:
        records = [json.loads(line) for line in f]
    assert [r["id"] for r in records] == [HUMAN, MOUSE, RAT, ARA, YEAST, YEAST_S288C]
    alias = records[-1]
    assert alias["name"] == "Saccharomyces cerevisiae S288C" and alias["rank"] == "strain"
    assert alias["alias_of"] == YEAST and alias["note"] == YEAST_NOTE
    assert all("alias_of" not in r for r in records[:-1])
    manifest = yaml.safe_load((built["out"] / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    block = manifest["species_taxa"]
    assert block["terms"] == 6
    assert block["sha256"] == hashlib.sha256((built["out"] / block["file"]).read_bytes()).hexdigest()


def test_listed_species_resolve_without_the_taxonomy_file(no_tax: Registry) -> None:
    assert not no_tax.taxonomy_loaded()
    for taxon, name in ((HUMAN, "Homo sapiens"), (MOUSE, "Mus musculus"), (RAT, "Rattus norvegicus"),
                        (ARA, "Arabidopsis thaliana"), (YEAST, "Saccharomyces cerevisiae")):
        assert no_tax.exists(taxon, {"taxon"}) and no_tax.get(taxon)["name"] == name
        assert no_tax.has_gene_table(taxon) and no_tax.taxon_note(taxon) is None
    assert {"rat", "Norway rat", "brown rat"} <= set(no_tax.get(RAT)["synonyms"])
    assert {"baker's yeast", "brewer's yeast"} <= set(no_tax.get(YEAST)["synonyms"])
    assert no_tax.get(ECOLI) is None and not no_tax.exists(ECOLI, {"taxon"})
    assert no_tax.gene_table_taxa() == [HUMAN, MOUSE, RAT, ARA, YEAST]


def test_strain_alias_points_at_the_species_with_the_gene_table(no_tax: Registry, capsys) -> None:
    strain = no_tax.get(YEAST_S288C)
    assert strain["type"] == "taxon" and strain["alias_of"] == YEAST and no_tax.exists(YEAST_S288C, {"taxon"})
    assert no_tax.taxon_note(YEAST_S288C) == YEAST_NOTE
    hits = no_tax.lookup("SOR2", taxon=YEAST_S288C)
    assert hits[0]["id"] == "YDL246C" and hits[0]["taxon"] == YEAST
    assert hits.notices == [YEAST_NOTE]
    assert capsys.readouterr().err == YEAST_NOTE + "\n"


def test_unresolved_organism_says_the_taxonomy_is_not_loaded(no_tax: Registry, capsys) -> None:
    note = no_tax.taxon_note(ECOLI)
    assert note == (f"{ECOLI} does not resolve because NCBI Taxonomy is not loaded in this registry. Without it "
                    f"only these species resolve: {LISTED_TEXT}. Load the taxonomy file (taxonomy_dir or "
                    "A4B_TAXONOMY_DIR) to resolve any organism.")
    assert no_tax.taxon_note("ENSG00000103197") is None and no_tax.taxon_note(HUMAN) is None
    assert no_tax.lookup_taxon(ECOLI).notices == [note]
    hits = no_tax.lookup("dnaA", taxon=ECOLI)
    assert hits == [] and hits.notices[0] == (
        f"{ECOLI} has no gene table, so no gene of that species can be resolved; any result is a term with no "
        f"species. {note}")
    assert hits.notices[1].startswith("No registry term matches 'dnaA'")
    assert no_tax.lookup_taxon("escherichia").notices == [
        f"No organism matches 'escherichia'. NCBI Taxonomy is not loaded in this registry, so only these species "
        f"resolve: {LISTED_TEXT}."]
    capsys.readouterr()


def test_unknown_id_in_a_loaded_taxonomy_is_not_an_ncbi_id(reg: Registry) -> None:
    assert reg.taxon_note("NCBITaxon:99999999") == "NCBITaxon:99999999 is not an NCBI Taxonomy ID."
    assert reg.taxon_note(ECOLI) is None
    hits = reg.lookup("dnaA", taxon="NCBITaxon:99999999")
    assert hits.notices[0] == (
        f"NCBITaxon:99999999 has no gene table, so no gene of that species can be resolved; any result is a term "
        f"with no species. Species with gene tables: {LISTED_TEXT}. NCBITaxon:99999999 is not an NCBI Taxonomy ID.")


@pytest.mark.parametrize("bad", ["NCBITaxon:abc", "NCBITaxon:-1", "NCBITaxon:", "NCBITaxon:9606 ", "NCBITaxon:9606\n"])
def test_taxon_note_calls_a_malformed_id_malformed(reg: Registry, no_tax: Registry, bad: str) -> None:
    expected = f"{bad!r} is not written NCBITaxon:<digits>, so it cannot be an NCBI Taxonomy ID."
    assert reg.taxon_note(bad) == expected
    assert no_tax.taxon_note(bad) == expected
    assert "Load the taxonomy file" not in no_tax.taxon_note(bad)


@pytest.mark.parametrize("empty", ["", "   ", "\t\n"])
def test_empty_query_returns_nothing_and_says_so(reg: Registry, empty: str, capsys) -> None:
    hits = reg.lookup(empty)
    assert hits == [] and hits.notices == ["The query is empty, so no term was looked up."]
    assert capsys.readouterr().err == "The query is empty, so no term was looked up.\n"
    with_taxon = reg.lookup(empty, taxon=RAT)
    assert with_taxon == [] and with_taxon.notices == ["The query is empty, so no term was looked up."]
    assert capsys.readouterr().err == "The query is empty, so no term was looked up.\n"
    taxa = reg.lookup_taxon(empty)
    assert taxa == [] and taxa.notices == ["The query is empty, so no organism was looked up."]
    assert capsys.readouterr().err == "The query is empty, so no organism was looked up.\n"


def test_batch_scripts_parse_and_refuse_to_run_without_a_python() -> None:
    import subprocess
    script = REPO_ROOT / "scripts" / "build_taxonomy.sbatch"
    assert subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True).returncode == 0
    env = {"PATH": "/usr/bin:/bin"}
    run = subprocess.run(["bash", str(script), "sources", "out"], capture_output=True, text=True, env=env)
    assert run.returncode != 0 and "set A4B_PYTHON" in run.stderr


def test_taxon_prefix_search_counts_organisms_not_names(reg: Registry) -> None:
    assert [t["id"] for t in reg.lookup_taxon("escherich", limit=2)] == [ECOLI, "NCBITaxon:83333"]
    assert [t["id"] for t in reg.lookup_taxon("escherich", limit=1)] == [ECOLI]
    assert [t["id"] for t in reg.lookup_taxon("saccharo", limit=5)] == ["NCBITaxon:4932", "NCBITaxon:559292"]


def test_no_gene_table_is_reported_even_when_other_terms_match(reg: Registry) -> None:
    hits = reg.lookup("test", taxon=ECOLI)
    assert len(hits) > 0 and all("taxon" not in h for h in hits)
    assert hits.notices == [
        f"{ECOLI} (Escherichia coli) has no gene table, so no gene of that species can be resolved; any result "
        f"is a term with no species. Species with gene tables: {LISTED_TEXT}."]
    assert reg.lookup("test", taxon=RAT).notices == []


@pytest.mark.parametrize("bad", ["9606", "NCBITaxon:9606 ", " NCBITaxon:9606", "ncbitaxon:9606", "NCBITaxon:", "NCBITaxon:abc",
                                 "UBERON:0000001", "", "NCBITaxon:9606\n"])
def test_malformed_taxon_is_an_error(reg: Registry, bad: str) -> None:
    with pytest.raises(ValueError, match="taxon must be an NCBI Taxonomy ID written NCBITaxon:<digits>"):
        reg.lookup("Tsc2", taxon=bad)


def test_cli_refuses_a_malformed_taxon_and_takes_a_taxonomy_dir(tmp_path: Path, capsys, monkeypatch) -> None:
    from a4b.cli import main
    monkeypatch.delenv("A4B_TAXONOMY_DIR", raising=False)
    assert main(["lookup", "Tsc2", "--taxon", "9606"]) == 2
    assert "taxon must be an NCBI Taxonomy ID written NCBITaxon:<digits>, got '9606'" in capsys.readouterr().err
    assert main(["lookup-taxon", "rat"]) == 0
    assert [t["id"] for t in json.loads(capsys.readouterr().out)] == [RAT]
    (tmp_path / "empty").mkdir()
    with pytest.raises(FileNotFoundError, match="registry_v1_taxonomy.jsonl.gz"):
        main(["lookup-taxon", "rat", "--taxonomy-dir", str(tmp_path / "empty")])


def test_lookup_taxon_ranks_species_over_genus_and_ties_by_name(reg: Registry, no_tax: Registry) -> None:
    assert [t["id"] for t in reg.lookup_taxon("rat")] == [RAT, RATTUS]
    assert [t["id"] for t in no_tax.lookup_taxon("rat")] == [RAT]
    assert [t["id"] for t in reg.lookup_taxon("Rattus")] == [RATTUS, RAT]
    assert [t["id"] for t in reg.lookup_taxon("yeast")] == [YEAST, "NCBITaxon:12477", "NCBITaxon:32655"]
    assert [t["id"] for t in no_tax.lookup_taxon("yeast")] == [YEAST]
    assert [t["id"] for t in reg.lookup_taxon("tie species")] == [TIE_B, TIE_A]
    assert [t["id"] for t in reg.lookup_taxon("559292")] == [YEAST_S288C]
    assert [t["id"] for t in reg.lookup_taxon("562")] == [ECOLI]
    assert [t["id"] for t in reg.lookup_taxon(YEAST_S288C)] == [YEAST_S288C]
    assert [t["id"] for t in reg.lookup_taxon("saccharomyces cerevisiae")] == [YEAST, YEAST_S288C]


def test_ortholog_source_and_release_are_recorded_per_file(built, tmp_path: Path) -> None:
    cfg = json.loads(json.dumps(built["cfg"]))
    next(s for s in cfg["species"] if s["key"] == "rat")["orthologs"].update(source="Test Compara", release="Test 7")
    out = tmp_path / "out"
    out.mkdir()
    builder.build(built["sources"], cfg, out)
    shutil.copy2(REPO_ROOT / "registry" / "curated_synonyms.yaml", out / "curated_synonyms.yaml")
    manifest = yaml.safe_load((out / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    assert manifest["species_files"]["rat"]["orthologs"]["source"] == "Test Compara"
    assert manifest["orthologs"]["source"] == "Ensembl Compara" and manifest["orthologs"]["release"] == "Ensembl 116"
    data = Registry.load(REPO_ROOT, data_dir=out)
    (rat,) = [r for r in data.orthologs_of(TSC2_R) if "relation_type" in r]
    (mouse,) = [r for r in data.orthologs_of(TSC2_M) if "relation_type" in r]
    assert (rat["source"], rat["release"]) == ("Test Compara", "Test 7")
    assert (mouse["source"], mouse["release"]) == ("Ensembl Compara", "Ensembl 116")
    back = {r["target"]: r for r in data.orthologs_of(TSC2_H) if "relation_type" in r}
    assert back[TSC2_R]["release"] == "Test 7" and back[TSC2_M]["release"] == "Ensembl 116"


@pytest.mark.parametrize("name", ["registry_v1_orthologs.tsv.gz", "species/rat.orthologs.tsv.gz",
                                  "registry_v1_species_taxa.jsonl.gz"])
def test_loader_refuses_a_changed_ortholog_or_species_taxa_file(built, tmp_path: Path, name: str) -> None:
    data = tmp_path / "data"
    shutil.copytree(built["out"], data, ignore=shutil.ignore_patterns("build"))
    target = data / name
    with gzip.open(target, "rt", encoding="utf-8") as f:
        text = f.read()
    assert "ortholog_one2one" in text or name.endswith("taxa.jsonl.gz")
    changed = text.replace("ortholog_one2one", "ortholog_one2many", 1) if "ortholog" in name else \
        text.replace("Homo sapiens", "Homo sapien", 1)
    assert changed != text
    _gz(target, changed.rstrip("\n").split("\n"))
    with pytest.raises(RuntimeError, match=f"{Path(name).name} does not match the sha256"):
        Registry.load(REPO_ROOT, data_dir=data)


def test_taxonomy_can_be_built_alone_and_must_reproduce_the_pinned_file(built, tmp_path: Path) -> None:
    pinned = built["out"] / "registry_v1_sources.yaml"
    out = tmp_path / "taxonomy"
    builder.build_taxonomy(built["sources"], built["cfg"], out, pinned_manifest=pinned)
    for name in ("registry_v1_taxonomy.jsonl.gz", "registry_v1_species_taxa.jsonl.gz"):
        assert (out / name).read_bytes() == (built["out"] / name).read_bytes()
    manifest = yaml.safe_load(pinned.read_text(encoding="utf-8"))
    manifest["taxonomy"]["sha256"] = "0" * 64
    wrong = tmp_path / "wrong.yaml"
    wrong.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    with pytest.raises(RuntimeError, match="registry_v1_taxonomy.jsonl.gz has sha256"):
        builder.build_taxonomy(built["sources"], built["cfg"], tmp_path / "other", pinned_manifest=wrong)


def test_species_taxa_records_put_an_alias_after_the_species() -> None:
    cfg = {"species": [{"taxon": "NCBITaxon:1", "key": "a"}, {"taxon": "NCBITaxon:2", "key": "b"}],
           "taxon_aliases": [{"taxon": "NCBITaxon:3", "species": "b", "note": "three is two"}]}
    taxa = [{"id": f"NCBITaxon:{i}", "name": n, "synonyms": []} for i, n in ((1, "one"), (2, "two"), (3, "three"))]
    out = builder.species_taxa_records(cfg, taxa)
    assert [t["id"] for t in out] == ["NCBITaxon:1", "NCBITaxon:2", "NCBITaxon:3"]
    assert out[2]["alias_of"] == "NCBITaxon:2" and out[2]["note"] == "three is two" and "alias_of" not in out[1]
    cfg["taxon_aliases"][0]["taxon"] = "NCBITaxon:4"
    with pytest.raises(RuntimeError, match="NCBITaxon:4 is not in NCBI Taxonomy"):
        builder.species_taxa_records(cfg, taxa)


def test_licence_note_is_on_every_source_of_its_species(built) -> None:
    manifest = yaml.safe_load((built["out"] / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    yeast = [s for s in manifest["sources"] if s["key"].endswith("_budding_yeast")]
    assert yeast and all(s["licence_note"] == YEAST_LICENCE_NOTE for s in yeast)
    assert not any("licence_note" in s for s in manifest["sources"] if s["key"].endswith(("_rat", "_mouse", "_human")))
    cfg = json.loads(json.dumps(built["cfg"]))
    sp = next(s for s in cfg["species"] if s["key"] == "rat")
    sp["licence_note"] = "rat note"
    noted = {s["key"] for s in builder.species_sources(cfg) if s.get("licence_note") == "rat note"}
    assert noted == {"ensembl_gtf_rat", "ensembl_uniprot_rat", "ncbi_gene_info_rat", "compara_protein_rat",
                     "compara_ncrna_rat"}


LISTED_ALL = ", ".join(f"{sp['scientific_name']} ({sp['taxon']})" for sp in SPECIES_LIST["species"])
NOT_LOADED = (f"does not resolve because NCBI Taxonomy is not loaded in this registry. Without it only these species "
              f"resolve: {LISTED_ALL}. Load the taxonomy file (taxonomy_dir or A4B_TAXONOMY_DIR) to resolve any "
              "organism.")
COMMON_NAMES = {"NCBITaxon:9606": "human", "NCBITaxon:10090": "mouse", RAT: "rat", ZEBRAFISH: "zebrafish",
                ARA: "mouse-ear cress", "NCBITaxon:7227": "fruit fly", "NCBITaxon:6239": "worm", YEAST: "baker's yeast",
                "NCBITaxon:9823": "pig", "NCBITaxon:9544": "rhesus macaque", "NCBITaxon:9031": "chicken",
                "NCBITaxon:8364": "tropical clawed frog", "NCBITaxon:9615": "dog", "NCBITaxon:9913": "cow",
                "NCBITaxon:39947": "Japanese rice"}


def _taxa(hits) -> list[str | None]:
    return [h.get("taxon") for h in hits]


def test_every_listed_species_resolves_as_an_organism_on_a_default_load(default_reg: Registry) -> None:
    assert not default_reg.taxonomy_loaded()
    listed = [sp["taxon"] for sp in SPECIES_LIST["species"]]
    assert len(listed) == 15 and listed[:2] == [HUMAN, MOUSE]
    assert default_reg.gene_table_taxa() == listed
    assert set(COMMON_NAMES) == set(listed)
    for sp in SPECIES_LIST["species"]:
        rec = default_reg.get(sp["taxon"])
        assert default_reg.exists(sp["taxon"], {"taxon"}) and rec["name"] == sp["scientific_name"], sp["key"]
        assert COMMON_NAMES[sp["taxon"]] in rec["synonyms"], sp["key"]
        assert default_reg.taxon_note(sp["taxon"]) is None


def test_default_registry_reads_the_yeast_strain_as_the_species(default_reg: Registry, capsys) -> None:
    note = SPECIES_LIST["taxon_aliases"][0]["note"]
    assert YEAST_S288C == SPECIES_LIST["taxon_aliases"][0]["taxon"]
    assert default_reg.exists(YEAST_S288C, {"taxon"}) and default_reg.get(YEAST_S288C)["alias_of"] == YEAST
    assert default_reg.taxon_note(YEAST_S288C) == note
    assert note == ("NCBITaxon:559292 is the strain Saccharomyces cerevisiae S288C; the yeast gene table sits under "
                    "the species NCBITaxon:4932, so it is read as that species.")
    hits = default_reg.lookup("SOR2", taxon=YEAST_S288C)
    assert hits[0]["id"] == "YDL246C" and hits[0]["taxon"] == YEAST and hits.notices == [note]
    assert capsys.readouterr().err == note + "\n"


def test_default_registry_says_why_an_organism_does_not_resolve(default_reg: Registry, capsys) -> None:
    assert default_reg.get(ECOLI) is None
    assert default_reg.taxon_note(ECOLI) == f"{ECOLI} {NOT_LOADED}"
    assert default_reg.lookup_taxon(ECOLI).notices == [f"{ECOLI} {NOT_LOADED}"]
    hits = default_reg.lookup("dnaA", taxon=ECOLI)
    assert len(hits) > 0 and any(h["type"] == "disease" for h in hits)
    assert all(h.get("taxon") is None and h["type"] != "gene" for h in hits)
    assert hits.notices == [
        f"{ECOLI} has no gene table, so no gene of that species can be resolved; any result is "
        f"a term with no species. {ECOLI} {NOT_LOADED}",
        f"'dnaA' has more than 10 candidates with taxon {ECOLI} or no taxon; showing 10, best match level first. "
        "Raise limit to see the rest.",
    ]
    capsys.readouterr()


def test_tsc2_with_a_species_that_has_no_table_is_told_so_whatever_else_matches(default_reg: Registry) -> None:
    hits = default_reg.lookup("Tsc2", taxon=XENOPUS_LAEVIS)
    assert [h["id"] for h in hits[:3]] == ["MONDO:0013199", "MONDO:0010499", "MONDO:0011586"]
    assert all(h.get("taxon") is None and h["type"] != "gene" for h in hits)
    assert hits.notices == [f"{XENOPUS_LAEVIS} has no gene table, so no gene of that species can be resolved; any "
                            f"result is a term with no species. {XENOPUS_LAEVIS} {NOT_LOADED}"]


def test_no_species_results_come_in_a_fixed_species_order_with_a_notice_on_a_cut(default_reg: Registry) -> None:
    order = default_reg.gene_table_taxa()
    tsc2 = default_reg.lookup("Tsc2")
    assert _taxa(tsc2) == [order[i] for i in (0, 1, 2, 3, 5, 7, 8, 9, 10, 11)]
    assert tsc2[0]["id"] == TSC2_H and tsc2[1]["id"] == TSC2_M and tsc2[2]["id"] == TSC2_R
    assert tsc2.notices == [f"'Tsc2' has more than 10 candidates; showing 10, {BY_SPECIES}. Found but not shown for: "
                            f"Canis lupus familiaris, Bos taurus. {WEAKER} Raise limit or pass a taxon to see the rest."]
    tp53 = default_reg.lookup("TP53")
    assert _taxa(tp53) == [order[i] for i in (0, 1, 2, 3, 8, 9, 10, 11, 12, 13)]
    assert tp53.notices == [f"'TP53' has more than 10 candidates; showing 10, {BY_SPECIES}. {WEAKER} Raise limit or "
                            "pass a taxon to see the rest."]
    assert [h["name"] for h in tp53[:3]] == ["TP53", "Trp53", "Tp53"]
    akt1 = default_reg.lookup("Akt1")
    assert _taxa(akt1) == [order[i] for i in (0, 1, 2, 3, 4, 5, 8, 9, 10, 11)]
    assert akt1.notices == [f"'Akt1' has more than 10 candidates; showing 10, {BY_SPECIES}. Found but not shown for: "
                            f"Canis lupus familiaris, Bos taurus, Oryza sativa Japonica Group. {WEAKER} Raise limit or pass a taxon to see the rest."]
    assert _taxa(default_reg.lookup("Tsc2", limit=14))[-1] is None


def test_second_candidates_follow_one_candidate_per_species(default_reg: Registry) -> None:
    index = {t: i for i, t in enumerate(default_reg.gene_table_taxa())}
    hits = default_reg.lookup("tsc", limit=40)
    seen: dict[str | None, int] = {}
    keys = []
    for h in hits:
        t = h.get("taxon")
        keys.append((seen.get(t, 0), index.get(t, len(index))))
        seen[t] = seen.get(t, 0) + 1
    assert keys == sorted(keys) and len({t for t in _taxa(hits) if t}) > 5
    assert any(k[0] > 0 for k in keys) and "more than 40 candidates" in hits.notices[0]


def test_lookup_taxon_on_the_default_registry(default_reg: Registry) -> None:
    assert [t["id"] for t in default_reg.lookup_taxon("rat")] == [RAT]
    assert [t["id"] for t in default_reg.lookup_taxon("yeast")] == [YEAST]
    assert [t["id"] for t in default_reg.lookup_taxon("559292")] == [YEAST_S288C]


def test_ortholog_source_and_release_per_pair_in_the_committed_registry(default_reg: Registry) -> None:
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    blocks = {k: e["orthologs"] for k, e in manifest["species_files"].items() if e.get("orthologs")}
    assert len(blocks) == 13
    for key, block in blocks.items():
        want = ("Ensembl Genomes Pan Compara", "Ensembl Genomes 63") if key in ("arabidopsis", "rice") else \
            ("Ensembl Compara", "Ensembl 116")
        assert (block["source"], block["release"]) == want, key
    assert (manifest["orthologs"]["source"], manifest["orthologs"]["release"]) == ("Ensembl Compara", "Ensembl 116")
    with gzip.open(REPO_ROOT / "registry" / "species" / "arabidopsis.orthologs.tsv.gz", "rt", encoding="utf-8") as f:
        f.readline()
        ara_gene, human_gene = f.readline().split("\t")[:2]
    (pair,) = [r for r in default_reg.orthologs_of(ara_gene) if r["target"] == human_gene]
    assert (pair["source"], pair["release"]) == ("Ensembl Genomes Pan Compara", "Ensembl Genomes 63")
    back = [r for r in default_reg.orthologs_of(human_gene) if r["target"] == ara_gene]
    assert [(r["source"], r["release"]) for r in back] == [("Ensembl Genomes Pan Compara", "Ensembl Genomes 63")]
    rat = [r for r in default_reg.orthologs_of(TSC2_R) if "relation_type" in r]
    assert [(r["source"], r["release"]) for r in rat] == [("Ensembl Compara", "Ensembl 116")]


def test_committed_manifest_carries_the_licence_note_on_every_source_of_a_species() -> None:
    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    recorded = {s["key"]: s for s in manifest["sources"]}
    noted = {sp["key"] for sp in SPECIES_LIST["species"] if sp.get("licence_note")}
    assert noted == {"arabidopsis", "fruit_fly", "c_elegans", "budding_yeast", "rice"}
    sources = builder.species_sources(SPECIES_LIST)
    assert sum(1 for s in sources if s.get("licence_note")) == 22
    for src in sources:
        assert recorded[src["key"]].get("licence_note") == src.get("licence_note"), src["key"]
    for key in noted:
        assert {k for k in recorded if k.endswith("_" + key) and "licence_note" in recorded[k]} == \
            {k for k in recorded if k.endswith("_" + key)}
