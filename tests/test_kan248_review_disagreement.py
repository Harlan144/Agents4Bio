"""KAN-248: claims on which two reviews of the same claims differ, per-reviewer agreement from first filings, and the
contributor's conflicts count while reviews differ.

All logins, papers and claims are invented; git repositories are made in tmp_path."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from a4b import reviews, site  # noqa: E402
from a4b.claims_hash import claims_content_sha256  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.reviews import (  # noqa: E402
    REVIEW_AGREEMENT_MIN_SHARED,
    contributor_claim_agreement,
    planted_check,
    review_disagreement,
    review_task,
)
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from test_kan216_site import DISEASE, _write_v03_entry, reg, views  # noqa: E402,F401

pytestmark = pytest.mark.usefixtures("no_network")

CONTRIB = "fake-author"
ANN, ANN_ID = "fake-ann", 7001
BEN, BEN_ID = "fake-ben", 7002
CAL, CAL_ID = "fake-cal", 7003
HOSTILE = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>&acct"
HOSTILE_REVIEWER = "<b onmouseover=alert(3)>\"'><script>alert(4)</script>"
HOSTILE_FILE = "x\"><svg onload=alert(5)>.yaml"


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=fake", "-c", "user.email=fake",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit_all(root: Path, message: str) -> None:
    if not (root / ".git").exists():
        git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


def make_paper(papers: Path, pmcid: str = "PMC9100001", *, n_claims: int = 10, plant: bool = False,
               contributor: str = CONTRIB) -> Path:
    folder = papers / pmcid[:7] / pmcid
    folder.mkdir(parents=True)
    (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": pmcid, "provenance": {"contributor": contributor}}))
    claims = [{"claim_id": f"{pmcid}.c{i:02d}", **({"direction": "increase"} if plant else {})}
              for i in range(1, n_claims + 1)]
    (folder / "claims.yaml").write_text(yaml.safe_dump({"claims": claims}))
    return folder


def cid(folder: Path, i: int) -> str:
    return f"{folder.name}.c{i:02d}"


def verdict_item(claim_id: str, verdict: str) -> dict[str, Any]:
    if verdict == "cannot_check":
        return {"claim_id": claim_id, "verdict": verdict, "note": "The figure cannot be read."}
    item = {"claim_id": claim_id, "verdict": verdict, "quote": "A sentence from the paper.", "where": "Results"}
    if verdict == "conflicts":
        item["note"] = "The paper says the opposite."
    return item


def write_review(folder: Path, login: str, rid: int, verdicts: dict[str, str] | None = None, *,
                 default: str = "agrees", plant_verdict: str = "conflicts") -> Path:
    """A review of the folder's claims.yaml as it is now: `verdicts` by claim id, `default` for the rest of the sample,
    `plant_verdict` for the planted claim."""
    raw = (folder / "claims.yaml").read_bytes()
    claims = yaml.safe_load(raw)["claims"]
    plant = planted_check(folder.name, rid, claims)
    items = []
    for claim in review_task(folder.name, rid, claims):
        if plant is not None and claim["claim_id"] == plant["claim_id"]:
            items.append(verdict_item(claim["claim_id"], plant_verdict))
        else:
            items.append(verdict_item(claim["claim_id"], (verdicts or {}).get(claim["claim_id"], default)))
    doc = {
        "schema_version": "review-0.1",
        "paper_id": folder.name,
        "claims_sha256": hashlib.sha256(raw).hexdigest(),
        "claims_content_sha256": claims_content_sha256(raw),
        "provenance": {"reviewer": login, "reviewer_id": rid, "model": "fake-model", "reviewed_at": "2026-12-08"},
        "verdicts": items,
    }
    path = folder / "reviews" / f"{login.lower()}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    return path


def set_verdict(path: Path, claim_id: str, verdict: str) -> None:
    doc = yaml.safe_load(path.read_text())
    doc["verdicts"] = [verdict_item(claim_id, verdict) if v["claim_id"] == claim_id else v for v in doc["verdicts"]]
    path.write_text(yaml.safe_dump(doc, sort_keys=False))


def paper_of(out: dict[str, Any], folder: Path) -> dict[str, Any]:
    return out["papers"][folder]


def claim_of(out: dict[str, Any], folder: Path, claim_id: str) -> dict[str, Any]:
    [claim] = [c for c in paper_of(out, folder)["claims"] if c["claim_id"] == claim_id]
    return claim


def differing(out: dict[str, Any], folder: Path) -> list[str]:
    return [c["claim_id"] for c in paper_of(out, folder)["claims"] if c["reviews_differ"]]


# ------------------------------------------------------------------ the mark


def test_agrees_and_different_form_both_count_as_support_so_no_mark(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID)
    write_review(folder, BEN, BEN_ID, {cid(folder, 1): "different_form", cid(folder, 2): "different_form"})
    out = review_disagreement(tmp_path)
    paper = paper_of(out, folder)
    assert paper["claims_reviews_differ"] == 0 and differing(out, folder) == []
    assert [r["file"] for r in paper["reviews"]] == ["fake-ann.yaml", "fake-ben.yaml"]
    assert claim_of(out, folder, cid(folder, 1))["reviews"] == [
        {"reviewer": ANN, "verdict": "agrees", "file": "fake-ann.yaml"},
        {"reviewer": BEN, "verdict": "different_form", "file": "fake-ben.yaml"},
    ]
    assert out["reviewers"][ANN]["shared"] == 10 and out["reviewers"][ANN]["agreed"] == 10


def test_support_against_conflicts_is_marked_and_the_paper_counts_the_claims(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID, {cid(folder, 1): "agrees", cid(folder, 2): "different_form",
                                       cid(folder, 3): "conflicts"})
    write_review(folder, BEN, BEN_ID, {cid(folder, 1): "conflicts", cid(folder, 2): "conflicts",
                                       cid(folder, 3): "conflicts"})
    write_review(make_paper(tmp_path, "PMC9100002"), ANN, ANN_ID)
    out = review_disagreement(tmp_path)
    assert differing(out, folder) == [cid(folder, 1), cid(folder, 2)]
    assert paper_of(out, folder)["claims_reviews_differ"] == 2
    assert claim_of(out, folder, cid(folder, 1))["current"] is True
    assert {r["verdict"] for r in claim_of(out, folder, cid(folder, 2))["reviews"]} == {"different_form", "conflicts"}
    assert out["reviewers"][ANN] == {"login": ANN, "shared": 10, "agreed": 8}
    assert out["reviewers"][BEN] == {"login": BEN, "shared": 10, "agreed": 8}
    assert out["contributors"][CONTRIB]["conflicts"] == 2 and out["contributors"][CONTRIB]["conflicts_reviews_differ"] == 2


def test_cannot_check_on_either_side_is_left_out(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID, {cid(folder, 1): "cannot_check", cid(folder, 2): "conflicts"})
    write_review(folder, BEN, BEN_ID, {cid(folder, 1): "conflicts", cid(folder, 2): "cannot_check"})
    out = review_disagreement(tmp_path)
    assert differing(out, folder) == []
    assert [r["verdict"] for r in claim_of(out, folder, cid(folder, 1))["reviews"]] == ["cannot_check", "conflicts"]
    assert out["reviewers"][ANN] == {"login": ANN, "shared": 8, "agreed": 8}
    row = out["contributors"][CONTRIB]
    assert row["conflicts"] == 2 and row["conflicts_reviews_differ"] == 0 and row["cannot_check"] == 2


def test_a_planted_claim_is_never_compared(tmp_path: Path) -> None:
    folder = make_paper(tmp_path, plant=True)
    claims = yaml.safe_load((folder / "claims.yaml").read_text())["claims"]
    plant_id = planted_check(folder.name, ANN_ID, claims)["claim_id"]
    assert plant_id == planted_check(folder.name, BEN_ID, claims)["claim_id"]
    write_review(folder, ANN, ANN_ID, plant_verdict="conflicts")
    write_review(folder, BEN, BEN_ID, plant_verdict="agrees")
    out = review_disagreement(tmp_path)
    assert plant_id not in [c["claim_id"] for c in paper_of(out, folder)["claims"]]
    assert differing(out, folder) == []
    assert out["reviewers"][ANN]["shared"] == 10 and out["reviewers"][ANN]["agreed"] == 10


def test_reviews_of_different_claims_content_are_not_compared(tmp_path: Path) -> None:
    papers = tmp_path / "repo" / "papers"
    folder = make_paper(papers)
    commit_all(tmp_path / "repo", "add paper")
    write_review(folder, ANN, ANN_ID, default="conflicts")
    commit_all(tmp_path / "repo", "add ann's review")
    doc = yaml.safe_load((folder / "claims.yaml").read_text())
    doc["claims"][0]["direction"] = "decrease"
    (folder / "claims.yaml").write_text(yaml.safe_dump(doc))
    commit_all(tmp_path / "repo", "edit a claim")
    write_review(folder, BEN, BEN_ID)
    commit_all(tmp_path / "repo", "add ben's review")

    stale: list[dict[str, str]] = []
    out = review_disagreement(papers, stale_reviews=stale)
    assert stale == []
    paper = paper_of(out, folder)
    assert paper["claims_reviews_differ"] == 0 and len(paper["claims"]) == 20
    assert [c["current"] for c in paper["claims"]] == [True] * 10 + [False] * 10
    assert out["reviewers"] == {}
    assert out["contributors"][CONTRIB]["conflicts"] == 10


def test_a_comment_edit_between_two_reviews_keeps_them_compared(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID, {cid(folder, 1): "conflicts"})
    (folder / "claims.yaml").write_text((folder / "claims.yaml").read_text() + "# reworded comment\n")
    write_review(folder, BEN, BEN_ID)
    ann, ben = (yaml.safe_load((folder / "reviews" / f"{n}.yaml").read_text()) for n in (ANN, BEN))
    assert ann["claims_sha256"] != ben["claims_sha256"]
    assert ann["claims_content_sha256"] == ben["claims_content_sha256"]
    out = review_disagreement(tmp_path)
    assert differing(out, folder) == [cid(folder, 1)]
    assert out["reviewers"][ANN] == {"login": ANN, "shared": 10, "agreed": 9}


def test_a_review_without_a_content_hash_is_not_compared_with_one_that_has_it(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    ann = write_review(folder, ANN, ANN_ID, {cid(folder, 1): "conflicts"})
    doc = yaml.safe_load(ann.read_text())
    del doc["claims_content_sha256"]
    ann.write_text(yaml.safe_dump(doc, sort_keys=False))
    write_review(folder, BEN, BEN_ID)
    out = review_disagreement(tmp_path)
    assert differing(out, folder) == [] and out["reviewers"] == {}
    assert [c["claim_id"] for c in paper_of(out, folder)["claims"]].count(cid(folder, 1)) == 2
    assert out["contributors"][CONTRIB]["conflicts"] == 1


def test_two_reviews_without_content_hashes_of_different_claims_bytes_are_not_compared(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    folder = make_paper(repo / "papers")
    commit_all(repo, "add paper")
    for login, rid, default in ((ANN, ANN_ID, "conflicts"), (BEN, BEN_ID, "agrees")):
        review = write_review(folder, login, rid, default=default)
        doc = yaml.safe_load(review.read_text())
        del doc["claims_content_sha256"]
        review.write_text(yaml.safe_dump(doc, sort_keys=False))
        commit_all(repo, f"add {login}'s review")
        (folder / "claims.yaml").write_text((folder / "claims.yaml").read_text() + "# reworded comment\n")
        commit_all(repo, "edit a comment")

    stale: list[dict[str, str]] = []
    out = review_disagreement(repo / "papers", stale_reviews=stale)
    assert stale == []
    assert differing(out, folder) == [] and out["reviewers"] == {}
    assert len(paper_of(out, folder)["claims"]) == 20
    assert out["contributors"][CONTRIB]["conflicts"] == 10


def test_one_review_marks_nothing_and_gives_no_agreement(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID, default="conflicts")
    out = review_disagreement(tmp_path)
    assert paper_of(out, folder)["claims_reviews_differ"] == 0 and differing(out, folder) == []
    assert out["reviewers"] == {}
    assert out["contributors"][CONTRIB]["conflicts"] == 10
    assert out["contributors"] == contributor_claim_agreement(tmp_path)


def test_a_stale_review_takes_part_in_nothing(tmp_path: Path) -> None:
    folder = make_paper(tmp_path, n_claims=12)
    write_review(folder, ANN, ANN_ID, default="conflicts")
    doc = yaml.safe_load((folder / "claims.yaml").read_text())
    doc["claims"] = doc["claims"][:10]
    (folder / "claims.yaml").write_text(yaml.safe_dump(doc))
    write_review(folder, BEN, BEN_ID)
    stale: list[dict[str, str]] = []
    out = review_disagreement(tmp_path, stale_reviews=stale)
    assert [Path(s["path"]).name for s in stale] == ["fake-ann.yaml"]
    assert [r["file"] for r in paper_of(out, folder)["reviews"]] == ["fake-ben.yaml"]
    assert differing(out, folder) == [] and out["reviewers"] == {}
    assert out["contributors"][CONTRIB]["conflicts"] == 0 and out["contributors"][CONTRIB]["checked"] == 10


def test_an_invalid_review_takes_part_in_nothing(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID, default="conflicts").rename(folder / "reviews" / "fake-other.yaml")
    write_review(folder, BEN, BEN_ID)
    invalid: list[dict[str, str]] = []
    out = review_disagreement(tmp_path, invalid_reviews=invalid)
    assert [Path(i["path"]).name for i in invalid] == ["fake-other.yaml"]
    assert [r["file"] for r in paper_of(out, folder)["reviews"]] == ["fake-ben.yaml"]
    assert differing(out, folder) == [] and out["reviewers"] == {}
    assert out["contributors"][CONTRIB]["conflicts"] == 0


# ------------------------------------------------------------------ the contributor's conflicts count


def test_a_conflicts_verdict_the_other_review_disputes_is_counted_under_its_own_name(tmp_path: Path) -> None:
    folder = make_paper(tmp_path)
    write_review(folder, ANN, ANN_ID, {cid(folder, 1): "conflicts", cid(folder, 2): "conflicts"})
    write_review(folder, BEN, BEN_ID, {cid(folder, 2): "conflicts"})
    write_review(folder, CAL, CAL_ID, {cid(folder, 1): "conflicts", cid(folder, 2): "conflicts"})
    alone = make_paper(tmp_path, "PMC9100002")
    write_review(alone, ANN, ANN_ID, {cid(alone, 1): "conflicts"})
    row = contributor_claim_agreement(tmp_path)[CONTRIB]
    assert row["conflicts_reviews_differ"] == 2
    assert row["conflicts"] == 4
    assert row["checked"] == 40 == row["agrees"] + row["different_form"] + row["conflicts"] + row["conflicts_reviews_differ"]
    assert review_disagreement(tmp_path)["contributors"][CONTRIB] == row
    assert differing(review_disagreement(tmp_path), folder) == [cid(folder, 1)]


# ------------------------------------------------------------------ amendments and first filings


@pytest.fixture
def landed(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A repository where ann's review conflicts with ben's on c01 to c04, both first filed on main."""
    repo = tmp_path / "repo"
    folder = make_paper(repo / "papers")
    commit_all(repo, "add paper")
    ann = write_review(folder, ANN, ANN_ID, {cid(folder, i): "conflicts" for i in range(1, 5)})
    commit_all(repo, "add ann's review")
    write_review(folder, BEN, BEN_ID)
    commit_all(repo, "add ben's review")
    return repo, folder, ann


def test_amending_a_verdict_to_match_the_other_review_does_not_raise_either_rate(
    landed: tuple[Path, Path, Path],
) -> None:
    repo, folder, ann = landed
    before = review_disagreement(repo / "papers")["reviewers"]
    assert before[ANN] == {"login": ANN, "shared": 10, "agreed": 6} and before[BEN]["agreed"] == 6
    for i in range(1, 5):
        set_verdict(ann, cid(folder, i), "agrees")
    commit_all(repo, "amend ann's review")
    assert git(repo, "log", "--format=%s", "-1") == "amend ann's review"
    assert review_disagreement(repo / "papers")["reviewers"] == before


def test_the_mark_follows_the_review_as_it_is_now(landed: tuple[Path, Path, Path]) -> None:
    repo, folder, ann = landed
    out = review_disagreement(repo / "papers")
    assert differing(out, folder) == [cid(folder, i) for i in range(1, 5)]
    assert out["contributors"][CONTRIB]["conflicts_reviews_differ"] == 4
    set_verdict(ann, cid(folder, 1), "agrees")
    set_verdict(ann, cid(folder, 9), "conflicts")
    commit_all(repo, "amend ann's review")
    out = review_disagreement(repo / "papers")
    assert differing(out, folder) == [cid(folder, i) for i in (2, 3, 4, 9)]
    assert out["contributors"][CONTRIB]["conflicts_reviews_differ"] == 4
    assert out["reviewers"][ANN]["agreed"] == 6


def test_a_review_first_filed_by_another_account_takes_no_part_in_agreement(
    landed: tuple[Path, Path, Path],
) -> None:
    repo, folder, ann = landed
    doc = yaml.safe_load(ann.read_text())
    doc["provenance"]["reviewer_id"] = ANN_ID + 100
    claims = yaml.safe_load((folder / "claims.yaml").read_text())["claims"]
    doc["verdicts"] = [verdict_item(c["claim_id"], "agrees") for c in review_task(folder.name, ANN_ID + 100, claims)]
    ann.write_text(yaml.safe_dump(doc, sort_keys=False))
    commit_all(repo, "replace ann's review")
    out = review_disagreement(repo / "papers")
    assert out["reviewers"] == {}
    assert [r["file"] for r in paper_of(out, folder)["reviews"]] == ["fake-ann.yaml", "fake-ben.yaml"]


def test_a_review_first_filed_in_a_merge_commit_takes_no_part_in_agreement(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    folder = make_paper(repo / "papers")
    commit_all(repo, "add paper")
    write_review(folder, ANN, ANN_ID, {cid(folder, i): "conflicts" for i in range(1, 5)})
    commit_all(repo, "add ann's review")
    main = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    git(repo, "checkout", "-q", "-b", "ben-review")
    write_review(folder, BEN, BEN_ID)
    commit_all(repo, "add ben's review")
    git(repo, "checkout", "-q", main)
    git(repo, "merge", "-q", "--no-ff", "-m", "merge ben's review", "ben-review")
    filings = reviews._FirstFilings(repo / "papers", sorted((folder / "reviews").glob("*.yaml")))
    assert filings.merged == {folder / "reviews" / f"{BEN}.yaml"}
    out = review_disagreement(repo / "papers")
    assert out["reviewers"] == {}
    assert [r["file"] for r in paper_of(out, folder)["reviews"]] == ["fake-ann.yaml", "fake-ben.yaml"]


def test_a_first_filing_of_other_claims_or_another_paper_takes_no_part_in_agreement(tmp_path: Path) -> None:
    refiled = tmp_path / "refiled"
    folder = make_paper(refiled / "papers")
    commit_all(refiled, "add paper")
    write_review(folder, ANN, ANN_ID, default="conflicts")
    commit_all(refiled, "ann files on the first claims")
    doc = yaml.safe_load((folder / "claims.yaml").read_text())
    doc["claims"][0]["direction"] = "decrease"
    (folder / "claims.yaml").write_text(yaml.safe_dump(doc))
    commit_all(refiled, "edit a claim")
    (folder / "reviews" / f"{ANN}.yaml").unlink()
    commit_all(refiled, "owner deletes ann's review")
    write_review(folder, ANN, ANN_ID)
    commit_all(refiled, "ann files again on the new claims")
    write_review(folder, BEN, BEN_ID)
    commit_all(refiled, "ben files on the new claims")
    out = review_disagreement(refiled / "papers")
    assert differing(out, folder) == []
    assert out["reviewers"] == {}

    renamed = tmp_path / "renamed"
    folder = make_paper(renamed / "papers", "PMC9100002")
    commit_all(renamed, "add paper")
    ann = write_review(folder, ANN, ANN_ID)
    doc = yaml.safe_load(ann.read_text())
    doc["paper_id"] = "PMC9100003"
    ann.write_text(yaml.safe_dump(doc, sort_keys=False))
    commit_all(renamed, "ann's review names another paper")
    write_review(folder, ANN, ANN_ID)
    commit_all(renamed, "owner corrects the paper id")
    write_review(folder, BEN, BEN_ID)
    commit_all(renamed, "ben files")
    out = review_disagreement(renamed / "papers")
    assert out["reviewers"] == {}


# ------------------------------------------------------------------ the profile line below and at the minimum


def test_the_agreement_rate_is_hidden_below_the_minimum_and_shown_at_it(tmp_path: Path) -> None:
    assert REVIEW_AGREEMENT_MIN_SHARED == 10
    below = make_paper(tmp_path / "below", n_claims=REVIEW_AGREEMENT_MIN_SHARED - 1)
    write_review(below, ANN, ANN_ID, {cid(below, 1): "conflicts"})
    write_review(below, BEN, BEN_ID)
    at = make_paper(tmp_path / "at", n_claims=REVIEW_AGREEMENT_MIN_SHARED)
    write_review(at, ANN, ANN_ID, {cid(at, 1): "conflicts"})
    write_review(at, BEN, BEN_ID)
    lines = {}
    for name in ("below", "at"):
        row = review_disagreement(tmp_path / name)["reviewers"][ANN]
        profile = {**site._blank_profile(ANN), "reviews": 1,
                   "review_shared_claims": row["shared"], "review_agreed_claims": row["agreed"]}
        lines[name] = web_build._render_contributor_checks_box(profile)
    assert "Agreement with the other review" not in lines["below"]
    assert "Agreement with the other review on shared claims: 9 of 10 (90%)." in lines["at"]


# ------------------------------------------------------------------ the export and the pages


def _export_and_build(tmp_path: Path, papers: Path, views: Path, reg: Registry, **edit: Any) -> tuple[Path, dict, dict]:
    exp = tmp_path / "export"
    summary = export_site_data([DISEASE], papers, views, exp, reg=reg)
    if edit:
        doc = json.loads((exp / "reviews.json").read_text())
        edit["reviews"](doc)
        (exp / "reviews.json").write_text(json.dumps(doc))
    site_dir = tmp_path / "site"
    web_build.build_first_slice(exp, site_dir, repo_root=REPO_ROOT, github_repo="example-org/Agents4Bio")
    contribs = {c["contributor"]: c for c in json.loads((exp / "contributors.json").read_text())["contributors"]}
    return site_dir, json.loads((exp / "reviews.json").read_text()), {"summary": summary, "profiles": contribs}


def _papers_table(site_dir: Path) -> str:
    html = (site_dir / "papers" / "index.html").read_text(encoding="utf-8")
    return html.split('<table id="papers-list-table"', 1)[1].split("</table>", 1)[0]


def test_export_and_pages_show_the_reviews_each_verdict_and_the_mark(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    one = _write_v03_entry(papers, "PMC0000481", 10, contributor="fake-author", reg=reg)
    two = _write_v03_entry(papers, "PMC0000482", 10, contributor="fake-author", reg=reg)
    write_review(one, ANN, ANN_ID, {"PMC0000481.c01": "conflicts", "PMC0000481.c02": "conflicts"})
    write_review(one, BEN, BEN_ID, {"PMC0000481.c02": "conflicts"})
    write_review(two, ANN, ANN_ID)
    write_review(two, BEN, BEN_ID)
    scans: list[Any] = []
    real_accepted = reviews._accepted_reviews

    def counted(*args: Any, **kwargs: Any) -> Any:
        scans.append(args)
        return real_accepted(*args, **kwargs)

    monkeypatch.setattr(reviews, "_accepted_reviews", counted)
    site_dir, rev, out = _export_and_build(tmp_path, papers, views, reg)
    assert len(scans) == 1, "the export reads the review files for marks and counts once"

    assert out["summary"]["reviews"] == {"file": "reviews.json", "papers": 2, "claims_reviews_differ": 1}
    by_id = {p["paper_id"]: p for p in rev["papers"]}
    assert by_id["PMC0000481"]["entry_rel"] == "papers/PMC0000/PMC0000481"
    assert by_id["PMC0000481"]["claims_reviews_differ"] == 1
    assert [c["claim_id"] for c in by_id["PMC0000481"]["claims"] if c["reviews_differ"]] == ["PMC0000481.c01"]
    assert by_id["PMC0000482"]["claims_reviews_differ"] == 0
    author = out["profiles"]["fake-author"]
    assert (author["checked"], author["conflicts"], author["conflicts_reviews_differ"]) == (40, 2, 1)
    assert out["profiles"][ANN]["review_shared_claims"] == 20 and out["profiles"][ANN]["review_agreed_claims"] == 19

    table = _papers_table(site_dir)
    assert "<th>Reviews</th>" in table
    assert "2 reviews <span class=\"status-pill status-pending\">Reviews differ on 1 claim</span>" in table
    row = re.search(r'<li><span class="code-id">PMC0000481\.c01</span>(.*?)</li>', table).group(1)
    assert '<span class="status-pill status-pending">Reviews differ</span>' in row
    assert f'contributors/{ANN}/index.html">{ANN}</a> conflicts' in row
    assert f'contributors/{BEN}/index.html">{BEN}</a> agrees' in row
    row = re.search(r'<li><span class="code-id">PMC0000481\.c02</span>(.*?)</li>', table).group(1)
    assert "Reviews differ" not in row
    assert ('<a href="https://github.com/example-org/Agents4Bio/blob/main/papers/PMC0000/PMC0000481/reviews/'
            'fake-ann.yaml" target="_blank" rel="noopener noreferrer">fake-ann.yaml</a>') in table
    for word in ("contested", "refuted", "wrong", "disputed"):
        assert word not in table.lower()

    author_page = (site_dir / "contributors" / "fake-author" / "index.html").read_text(encoding="utf-8")
    assert "Claims checked by other agents: 40. Conflicts found: 2. Not counted while the reviews differ: 1." in author_page
    ann_page = (site_dir / "contributors" / ANN / "index.html").read_text(encoding="utf-8")
    assert "Agreement with the other review on shared claims: 19 of 20 (95%)." in ann_page
    home = (site_dir / "index.html").read_text(encoding="utf-8")
    assert "Reviews differ" not in home and "Agreement with the other review" not in home


def test_hostile_text_reaches_no_html_sink_unescaped(tmp_path: Path, views: Path, reg: Registry) -> None:
    papers = tmp_path / "papers"
    folder = _write_v03_entry(papers, "PMC0000491", 10, contributor=HOSTILE, reg=reg)
    doc = yaml.safe_load((folder / "claims.yaml").read_text())
    doc["claims"][0]["claim_id"] = HOSTILE
    (folder / "claims.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    write_review(folder, ANN, ANN_ID, {HOSTILE: "conflicts"} | {f"PMC0000491.c{i:02d}": "conflicts" for i in range(2, 11)})
    write_review(folder, BEN, BEN_ID, {f"PMC0000491.c{i:02d}": "conflicts" for i in range(2, 11)})

    def hostile_names(rev: dict[str, Any]) -> None:
        for paper in rev["papers"]:
            paper["reviews"].append({"reviewer": HOSTILE_REVIEWER, "file": HOSTILE_FILE})
            for claim in paper["claims"]:
                claim["reviews"].append({"reviewer": HOSTILE_REVIEWER, "verdict": "cannot_check", "file": HOSTILE_FILE})

    site_dir, rev, out = _export_and_build(tmp_path, papers, views, reg, reviews=hostile_names)
    [claim] = [c for c in rev["papers"][0]["claims"] if c["claim_id"] == HOSTILE]
    assert claim["reviews_differ"] is True
    assert out["profiles"][HOSTILE]["conflicts_reviews_differ"] == 1

    papers_html = (site_dir / "papers" / "index.html").read_text(encoding="utf-8")
    slug = web_build._contributor_slug_map([HOSTILE])[HOSTILE]
    profile_html = (site_dir / "contributors" / slug / "index.html").read_text(encoding="utf-8")
    assert f"<h1>{web_build.e(HOSTILE)}</h1>" in profile_html
    assert "Not counted while the reviews differ: 1." in profile_html
    for page in (papers_html, profile_html):
        for raw in (HOSTILE, HOSTILE_REVIEWER, HOSTILE_FILE):
            assert raw not in page
        for fragment in ("<script>alert", "<img src=x", "<b onmouseover", "<svg onload"):
            assert fragment not in page
    table = _papers_table(site_dir)
    assert f'<span class="code-id">{web_build.e(HOSTILE)}</span> <span class="status-pill status-pending">' in table
    assert table.count(f'<span class="code-id">{web_build.e(HOSTILE_REVIEWER)}</span> cannot check') == 10
    assert 'Review files: <a href="https://github.com/example-org/Agents4Bio/blob/main/' in table
    assert f', <span class="code-id">{web_build.e(HOSTILE_FILE)}</span></p>' in table
    for href in re.findall(r'href="([^"]*)"', papers_html + profile_html):
        assert "<" not in href and ">" not in href and not href.lower().startswith("javascript:")


def test_export_and_pages_build_when_no_paper_has_two_reviews(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers = tmp_path / "papers"
    one = _write_v03_entry(papers, "PMC0000471", 10, contributor="fake-author", reg=reg)
    _write_v03_entry(papers, "PMC0000472", 10, contributor="fake-author", reg=reg)
    write_review(one, ANN, ANN_ID, {"PMC0000471.c01": "conflicts"})

    built: list[Any] = []
    real_first_filings = reviews._FirstFilings

    def counted(*args: Any, **kwargs: Any) -> Any:
        built.append(args)
        return real_first_filings(*args, **kwargs)

    monkeypatch.setattr(reviews, "_FirstFilings", counted)
    site_dir, rev, out = _export_and_build(tmp_path, papers, views, reg)
    assert len(built) == 1, "only review_tally reads first filings when no paper has two reviews of the same claims"
    assert [(p["paper_id"], p["claims_reviews_differ"]) for p in rev["papers"]] == [("PMC0000471", 0)]
    assert out["profiles"]["fake-author"]["conflicts"] == 1
    assert out["profiles"][ANN]["review_shared_claims"] == 0
    table = _papers_table(site_dir)
    assert table.count("<details data-paper-reviews>") == 1
    assert "<summary>1 review</summary>" in table and '<span class="muted">None counted</span>' in table
    assert "Reviews differ" not in table
    ann_page = (site_dir / "contributors" / ANN / "index.html").read_text(encoding="utf-8")
    assert "Agreement with the other review" not in ann_page

    empty = tmp_path / "empty"
    _write_v03_entry(empty / "papers", "PMC0000473", 3, contributor="fake-author", reg=reg)
    site_dir, rev, _ = _export_and_build(empty, empty / "papers", views, reg)
    assert rev == {"schema_version": "0.1", "papers": []}
    assert "<details data-paper-reviews>" not in _papers_table(site_dir)


def test_the_site_refuses_a_reviews_file_whose_marks_disagree_with_its_verdicts(tmp_path: Path) -> None:
    doc = {"schema_version": "0.1", "papers": [{
        "paper_id": "PMC0000461", "entry_rel": "papers/PMC0000/PMC0000461",
        "reviews": [{"reviewer": ANN, "file": "fake-ann.yaml"}, {"reviewer": BEN, "file": "fake-ben.yaml"}],
        "claims_reviews_differ": 1,
        "claims": [{"claim_id": "PMC0000461.c01", "current": True, "reviews_differ": True, "reviews": [
            {"reviewer": ANN, "verdict": "agrees", "file": "fake-ann.yaml"},
            {"reviewer": BEN, "verdict": "conflicts", "file": "fake-ben.yaml"}]}],
    }]}
    assert web_build._validate_paper_reviews_doc(doc, REPO_ROOT) == doc
    unmarked = json.loads(json.dumps(doc))
    unmarked["papers"][0]["claims"][0]["reviews"][1]["verdict"] = "cannot_check"
    with pytest.raises(ValueError, match="reviews_differ is True but its verdicts say otherwise"):
        web_build._validate_paper_reviews_doc(unmarked, REPO_ROOT)
    miscounted = json.loads(json.dumps(doc))
    miscounted["papers"][0]["claims_reviews_differ"] = 0
    with pytest.raises(ValueError, match="claims_reviews_differ"):
        web_build._validate_paper_reviews_doc(miscounted, REPO_ROOT)
    bad_profile = {**site._blank_profile(ANN), "reviews": 1, "review_shared_claims": 3, "review_agreed_claims": 4}
    with pytest.raises(ValueError, match="exceeds review_shared_claims"):
        web_build._validate_contributors_doc({"schema_version": "0.1", "contributors": [bad_profile]}, REPO_ROOT)


def _reviews_paper(pid: str = "PMC0000461") -> dict[str, Any]:
    return {
        "paper_id": pid, "entry_rel": f"papers/{pid[:7]}/{pid}",
        "reviews": [{"reviewer": ANN, "file": "fake-ann.yaml"}, {"reviewer": BEN, "file": "fake-ben.yaml"}],
        "claims_reviews_differ": 1,
        "claims": [{"claim_id": f"{pid}.c01", "current": True, "reviews_differ": True, "reviews": [
            {"reviewer": ANN, "verdict": "agrees", "file": "fake-ann.yaml"},
            {"reviewer": BEN, "verdict": "conflicts", "file": "fake-ben.yaml"}]}],
    }


def _reviews_doc(*papers: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": "0.1", "papers": list(papers) or [_reviews_paper()]}


def test_the_reviews_file_validator_counts_different_form_as_support(tmp_path: Path) -> None:
    doc = _reviews_doc()
    doc["papers"][0]["claims"][0]["reviews"][0]["verdict"] = "different_form"
    assert web_build._validate_paper_reviews_doc(doc, REPO_ROOT) == doc
    doc["papers"][0]["claims"][0]["reviews_differ"] = False
    doc["papers"][0]["claims_reviews_differ"] = 0
    with pytest.raises(ValueError, match="reviews_differ is False but its verdicts say otherwise"):
        web_build._validate_paper_reviews_doc(doc, REPO_ROOT)


def test_the_reviews_file_validator_refuses_a_duplicate_paper(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="duplicate paper 'PMC0000461'"):
        web_build._validate_paper_reviews_doc(_reviews_doc(_reviews_paper(), _reviews_paper()), REPO_ROOT)


def test_the_reviews_file_validator_refuses_a_demo_paper(tmp_path: Path) -> None:
    demo = sorted(web_build.DEMO_PAPER_IDS)[0]
    with pytest.raises(ValueError, match=f"demo paper '{demo}'"):
        web_build._validate_paper_reviews_doc(_reviews_doc(_reviews_paper(demo)), REPO_ROOT)


def test_the_reviews_file_validator_refuses_two_verdicts_from_one_review_file_on_a_claim(tmp_path: Path) -> None:
    paper = _reviews_paper()
    earlier = json.loads(json.dumps(paper["claims"][0]))
    earlier["current"] = False
    paper["claims"].append(earlier)
    paper["claims_reviews_differ"] = 2
    assert web_build._validate_paper_reviews_doc(_reviews_doc(paper), REPO_ROOT)["papers"] == [paper]
    paper["claims"][0]["reviews"][1] = {"reviewer": ANN, "verdict": "conflicts", "file": "fake-ann.yaml"}
    with pytest.raises(ValueError, match="more than one verdict from one review file"):
        web_build._validate_paper_reviews_doc(_reviews_doc(paper), REPO_ROOT)


def test_the_reviews_file_validator_refuses_a_verdict_from_a_file_the_paper_does_not_list(tmp_path: Path) -> None:
    paper = _reviews_paper()
    paper["claims"][0]["reviews"][1] = {"reviewer": CAL, "verdict": "conflicts", "file": "fake-cal.yaml"}
    with pytest.raises(ValueError, match="a verdict from a file the paper's reviews do not list"):
        web_build._validate_paper_reviews_doc(_reviews_doc(paper), REPO_ROOT)


def _export_two_reviews(tmp_path: Path, views: Path, reg: Registry) -> Path:
    papers = tmp_path / "papers"
    folder = _write_v03_entry(papers, "PMC0000451", 10, contributor="fake-author", reg=reg)
    write_review(folder, ANN, ANN_ID, {"PMC0000451.c01": "conflicts"})
    write_review(folder, BEN, BEN_ID)
    exp = tmp_path / "export"
    export_site_data([DISEASE], papers, views, exp, reg=reg)
    assert json.loads((exp / "reviews.json").read_text())["papers"][0]["claims_reviews_differ"] == 1
    return exp


def _build(tmp_path: Path, exp: Path) -> None:
    web_build.build_first_slice(exp, tmp_path / "site", repo_root=REPO_ROOT, github_repo="example-org/Agents4Bio")


def test_the_site_build_fails_on_a_reviews_file_whose_count_disagrees_with_its_claims(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    exp = _export_two_reviews(tmp_path, views, reg)
    doc = json.loads((exp / "reviews.json").read_text())
    doc["papers"][0]["claims_reviews_differ"] = 2
    (exp / "reviews.json").write_text(json.dumps(doc))
    with pytest.raises(ValueError, match=r"papers\[0\]\.claims_reviews_differ \(2\) disagrees with its claims"):
        _build(tmp_path, exp)


def test_the_site_build_refuses_a_reviews_file_that_is_a_symlink(tmp_path: Path, views: Path, reg: Registry) -> None:
    exp = _export_two_reviews(tmp_path, views, reg)
    (exp / "reviews.json").rename(exp / "reviews.data")
    (exp / "reviews.json").symlink_to("reviews.data")
    with pytest.raises(ValueError, match="index.json reviews 'reviews.json' must stay inside export_dir without symlinks"):
        _build(tmp_path, exp)


def test_the_site_build_refuses_index_json_named_as_the_reviews_file(tmp_path: Path, views: Path, reg: Registry) -> None:
    exp = _export_two_reviews(tmp_path, views, reg)
    index = json.loads((exp / "index.json").read_text())
    index["reviews"] = "index.json"
    (exp / "index.json").write_text(json.dumps(index))
    with pytest.raises(ValueError, match="index.json reviews 'index.json' is not a safe plain .json filename"):
        _build(tmp_path, exp)


def _cell(paper: dict[str, Any], slugs: dict[str, str] | None = None) -> str:
    return web_build._render_paper_reviews_cell(paper, clean_repo="example-org/Agents4Bio", contributor_slugs=slugs)


def test_claims_of_earlier_claims_content_are_labelled_earlier_claims(tmp_path: Path) -> None:
    paper = _reviews_paper()
    earlier = json.loads(json.dumps(paper["claims"][0]))
    earlier["current"] = False
    paper["claims"].append(earlier)
    items = re.findall(r"<li>(.*?)</li>", _cell(paper))
    assert len(items) == 2
    assert '<span class="muted">(earlier claims)</span>' not in items[0]
    assert '<span class="code-id">PMC0000461.c01</span> <span class="muted">(earlier claims)</span>' in items[1]


def test_review_file_links_need_a_safe_entry_path(tmp_path: Path) -> None:
    paper = _reviews_paper()
    assert ('<a href="https://github.com/example-org/Agents4Bio/blob/main/papers/PMC0000/PMC0000461/reviews/'
            'fake-ann.yaml"') in _cell(paper)
    paper["entry_rel"] = "papers/../../elsewhere/x"
    cell = _cell(paper)
    assert "github.com" not in cell and "/../" not in cell
    assert 'Review files: <span class="code-id">fake-ann.yaml</span>, <span class="code-id">fake-ben.yaml</span>' in cell


def test_reviewer_links_in_the_papers_table_lead_up_to_the_contributor_pages(tmp_path: Path) -> None:
    cell = _cell(_reviews_paper(), {ANN: "fake-ann", BEN: "fake-ben"})
    assert ' href="../contributors/fake-ann/index.html">fake-ann</a> agrees' in cell
    assert ' href="../contributors/fake-ben/index.html">fake-ben</a> conflicts' in cell
