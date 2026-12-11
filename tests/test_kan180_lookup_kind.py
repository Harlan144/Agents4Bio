"""KAN-180: `a4b lookup --kind` returns one term type, with the limit counted after the filter, and a phenotype whose
id format 0.2 refuses is marked in the JSON output.

The registry here is built in a temporary folder from invented terms only.
"""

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

from a4b import cli
from a4b.registry import Registry
from a4b.schema_v02 import id_pattern

FAKE_TAXON = "NCBITaxon:999999901"
MP_TERM, OTHER_PHENOTYPE, SEED_PHENOTYPE = "MP:9990001", "FAKEPHENO:0000001", "FAKEPHENO:0000002"
RETYPED = "MP:9990003"  # a phenotype in the v1 file that the seed holds as a disease
RENAMED = "MONDO:9990005"  # a disease the seed holds under another name than the v1 file
V1_TERMS = [
    *({"id": f"FAKEGENE{i}", "type": "gene", "taxon": FAKE_TAXON, "name": "FAKE_GLOW", "synonyms": []}
      for i in range(3)),
    {"id": "FAKEGENE3", "type": "gene", "taxon": FAKE_TAXON, "name": "FAKE_GLOW longer", "synonyms": []},
    *({"id": f"UBERON:999000{i}", "type": "anatomy", "name": f"FAKE_GLOW organ {i}", "synonyms": []} for i in range(3)),
    {"id": MP_TERM, "type": "phenotype", "name": "FAKE_dim FAKE_GLOW one", "synonyms": []},
    {"id": "MP:9990002", "type": "phenotype", "name": "FAKE_dim FAKE_GLOW two", "synonyms": []},
    {"id": OTHER_PHENOTYPE, "type": "phenotype", "name": "FAKE_dim FAKE_GLOW three", "synonyms": []},
    {"id": RETYPED, "type": "phenotype", "name": "FAKE_dim FAKE_GLOW one more", "synonyms": ["FAKE_v1_synonym"]},
    *({"id": f"MP:999001{i}", "type": "phenotype", "name": "FAKE_pool", "synonyms": []} for i in range(4)),
    {"id": "MONDO:9990003", "type": "disease", "name": "FAKE_v1", "synonyms": []},
    {"id": "MONDO:9990004", "type": "disease", "name": "FAKE_old", "synonyms": []},
    {"id": RENAMED, "type": "disease", "name": "FAKE_old extra", "synonyms": []},
    {"id": "CHEBI:99900001", "type": "chemical", "name": "FAKE_GLOW compound", "synonyms": []},
    {"id": "UBERON:9990009", "type": "anatomy", "name": "FAKE_GLOW compound gland", "synonyms": []},
    {"id": "MONDO:9990001", "type": "disease", "name": "FAKE_GLOW disease", "synonyms": []},
    {"id": "CL:9990001", "type": "cell_type", "name": "FAKE_GLOW cell", "synonyms": []},
    {"id": "OBI:9990001", "type": "assay", "name": "FAKE_GLOW assay", "synonyms": []},
]
SEED = {"registry_version": "FAKE_registry",
        "terms": [{"id": SEED_PHENOTYPE, "type": "phenotype", "name": "FAKE_GLOW span", "synonyms": []},
                  {"id": "MONDO:9990002", "type": "disease", "name": "FAKE_GLOW compound habit", "synonyms": []},
                  {"id": RETYPED, "type": "disease", "name": "FAKE_dim FAKE_GLOW one more", "synonyms": []},
                  *({"id": f"MP:999001{i}", "type": "disease", "name": "FAKE_pool", "synonyms": []} for i in range(3)),
                  {"id": RENAMED, "type": "disease", "name": "FAKE_renamed", "synonyms": []},
                  {"id": FAKE_TAXON, "type": "taxon", "name": "FAKE_species", "synonyms": []}]}
TERMS = {t["id"]: t for t in [*V1_TERMS, *SEED["terms"]] if t["type"] != "taxon"}
WEAKER = "Weaker matches"
TYPES = ["anatomy", "assay", "cell_type", "chemical", "disease", "gene", "phenotype"]


@pytest.fixture(scope="module")
def reg(tmp_path_factory) -> Registry:
    data = tmp_path_factory.mktemp("kan180") / "registry"
    data.mkdir()
    (data / "seed_terms.yaml").write_text(yaml.safe_dump(SEED), encoding="utf-8")
    taxon = {"id": FAKE_TAXON, "type": "taxon", "name": "FAKE_species", "rank": "species",
             "synonyms": ["FAKE_ncbi_syn"]}
    header = "\t".join(["fake_gene", "human_gene", "relation_type", "ensembl_homology_type", "member_type",
                        "is_high_confidence", "goc_score", "wga_coverage"])
    texts = {"terms.jsonl.gz": "".join(json.dumps(t) + "\n" for t in V1_TERMS),
             "taxa.jsonl.gz": json.dumps(taxon) + "\n",
             "orthologs.tsv.gz": header + "\n",
             "parents.tsv.gz": "child_id\tparent_id\trelation\n"}
    block = {}
    for name, text in texts.items():
        with gzip.open(data / name, "wt", encoding="utf-8") as f:
            f.write(text)
        block[name] = {"file": name, "sha256": hashlib.sha256((data / name).read_bytes()).hexdigest()}
    manifest = {"snapshot": block["terms.jsonl.gz"], "species_taxa": block["taxa.jsonl.gz"],
                "parents": {**block["parents.tsv.gz"], "relations": 0},
                "orthologs": {**block["orthologs.tsv.gz"], "taxon": FAKE_TAXON, "source": "FAKE_source",
                              "release": "FAKE_release", "relations": 0}}
    (data / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    return Registry.load(data.parent)


@pytest.fixture
def run(reg: Registry, monkeypatch, capsys):
    monkeypatch.setattr(cli.Registry, "load", classmethod(lambda cls, **kw: reg))

    def run(*argv: str) -> tuple[int, str, str]:
        rc = cli.main(["lookup", *argv])
        out = capsys.readouterr()
        return rc, out.out, out.err
    return run


def test_fixture_holds_the_expected_types(reg: Registry) -> None:
    assert reg.term_types() == TYPES


@pytest.mark.parametrize("kind", TYPES)
def test_kind_returns_only_that_type(run, kind: str) -> None:
    rc, out, _ = run("FAKE_GLOW", "--kind", kind, "--limit", "50")
    hits = json.loads(out)
    assert rc == 0
    assert {h["id"] for h in hits} == {tid for tid, t in TERMS.items()
                                       if t["type"] == kind and "FAKE_GLOW" in t["name"]}


def test_without_kind_every_type_is_returned(run) -> None:
    rc, out, _ = run("FAKE_GLOW", "--limit", "50")
    assert rc == 0
    assert {h["type"] for h in json.loads(out)} == set(TYPES)


def test_unknown_kind_is_a_usage_error_not_an_empty_result(run, reg: Registry) -> None:
    rc, out, err = run("FAKE_GLOW", "--kind", "FAKE_kind")
    assert rc == 2
    assert out == ""
    assert "FAKE_kind" in err and all(t in err for t in TYPES)
    with pytest.raises(ValueError, match="kind must be one of"):
        reg.lookup("FAKE_GLOW", kind="FAKE_kind")


def test_limit_applies_after_the_kind_filter(run) -> None:
    """Three genes match exactly and three anatomy terms by prefix; the v1 phenotypes match only as a substring. Cut
    at the limit before filtering, no phenotype would be left."""
    _, out, _ = run("FAKE_GLOW", "--limit", "2")
    assert "phenotype" not in {h["type"] for h in json.loads(out)}

    rc, out, err = run("FAKE_GLOW", "--kind", "phenotype", "--limit", "2")
    hits = json.loads(out)
    assert rc == 0
    assert [h["type"] for h in hits] == ["phenotype", "phenotype"]
    assert hits[0]["id"] == SEED_PHENOTYPE
    assert "more than 2 candidates" in err

    rc, out, _ = run("FAKE_dim", "--kind", "phenotype", "--limit", "3")
    assert len(json.loads(out)) == 3


def test_kind_with_taxon(run) -> None:
    rc, out, err = run("FAKE_GLOW", "--kind", "gene", "--taxon", FAKE_TAXON, "--limit", "3")
    assert rc == 0
    assert [h["id"] for h in json.loads(out)] == ["FAKEGENE0", "FAKEGENE1", "FAKEGENE2"]
    assert WEAKER in err

    rc, out, _ = run("FAKE_GLOW", "--kind", "anatomy", "--taxon", FAKE_TAXON, "--limit", "50")
    assert {h["type"] for h in json.loads(out)} == {"anatomy"}


def test_weaker_matches_of_another_type_are_not_announced(run) -> None:
    """The chemical matches exactly; the only prefix matches are an anatomy term in the v1 file and a disease in the
    seed."""
    for taxon in ([], ["--taxon", FAKE_TAXON]):
        rc, out, err = run("FAKE_GLOW compound", "--kind", "chemical", "--limit", "1", *taxon)
        assert [h["id"] for h in json.loads(out)] == ["CHEBI:99900001"]
        assert err == ""
        for kind in ("anatomy", "disease"):
            _, out, _ = run("FAKE_GLOW compound", "--kind", kind, *taxon)
            assert len(json.loads(out)) == 1
    _, _, err = run("FAKE_GLOW compound", "--limit", "1")
    assert WEAKER in err


def test_seed_type_wins_over_the_v1_type(run) -> None:
    _, out, _ = run("FAKE_dim", "--kind", "phenotype", "--limit", "3")
    assert RETYPED not in {h["id"] for h in json.loads(out)}
    _, out, _ = run("FAKE_v1_synonym", "--kind", "disease")
    assert [h["id"] for h in json.loads(out)] == [RETYPED]
    _, out, _ = run("FAKE_v1_synonym", "--kind", "phenotype")
    assert json.loads(out) == []
    _, out, err = run("FAKE_dim FAKE_GLOW one", "--kind", "phenotype", "--limit", "1")
    assert [h["id"] for h in json.loads(out)] == [MP_TERM]
    assert err == ""
    _, out, _ = run("FAKE_pool", "--kind", "phenotype", "--limit", "1")
    assert [h["id"] for h in json.loads(out)] == ["MP:9990013"]


def test_weaker_match_on_a_merged_v1_synonym_is_announced(run) -> None:
    """The only weaker match of the disease is the v1 synonym of the term the seed holds as a disease."""
    _, out, err = run("FAKE_v1", "--kind", "disease", "--limit", "1")
    assert [h["id"] for h in json.loads(out)] == ["MONDO:9990003"]
    assert WEAKER in err


def test_v1_name_the_seed_replaced_is_not_a_weaker_match(run, reg: Registry) -> None:
    assert reg.get(RENAMED)["name"] == "FAKE_renamed"
    _, out, err = run("FAKE_old", "--kind", "disease", "--limit", "1")
    assert [h["id"] for h in json.loads(out)] == ["MONDO:9990004"]
    assert err == ""


def test_without_kind_a_seed_taxon_is_not_found_by_its_taxonomy_synonym(run, reg: Registry) -> None:
    assert "FAKE_ncbi_syn" in reg.get(FAKE_TAXON)["synonyms"]
    rc, out, _ = run("FAKE_ncbi_syn")
    assert rc == 0
    assert json.loads(out) == []


def test_kind_taxon_is_refused(run, reg: Registry) -> None:
    assert reg.get(FAKE_TAXON)["type"] == "taxon"
    rc, out, err = run("FAKE_species", "--kind", "taxon")
    assert rc == 2
    assert out == ""
    assert "lookup-taxon" in err


def test_no_match_of_a_kind_names_the_kind(run) -> None:
    rc, out, err = run("FAKE_dim", "--kind", "gene")
    assert rc == 0
    assert json.loads(out) == []
    assert "of type gene" in err and "other types were not searched" in err


def test_phenotype_id_the_schema_refuses_is_marked(run, reg: Registry) -> None:
    schema = json.loads((REPO_ROOT / "schema" / "v0.4" / "claims.schema.json").read_text(encoding="utf-8"))
    patterns = [b["then"]["properties"]["id"]["pattern"] for b in schema["$defs"]["entity"]["allOf"]
                if b.get("if", {}).get("properties", {}).get("kind", {}).get("const") == "phenotype"]
    assert patterns == [id_pattern("phenotype")]

    _, out, _ = run("FAKE_GLOW", "--limit", "50")
    hits = {h["id"]: h for h in json.loads(out)}
    for tid in (OTHER_PHENOTYPE, SEED_PHENOTYPE):
        assert patterns[0] in hits[tid][cli.NOT_A_0_2_PHENOTYPE_ID]
    marked = {tid for tid, h in hits.items() if cli.NOT_A_0_2_PHENOTYPE_ID in h}
    assert marked == {OTHER_PHENOTYPE, SEED_PHENOTYPE}
    assert MP_TERM in hits
    assert cli.NOT_A_0_2_PHENOTYPE_ID not in reg.get(SEED_PHENOTYPE)


def test_id_pattern_reads_a_shared_block_and_refuses_a_kind_without_a_pattern() -> None:
    assert id_pattern("gene") == id_pattern("rna") == id_pattern("protein")
    for kind in ("gene_set", "other", "FAKE_kind"):
        with pytest.raises(KeyError, match="has no id pattern for kind"):
            id_pattern(kind)
