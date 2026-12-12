"""KAN-129: paper claims linked by rule to the Open Targets backbone, derived "affects" rows and the five-part view.

The paper entry staged by stage_synth_kan129_papers is synthetic. The backbone is the KAN-123 fixture slice for
MONDO:0001734. Each negative control is a one-claim entry that differs from the linking claim in one respect.
"""

from __future__ import annotations

import copy
import datetime
import json
from pathlib import Path
import shutil
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.cli import main  # a4b loads sqlite3 before pyarrow
from a4b.compiler import compile_edge_views
from a4b.disease_view import TISSUE_TARGETING, disease_view, gene_matches, render_disease_view
from a4b.imports import SCHEMAS, build_open_targets_tables, strictest
from a4b.registry import Registry
from a4b.schema_v02 import validate_entry
from ot_synth_fixture import (
    SYNTH_DISEASE,
    SYNTH_DISEASE_RAW,
    SYNTH_DRUG_MU,
    SYNTH_GENE_B,
    SYNTH_GENE_C,
    SYNTH_GENE_J,
    SYNTH_GENE_R,
    SYNTH_MOUSE_B,
    SYNTH_MOUSE_C,
    SYNTH_MOUSE_J,
    SYNTH_MOUSE_OBJ,
    SYNTH_MOUSE_R,
    SYNTH_MOUSE_T,
    stage_synth_kan129_papers,
)

import pyarrow as pa
import pyarrow.parquet as pq

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
PID = "PMC9900129"
DISEASE = SYNTH_DISEASE
OTHER_DISEASE = "MONDO:0004691"  # autosomal dominant polycystic kidney disease
SUBTYPE = "MONDO:0008612"  # tuberous sclerosis 1, a more specific term under MONDO:0001734
TSC1_MOUSE, TSC1 = SYNTH_MOUSE_B, SYNTH_GENE_B
PKD1 = SYNTH_GENE_J
RPS6_MOUSE = SYNTH_MOUSE_OBJ  # its human ortholog is not in the slice
MTOR_MOUSE, MTOR = SYNTH_MOUSE_R, SYNTH_GENE_R
FKBP1A_MOUSE, FKBP1A = SYNTH_MOUSE_C, SYNTH_GENE_C
ASNS_MOUSE, ASNS = "ENSMUSG00000029752", "ENSG00000070669"
XIST_MOUSE = "ENSMUSG00000086503"
CCL2_MOUSE = SYNTH_MOUSE_T  # one2one, not high confidence
ATF4_MOUSE = "ENSMUSG00000042406"
KIDNEY, PROXIMAL_TUBULE_CELL = "UBERON:0002113", "CL:0002306"


pytestmark = pytest.mark.usefixtures("no_network", "patch_synth_registry")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def synth_papers(tmp_path_factory) -> Path:
    return stage_synth_kan129_papers(tmp_path_factory.mktemp("kan129_papers"))


@pytest.fixture(scope="module")
def views(views_dir_all: Path) -> Path:
    return views_dir_all

def _entry(tmp_path: Path, claims: list[dict] | None = None, context: dict | None = None) -> Path:
    """Write the synthetic format 0.4 entry into tmp_path/papers."""
    return stage_synth_kan129_papers(tmp_path, claims=claims, context=context)


def _claim(**changes) -> dict:
    """A format 0.4 synthetic knockout claim raising a synthetic object, with changes."""
    claim: dict[str, Any] = {
        "claim_id": f"{PID}.c01",
        "subject": {"action": "knockout", "entity": {"kind": "gene", "id": TSC1_MOUSE, "label": "Synth_b"}},
        "predicate": "increases",
        "object": {"kind": "gene", "id": RPS6_MOUSE, "label": "Synth_obj"},
        "direction": "increase",
        "magnitude": None,
        "context_id": "ctx_kidney_tsc1_ko",
        "comparison": {"type": "two_group", "comparator": {"label": "wild-type control"}},
        "significance": "significant",
        "claim_type": "quantitative_result",
        "asserted_strength": "causal",
        "author_certainty": "demonstrated",
        "backed_by": [f"{PID}.e01"],
        "reported_stats": {"p_value": 0.002, "n_per_group": 6},
        "rests_on": "text",
        "locator": {
            "section": "Results",
            "figure_or_table": "Figure 2B",
            "quote": "Loss of Tsc1 in proximal tubule cells increased Rps6 protein in the kidney (p = 0.002; Figure 2B).",
        },
    }
    claim.update(changes)
    return claim


def _knockout(gene: str) -> dict:
    return _claim(subject={"action": "knockout", "entity": {"kind": "gene", "id": gene, "label": gene}})


def _assert_nothing_derived(view: dict) -> None:
    assert view["links"] == []
    for key in ("tissues_affected", "cell_types_affected", "genes_regulating"):
        assert view["parts"][key]["rows"] == []
        assert view["parts"][key]["empty_reason"]


# The fixture entry


def test_fixture_entry_is_schema_valid_and_its_ids_resolve(reg, synth_papers):
    pdir = synth_papers / PID
    assert validate_entry(pdir, reg=reg) == []
    exp_doc = yaml.safe_load((pdir / "experiments.yaml").read_text(encoding="utf-8"))
    ctx = exp_doc["contexts"][0]
    assert reg.exists(ctx["anatomy"][0]["id"], {"anatomy"})
    assert reg.exists(ctx["cell_type"][0]["id"], {"cell_type"})
    assert reg.exists(ctx["disease_state"]["id"], {"disease"})
    assert reg.exists(ctx["taxon"], {"taxon"})
    claims_doc = yaml.safe_load((pdir / "claims.yaml").read_text(encoding="utf-8"))
    for c in claims_doc["claims"]:
        assert reg.exists(c["subject"]["entity"]["id"], {"gene"}) and reg.exists(c["object"]["id"], {"gene"})
        assert c["locator"]["quote"]
    rel = gene_matches(reg, "ENSMUSG00000026812")
    assert list(rel) == ["ENSMUSG00000026812", "ENSG00000165699"] and rel["ENSG00000165699"]["relation_type"] == "one2one"


def test_fixture_links_to_the_disease_gene_and_yields_affects_and_regulation_rows(reg, views, synth_papers):
    v = disease_view(DISEASE, synth_papers, views, layer="open_core", reg=reg)
    assert v["n_claims"] == 2 and v["n_claims_recording_disease"] == 2 and v["n_claims_linked"] == 2
    subj = [lk for lk in v["links"] if lk["link_type"] == "subject_perturbation"]
    assert {lk["claim_id"] for lk in subj} == {f"{PID}.c01", f"{PID}.c02"}
    for lk in subj:
        assert lk["human_gene_id"] == TSC1 and lk["claim_gene_id"] == TSC1_MOUSE
        assert lk["grade"] == "ortholog_one2one" and lk["cardinality"] == "1:1"
        assert lk["status"] == "proposed" and lk["claim_verification"] == "unverified"
        assert lk["disease_match"] == "exact_id" and lk["licence_layer"] == "open_core"
    assert {lk["assertion"]["source"] for lk in subj} == {
        "eva", "eva_somatic", "orphanet", "uniprot_literature", "uniprot_variants"}

    obj = [lk for lk in v["links"] if lk["link_type"] == "object_gene_associated"]
    assert {lk["claim_id"] for lk in obj} == {f"{PID}.c02"} and {lk["human_gene_id"] for lk in obj} == {PKD1}

    [tissue] = v["parts"]["tissues_affected"]["rows"]
    assert (tissue["term_id"], tissue["relation"], tissue["disease_id"]) == (KIDNEY, "affects", DISEASE)
    assert tissue["claim_ids"] == [f"{PID}.c01", f"{PID}.c02"] and (tissue["n_claims"], tissue["n_papers"]) == (2, 1)
    assert tissue["verification"] == "unverified" and tissue["tissue_targeting"] == TISSUE_TARGETING
    d = tissue["delivery"][0]
    assert d["model_system"] == "animal_in_vivo" and d["perturbation_kind"] == "knockout"
    assert d["experiments"][0]["method"] == "conditional"
    [cell] = v["parts"]["cell_types_affected"]["rows"]
    assert cell["term_id"] == PROXIMAL_TUBULE_CELL

    reg_rows = v["parts"]["genes_regulating"]["rows"]
    assert {(r["perturbed_gene_id"], r["perturbation_kind"], r["predicate"], r["object_id"], r["direction"])
            for r in reg_rows} == {(TSC1_MOUSE, "knockout", "increases", RPS6_MOUSE, "increase"),
                                   (TSC1_MOUSE, "knockout", "increases", SYNTH_MOUSE_J, "increase")}
    assert all(r["disease_genes"] == ["SYNTH_GENE_B"] for r in reg_rows)

    genes = {g["gene_id"]: g for g in v["parts"]["genes_associated"]["rows"]}
    assert {c["claim_id"] for c in genes[TSC1]["linked_claims"]} == {f"{PID}.c01", f"{PID}.c02"}
    assert [c["link_type"] for c in genes[PKD1]["linked_claims"]] == ["object_gene_associated"]
    assert v["claims_not_linked"] == [] and v["entry_problems"] == []


# Negative controls: each gives no link and no affects row


def test_same_gene_with_no_disease_recorded_does_not_link(reg, views, tmp_path):
    v = disease_view(DISEASE, _entry(tmp_path, [_claim()], {"disease_state": None}), views, "combined", reg)
    _assert_nothing_derived(v)
    assert v["n_claims_recording_disease"] == 0 and v["disease_values_seen"] == {"none recorded": 1}


def test_same_gene_under_a_different_disease_does_not_link(reg, views, tmp_path):
    v = disease_view(DISEASE, _entry(tmp_path, [_claim()], {"disease_state": OTHER_DISEASE}), views, "combined", reg)
    _assert_nothing_derived(v)
    assert v["disease_values_seen"] == {OTHER_DISEASE: 1}


def test_an_unrelated_subtype_disease_does_not_link_and_disease_matching_reports_parent_match(reg, views, tmp_path):
    v = disease_view(DISEASE, _entry(tmp_path, [_claim()], {"disease_state": SUBTYPE}), views, "combined", reg)
    _assert_nothing_derived(v)
    assert "parent_match" in v["disease_matching"]


def test_gene_with_no_human_ortholog_does_not_link(reg, views, tmp_path):
    assert list(gene_matches(reg, XIST_MOUSE)) == [XIST_MOUSE]
    v = disease_view(DISEASE, _entry(tmp_path, [_knockout(XIST_MOUSE)]), views, "combined", reg)
    _assert_nothing_derived(v)
    [nl] = v["claims_not_linked"]
    assert "has no human ortholog" in nl["reason"]


def test_mtor_knockout_under_a_different_disease_does_not_link(reg, views, tmp_path):
    papers = _entry(tmp_path, [_knockout(MTOR_MOUSE)], {"disease_state": OTHER_DISEASE})
    for layer in ("unreviewed", "combined"):
        _assert_nothing_derived(disease_view(DISEASE, papers, views, layer, reg))


def test_mtor_knockout_under_the_disease_links_only_where_mtor_is_associated(reg, views, tmp_path):
    """The positive twin of the Mtor control: MTOR is associated only through text mining, outside the open core."""
    papers = _entry(tmp_path, [_knockout(MTOR_MOUSE)])
    v = disease_view(DISEASE, papers, views, "unreviewed", reg)
    assert {(lk["human_gene_id"], lk["assertion"]["source"]) for lk in v["links"]} == {
        (MTOR, "europepmc"), (MTOR, "open_targets")}
    core = disease_view(DISEASE, papers, views, "open_core", reg)
    _assert_nothing_derived(core)
    assert "is associated with" in core["claims_not_linked"][0]["reason"]
    assert MTOR in core["claims_not_linked"][0]["reason"]


def test_subject_that_is_not_a_perturbation_does_not_link(reg, views, tmp_path):
    claim = _claim(subject={"kind": "gene", "id": TSC1_MOUSE, "label": "Synth_b"})
    v = disease_view(DISEASE, _entry(tmp_path, [claim]), views, "combined", reg)
    _assert_nothing_derived(v)
    assert "not a perturbation" in v["claims_not_linked"][0]["reason"]


# Grades and layers


def test_one_to_many_ortholog_links_with_a_weaker_visible_grade(reg, views, tmp_path):
    v = disease_view(DISEASE, _entry(tmp_path, [_knockout(FKBP1A_MOUSE)]), views, "unreviewed", reg)
    assert v["links"] and {lk["human_gene_id"] for lk in v["links"]} == {FKBP1A}
    assert {(lk["grade"], lk["cardinality"]) for lk in v["links"]} == {("ortholog_one2many", "1:n")}
    assert v["parts"]["tissues_affected"]["rows"][0]["gene_grades"] == ["ortholog_one2many"]
    assert "ortholog_one2many" in render_disease_view(v)


def test_a_human_gene_target_links_as_the_same_gene(reg, views, tmp_path):
    claim = _claim(
        subject={"action": "knockout", "entity": {"kind": "gene", "id": TSC1, "label": TSC1}},
        object={"kind": "gene", "label": "Rps6"},
    )
    v = disease_view(
        DISEASE,
        _entry(tmp_path, [claim], context={"taxon": "NCBITaxon:9606", "model_system": "human_cell_line", "strain_or_population": "HEK293"}),
        views,
        "open_core",
        reg,
    )
    assert v["links"] and {(lk["human_gene_id"], lk["grade"]) for lk in v["links"]} == {(TSC1, "same_gene")}


def test_a_low_confidence_ortholog_says_so_in_its_grade(reg, views, tmp_path):
    v = disease_view(DISEASE, _entry(tmp_path, [_knockout(CCL2_MOUSE)]), views, "open_core", reg)
    assert {lk["grade"] for lk in v["links"]} == {"ortholog_one2one_low_confidence"}
    assert "ortholog_one2one_low_confidence" in render_disease_view(v)


def test_open_core_view_links_only_open_core_assertions(reg, views, synth_papers):
    v = disease_view(DISEASE, synth_papers, views, "open_core", reg)
    assert v["links"] and {lk["assertion"]["licence_layer"] for lk in v["links"]} == {"open_core"}
    assert v["parts"]["tissues_affected"]["answered_by_layers"] == ["open_core"]


def test_link_layer_is_the_stricter_of_claim_and_assertion(reg, views, synth_papers):
    v = disease_view(DISEASE, synth_papers, views, "combined", reg)
    layers = {lk["assertion"]["licence_layer"] for lk in v["links"]}
    assert {"restricted", "unreviewed", "open_core"} <= layers
    for lk in v["links"]:
        assert lk["licence_layer"] == strictest(["open_core", lk["assertion"]["licence_layer"]])
    restricted = [lk for lk in v["links"] if lk["assertion"]["source"] == "genomics_england"]
    assert restricted and {lk["licence_layer"] for lk in restricted} == {"restricted"}
    assert disease_view(DISEASE, synth_papers, views, "restricted", reg)["links"][0]["licence_layer"] == "restricted"


def test_duplicate_ortholog_records_give_one_link_per_assertion(reg, tmp_path):
    """Asns has a seed ortholog record and a Compara one; Compara replaces the seed record."""
    raw = [r for r in reg.orthologs_of(ASNS_MOUSE) if r["target"] == ASNS]
    assert len(raw) == 1 and raw[0]["source"] == "Ensembl Compara"
    assert gene_matches(reg, ASNS_MOUSE)[ASNS]["relation_type"] == "one2one"
    atf4 = reg.orthologs_of(ATF4_MOUSE)
    assert {r["target"] for r in atf4} >= {"WBGene00000221"}  # a worm seed record, not a human gene
    assert list(gene_matches(reg, ATF4_MOUSE)) == [ATF4_MOUSE, "ENSG00000128272"]

    build_open_targets_tables(OT_FIXTURE, tmp_path / "tables")
    row = {name: None for name in SCHEMAS["assertions"].names}
    row.update(assertion_id="test-asns", subject_id=ASNS, subject_type="gene", subject_name="ASNS",
               object_id=DISEASE, object_type="disease", object_name="tuberous sclerosis",
               relationship_source="test", original_source="test_source", aggregator="test", release="1",
               publication_ids=[], source_tier="T0", licence="CC BY 4.0", licence_layer="open_core")
    pq.write_table(pa.Table.from_pylist([row], schema=SCHEMAS["assertions"]), tmp_path / "contrib.parquet")
    compile_edge_views(tmp_path / "tables", tmp_path / "views", contributed=[tmp_path / "contrib.parquet"])
    v = disease_view(DISEASE, _entry(tmp_path, [_knockout(ASNS_MOUSE)]), tmp_path / "views", "open_core", reg)
    [lk] = v["links"]
    assert lk["grade"] == "ortholog_one2one" and lk["ortholog_source"] == "Ensembl Compara"


# Unresolved and sparse entries


def test_unresolved_anatomy_is_counted_and_listed_with_no_row(reg, views, tmp_path):
    v = disease_view(DISEASE, _entry(tmp_path, context={"anatomy": "UNRESOLVED:renal cortex"}), views, "open_core", reg)
    assert v["parts"]["tissues_affected"]["rows"] == []
    assert "none with a resolved anatomy" in v["parts"]["tissues_affected"]["empty_reason"]
    assert [(u["claim_id"], u["value"]) for u in v["unresolved"]["tissue"]] == [
        (f"{PID}.c01", "UNRESOLVED:renal cortex"), (f"{PID}.c02", "UNRESOLVED:renal cortex")]
    assert len(v["parts"]["cell_types_affected"]["rows"]) == 1
    assert "No row for 2 linked claims" in render_disease_view(v)


def test_sparse_schema_valid_entries_do_not_crash(reg, views, tmp_path):
    claims = [
        _claim(claim_id=f"{PID}.s1", subject={"action": "knockout", "entity": {"kind": "gene", "label": "Tsc1 flox"}}),
        _claim(claim_id=f"{PID}.s2", object={"kind": "gene", "label": "Rps6"}),
    ]
    papers = _entry(tmp_path, claims, {"anatomy": [], "cell_type": []})
    assert validate_entry(papers / PID, reg=reg) == []
    v = disease_view(DISEASE, papers, views, "open_core", reg)
    render_disease_view(v)
    assert {c["claim_id"] for c in v["claims_not_linked"]} == {f"{PID}.s1"}
    assert [r["object_id"] for r in v["parts"]["genes_regulating"]["rows"]] == ["UNRESOLVED:Rps6"]
    assert {u["reason"] for u in v["unresolved"]["tissue"] + v["unresolved"]["cell_type"]} == {"none recorded"}

    doc = yaml.safe_load((papers / PID / "experiments.yaml").read_text())
    del doc["contexts"][0]["disease_state"]
    doc["contexts"][0]["cell_type"] = []
    (papers / PID / "experiments.yaml").write_text(yaml.safe_dump(doc))
    v = disease_view(DISEASE, papers, views, "open_core", reg)
    assert v["n_claims_recording_disease"] == 0 and "no claim's context records" in render_disease_view(v)


def test_setup_errors_fail_loudly(reg, views, synth_papers, tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(FileNotFoundError, match="no paper.yaml"):
        disease_view(DISEASE, tmp_path / "empty", views, reg=reg)
    with pytest.raises(ValueError, match="not a disease in the registry"):
        disease_view(KIDNEY, synth_papers, views, reg=reg)
    papers = _entry(tmp_path / "a", [_claim(predicate="causes")])
    with pytest.raises(ValueError, match="not a valid version 0.4 entry"):
        disease_view(DISEASE, papers, views, reg=reg)
    papers = _entry(tmp_path / "b", [_claim(), _claim()])
    with pytest.raises(ValueError, match="duplicate claim_id"):
        disease_view(DISEASE, papers, views, reg=reg)


# Free-form values


def test_a_non_text_value_in_a_grouping_field_is_reported_and_left_out_of_its_rows(reg, views, tmp_path):
    entry = {
        "paper_id": PID,
        "dir": str(tmp_path / PID),
        "contexts": {
            "ctx_kidney_tsc1_ko": {
                "context_id": "ctx_kidney_tsc1_ko",
                "taxon": "NCBITaxon:10090",
                "model_system": "animal_in_vivo",
                "age_or_stage": "12 weeks",
                "anatomy": [KIDNEY],
                "cell_type": [PROXIMAL_TUBULE_CELL],
                "disease_state": DISEASE,
                "models_disease": [],
                "model_delivery": "conditional",
            }
        },
        "experiments": {
            f"{PID}.e01": {"experiment_id": f"{PID}.e01", "variable": {"method": "conditional"}},
        },
        "claims": [
            {
                "claim_id": f"{PID}.c01",
                "subject": {"type": "perturbation", "kind": [], "target": TSC1_MOUSE},
                "predicate": "increases",
                "object": {"type": "gene", "id": RPS6_MOUSE},
                "direction": "increase",
                "context_id": "ctx_kidney_tsc1_ko",
                "backed_by": [f"{PID}.e01"],
                "claim_type": "quantitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "locator": {"section": "Results", "quote": "q1"},
            },
            {
                "claim_id": "c2",
                "subject": {"type": "perturbation", "kind": "knockout", "target": TSC1_MOUSE},
                "predicate": "increases",
                "object": {"type": {"a": 1}, "id": RPS6_MOUSE},
                "direction": "increase",
                "context_id": "ctx_kidney_tsc1_ko",
                "backed_by": [f"{PID}.e01"],
                "claim_type": "quantitative_result",
                "asserted_strength": "causal",
                "author_certainty": "demonstrated",
                "locator": {"section": "Results", "quote": "q2"},
            },
        ],
        "method_performance_claims": [],
        "links": [],
    }
    v = disease_view(DISEASE, tmp_path, views, "open_core", reg, entries=[entry])
    assert {(p["claim_id"], p["field"], p["found"]) for p in v["entry_problems"]} == {
        (f"{PID}.c01", "subject.kind", "[]"), ("c2", "object.type", "{'a': 1}")}
    assert v["parts"]["genes_regulating"]["rows"] == []
    assert v["parts"]["tissues_affected"]["rows"][0]["claim_ids"] == [f"{PID}.c01", "c2"]
    assert "subject.kind = []" in render_disease_view(v)


DELETE = object()
MUTANTS = [DELETE, None, 0, "", "zz", [], ["a"], {}, {"a": 1}, datetime.date(2026, 1, 1)]
CLAIM_FIELDS = [("subject", "action"), ("subject", "entity", "kind"), ("subject", "entity", "id"),
                ("object", "kind"), ("object", "id"), ("predicate",), ("direction",), ("context_id",),
                ("backed_by",), ("claim_id",)]
MUTATED_FIELDS = (
    [("claims.yaml", ("claims", i, *f)) for i in (0, 1) for f in CLAIM_FIELDS]
    + [("experiments.yaml", ("contexts", 0, f)) for f in
       ("context_id", "taxon", "anatomy", "cell_type", "model_system", "disease_state")]
    + [("experiments.yaml", ("experiments", 0, *f)) for f in
       (("experiment_id",), ("context_id",), ("variable",), ("variable", "action"))]
)


@pytest.mark.slow
def test_mutated_fields_raise_nothing_but_value_error(reg, views, tmp_path):
    """Every listed field set to each mutant value: the view refuses with ValueError or returns and renders."""
    failures, n_refused, n_returned = [], 0, 0
    for i, (fname, path) in enumerate(MUTATED_FIELDS):
        for j, value in enumerate(MUTANTS):
            papers = _entry(tmp_path / f"{i}_{j}")
            doc = yaml.safe_load((papers / PID / fname).read_text())
            parent = doc
            for key in path[:-1]:
                parent = parent[key]
            if value is DELETE:
                del parent[path[-1]]
            else:
                parent[path[-1]] = value
            (papers / PID / fname).write_text(yaml.safe_dump(doc))
            try:
                v = disease_view(DISEASE, papers, views, "open_core", reg)
                render_disease_view(v)
                json.dumps(v, default=str)
                n_returned += 1
            except ValueError:
                n_refused += 1
            except Exception as exc:  # noqa: BLE001  (collected and reported below)
                failures.append(f"{fname} {path} <- {value!r}: {type(exc).__name__}: {exc}")
    assert failures == []
    assert n_refused and n_returned and n_refused + n_returned == len(MUTATED_FIELDS) * len(MUTANTS)


# The command


def test_cli_prints_all_five_parts(tmp_path, capsys, synth_papers):
    assert main(["ot-build-tables", str(OT_FIXTURE), "--out-dir", str(tmp_path / "tables")]) == 0
    assert main(["compile-edges", "--tables-dir", str(tmp_path / "tables"), "--out-dir", str(tmp_path / "views"),
                 "--combine", "open_core", "share_alike"]) == 0
    capsys.readouterr()
    base = ["disease-view", SYNTH_DISEASE_RAW, "--papers-root", str(synth_papers), "--views-dir", str(tmp_path / "views")]
    assert main(base) == 0
    out = capsys.readouterr().out
    for header in ("1. TISSUES AFFECTED", "2. CELL TYPES AFFECTED", "3. GENES ASSOCIATED", "4. GENES REGULATING",
                   "5. DRUGS ACTING ON THESE GENES"):
        assert header in out
    assert "kidney (UBERON:0002113)" in out and "claim PMC9900129.c01" in out
    assert "other views in this folder: share_alike 1, combined 20" in out  # why the drug part is empty here

    assert main([*base, "--layer", "combined", "--json"]) == 0
    v = json.loads(capsys.readouterr().out)
    assert v["view"] == "combined" and v["parts"]["drugs"]["rows"]
    assert set(v["parts"]["drugs"]["answered_by_layers"]) == {"share_alike"}
    assert v["n_drugs_on_associated_genes"] == 1  # SYNTHDRUG LAMBDA on SYNTH_GENE_Q


# KAN-147: drug sources, qualifiers, no-effect claims, one gene order, claim marks


def test_drugs_with_no_target_carry_their_disease_link_rows_with_source_and_layer(reg, views, synth_papers):
    v = disease_view(DISEASE, synth_papers, views, "open_core", reg)
    drugs = {d["name"]: d for d in v["drugs_linked_without_target"]}
    assert drugs and all(d["disease_links"] for d in drugs.values())
    assert {(l["source"], l["licence_layer"]) for l in drugs["SYNTHDRUG GAMMA"]["disease_links"]} == {
        ("aact", "open_core"), ("ema", "open_core"), ("pmda", "open_core")}
    assert drugs["SYNTHDRUG MU"]["disease_links"][0]["clinical_stages"]
    assert f"SYNTHDRUG MU ({SYNTH_DRUG_MU}; disease links aact)" in render_disease_view(v)


@pytest.mark.parametrize("where, view", [("drug_disease", "open_core"), ("gene_disease", "open_core"),
                                         ("drug_gene", "share_alike")])
def test_a_row_outside_the_views_layers_is_refused(reg, views, synth_papers, tmp_path, where, view):
    import sqlite3
    shutil.copytree(views, tmp_path / "views")
    sql = {"drug_disease": "subject_type = 'drug' AND object_type = 'disease'",
           "drug_gene": "subject_type = 'drug' AND object_type = 'gene'",
           "gene_disease": "subject_type = 'gene' AND object_type = 'disease'"}[where]
    assert disease_view(DISEASE, synth_papers, views, view, reg)
    conn = sqlite3.connect(tmp_path / "views" / f"edges_{view}.sqlite")
    with conn:
        changed = conn.execute(f"UPDATE edges SET licence_layer = 'restricted' WHERE {sql}").rowcount
    conn.close()
    assert changed >= 1
    with pytest.raises(ValueError, match="outside view"):
        disease_view(DISEASE, synth_papers, tmp_path / "views", view, reg)


def test_regulation_rows_keep_claims_with_different_conditions_apart(reg, views, tmp_path):
    a = _claim(claim_id=f"{PID}.q1", conditions=[{"role": "with", "entity": {"kind": "other", "label": "phospho-protein, region A", "description": "region A"}}])
    b = _claim(claim_id=f"{PID}.q2", conditions=[{"role": "with", "entity": {"kind": "other", "label": "phospho-protein, region B", "description": "region B"}}])
    c = _claim(claim_id=f"{PID}.q3", conditions=[{"role": "with", "entity": {"kind": "other", "label": "phospho-protein, region A", "description": "region A"}}])
    d = _claim(claim_id=f"{PID}.q4")
    v = disease_view(DISEASE, _entry(tmp_path, [a, b, c, d]), views, "open_core", reg)
    rows = {tuple(r["claim_ids"]): r for r in v["parts"]["genes_regulating"]["rows"]}
    assert set(rows) == {(f"{PID}.q1", f"{PID}.q3"), (f"{PID}.q2",), (f"{PID}.q4",)}


def test_qualifiers_with_mixed_key_types_do_not_crash_and_keep_scalar_types_distinct(reg, views, tmp_path):
    def qclaim(cid: str, qualifiers: dict) -> dict:
        return {
            "claim_id": cid,
            "subject": {"type": "perturbation", "kind": "knockout", "target": TSC1_MOUSE},
            "predicate": "increases",
            "object": {"type": "gene", "id": RPS6_MOUSE},
            "direction": "increase",
            "context_id": "ctx_kidney_tsc1_ko",
            "backed_by": [f"{PID}.e01"],
            "qualifiers": qualifiers,
            "claim_type": "quantitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "locator": {"section": "Results", "quote": "q"},
        }

    entry = {
        "paper_id": PID,
        "dir": str(tmp_path),
        "contexts": {
            "ctx_kidney_tsc1_ko": {
                "context_id": "ctx_kidney_tsc1_ko",
                "taxon": "NCBITaxon:10090",
                "model_system": "animal_in_vivo",
                "age_or_stage": "12 weeks",
                "anatomy": [KIDNEY],
                "cell_type": [PROXIMAL_TUBULE_CELL],
                "disease_state": DISEASE,
                "models_disease": [],
                "model_delivery": "conditional",
            }
        },
        "experiments": {f"{PID}.e01": {"experiment_id": f"{PID}.e01", "variable": {"method": "conditional"}}},
        "claims": [
            qclaim("m1", {1: "a", "b": 2}),
            qclaim("m2", {"b": 2, 1: "a"}),
            qclaim("m3", {"1": "a", "b": 2}),
            qclaim("b1", {True: "x", "note": "y"}),
            qclaim("b2", {"note": "y", True: "x"}),
            qclaim("b3", {1: "x", "note": "y"}),
        ],
        "method_performance_claims": [],
        "links": [],
    }
    v = disease_view(DISEASE, tmp_path, views, "open_core", reg, entries=[entry])
    rows = {tuple(r["claim_ids"]) for r in v["parts"]["genes_regulating"]["rows"]}
    assert rows == {("m1", "m2"), ("m3",), ("b1", "b2"), ("b3",)}
    render_disease_view(v)
    json.dumps(v, default=str)


def test_qualifiers_with_reordered_nested_dicts_group_together(reg, views, tmp_path):
    def qclaim(cid: str, qualifiers: dict) -> dict:
        return {
            "claim_id": cid,
            "subject": {"type": "perturbation", "kind": "knockout", "target": TSC1_MOUSE},
            "predicate": "increases",
            "object": {"type": "gene", "id": RPS6_MOUSE},
            "direction": "increase",
            "context_id": "ctx_kidney_tsc1_ko",
            "backed_by": [f"{PID}.e01"],
            "qualifiers": qualifiers,
            "claim_type": "quantitative_result",
            "asserted_strength": "causal",
            "author_certainty": "demonstrated",
            "locator": {"section": "Results", "quote": "q"},
        }

    entry = {
        "paper_id": PID,
        "dir": str(tmp_path),
        "contexts": {
            "ctx_kidney_tsc1_ko": {
                "context_id": "ctx_kidney_tsc1_ko",
                "taxon": "NCBITaxon:10090",
                "model_system": "animal_in_vivo",
                "age_or_stage": "12 weeks",
                "anatomy": [KIDNEY],
                "cell_type": [PROXIMAL_TUBULE_CELL],
                "disease_state": DISEASE,
                "models_disease": [],
                "model_delivery": "conditional",
            }
        },
        "experiments": {f"{PID}.e01": {"experiment_id": f"{PID}.e01", "variable": {"method": "conditional"}}},
        "claims": [
            qclaim("n1", {"nested": {"a": 1, "b": 2}, "items": [{"x": 1, "y": 2}]}),
            qclaim("n2", {"items": [{"y": 2, "x": 1}], "nested": {"b": 2, "a": 1}}),
            qclaim("n3", {"nested": {"a": "1", "b": 2}, "items": [{"x": 1, "y": 2}]}),
            qclaim("n4", {"nested": {"a": 1, "b": 2}, "items": [{"x": 1, "y": 2}, {"z": 3}]}),
        ],
        "method_performance_claims": [],
        "links": [],
    }
    v = disease_view(DISEASE, tmp_path, views, "open_core", reg, entries=[entry])
    rows = {tuple(r["claim_ids"]) for r in v["parts"]["genes_regulating"]["rows"]}
    assert rows == {("n1", "n2"), ("n3",), ("n4",)}


@pytest.mark.parametrize(
    "changes",
    [
        {"predicate": "no_effect_on", "direction": "null"},
        {"predicate": "no_effect_on", "direction": "null", "significance": "not_significant"},
    ],
)
def test_a_no_effect_claim_is_studied_not_affected(reg, views, tmp_path, changes):
    papers = _entry(tmp_path, [_claim(**changes)])
    v = disease_view(DISEASE, papers, views, "open_core", reg)
    for key in ("tissues_affected", "cell_types_affected"):
        part = v["parts"][key]
        assert part["rows"] == [] and "all reporting no effect" in part["empty_reason"]
        [row] = part["studied_no_effect"]
        assert row["relation"] == "studied, no effect found" and row["claim_ids"] == [f"{PID}.c01"]
    [r] = v["parts"]["genes_regulating"]["rows"]
    assert r["studied_no_effect"] is True
    assert "studied, no effect found: kidney (UBERON:0002113)" in render_disease_view(v)

    both = disease_view(DISEASE, _entry(tmp_path / "b", [_claim(**changes), _claim(claim_id=f"{PID}.c9")]), views,
                        "open_core", reg)
    assert both["parts"]["tissues_affected"]["rows"][0]["claim_ids"] == [f"{PID}.c9"]
    assert both["parts"]["tissues_affected"]["studied_no_effect"][0]["claim_ids"] == [f"{PID}.c01"]


@pytest.mark.parametrize("layer", ["open_core", "combined", "unreviewed"])
def test_genes_are_ordered_by_one_stated_basis_present_for_every_gene(reg, views, synth_papers, layer):
    part = disease_view(DISEASE, synth_papers, views, layer, reg)["parts"]["genes_associated"]
    genes = part["rows"]
    assert "single data source" in part["order_basis"] and part["n_without_order_score"] == 0
    for g in genes:
        single = [e["score"] for e in g["edges"] if e["source"] != "open_targets" and e["score"] is not None]
        assert g["order_score"] == max(single) and "rank_score" not in g and "rank_basis" not in g
    assert [g["order_score"] for g in genes] == sorted((g["order_score"] for g in genes), reverse=True)
    if layer == "open_core":
        with_overall = {g["gene_id"] for g in genes if any(e["source"] == "open_targets" for e in g["edges"])}
        assert with_overall and len(with_overall) < len(genes)
        assert [g["symbol"] for g in genes[:2]] == ["SYNTH_GENE_A", "SYNTH_GENE_B"] and genes[0]["gene_id"] not in with_overall


def test_linked_claims_carry_claim_type_strength_and_certainty(reg, views, tmp_path):
    backing = _claim(claim_id=f"{PID}.c00", subject={"action": "knockout", "entity": {"kind": "gene", "label": "Tsc1"}})
    claim = _claim(
        claim_type="interpretation",
        asserted_strength="associational",
        author_certainty="speculated",
        supported_by_claims=[f"{PID}.c00"],
    )
    v = disease_view(DISEASE, _entry(tmp_path, [backing, claim]), views, "open_core", reg)
    assert {(lk["claim_type"], lk["asserted_strength"], lk["author_certainty"]) for lk in v["links"]} == {
        ("interpretation", "associational", "speculated")}
    [c] = {g["gene_id"]: g for g in v["parts"]["genes_associated"]["rows"]}[TSC1]["linked_claims"]
    assert (c["claim_type"], c["asserted_strength"], c["author_certainty"]) == (
        "interpretation", "associational", "speculated")
    assert "interpretation, associational, speculated" in render_disease_view(v)
