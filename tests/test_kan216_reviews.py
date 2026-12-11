"""KAN-216: review sample, review file check and per-contributor claim agreement counts."""

from __future__ import annotations

import hashlib
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import reviews  # noqa: E402
from a4b.reviews import (  # noqa: E402
    ReviewError,
    check_review,
    contributor_claim_agreement,
    data_evidence,
    planted_check,
    review_sample,
    review_task,
    reviewer_plant_record,
)

PAPER = "PMC9000001"
CONTRIB, CONTRIB_ID = "fake-author", 111
REVIEWER, REVIEWER_ID = "Fake-Reviewer", 222


def make_paper(root: Path, pmcid: str = PAPER, contributor: str = CONTRIB, n_claims: int = 14, data_id: int | None = CONTRIB_ID) -> Path:
    folder = root / pmcid[:7] / pmcid
    folder.mkdir(parents=True)
    (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": pmcid, "provenance": {"contributor": contributor}}))
    claims = {"claims": [{"claim_id": f"{pmcid}.c{i:02d}"} for i in range(1, n_claims + 1)]}
    (folder / "claims.yaml").write_text(yaml.safe_dump(claims))
    if data_id is not None:
        (folder / "data.yaml").write_text(yaml.safe_dump({"provenance": {"contributor_id": data_id}}))
    return folder


def claims_sha(folder: Path) -> str:
    return hashlib.sha256((folder / "claims.yaml").read_bytes()).hexdigest()


def claim_ids(folder: Path) -> list[str]:
    return [c["claim_id"] for c in yaml.safe_load((folder / "claims.yaml").read_text())["claims"]]


def good_doc(folder: Path, reviewer: str = REVIEWER, reviewer_id: int = REVIEWER_ID) -> dict:
    sample = review_sample(folder.name, reviewer_id, claim_ids(folder))
    return {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": claims_sha(folder),
        "provenance": {"reviewer": reviewer, "reviewer_id": reviewer_id, "model": "fake-model", "reviewed_at": "2026-12-06"},
        "verdicts": [{"claim_id": c, "verdict": "agrees", "quote": "a sentence from the paper", "where": "Results"} for c in sample],
    }


from conftest import write_review_file as write_review


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    return make_paper(tmp_path)


# review_sample

def test_sample_is_deterministic_and_in_hash_order() -> None:
    ids = [f"{PAPER}.c{i:02d}" for i in range(30)]
    a = review_sample(PAPER, 5, ids)
    assert a == review_sample(PAPER, 5, list(reversed(ids)))
    key = lambda c: hashlib.sha256(f"{PAPER}:5:{c}".encode()).hexdigest()  # noqa: E731
    assert a == sorted(ids, key=key)[:10]


def test_sample_differs_by_reviewer_and_caps_at_ten() -> None:
    ids = [f"{PAPER}.c{i:02d}" for i in range(30)]
    assert len(review_sample(PAPER, 5, ids)) == 10
    assert review_sample(PAPER, 5, ids) != review_sample(PAPER, 6, ids)


def test_sample_with_fewer_than_ten_takes_all() -> None:
    ids = [f"{PAPER}.c{i:02d}" for i in range(4)]
    assert sorted(review_sample(PAPER, 5, ids)) == ids


# check_review

def test_good_review_passes(folder: Path) -> None:
    assert check_review(folder, write_review(folder, good_doc(folder))) == []


def refuses(folder: Path, doc: dict, fragment: str, name: str | None = None, **kw: object) -> None:
    problems = check_review(folder, write_review(folder, doc, name), **kw)
    assert any(fragment in p for p in problems), problems


def test_refuses_wrong_paper_id(folder: Path) -> None:
    doc = good_doc(folder)
    doc["paper_id"] = "PMC9000002"
    refuses(folder, doc, "does not match folder")


def test_refuses_wrong_file_name(folder: Path) -> None:
    refuses(folder, good_doc(folder), "file name", name="someone-else.yaml")


def test_refuses_stale_claims_hash(folder: Path) -> None:
    doc = good_doc(folder)
    doc["claims_sha256"] = "0" * 64
    refuses(folder, doc, "claims_sha256")


def test_refuses_reviewer_equal_to_contributor_by_login(folder: Path) -> None:
    refuses(folder, good_doc(folder, reviewer="FAKE-AUTHOR", reviewer_id=333), "paper's contributor")


def test_refuses_reviewer_equal_to_contributor_by_id(folder: Path) -> None:
    refuses(folder, good_doc(folder, reviewer_id=CONTRIB_ID), "reviewer_id")


def test_refuses_reviewer_id_equal_to_given_contributor_id(tmp_path: Path) -> None:
    folder = make_paper(tmp_path, data_id=None)
    refuses(folder, good_doc(folder), "reviewer_id", contributor_id=REVIEWER_ID)


def test_refuses_missing_extra_and_duplicate_ids(folder: Path) -> None:
    doc = good_doc(folder)
    doc["verdicts"].pop()
    refuses(folder, doc, "missing")
    doc = good_doc(folder)
    outside = next(c for c in claim_ids(folder) if c not in {v["claim_id"] for v in doc["verdicts"]})
    doc["verdicts"][0]["claim_id"] = outside
    refuses(folder, doc, "extra")
    doc = good_doc(folder)
    doc["verdicts"][1] = dict(doc["verdicts"][0])
    refuses(folder, doc, "more than once")


def test_refuses_overclaim_with_other_verdict(folder: Path) -> None:
    doc = good_doc(folder)
    doc["verdicts"][0]["overclaim"] = True
    doc["verdicts"][0]["note"] = "claims causation"
    refuses(folder, doc, "review")


def test_overclaim_needs_note_and_passes_with_different_form(folder: Path) -> None:
    doc = good_doc(folder)
    doc["verdicts"][0].update(verdict="different_form", overclaim=True)
    refuses(folder, doc, "note")
    doc["verdicts"][0]["note"] = "paper shows a correlation only"
    assert check_review(folder, write_review(folder, doc)) == []


@pytest.mark.parametrize("verdict, drop", [("conflicts", "note"), ("cannot_check", "note"), ("agrees", "quote"), ("different_form", "where")])
def test_refuses_missing_required_field(folder: Path, verdict: str, drop: str) -> None:
    doc = good_doc(folder)
    doc["verdicts"][0].update(verdict=verdict, note="n")
    doc["verdicts"][0].pop(drop, None)
    refuses(folder, doc, "review")


def test_cannot_check_needs_only_a_note(folder: Path) -> None:
    doc = good_doc(folder)
    doc["verdicts"][0] = {"claim_id": doc["verdicts"][0]["claim_id"], "verdict": "cannot_check", "note": "no access"}
    assert check_review(folder, write_review(folder, doc)) == []


def test_refuses_extra_key(folder: Path) -> None:
    doc = good_doc(folder)
    doc["verdicts"][0]["score"] = 1
    refuses(folder, doc, "review")


def test_refuses_oversize_file(folder: Path) -> None:
    doc = good_doc(folder)
    doc["verdicts"][0]["note"] = "x" * (reviews.MAX_REVIEW_YAML_BYTES + 1)
    refuses(folder, doc, "exceed")


def test_verify_quotes(folder: Path) -> None:
    path = write_review(folder, good_doc(folder))
    assert check_review(folder, path, verify_quotes=True, paper_text="Text with a sentence from the paper in it.") == []
    problems = check_review(folder, path, verify_quotes=True, paper_text="Unrelated text of some length here.")
    assert any("not found in the paper text" in p for p in problems)


# contributor_claim_agreement

def test_agreement_counts_over_a_small_tree(tmp_path: Path) -> None:
    p1 = make_paper(tmp_path, "PMC9000001", "fake-author", data_id=111)
    p2 = make_paper(tmp_path, "PMC9000002", "fake-author", data_id=111)
    p3 = make_paper(tmp_path, "PMC9000003", "other-author", data_id=444)
    stale = make_paper(tmp_path, "PMC9000004", "other-author", data_id=444)
    unknown = make_paper(tmp_path, "PMC9000005", "Third-Author", data_id=None)
    nobody = make_paper(tmp_path, "PMC9000006", "x", data_id=None)
    (nobody / "paper.yaml").write_text(yaml.safe_dump({"paper_id": "PMC9000006", "provenance": {}}))

    d = good_doc(p1)
    d["verdicts"][0].update(verdict="different_form", overclaim=True, note="correlation only")
    d["verdicts"][1].update(verdict="different_form")
    d["verdicts"][2].update(verdict="conflicts", note="opposite direction")
    d["verdicts"][3] = {"claim_id": d["verdicts"][3]["claim_id"], "verdict": "cannot_check", "note": "unclear"}
    write_review(p1, d)
    write_review(p2, good_doc(p2, reviewer="Rev-Two", reviewer_id=555))
    write_review(p3, good_doc(p3))
    write_review(stale, good_doc(stale))
    (stale / "claims.yaml").write_text(yaml.safe_dump({"claims": [{"claim_id": "PMC9000004.c01"}]}))
    write_review(unknown, good_doc(unknown))
    write_review(nobody, good_doc(nobody))

    skipped: list[dict[str, str]] = []
    out = contributor_claim_agreement(tmp_path, stale_reviews=skipped)
    assert list(out) == ["fake-author", "other-author", "third-author"]
    assert out["fake-author"] == {"login": "fake-author", "checked": 19, "agrees": 16, "different_form": 2, "overclaim": 1,
                        "conflicts": 1, "conflicts_reviews_differ": 0, "cannot_check": 1, "data_checked": 0,
                        "data_unsupported": 0}
    assert out["other-author"]["checked"] == 10 and out["other-author"]["agrees"] == 10
    assert out["third-author"]["login"] == "Third-Author" and out["third-author"]["checked"] == 10
    assert sorted(Path(s["path"]).parent.parent.name for s in skipped) == ["PMC9000004", "PMC9000006"]
    assert skipped[0]["reason"] == reviews.NOT_IN_HISTORY and "no contributor" in skipped[1]["reason"]


def test_agreement_raises_on_malformed_review(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    doc = good_doc(f)
    doc["verdicts"][0]["verdict"] = "maybe"
    write_review(f, doc)
    with pytest.raises(ReviewError):
        contributor_claim_agreement(tmp_path)


# planted checks

MARKED = {"direction": "increase", "significance": "significant"}


def add_fields(folder: Path, **fields: str) -> list[dict]:
    doc = yaml.safe_load((folder / "claims.yaml").read_text())
    for c in doc["claims"]:
        c.update(fields)
    (folder / "claims.yaml").write_text(yaml.safe_dump(doc))
    return doc["claims"]


def task_ids(folder: Path, reviewer_id: int = REVIEWER_ID) -> list[str]:
    claims = yaml.safe_load((folder / "claims.yaml").read_text())["claims"]
    return [c["claim_id"] for c in review_task(folder.name, reviewer_id, claims)]


def task_doc(folder: Path, verdict: str = "agrees", reviewer: str = REVIEWER, reviewer_id: int = REVIEWER_ID) -> dict:
    doc = good_doc(folder, reviewer, reviewer_id)
    plant = planted_check(folder.name, reviewer_id, yaml.safe_load((folder / "claims.yaml").read_text())["claims"])["claim_id"]
    doc["verdicts"] = [
        {"claim_id": c, "verdict": verdict, "quote": "q", "where": "w", "note": "n"} if c == plant
        else {"claim_id": c, "verdict": "agrees", "quote": "q", "where": "w"}
        for c in task_ids(folder, reviewer_id)
    ]
    return doc


def distinct_claims(folder: Path) -> list[dict]:
    doc = yaml.safe_load((folder / "claims.yaml").read_text())
    for i, c in enumerate(doc["claims"]):
        c.update(MARKED, subject=f"s{i}")
    (folder / "claims.yaml").write_text(yaml.safe_dump(doc))
    return doc["claims"]


def test_plant_is_deterministic_and_differs_by_reviewer(folder: Path) -> None:
    claims = distinct_claims(folder)
    assert planted_check(PAPER, 5, claims) == planted_check(PAPER, 5, list(reversed(claims)))
    assert len({planted_check(PAPER, r, claims)["subject"] for r in range(1, 30)}) > 1


def test_plant_flips_exactly_one_field_and_uses_a_new_id(folder: Path) -> None:
    claims = distinct_claims(folder)
    plant = planted_check(PAPER, 5, claims)
    assert plant["claim_id"] == f"{PAPER}.c15"
    original = next(c for c in claims if c["subject"] == plant["subject"])
    assert {k for k in plant if plant[k] != original[k]} == {"claim_id", "direction"}
    assert plant["direction"] == "decrease"


def test_plant_falls_back_to_significance_then_none(folder: Path) -> None:
    claims = add_fields(folder, significance="not_significant")
    assert planted_check(PAPER, 5, claims)["significance"] == "significant"
    assert planted_check(PAPER, 5, add_fields(folder, significance="unknown")) is None
    assert planted_check(PAPER, 5, [{"claim_id": "PMC9000001.c01"}]) is None


def test_plant_id_hashes_when_ids_do_not_follow_the_pattern() -> None:
    claims = [{"claim_id": f"x{i}", "direction": "decrease"} for i in range(3)]
    plant = planted_check(PAPER, 5, claims)
    assert plant["claim_id"] == f"{PAPER}.c" + hashlib.sha256(f"plant-id:{PAPER}:5".encode()).hexdigest()[:4]
    assert plant["direction"] == "increase"
    full = [{"claim_id": f"{PAPER}.c{i:02d}", "direction": "decrease"} for i in range(1, 100)]
    assert planted_check(PAPER, 5, full)["claim_id"] not in {c["claim_id"] for c in full}


def test_task_includes_unmarked_plant_in_mixed_order(folder: Path) -> None:
    add_fields(folder, **MARKED)
    claims = yaml.safe_load((folder / "claims.yaml").read_text())["claims"]
    positions = set()
    for r in range(1, 40):
        ids = [c["claim_id"] for c in review_task(PAPER, r, claims)]
        plant = planted_check(PAPER, r, claims)["claim_id"]
        assert len(ids) == 11 and plant in ids
        assert set(ids) - {plant} == set(review_sample(PAPER, r, [c["claim_id"] for c in claims]))
        positions.add(ids.index(plant))
    assert len(positions) > 1


def test_cli_sample_and_template_show_the_plant_unmarked(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = make_paper(tmp_path)
    add_fields(folder, predicate="associated_with", **MARKED)
    assert main(["review-sample", PAPER, "--reviewer-id", "222", "--papers-root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if not ln.startswith(" ")]
    assert lines == task_ids(folder, 222) and len(lines) == 11
    assert "plant" not in out.lower()
    argv = ["review-template", PAPER, "--reviewer", "Fake-Reviewer", "--reviewer-id", "222", "--model", "m", "--papers-root", str(tmp_path)]
    assert main(argv) == 0
    text = (folder / "reviews" / "fake-reviewer.yaml").read_text()
    assert "plant" not in text.lower()
    assert [v["claim_id"] for v in yaml.safe_load(text)["verdicts"]] == lines


def test_check_review_requires_the_plant(folder: Path) -> None:
    add_fields(folder, **MARKED)
    assert check_review(folder, write_review(folder, task_doc(folder))) == []
    plant = planted_check(PAPER, REVIEWER_ID, yaml.safe_load((folder / "claims.yaml").read_text())["claims"])["claim_id"]
    doc = task_doc(folder)
    doc["verdicts"] = [v for v in doc["verdicts"] if v["claim_id"] != plant]
    refuses(folder, doc, "missing")
    refuses(folder, good_doc(folder), plant)


def test_agreement_ignores_the_plant(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    add_fields(folder, **MARKED)
    write_review(folder, task_doc(folder, "conflicts"))
    row = contributor_claim_agreement(tmp_path)["fake-author"]
    assert row["checked"] == 10 and row["agrees"] == 10 and row["conflicts"] == 0


def test_plant_record_counts_caught_and_missed(tmp_path: Path) -> None:
    p1 = make_paper(tmp_path, "PMC9000001")
    p2 = make_paper(tmp_path, "PMC9000002")
    p3 = make_paper(tmp_path, "PMC9000003")
    for p in (p1, p2):
        add_fields(p, **MARKED)
    write_review(p1, task_doc(p1, "conflicts"))
    write_review(p2, task_doc(p2, "agrees"))
    write_review(p3, good_doc(p3))
    write_review(p1, task_doc(p1, "agrees", reviewer="Rev-Two", reviewer_id=555))
    record = reviewer_plant_record(tmp_path)
    assert record == {"fake-reviewer": {"login": "Fake-Reviewer", "planted": 2, "caught": 1},
                      "rev-two": {"login": "Rev-Two", "planted": 1, "caught": 0}}


def test_plant_record_reports_stale_and_raises_on_malformed(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    add_fields(folder, **MARKED)
    write_review(folder, task_doc(folder, "conflicts"))
    add_fields(folder, direction="decrease")
    stale: list[dict[str, str]] = []
    assert reviewer_plant_record(tmp_path, stale_reviews=stale) == {}
    assert len(stale) == 1 and "not found in git history" in stale[0]["reason"]
    doc = good_doc(folder)
    doc["verdicts"][0]["verdict"] = "maybe"
    write_review(folder, doc)
    with pytest.raises(ReviewError):
        reviewer_plant_record(tmp_path)


def test_planting_never_writes_claims_yaml(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    add_fields(folder, **MARKED)
    path = folder / "claims.yaml"
    before = path.read_bytes()
    claims = yaml.safe_load(before)["claims"]
    planted_check(PAPER, 5, claims)
    review_task(PAPER, 5, claims)
    write_review(folder, task_doc(folder))
    check_review(folder, folder / "reviews" / "fake-reviewer.yaml")
    contributor_claim_agreement(tmp_path)
    reviewer_plant_record(tmp_path)
    assert main(["review-sample", PAPER, "--reviewer-id", "222", "--papers-root", str(tmp_path)]) == 0
    assert path.read_bytes() == before
    assert claims == yaml.safe_load(before)["claims"]


# data question

def add_data(folder: Path, claim_id: str) -> None:
    table = {
        "table_id": "t1",
        "source": {"supplement_filename": "table_s1.xlsx", "archive_member": None, "accession": None,
                   "sheet": "Sheet1", "cell_range": "A1:F90"},
        "columns": {"feature": "gene", "effect_value": "log2FC", "p_value": "pval", "p_adjust": "padj", "se": None},
        "claim_evidence": [{"claim_id": claim_id, "feature_label": "GENE1", "effect_value": 1.5, "p_value": 0.01,
                            "p_adjust": 0.04, "source_row_index": 7}],
    }
    (folder / "data.yaml").write_text(yaml.safe_dump({"provenance": {"contributor_id": CONTRIB_ID}, "tables": [table]}))


def data_doc(folder: Path, claim_id: str, supports: str = "yes") -> dict:
    doc = task_doc(folder)
    for v in doc["verdicts"]:
        if v["claim_id"] == claim_id:
            v["data_supports"] = supports
    return doc


@pytest.fixture
def backed(folder: Path) -> tuple[Path, str]:
    add_fields(folder, **MARKED)
    cid = next(i for i in task_ids(folder) if i in claim_ids(folder))
    add_data(folder, cid)
    return folder, cid


def test_data_evidence_lists_table_source_columns_and_row(backed: tuple[Path, str]) -> None:
    folder, cid = backed
    ev = data_evidence(folder, set(claim_ids(folder)))
    assert list(ev) == [cid]
    assert ev[cid][0]["table_id"] == "t1" and ev[cid][0]["file"] == "table_s1.xlsx"
    assert ev[cid][0]["sheet"] == "Sheet1" and ev[cid][0]["cell_range"] == "A1:F90"
    assert ev[cid][0]["columns"] == {"feature": "gene", "effect_value": "log2FC", "p_value": "pval", "p_adjust": "padj"}
    assert ev[cid][0]["row"]["source_row_index"] == 7 and ev[cid][0]["row"]["feature_label"] == "GENE1"
    assert data_evidence(folder / "nowhere", set()) == {}


def test_cli_shows_data_for_backed_claims_only(backed: tuple[Path, str], capsys: pytest.CaptureFixture[str]) -> None:
    folder, cid = backed
    assert main(["review-sample", str(folder), "--reviewer-id", "222"]) == 0
    out = capsys.readouterr().out.splitlines()
    shown = {out[i]: out[i + 1] for i in range(0, len(out), 2)}
    assert "table_s1.xlsx" in shown[cid] and "A1:F90" in shown[cid] and "padj" in shown[cid]
    assert [k for k, v in shown.items() if "table_s1.xlsx" in v] == [cid]


def test_template_asks_data_supports_only_for_backed_claims(backed: tuple[Path, str]) -> None:
    folder, cid = backed
    assert main(["review-template", str(folder), "--reviewer", "Fake-Reviewer", "--reviewer-id", "222", "--model", "m"]) == 0
    verdicts = yaml.safe_load((folder / "reviews" / "fake-reviewer.yaml").read_text())["verdicts"]
    assert [v["claim_id"] for v in verdicts if "data_supports" in v] == [cid]


def test_check_review_requires_data_supports_on_backed_claims(backed: tuple[Path, str]) -> None:
    folder, cid = backed
    doc = task_doc(folder)
    refuses(folder, doc, "data_supports is required")
    assert check_review(folder, write_review(folder, data_doc(folder, cid))) == []


def test_check_review_refuses_data_supports_on_other_claims(backed: tuple[Path, str]) -> None:
    folder, cid = backed
    doc = data_doc(folder, cid)
    plant = planted_check(PAPER, REVIEWER_ID, yaml.safe_load((folder / "claims.yaml").read_text())["claims"])["claim_id"]
    other = next(v for v in doc["verdicts"] if v["claim_id"] not in (cid, plant))
    other["data_supports"] = "yes"
    refuses(folder, doc, "only for claims backed")
    doc = data_doc(folder, cid)
    next(v for v in doc["verdicts"] if v["claim_id"] == plant)["data_supports"] = "yes"
    refuses(folder, doc, plant)


@pytest.mark.parametrize("answer, ok", [("yes", True), ("no", False), ("unclear", False)])
def test_data_supports_note_rule(backed: tuple[Path, str], answer: str, ok: bool) -> None:
    folder, cid = backed
    doc = data_doc(folder, cid, answer)
    if ok:
        assert check_review(folder, write_review(folder, doc)) == []
    else:
        refuses(folder, doc, "review")
        next(v for v in doc["verdicts"] if v["claim_id"] == cid)["note"] = "column holds another contrast"
        assert check_review(folder, write_review(folder, doc)) == []


def test_agreement_counts_data_checks_and_ignores_plant(backed: tuple[Path, str]) -> None:
    folder, cid = backed
    write_review(folder, _with_note(data_doc(folder, cid, "no"), cid))
    row = contributor_claim_agreement(folder.parent.parent)["fake-author"]
    assert row["data_checked"] == 1 and row["data_unsupported"] == 1
    write_review(folder, _with_note(data_doc(folder, cid, "unclear"), cid))
    row = contributor_claim_agreement(folder.parent.parent)["fake-author"]
    assert row["data_checked"] == 0 and row["data_unsupported"] == 0


def _with_note(doc: dict, cid: str) -> dict:
    next(v for v in doc["verdicts"] if v["claim_id"] == cid)["note"] = "n"
    return doc


# CLI

from a4b.cli import main  # noqa: E402


def test_cli_review_sample_lists_the_sample_with_claim_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = make_paper(tmp_path)
    claims = yaml.safe_load((folder / "claims.yaml").read_text())
    for c in claims["claims"]:
        c["predicate"] = "associated_with"
    (folder / "claims.yaml").write_text(yaml.safe_dump(claims))
    assert main(["review-sample", PAPER, "--reviewer-id", "222", "--papers-root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if not ln.startswith(" ")]
    assert lines == task_ids(folder, 222)
    assert "associated_with" in out
    assert main(["review-sample", str(folder), "--reviewer-id", "222"]) == 0


def test_cli_review_sample_fails_on_missing_entry(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["review-sample", "PMC9000009", "--reviewer-id", "222", "--papers-root", str(tmp_path)]) == 1
    assert "review-sample failed" in capsys.readouterr().err


def test_cli_check_review_exit_codes(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = write_review(folder, good_doc(folder))
    assert main(["check-review", str(path)]) == 0
    assert "passed" in capsys.readouterr().out
    doc = good_doc(folder)
    doc["claims_sha256"] = "0" * 64
    path = write_review(folder, doc)
    assert main(["check-review", str(path)]) == 1
    assert "ERROR" in capsys.readouterr().out


def test_cli_review_template_fails_check_until_filled(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    folder = make_paper(tmp_path)
    argv = ["review-template", PAPER, "--reviewer", "Fake-Reviewer", "--reviewer-id", "222", "--model", "fake-model",
            "--papers-root", str(tmp_path)]
    assert main(argv) == 0
    path = folder / "reviews" / "fake-reviewer.yaml"
    assert capsys.readouterr().out.strip() == str(path)
    assert main(["check-review", str(path)]) == 1
    doc = yaml.safe_load(path.read_text())
    assert [v["claim_id"] for v in doc["verdicts"]] == task_ids(folder, 222)
    for v in doc["verdicts"]:
        v.update(verdict="agrees", quote="a sentence", where="Results")
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    assert main(["check-review", str(path)]) == 0
    assert main(argv) == 1
    assert "already exists" in capsys.readouterr().err


# Gemini review fixes

def agreement_error(root: Path, *fragments: str) -> None:
    with pytest.raises(ReviewError) as exc:
        contributor_claim_agreement(root)
    for f in fragments:
        assert f in str(exc.value)


def test_agreement_raises_on_duplicate_claim_id(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    doc = good_doc(f)
    doc["verdicts"].append(dict(doc["verdicts"][0]))
    path = write_review(f, doc)
    agreement_error(tmp_path, path.name, "more than once")


def test_agreement_raises_on_self_review_by_login_and_by_id(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    write_review(f, good_doc(f, reviewer="Fake-Author", reviewer_id=333))
    agreement_error(tmp_path, "fake-author.yaml", "paper's contributor")
    (f / "reviews" / "fake-author.yaml").unlink()
    write_review(f, good_doc(f, reviewer_id=CONTRIB_ID))
    agreement_error(tmp_path, "reviewer_id")


def test_agreement_raises_on_unknown_wrong_paper_and_wrong_name(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    doc = good_doc(f)
    doc["verdicts"][0]["claim_id"] = "FAKE.c99"
    path = write_review(f, doc)
    agreement_error(tmp_path, "extra")
    doc = good_doc(f)
    doc["paper_id"] = "PMC9000002"
    write_review(f, doc)
    agreement_error(tmp_path, "does not match folder")
    path.unlink()
    write_review(f, good_doc(f), name="wrongname.yaml")
    agreement_error(tmp_path, "file name")


def test_agreement_stale_review_still_skipped_even_if_otherwise_invalid(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    doc = good_doc(f, reviewer="Fake-Author", reviewer_id=333)
    doc["claims_sha256"] = "0" * 64
    write_review(f, doc)
    skipped: list[dict[str, str]] = []
    assert contributor_claim_agreement(tmp_path, stale_reviews=skipped) == {}
    assert len(skipped) == 1


def test_agreement_counts_a_review_that_carries_the_planted_verdict(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    add_fields(f, **MARKED)
    doc = task_doc(f, "conflicts")
    plant = planted_check(f.name, REVIEWER_ID, yaml.safe_load((f / "claims.yaml").read_text())["claims"])["claim_id"]
    assert plant in [v["claim_id"] for v in doc["verdicts"]]
    write_review(f, doc)
    row = contributor_claim_agreement(tmp_path)["fake-author"]
    assert row["checked"] == 10 and row["conflicts"] == 0


@pytest.mark.parametrize("field", ["model", "quote", "where", "note"])
def test_refuses_whitespace_only_strings(folder: Path, field: str) -> None:
    doc = good_doc(folder)
    if field == "model":
        doc["provenance"]["model"] = "   "
    else:
        doc["verdicts"][0].update(verdict="conflicts", quote="q", where="w", note="n")
        doc["verdicts"][0][field] = " \t"
    refuses(folder, doc, "does not match")


def test_refuses_review_outside_reviews_dir(folder: Path, capsys: pytest.CaptureFixture[str]) -> None:
    doc = good_doc(folder)
    path = folder / "not_reviews" / "fake-reviewer.yaml"
    path.parent.mkdir()
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    assert any("must be in" in p for p in check_review(folder, path))
    assert main(["check-review", str(path)]) == 1
    assert "RESULT: refused" in capsys.readouterr().out


def test_contributor_login_is_stripped(tmp_path: Path) -> None:
    f = make_paper(tmp_path, contributor=" fake-reviewer ")
    refuses(f, good_doc(f, reviewer_id=333), "paper's contributor")


def test_reviewer_id_checked_against_both_known_ids(tmp_path: Path) -> None:
    f = make_paper(tmp_path, data_id=REVIEWER_ID)
    refuses(f, good_doc(f), "reviewer_id", contributor_id=999)
    refuses(f, good_doc(f, reviewer_id=999), "reviewer_id", contributor_id=999)


def test_sample_claims_on_dot_uses_folder_name(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    expected = [c["claim_id"] for c in reviews.sample_claims(folder, 222)]
    monkeypatch.chdir(folder)
    assert [c["claim_id"] for c in reviews.sample_claims(Path("."), 222)] == expected


def test_non_dict_provenance_and_bad_contributor_raise_review_error(tmp_path: Path) -> None:
    f = make_paper(tmp_path)
    (f / "paper.yaml").write_text(yaml.safe_dump({"paper_id": PAPER, "provenance": "someone"}))
    problems = check_review(f, write_review(f, good_doc(f)))
    assert any("no provenance.contributor" in p for p in problems)
    (f / "paper.yaml").write_text(yaml.safe_dump({"paper_id": PAPER, "provenance": {"contributor": "x"}}))
    (f / "data.yaml").write_text(yaml.safe_dump({"provenance": "oops"}))
    assert check_review(f, f / "reviews" / "fake-reviewer.yaml") == []
    (f / "paper.yaml").write_text(yaml.safe_dump(["not", "a", "mapping"]))
    agreement_error(tmp_path, "not a mapping")
    (f / "paper.yaml").write_text(yaml.safe_dump({"paper_id": PAPER, "provenance": {"contributor": 5}}))
    agreement_error(tmp_path, "must be a string")
    (f / "paper.yaml").write_text(yaml.safe_dump({"paper_id": PAPER, "provenance": {"contributor": "a\x07b"}}))
    agreement_error(tmp_path, "non-printable")


def test_review_sample_shows_method_performance_fields(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = make_paper(tmp_path)
    doc = yaml.safe_load((f / "claims.yaml").read_text())
    for c in doc["claims"]:
        c.update(claim_kind="method_performance", method="toolx", task="clustering",
                 comparison_outcome="outperforms", evaluation_split="cross_validation", metrics=["ari"])
    (f / "claims.yaml").write_text(yaml.safe_dump(doc))
    assert main(["review-sample", PAPER, "--reviewer-id", "222", "--papers-root", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    for key in ("claim_kind", "method", "task", "comparison_outcome", "evaluation_split", "metrics"):
        assert f'"{key}"' in out


@pytest.mark.parametrize("bad", ["../escaped", "a/b", "-x", "x" * 40, "a b"])
def test_review_template_rejects_a_bad_reviewer(tmp_path: Path, capsys: pytest.CaptureFixture[str], bad: str) -> None:
    f = make_paper(tmp_path)
    argv = ["review-template", PAPER, f"--reviewer={bad}", "--reviewer-id", "222", "--model", "m", "--papers-root", str(tmp_path)]
    assert main(argv) == 1
    assert "not a valid GitHub login" in capsys.readouterr().err
    assert not (f / "reviews").exists() and not (f / "escaped.yaml").exists()


def test_claim_id_length_and_calendar_date(folder: Path) -> None:
    doc = good_doc(folder)
    doc["provenance"]["reviewed_at"] = "2026-99-99"
    refuses(folder, doc, "calendar date")
    doc = good_doc(folder)
    doc["provenance"]["reviewed_at"] = "2026-02-30"
    refuses(folder, doc, "calendar date")
    schema_errs = reviews._validate_json_schema(
        {**good_doc(folder), "verdicts": [{"claim_id": "c" * 150, "verdict": "cannot_check", "note": "n"}]}, reviews._schema())
    assert schema_errs == []


def test_zero_claim_paper_gives_a_clear_message(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    f = make_paper(tmp_path, n_claims=1)
    (f / "claims.yaml").write_text(yaml.safe_dump({"claims": []}))
    assert main(["review-sample", PAPER, "--reviewer-id", "222", "--papers-root", str(tmp_path)]) == 1
    assert "nothing to review" in capsys.readouterr().err


def test_quotes_are_not_fetched_when_problems_exist(folder: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("fetched")

    monkeypatch.setattr(reviews, "fetch_open_access_text", boom)
    doc = good_doc(folder)
    doc["paper_id"] = "PMC9000002"
    assert check_review(folder, write_review(folder, doc), verify_quotes=True)


def test_malformed_data_table_raises_review_error(folder: Path) -> None:
    (folder / "data.yaml").write_text(yaml.safe_dump({"provenance": {"contributor_id": CONTRIB_ID}, "tables": [{"table_id": "t1"}]}))
    with pytest.raises(ReviewError):
        data_evidence(folder, set(claim_ids(folder)))
    problems = check_review(folder, write_review(folder, good_doc(folder)))
    assert any("malformed tables" in p for p in problems)
