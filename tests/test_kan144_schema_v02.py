"""KAN-144: the version 0.2 schema, its validator and the v0.1 to v0.2 migration."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.schema_v02 import migration_marker, validate, validate_entry, validate_entry_docs

FIX = REPO_ROOT / "tests" / "fixtures" / "kan144"
VALID = FIX / "valid_entry"
MIGRATE = REPO_ROOT / "scripts" / "migrate_v0_1_to_v0_2.py"
DEMO = FIX / "v0_1_demo"
TSC2 = FIX / "v0_1_tsc2"
FILES = ("paper", "experiments", "claims", "links")

# The note's "…" leaves these out of cases C to J.
ELIDED = {"direction", "comparison", "significance", "locator", "backed_by", "asserted_strength", "author_certainty"}
NOT_SHOWN = {"claim_id", "context_id", "claim_type", "rests_on"}
# What each worked case needed beyond the note's text to validate.
ADDITIONS: dict[str, dict[int, set[str]]] = {
    "A": {0: set(), 1: set()},
    "B": {0: {"model_system", "sex", "age_or_stage"}},
    "C": {0: ELIDED | NOT_SHOWN},
    "D": {0: ELIDED | NOT_SHOWN},
    "E": {0: ELIDED | NOT_SHOWN},
    "F": {0: ELIDED - {"comparison", "significance"} | NOT_SHOWN},
    "G": {0: ELIDED - {"comparison"} | NOT_SHOWN},
    "H": {0: ELIDED - {"direction", "significance"} | NOT_SHOWN},
    "I": {0: ELIDED | NOT_SHOWN},
    "J": {0: ELIDED | NOT_SHOWN},
}
def _load(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _entry() -> dict[str, Any]:
    docs = {name: _load(VALID / f"{name}.yaml") for name in FILES}
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    return docs


def _added_paths(written: Any, full: Any, prefix: str = "") -> set[str]:
    """Paths present in `full` and absent from `written`; every value `written` has must be unchanged."""
    if isinstance(written, dict):
        assert isinstance(full, dict), prefix
        out = set()
        for key, val in full.items():
            path = f"{prefix}.{key}" if prefix else key
            out |= _added_paths(written[key], val, path) if key in written else {path}
        assert set(written) <= set(full), f"{prefix}: keys dropped {set(written) - set(full)}"
        return out
    if isinstance(written, list):
        assert isinstance(full, list) and len(written) == len(full), prefix
        return set().union(
            *(_added_paths(w, f, f"{prefix}[{i}]") for i, (w, f) in enumerate(zip(written, full)))
        )
    assert written == full, f"{prefix}: {written!r} != {full!r}"
    return set()


def _records(case: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    doc = entry[case["file"]][case["list"]]
    if case["list"] == "claims":
        return [next(c for c in doc if c["claim_id"] == case["claim_id"])]
    key = case["key"]
    ids = [r[key] for r in case["as_written"]]
    return [next(r for r in doc if r[key] == rid) for rid in ids]


WORKED = _load(FIX / "worked_cases.yaml")


def test_valid_entry_validates() -> None:
    assert validate_entry(VALID) == []


@pytest.mark.parametrize("case_id", sorted(WORKED))
def test_worked_case_validates_with_listed_additions(case_id: str) -> None:
    case = WORKED[case_id]
    entry = _entry()
    full = _records(case, entry)
    for i, (written, record) in enumerate(zip(case["as_written"], full)):
        assert _added_paths(written, record) == ADDITIONS[case_id][i]
    doc = copy.deepcopy(entry[case["file"]])
    doc[case["list"]] = full
    if case["list"] == "models":
        doc["contexts"] = []
    if case["list"] in ("models", "contexts"):
        doc["experiments"] = []
    if case["list"] == "claims":
        doc["claims"] = full
    assert validate(doc, case["file"]) == []


@pytest.mark.parametrize("case_id", sorted(WORKED))
def test_worked_case_as_written(case_id: str) -> None:
    """As the note writes them, A validates and the others are refused only for the fields they omit."""
    case = WORKED[case_id]
    doc = copy.deepcopy(_entry()[case["file"]])
    doc[case["list"]] = copy.deepcopy(case["as_written"])
    if case["list"] == "models":
        doc["contexts"] = []
    if case["list"] in ("models", "contexts"):
        doc["experiments"] = []
    errors = validate(doc, case["file"])
    if case_id == "A":
        assert errors == []
        return
    missing = {m.group(1) for e in errors if (m := re.match(rf"^\$\.{case['list']}\[0\]: '(\w+)' is a required property", e))}
    assert missing and len(missing) == len(errors), errors
    expected = ADDITIONS[case_id][0] - {"comparison", "significance"}  # required only once claim_type says result
    assert missing == expected


REFUSALS = _load(FIX / "refusals.yaml")


def _apply(entry: dict[str, Any], change: dict[str, Any]) -> None:
    node = entry[change["file"]]
    *parents, last = change["path"]
    for key in parents:
        node = node[key]
    if change.get("delete"):
        del node[last]
    else:
        node[last] = copy.deepcopy(change["set"])


def _changed_entry(change: dict[str, Any]) -> dict[str, Any]:
    entry = _entry()
    also = change.get("also", [])
    for c in [change, *(also if isinstance(also, list) else [also])]:
        _apply(entry, c)
    return entry


REWORDED_V04 = {
    "a phenotype takes an MP, EFO, OBA or WBPhenotype identifier",
    "only a measured outcome has measures",
    "only a measured outcome or phenotype has unit",
    "a pathway_or_process takes an active GO biological process identifier (obsolete GO:0007568/0007569/0010149 are refused)",
}


def _schema_x_reasons(version: str | None = None) -> set[str]:
    found: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, val in node.items():
                if key == "x-reason":
                    found.add(val)
                else:
                    walk(val)
        elif isinstance(node, list):
            for val in node:
                walk(val)

    def reasons(ver: str) -> set[str]:
        found.clear()
        for path in (REPO_ROOT / "schema" / ver).glob("*.schema.json"):
            walk(json.loads(path.read_text(encoding="utf-8")))
        return set(found)

    if version is not None:
        return reasons(version)

    # The fixtures are validated against schema/v0.4 (validate_entry_docs upgrades 0.2/0.3 entries to 0.4), so a
    # reason counts when all three released versions share it, plus the reworded/added v0.4 participant reasons.
    return (reasons("v0.2") & reasons("v0.3") & reasons("v0.4")) | REWORDED_V04


@pytest.mark.parametrize("change", REFUSALS["refuse"], ids=[c["rule"] for c in REFUSALS["refuse"]])
def test_refused_for_the_stated_reason_alone(change: dict[str, Any]) -> None:
    errors = validate_entry_docs(_changed_entry(change), allow_migration_markers=change.get("mode") == "migration")
    where, reason = change["error"]
    assert len(errors) == 1, errors
    if change["rule"] == "every file states version 0.2":
        assert "mixed schema_version" in errors[0], errors
    else:
        assert errors[0].startswith(where + ":") and reason in errors[0], errors


@pytest.mark.parametrize("change", REFUSALS["accept"], ids=[c["rule"] for c in REFUSALS["accept"]])
def test_accepted_variants(change: dict[str, Any]) -> None:
    errors = validate_entry_docs(_changed_entry(change), allow_migration_markers=change.get("mode") == "migration")
    assert errors == []


def test_every_schema_reason_has_a_refusal_fixture() -> None:
    stated = {c["error"][1] for c in REFUSALS["refuse"]}
    assert _schema_x_reasons() - stated == set()
    v03_absent_reasons = {
        r for r in _schema_x_reasons("v0.3")
        if any(tok in r for tok in ("absent", "marker_of", "localizes_to"))
    }
    expected_v03_absent_reasons = {
        "binds, component_of and expressed_in take direction present, or absent when the authors looked and report it not there",
        "marker_of takes direction present; a marker defined by its absence is written expressed_in with direction absent",
        "direction absent is written only with expressed_in, binds, component_of or localizes_to",
        'localizes_to takes direction present (found there), absent (looked for and not found there), increase or decrease (a change), or "null" (a form that did not move)',
    }
    assert expected_v03_absent_reasons <= v03_absent_reasons
    assert v03_absent_reasons <= stated


def test_single_file_errors_carry_the_path() -> None:
    paper = _entry()["paper"]
    paper["year"] = "2026"
    assert validate(paper, "paper") == ["$.year: '2026' is not of type 'integer'"]


def test_errors_do_not_offer_the_migration_marker() -> None:
    entry = _entry()
    entry["claims"]["claims"][5]["significance"] = "trend"
    errors = validate_entry_docs(entry)
    assert errors and all(migration_marker() not in e for e in errors), errors


def test_validator_marker_constant_matches_schema() -> None:
    from a4b import schema_v02

    assert schema_v02.MIGRATION_MARKER == migration_marker()


def test_validate_entry_reports_missing_file(tmp_path: Path) -> None:
    for name in ("paper", "experiments"):
        (tmp_path / f"{name}.yaml").write_text((VALID / f"{name}.yaml").read_text())
    assert validate_entry(tmp_path) == ["claims.yaml: missing"]


# Migration


def _run(in_dir: Path, out_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(MIGRATE), "--in-dir", str(in_dir), "--out-dir", str(out_dir)],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )


def _digest(folder: Path) -> dict[str, str]:
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(folder.iterdir())}


def _field_counts(report: dict[str, Any], status: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for records in report["records"].values():
        for items in records.values():
            for item in items:
                if item["status"] == status:
                    counts[item["field"]] = counts.get(item["field"], 0) + 1
    return counts


@pytest.mark.parametrize(
    "src, totals, unknown_by_field",
    [
        (
            DEMO,
            {"unknown": 26, "not_carried": 3, "review": 0},
            {
                "kind": 1, "anatomy.label": 2, "cell_type.label": 1, "variable.entity.label": 2,
                "variable.delivery.mode": 2, "subject.entity.label": 3, "object.label": 3, "object.kind": 3,
                "rests_on": 3, "comparison": 3, "significance": 3,
            },
        ),
        (
            TSC2,
            {"unknown": 105, "not_carried": 18, "review": 1},
            {
                "kind": 1, "disease_state": 1, "anatomy.label": 2, "cell_type.label": 1,
                "variable.entity.label": 5, "variable.entity.kind": 5,
                "variable.delivery.mode": 5, "subject.entity.label": 14, "subject.entity.kind": 14, "object.kind": 14,
                "object.label": 4, "rests_on": 14, "comparison": 11, "significance": 12, "supported_by_claims": 2,
            },
        ),
    ],
    ids=["demo", "tsc2"],
)
def test_migration_of_real_entries(tmp_path: Path, src: Path, totals: dict[str, int], unknown_by_field: dict[str, int]) -> None:
    before = _digest(src)
    out = tmp_path / "out"
    res = _run(src, out)
    assert res.returncode == 0, res.stderr
    assert _digest(src) == before
    assert validate_entry(out, allow_migration_markers=True) == []
    assert validate_entry(out)
    report = json.loads((out / "migration_report.json").read_text())
    assert report["counts"] == totals
    assert _field_counts(report, "unknown") == unknown_by_field


def test_migration_keeps_v0_1_values_out_of_changed_fields(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert _run(TSC2, out).returncode == 0
    marker = migration_marker()
    assert _load(out / "paper.yaml")["migrated_from"] == "0.1"
    exp = _load(out / "experiments.yaml")
    ctx = {c["context_id"]: c for c in exp["contexts"]}
    assert ctx["ctx_mouse_vsvz_electroporated"]["disease_state"] == marker
    assert ctx["ctx_mouse_vsvz_electroporated"]["anatomy"] == [
        {"kind": "anatomy", "label": "ventricular-subventricular zone and striatum"}
    ]
    assert exp["models"] == []
    report = json.loads((out / "migration_report.json").read_text())
    ctx_items = report["records"]["contexts"]["ctx_mouse_vsvz_electroporated"]
    ds = next(item for item in ctx_items if item["field"] == "disease_state")
    assert ds["v0_1"] == "MONDO:0001734"
    anat_review = next(item for item in ctx_items if item["field"] == "anatomy" and item["status"] == "review")
    assert anat_review["v0_1"] == "UNRESOLVED:ventricular-subventricular zone and striatum"
    counts = _field_counts(report, "not_carried")
    assert counts.pop("variable.method") == 5
    assert set(counts) == {f"qualifiers.{k}" for k in ("assay_level", "increased", "threshold", "cultures_per_genotype",
                                                       "cell_population", "clusters", "percent_marker_positive")}
    claims = {c["claim_id"]: c for c in _load(out / "claims.yaml")["claims"]}
    assert claims["PMC10724693.c01"]["object"] == {"kind": marker, "label": "Eif4ebp1"}
    assert claims["PMC10724693.c01"]["qualifiers"] == {"assay_level": "phospho-protein, V-SVZ"}
    assert claims["PMC10724693.c14"]["supported_by_claims"] == marker
    assert "comparison" not in claims["PMC10724693.c14"]


def test_migration_derives_kind_only_from_an_unambiguous_identifier(tmp_path: Path) -> None:
    out = tmp_path / "out"
    assert _run(DEMO, out).returncode == 0
    marker = migration_marker()
    claim = _load(out / "claims.yaml")["claims"][0]
    assert claim["subject"] == {"action": "treatment", "entity": {"kind": "chemical", "label": marker, "id": "CHEBI:9168"}}
    assert claim["object"] == {"kind": marker, "label": marker, "id": "ENSMUSG00000029752"}


def test_migration_fails_on_missing_file(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    for name in ("paper", "experiments"):
        (src / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text())
    res = _run(src, tmp_path / "out")
    assert res.returncode != 0 and "missing required input file" in res.stderr
    assert not (tmp_path / "out").exists()


def test_migration_fails_on_invalid_v0_1(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    for name in FILES:
        (src / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text())
    claims = _load(src / "claims.yaml")
    del claims["claims"][0]["predicate"]
    (src / "claims.yaml").write_text(yaml.safe_dump(claims))
    res = _run(src, tmp_path / "out")
    assert res.returncode != 0 and "is not valid version 0.1" in res.stderr and "predicate" in res.stderr


def test_migration_refuses_to_overwrite(tmp_path: Path) -> None:
    res = _run(DEMO, DEMO)
    assert res.returncode != 0 and "must not be the input folder" in res.stderr
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("x")
    res = _run(DEMO, out)
    assert res.returncode != 0 and "not empty" in res.stderr
    assert sorted(p.name for p in out.iterdir()) == ["keep.txt"]


# Round 2: bug fixes, Writing Rules 7-16, cross-file refs, registry check, migration edge cases


@pytest.mark.parametrize("bad_val", [float("nan"), float("inf"), float("-inf")], ids=["nan", "inf", "ninf"])
def test_rejects_non_finite_numbers_across_entry_points(tmp_path: Path, bad_val: float) -> None:
    # Test claim.magnitude alone (no min/max involved) across every entry point
    def alone(errs: list[str], where: str) -> None:
        assert len(errs) == 1 and where in errs[0] and "is not of type" in errs[0], errs

    entry = _entry()
    entry["claims"]["claims"][0]["magnitude"] = bad_val
    alone(validate(entry["claims"], "claims"), "$.claims[0].magnitude")
    alone(validate(entry, "entry"), "$.claims.claims[0].magnitude")
    alone(validate_entry_docs(entry), "claims.yaml: $.claims[0].magnitude")
    for name, doc in entry.items():
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    alone(validate_entry(tmp_path), "claims.yaml: $.claims[0].magnitude")

    # Test dose.min and experiment variable dose.value across entry points too
    entry2 = _entry()
    entry2["claims"]["claims"][12]["comparison"]["dose"]["min"] = bad_val
    alone(validate(entry2["claims"], "claims"), "$.claims[12].comparison.dose.min")
    alone(validate(entry2, "entry"), "$.claims.claims[12].comparison.dose.min")
    alone(validate_entry_docs(entry2), "claims.yaml: $.claims[12].comparison.dose.min")

    entry3 = _entry()
    entry3["experiments"]["experiments"][1]["variable"]["dose"]["value"] = bad_val
    alone(validate(entry3["experiments"], "experiments"), "$.experiments[1].variable.dose.value")
    alone(validate(entry3, "entry"), "$.experiments.experiments[1].variable.dose.value")
    alone(validate_entry_docs(entry3), "experiments.yaml: $.experiments[1].variable.dose.value")

    entry4 = _entry()
    entry4["claims"]["claims"][0]["reported_stats"] = {"effect": {"ci": [1.0, bad_val]}}
    for errs in (validate(entry4["claims"], "claims"), validate(entry4, "entry"), validate_entry_docs(entry4)):
        assert len(errs) == 1 and "reported_stats.effect.ci[1]" in errs[0] and "is not a finite number" in errs[0], errs


def test_rejects_duplicate_ids_and_self_citation() -> None:
    # An interpretation that cites itself, at every entry point
    entry = _entry()
    entry["claims"]["claims"][8]["supported_by_claims"] = ["FIX.cK"]
    for errs in (validate(entry["claims"], "claims"), validate(entry, "entry"), validate_entry_docs(entry)):
        assert len(errs) == 1 and "supported_by_claims[0]" in errs[0] and "a claim cannot cite itself" in errs[0], errs

    # Duplicate claim_id where an interpretation shadows a result claim and tries to cite itself
    entry = _entry()
    dup_interp = copy.deepcopy(entry["claims"]["claims"][8])
    dup_interp["claim_id"] = "FIX.cC"
    dup_interp["supported_by_claims"] = ["FIX.cC"]
    entry["claims"]["claims"].append(dup_interp)
    for errs in (validate(entry["claims"], "claims"), validate(entry, "entry"), validate_entry_docs(entry)):
        assert len(errs) == 3, errs
        assert "duplicate claim_id 'FIX.cC'" in errs[0], errs
        assert "claims[8].supported_by_claims[0]" in errs[1] and "has claim_type interpretation" in errs[1], errs
        assert "claims[15].supported_by_claims[0]" in errs[2] and "a claim cannot cite itself" in errs[2], errs

    # Two interpretation claims sharing the same claim_id
    entry2 = _entry()
    entry2["claims"]["claims"][9]["claim_id"] = "FIX.cK"
    for errs in (validate(entry2["claims"], "claims"), validate(entry2, "entry"), validate_entry_docs(entry2)):
        assert len(errs) == 1 and "claims[9].claim_id" in errs[0] and "duplicate claim_id 'FIX.cK'" in errs[0], errs

    # Duplicate model_id, context_id, experiment_id: a repeated record that nothing else refers to
    for section, key in (("models", "model_id"), ("contexts", "context_id"), ("experiments", "experiment_id")):
        e = _entry()
        e["experiments"][section].append(copy.deepcopy(e["experiments"][section][0]))
        last = len(e["experiments"][section]) - 1
        for errs in (validate(e["experiments"], "experiments"), validate(e, "entry"), validate_entry_docs(e)):
            assert len(errs) == 1 and f"{section}[{last}].{key}" in errs[0] and f"duplicate {key}" in errs[0], errs


def test_host_taxon_only_inspects_participant_fields() -> None:
    entry = _entry()
    entry["claims"]["claims"][12]["qualifiers"] = {"note": {"kind": "gene", "label": "TP53"}}
    entry["claims"]["claims"][12]["reported_stats"] = {"x": {"kind": "protein", "label": "p53"}}
    assert validate_entry_docs(entry) == []

    # A gene inside conditions in a hosted context still requires taxon
    entry["claims"]["claims"][12]["conditions"] = [
        {"role": "via", "entity": {"kind": "gene", "label": "MDM2"}}
    ]
    errs = validate_entry_docs(entry)
    assert any("conditions[0].entity" in e and "host_taxon" in e for e in errs), errs


def test_no_spurious_cascade_errors_on_missing_kind_or_mode() -> None:
    e_paper = _entry()
    del e_paper["paper"]["kind"]
    errs = validate_entry_docs(e_paper)
    assert errs == ["paper.yaml: $: 'kind' is a required property"], errs

    e_entity = _entry()
    del e_entity["claims"]["claims"][6]["subject"]["entity"]["kind"]
    errs = validate_entry_docs(e_entity)
    assert errs == ["claims.yaml: $.claims[6].subject.entity: 'kind' is a required property"], errs

    e_mode = _entry()
    del e_mode["experiments"]["models"][0]["delivery"]["mode"]
    errs = validate_entry_docs(e_mode)
    assert errs == ["experiments.yaml: $.models[0].delivery: 'mode' is a required property"], errs


def test_quantity_min_le_max_and_ignores_qualifiers() -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["qualifiers"] = {"range": {"min": 10, "max": 1, "unit": "uM"}}
    assert validate_entry_docs(entry) == []

    entry["claims"]["claims"][12]["comparison"]["dose"] = {"min": 30, "max": 1, "unit": "mg/kg"}
    for errs in (validate(entry["claims"], "claims"), validate(entry, "entry"), validate_entry_docs(entry)):
        assert len(errs) == 1 and "comparison.dose: min (30) must be less than or equal to max (1)" in errs[0], errs

    entry2 = _entry()
    entry2["experiments"]["experiments"][1]["variable"]["time"] = {"min": 48, "max": 24, "unit": "h"}
    for errs in (validate(entry2["experiments"], "experiments"), validate(entry2, "entry"), validate_entry_docs(entry2)):
        assert len(errs) == 1 and "variable.time: min (48) must be less than or equal to max (24)" in errs[0], errs


@pytest.mark.parametrize(
    "delivery, reason",
    [
        ({"mode": "germline", "driver": {"label": "Nestin-Cre"}}, "only a conditional delivery has a driver"),
        ({"mode": "germline", "site": [{"kind": "anatomy", "label": "brain"}]}, "only a site_delivered delivery has a site"),
        ({"mode": "systemic", "site": [{"kind": "anatomy", "label": "liver"}]}, "only a site_delivered delivery has a site"),
        ({"mode": "conditional", "driver": {"label": "Nestin-Cre"}, "site": [{"kind": "anatomy", "label": "brain"}]},
         "only a site_delivered delivery has a site"),
        ({"mode": "site_delivered", "site": [{"kind": "anatomy", "label": "brain"}], "driver": {"label": "Nestin-Cre"}},
         "only a conditional delivery has a driver"),
        ({"mode": "in_culture", "driver": {"label": "Cre"}}, "only a conditional delivery has a driver"),
    ],
)
def test_delivery_rejects_mode_inappropriate_driver_and_site(delivery: dict[str, Any], reason: str) -> None:
    entry = _entry()
    entry["experiments"]["models"][0]["delivery"] = delivery
    errs = validate_entry_docs(entry)
    assert len(errs) == 1 and reason in errs[0], errs


@pytest.mark.parametrize(
    "predicate, bad_direction",
    [
        ("increases", "decrease"),
        ("increases", "null"),
        ("increases", "present"),
        ("increases", "bidirectional"),
        ("decreases", "increase"),
        ("decreases", "null"),
        ("no_effect_on", "increase"),
        ("no_effect_on", "decrease"),
        ("not_associated_with", "increase"),
        ("not_associated_with", "decrease"),
        ("positively_associated_with", "decrease"),
        ("positively_associated_with", "null"),
        ("negatively_associated_with", "increase"),
        ("negatively_associated_with", "null"),
        ("binds", "increase"),
        ("component_of", "null"),
        ("marker_of", "decrease"),
        ("expressed_in", "increase"),
        ("localizes_to", "bidirectional"),
    ],
)
def test_predicate_direction_consistency(predicate: str, bad_direction: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["predicate"] = predicate
    entry["claims"]["claims"][0]["direction"] = bad_direction
    errs = validate_entry_docs(entry)
    assert len(errs) == 1 and errs[0].startswith("claims.yaml: $.claims[0].direction:"), errs
    assert re.search(rf"\b{predicate}\b.* direction", errs[0]), errs


@pytest.mark.parametrize(
    "predicate", ["differs_between", "required_for", "sufficient_for", "modifies", "mediates", "moderates", "predicts",
                  "under_selection_in", "conserved_across", "gained_in", "lost_in"],
)
def test_predicates_left_open_take_any_direction(predicate: str) -> None:
    for direction in ("increase", "decrease", "null", "bidirectional", "present"):
        entry = _entry()
        entry["claims"]["claims"][0]["predicate"] = predicate
        entry["claims"]["claims"][0]["direction"] = direction
        assert validate_entry_docs(entry) == [], (predicate, direction)


@pytest.mark.parametrize(
    "bad_comparison, reason",
    [
        ({"type": "dose_response"}, "a dose_response comparison carries its dose range"),
        ({"type": "dose_response", "dose": {"value": 3, "unit": "mg/kg"}}, "carries a range"),
        ({"type": "time_course"}, "a time_course comparison carries its time range"),
        ({"type": "time_course", "time": {"value": 24, "unit": "h"}}, "carries a range"),
        ({"type": "time_course", "time": {"min": 1, "max": 24, "unit": "h"}, "dose": {"value": 5, "unit": "uM"}},
         "comparison carries a dose only for a dose_response trend"),
        ({"type": "two_group", "comparator": {"label": "vehicle"}, "dose": {"value": 10, "unit": "uM"}},
         "comparison carries a dose only for a dose_response trend"),
    ],
)
def test_comparison_dose_and_time_rules(bad_comparison: dict[str, Any], reason: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][12]["comparison"] = bad_comparison
    errs = validate_entry_docs(entry)
    assert len(errs) == 1 and reason in errs[0], errs


def test_comparison_accepts_valid_time_course_and_dose_response_ranges() -> None:
    for comp in (
        {"type": "time_course", "time": {"min": 1, "max": 24, "unit": "h"}},
        {"type": "time_course", "time": {"label": "0 to 48 h"}},
        {"type": "dose_response", "dose": {"label": "1 to 100 uM"}},
        {"type": "dose_response", "dose": {"min": 1, "max": 10, "unit": "mg/kg"}, "time": {"value": 24, "unit": "h"}},
        {"type": "two_group", "comparator": {"label": "vehicle"}, "time": {"value": 24, "unit": "h"}},
        {"type": "survival", "comparator": {"label": "control"}, "time": {"min": 1, "max": 5, "unit": "year"}},
    ):
        entry = _entry()
        entry["claims"]["claims"][12]["comparison"] = comp
        assert validate_entry_docs(entry) == []


GENETIC = "a genetic perturbation (knockout, knockdown, overexpression, mutation) acts on a gene"
TREATMENT = "a treatment applies an agent or exposure"


@pytest.mark.parametrize(
    "perturbation, reason",
    [
        ({"action": "knockout", "entity": {"kind": "chemical", "label": "soticlestat"}}, GENETIC),
        ({"action": "knockdown", "entity": {"kind": "measured_outcome", "label": "survival"}}, GENETIC),
        ({"action": "overexpression", "entity": {"kind": "protein", "label": "p53"}}, GENETIC),
        ({"action": "mutation", "entity": {"kind": "chemical", "label": "drug"}, "detail": "fixture"}, GENETIC),
        ({"action": "treatment", "entity": {"kind": "gene", "label": "TP53"}}, TREATMENT),
        ({"action": "treatment", "entity": {"kind": "measured_outcome", "label": "IC50"}}, TREATMENT),
    ],
)
def test_action_against_entity_kind(perturbation: dict[str, Any], reason: str) -> None:
    entry = _entry()
    entry["claims"]["claims"][0]["subject"] = perturbation
    errs = validate_entry_docs(entry)
    assert len(errs) == 1 and "$.claims[0].subject.entity.kind" in errs[0] and reason in errs[0], errs

    # Also enforced on experiment.variable
    entry2 = _entry()
    entry2["experiments"]["experiments"][1]["variable"] = {**perturbation, "delivery": {"mode": "in_culture"}}
    errs = validate_entry_docs(entry2)
    assert len(errs) == 1 and "$.experiments[1].variable.entity.kind" in errs[0] and reason in errs[0], errs


def _one(errs: list[str], where: str, reason: str) -> None:
    assert len(errs) == 1 and where in errs[0] and reason in errs[0], errs


def test_cross_file_id_refs_and_entry_point_consistency(tmp_path: Path) -> None:
    # paper_id mismatch
    e = _entry()
    e["claims"]["paper_id"] = "PMC_OTHER"
    for errs in (validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "paper_id", "'PMC_OTHER' does not match paper.yaml paper_id")

    # dangling context.model_id (also caught in single-file validate(experiments))
    e = _entry()
    e["experiments"]["contexts"][2]["model_id"] = "m_missing"
    for errs in (validate(e["experiments"], "experiments"), validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "contexts[2].model_id", "'m_missing' is not the model_id of a model in this file")

    # dangling experiment.context_id
    e = _entry()
    e["experiments"]["experiments"][1]["context_id"] = "ctx_missing"
    for errs in (validate(e["experiments"], "experiments"), validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "experiments[1].context_id", "'ctx_missing' is not the context_id of a context in this file")

    # dangling claim.context_id
    e = _entry()
    e["claims"]["claims"][0]["context_id"] = "ctx_missing"
    for errs in (validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "claims[0].context_id", "'ctx_missing' is not a context_id in experiments.yaml")

    # dangling claim.backed_by
    e = _entry()
    e["claims"]["claims"][0]["backed_by"] = ["FIX.e99"]
    for errs in (validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "claims[0].backed_by[0]", "'FIX.e99' is not an experiment_id in experiments.yaml")

    # dangling link.claim_id
    e = _entry()
    e["links"]["links"] = [{
        "claim_id": "FIX.cNOPE", "contrast_id": "x.y", "link_status": "proposed",
        "link_type": "same_experiment", "variable_match": "exact",
        "context_match": "exact", "modality_match": "same", "feature_id": "ENSG00000143367",
    }]
    for errs in (validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "links[0].claim_id", "'FIX.cNOPE' is not a claim_id in claims.yaml")

    # migration marker on paper.kind caught in single-file validate(paper) too
    e = _entry()
    e["paper"]["kind"] = migration_marker()
    for errs in (validate(e["paper"], "paper"), validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "kind", "is written only by the migration; a contributor's entry never holds it")

    # interpretation citing hypothesis caught in validate(entry, "entry") too
    e = _entry()
    e["claims"]["claims"][5]["claim_type"] = "hypothesis"
    e["claims"]["claims"][8]["supported_by_claims"] = ["FIX.cH"]
    for errs in (validate(e["claims"], "claims"), validate(e, "entry"), validate_entry_docs(e)):
        _one(errs, "claims[8].supported_by_claims[0]", "'FIX.cH' has claim_type hypothesis; it must be a result claim")


def test_registry_id_check_is_on_by_default() -> None:
    from a4b.registry import Registry
    from a4b.schema_v02 import check_registry_ids, has_gene_table

    reg = Registry.load(REPO_ROOT)
    assert validate_entry(VALID, reg=reg) == []
    assert check_registry_ids(_entry(), reg) == []
    assert has_gene_table(reg, "NCBITaxon:9606") and has_gene_table(reg, "NCBITaxon:10090")
    assert has_gene_table(reg, "NCBITaxon:3702") and has_gene_table(reg, "NCBITaxon:10116")
    assert not has_gene_table(reg, "NCBITaxon:4081") and not has_gene_table(reg, "NCBITaxon:10029")

    # Strings that are not registry gene identifiers are refused by default, in a species with a gene table
    for bad_id in ("TP53", "AKT1", "p-AKT", "x", "HGNC:11998", "UniProtKB:P31749", "GO:0005634", "AT0G00000"):
        e = _entry()
        e["claims"]["claims"][1]["object"]["id"] = bad_id
        errs = validate_entry_docs(e)
        assert errs == [f"claims.yaml: $.claims[1].object.id: {bad_id!r} is not in the registry"], errs
        assert validate_entry_docs(e, skip_registry=True) == [], bad_id

    # In a species with no gene table an id is refused and the label alone is accepted
    e = _entry()
    e["claims"]["claims"][14]["object"]["id"] = "AT0G00000"
    errs = validate_entry_docs(e, reg=reg)
    assert len(errs) == 1 and "no gene table for NCBITaxon:4081" in errs[0], errs
    assert "id" not in _entry()["claims"]["claims"][14]["object"]


def test_migration_handles_bad_cell_line_and_bad_ids(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    for name in FILES:
        (src / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text(), encoding="utf-8")
    exp = _load(src / "experiments.yaml")
    exp["contexts"][0]["cell_line"] = "UNRESOLVED:"
    exp["contexts"][1]["cell_line"] = "   "
    (src / "experiments.yaml").write_text(yaml.safe_dump(exp), encoding="utf-8")
    claims = _load(src / "claims.yaml")
    claims["claims"][0]["subject"]["target"] = "CHEBI:bad"
    claims["claims"][1]["object"]["id"] = "PENDING:0123456789ab"
    (src / "claims.yaml").write_text(yaml.safe_dump(claims), encoding="utf-8")

    out = tmp_path / "out"
    res = _run(src, out)
    assert res.returncode == 0, res.stderr
    assert validate_entry(out, allow_migration_markers=True) == []
    new_exp = _load(out / "experiments.yaml")
    assert "cell_line" not in new_exp["contexts"][0]
    assert "cell_line" not in new_exp["contexts"][1]
    new_claims = _load(out / "claims.yaml")["claims"]
    assert "id" not in new_claims[0]["subject"]["entity"]
    assert new_claims[0]["subject"]["entity"]["label"] == "CHEBI:bad"
    assert "id" not in new_claims[1]["object"]
    report = json.loads((out / "migration_report.json").read_text())
    not_carried = _field_counts(report, "not_carried")
    assert not_carried.get("cell_line") == 2
    assert not_carried.get("subject.entity.id") == 1
    assert not_carried.get("object.id") == 1


def test_migration_handles_yaml_date_and_bad_yaml(tmp_path: Path) -> None:
    src = tmp_path / "src_date"
    src.mkdir()
    for name in FILES:
        (src / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text(), encoding="utf-8")
    # Unquoted YAML date in qualifiers -> datetime.date object
    claims_text = (src / "claims.yaml").read_text(encoding="utf-8")
    claims = _load(src / "claims.yaml")
    claims["claims"][0]["qualifiers"] = {"recorded": "PLACEHOLDER_DATE"}
    (src / "claims.yaml").write_text(
        yaml.safe_dump(claims).replace("PLACEHOLDER_DATE", "2026-01-15"), encoding="utf-8"
    )
    out = tmp_path / "out_date"
    res = _run(src, out)
    assert res.returncode == 0, res.stderr
    assert "2026-01-15" in (out / "migration_report.json").read_text(encoding="utf-8")

    # Malformed YAML produces clean MigrationError (no traceback)
    bad = tmp_path / "src_bad"
    bad.mkdir()
    for name in FILES:
        (bad / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text(), encoding="utf-8")
    (bad / "claims.yaml").write_text("claims: [unclosed\n", encoding="utf-8")
    res_bad = _run(bad, tmp_path / "out_bad")
    assert res_bad.returncode != 0
    assert "Traceback" not in res_bad.stderr
    assert "not valid YAML" in res_bad.stderr


def test_migration_flags_silent_carries_and_carries_variable_detail(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    for name in FILES:
        (src / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text(), encoding="utf-8")
    exp = _load(src / "experiments.yaml")
    exp["contexts"][0]["cell_line"] = "panel: SW480, HCT116, SW620"
    exp["contexts"][1]["anatomy"] = "UNRESOLVED:leaf and root"
    exp["experiments"][0]["variable"]["detail"] = "oral gavage daily"
    (src / "experiments.yaml").write_text(yaml.safe_dump(exp), encoding="utf-8")
    claims = _load(src / "claims.yaml")
    claims["claims"][0]["object"] = {"type": "disease_state", "id": "MONDO:0001734"}
    (src / "claims.yaml").write_text(yaml.safe_dump(claims), encoding="utf-8")

    out = tmp_path / "out"
    res = _run(src, out)
    assert res.returncode == 0, res.stderr
    assert validate_entry(out, allow_migration_markers=True) == []
    new_exp = _load(out / "experiments.yaml")
    assert new_exp["experiments"][0]["variable"]["detail"] == "oral gavage daily"
    new_claims = _load(out / "claims.yaml")["claims"]
    assert new_claims[0]["object"]["kind"] == "disease"
    assert new_claims[0]["object"]["id"] == "MONDO:0001734"
    report = json.loads((out / "migration_report.json").read_text())
    review = _field_counts(report, "review")
    assert review.get("cell_line") == 1
    assert review.get("anatomy") == 1
    assert report["compound_participants"] == 2
    assert "variable.detail" not in _field_counts(report, "not_carried")


# Round 3: the migration marker, entry-point robustness


MARKER_REASON = "is written only by the migration; a contributor's entry never holds it"


def test_contributor_entry_refuses_markers_at_every_entry_point(tmp_path: Path) -> None:
    marker = migration_marker()
    paper = _entry()["paper"]
    paper["migrated_from"] = "0.1"
    assert validate(paper, "paper") == [
        "$.migrated_from: only the migration sets migrated_from; a contributor's entry never holds it"
    ]
    assert validate(paper, "paper", allow_migration_markers=True) == []

    claims = _entry()["claims"]
    claims["claims"][0]["comparison"] = marker
    assert validate(claims, "claims") == [f"$.claims[0].comparison: {marker!r} {MARKER_REASON}"]
    assert validate(claims, "claims", allow_migration_markers=True) == []

    exp = _entry()["experiments"]
    exp["contexts"][0]["taxon"] = marker
    assert validate(exp, "experiments") == [f"$.contexts[0].taxon: {marker!r} {MARKER_REASON}"]

    entry = _entry()
    entry["claims"]["claims"][0]["comparison"] = marker
    assert validate(entry, "entry") == [f"$.claims.claims[0].comparison: {marker!r} {MARKER_REASON}"]
    assert validate_entry_docs(entry) == [f"claims.yaml: $.claims[0].comparison: {marker!r} {MARKER_REASON}"]
    for name, doc in entry.items():
        (tmp_path / f"{name}.yaml").write_text(yaml.safe_dump(doc), encoding="utf-8")
    assert validate_entry(tmp_path) == [f"claims.yaml: $.claims[0].comparison: {marker!r} {MARKER_REASON}"]


def test_hand_set_migrated_from_lifts_no_rule() -> None:
    marker = migration_marker()
    entry = _entry()
    entry["paper"]["migrated_from"] = "0.1"
    entry["claims"]["claims"][0]["comparison"] = marker
    errs = validate_entry_docs(entry)
    assert len(errs) == 2 and all("migrat" in e for e in errs), errs
    assert validate_entry_docs(entry, allow_migration_markers=True) == []


def test_validate_entry_reports_unreadable_files_cleanly(tmp_path: Path) -> None:
    for name in FILES:
        (tmp_path / f"{name}.yaml").write_text((VALID / f"{name}.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "claims.yaml").write_bytes(b"claims: \xff\xfe\n")
    errs = validate_entry(tmp_path)
    assert len(errs) == 1 and errs[0].startswith("claims.yaml: not UTF-8 text"), errs

    (tmp_path / "claims.yaml").unlink()
    (tmp_path / "claims.yaml").mkdir()
    assert validate_entry(tmp_path) == ["claims.yaml: is a folder, not a file"]

    assert validate_entry(tmp_path / "paper.yaml") == [f"{tmp_path / 'paper.yaml'}: not a folder"]


def test_migration_marks_what_v0_2_refuses_instead_of_writing_it(tmp_path: Path) -> None:
    src = tmp_path / "src"
    src.mkdir()
    for name in FILES:
        (src / f"{name}.yaml").write_text((DEMO / f"{name}.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    claims = _load(src / "claims.yaml")
    c01, c02, c03 = claims["claims"]
    c01["direction"] = "present"
    c01["qualifiers"] = {"duration": "7 days", "Dose": "1 mg/kg"}
    c02["subject"] = {"type": "perturbation", "kind": "mutation", "target": "ENSMUSG00000029752"}
    c02["object"] = {"type": "gene", "id": "ENSG00000141510"}
    c03["object"] = {"type": "protein", "id": "ENSMUSG00000029752"}
    c03["qualifiers"] = {"assay_level": "phospho-protein"}
    c03["backed_by"] = ["PMC0000001.e01"]
    (src / "claims.yaml").write_text(yaml.safe_dump(claims), encoding="utf-8")

    out = tmp_path / "out"
    res = _run(src, out)
    assert res.returncode == 0, res.stderr
    assert validate_entry(out, allow_migration_markers=True) == []
    marker = migration_marker()
    new = {c["claim_id"]: c for c in _load(out / "claims.yaml")["claims"]}
    assert new["PMC0000001.c01"]["direction"] == marker
    assert new["PMC0000001.c01"]["qualifiers"] == {"duration": "7 days"}
    assert new["PMC0000001.c02"]["subject"]["detail"] == marker
    assert new["PMC0000001.c02"]["object"] == {"kind": marker, "label": "ENSG00000141510"}
    assert new["PMC0000001.c03"]["object"]["form"] == marker
    assert new["PMC0000001.c03"]["backed_by"] == marker
    report = json.loads((out / "migration_report.json").read_text())
    items = {(rid, i["field"]): i for rid, recs in report["records"]["claims"].items() for i in recs}
    assert items[("PMC0000001.c01", "direction")]["status"] == "unknown"
    assert "Writing Rule 16" in items[("PMC0000001.c01", "qualifiers.Dose")]["reason"]
    assert items[("PMC0000001.c02", "subject.detail")]["status"] == "unknown"
    assert items[("PMC0000001.c02", "object.id")]["status"] == "not_carried"
    assert items[("PMC0000001.c03", "object.form")]["v0_1"] == {"assay_level": "phospho-protein"}
    assert items[("PMC0000001.c03", "backed_by")]["v0_1"] == ["PMC0000001.e01"]
