"""KAN-152: the additions to format v0.2 made after the first pilot, and the marks on a valid entry."""

from __future__ import annotations

import copy
from pathlib import Path
import re
import sys
import textwrap
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.schema_v02 import (
    allowed_directions,
    association_key,
    entry_marks,
    fixed_list,
    validate,
    validate_entry,
    validate_entry_docs,
)

FIX = REPO_ROOT / "tests" / "fixtures" / "kan152"
VALID = FIX / "valid_entry"
KAN144_VALID = REPO_ROOT / "tests" / "fixtures" / "kan144" / "valid_entry"
FILES = ("paper", "experiments", "claims")


def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _entry() -> dict[str, Any]:
    docs = {name: _load(VALID / f"{name}.yaml") for name in FILES}
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    return docs


def _apply(entry: dict[str, Any], change: dict[str, Any]) -> None:
    node = entry[change["file"]]
    *parents, last = change["path"]
    for key in parents:
        node = node[key]
    node[last] = copy.deepcopy(change["set"])


def _changed_entry(change: dict[str, Any]) -> dict[str, Any]:
    entry = _entry()
    for c in [change, *([change["also"]] if "also" in change else [])]:
        _apply(entry, c)
    return entry


CASES = _load(FIX / "cases.yaml")


@pytest.mark.parametrize("folder", [VALID, KAN144_VALID], ids=["kan152", "kan144"])
def test_fixtures_that_validated_before_still_validate(folder: Path) -> None:
    assert validate_entry(folder) == []


@pytest.mark.parametrize("change", CASES["accept"], ids=[c["rule"] for c in CASES["accept"]])
def test_accepted(change: dict[str, Any]) -> None:
    assert validate_entry_docs(_changed_entry(change)) == []


@pytest.mark.parametrize("change", CASES["refuse"], ids=[c["rule"] for c in CASES["refuse"]])
def test_refused_for_the_stated_reason_alone(change: dict[str, Any]) -> None:
    errors = validate_entry_docs(_changed_entry(change))
    where, reason = change["error"]
    assert len(errors) == 1, errors
    assert errors[0].startswith(where + ":") and reason in errors[0], errors


def test_new_checks_run_on_a_single_claims_file() -> None:
    claims = _entry()["claims"]
    claims["claims"][4]["direction"] = "not_stated"
    claims["claims"][0]["reported_stats"] = {"stars": 5}
    claims["discrepancies"] = [{
        "discrepancy_id": "K152.d01",
        "kind": "within_paper",
        "statements": [
            {"quote": "fixture sentence one", "locator": {"section": "Results"}},
            {"quote": "fixture sentence two", "locator": {"section": "Results"}},
        ],
        "claim_ids": ["K152.c99"],
    }]
    errors = validate(claims, "claims")
    assert [e.split(":")[0] for e in errors] == [
        "$.claims[0].reported_stats.stars", "$.claims[4].direction", "$.discrepancies[0].claim_ids[0]",
    ], errors


def test_a_repeated_dataset_is_refused_on_a_single_experiments_file() -> None:
    dataset = {"dataset_id": "GSE000000", "repository": "GEO", "use": "deposited",
               "described_as": "fixture expression dataset", "source_kind": "repository", "locatable": True}
    experiments = _entry()["experiments"]
    experiments["experiments"][0]["datasets"] = [dataset, dict(dataset)]
    experiments["experiments"][1]["datasets"] = [dict(dataset)]
    assert validate(experiments, "experiments") == [
        "$.experiments[0].datasets[1].dataset_id: duplicate dataset_id 'GSE000000'"
    ]


def test_a_non_finite_p_value_gives_the_finite_error_alone() -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["reported_stats"] = {"p_value": float("nan")}
    errors = validate_entry_docs(entry)
    assert errors == ["claims.yaml: $.claims[0].reported_stats.p_value: nan is not a finite number"], errors


@pytest.mark.parametrize("stats,where", [
    ({"p_value": float("inf")}, "p_value"),
    ({"p_value": {"value": float("-inf"), "relation": "below"}}, "p_value.value"),
    ({"ci": {"low": float("inf"), "high": 1.0}}, "ci.low"),
    ({"ci": {"low": 0.0, "high": float("-inf")}}, "ci.high"),
    ({"ci": {"low": 0.0, "high": 1.0, "level": float("nan")}}, "ci.level"),
])
def test_a_non_finite_statistic_gives_the_finite_error_alone(stats: dict[str, Any], where: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["reported_stats"] = stats
    errors = validate_entry_docs(entry)
    assert len(errors) == 1 and errors[0].startswith(f"claims.yaml: $.claims[0].reported_stats.{where}: "), errors
    assert errors[0].endswith("is not a finite number"), errors


def test_new_lists_and_directions_are_readable_from_the_schema() -> None:
    assert fixed_list("association_predicates") == [
        "positively_associated_with", "negatively_associated_with", "not_associated_with", "associated_with",
    ]
    assert "associated_with" in fixed_list("effect_predicates")
    assert {"precedes", "occurs_in"} <= set(fixed_list("descriptive_predicates"))
    assert allowed_directions("precedes") == {"present"}
    assert allowed_directions("occurs_in") == {"present"}
    assert allowed_directions("increases") == {"increase"}
    assert allowed_directions("positively_associated_with") == {"increase"}
    assert allowed_directions("associated_with") == {"not_stated"}
    assert allowed_directions("decreases") == {"decrease"}
    assert allowed_directions("negatively_associated_with") == {"decrease"}
    assert allowed_directions("enriched_in") == {"increase", "decrease", "present"}
    assert allowed_directions("differs_between") is None


# Marks


def _marks(entry: dict[str, Any]) -> list[tuple[str, str]]:
    return [(cid, mark) for cid, mark, _ in entry_marks(entry)]


def _swapped(claim: dict[str, Any], claim_id: str) -> dict[str, Any]:
    out = copy.deepcopy(claim)
    out["claim_id"] = claim_id
    out["subject"], out["object"] = out["object"], out["subject"]
    return out


def test_valid_entry_has_no_marks() -> None:
    assert entry_marks(_entry()) == []


def _unsigned(claim: dict[str, Any]) -> None:
    claim.update(predicate="associated_with", direction="not_stated")


@pytest.mark.parametrize("unsigned", [False, True], ids=["signed", "associated_with"])
def test_mark_wording_beyond_design(unsigned: bool) -> None:
    entry = _entry()
    entry["claims"]["claims"][1]["asserted_strength"] = "causal"
    if unsigned:
        _unsigned(entry["claims"]["claims"][1])
    assert validate_entry_docs(entry) == []
    marks = entry_marks(entry)
    assert [(cid, mark) for cid, mark, _ in marks] == [("K152.c02", "wording_beyond_design")]
    assert marks[0][2].endswith(".") and "\n" not in marks[0][2]


@pytest.mark.parametrize("index,predicate", [
    (0, "differs_between"), (4, "predicts"), (4, "mediates"), (4, "moderates"), (3, "marker_of"), (3, "precedes"),
    (3, "localizes_to"),
])
def test_mark_wording_beyond_design_on_any_predicate_that_states_no_effect(index: int, predicate: str) -> None:
    entry = _entry()
    claim = entry["claims"]["claims"][index]
    claim.update(predicate=predicate, asserted_strength="causal")
    assert validate_entry_docs(entry) == []
    assert _marks(entry) == [(claim["claim_id"], "wording_beyond_design")]


def test_no_wording_mark_on_a_causal_effect_of_something_applied() -> None:
    entry = _entry()
    _design(entry, "controlled_laboratory_experiment")
    entry["claims"]["claims"][1].update(predicate="increases", asserted_strength="causal")
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


def _design(entry: dict[str, Any], design: str) -> None:
    for experiment in entry["experiments"]["experiments"]:
        experiment["design"] = design


EFFECTS = [("increases", "increase"), ("decreases", "decrease"), ("required_for", "increase"),
           ("sufficient_for", "decrease"), ("no_effect_on", "null")]


@pytest.mark.parametrize("predicate,direction", EFFECTS)
@pytest.mark.parametrize("design", ["cross_sectional", "case_control", "mendelian_randomisation",
                                    "in_silico_reanalysis", "simulation", "meta_analysis"])
def test_mark_effect_without_intervention(predicate: str, direction: str, design: str) -> None:
    entry = _entry()
    _design(entry, design)
    entry["claims"]["claims"][1].update(predicate=predicate, direction=direction)
    assert validate_entry_docs(entry) == []
    marks = entry_marks(entry)
    assert [(cid, mark) for cid, mark, _ in marks] == [("K152.c02", "effect_without_intervention")]
    assert marks[0][2].endswith(".") and marks[0][2].count(". ") == 0


@pytest.mark.parametrize("predicate,direction", EFFECTS)
def test_no_effect_mark_when_something_was_applied(predicate: str, direction: str) -> None:
    for design in ("controlled_laboratory_experiment", "randomised_controlled_trial", "non_randomised_intervention"):
        entry = _entry()
        _design(entry, design)
        entry["claims"]["claims"][1].update(predicate=predicate, direction=direction)
        assert validate_entry_docs(entry) == []
        assert entry_marks(entry) == [], design

    # A perturbation as the subject counts as something applied, whatever the design
    entry = _entry()
    entry["claims"]["claims"][1].update(
        predicate=predicate, direction=direction,
        subject={"action": "treatment", "entity": {"kind": "chemical", "label": "fixture drug A"}},
    )
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []

    # One interventional experiment among those behind the claim is enough
    entry = _entry()
    entry["experiments"]["experiments"][1].update(design="controlled_laboratory_experiment", context_id="ctx_cohort")
    entry["claims"]["claims"][1].update(predicate=predicate, direction=direction, backed_by=["K152.e01", "K152.e02"])
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


@pytest.mark.parametrize("predicate,direction", [("positively_associated_with", "increase"),
                                                 ("negatively_associated_with", "decrease")])
def test_mark_group_difference_as_association(predicate: str, direction: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][1].update(
        predicate=predicate, direction=direction,
        comparison={"type": "two_group", "comparator": {"label": "fixture healthy donors"}},
    )
    assert validate_entry_docs(entry) == []
    marks = entry_marks(entry)
    assert [(cid, mark) for cid, mark, _ in marks] == [("K152.c02", "group_difference_as_association")]
    assert "differs_between" in marks[0][2]
    assert marks[0][2].endswith(".") and marks[0][2].count(". ") == 0


@pytest.mark.parametrize("predicate,direction", [("not_associated_with", "null"), ("associated_with", "not_stated")])
def test_no_group_mark_on_an_unsigned_association_between_groups(predicate: str, direction: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][1].update(
        predicate=predicate, direction=direction,
        comparison={"type": "two_group", "comparator": {"label": "fixture healthy donors"}},
    )
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


@pytest.mark.parametrize("comparison", [{"type": "multi_level"}, {"type": "survival"}, {"type": "continuous"}])
def test_no_group_mark_on_a_signed_association_of_another_comparison(comparison: dict[str, Any]) -> None:
    entry = _entry()
    entry["claims"]["claims"][1]["comparison"] = comparison
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


def _enrichment(strength: str) -> dict[str, Any]:
    return {
        "claim_id": "K152.c04",
        "subject": {"kind": "gene_set", "label": "fixture gene set", "defined_as": "genes higher in fixture disease A"},
        "predicate": "enriched_in",
        "object": {"kind": "pathway_or_process", "label": "fixture process"},
        "direction": "present",
        "context_id": "ctx_cohort",
        "comparison": {"type": "two_group", "comparator": {"label": "all genes measured"}},
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": strength,
        "author_certainty": "demonstrated",
        "backed_by": ["K152.e01"],
        "rests_on": "text",
        "locator": {"section": "Results"},
    }


@pytest.mark.parametrize("strength,expected", [
    ("descriptive", ["enrichment_not_associational"]),
    ("causal", ["wording_beyond_design", "enrichment_not_associational"]),
    ("associational", []),
])
def test_mark_enrichment_not_associational(strength: str, expected: list[str]) -> None:
    entry = _entry()
    entry["claims"]["claims"][3] = _enrichment(strength)
    assert validate_entry_docs(entry) == []
    marks = entry_marks(entry)
    assert [(cid, mark) for cid, mark, _ in marks] == [("K152.c04", mark) for mark in expected]
    assert all(sentence.endswith(".") and sentence.count(". ") == 0 for _, _, sentence in marks)


@pytest.mark.parametrize("direction", ["present", "bidirectional", "null"])
def test_mark_group_difference_without_direction(direction: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["direction"] = direction
    assert validate_entry_docs(entry) == []
    assert _marks(entry) == [("K152.c01", "group_difference_without_direction")]
    sentence = entry_marks(entry)[0][2]
    assert "reported as absent, with nothing applied, is written not_associated_with" in sentence
    assert sentence.endswith(".") and sentence.count(". ") == 0


@pytest.mark.parametrize("direction", ["present", "bidirectional", "null"])
def test_no_group_difference_mark_on_another_predicate_left_open(direction: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][4]["direction"] = direction
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


@pytest.mark.parametrize("direction", ["increase", "decrease", "not_stated"])
def test_no_mark_on_a_group_difference_with_a_direction(direction: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["direction"] = direction
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


@pytest.mark.parametrize("unsigned", [False, True], ids=["signed", "associated_with"])
def test_mark_same_association_twice(unsigned: bool) -> None:
    entry = _entry()
    claims = entry["claims"]["claims"]
    if unsigned:
        _unsigned(claims[1])
    claims.append(_swapped(claims[1], "K152.c06"))
    assert validate_entry_docs(entry) == []
    assert _marks(entry) == [("K152.c02", "same_association_twice"), ("K152.c06", "same_association_twice")]
    sentences = {cid: sentence for cid, _, sentence in entry_marks(entry)}
    assert "K152.c06" in sentences["K152.c02"] and "K152.c02" in sentences["K152.c06"]


def test_no_mark_when_the_two_orders_are_not_the_same_association() -> None:
    def with_second(change: Any) -> dict[str, Any]:
        entry = _entry()
        claims = entry["claims"]["claims"]
        second = _swapped(claims[1], "K152.c06")
        change(second)
        claims.append(second)
        assert validate_entry_docs(entry) == []
        return entry

    def other_context(claim: dict[str, Any]) -> None:
        claim["context_id"] = "ctx_second_cohort"
        claim["backed_by"] = ["K152.e02"]

    def other_comparison(claim: dict[str, Any]) -> None:
        claim["comparison"]["adjusted_for"] = [{"label": "age"}]

    def other_condition(claim: dict[str, Any]) -> None:
        claim["conditions"] = [{"role": "only_in", "entity": {"kind": "other", "label": "fixture subgroup",
                                                             "description": "a fixture subgroup of donors"}}]

    def other_thing(claim: dict[str, Any]) -> None:
        claim["subject"]["label"] = "FAKE_GENE_3"

    def other_sign(claim: dict[str, Any]) -> None:
        claim.update(predicate="negatively_associated_with", direction="decrease")

    for change in (other_context, other_comparison, other_condition, other_thing, other_sign):
        assert entry_marks(with_second(change)) == [], change.__name__

    # The same claim written twice in the same order is not this mark
    entry = _entry()
    repeat = copy.deepcopy(entry["claims"]["claims"][1])
    repeat["claim_id"] = "K152.c06"
    entry["claims"]["claims"].append(repeat)
    assert entry_marks(entry) == []

    # A difference between groups with its two ends swapped is another claim
    entry = _entry()
    entry["claims"]["claims"].append(_swapped(entry["claims"]["claims"][0], "K152.c06"))
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


def test_association_key_makes_the_two_orders_equal() -> None:
    claims = _entry()["claims"]["claims"]
    association, difference = claims[1], claims[0]
    assert association_key(association) == association_key(_swapped(association, "K152.c06"))
    assert association_key(difference) != association_key(_swapped(difference, "K152.c06"))
    assert association_key(association) != association_key(claims[2])

    unsigned = copy.deepcopy(association)
    _unsigned(unsigned)
    assert association_key(unsigned) == association_key(_swapped(unsigned, "K152.c06"))
    assert association_key(unsigned) != association_key(association)

    other_sign = _swapped(association, "K152.c06")
    other_sign.update(predicate="negatively_associated_with", direction="decrease")
    assert association_key(association) != association_key(other_sign)

    other_context = copy.deepcopy(association)
    other_context["context_id"] = "ctx_second_cohort"
    assert association_key(association) != association_key(other_context)

    adjusted = copy.deepcopy(association)
    adjusted["comparison"]["adjusted_for"] = [{"label": "age"}]
    assert association_key(association) != association_key(adjusted)

    # Fields that do not say which association it is leave the key alone
    restated = copy.deepcopy(association)
    restated.update(claim_id="K152.c07", significance="nominal", rests_on="figure", notes="fixture note")
    assert association_key(association) == association_key(restated)

    # A resolved participant is its identifier, however the paper spelled it
    resolved = copy.deepcopy(association)
    resolved["object"] = {"kind": "chemical", "id": "CHEBI:00000", "label": "fixture drug A"}
    respelled = _swapped(resolved, "K152.c06")
    respelled["subject"]["label"] = "Fixture Drug A"
    assert association_key(resolved) == association_key(respelled)
    unresolved = copy.deepcopy(association)
    unresolved["object"]["label"] = "fake_gene_2"
    assert association_key(association) != association_key(unresolved)


def test_association_key_separates_times_and_doses_of_the_comparison() -> None:
    association = _entry()["claims"]["claims"][1]
    keys = set()
    for time in ({"value": 1, "unit": "week"}, {"value": 2, "unit": "week"}, {"label": "fixture phase A"}, None):
        claim = copy.deepcopy(association)
        if time is not None:
            claim["comparison"]["time"] = time
        keys.add(association_key(claim))
    assert len(keys) == 4

    trend = copy.deepcopy(association)
    trend["comparison"] = {"type": "dose_response", "dose": {"min": 1, "max": 10, "unit": "uM"}}
    other_range = copy.deepcopy(trend)
    other_range["comparison"]["dose"] = {"min": 1, "max": 100, "unit": "uM"}
    assert association_key(trend) != association_key(other_range)


def test_association_key_ignores_the_order_of_covariates() -> None:
    entry = _entry()
    claims = entry["claims"]["claims"]
    claims[1]["comparison"]["adjusted_for"] = [{"label": "age"}, {"label": "sex"}, {"kind": "rna", "label": "FAKE_GENE_3"}]
    second = _swapped(claims[1], "K152.c06")
    second["comparison"]["adjusted_for"] = [{"kind": "rna", "label": "FAKE_GENE_3"}, {"label": "sex"}, {"label": "age"}]
    claims.append(second)
    assert association_key(claims[1]) == association_key(second)
    assert validate_entry_docs(entry) == []
    assert _marks(entry) == [("K152.c02", "same_association_twice"), ("K152.c06", "same_association_twice")]

    fewer = copy.deepcopy(second)
    fewer["comparison"]["adjusted_for"] = [{"label": "sex"}, {"label": "age"}]
    assert association_key(claims[1]) != association_key(fewer)


def test_association_key_ignores_the_order_of_conditions_and_labels_beside_ids() -> None:
    association = _entry()["claims"]["claims"][1]
    drug = {"action": "treatment", "entity": {"kind": "chemical", "id": "CHEBI:00000", "label": "fixture drug A"}}
    site = {"kind": "anatomy", "id": "UBERON:0000000", "label": "fixture tissue"}
    one = copy.deepcopy(association)
    one["conditions"] = [{"role": "under", "entity": drug}, {"role": "only_in", "entity": site}]
    two = copy.deepcopy(association)
    two["conditions"] = [{"role": "only_in", "entity": site}, {"role": "under", "entity": drug}]
    assert association_key(one) == association_key(two)

    respelled = copy.deepcopy(one)
    respelled["conditions"][0]["entity"]["entity"]["label"] = "Fixture Drug A"
    respelled["conditions"][1]["entity"]["label"] = "Fixture Tissue"
    assert association_key(one) == association_key(respelled)

    compared = copy.deepcopy(association)
    compared["comparison"]["comparator"] = drug
    compared_respelled = copy.deepcopy(compared)
    compared_respelled["comparison"]["comparator"]["entity"]["label"] = "FIXTURE DRUG A"
    assert association_key(compared) == association_key(compared_respelled)


def test_no_twice_mark_for_one_order_with_a_respelled_label() -> None:
    entry = _entry()
    claims = entry["claims"]["claims"]
    claims[1]["subject"] = {"kind": "chemical", "id": "CHEBI:00000", "label": "fixture drug A"}
    repeat = copy.deepcopy(claims[1])
    repeat["claim_id"] = "K152.c06"
    repeat["subject"]["label"] = "Fixture Drug A"
    claims.append(repeat)
    assert entry_marks(entry) == []


DOC_BLOCKS = re.findall(r"```yaml\n(.*?)```", (REPO_ROOT / "docs" / "SCHEMA_V0_3.md").read_text(encoding="utf-8"), re.S)


def _doc_claim(entry: dict[str, Any], block: dict[str, Any]) -> dict[str, Any]:
    """A claim of the doc spliced over claim 3 of the fixture: the fields the doc leaves out come from the fixture."""
    claim = copy.deepcopy(entry["claims"]["claims"][3])
    claim.update(significance="significant", asserted_strength="associational")
    claim.update(copy.deepcopy(block))
    experiments = entry["experiments"]["experiments"]
    for eid in claim["backed_by"]:
        if eid not in {e["experiment_id"] for e in experiments}:
            experiments.append({**copy.deepcopy(experiments[0]), "experiment_id": eid})
    return claim


def _place_doc_block(entry: dict[str, Any], block: Any) -> None:
    claims = entry["claims"]["claims"]
    if isinstance(block, list) and block and all(isinstance(b, dict) and "predicate" in b for b in block):
        for n, item in enumerate(block):
            claim = _doc_claim(entry, item)
            claim["claim_id"] = f"K152.d{n:02d}"
            claims.append(claim)
        claims.pop(3)
    elif isinstance(block, dict) and "predicate" in block:
        claims[3] = _doc_claim(entry, block)
    elif isinstance(block, dict) and block.get("claim_kind") == "method_performance":
        host = {k: copy.deepcopy(claims[3][k]) for k in ("context_id", "backed_by")}
        claims.append({**host, "claim_id": "K152.m01", **copy.deepcopy(block)})
    elif isinstance(block, dict) and set(block) == {"datasets"}:
        entry["experiments"]["experiments"][0].update(copy.deepcopy(block))
    elif isinstance(block, dict) and set(block) == {"discrepancies"}:
        entry["claims"].update(copy.deepcopy(block))
        claims[0]["claim_id"] = block["discrepancies"][0]["claim_ids"][0]
    elif isinstance(block, dict) and set(block) == {"comparison"}:
        claims[2]["comparison"] = copy.deepcopy(block["comparison"])
    elif isinstance(block, dict) and set(block) <= {"notes", "reported_stats"}:
        claims[0].update(copy.deepcopy(block))
    else:
        raise AssertionError(f"no place in the fixture entry for this example: {block!r}")


@pytest.mark.parametrize("text", DOC_BLOCKS, ids=[f"block{i}" for i in range(len(DOC_BLOCKS))])
def test_every_yaml_example_in_the_format_doc_validates_without_marks(text: str) -> None:
    entry = _entry()
    _place_doc_block(entry, yaml.safe_load(textwrap.dedent(text)))
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []


def test_the_format_doc_has_its_examples() -> None:
    assert len(DOC_BLOCKS) >= 20


@pytest.mark.parametrize("direction", ["present", "increase", "decrease"])
def test_enrichment_cases_validate_without_marks_and_keep_order(direction: str) -> None:
    entry = _entry()
    over_rep = direction == "present"
    enrichment = {
        "claim_id": "K152.c04",
        "subject": {
            "kind": "gene_set",
            "label": "genes higher in fixture disease A" if over_rep else "genes ranked in fixture disease A compared with fixture healthy donors",
            "defined_as": "genes higher in fixture disease A than in fixture healthy donors" if over_rep else "every measured gene ranked by expression in fixture disease A compared with fixture healthy donors",
        },
        "predicate": "enriched_in",
        "object": {"kind": "gene_set", "label": "fixture signature", "defined_as": "genes of a fixture signature"},
        "direction": direction,
        "context_id": "ctx_cohort",
        "comparison": {
            "type": "two_group",
            "comparator": {"label": "all genes measured" if over_rep else "fixture healthy donors"},
        },
        "significance": "significant",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["K152.e01"],
        "rests_on": "text",
        "locator": {"section": "Results"},
    }
    entry["claims"]["claims"][3] = enrichment
    assert validate_entry_docs(entry) == []
    assert entry_marks(entry) == []
    assert association_key(enrichment) != association_key(_swapped(enrichment, "K152.c06"))
