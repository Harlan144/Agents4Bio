"""KAN-307: registry intake (#157, #185, #189, #219) and cross-species transgenes (#191)."""

from __future__ import annotations

import copy
import gzip
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.claim_identity import claim_end  # noqa: E402
from a4b.compiler import dataset_ids_seen, normal_claim_rows  # noqa: E402
from a4b.map_postprocess import _canonicalize_node_key  # noqa: E402
from a4b.normaliser import read_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import check_registry_ids, validate_entry_docs  # noqa: E402
from a4b.server.node_ids import is_valid_node_id  # noqa: E402
from a4b.term_proposals import TermProposalError, validate_and_build_item, validate_candidate_curie  # noqa: E402

VALID_ENTRY_DIR = REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry"
RICE_TAXON = "NCBITaxon:39947"
RICE_SPECIES_ALIAS = "NCBITaxon:4530"
WORM_TAXON = "NCBITaxon:6239"
FLY_TAXON = "NCBITaxon:7227"
HUMAN_TAXON = "NCBITaxon:9606"
MOUSE_TAXON = "NCBITaxon:10090"
PLANT_LINEAGE_TAXON = "NCBITaxon:33090"
ARABIDOPSIS_TAXON = "NCBITaxon:3702"
BRASSICA_RAPA_TAXON = "NCBITaxon:3711"
TOMATO_TAXON = "NCBITaxon:4081"
CHIMP_TAXON = "NCBITaxon:9598"


@pytest.fixture(scope="module")
def reg(session_reg: Registry) -> Registry:
    return session_reg


def _valid_v04_entry() -> dict:
    docs = {
        name: yaml.safe_load((VALID_ENTRY_DIR / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims", "links")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    return docs


# ------------------------------------------------------------------ #157: Oryza sativa & Plant Ontology


def test_rice_gene_table_and_alias_resolve(reg: Registry) -> None:
    assert reg.has_gene_table(RICE_TAXON)
    assert RICE_TAXON in reg.gene_table_taxa()
    alias_rec = reg.get(RICE_SPECIES_ALIAS)
    assert alias_rec is not None and alias_rec.get("alias_of") == RICE_TAXON

    vipp1 = reg.get("Os01g0895100")
    assert vipp1 is not None and vipp1["type"] == "gene" and vipp1["taxon"] == RICE_TAXON
    assert vipp1["name"] == "VIPP1"
    assert reg.lookup("VIPP1", taxon=RICE_TAXON, kind="gene")[0]["id"] == "Os01g0895100"
    assert reg.lookup("OsVIPP1", taxon=RICE_TAXON, kind="gene")[0]["id"] == "Os01g0895100"

    alias_hits = reg.lookup("VIPP1", taxon=RICE_SPECIES_ALIAS, kind="gene")
    assert alias_hits[0]["id"] == "Os01g0895100"
    assert any("NCBITaxon:39947" in n for n in alias_hits.notices)

    manifest = yaml.safe_load((REPO_ROOT / "registry" / "registry_v1_sources.yaml").read_text(encoding="utf-8"))
    by_key = {s["key"]: s for s in manifest["sources"]}
    for key in ("ensembl_gtf_rice", "ensembl_uniprot_rice", "ncbi_gene_info_rice", "compara_protein_rice"):
        assert by_key[key]["licence_layer"] == "open_core"
        assert by_key[key]["licence_checked"] == "2026-12-12"
        note = by_key[key].get("licence_note", "")
        assert "RAP-DB" in note and "All Rights Reserved" in note and "Ensembl Plants" in note


def test_plant_ontology_anatomy_and_curie_scoping(reg: Registry) -> None:
    for tid, label in (("PO:0025034", "leaf"), ("PO:0009005", "root"), ("PO:0009000", "pulvinus")):
        rec = reg.get(tid)
        assert rec is not None and rec["type"] == "anatomy" and rec["name"] == label
        assert rec.get("taxon") == PLANT_LINEAGE_TAXON
        assert is_valid_node_id(f"anatomy:{tid}")
    # Plant Ontology developmental stages outside PO:0025131 are excluded
    assert reg.get("PO:0009012") is None

    # Animal lookups never return PO terms (not first, not at all), while plant lookups rank PO first
    for word, expected_animal in (("cortex", "UBERON:0001851"), ("root", "UBERON:0000329"), ("bud", "UBERON:0001048")):
        mouse_hits = reg.lookup(word, taxon=MOUSE_TAXON, kind="anatomy", limit=5)
        assert mouse_hits[0]["id"] == expected_animal
        assert all(not h["id"].startswith("PO:") for h in mouse_hits)
        human_hits = reg.lookup(word, taxon=HUMAN_TAXON, kind="anatomy", limit=5)
        assert human_hits[0]["id"] == expected_animal
        assert all(not h["id"].startswith("PO:") for h in human_hits)
    assert reg.lookup("cortex", taxon=ARABIDOPSIS_TAXON, kind="anatomy")[0]["id"] == "PO:0005708"
    assert reg.lookup("cortex", taxon=RICE_TAXON, kind="anatomy")[0]["id"] == "PO:0005708"
    assert reg.lookup("leaf", taxon=RICE_SPECIES_ALIAS, kind="anatomy")[0]["id"] == "PO:0025034"
    assert reg.lookup("leaf", taxon=TOMATO_TAXON, kind="anatomy")[0]["id"] == "PO:0025034"

    assert validate_candidate_curie("PO:0025034", "anatomy", reg=reg) == "PO:0025034"
    assert validate_candidate_curie("PO:0025034", "anatomy", reg=reg, taxon=RICE_TAXON) == "PO:0025034"
    assert validate_candidate_curie("PO:0009005", "anatomy", reg=reg, taxon=RICE_SPECIES_ALIAS) == "PO:0009005"
    assert validate_candidate_curie("PO:0009005", "anatomy", reg=reg, taxon=TOMATO_TAXON) == "PO:0009005"
    assert validate_candidate_curie("ENSRNA049440515", "gene") == "ENSRNA049440515"
    assert validate_candidate_curie("EPlORYSAT000373608", "gene") == "EPlORYSAT000373608"
    with pytest.raises(TermProposalError):
        validate_candidate_curie("PO:0025034", "chemical", reg=reg)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("PO:0025034", "anatomy", reg=reg, taxon=HUMAN_TAXON)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("PO:0025034", "anatomy", reg=reg, taxon=CHIMP_TAXON)
    with pytest.raises(TermProposalError, match="scoped to plant anatomy"):
        validate_and_build_item(
            reg=reg,
            pmcid="PMC9100001",
            kind="anatomy",
            label="cortex",
            candidate_curie="PO:0005708",
            taxon=HUMAN_TAXON,
            reason="Plant cortex should be rejected in human proposal.",
            access_status="open_access_reuse",
        )
    with pytest.raises(TermProposalError, match="scoped to Caenorhabditis elegans"):
        validate_and_build_item(
            reg=reg,
            pmcid="PMC9100002",
            kind="anatomy",
            label="vulva",
            candidate_curie="WBbt:0006748",
            taxon=HUMAN_TAXON,
            reason="Worm vulva should be rejected in human proposal.",
            access_status="open_access_reuse",
        )

    entry = _valid_v04_entry()
    entry["experiments"]["contexts"][3]["taxon"] = RICE_TAXON
    entry["experiments"]["contexts"][3]["anatomy"] = [
        {"kind": "anatomy", "id": "PO:0025034", "label": "mature leaf"},
        {"kind": "anatomy", "id": "PO:0009005", "label": "seedling root"},
        {"kind": "anatomy", "id": "PO:0009000", "label": "leaf pulvinus of the stem"},
    ]
    entry["claims"]["claims"][14]["object"] = {
        "kind": "rna",
        "id": "Os01g0895100",
        "label": "OsVIPP1",
    }
    assert validate_entry_docs(entry, reg=reg) == []

    # Context taxon alias (4530 -> 39947) also resolves rice genes and PO terms cleanly
    alias_entry = copy.deepcopy(entry)
    alias_entry["experiments"]["contexts"][3]["taxon"] = RICE_SPECIES_ALIAS
    assert validate_entry_docs(alias_entry, reg=reg) == []

    # Species-scoped anatomy (PO and WBbt) is refused in human, mouse, and graft contexts
    for bad_id, bad_lbl in (("PO:0005708", "cortex"), ("WBbt:0006748", "vulva")):
        bad_mouse = _valid_v04_entry()
        bad_mouse["experiments"]["contexts"][0]["anatomy"] = [{"kind": "anatomy", "id": bad_id, "label": bad_lbl}]
        assert any(bad_id in e for e in validate_entry_docs(bad_mouse, reg=reg)), (bad_id, "mouse ctx")

        bad_human = _valid_v04_entry()
        bad_human["experiments"]["contexts"][1]["anatomy"] = [{"kind": "anatomy", "id": bad_id, "label": bad_lbl}]
        assert any(bad_id in e for e in validate_entry_docs(bad_human, reg=reg)), (bad_id, "human ctx")

        bad_site = _valid_v04_entry()
        bad_site["experiments"]["models"][0]["delivery"]["site"] = [{"kind": "anatomy", "id": bad_id, "label": bad_lbl}]
        assert any(bad_id in e for e in validate_entry_docs(bad_site, reg=reg)), (bad_id, "model site")

        bad_claim = _valid_v04_entry()
        bad_claim["claims"]["claims"][1]["object"] = {"kind": "anatomy", "id": bad_id, "label": bad_lbl}
        assert any(bad_id in e for e in validate_entry_docs(bad_claim, reg=reg)), (bad_id, "claim")

    # Schema refuses PO/WBbt IDs on kind='gene'
    bad_kind = _valid_v04_entry()
    bad_kind["claims"]["claims"][1]["object"] = {"kind": "gene", "id": "PO:0025034", "label": "leaf"}
    errs_kind = validate_entry_docs(bad_kind, reg=reg)
    assert any("gene, rna and protein take a registry gene identifier" in e for e in errs_kind), errs_kind


# ------------------------------------------------------------------ #185: WormBase Anatomy (WBbt)


def test_wbbt_anatomy_imported_and_taxon_scoped(reg: Registry) -> None:
    pseudo = reg.get("WBbt:0005745")
    vulva = reg.get("WBbt:0006748")
    assert pseudo is not None and pseudo["type"] == "anatomy" and pseudo["name"] == "pseudocoelom"
    assert pseudo.get("taxon") == WORM_TAXON
    assert vulva is not None and vulva["type"] == "anatomy" and vulva["name"] == "vulva"
    assert vulva.get("taxon") == WORM_TAXON
    assert is_valid_node_id("anatomy:WBbt:0005745")
    assert is_valid_node_id("anatomy:WBbt:0006748")

    # C. elegans anatomy lookup puts WBbt:0006748 ahead of mammalian UBERON:0000997,
    # while human lookup filters WBbt out completely.
    worm_hits = reg.lookup("vulva", taxon=WORM_TAXON, kind="anatomy")
    assert worm_hits[0]["id"] == "WBbt:0006748"
    human_hits = reg.lookup("vulva", taxon=HUMAN_TAXON, kind="anatomy")
    assert human_hits[0]["id"] == "UBERON:0000997"
    assert all(not h["id"].startswith("WBbt:") for h in human_hits)
    assert reg.lookup("pseudocoelom", taxon=WORM_TAXON, kind="anatomy")[0]["id"] == "WBbt:0005745"

    assert validate_candidate_curie("WBbt:0005745", "anatomy", reg=reg, taxon=WORM_TAXON) == "WBbt:0005745"
    assert validate_candidate_curie("WBbt:0006748", "anatomy", reg=reg) == "WBbt:0006748"
    with pytest.raises(TermProposalError):
        validate_candidate_curie("WBbt:0006748", "phenotype", reg=reg, taxon=WORM_TAXON)
    with pytest.raises(TermProposalError):
        validate_candidate_curie("WBbt:0006748", "anatomy", reg=reg, taxon=HUMAN_TAXON)

    entry = _valid_v04_entry()
    entry["experiments"]["contexts"].append({
        "context_id": "ctx_worm",
        "taxon": WORM_TAXON,
        "anatomy": [
            {"kind": "anatomy", "id": "WBbt:0005745", "label": "pseudocoelomic region"},
            {"kind": "anatomy", "id": "WBbt:0006748", "label": "nematode vulva"},
        ],
        "cell_type": [],
        "model_system": "animal_in_vivo",
        "sex": "hermaphrodite",
        "age_or_stage": "adult",
    })
    assert validate_entry_docs(entry, reg=reg) == []


# ------------------------------------------------------------------ #189 & #219: ChEBI 2-star inclusions


def test_chebi_genipin_and_ver155008_resolve(reg: Registry) -> None:
    genipin = reg.get("CHEBI:5298")
    assert genipin is not None and genipin["type"] == "chemical"
    assert genipin["name"].lower() == "genipin"
    assert reg.lookup("genipin", kind="chemical")[0]["id"] == "CHEBI:5298"

    ver = reg.get("CHEBI:95010")
    assert ver is not None and ver["type"] == "chemical"
    assert {"VER155008", "VER-155008", "VER 155008"} <= set(ver.get("synonyms", []))
    for query in ("CHEBI:95010", "VER155008", "VER-155008", "VER 155008"):
        hits = reg.lookup(query, kind="chemical")
        assert hits[0]["id"] == "CHEBI:95010", query


# ------------------------------------------------------------------ #191: Cross-species transgenes


def _transgene_fly_entry() -> dict:
    entry = _valid_v04_entry()
    entry["paper"]["paper_id"] = "PMC13613154"
    entry["paper"]["pmcid"] = "PMC13613154"
    for key in ("experiments", "claims", "links"):
        entry[key]["paper_id"] = "PMC13613154"
    entry["experiments"]["models"] = [
        {
            "model_id": "m_snca",
            "taxon": FLY_TAXON,
            "perturbations": [
                {
                    "action": "overexpression",
                    "entity": {
                        "kind": "gene",
                        "id": "ENSG00000145335",
                        "label": "SNCA",
                        "taxon": HUMAN_TAXON,
                    },
                }
            ],
            "delivery": {
                "mode": "conditional",
                "driver": {
                    "label": "elav-GAL4",
                    "cell_type": [{"kind": "cell_type", "id": "CL:0000540", "label": "neuron"}],
                },
            },
            "models_disease": [],
        }
    ]
    entry["experiments"]["contexts"] = [
        {
            "context_id": "ctx_fly",
            "model_id": "m_snca",
            "taxon": FLY_TAXON,
            "anatomy": [],
            "cell_type": [{"kind": "cell_type", "id": "CL:0000540", "label": "neuron"}],
            "model_system": "animal_in_vivo",
            "sex": "mixed",
            "age_or_stage": "adult",
        }
    ]
    entry["experiments"]["experiments"] = [
        {
            "experiment_id": "e_fly",
            "locator": "Figure 1A",
            "assay": "UNRESOLVED:sleep monitoring assay",
            "design": "controlled_laboratory_experiment",
            "context_id": "ctx_fly",
            "variable": {
                "action": "treatment",
                "entity": {"kind": "chemical", "id": "CHEBI:5298", "label": "genipin"},
                "dose": {"value": 2, "unit": "mM"},
                "delivery": {"mode": "in_culture"},
            },
            "reported_n": 30,
            "reported_unit": "animal",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None},
        }
    ]
    entry["claims"]["claims"] = [
        {
            "claim_id": "PMC13613154.c01",
            "subject": {
                "action": "overexpression",
                "entity": {
                    "kind": "gene",
                    "id": "ENSG00000145335",
                    "label": "SNCA",
                    "taxon": HUMAN_TAXON,
                },
            },
            "predicate": "decreases",
            "object": {"kind": "phenotype", "label": "sleep duration"},
            "direction": "decrease",
            "context_id": "ctx_fly",
            "claim_type": "qualitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "significance": "significant",
            "comparison": {"type": "two_group", "comparator": {"label": "UAS-SNCA control"}},
            "backed_by": ["e_fly"],
            "rests_on": "both",
            "locator": {
                "section": "Results",
                "figure_or_table": "Figure 1A",
                "quote": "Neuronal expression of human alpha-synuclein decreased sleep in Drosophila.",
            },
        }
    ]
    entry["links"]["links"] = []
    return entry


def test_cross_species_human_transgene_in_fly_passes_and_preserves_taxon(
    reg: Registry, tmp_path: Path
) -> None:
    entry = _transgene_fly_entry()
    assert validate_entry_docs(entry, reg=reg) == []

    # claim_identity and compiler preserve participant taxon cleanly
    subj = entry["claims"]["claims"][0]["subject"]
    end_rep = json.loads(claim_end(subj, "perturbation:overexpression gene:ENSG00000145335"))
    assert end_rep["entity"]["taxon"] == HUMAN_TAXON
    end_blind = json.loads(
        claim_end(subj, "perturbation:overexpression gene:ENSG00000145335", strip_non_form_qualifiers=True)
    )
    assert "taxon" not in end_blind["entity"]
    entry_dir = tmp_path / "PMC13613154"
    entry_dir.mkdir()
    for name in ("paper", "experiments", "claims", "links"):
        (entry_dir / f"{name}.yaml").write_text(yaml.safe_dump(entry[name], sort_keys=False), encoding="utf-8")
    norm = read_entry(entry_dir, reg, REPO_ROOT)
    rows = normal_claim_rows(norm, dataset_ids_seen([norm])[norm["paper_id"]])
    assert len(rows) == 1
    assert json.loads(rows[0]["subject_json"])["entity"]["taxon"] == HUMAN_TAXON


def test_omitted_or_mismatched_or_invalid_transgene_taxon_fails(reg: Registry) -> None:
    # 1. Omitted entity.taxon inside NCBITaxon:7227 fly context/model fails with taxon mismatch
    omitted = _transgene_fly_entry()
    del omitted["experiments"]["models"][0]["perturbations"][0]["entity"]["taxon"]
    del omitted["claims"]["claims"][0]["subject"]["entity"]["taxon"]
    errs_omitted = validate_entry_docs(omitted, reg=reg)
    assert len(errs_omitted) == 2
    assert all("NCBITaxon:9606" in e and "NCBITaxon:7227" in e for e in errs_omitted), errs_omitted

    # 2. Wrong explicit entity.taxon fails against the gene's taxon
    wrong = _transgene_fly_entry()
    wrong["claims"]["claims"][0]["subject"]["entity"]["taxon"] = "NCBITaxon:10090"
    errs_wrong = validate_entry_docs(wrong, reg=reg)
    assert any(
        "claims.yaml: $.claims[0].subject.entity.id" in e and "NCBITaxon:9606" in e and "NCBITaxon:10090" in e
        for e in errs_wrong
    ), errs_wrong

    # 3. Malformed entity.taxon fails
    bad_fmt = _transgene_fly_entry()
    bad_fmt["claims"]["claims"][0]["subject"]["entity"]["taxon"] = "human"
    errs_bad_fmt = validate_entry_docs(bad_fmt, reg=reg)
    assert any("$.claims[0].subject.entity.taxon" in e for e in errs_bad_fmt), errs_bad_fmt

    # 4. Non-existent NCBITaxon ID fails (no gene table without taxonomy, or invalid NCBI ID with taxonomy)
    bad_id = _transgene_fly_entry()
    bad_id["claims"]["claims"][0]["subject"]["entity"]["taxon"] = "NCBITaxon:99999999"
    errs_bad_id = validate_entry_docs(bad_id, reg=reg)
    assert any("NCBITaxon:99999999" in e for e in errs_bad_id), errs_bad_id


def test_kan144_cross_species_transgene_in_hosted_and_non_hosted_contexts(reg: Registry) -> None:
    # Hosted context allows an explicit foreign-species gene taxon
    hosted = _valid_v04_entry()
    hosted["claims"]["claims"][12]["object"] = {
        "kind": "gene",
        "id": "ENSG00000141510",
        "label": "TP53",
        "taxon": HUMAN_TAXON,
    }
    assert validate_entry_docs(hosted, reg=reg) == []

    # Non-hosted contexts refuse foreign-species genes even when entity.taxon is supplied
    non_hosted = _valid_v04_entry()
    non_hosted["claims"]["claims"][1]["object"] = {
        "kind": "gene",
        "id": "ENSMUSG00000002496",
        "label": "Tsc2",
        "taxon": MOUSE_TAXON,
    }
    errs = validate_entry_docs(non_hosted, reg=reg)
    assert len(errs) == 1 and "NCBITaxon:10090" in errs[0] and "NCBITaxon:9606" in errs[0], errs

    # Probe 01b: non-hosted mouse context refuses human SNCA protein when no transgene was introduced
    mouse_plain = _valid_v04_entry()
    ctxs = {c["context_id"]: c for c in mouse_plain["experiments"]["contexts"]}
    mouse_claim = next(
        c for c in mouse_plain["claims"]["claims"]
        if not ctxs[c["context_id"]].get("host_taxon")
        and ctxs[c["context_id"]].get("taxon") == MOUSE_TAXON
        and isinstance(c.get("object"), dict)
        and "kind" in c["object"]
    )
    mouse_claim["object"] = {
        "kind": "protein",
        "id": "ENSG00000145335",
        "label": "SNCA",
        "taxon": HUMAN_TAXON,
    }
    assert validate_entry_docs(mouse_plain, reg=reg), "foreign protein in plain mouse context must be refused"

    # Follow-up F3: id-less gene with unknown taxon in a non-hosted context is refused
    idless_bad = _valid_v04_entry()
    idless_bad["claims"]["claims"][1]["object"] = {
        "kind": "gene",
        "label": "Tsc2",
        "taxon": "NCBITaxon:99999999",
    }
    assert any("NCBITaxon:99999999" in e for e in validate_entry_docs(idless_bad, reg=reg))


def test_transgene_override_scoping_aliases_and_checks(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. Alias taxon (NCBITaxon:4530 -> 39947) on a rice overexpression transgene in fly passes
    rice_fly = _transgene_fly_entry()
    rice_ent = {"kind": "gene", "id": "Os01g0895100", "label": "VIPP1", "taxon": RICE_SPECIES_ALIAS}
    rice_fly["experiments"]["models"][0]["perturbations"][0]["entity"] = copy.deepcopy(rice_ent)
    rice_fly["claims"]["claims"][0]["subject"]["entity"] = copy.deepcopy(rice_ent)
    assert validate_entry_docs(rice_fly, reg=reg) == []

    # 2. Transgene introduced via experiment.variable passes and allows downstream protein readout
    var_entry = _transgene_fly_entry()
    var_entry["experiments"]["models"] = []
    del var_entry["experiments"]["contexts"][0]["model_id"]
    var_entry["experiments"]["experiments"][0]["variable"] = {
        "action": "overexpression",
        "entity": {"kind": "gene", "id": "ENSG00000145335", "label": "SNCA", "taxon": HUMAN_TAXON},
        "delivery": {"mode": "systemic"},
    }
    var_entry["claims"]["claims"].append({
        **copy.deepcopy(var_entry["claims"]["claims"][0]),
        "claim_id": "PMC13613154.c02",
        "subject": {"kind": "protein", "id": "ENSG00000145335", "label": "alpha-synuclein", "taxon": HUMAN_TAXON},
        "predicate": "positively_associated_with",
        "direction": "increase",
        "asserted_strength": "associational",
    })
    assert validate_entry_docs(var_entry, reg=reg) == []

    # 3. Same-species non-introduced gene (TP53) in the SNCA-transgenic fly context is refused
    unintroduced_same_tx = _transgene_fly_entry()
    unintroduced_same_tx["claims"]["claims"][0]["subject"]["entity"] = {
        "kind": "gene",
        "id": "ENSG00000141510",
        "label": "TP53",
        "taxon": HUMAN_TAXON,
    }
    assert validate_entry_docs(unintroduced_same_tx, reg=reg)

    # 4. Non-overexpression perturbation (knockout) cannot introduce a foreign-species gene
    ko_foreign = _transgene_fly_entry()
    ko_foreign["experiments"]["models"][0]["perturbations"][0]["action"] = "knockout"
    ko_foreign["claims"]["claims"][0]["subject"]["action"] = "knockout"
    assert validate_entry_docs(ko_foreign, reg=reg)

    # 5. Direct check_registry_ids calls on id-less hosted genes exercise format, existence, and error checks
    bad_fmt = _valid_v04_entry()
    bad_fmt["claims"]["claims"][12]["object"] = {"kind": "gene", "label": "TP53", "taxon": "human"}
    assert any("human" in e for e in check_registry_ids(bad_fmt, reg, "entry"))

    oq_unknown = _valid_v04_entry()
    oq_unknown["claims"]["claims"][12]["claim_type"] = "open_question"
    oq_unknown["claims"]["claims"][12]["direction"] = "not_stated"
    oq_unknown["claims"]["claims"][12]["object"] = {"kind": "gene", "label": "TP53", "taxon": "NCBITaxon:99999999"}
    assert any("NCBITaxon:99999999" in e for e in check_registry_ids(oq_unknown, reg, "entry"))

    monkeypatch.setattr(reg, "taxonomy_loaded", lambda: True)
    bad_tax = _valid_v04_entry()
    bad_tax["claims"]["claims"][12]["object"] = {"kind": "gene", "label": "TP53", "taxon": "NCBITaxon:99999999"}
    assert any("NCBITaxon:99999999" in e for e in check_registry_ids(bad_tax, reg, "entry"))


def test_tx_rank_prefers_taxon_scoped_anatomy_over_uberon_at_same_length_and_tier(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Put 100 UBERON hits (more than lookup's internal pool = limit + 1 + len(_seed) ~ 88)
    # before WBbt alphabetically so both SQL row_number() ORDER BY tx_rank and Python sort tx_rank
    # are required to pick WBbt:9999999.
    reg_dir = tmp_path / "reg"
    reg_dir.mkdir()
    (reg_dir / "seed_terms.yaml").write_text('registry_version: "0.1"\nterms: []\n', encoding="utf-8")
    (reg_dir / "curated_synonyms.yaml").write_text('schema_version: "0.1"\nsynonyms: []\n', encoding="utf-8")
    terms = [
        {"id": f"UBERON:{i:07d}", "type": "anatomy", "name": "shared organ", "source": "test", "synonyms": []}
        for i in range(1, 101)
    ]
    terms.append({
        "id": "WBbt:9999999",
        "type": "anatomy",
        "name": "shared organ",
        "source": "test",
        "synonyms": [],
        "taxon": WORM_TAXON,
    })

    def _gz_write(name: str, text: str) -> str:
        p = reg_dir / name
        with gzip.open(p, "wt", encoding="utf-8") as f:
            f.write(text)
        return hashlib.sha256(p.read_bytes()).hexdigest()

    snap_sha = _gz_write("registry_v1_terms.jsonl.gz", "".join(json.dumps(t) + "\n" for t in terms))
    taxa_sha = _gz_write(
        "registry_v1_species_taxa.jsonl.gz",
        json.dumps({"id": WORM_TAXON, "type": "taxon", "name": "Caenorhabditis elegans", "rank": "species", "source": "test", "synonyms": []}) + "\n",
    )
    orth_sha = _gz_write(
        "registry_v1_orthologs.tsv.gz",
        "c_elegans_gene\thuman_gene\trelation_type\tensembl_homology_type\tmember_type\tis_high_confidence\tgoc_score\twga_coverage\n",
    )
    par_sha = _gz_write("registry_v1_parents.tsv.gz", "child_id\tparent_id\trelation\n")
    manifest = {
        "built": "2026-12-12",
        "snapshot": {"file": "registry_v1_terms.jsonl.gz", "sha256": snap_sha},
        "species_taxa": {"file": "registry_v1_species_taxa.jsonl.gz", "sha256": taxa_sha},
        "orthologs": {
            "file": "registry_v1_orthologs.tsv.gz",
            "sha256": orth_sha,
            "taxon": WORM_TAXON,
            "source": "test",
            "release": "test",
            "relations": 0,
        },
        "parents": {"file": "registry_v1_parents.tsv.gz", "sha256": par_sha},
        "sources": [],
    }
    (reg_dir / "registry_v1_sources.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("A4B_REGISTRY_INDEX", str(tmp_path / "mini.sqlite"))
    mini = Registry.load(repo_root=None, data_dir=reg_dir)
    try:
        hits = mini.lookup("shared organ", taxon=WORM_TAXON, kind="anatomy", limit=1)
        assert [h["id"] for h in hits] == ["WBbt:9999999"]
    finally:
        mini.close()


def test_map_postprocess_strips_rice_gene_id_suffixes() -> None:
    aliases = {("measured_outcome", "expression level"): "level"}
    assert _canonicalize_node_key("expression level of Os01g0895100", "measured_outcome", aliases) == "level of Os01g0895100"
    assert _canonicalize_node_key("expression level of ENSRNA049440515", "measured_outcome", aliases) == "level of ENSRNA049440515"
    assert _canonicalize_node_key("expression level of EPlORYSAT000373608", "measured_outcome", aliases) == "level of EPlORYSAT000373608"


def test_builder_rules_for_po_wbbt_chebi_and_rice(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location("build_registry_v1", REPO_ROOT / "scripts" / "build_registry_v1.py")
    builder = importlib.util.module_from_spec(spec)
    sys.modules["build_registry_v1"] = builder
    spec.loader.exec_module(builder)

    # 1. PO ancestor pruning and NCBITaxon:33090 tag
    po_obo = tmp_path / "po.obo"
    po_obo.write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: PO:0025131\nname: plant anatomical entity\n\n"
        "[Term]\nid: PO:0025034\nname: leaf\nis_a: PO:0025131\n\n"
        "[Term]\nid: PO:0009012\nname: plant structure development stage\n",
        encoding="utf-8",
    )
    po_terms, po_stats, _ = builder.parse_ontology(po_obo, "po", builder.Exclusions())
    assert {t["id"] for t in po_terms} == {"PO:0025131", "PO:0025034"}
    assert all(t.get("taxon") == PLANT_LINEAGE_TAXON for t in po_terms)
    assert po_stats.get("not_under_PO:0025131") == 1

    # 2. WBbt taxon tagging
    wbbt_obo = tmp_path / "wbbt.obo"
    wbbt_obo.write_text(
        "format-version: 1.2\ndata-version: test\n\n[Term]\nid: WBbt:0006748\nname: vulva\n",
        encoding="utf-8",
    )
    wbbt_terms, _, _ = builder.parse_ontology(wbbt_obo, "wbbt", builder.Exclusions())
    assert wbbt_terms[0].get("taxon") == WORM_TAXON

    # 3. ChEBI 2-star bypass, synonym injection, and error when missing/obsolete (F2)
    chebi_ok = tmp_path / "chebi_ok.obo"
    chebi_ok.write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\n\n"
        "[Term]\nid: CHEBI:95010\nname: VER155008\nsubset: 2:STAR\n",
        encoding="utf-8",
    )
    chebi_terms, _, _ = builder.parse_ontology(chebi_ok, "chebi", builder.Exclusions())
    by_id = {t["id"]: t for t in chebi_terms}
    assert set(by_id) == {"CHEBI:5298", "CHEBI:95010"}
    assert {"VER155008", "VER-155008", "VER 155008"} <= set(by_id["CHEBI:95010"]["synonyms"])

    chebi_bad = tmp_path / "chebi_bad.obo"
    chebi_bad.write_text(
        "format-version: 1.2\ndata-version: test\n\n"
        "[Term]\nid: CHEBI:5298\nname: genipin\nsubset: 2:STAR\nis_obsolete: true\n",
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="CHEBI:5298"):
        builder.parse_ontology(chebi_bad, "chebi", builder.Exclusions())

    # 4. Rice locus_tag rewrite and extra_synonyms unknown-gene guard
    gene_info = tmp_path / "Oryza_sativa.gene_info"
    gene_info.write_text(
        "#tax_id\tGeneID\tSymbol\tLocusTag\tSynonyms\tdbXrefs\tdescription\tFull_name_from_nomenclature_authority\tOther_designations\n"
        "39947\t4324967\tVIPP1\tOSNPB_010895100\t-\t-\tvesicle inducing protein\t-\t-\n",
        encoding="utf-8",
    )
    genes = {"Os01g0895100": {"id": "Os01g0895100", "type": "gene", "name": "VIPP1", "taxon": RICE_TAXON, "synonyms": []}}
    gi_stats = builder.add_gene_info(
        gene_info,
        "ncbi_gene_info_rice",
        genes,
        builder.Exclusions(),
        "locus_tag",
        "Ensembl Genomes 63",
        [],
        [r"^OSNPB_(\d{2})(\d{7})$", r"Os\1g\2"],
    )
    assert gi_stats["ensembl_links"] == 1
    assert "NCBIGene:4324967" in genes["Os01g0895100"]["synonyms"]

    (tmp_path / "raw").mkdir()
    gtf = tmp_path / "raw" / "rice.gtf"
    gtf.write_text(
        '1\t.\tgene\t1\t10\t.\t+\t.\tgene_id "Os01g0895100"; gene_name "VIPP1"; gene_biotype "protein_coding";\n',
        encoding="utf-8",
    )
    by_key = {"ensembl_gtf_rice": {"key": "ensembl_gtf_rice", "url": "https://example.invalid/rice.gtf"}}
    sp_bad = {
        "key": "rice",
        "taxon": RICE_TAXON,
        "assembly": "IRGSP-1.0",
        "release": "Ensembl Genomes 63",
        "gtf": by_key["ensembl_gtf_rice"]["url"],
        "extra_synonyms": {"Os99g9999999": ["FAKE"]},
    }
    with pytest.raises(RuntimeError, match="Os99g9999999"):
        builder.load_species_genes(tmp_path, sp_bad, by_key, {"ensembl_gtf_rice": {}}, builder.Exclusions())


def _anatomy_strict_entry(
    taxon: str,
    anatomy_label: str,
    location: str,
    *,
    host_taxon: str | None = None,
    entity_kind: str = "anatomy",
) -> dict:
    entry = _transgene_fly_entry()
    entry["experiments"]["models"][0]["taxon"] = host_taxon or taxon
    entry["experiments"]["models"][0]["perturbations"] = []
    entry["experiments"]["models"][0]["delivery"] = {"mode": "in_culture"}
    ctx = entry["experiments"]["contexts"][0]
    ctx["taxon"] = taxon
    if host_taxon is not None:
        ctx["host_taxon"] = host_taxon
    entry["claims"]["claims"][0]["subject"] = {
        "action": "treatment",
        "entity": {"kind": "chemical", "id": "CHEBI:5298", "label": "genipin"},
    }
    ent = {"kind": entity_kind, "label": anatomy_label}
    if entity_kind == "other":
        ent["description"] = "test description"
    if location == "context":
        ctx["anatomy"] = [ent]
    elif location == "model_site":
        entry["experiments"]["models"][0]["delivery"] = {"mode": "site_delivered", "site": [ent]}
    elif location == "exp_site":
        entry["experiments"]["experiments"][0]["variable"]["delivery"] = {"mode": "site_delivered", "site": [ent]}
    elif location == "claim":
        entry["claims"]["claims"][0]["object"] = ent
    else:
        raise ValueError(f"unknown location: {location}")
    return entry


@pytest.mark.parametrize(
    ("taxon", "label", "expected_id", "location"),
    [
        (HUMAN_TAXON, "leaf", None, "context"),
        (BRASSICA_RAPA_TAXON, "leaf", None, "context"),
        (HUMAN_TAXON, "leaf", None, "model_site"),
        (BRASSICA_RAPA_TAXON, "leaf", None, "model_site"),
        (HUMAN_TAXON, "leaf", None, "exp_site"),
        (HUMAN_TAXON, "leaf", None, "claim"),
        (BRASSICA_RAPA_TAXON, "leaf", None, "claim"),
        (ARABIDOPSIS_TAXON, "leaf", "PO:0025034", "context"),
        (RICE_TAXON, "leaf", "PO:0025034", "context"),
        (ARABIDOPSIS_TAXON, "leaf", "PO:0025034", "model_site"),
        (RICE_TAXON, "leaf", "PO:0025034", "exp_site"),
        (RICE_TAXON, "leaf", "PO:0025034", "claim"),
        (HUMAN_TAXON, "pseudocoelom", None, "context"),
        (HUMAN_TAXON, "pseudocoelom", None, "model_site"),
        (HUMAN_TAXON, "pseudocoelom", None, "claim"),
        (WORM_TAXON, "pseudocoelom", "WBbt:0005745", "context"),
        (WORM_TAXON, "pseudocoelom", "WBbt:0005745", "model_site"),
        (WORM_TAXON, "pseudocoelom", "WBbt:0005745", "claim"),
        (HUMAN_TAXON, "vulva", None, "context"),
        (WORM_TAXON, "vulva", "WBbt:0006748", "context"),
    ],
)
def test_omitted_id_anatomy_respects_taxon_scope(
    reg: Registry,
    taxon: str,
    label: str,
    expected_id: str | None,
    location: str,
) -> None:
    entry = _anatomy_strict_entry(taxon, label, location)
    errs = validate_entry_docs(entry, reg=reg, strict_unresolved=True)
    if expected_id is None:
        assert errs == [], errs
    else:
        assert len(errs) == 1 and expected_id in errs[0] and "omitted id" in errs[0], errs


@pytest.mark.parametrize(
    ("host_taxon", "label", "expected_id"),
    [
        (MOUSE_TAXON, "leaf", None),
        (MOUSE_TAXON, "pseudocoelom", None),
        (WORM_TAXON, "pseudocoelom", "WBbt:0005745"),
    ],
)
def test_omitted_id_anatomy_in_hosted_context_and_other_kind(
    reg: Registry,
    host_taxon: str,
    label: str,
    expected_id: str | None,
) -> None:
    for location in ("context", "claim"):
        entry = _anatomy_strict_entry(HUMAN_TAXON, label, location, host_taxon=host_taxon)
        errs = validate_entry_docs(entry, reg=reg, strict_unresolved=True)
        if expected_id is None:
            assert errs == [], (location, errs)
        else:
            assert len(errs) == 1 and expected_id in errs[0], (location, errs)

    other_human = _anatomy_strict_entry(HUMAN_TAXON, "leaf", "claim", entity_kind="other")
    assert validate_entry_docs(other_human, reg=reg, strict_unresolved=True) == []
    other_plant = _anatomy_strict_entry(ARABIDOPSIS_TAXON, "leaf", "claim", entity_kind="other")
    errs_plant = validate_entry_docs(other_plant, reg=reg, strict_unresolved=True)
    assert len(errs_plant) == 1 and "PO:0025034" in errs_plant[0], errs_plant
