"""KAN-156: the compiler and the disease view read version 0.2 entries, through a normaliser. An observation in a
disease links to the backbone with its own type, and every version 0.2 claim is a link of the claims map.

Every entry is written by the tests and invented: FAKE_ labels, PMC0000xxx paper IDs. A claim that names a registry
gene, so that it can meet the backbone, carries no number. The backbone is the KAN-123 fixture slice for
MONDO:0001734, and the version 0.1 entry read beside the new ones is the KAN-129 fixture.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import shutil
import socket
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b._sqlite import sqlite3  # a4b loads sqlite3 before pyarrow
from a4b.compiler import compile_edge_views, compile_map
from a4b.disease_view import (
    NO_DISEASE, NO_GENE_OBSERVED, OBSERVED, disease_view, load_entries, render_disease_view,
)
from a4b.imports import LAYERS, build_open_targets_tables
from a4b.normaliser import (
    NORMALISED, NOT_NORMALISED, claim_key, context_signature, entry_version, normalise_claim, p_below, qualified_id,
    read_entry,
)
from a4b.normaliser import view_entry as read_view_entry
from a4b.registry import Registry
from a4b.schema_v02 import validate_entry
from a4b import site
from a4b.site import export_site_data
from ot_synth_fixture import (
    SYNTH_DISEASE,
    SYNTH_DISEASE_RAW,
    SYNTH_GENE_B,
    SYNTH_GENE_R,
    SYNTH_MOUSE_B,
    patch_registry_load,
    stage_synth_kan129_papers,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
V01_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan129_papers" / "PMC9900129"
DISEASE, OTHER_DISEASE = SYNTH_DISEASE, "MONDO:0004691"
TSC1_MOUSE, TSC1 = SYNTH_MOUSE_B, SYNTH_GENE_B
KIDNEY = "UBERON:0002113"
A, B = "PMC0000561", "PMC0000562"
HUMAN, MOUSE = "NCBITaxon:9606", "NCBITaxon:10090"
KNOCKOUT = {"action": "knockout", "entity": {"kind": "gene", "id": TSC1_MOUSE, "label": "Synth_b"}}
PATIENTS = {"kind": "disease", "label": "FAKE disease A"}
DONORS = {"type": "two_group", "comparator": {"label": "FAKE healthy donors"}}
CONTINUOUS = {"type": "continuous"}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("tests must not touch the network")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("kan156")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=list(LAYERS))
    return out / "views"


def _gene(n: int) -> dict:
    return {"kind": "rna", "label": f"FAKE_GENE_{n}"}


def _outcome(n: int) -> dict:
    return {"kind": "measured_outcome", "label": f"FAKE_OUTCOME_{n}"}


def _claim(claim_id: str, subject: dict, predicate: str, obj: dict, direction: str, context: str, **more) -> dict:
    claim = {
        "claim_id": claim_id, "subject": subject, "predicate": predicate, "object": obj, "direction": direction,
        "context_id": context, "significance": "not_reported", "claim_type": "qualitative_result",
        "asserted_strength": "associational", "author_certainty": "demonstrated", "backed_by": [f"e_{context}"],
        "rests_on": "text", "locator": {"section": "Results"},
    }
    claim.update(more)
    return claim


def _model(model_id: str, mode: dict) -> dict:
    return {"model_id": model_id, "taxon": MOUSE, "perturbations": [KNOCKOUT], "delivery": mode,
            "models_disease": [{"disease": {"kind": "disease", "id": DISEASE, "label": "FAKE name of the disease"},
                                "quote": "FAKE sentence presenting the animal as a model of the disease."}]}


def _context(context_id: str, taxon: str = HUMAN, **more) -> dict:
    ctx = {"context_id": context_id, "taxon": taxon, "anatomy": [{"kind": "anatomy", "label": "FAKE tissue"}],
           "cell_type": [], "model_system": "human_in_vivo" if taxon == HUMAN else "animal_in_vivo",
           "sex": "not_reported", "age_or_stage": "not_reported"}
    ctx.update(more)
    return ctx


def _disease(disease_id: str) -> dict:
    return {"kind": "disease", "id": disease_id, "label": "FAKE name of the disease"}


def _write(root: Path, paper_id: str, models: list, contexts: list, claims: list) -> Path:
    dest = root / paper_id
    dest.mkdir(parents=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper = {**head, "registry_version": "2026.12.ensembl-verified-v0.2", "kind": "research",
             "title": f"FAKE paper {paper_id}", "year": 2026, "journal": None, "access_status": "open_access_reuse",
             "license": "CC-BY-4.0", "retracted": False,
             "provenance": {"contributor": "kan156_test", "agent": "a4b", "model": "none"}}
    experiments = []
    for c in contexts:
        applied = "model_id" in c
        experiments.append({
            "experiment_id": f"e_{c['context_id']}", "locator": "Figure 1", "assay": "UNRESOLVED:FAKE assay",
            "design": "controlled_laboratory_experiment" if applied else "cross_sectional",
            "context_id": c["context_id"], **({"variable": KNOCKOUT} if applied else {}),
            "reported_n": "not_reported", "reported_unit": "not_reported",
            "data_availability": {"kind": "not_deposited", "accession_or_file": None}})
    for name, doc in (("paper", paper), ("experiments", {**head, "models": models, "contexts": contexts,
                                                         "experiments": experiments}),
                      ("claims", {**head, "claims": claims, "citations": []})):
        (dest / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return dest


def _paper_a(root: Path) -> Path:
    """Each form the normaliser reads, written the other way from PMC0000562."""
    models = [_model("m_germline", {"mode": "germline"}),
              _model("m_conditional", {"mode": "conditional", "driver": {"label": "FAKE driver"}})]
    contexts = [
        _context("ko", MOUSE, model_id="m_germline", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
        _context("cond", MOUSE, model_id="m_conditional", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
        _context("cohort", disease_state=_disease(DISEASE)),
    ]
    wild_type = {"type": "two_group", "comparator": {"label": "FAKE wild-type littermates"}}
    claims = [
        _claim("c01", KNOCKOUT, "increases", _outcome(1), "increase", "ko", comparison=wild_type,
               asserted_strength="causal"),
        _claim("c02", KNOCKOUT, "increases", _outcome(1), "increase", "cond", comparison=wild_type,
               asserted_strength="causal"),
        _claim("c03", _gene(1), "positively_associated_with", PATIENTS, "increase", "cohort", comparison=DONORS,
               significance="significant", claim_type="quantitative_result", reported_stats={"p": 0.01}),
        _claim("c04", _gene(2), "positively_associated_with", _gene(1), "increase", "cohort", comparison=CONTINUOUS,
               significance="significant", claim_type="quantitative_result",
               reported_stats={"r": 0.5, "p_value": {"value": 0.05, "relation": "below"}}),
        _claim("c05", _gene(3), "differs_between", PATIENTS, "decrease", "cohort", comparison=DONORS,
               significance="significant", claim_type="quantitative_result",
               reported_stats={"p_value": 0.03, "p_adjust": 0.2}),
        _claim("c06", {"kind": "gene_set", "label": "FAKE set", "defined_as": "FAKE_GENE_4 and FAKE_GENE_5"},
               "enriched_in", {"kind": "pathway_or_process", "label": "FAKE process"}, "increase", "cohort",
               comparison={"type": "two_group", "comparator": {"label": "all genes measured"}}),
        _claim("c07", {"kind": "measured_outcome", "label": "FAKE score"}, "predicts", PATIENTS, "increase", "cohort",
               comparison=DONORS, significance="not_tested", claim_type="quantitative_result",
               reported_stats={"auc": 0.8}),
        _claim("c08", {"kind": "rna", "id": TSC1, "label": "TSC1"}, "positively_associated_with", _outcome(2),
               "increase", "cohort", comparison=CONTINUOUS),
        _claim("c09", {"kind": "rna", "id": TSC1, "label": "TSC1"}, "negatively_associated_with", _outcome(3),
               "decrease", "cohort", comparison={"type": "survival", "comparator": {"label": "FAKE donors with low TSC1"}}),
    ]
    return _write(root, A, models, contexts, claims)


def _paper_b(root: Path) -> Path:
    """The same findings in the other form, an opposite result, and a control: the context_id `cohort` again, this
    time for another disease."""
    contexts = [
        _context("patients", disease_state=_disease(DISEASE)),
        _context("cohort", disease_state=_disease(OTHER_DISEASE)),
        _context("mice", MOUSE, model_id="m1", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
    ]
    claims = [
        _claim("c01", _gene(1), "differs_between", PATIENTS, "increase", "patients", comparison=DONORS,
               significance="significant", claim_type="quantitative_result", reported_stats={"p_value": 0.02}),
        _claim("c02", _gene(1), "positively_associated_with", _gene(2), "increase", "patients", comparison=CONTINUOUS,
               significance="significant", claim_type="quantitative_result", reported_stats={"r": 0.4, "p_value": 0.01}),
        _claim("c03", _gene(1), "negatively_associated_with", _gene(2), "decrease", "patients", comparison=CONTINUOUS,
               significance="significant", claim_type="quantitative_result", reported_stats={"r": -0.4, "p_value": 0.01},
               backed_by=["e_patients"], locator={"section": "Results", "figure_or_table": "Figure 2"}),
        _claim("c04", _gene(1), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS),
        _claim("c05", _outcome(2), "positively_associated_with", {"kind": "rna", "id": TSC1, "label": "SYNTH_GENE_B"},
               "increase", "patients", comparison=CONTINUOUS),
        _claim("c06", KNOCKOUT, "increases", _outcome(1), "increase", "mice", asserted_strength="causal",
               comparison={"type": "two_group", "comparator": {"label": "FAKE wild-type littermates"}}),
    ]
    return _write(root, B, [_model("m1", {"mode": "germline"})], contexts, claims)


@pytest.fixture(scope="module")
def papers(tmp_path_factory) -> Path:
    """The two version 0.2 entries beside the version 0.1 fixture entry."""
    base = tmp_path_factory.mktemp("kan156_papers")
    root = base / "papers"
    _paper_a(root)
    _paper_b(root)
    stage_synth_kan129_papers(base)
    return root


@pytest.fixture(scope="module")
def view(papers, views, reg) -> dict:
    return disease_view(DISEASE, papers, views, "open_core", reg)


def _by_id(entry: dict) -> dict:
    return {c["claim_id"]: c for c in entry["claims"]}


# The entries


def test_test_entries_are_valid_version_0_2(papers, reg):
    for paper_id in (A, B):
        assert validate_entry(papers / paper_id, reg=reg) == []
        assert entry_version(papers / paper_id) == "0.2"
    assert entry_version(papers / V01_ENTRY.name) == "0.1"


def test_an_unknown_schema_version_is_an_error(papers, views, reg, tmp_path):
    root = tmp_path / "papers"
    shutil.copytree(papers / A, root / A)
    doc = yaml.safe_load((root / A / "paper.yaml").read_text(encoding="utf-8"))
    (root / A / "paper.yaml").write_text(yaml.safe_dump({**doc, "schema_version": "0.5"}), encoding="utf-8")
    with pytest.raises(ValueError, match="schema_version '0.5'"):
        load_entries(root, reg)
    with pytest.raises(ValueError, match="schema_version '0.5'"):
        disease_view(DISEASE, root, views, "open_core", reg)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "registry").symlink_to(REPO_ROOT / "registry", target_is_directory=True)
    (repo / "papers").symlink_to(root, target_is_directory=True)
    with pytest.raises(ValueError, match="schema_version '0.5'"):
        compile_map(tmp_path, tmp_path / "a4b.sqlite", repo_root=repo)


def test_an_invalid_version_0_2_entry_is_an_error_not_a_skip(papers, reg, tmp_path):
    root = tmp_path / "papers"
    shutil.copytree(papers / A, root / A)
    doc = yaml.safe_load((root / A / "claims.yaml").read_text(encoding="utf-8"))
    doc["claims"][0]["direction"] = "decrease"
    (root / A / "claims.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="not a valid version 0.2 entry"):
        load_entries(root, reg)
    (root / A / "claims.yaml").unlink()
    with pytest.raises(FileNotFoundError, match="claims.yaml is missing"):
        load_entries(root, reg)


# The normaliser


def test_each_form_is_put_into_one_form_and_named(papers, reg):
    claims = _by_id(read_entry(papers / A, reg))
    kinds = {cid.split(".")[1]: [c["kind"] for c in item["changes"]] for cid, item in claims.items()}
    assert kinds == {
        "c01": [], "c02": [], "c03": ["stat_key", "difference_or_association"], "c04": ["association_order"],
        "c05": ["significance"], "c06": ["enrichment_direction"], "c07": ["predicts_direction"],
        "c08": ["association_order"], "c09": [],
    }
    c03, c04, c05 = (claims[f"{A}.{c}"]["normal"] for c in ("c03", "c04", "c05"))
    assert (c03["predicate"], c03["direction"], c03["reported_stats"]) == ("differs_between", "increase", {"p_value": 0.01})
    assert (c04["subject"]["label"], c04["object"]["label"]) == ("FAKE_GENE_1", "FAKE_GENE_2")
    assert c05["significance"] == "nominal"
    assert claims[f"{A}.c06"]["normal"]["direction"] == "present"
    assert claims[f"{A}.c07"]["normal"]["direction"] == "present"
    assert claims[f"{A}.c05"]["changes"] == [
        {"kind": "significance", "field": "significance", "from": "significant", "to": "nominal"}]


def test_the_stored_claim_is_not_changed(papers, reg):
    stored = yaml.safe_load((papers / A / "claims.yaml").read_text(encoding="utf-8"))["claims"]
    before = copy.deepcopy(stored)
    for claim in stored:
        normalise_claim(claim)
    assert stored == before
    for item, written in zip(read_entry(papers / A, reg)["claims"], before):
        assert item["stored"] == {**written, "claim_kind": "biological"}


def test_a_p_value_with_a_relation_is_read_with_its_relation():
    assert p_below({"value": 0.05, "relation": "below"}) is True
    assert p_below({"value": 0.05, "relation": "equal"}) is False and p_below(0.05) is False
    assert p_below(0.049) is True
    assert p_below({"value": 0.2, "relation": "below"}) is None
    assert p_below({"value": 0.01, "relation": "above"}) is None
    assert p_below({"value": 0.05, "relation": "above"}) is False


def _result(**stats) -> dict:
    return _claim("c", _gene(1), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS,
                  significance="significant", claim_type="quantitative_result", reported_stats=stats)


@pytest.mark.parametrize("stats, expected", [
    ({"p_value": {"value": 0.05, "relation": "below"}, "p_adjust": 0.2}, "nominal"),
    ({"p_value": 0.03, "p_adjust": {"value": 0.05, "relation": "below"}}, "significant"),
    ({"p_value": 0.2, "p_adjust": 0.4}, "not_significant"),
    ({"p_value": {"value": 0.2, "relation": "below"}, "p_adjust": 0.4}, "significant"),
    ({"p_value": 0.03, "p_adjust": {"value": 0.01, "relation": "above"}}, "significant"),
    ({"p_value": 0.03}, "significant"),
    ({"p_adjust": 0.2}, "significant"),
    ({"p_value": 0.03, "threshold_p": 0.001}, "significant"),
])
def test_significance_is_computed_only_from_a_raw_and_an_adjusted_p_that_decide_it(stats, expected):
    assert normalise_claim(_result(**stats))[0]["significance"] == expected


def test_a_significance_that_states_no_test_result_is_never_computed():
    claim = {**_result(p_value=0.03, p_adjust=0.2), "significance": "not_reported"}
    assert normalise_claim(claim)[0]["significance"] == "not_reported"


def test_spellings_of_a_statistic_move_to_its_key_and_its_form():
    normal, changes = normalise_claim(_result(p="<0.001", figure_stars="**", p_threshold=0.05, fdr=0.01, n_per_group=6))
    assert normal["reported_stats"] == {"p_value": {"value": 0.001, "relation": "below"}, "stars": 2,
                                        "threshold_p": 0.05, "p_adjust": 0.01, "n_per_group": 6}
    assert [(c["from"], c["to"]) for c in changes] == [
        ("p", "p_value"), ("figure_stars", "stars"), ("p_threshold", "threshold_p"), ("fdr", "p_adjust")]


def test_a_threshold_is_not_the_p_value_of_the_claim_and_stars_are_not_a_p_value():
    normal, _ = normalise_claim(_result(p_threshold=0.05, figure_stars="***", p_adjust=0.2))
    assert "p_value" not in normal["reported_stats"]
    assert normal["significance"] == "significant"
    assert normal["claim_type"] == "quantitative_result"
    bare, changes = normalise_claim(_result(p_threshold=0.05, figure_stars="***", read_from_figure=True))
    assert bare["claim_type"] == "qualitative_result"
    assert changes[-1] == {"kind": "claim_type", "field": "claim_type", "from": "quantitative_result",
                           "to": "qualitative_result"}


def test_two_spellings_of_one_statistic_are_left_as_written_and_counted():
    stats = {"p_value": 0.03, "p_adjust": 0.2, "q_value": 0.04}
    normal, changes = normalise_claim(_result(**stats))
    assert normal["reported_stats"] == stats and normal["significance"] == "significant"
    assert changes == [{"kind": "stat_key_conflict", "field": "reported_stats", "from": ["p_adjust", "q_value"],
                        "to": None}]
    normal, changes = normalise_claim(_result(p_value=0.03, fdr=0.2, q_value=0.04))
    assert normal["significance"] == "significant" and [c["kind"] for c in changes] == ["stat_key_conflict"]


def test_a_value_that_cannot_be_read_is_left_as_written_and_counted():
    for stats in ({"p": "about 0.05"}, {"p": 1.5}, {"figure_stars": "ns"}, {"fdr": {"value": 0.05}}):
        normal, changes = normalise_claim(_result(**stats))
        assert normal["reported_stats"] == stats
        assert [c["kind"] for c in changes if c["field"] == "reported_stats"] == ["stat_value_unreadable"]


def test_an_adjusted_p_the_check_does_not_type_is_read_or_left_and_counted():
    normal, changes = normalise_claim(_result(p_value=0.03, p_adjust=">0.05"))
    assert normal["reported_stats"]["p_adjust"] == {"value": 0.05, "relation": "above"}
    assert normal["significance"] == "nominal" and [c["kind"] for c in changes] == ["stat_key", "significance"]
    for bad in (None, "ns", {"value": 0.2}, [0.2], True):
        normal, changes = normalise_claim(_result(p_value=0.03, p_adjust=bad))
        assert normal["significance"] == "significant" and normal["reported_stats"]["p_adjust"] == bad
        assert [c["kind"] for c in changes] == ["stat_value_unreadable"]
    assert normalise_claim({**_result(), "reported_stats": {5: 1}})[0]["claim_type"] == "quantitative_result"


@pytest.mark.slow
def test_an_object_that_is_a_perturbation_is_read(reg, views, tmp_path):
    applied = {"action": "treatment", "entity": {"kind": "chemical", "label": "FAKE drug"}}
    claims = [_claim("c01", _gene(1), "associated_with", applied, "not_stated", "cohort", comparison=CONTINUOUS)]
    entry = _write(tmp_path / "papers", A, [], [_context("cohort", disease_state=_disease(DISEASE))], claims)
    assert validate_entry(entry, reg=reg) == []
    assert read_entry(entry, reg)["claims"][0]["changes"] == []
    v = disease_view(DISEASE, tmp_path / "papers", views, "open_core", reg)
    assert [c["claim_id"] for c in v["claims_not_linked"]] == [f"{A}.c01"]
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    (repo / "papers").symlink_to(tmp_path / "papers", target_is_directory=True)
    compile_map(tmp_path, tmp_path / "a4b.sqlite", repo_root=repo)
    conn = sqlite3.connect(tmp_path / "a4b.sqlite")
    try:
        assert conn.execute("SELECT object_id FROM claims").fetchall() == [("UNRESOLVED:FAKE drug",)]
    finally:
        conn.close()


@pytest.mark.parametrize("predicate, direction, comparison, expected", [
    ("negatively_associated_with", "decrease", DONORS, "differs_between"),
    ("associated_with", "not_stated", DONORS, "differs_between"),
    ("differs_between", "null", DONORS, "not_associated_with"),
    ("not_associated_with", "null", DONORS, "not_associated_with"),
    ("differs_between", "decrease", CONTINUOUS, "negatively_associated_with"),
    ("differs_between", "not_stated", CONTINUOUS, "associated_with"),
    ("differs_between", "increase", {"type": "survival", "comparator": {"label": "FAKE low group"}}, "positively_associated_with"),
    ("differs_between", "increase", {"type": "multi_level"}, "differs_between"),
    ("positively_associated_with", "increase", {"type": "multi_level"}, "positively_associated_with"),
    ("differs_between", "present", DONORS, "differs_between"),
    ("positively_associated_with", "increase", None, "positively_associated_with"),
])
def test_a_difference_between_groups_and_an_association_follow_the_comparison(predicate, direction, comparison, expected):
    claim = _claim("c", _gene(2), predicate, _gene(1), direction, "cohort")
    if comparison:
        claim["comparison"] = comparison
    assert normalise_claim(claim)[0]["predicate"] == expected


def test_the_order_of_an_association_ignores_case_and_reads_what_an_outcome_measures():
    lower = _claim("c", _gene(2), "associated_with", {"kind": "rna", "label": "fake_gene_1"}, "not_stated", "cohort",
                   comparison=CONTINUOUS)
    assert normalise_claim(lower)[0]["subject"]["label"] == "fake_gene_1"
    fraction = {"kind": "measured_outcome", "label": "abundance",
                "measures": {"kind": "cell_type", "label": "FAKE_TYPE_Z"}}
    measured = _claim("c", fraction, "associated_with", _gene(1), "not_stated", "cohort", comparison=CONTINUOUS)
    assert normalise_claim(measured)[0]["subject"] == _gene(1)
    survival = _claim("c", _gene(2), "negatively_associated_with", _outcome(1), "decrease", "cohort",
                      comparison={"type": "survival", "comparator": {"label": "FAKE donors with low FAKE_GENE_2"}})
    assert normalise_claim(survival) == (survival, [])


def test_enrichment_toward_the_comparator_and_a_prediction_with_no_auc_keep_their_direction():
    enrichment = _claim("c", {"kind": "gene_set", "label": "FAKE set", "defined_as": "FAKE_GENE_4"}, "enriched_in",
                        {"kind": "pathway_or_process", "label": "FAKE process"}, "decrease", "cohort", comparison=DONORS)
    assert normalise_claim(enrichment)[0]["direction"] == "decrease"
    prediction = _claim("c", _gene(1), "predicts", _outcome(1), "increase", "cohort", comparison=CONTINUOUS)
    assert normalise_claim(prediction)[0]["direction"] == "increase"
    prediction["reported_stats"] = {"c_index": 0.7}
    assert normalise_claim(prediction)[0]["direction"] == "present"


def test_a_claim_that_is_not_a_result_keeps_its_type():
    claim = _claim("c", _gene(1), "associated_with", _gene(2), "not_stated", "cohort", claim_type="interpretation")
    assert normalise_claim(claim)[0]["claim_type"] == "interpretation"


# The key


def test_equivalent_claims_of_two_papers_land_on_one_key(papers, reg):
    a, b = _by_id(read_entry(papers / A, reg)), _by_id(read_entry(papers / B, reg))
    key = lambda claims, paper, c: claims[f"{paper}.{c}"]["key"]
    assert key(a, A, "c03") == key(b, B, "c01")
    assert key(a, A, "c04") == key(b, B, "c02")
    assert key(a, A, "c08") == key(b, B, "c05")
    assert key(a, A, "c01") == key(b, B, "c06")
    assert len({item["key"] for item in a.values()}) == len(a)


def test_an_opposite_result_shares_the_key_and_keeps_its_direction(papers, reg):
    b = _by_id(read_entry(papers / B, reg))
    assert b[f"{B}.c03"]["key"] == b[f"{B}.c02"]["key"]
    assert (b[f"{B}.c03"]["normal"]["direction"], b[f"{B}.c02"]["normal"]["direction"]) == ("decrease", "increase")


def test_the_key_reads_the_content_of_the_context_not_its_id(papers, reg):
    a, b = _by_id(read_entry(papers / A, reg)), _by_id(read_entry(papers / B, reg))
    assert a[f"{A}.c03"]["stored"]["context_id"] == b[f"{B}.c04"]["stored"]["context_id"] == "cohort"
    assert a[f"{A}.c03"]["key"] != b[f"{B}.c04"]["key"]
    assert a[f"{A}.c01"]["key"] != a[f"{A}.c02"]["key"]
    human, mouse = _context("x", disease_state=_disease(DISEASE)), _context("y", MOUSE, disease_state=_disease(DISEASE))
    assert context_signature(human, None) == context_signature({**human, "context_id": "z", "sex": "female"}, None)
    assert context_signature(human, None) != context_signature(mouse, None)
    assert context_signature(mouse, None) != context_signature(mouse, _model("m", {"mode": "germline"}))
    claim = normalise_claim(_claim("c", _gene(1), "differs_between", PATIENTS, "increase", "x", comparison=DONORS))[0]
    other_comparator = {**claim, "comparison": {"type": "two_group", "comparator": {"label": "FAKE other donors"}}}
    assert claim_key(claim, "s") != claim_key(other_comparator, "s")
    assert claim_key(claim, "s") == claim_key({**claim, "direction": "decrease", "significance": "nominal"}, "s")
    levels = {**claim, "comparison": {"type": "multi_level"}}
    assert claim_key(levels, "s") == claim_key({**levels, "predicate": "positively_associated_with"}, "s")
    applied = _claim("c", KNOCKOUT, "increases", _outcome(1), "increase", "x")
    assert claim_key(applied, "s") == claim_key({**applied, "predicate": "no_effect_on", "direction": "null"}, "s")
    assert claim_key(applied, "s") != claim_key({**applied, "predicate": "required_for"}, "s")


# The map


@pytest.mark.slow
def test_the_compile_holds_both_versions_and_writes_what_was_normalised(papers, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("registry", "schema"):
        (root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    shutil.copytree(papers, root / "papers")
    (tmp_path / "vectors").mkdir()
    db = tmp_path / "out" / "a4b.sqlite"
    summary = compile_map(tmp_path / "vectors", db, repo_root=root)
    assert (summary["n_papers"], summary["n_claims"]) == (3, 17)
    expected = {"stat_key": 1, "difference_or_association": 1, "association_order": 2, "enrichment_direction": 1,
                "predicts_direction": 1, "significance": 1, "claim_type": 0}
    assert summary["normalisation"] == {"n_claims_read": 15, "n_claims_normalised": 6, "normalised": expected,
                                        "not_normalised": {"stat_key_conflict": 0, "stat_value_unreadable": 0}}
    written = json.loads(Path(summary["normalisation_report"]).read_text(encoding="utf-8"))
    assert Path(summary["normalisation_report"]).parent == db.parent
    assert {k: written[k] for k in summary["normalisation"]} == summary["normalisation"]
    assert [c["claim_id"] for c in written["claims"]] == [f"{A}.c0{n}" for n in (3, 4, 5, 6, 7, 8)]
    assert written["claims"][2]["changes"][0]["to"] == "nominal"

    conn = sqlite3.connect(db)
    try:
        as_written = dict(conn.execute("SELECT claim_id, predicate FROM claims"))
        normal = {r[0]: r[1:] for r in conn.execute(
            "SELECT claim_id, claim_key, predicate, direction, significance, normalised FROM claims_normalised")}
    finally:
        conn.close()
    assert len(as_written) == 17 and len(normal) == 15
    assert as_written[f"{A}.c03"] == "positively_associated_with"
    assert normal[f"{A}.c03"][1:] == ("differs_between", "increase", "significant", "stat_key,difference_or_association")
    assert normal[f"{A}.c03"][0] == normal[f"{B}.c01"][0]
    assert normal[f"{A}.c05"][3] == "nominal" and normal[f"{A}.c06"][2] == "present"
    assert "PMC9900129.c01" in as_written and "PMC9900129.c01" not in normal


@pytest.mark.slow
def test_a_compile_with_no_version_0_2_entry_says_that_nothing_was_normalised(tmp_path):
    root = tmp_path / "repo"
    (root / "papers").mkdir(parents=True)
    (root / "registry").symlink_to(REPO_ROOT / "registry", target_is_directory=True)
    shutil.copytree(V01_ENTRY, root / "papers" / V01_ENTRY.name)
    (tmp_path / "vectors").mkdir()
    summary = compile_map(tmp_path / "vectors", tmp_path / "a4b.sqlite", repo_root=root)
    assert summary["n_claims"] == 2
    assert summary["normalisation"]["n_claims_read"] == 0 and not any(summary["normalisation"]["normalised"].values())
    assert json.loads(Path(summary["normalisation_report"]).read_text(encoding="utf-8"))["claims"] == []


# The disease view


def test_the_view_reads_the_disease_from_the_context_and_from_the_model(view):
    assert (view["n_papers"], view["n_claims"]) == (3, 17)
    assert view["disease_values_seen"] == {DISEASE: 16, OTHER_DISEASE: 1}
    assert view["n_claims_recording_disease"] == 16
    linked = {lk["claim_id"] for lk in view["links"] if lk["link_type"] == "subject_perturbation"}
    assert linked == {f"{A}.c01", f"{A}.c02", f"{B}.c06", "PMC9900129.c01", "PMC9900129.c02"}
    assert {lk["human_gene_id"] for lk in view["links"] if lk["claim_id"] == f"{A}.c01"} == {TSC1}
    assert view["n_claims_linked"] == 5


def test_a_model_delivered_to_one_place_gives_no_tissue_row_and_is_named(view):
    rows = view["parts"]["tissues_affected"]["rows"]
    assert [r["term_id"] for r in rows] == [KIDNEY]
    assert set(rows[0]["claim_ids"]) == {f"{A}.c01", f"{B}.c06", "PMC9900129.c01", "PMC9900129.c02"}
    assert rows[0]["n_papers"] == 3
    left_out = [u for u in view["unresolved"]["tissue"] if u["claim_id"] == f"{A}.c02"]
    assert len(left_out) == 1 and "delivered conditional" in left_out[0]["reason"]
    assert f"{A}.c02" in render_disease_view(view) and "delivered conditional" in render_disease_view(view)


def test_equivalent_claims_of_two_papers_form_one_regulation_row(view):
    rows = [r for r in view["parts"]["genes_regulating"]["rows"] if r["object_id"] == "UNRESOLVED:FAKE_OUTCOME_1"]
    assert sorted(r["claim_ids"] for r in rows) == [[f"{A}.c01", f"{B}.c06"], [f"{A}.c02"]]
    both = next(r for r in rows if len(r["claim_ids"]) == 2)
    assert (both["n_papers"], both["predicate"], both["direction"], both["perturbation_kind"]) == (2, "increases", "increase", "knockout")
    assert both["perturbed_gene_id"] == TSC1_MOUSE and both["verification"] == "unverified"


def test_an_association_links_through_its_gene_whichever_way_it_was_written(view):
    links = {lk["claim_id"]: lk for lk in view["links"] if lk["link_type"] == OBSERVED}
    assert set(links) == {f"{A}.c08", f"{A}.c09", f"{B}.c05"}
    assert {links[c]["human_gene_id"] for c in links} == {TSC1}
    assert links[f"{A}.c08"]["status"] == "proposed" and links[f"{A}.c08"]["claim_verification"] == "unverified"
    assert not {lk["claim_id"] for lk in view["links"] if lk["link_type"] == "object_gene_associated"} & set(links)


def test_claims_that_record_the_disease_and_meet_no_edge_are_named_with_the_reason(view):
    reasons = {c["claim_id"]: c["reason"] for c in view["claims_not_linked"]}
    assert set(reasons) == {f"{A}.c0{n}" for n in range(3, 8)} | {f"{B}.c0{n}" for n in (1, 2, 3)}
    assert reasons[f"{A}.c03"] == NO_GENE_OBSERVED
    assert reasons[f"{A}.c06"] == "subject type is 'gene_set', not a perturbation"
    assert f"{B}.c04" not in reasons


def test_the_view_says_what_was_normalised_and_calls_nothing_confirmed(view):
    assert view["normalisation"]["n_claims_read"] == 15 and view["normalisation"]["n_claims_normalised"] == 6
    assert set(view["normalisation"]["normalised"]) == set(NORMALISED)
    assert set(view["normalisation"]["not_normalised"]) == set(NOT_NORMALISED)
    text = render_disease_view(view)
    assert "Version 0.2 claims read: 15, 6 put into normal form" in text and "significance 1" in text
    assert "confirmed" not in text.lower()


def test_a_view_of_version_0_1_entries_alone_prints_no_normalisation_line(views, reg, tmp_path):
    v = disease_view(DISEASE, stage_synth_kan129_papers(tmp_path), views, "open_core", reg)
    assert v["normalisation"]["n_claims_read"] == 0 and v["normalisation"]["claims"] == []
    assert "Version 0.2" not in render_disease_view(v)


def test_the_site_export_reads_version_0_2_entries(papers, views, reg, tmp_path):
    summary = export_site_data([DISEASE], papers, views, tmp_path / "site", reg=reg)
    data = json.loads((tmp_path / "site" / summary["diseases"][0]["file"]).read_text(encoding="utf-8"))
    sentences = {c["claim_id"]: c["sentence"] for c in data["claims"]}
    assert {f"{A}.c01", f"{A}.c03", f"{B}.c06"} <= set(sentences)
    assert sentences[f"{A}.c03"].startswith("FAKE_GENE_1 changes FAKE disease A")


# Observations in a disease, and the claims map

C, D, E, F = "PMC0000563", "PMC0000564", "PMC0000565", "PMC0000566"
TSC1_RNA = {"kind": "rna", "id": TSC1, "label": "SYNTH_GENE_B"}
MTOR = SYNTH_GENE_R


def _paper_c(root: Path) -> Path:
    """An observation on a backbone gene in the disease, the same gene in a context with no disease, a perturbation
    of the gene in a model of the disease, and an observation on a gene the open core does not associate with it."""
    contexts = [_context("patients", disease_state=_disease(DISEASE)), _context("untyped"),
                _context("mice", MOUSE, model_id="m1", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}])]
    claims = [
        _claim("c01", TSC1_RNA, "positively_associated_with", PATIENTS, "increase", "patients", comparison=DONORS),
        _claim("c02", TSC1_RNA, "negatively_associated_with", _outcome(1), "decrease", "untyped",
               comparison={"type": "survival", "comparator": {"label": "FAKE donors with low SYNTH_GENE_B"}}),
        _claim("c03", KNOCKOUT, "increases", _outcome(1), "increase", "mice", asserted_strength="causal",
               comparison={"type": "two_group", "comparator": {"label": "FAKE wild-type littermates"}}),
        _claim("c04", {"kind": "rna", "id": MTOR, "label": "SYNTH_GENE_R"}, "differs_between", PATIENTS, "increase",
               "patients", comparison=DONORS),
    ]
    return _write(root, C, [_model("m1", {"mode": "germline"})], contexts, claims)


def _claims_map_schema() -> dict:
    schema = json.loads(site.SCHEMA_FILE.read_text(encoding="utf-8"))
    return {"$defs": schema["$defs"], "$ref": "#/$defs/claimsMap"}


def test_an_observation_in_the_disease_links_with_its_own_type_apart_from_perturbations(views, reg, tmp_path):
    import jsonschema
    root = tmp_path / "papers"
    assert validate_entry(_paper_c(root), reg=reg) == []
    v = disease_view(DISEASE, root, views, "open_core", reg)

    observed = [lk for lk in v["links"] if lk["claim_id"] == f"{C}.c01"]
    assert observed and {lk["link_type"] for lk in observed} == {OBSERVED}
    assert {(lk["human_gene_id"], lk["grade"], lk["predicate"], lk["direction"], lk["significance"])
            for lk in observed} == {(TSC1, "same_gene", "differs_between", "increase", "not_reported")}
    perturbed = [lk for lk in v["links"] if lk["claim_id"] == f"{C}.c03"]
    assert {(lk["link_type"], lk["claim_gene_id"], lk["human_gene_id"]) for lk in perturbed} == {
        ("subject_perturbation", TSC1_MOUSE, TSC1)}
    assert (v["n_claims_linked"], v["n_claims_observed"]) == (1, 1)
    [elsewhere] = v["claims_not_linked"]
    assert elsewhere["claim_id"] == f"{C}.c04" and elsewhere["reason"].startswith("an observation on ")
    assert f"({MTOR}): neither these genes nor their human orthologs are associated with {DISEASE}" in elsewhere["reason"]
    rows = v["parts"]["tissues_affected"]["rows"] + v["parts"]["genes_regulating"]["rows"]
    assert rows and all(f"{C}.c01" not in r["claim_ids"] for r in rows)
    assert v["claims_without_disease"] == [{"claim_id": f"{C}.c02", "paper_id": C, "reason": NO_DISEASE}]
    text = render_disease_view(v)
    assert "1 as an observation on a gene associated with it" in text
    assert "direction increase, significance not_reported" in text and f"{C}.c02" in text

    out = tmp_path / "site"
    export_site_data([DISEASE], root, views, out, reg=reg)
    data = json.loads((out / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(json.loads(site.SCHEMA_FILE.read_text())).iter_errors(data)) == []
    tsc1 = next(g for g in data["genes"] if g["gene_id"] == TSC1)
    linked = {c["claim_id"]: c for c in tsc1["linked_claims"]}
    assert linked[f"{C}.c01"]["link_type_label"] == (
        "measured in patients, samples or models with this disease, not an experiment on this gene")
    assert (linked[f"{C}.c01"]["direction_label"], linked[f"{C}.c01"]["significance_label"]) == (
        "an increase", "tested, with the result not given")
    assert "direction" not in linked[f"{C}.c03"]
    gene_node = next(n["id"] for n in data["map"]["nodes"] if n["ref"].get("gene_id") == TSC1)
    to_gene = [ed for ed in data["map"]["edges"] if ed["target"] == gene_node and ed["kind"] == "claim"]
    assert sorted((ed.get("observed", False), ed["claim_ids"]) for ed in to_gene) == [
        (False, [f"{C}.c03"]), (True, [f"{C}.c01"])]
    _, panels, _ = site._panels(data)
    assert any("not an experiment on this gene" in line for ed in to_gene if ed.get("observed")
               for line in panels[ed["id"]]["lines"])
    claims = {c["claim_id"]: c for c in data["claims"]}
    assert claims[f"{C}.c04"]["not_linked_reason"] == (
        "The claim is an observation in this disease, on genes the databases used here do not associate with it.")
    assert "not an experiment on this gene" in site.render_disease_page(data)
    assert "confirmed" not in json.dumps(data).lower()


def _link_of(cmap: dict, claim_id: str) -> dict:
    [link] = [lk for lk in cmap["links"] if any(c["claim_id"] == claim_id for p in lk["papers"] for c in p["claims"])]
    return link


def test_the_claims_map_joins_equivalent_claims_of_two_papers_into_one_edge(papers, views, reg, tmp_path):
    import jsonschema
    out = tmp_path / "site"
    summary = export_site_data([DISEASE], papers, views, out, reg=reg)
    cmap = json.loads((out / "claims_map.json").read_text(encoding="utf-8"))
    assert list(jsonschema.Draft202012Validator(_claims_map_schema()).iter_errors(cmap)) == []
    assert json.loads((out / "index.json").read_text(encoding="utf-8"))["claims_map"] == "claims_map.json"
    assert summary["claims_map"]["links"] == len(cmap["links"]) == cmap["counts"]["links"]
    assert len({lk["key"] for lk in cmap["links"]}) == len(cmap["links"])

    both = _link_of(cmap, f"{A}.c08")
    assert (both["status"], both["n_papers"], both["independence_rule"], both["directions_agree"]) == (
        "edge", 2, "different_paper_ids", True)
    assert [(p["paper_id"], p["year"], p["dataset_ids"], [c["claim_id"] for c in p["claims"]]) for p in both["papers"]] == [
        (A, 2026, None, [f"{A}.c08"]), (B, 2026, None, [f"{B}.c05"])]
    assert both["predicate_family"] == "associated_with" and both["directed"] is False
    assert (both["source"], both["target"]) == ("measured_outcome:fake_outcome_2", f"rna:{TSC1}")
    knockout = _link_of(cmap, f"{A}.c01")
    assert (knockout["status"], knockout["n_papers"], knockout["directed"]) == ("edge", 2, True)
    assert knockout["source"] == f"perturbation:knockout gene:{TSC1_MOUSE}"

    # Unresolved genes and diseases are scoped to their paper, and so is every link that names one.
    alone, other = _link_of(cmap, f"{A}.c03"), _link_of(cmap, f"{B}.c01")
    assert alone is not other and (alone["status"], alone["n_papers"]) == (other["status"], other["n_papers"]) == ("claim", 1)
    assert (alone["source"], alone["target"]) == (f"{A}:rna:fake_gene_1", f"{A}:disease:fake disease a")
    assert other["source"] == f"{B}:rna:fake_gene_1"
    opposite = _link_of(cmap, f"{B}.c02")
    assert opposite is _link_of(cmap, f"{B}.c03") and opposite is not _link_of(cmap, f"{A}.c04")
    assert (opposite["status"], opposite["n_claims"], opposite["directions"], opposite["directions_agree"]) == (
        "claim", 2, ["decrease", "increase"], False)
    assert cmap["counts"]["edge"] == sum(lk["status"] == "edge" for lk in cmap["links"]) == 2
    assert cmap["counts"]["claim"] == len(cmap["links"]) - 2 and cmap["counts"]["claims"] == 15

    nodes = {n["id"]: n for n in cmap["nodes"]}
    assert (nodes[f"rna:{TSC1}"]["n_claims"], nodes[f"rna:{TSC1}"]["n_papers"]) == (3, 2)
    assert (nodes[f"rna:{TSC1}"]["kind"], nodes[f"rna:{TSC1}"]["has_registry_id"]) == ("gene", True)
    assert (nodes[knockout["source"]]["n_claims"], nodes[knockout["source"]]["n_papers"]) == (3, 2)
    assert (nodes["measured_outcome:fake_outcome_1"]["n_papers"], nodes[f"{A}:rna:fake_gene_1"]["n_papers"]) == (2, 1)
    assert nodes[f"{A}:rna:fake_gene_1"]["has_registry_id"] is False and "rna:fake_gene_1" not in nodes
    assert all(n["n_papers"] == 1 for n in cmap["nodes"] if not n["has_registry_id"] and n["kind"] != "measured_outcome")
    process = nodes["pathway_or_process:fake process"]
    assert (process["kind"], process["kind_label"]) == ("other", "pathway or process")
    assert {n["kind"] for n in cmap["nodes"]} == {"gene", "disease", "measured_outcome", "gene_set", "other",
                                                  "drug_or_perturbation"}
    assert cmap["left_out"] == [{"paper_id": "PMC9900129", "claim_id": f"PMC9900129.c0{n}", "reason": site.V01_LEFT_OUT}
                                for n in (1, 2)]
    assert "confirmed" not in json.dumps(cmap).lower()


def test_claims_map_nodes_keep_kinds_and_sources_apart_and_join_only_what_an_id_or_a_free_label_names(reg, tmp_path):
    root = tmp_path / "papers"
    contexts = [_context("patients", disease_state=_disease(DISEASE))]
    process = {"kind": "pathway_or_process", "label": "FAKE shared term"}
    all_genes = {"type": "two_group", "comparator": {"label": "all genes measured"}}
    unindexed = "NCBITaxon:99999999"
    assert reg.get(unindexed) is None
    first = [
        _claim("c01", {"kind": "gene_set", "source": "FAKE_DB_A", "id": "FAKE_SET_1", "label": "FAKE set A"},
               "enriched_in", process, "present", "patients", comparison=all_genes),
        _claim("c02", {"kind": "gene_set", "source": "FAKE_DB_B", "id": "FAKE_SET_1", "label": "FAKE set B"},
               "enriched_in", {"kind": "cellular_component", "label": "FAKE shared term"}, "present", "patients",
               comparison=all_genes),
        _claim("c03", {"kind": "organism", "id": unindexed, "label": "FAKE organism"}, "occurs_in",
               {"kind": "other", "label": "FAKE site", "description": "FAKE description"}, "present", "patients"),
        _claim("c04", {"kind": "measured_outcome", "label": "FAKE Overall  Survival"}, "positively_associated_with",
               TSC1_RNA, "increase", "patients", comparison=CONTINUOUS),
        _claim("c05", TSC1_RNA, "positively_associated_with", {"kind": "measured_outcome", "label": "Z FAKE score"},
               "increase", "patients", comparison=CONTINUOUS),
    ]
    second = [
        _claim("c01", {"kind": "gene_set", "source": "FAKE_DB_A", "id": "FAKE_SET_1", "label": "FAKE set A again"},
               "enriched_in", {"kind": "pathway_or_process", "label": "fake SHARED term"}, "present", "patients",
               comparison=all_genes),
        _claim("c02", {"kind": "measured_outcome", "label": "fake overall survival"}, "positively_associated_with",
               TSC1_RNA, "increase", "patients", comparison=CONTINUOUS),
        _claim("c03", {"kind": "organism", "id": unindexed, "label": "FAKE organism"}, "occurs_in",
               {"kind": "other", "label": "FAKE site", "description": "FAKE description"}, "present", "patients"),
    ]
    for paper, claims in ((D, first), (E, second)):
        assert validate_entry(_write(root, paper, [], contexts, claims), reg=reg) == []
    cmap = site.claims_map(*site.claims_map_input(root, reg), reg)
    nodes = {n["id"]: n for n in cmap["nodes"]}

    gene_sets = sorted(n["id"] for n in cmap["nodes"] if n["kind"] == "gene_set")
    assert gene_sets == ["gene_set:FAKE_DB_A:FAKE_SET_1", "gene_set:FAKE_DB_B:FAKE_SET_1"]
    assert nodes["gene_set:FAKE_DB_A:FAKE_SET_1"]["n_papers"] == 2
    assert not any(nodes[g]["has_registry_id"] for g in gene_sets)
    assert (nodes["pathway_or_process:fake shared term"]["n_papers"], nodes["cellular_component:fake shared term"]["kind"]) == (
        2, "other")
    assert _link_of(cmap, f"{D}.c01") is _link_of(cmap, f"{E}.c01")
    assert [n for n in nodes if unindexed in n] == [f"{D}:organism:{unindexed}", f"{E}:organism:{unindexed}"]
    assert not nodes[f"{D}:organism:{unindexed}"]["has_registry_id"]
    assert {f"{D}:other:fake site", f"{E}:other:fake site"} <= set(nodes)
    assert _link_of(cmap, f"{D}.c03") is not _link_of(cmap, f"{E}.c03")
    survival = _link_of(cmap, f"{D}.c04")
    assert survival is _link_of(cmap, f"{E}.c02") and survival["status"] == "edge"
    assert survival["source"] == "measured_outcome:fake overall survival"
    score = _link_of(cmap, f"{D}.c05")
    assert score["directed"] is False and score["source"] < score["target"]
    assert (score["source"], score["target"]) == ("measured_outcome:z fake score", f"rna:{TSC1}")


@pytest.mark.slow
def test_the_claims_map_is_the_one_the_compiled_table_gives(papers, views, reg, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    for name in ("registry", "schema"):
        (root / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    shutil.copytree(papers, root / "papers")
    (tmp_path / "vectors").mkdir()
    db = tmp_path / "a4b.sqlite"
    compile_map(tmp_path / "vectors", db, repo_root=root)
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rows = [dict(r) for r in conn.execute("SELECT * FROM claims_normalised")]
        years = dict(conn.execute("SELECT paper_id, year FROM papers").fetchall())
        left_out = [{"paper_id": r["paper_id"], "claim_id": r["claim_id"], "reason": site.V01_LEFT_OUT}
                    for r in conn.execute("SELECT paper_id, claim_id FROM claims WHERE claim_id NOT IN "
                                          "(SELECT claim_id FROM claims_normalised)")]
    finally:
        conn.close()
    export_site_data([DISEASE], papers, views, tmp_path / "site", reg=reg)
    exported = json.loads((tmp_path / "site" / "claims_map.json").read_text(encoding="utf-8"))
    # Direct entry-backed claims_map matches exported claims_map.json including all additive fields
    assert json.loads(json.dumps(site.claims_map(*site.claims_map_input(papers, reg), reg))) == exported
    exp_claims = {
        cl["claim_id"]: cl
        for lk in exported["links"]
        for p in lk["papers"]
        for cl in p["claims"]
    }
    assert all("access_status" in p for lk in exported["links"] for p in lk["papers"])
    assert exp_claims[f"{B}.c03"]["locator"] == {"section": "Results", "figure_or_table": "Figure 2"}
    assert exp_claims[f"{B}.c03"]["reported_stats"] == {"r": -0.4, "p_value": 0.01}
    assert exp_claims[f"{A}.c04"]["reported_stats"] == {"r": 0.5, "p_value": {"value": 0.05, "relation": "below"}}
    # Compiled claims_normalised table omits entry-level display/evidence extras; strip them before SQLite parity check
    for lk in exported["links"]:
        lk["context"].pop("strain_or_population", None)
        for p in lk["papers"]:
            p.pop("access_status", None)
            for cl in p["claims"]:
                for k in ("locator", "reported_stats", "quote", "quote_withheld"):
                    cl.pop(k, None)
    assert json.loads(json.dumps(site.claims_map(rows, years, left_out, reg))) == exported


def _with_datasets(entry: Path, datasets: list[dict]) -> Path:
    doc = yaml.safe_load((entry / "experiments.yaml").read_text(encoding="utf-8"))
    for x in doc["experiments"]:
        x["datasets"] = datasets
    (entry / "experiments.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return entry


def _deposit(dataset_id: str | None) -> dict:
    if dataset_id is None:
        return {"use": "reused", "described_as": "FAKE cohort named with no accession", "source_kind": "consortium",
                "locatable": False}
    return {"dataset_id": dataset_id, "use": "reused", "described_as": "FAKE cohort", "source_kind": "repository",
            "locatable": True, "repository": "FAKE repository"}


@pytest.mark.parametrize("second, rule, status", [
    ("FAKE_DATASET_1", "different_datasets", "claim"),
    ("fake_dataset_1", "different_datasets", "claim"),
    ("FAKE_DATASET_2", "different_datasets", "edge"),
    (None, "different_datasets", "edge"),
])
def test_two_papers_on_the_same_data_are_one_independent_source(reg, tmp_path, second, rule, status):
    root = tmp_path / "papers"
    contexts = [_context("patients", disease_state=_disease(DISEASE))]
    for paper, dataset in ((D, "FAKE_DATASET_1"), (E, second)):
        claim = _claim("c01", TSC1_RNA, "differs_between", _disease(DISEASE), "increase", "patients", comparison=DONORS)
        assert validate_entry(_with_datasets(_write(root, paper, [], contexts, [claim]), [_deposit(dataset)]),
                              reg=reg) == []
    cmap = site.claims_map(*site.claims_map_input(root, reg), reg)
    [link] = cmap["links"]
    assert (link["independence_rule"], link["status"], link["n_papers"]) == (rule, status, 2)
    assert cmap["counts"]["links_by_independence_rule"][rule] == 1 and cmap["counts"]["left_out"] == 0
    assert [p["dataset_ids"] for p in link["papers"]] == [["FAKE_DATASET_1"], [second] if second else None]


def _paper_on(root: Path, paper_id: str, experiments: dict[str, list], claims: dict[str, tuple[list, str]],
              accession: str | None = None) -> Path:
    """An entry whose claims, all TSC1 higher in the disease than in donors, rest on experiments that name the given
    dataset IDs (none for an empty list); `accession` is written in one more experiment that no claim rests on."""
    def experiment(eid: str, dataset_ids: list) -> dict:
        x = {"experiment_id": eid, "locator": "Figure 1", "assay": "UNRESOLVED:FAKE assay", "design": "case_control",
             "context_id": "patients", "reported_n": "not_reported", "reported_unit": "not_reported",
             "data_availability": {"kind": "deposited_accession", "accession_or_file": "; ".join(dataset_ids)}
             if dataset_ids else {"kind": "not_deposited", "accession_or_file": None}}
        return {**x, "datasets": [_deposit(d) for d in dataset_ids]} if dataset_ids else x
    claim_list = [_claim(cid, TSC1_RNA, "differs_between", _disease(DISEASE), direction, "patients", comparison=DONORS,
                         backed_by=backed_by) for cid, (backed_by, direction) in claims.items()]
    dest = _write(root, paper_id, [], [_context("patients", disease_state=_disease(DISEASE))], claim_list)
    doc = yaml.safe_load((dest / "experiments.yaml").read_text(encoding="utf-8"))
    doc["experiments"] = [experiment(eid, ids) for eid, ids in experiments.items()]
    if accession:
        doc["experiments"].append({**experiment("e_other", []), "data_availability": {
            "kind": "deposited_accession", "accession_or_file": accession}})
    (dest / "experiments.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return dest


@pytest.mark.parametrize("first, second, status, rule", [
    # A on D1; B on D1 again and on a new cohort D2 in a second claim: (A.c01, B.c02) count as two.
    (({"e1": ["FAKE_DATASET_1"]}, {"c01": (["e1"], "increase")}),
     ({"e1": ["FAKE_DATASET_1"], "e2": ["FAKE_DATASET_2"]}, {"c01": (["e1"], "increase"), "c02": (["e2"], "increase")}),
     "edge", "different_datasets"),
    # A deposits D1 and adds an assay with no data named; B reanalyses D1 alone: one source.
    (({"e1": ["FAKE_DATASET_1"], "e2": []}, {"c01": (["e1"], "increase"), "c02": (["e2"], "increase")}),
     ({"e1": ["FAKE_DATASET_1"]}, {"c01": (["e1"], "increase")}),
     "claim", "different_datasets"),
    # One claim of B on D1 and D2 against A on D1 shares D1.
    (({"e1": ["FAKE_DATASET_1"]}, {"c01": (["e1"], "increase")}),
     ({"e1": ["FAKE_DATASET_1"], "e2": ["FAKE_DATASET_2"]}, {"c01": (["e1", "e2"], "increase")}),
     "claim", "different_datasets"),
    # Independent claims that disagree in direction make no edge.
    (({"e1": ["FAKE_DATASET_1"]}, {"c01": (["e1"], "increase")}),
     ({"e1": ["FAKE_DATASET_2"]}, {"c01": (["e1"], "decrease")}),
     "claim", "different_datasets"),
    # No dataset named behind either claim: different paper IDs.
    (({"e1": []}, {"c01": (["e1"], "increase")}), ({"e1": []}, {"c01": (["e1"], "increase")}),
     "edge", "different_paper_ids"),
])
def test_independence_is_decided_per_pair_of_claims_and_an_edge_needs_a_pair_that_agrees(reg, tmp_path, first, second,
                                                                                          status, rule):
    root = tmp_path / "papers"
    for paper, (experiments, claims) in ((D, first), (E, second)):
        assert validate_entry(_paper_on(root, paper, experiments, claims), reg=reg) == []
    cmap = site.claims_map(*site.claims_map_input(root, reg), reg)
    [link] = cmap["links"]
    assert (link["status"], link["independence_rule"], link["n_papers"]) == (status, rule, 2)


def test_a_dataset_named_anywhere_in_the_other_entry_is_shared_data(reg, tmp_path):
    root = tmp_path / "papers"
    _paper_on(root, D, {"e1": ["FAKE_DATASET_9"]}, {"c01": (["e1"], "increase")})
    _paper_on(root, E, {"e1": []}, {"c01": (["e1"], "increase")}, accession="see fake_dataset_9 (FAKE repository)")
    for paper in (D, E):
        assert validate_entry(root / paper, reg=reg) == []
    rows, years, left_out = site.claims_map_input(root, reg)
    assert {r["paper_id"]: json.loads(r["entry_dataset_ids"]) for r in rows} == {
        D: ["FAKE_DATASET_9"], E: ["FAKE_DATASET_9"]}
    [link] = site.claims_map(rows, years, left_out, reg)["links"]
    assert (link["status"], link["independence_rule"]) == ("claim", "different_datasets")
    assert [p["dataset_ids"] for p in link["papers"]] == [["FAKE_DATASET_9"], None]


def test_a_perturbation_written_as_the_object_keeps_its_action_and_links_as_the_perturbation(views, reg, tmp_path):
    root = tmp_path / "papers"
    treatment = {"action": "treatment", "entity": {"kind": "chemical", "label": "FAKE drug"}}
    ic50 = {"kind": "measured_outcome", "label": "IC50", "measures": {"kind": "chemical", "label": "FAKE inhibitor"}}
    wild_type = {"type": "two_group", "comparator": {"label": "FAKE wild-type littermates"}}
    contexts = [_context("ko", MOUSE, model_id="m1", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
                _context("patients", disease_state=_disease(DISEASE))]
    claims = [
        _claim("c01", _outcome(1), "positively_associated_with", KNOCKOUT, "increase", "ko", comparison=CONTINUOUS),
        _claim("c02", _gene(1), "associated_with", treatment, "not_stated", "patients", comparison=CONTINUOUS),
        _claim("c03", KNOCKOUT, "decreases", ic50, "decrease", "ko", comparison=wild_type, asserted_strength="causal"),
        _claim("c04", _gene(1), "differs_between", treatment, "increase", "patients", comparison=DONORS),
    ]
    entry = _write(root, F, [_model("m1", {"mode": "germline"})], contexts, claims)
    assert validate_entry(entry, reg=reg) == []
    v = disease_view(DISEASE, root, views, "open_core", reg)
    assert {(lk["link_type"], lk["human_gene_id"]) for lk in v["links"] if lk["claim_id"] == f"{F}.c01"} == {
        ("subject_perturbation", TSC1)}
    assert not [lk for lk in v["links"] if lk["link_type"] == "object_gene_associated"]
    sentences = {c["claim_id"]: site.claim_sentence(reg, c)[0] for c in read_view_entry(entry, reg)["claims"]}
    assert sentences[f"{F}.c01"] == "Knockout of Synth_b is positively associated with FAKE_OUTCOME_1 (an increase)."
    assert sentences[f"{F}.c02"] == "Treatment of FAKE drug is associated with FAKE_GENE_1."
    assert sentences[f"{F}.c03"] == "Knockout of Synth_b decreases IC50 of FAKE inhibitor."
    assert sentences[f"{F}.c04"] == "FAKE_GENE_1 changes treatment of FAKE drug (an increase)."
    [row] = [r for r in v["parts"]["genes_regulating"]["rows"] if f"{F}.c03" in r["claim_ids"]]
    assert row["object_id"] == "UNRESOLVED:IC50 of FAKE inhibitor"


G, H = "PMC0000567", "PMC0000568"
RPS6_MOUSE = "ENSMUSG00000028495"
CONTRAST = "GSE000001.ko_vs_wt"


def _with_links(entry: Path, claim_ids: list[str]) -> Path:
    doc = {"schema_version": "0.2", "paper_id": entry.name, "links": [
        {"claim_id": cid, "contrast_id": CONTRAST, "link_status": "proposed", "link_type": "same_experiment",
         "variable_match": "exact", "context_match": "exact", "modality_match": "same", "feature_id": RPS6_MOUSE}
        for cid in claim_ids]}
    (entry / "links.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return entry


def _vectors(root: Path) -> Path:
    import pandas as pd
    import pyarrow as pa
    import pyarrow.parquet as pq
    vec = root / "GSE000001"
    vec.mkdir(parents=True)
    row = {"contrast_id": CONTRAST, "feature_id": RPS6_MOUSE, "model_id": "m1_replicate_adjusted",
           "model_status": "estimable", "effect": 1.5, "std_error": 0.2, "p_value": 0.001, "q_value": 0.01,
           "n_units_case": 4, "n_units_ref": 4, "effect_metric": "log2_fc",
           "normalization_method": "deseq2_median_of_ratios", "normalization_flag": "ok", "measured": True}
    pq.write_table(pa.Table.from_pandas(pd.DataFrame([row])), vec / f"{CONTRAST}.parquet")
    (vec / "receipt.json").write_text(json.dumps({"dataset_id": "GSE000001", "soft_flags": [],
                                                  "vector_files": [f"{CONTRAST}.parquet"]}), encoding="utf-8")
    return root


def _healthy_paper(root: Path) -> Path:
    """A knockout of Tsc1 in cultured cells from healthy mice, its delivery on the experiment, and a link to a contrast."""
    context = _context("healthy_wt", MOUSE, anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
                       model_system="animal_primary_ex_vivo", disease_state="healthy")
    claim = _claim("c01", KNOCKOUT, "increases", {"kind": "rna", "id": RPS6_MOUSE, "label": "Rps6"}, "increase",
                   "healthy_wt", comparison={"type": "two_group", "comparator": {"label": "FAKE wild-type"}},
                   asserted_strength="causal", backed_by=["e1"])
    dest = _write(root, G, [], [context], [claim])
    doc = yaml.safe_load((dest / "experiments.yaml").read_text(encoding="utf-8"))
    doc["experiments"] = [{
        "experiment_id": "e1", "locator": "Figure 1", "assay": "UNRESOLVED:FAKE assay",
        "design": "controlled_laboratory_experiment", "context_id": "healthy_wt",
        "variable": {**KNOCKOUT, "delivery": {"mode": "in_culture"}}, "reported_n": 6,
        "reported_unit": "independent_culture",
        "data_availability": {"kind": "deposited_accession", "accession_or_file": "GSE000001"}}]
    (dest / "experiments.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return _with_links(dest, ["c01"])


@pytest.mark.slow
def test_a_healthy_sample_records_no_disease_and_its_links_are_read_and_compiled(views, reg, tmp_path):
    root = tmp_path / "papers"
    entry = _healthy_paper(root)
    model_entry = _with_links(_write(
        root, H, [_model("m1", {"mode": "germline"})],
        [_context("ko", MOUSE, model_id="m1", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}])],
        [_claim("c01", KNOCKOUT, "increases", {"kind": "rna", "id": RPS6_MOUSE, "label": "Rps6"}, "increase", "ko",
                comparison={"type": "two_group", "comparator": {"label": "FAKE wild-type"}},
                asserted_strength="causal")]), ["c01"])
    for e in (entry, model_entry):
        assert validate_entry(e, reg=reg) == []
    assert read_entry(entry, reg)["links"][0]["claim_id"] == f"{G}.c01"
    assert read_view_entry(entry, reg)["experiments"]["e1"]["variable"]["method"] == "in_culture"

    v = disease_view(DISEASE, root, views, "open_core", reg)
    assert v["n_claims_linked"] == 1
    assert v["n_gene_only_claims"] == 1
    assert v["claims_without_disease"] == []
    assert v["disease_values_seen"] == {"healthy": 1, DISEASE: 1}
    assert {c["claim_id"] for g in v["parts"]["genes_associated"]["rows"]
            for c in g.get("gene_only_linked_claims", [])} == {f"{G}.c01"}
    v = disease_view(DISEASE, root, views, "open_core", reg, vectors_dir=_vectors(tmp_path / "vectors"))
    assert v["n_gene_only_claims"] == 1
    assert {c["claim_id"] for g in v["parts"]["genes_associated"]["rows"]
            for c in g.get("gene_only_linked_claims", [])} == {f"{G}.c01"}

    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    (repo / "papers").symlink_to(root, target_is_directory=True)
    (tmp_path / "no_vectors").mkdir()
    compile_map(tmp_path / "no_vectors", tmp_path / "a4b.sqlite", repo_root=repo)
    conn = sqlite3.connect(tmp_path / "a4b.sqlite")
    try:
        assert sorted(conn.execute("SELECT claim_id, contrast_id FROM links").fetchall()) == [
            (f"{G}.c01", CONTRAST), (f"{H}.c01", CONTRAST)]
    finally:
        conn.close()


def test_a_conditional_model_says_why_it_gives_no_row_and_a_repeated_id_counts_once(views, reg, tmp_path):
    root, again = tmp_path / "cond" / "papers", tmp_path / "dup" / "papers"
    model = _model("m_cond", {"mode": "conditional", "driver": {"label": "FAKE driver"}})
    model["models_disease"] *= 2
    places = {"anatomy": [{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}],
              "cell_type": [{"kind": "cell_type", "id": "CL:0000057", "label": "fibroblast"}]}
    wild_type = {"type": "two_group", "comparator": {"label": "FAKE wild-type littermates"}}
    claim = _claim("c01", KNOCKOUT, "increases", _outcome(1), "increase", "cond", comparison=wild_type,
                   asserted_strength="causal")
    assert validate_entry(_write(root, F, [model], [_context("cond", MOUSE, model_id="m_cond", **places)], [claim]),
                          reg=reg) == []
    v = disease_view(DISEASE, root, views, "open_core", reg)
    assert v["disease_values_seen"] == {DISEASE: 1}
    export_site_data([DISEASE], root, views, tmp_path / "site", reg=reg)
    data = json.loads((tmp_path / "site" / f"{SYNTH_DISEASE_RAW}.json").read_text(encoding="utf-8"))
    for kind, label in (("tissue", "tissue"), ("cell_type", "cell type")):
        reason = data["tissues"][kind]["empty_reason"]
        assert "model delivered conditional" in reason and f"do not record a {label}" not in reason

    duplicated = _context("cond", MOUSE, model_id="m_cond", disease_state=_disease(DISEASE),
                          anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "FAKE renal cortex"},
                                   {"kind": "anatomy", "id": KIDNEY, "label": "FAKE renal medulla"}])
    model["delivery"] = {"mode": "germline"}
    assert validate_entry(_write(again, F, [model], [duplicated], [claim]), reg=reg) == []
    v = disease_view(DISEASE, again, views, "open_core", reg)
    assert v["disease_values_seen"] == {DISEASE: 1}
    [row] = v["parts"]["tissues_affected"]["rows"]
    assert (row["n_claims"], row["claim_ids"]) == (1, [f"{F}.c01"])


def _stats_claim(stats: dict, **more) -> dict:
    return _claim("c01", _gene(1), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS,
                  reported_stats=stats, **{"significance": "significant", **more})


@pytest.mark.parametrize("key", ["p", "p_value", "p_adjust"])
@pytest.mark.parametrize("bad", ["<0", ">1", {"value": 0, "relation": "below"}, {"value": 1, "relation": "above"},
                                 -0.2, 1.5])
def test_a_p_value_below_0_or_above_1_is_unreadable_and_never_written_into_the_normal_claim(key, bad):
    from a4b.schema_v02 import validate
    other = {"p_adjust": 0.001} if key != "p_adjust" else {"p_value": 0.001}
    normal, changes = normalise_claim(_stats_claim({key: bad, **other}))
    assert [c["kind"] for c in changes if c["kind"].startswith("stat")] == ["stat_value_unreadable"]
    assert normal["reported_stats"] == {key: bad, **other} and normal["significance"] == "significant"
    assert normal["claim_type"] == "quantitative_result"
    if key == "p":
        assert validate({"schema_version": "0.4", "paper_id": A, "claims": [normal], "citations": []}, "claims",
                        REPO_ROOT) == []


@pytest.mark.parametrize("stats", [{"stars": 2, "figure_stars": 2}, {"threshold_p": 0.05, "p_threshold": 0.05},
                                   {"figure_stars": 5}, {"p_threshold": 1.3}, {"p": 1.5}, {"p_adjust": -0.2},
                                   {"p_adjust_at_most": 0.05}, {"figure_stars": True}])
def test_thresholds_stars_bounds_and_unreadable_values_are_not_numbers_of_the_claim(stats):
    normal, _ = normalise_claim(_stats_claim(stats, claim_type="quantitative_result"))
    assert normal["claim_type"] == "qualitative_result"


@pytest.mark.parametrize("stats", [{"iqr": [2.1, 5.4]}, {"arms": {"case": {"mean": 4.2}}}, {"r": 0.4}])
def test_a_number_at_any_depth_is_a_number_of_the_claim(stats):
    normal, _ = normalise_claim(_stats_claim(stats))
    assert normal["claim_type"] == "quantitative_result"


@pytest.mark.parametrize("stars", [True, 5, "*****"])
def test_stars_that_are_not_one_to_four_are_left_as_written(stars):
    normal, changes = normalise_claim(_stats_claim({"figure_stars": stars}))
    assert [c["kind"] for c in changes if c["kind"].startswith("stat")] == ["stat_value_unreadable"]
    assert normal["reported_stats"] == {"figure_stars": stars}


@pytest.mark.parametrize("direction, stats, expected", [
    ("null", {"auc": 0.5, "p_value": 0.9}, "null"),
    ("increase", {"auc": None}, "increase"),
    ("increase", {"c_index": "FAKE text"}, "increase"),
    ("increase", {"c_index": 0.7}, "present"),
])
def test_a_prediction_takes_direction_present_only_from_a_number_and_never_from_a_null(direction, stats, expected):
    claim = _claim("c01", _outcome(1), "predicts", PATIENTS, direction, "cohort", comparison=DONORS,
                   significance="not_tested", reported_stats=stats)
    assert normalise_claim(claim)[0]["direction"] == expected


@pytest.mark.parametrize("written", ["nominal", "not_significant"])
def test_a_significance_written_nominal_or_not_significant_is_computed_from_the_two_p_values(written):
    normal, changes = normalise_claim(_stats_claim({"p_value": 0.001, "p_adjust": 0.01}, significance=written))
    assert normal["significance"] == "significant"
    assert {"kind": "significance", "field": "significance", "from": written, "to": "significant"} in changes


def test_a_continuous_association_with_a_perturbation_at_either_end_keeps_its_order():
    for subject, obj in ((KNOCKOUT, _outcome(1)), (_outcome(1), KNOCKOUT)):
        normal, changes = normalise_claim(_claim("c01", subject, "positively_associated_with", obj, "increase", "ko",
                                                 comparison=CONTINUOUS))
        assert (normal["subject"], normal["object"]) == (subject, obj)
        assert "association_order" not in {c["kind"] for c in changes}


@pytest.mark.parametrize("field, value", [
    ("host_taxon", HUMAN),
    ("cell_type", [{"kind": "cell_type", "id": "CL:0000057", "label": "fibroblast"}]),
    ("cell_line", {"kind": "cell_line", "label": "FAKE cell line"}),
])
def test_contexts_that_differ_only_in_host_cell_type_or_cell_line_have_different_signatures(field, value):
    ctx = _context("x", MOUSE)
    assert context_signature(ctx, None) != context_signature({**ctx, field: value}, None)


def test_a_claim_id_that_already_carries_its_paper_id_is_not_prefixed_again():
    assert qualified_id(A, f"{A}.c01") == qualified_id(A, "c01") == f"{A}.c01"


@pytest.mark.parametrize("text", ["", "- FAKE item\n", "FAKE text\n"])
def test_a_paper_yaml_that_is_not_a_mapping_is_an_error(tmp_path, text):
    (tmp_path / "paper.yaml").write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="names no schema_version"):
        entry_version(tmp_path)


@pytest.mark.parametrize("make", ["folder", "broken link"])
def test_a_links_yaml_that_is_not_a_regular_file_is_an_error(reg, tmp_path, make):
    from a4b.normaliser import load_entry
    contexts = [_context("cohort", disease_state=_disease(DISEASE))]
    entry = _write(tmp_path / "papers", A, [], contexts, [_claim("c01", _gene(1), "differs_between", PATIENTS,
                                                                  "increase", "cohort", comparison=DONORS)])
    if make == "folder":
        (entry / "links.yaml").mkdir()
    else:
        (entry / "links.yaml").symlink_to(tmp_path / "FAKE_missing.yaml")
    with pytest.raises(ValueError, match="is not a regular file"):
        load_entry(entry, reg, REPO_ROOT)


def test_one_paper_id_in_two_entry_folders_is_an_error_everywhere(reg, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    contexts = [_context("cohort", disease_state=_disease(DISEASE))]
    for folder, cid in (("r1", "c01"), ("r2", "c02")):
        _write(repo / "papers" / folder, A, [], contexts,
               [_claim(cid, _gene(1), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS)])
    (tmp_path / "vectors").mkdir()
    for call in (lambda: compile_map(tmp_path / "vectors", tmp_path / "a4b.sqlite", repo_root=repo),
                 lambda: load_entries(repo / "papers", reg),
                 lambda: site.claims_map_input(repo / "papers", reg)):
        with pytest.raises(ValueError, match=f"paper_id {A} is carried by more than one entry folder"):
            call()


@pytest.mark.slow
def test_the_compile_keeps_the_magnitude_of_a_version_0_2_claim(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    for name in ("registry", "schema"):
        (repo / name).symlink_to(REPO_ROOT / name, target_is_directory=True)
    claims = [_claim("c01", _gene(1), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS,
                     magnitude="FAKE 2-fold"),
              _claim("c02", _gene(2), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS)]
    _write(repo / "papers", A, [], [_context("cohort", disease_state=_disease(DISEASE))], claims)
    (tmp_path / "vectors").mkdir()
    compile_map(tmp_path / "vectors", tmp_path / "a4b.sqlite", repo_root=repo)
    conn = sqlite3.connect(tmp_path / "a4b.sqlite")
    try:
        assert sorted(conn.execute("SELECT claim_id, magnitude FROM claims").fetchall()) == [
            (f"{A}.c01", "FAKE 2-fold"), (f"{A}.c02", None)]
    finally:
        conn.close()


def test_a_systemic_model_gives_a_tissue_row_an_occurrence_is_observed_and_each_direction_is_its_own_row(views, reg,
                                                                                                         tmp_path):
    root = tmp_path / "papers"
    contexts = [_context("sys", MOUSE, model_id="m_sys", anatomy=[{"kind": "anatomy", "id": KIDNEY, "label": "kidney"}]),
                _context("patients", disease_state=_disease(DISEASE))]
    wild_type = {"type": "two_group", "comparator": {"label": "FAKE wild-type littermates"}}
    compartment = {"kind": "cellular_component", "label": "FAKE compartment"}
    claims = [
        _claim("c01", KNOCKOUT, "increases", _outcome(1), "increase", "sys", comparison=wild_type,
               asserted_strength="causal"),
        _claim("c02", KNOCKOUT, "localizes_to", compartment, "increase", "sys", asserted_strength="causal"),
        _claim("c03", KNOCKOUT, "localizes_to", compartment, "decrease", "sys", asserted_strength="causal"),
        _claim("c04", TSC1_RNA, "occurs_in", {"kind": "anatomy", "id": KIDNEY, "label": "kidney"}, "present",
               "patients", asserted_strength="descriptive"),
    ]
    assert validate_entry(_write(root, F, [_model("m_sys", {"mode": "systemic"})], contexts, claims), reg=reg) == []
    v = disease_view(DISEASE, root, views, "open_core", reg)
    [row] = [r for r in v["parts"]["tissues_affected"]["rows"] if f"{F}.c01" in r["claim_ids"]]
    assert row["term_id"] == KIDNEY
    rows = [r for r in v["parts"]["genes_regulating"]["rows"] if r["predicate"] == "localizes_to"]
    assert sorted((r["direction"], r["claim_ids"]) for r in rows) == [
        ("decrease", [f"{F}.c03"]), ("increase", [f"{F}.c02"])]
    assert {lk["link_type"] for lk in v["links"] if lk["claim_id"] == f"{F}.c04"} == {OBSERVED}


def test_a_claim_on_two_experiments_names_its_data_only_when_both_do(reg, tmp_path):
    root = tmp_path / "papers"
    _paper_on(root, D, {"e1": ["FAKE_DATASET_1"], "e2": []}, {"c01": (["e1", "e2"], "increase")})
    _paper_on(root, E, {"e1": ["FAKE_DATASET_1"], "e2": ["FAKE_DATASET_2"]}, {"c01": (["e1", "e2"], "increase")})
    for paper in (D, E):
        assert validate_entry(root / paper, reg=reg) == []
    rows = {r["paper_id"]: r for r in site.claims_map_input(root, reg)[0]}
    assert (rows[D]["dataset_ids"], json.loads(rows[D]["named_dataset_ids"])) == (None, ["FAKE_DATASET_1"])
    assert json.loads(rows[E]["dataset_ids"]) == json.loads(rows[E]["named_dataset_ids"]) == [
        "FAKE_DATASET_1", "FAKE_DATASET_2"]


def test_a_measured_outcome_node_names_what_it_measures(reg):
    ic50 = {"kind": "measured_outcome", "label": "IC50", "measures": {"kind": "chemical", "label": "FAKE inhibitor"}}
    node = site._node(reg, ic50, A)
    assert (node["id"], node["label"], node["kind"]) == (
        f"{A}:measured_outcome:ic50 of fake inhibitor", "IC50 of FAKE inhibitor", "measured_outcome")
    node = site._node(reg, {**ic50, "measures": TSC1_RNA}, A)
    assert (node["id"], node["label"]) == (f"measured_outcome:ic50 of {TSC1}", "IC50 of SYNTH_GENE_B")


def test_a_version_0_1_and_a_version_0_2_entry_with_one_paper_id_are_an_error(reg, tmp_path):
    root = tmp_path / "papers"
    v01 = root / "v01" / A
    v01.mkdir(parents=True)
    for path in V01_ENTRY.glob("*.yaml"):
        (v01 / path.name).write_text(path.read_text(encoding="utf-8").replace(V01_ENTRY.name, A), encoding="utf-8")
    assert entry_version(v01) == "0.1"
    _write(root / "v02", A, [], [_context("cohort", disease_state=_disease(DISEASE))],
           [_claim("c01", _gene(1), "differs_between", PATIENTS, "increase", "cohort", comparison=DONORS)])
    with pytest.raises(ValueError, match=f"paper_id {A} is carried by more than one entry folder"):
        site.claims_map_input(root, reg)


def test_two_claims_of_one_paper_on_two_datasets_stay_a_claim(reg, tmp_path):
    root = tmp_path / "papers"
    entry = _paper_on(root, D, {"e1": ["FAKE_DATASET_1"], "e2": ["FAKE_DATASET_2"]},
                      {"c01": (["e1"], "increase"), "c02": (["e2"], "increase")})
    assert validate_entry(entry, reg=reg) == []
    [link] = site.claims_map(*site.claims_map_input(root, reg), reg)["links"]
    assert (link["status"], link["n_papers"], link["n_claims"]) == ("claim", 1, 2)
