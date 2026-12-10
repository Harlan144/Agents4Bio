"""KAN-246: a reviewer's correction of their own landed review merges through the gate; nothing else gets easier.

All network access is stubbed. Fixture data are synthetic."""

from __future__ import annotations

import csv
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import reviews  # noqa: E402
from a4b import site as site_mod  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, _git, _make_bare_pr_remote, FakeGitHubAPI  # noqa: E402
from test_kan216_content_only_tally import _comment_edit, _real_stage  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    DAVE,
    QUOTE,
    _approval,
    _check,
    _classify,
    _edit_claims_on_main,
    _file,
    _main_repo,
    _merge,
    _merge_review_to_main,
    _open_review_pr,
    _refused,
    _review_bytes,
    _stage,
    _summary,
    switches_on_and_no_network,
)

Mutation = Callable[[dict[str, Any]], None]


def _dump(doc: dict[str, Any]) -> bytes:
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


def _review_path(repo: Path, user: dict[str, Any] = BOB, folder: str = FOLDER) -> Path:
    return repo / folder / "reviews" / f"{user['login'].lower()}.yaml"


def _landed(tmp_path: Path, user: dict[str, Any] = BOB, *, data: bool = False) -> tuple[Path, dict[str, Any]]:
    repo, pulls = _main_repo(tmp_path, data=data)
    _merge_review_to_main(repo, pulls, user)
    return repo, pulls


def _flip(doc: dict[str, Any]) -> None:
    doc["verdicts"][0].update(verdict="conflicts", note="The figure shows the opposite.")


def _reword(doc: dict[str, Any]) -> None:
    doc["verdicts"][1].update(quote="More text follows here.", note="Reworded after reading the figures.")
    doc["provenance"]["model"] = "other-model"


def _third(doc: dict[str, Any]) -> None:
    doc["verdicts"][2].update(verdict="conflicts", note="A third look at the table.")


def _land_amendment(repo: Path, mutate: Mutation = _flip, user: dict[str, Any] = BOB, folder: str = FOLDER) -> str:
    path = _review_path(repo, user, folder)
    doc = yaml.safe_load(path.read_bytes())
    mutate(doc)
    path.write_bytes(_dump(doc))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Amend review")
    return _git(repo, "rev-parse", "HEAD")


def _amend_pr(
    tmp_path: Path, repo: Path, pulls: dict[str, Any], mutate: Mutation, *, author: dict[str, Any] = BOB,
    file_user: dict[str, Any] = BOB, number: int = 40,
) -> tuple[FakeGitHubAPI, str, str]:
    doc = yaml.safe_load(_review_path(repo, file_user).read_bytes())
    mutate(doc)
    return _open_review_pr(tmp_path, repo, pulls, file_user, number=number, raw=_dump(doc), status="modified", author=author)


def _verdict(api: FakeGitHubAPI, repo: Path, remote: str, head: str) -> str:
    return _summary(_check(api, repo, remote, head))["verdict"]


# ------------------------------------------------------------------ the rule merges the reviewer's own correction


@pytest.mark.parametrize("mutate", [_flip, _reword], ids=["verdict flip", "quote note and model"])
def test_the_reviewers_own_amendment_merges_end_to_end(tmp_path: Path, mutate: Mutation) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, mutate)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge" and _summary(out)["mode"] == "review_amend", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"
    assert api.merged_calls[0]["title"] == f"Amend claim review for {PMCID} by {BOB['login']} (#40)"


def test_a_renamed_account_can_still_amend_its_review(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    renamed = {"login": "bob-renamed", "id": BOB["id"]}
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip, author=renamed)
    assert _verdict(api, repo, remote, head) == "merge"
    assert _merge(api, repo, remote, head)["merged"] == "true"


def test_the_classification_is_review_amend_for_one_modified_review(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    cls = _classify(repo, [_file("reviews/bob-reviewer.yaml", "modified")])
    assert cls.kind == "review_amend" and cls.files_by_name.keys() == {"reviews/bob-reviewer.yaml"}
    missing = _classify(repo, [_file("reviews/dave-reviewer.yaml", "modified")])
    assert missing.kind == "fail"


# ------------------------------------------------------------------ rule 7: other accounts, other files, deletions


def test_another_account_cannot_amend_even_with_the_switch_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip, author=CAROL)
    _refused(_check(api, repo, remote, head), "fail", "only the reviewer may amend a review")
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", False)
    _refused(_check(api, repo, remote, head), "fail", "only the reviewer may amend a review")
    with pytest.raises(gate.GateError, match="only the reviewer may amend a review"):
        _merge(api, repo, remote, head)


def test_the_paper_contributor_and_the_owner_account_cannot_amend_someone_elses_review(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    for author in (ALICE, {"login": "the-owner", "id": 1}):
        api, remote, head = _amend_pr(tmp_path / author["login"], repo, pulls, _flip, author=author)
        _refused(_check(api, repo, remote, head), "fail", "only the reviewer may amend a review")


def test_a_review_file_plus_any_other_file_fails(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    review = _file("reviews/bob-reviewer.yaml", "modified")
    for extra in (
        {"filename": "README.md", "status": "modified"},
        _file("claims.yaml", "modified"),
        _file("paper.yaml", "modified"),
        _file("data.yaml"),
        _file("reviews/carol-reviewer.yaml"),
        _file("reviews/carol-reviewer.yaml", "modified"),
        _file("reviews/carol-reviewer.yaml", "removed"),
        _file("reviews/dave-reviewer.yaml", "renamed", previous_filename=f"{FOLDER}/reviews/carol-reviewer.yaml"),
        _file("notes.txt"),
    ):
        cls = _classify(repo, [review, extra])
        assert cls.kind == "fail", (extra, cls)
    assert "nothing else" in " ".join(_classify(repo, [review, _file("claims.yaml", "modified")]).reasons)


def test_deleting_or_renaming_a_review_still_goes_to_the_owner(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    removed = _classify(repo, [_file("reviews/bob-reviewer.yaml", "removed")])
    assert removed.kind == "flag" and any("owner" in r for r in removed.reasons)
    renamed = _file("reviews/dave-reviewer.yaml", "renamed", previous_filename=f"{FOLDER}/reviews/bob-reviewer.yaml")
    assert _classify(repo, [renamed]).kind == "flag"
    for status in ("changed", "copied"):
        assert _classify(repo, [_file("reviews/bob-reviewer.yaml", status)]).kind == "flag"


# ------------------------------------------------------------------ rules 1 and 2: same reviewer, same review


def _set(path: list[str], value: Any) -> Mutation:
    def apply(doc: dict[str, Any]) -> None:
        node = doc
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value

    return apply


def _replace_claim_id(doc: dict[str, Any]) -> None:
    doc["verdicts"][0]["claim_id"] = f"{PMCID}.c99"


def _drop_claim(doc: dict[str, Any]) -> None:
    doc["verdicts"].pop()


def _add_claim(doc: dict[str, Any]) -> None:
    doc["verdicts"].append({"claim_id": f"{PMCID}.c99", "verdict": "cannot_check", "note": "Not in the text."})


@pytest.mark.parametrize(
    "mutate, fragment",
    [
        (_set(["provenance", "reviewer_id"], 9999), "reviewer_id"),
        (_set(["provenance", "reviewer"], "someone-else"), "reviewer"),
        (_set(["paper_id"], "PMC1234567"), "paper_id"),
        (_set(["claims_sha256"], "a" * 64), "claims_sha256"),
        (_set(["claims_content_sha256"], "b" * 64), "claims_content_sha256"),
        (_set(["schema_version"], "review-0.2"), "schema_version"),
        (_replace_claim_id, "set of claim ids"),
        (_drop_claim, "set of claim ids"),
        (_add_claim, "set of claim ids"),
    ],
    ids=["reviewer_id", "reviewer", "paper_id", "claims_sha256", "claims_content_sha256", "schema_version",
         "replaced claim id", "removed claim id", "added claim id"],
)
def test_an_amendment_that_changes_the_review_itself_fails(tmp_path: Path, mutate: Mutation, fragment: str) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, mutate)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail", summary
    assert any(fragment in r for r in summary["reasons"]), summary["reasons"]


# ------------------------------------------------------------------ rule 3: still fresh


def test_a_review_of_an_older_version_of_the_claims_cannot_be_amended(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    _edit_claims_on_main(repo)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    _refused(_check(api, repo, remote, head), "fail", "the entry changed after the review")
    with pytest.raises(gate.GateError, match="the entry changed after the review"):
        _merge(api, repo, remote, head)


def test_a_comment_only_edit_of_the_claims_ends_the_right_to_amend(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    _comment_edit(repo, 1)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    _refused(_check(api, repo, remote, head), "fail", "the entry changed after the review")


# ------------------------------------------------------------------ rule 4: every review check


def test_a_quote_that_is_not_in_the_paper_text_fails(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _bad_quote)
    _refused(_check(api, repo, remote, head), "fail", "is not found in the paper text")


def _bad_quote(doc: dict[str, Any]) -> None:
    doc["verdicts"][0]["quote"] = "A sentence that the paper never contains."


def _forbidden_character(doc: dict[str, Any]) -> None:
    doc["verdicts"][0].update(verdict="conflicts", note="Hidden​character in the note.")


def _blank_quote(doc: dict[str, Any]) -> None:
    doc["verdicts"][0]["quote"] = "   "


def _data_supports_without_a_table(doc: dict[str, Any]) -> None:
    doc["verdicts"][0]["data_supports"] = "yes"


@pytest.mark.parametrize(
    "mutate, fragment",
    [(_forbidden_character, "forbidden char"), (_blank_quote, "does not match"), (_data_supports_without_a_table, "data_supports is only for claims backed by a table")],
    ids=["forbidden character", "blank quote", "data_supports without a table"],
)
def test_an_amendment_must_pass_every_check_a_new_review_passes(tmp_path: Path, mutate: Mutation, fragment: str) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, mutate)
    _refused(_check(api, repo, remote, head), "fail", fragment)


def test_the_paper_contributor_cannot_amend_by_rewriting_a_review_filed_under_their_id(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, ALICE))
    path = _review_path(repo, ALICE)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_dump(doc))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Landed before the self-review rule")
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip, author=ALICE, file_user=ALICE)
    _refused(_check(api, repo, remote, head), "fail", "self-review refused")


def test_an_amendment_of_a_paper_that_no_longer_allows_reviews_goes_to_the_owner(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    paper = repo / FOLDER / "paper.yaml"
    paper.write_bytes(paper.read_bytes().replace(b'access_status: "open_access_reuse"', b'access_status: "closed"'))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Close access")
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    _refused(_check(api, repo, remote, head), "flag", "access_status")


# ------------------------------------------------------------------ rule 5: at most two amendments, from main's history


def test_the_third_amendment_fails_and_says_so(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path / "one", repo, pulls, _flip)
    assert _verdict(api, repo, remote, head) == "merge"
    _land_amendment(repo, _flip)
    api, remote, head = _amend_pr(tmp_path / "two", repo, pulls, _reword)
    assert _verdict(api, repo, remote, head) == "merge"
    _land_amendment(repo, _reword)
    api, remote, head = _amend_pr(tmp_path / "three", repo, pulls, _third)
    _refused(_check(api, repo, remote, head), "fail", f"at most {gate.REVIEW_MAX_AMENDMENTS} amendments")
    with pytest.raises(gate.GateError, match="at most 2 amendments"):
        _merge(api, repo, remote, head)


def _branch_of_three_commits(repo: Path, name: str) -> None:
    _git(repo, "checkout", "-qb", name)
    for n in range(3):
        _land_amendment(repo, lambda doc, n=n: doc["verdicts"][0].update(note=f"Revision {name} {n}.", verdict="conflicts"))
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", f"Merge {name}", name)


def test_the_count_reads_the_first_parent_line_so_a_merged_branch_counts_once(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    rel = f"{FOLDER}/reviews/{BOB['login']}.yaml"
    assert gate._review_amendment_count(repo, rel) == 0
    _branch_of_three_commits(repo, "fix-one")
    assert gate._review_amendment_count(repo, rel) == 1
    _branch_of_three_commits(repo, "fix-two")
    assert gate._review_amendment_count(repo, rel) == 2


def test_an_open_pull_request_with_several_commits_counts_as_one_amendment(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    _land_amendment(repo, _flip)
    doc = yaml.safe_load(_review_path(repo).read_bytes())
    remote_dir = tmp_path / "multi"
    remote_dir.mkdir()
    remote = remote_dir / "remote.git"
    work = remote_dir / "work"
    subprocess.run(["git", "clone", "-q", "--bare", str(repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(repo), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", "pr-multi")
    rel = f"{FOLDER}/reviews/{BOB['login']}.yaml"
    for n in range(3):
        doc["verdicts"][1]["note"] = f"Draft {n}."
        doc["verdicts"][1]["verdict"] = "conflicts"
        (work / rel).write_bytes(_dump(doc))
        _git(work, "commit", "-qam", f"Draft {n}")
    head = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/40/head")
    sha = _git(work, "rev-parse", f"HEAD:{rel}")
    pr = {"number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head}, "user": BOB,
          "changed_files": 1, "commits": 3, "body": f"Paper: {PMCID}\nBlocked: none\n"}
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": sha}], commit_pulls=pulls)
    assert gate._review_amendment_count(repo, rel) == 1
    assert _verdict(api, repo, str(remote), head) == "merge"


def test_the_count_ignores_a_commit_that_only_adds_the_file(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    _land_amendment(repo, _flip)
    assert gate._review_amendment_count(repo, f"{FOLDER}/reviews/{BOB['login']}.yaml") == 1


# ------------------------------------------------------------------ rule 6: switch and comments


def test_with_the_switch_off_an_amendment_goes_to_the_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", False)
    _refused(_check(api, repo, remote, head), "flag", "claim reviews need owner review")
    with pytest.raises(gate.GateError, match="owner review"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_a_comment_approval_never_merges_an_amendment(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    owner = {"login": api.repo.split("/", 1)[0], "id": 1}
    for approver in (owner, BOB, ALICE):
        api.comments_by_id = {501: _approval(head, approver)}
        out = gate.run_check(
            api, repo, 40, "issue_comment", expected_sha=head, comment_id=501, remote_url=remote,
            allow_local_remote=True, stage_runner=_stage,
        )
        assert out is None
        with pytest.raises(gate.GateError, match="never merged from an issue_comment"):
            gate.run_merge(api, repo, 40, head, "issue_comment", comment_id=501, remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []


# ------------------------------------------------------------------ scoring: the first filing sets the credit


def _plant_claim(repo: Path, user: dict[str, Any]) -> str:
    claims = yaml.safe_load((repo / FOLDER / "claims.yaml").read_bytes())["claims"]
    plant = reviews.planted_check(PMCID, user["id"], claims)
    assert plant is not None
    return plant["claim_id"]


def _set_plant_verdict(verdict: str) -> Mutation:
    def apply(doc: dict[str, Any]) -> None:
        for v in doc["verdicts"]:
            v["verdict"] = verdict
            if verdict == "conflicts":
                v["note"] = "The paper says the opposite."
            else:
                v.pop("note", None)

    return apply


def _land_review_with(
    repo: Path, pulls: dict[str, Any], user: dict[str, Any], mutate: Mutation, folder: str = FOLDER,
) -> None:
    path = _review_path(repo, user, folder)
    path.parent.mkdir(exist_ok=True)
    doc = yaml.safe_load(_review_bytes(repo / folder, user))
    mutate(doc)
    path.write_bytes(_dump(doc))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add review by {user['login']}")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 9, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": user}]


def test_an_amendment_that_finds_the_plant_earns_nothing_but_the_paper_tally_shows_it(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    first = reviews.review_tally(repo / "papers")
    assert first[BOB["login"]]["reviews"] == 0 and first[BOB["login"]]["planted"] == 1 and first[BOB["login"]]["caught"] == 0
    before = reviews.contributor_claim_agreement(repo / "papers")
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    row = reviews.review_tally(repo / "papers")[BOB["login"]]
    assert (row["reviews"], row["planted"], row["caught"]) == (0, 1, 0)
    after = reviews.contributor_claim_agreement(repo / "papers")
    assert before[ALICE["login"]]["conflicts"] == 0
    assert after[ALICE["login"]]["conflicts"] >= 10


def test_an_amendment_away_from_a_caught_plant_keeps_its_credit_and_the_paper_tally_drops_the_conflict(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"))
    before = reviews.review_tally(repo / "papers")[BOB["login"]]
    assert (before["reviews"], before["planted"], before["caught"]) == (1, 1, 1)
    _land_amendment(repo, _set_plant_verdict("agrees"))
    after = reviews.review_tally(repo / "papers")[BOB["login"]]
    assert (after["reviews"], after["planted"], after["caught"]) == (1, 1, 1)
    assert reviews.contributor_claim_agreement(repo / "papers").get(ALICE["login"], {}).get("conflicts", 0) == 0


def test_an_unreadable_first_filing_earns_nothing_and_is_named(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"))
    _land_amendment(repo, lambda doc: doc["verdicts"][0].update(note="Corrected note."))
    assert reviews.review_tally(repo / "papers")[BOB["login"]]["caught"] == 1
    bad = _review_path(repo, CAROL)
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, CAROL))
    _set_plant_verdict("conflicts")(doc)
    doc["unexpected_key"] = "not in the schema"
    bad.write_bytes(_dump(doc))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "First filing that fails the schema")
    del doc["unexpected_key"]
    bad.write_bytes(_dump(doc))
    _git(repo, "commit", "-qam", "Amend into a valid review")
    unscored: list[dict[str, str]] = []
    tally = reviews.review_tally(repo / "papers", stale_reviews=unscored)
    assert CAROL["login"] not in tally
    assert tally[BOB["login"]]["caught"] == 1
    assert [(Path(u["path"]).name, u["reason"]) for u in unscored] == [
        (f"{CAROL['login']}.yaml", reviews.FIRST_FILING_UNREADABLE)
    ]


def test_an_untracked_review_file_is_scored_on_the_file_itself(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    path = _review_path(repo, BOB)
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_dump(_with(_review_bytes(repo / FOLDER, BOB), _set_plant_verdict("conflicts"))))
    row = reviews.review_tally(repo / "papers")[BOB["login"]]
    assert (row["reviews"], row["planted"], row["caught"]) == (1, 1, 1)


def _with(raw: bytes, mutate: Mutation) -> dict[str, Any]:
    doc = yaml.safe_load(raw)
    mutate(doc)
    return doc


def test_an_amendment_through_the_real_stage_merges_and_still_scores_by_its_first_filing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _real_stage(monkeypatch, repo)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _set_plant_verdict("conflicts"))
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    assert _summary(out)["verdict"] == "merge" and _summary(out)["mode"] == "review_amend", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"
    row = reviews.review_tally(repo / "papers")[BOB["login"]]
    assert (row["reviews"], row["planted"], row["caught"]) == (0, 1, 0)


def test_a_shallow_clone_scores_no_review_and_names_each_one(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    clone = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True)
    unscored: list[dict[str, str]] = []
    assert reviews.review_tally(clone / "papers", stale_reviews=unscored) == {}
    assert [u["reason"] for u in unscored] == [reviews.FIRST_FILING_UNREADABLE]


# ------------------------------------------------------------------ main's history: first-parent line, across exact moves


EARLIER = f"papers/old0000/{PMCID}"
REL = f"{FOLDER}/reviews/{BOB['login']}.yaml"


def _move_folder(repo: Path, src: str, dst: str) -> None:
    (repo / dst).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", src, dst)
    _git(repo, "commit", "-qm", "Owner moves the paper folder")


def _revision(n: int) -> Mutation:
    return lambda doc: doc["verdicts"][1].update(verdict="conflicts", note=f"Revision {n}.")


def _delete_and_add_again(repo: Path, raw: bytes, folder: str = FOLDER) -> str:
    path = _review_path(repo, BOB, folder)
    _git(repo, "rm", "-q", str(path))
    _git(repo, "commit", "-qm", "Owner deletes the review")
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Owner adds the review again")
    return _git(repo, "rev-parse", "HEAD")


def _traced(repo: Path, rel: str = REL) -> tuple[list[tuple[str, str]], int]:
    return reviews.trace_review_files(reviews.review_file_changes(repo / "papers") or [], {rel})[rel]


def _scores(tally: dict[str, Any], user: dict[str, Any] = BOB) -> tuple[int, int, int]:
    row = tally.get(user["login"], {})
    return (row.get("reviews", 0), row.get("planted", 0), row.get("caught", 0))


def test_a_folder_move_after_two_amendments_keeps_the_first_filings_credit_and_the_count(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _move_folder(repo, FOLDER, EARLIER)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"), folder=EARLIER)
    _land_amendment(repo, _set_plant_verdict("conflicts"), folder=EARLIER)
    _land_amendment(repo, _revision(2), folder=EARLIER)
    assert _scores(reviews.review_tally(repo / "papers")) == (0, 1, 0)
    _move_folder(repo, EARLIER, FOLDER)
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 1, 0) and unscored == []
    assert gate._review_amendment_count(repo, REL) == 2
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _third)
    _refused(_check(api, repo, remote, head), "fail", f"at most {gate.REVIEW_MAX_AMENDMENTS} amendments")
    with pytest.raises(gate.GateError, match="at most 2 amendments"):
        _merge(api, repo, remote, head)


def test_a_review_merged_with_a_merge_commit_is_scored_on_the_file_main_first_held(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _git(repo, "checkout", "-qb", "bob-review")
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"))
    _land_amendment(repo, _set_plant_verdict("agrees"))
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request from bob-review", "bob-review")
    merged = _git(repo, "rev-parse", "HEAD")
    assert _traced(repo) == ([(merged, REL)], 0)
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 0, 0)
    assert [u["reason"] for u in unscored] == [reviews.FIRST_FILING_MERGE_COMMIT]
    assert gate._review_amendment_count(repo, REL) == 0


def test_a_review_deleted_and_added_again_by_the_owner_scores_its_earliest_add_on_mains_line(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"))
    first = _git(repo, "rev-parse", "HEAD")
    again = _delete_and_add_again(repo, _dump(_with(_review_bytes(repo / FOLDER, BOB), _set_plant_verdict("agrees"))))
    assert _traced(repo) == ([(again, REL), (first, REL)], 0)
    assert _scores(reviews.review_tally(repo / "papers")) == (1, 1, 1)


def test_the_gate_count_and_the_first_filing_walk_read_one_history_the_same_way(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _move_folder(repo, FOLDER, EARLIER)
    _git(repo, "checkout", "-qb", "bob-review")
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"), folder=EARLIER)
    _land_amendment(repo, _revision(0), folder=EARLIER)
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request from bob-review", "bob-review")
    merged = _git(repo, "rev-parse", "HEAD")
    _land_amendment(repo, _revision(1), folder=EARLIER)
    _move_folder(repo, EARLIER, FOLDER)
    _land_amendment(repo, _revision(2))
    again = _delete_and_add_again(repo, _review_path(repo).read_bytes())
    _land_amendment(repo, _revision(3))
    adds, changed = _traced(repo)
    assert adds == [(again, REL), (merged, f"{EARLIER}/reviews/{BOB['login']}.yaml")]
    assert changed == gate._review_amendment_count(repo, REL) == 3
    merges: list[str] = []
    assert gate._review_amendment_count(repo, REL, merges) == changed and merges == [merged]
    assert [change[0] for change in reviews.review_file_changes(repo / "papers") or [] if change[4]] == [merged]
    unscored: list[dict[str, str]] = []
    reviews.review_tally(repo / "papers", stale_reviews=unscored)
    assert [u["reason"] for u in unscored] == [reviews.FIRST_FILING_MERGE_COMMIT]


def _sync_merge_of_main(repo: Path, fork: str) -> str:
    """A branch forked at `fork` gets one commit and merges main in, so main is its second parent; main is then
    fast-forwarded to that merge, as a sync pushed after `git pull --no-rebase` leaves it."""
    _git(repo, "checkout", "-qb", "sync", fork)
    (repo / "NOTES.md").write_text("Synced from the other line.\n", encoding="utf-8")
    _git(repo, "add", "NOTES.md")
    _git(repo, "commit", "-qm", "Sync commit made before pulling main")
    _git(repo, "merge", "-q", "--no-edit", "main")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--ff-only", "sync")
    return _git(repo, "rev-parse", "HEAD")


def test_a_sync_merge_that_forked_before_the_review_names_it_and_it_earns_nothing(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    fork = _git(repo, "rev-parse", "HEAD")
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    _land_amendment(repo, _revision(2))
    assert _scores(reviews.review_tally(repo / "papers")) == (0, 1, 0)
    merged = _sync_merge_of_main(repo, fork)
    assert _traced(repo) == ([(merged, REL)], 0)
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 0, 0)
    assert [(Path(u["path"]).name, u["reason"]) for u in unscored] == [
        (f"{BOB['login']}.yaml", reviews.FIRST_FILING_MERGE_COMMIT)
    ]
    merges: list[str] = []
    assert gate._review_amendment_count(repo, REL, merges) == 0 and merges == [merged]
    out = tmp_path / "review_exclusions.csv"
    site_mod._write_review_exclusions_csv(out, repo / "papers", invalid=[], unscored=unscored, data_changed=[])
    assert list(csv.reader(out.read_text(encoding="utf-8").splitlines()))[1] == [
        REL.removeprefix("papers/"), "unscored", reviews.FIRST_FILING_MERGE_COMMIT
    ]


def test_a_merge_that_brings_main_in_as_second_parent_refuses_the_next_amendment_at_check_and_merge(
    tmp_path: Path,
) -> None:
    repo, pulls = _landed(tmp_path)
    fork = _git(repo, "rev-parse", "HEAD")
    _land_amendment(repo, _flip)
    _land_amendment(repo, _reword)
    assert gate._review_amendment_count(repo, REL) == 2
    merged = _sync_merge_of_main(repo, fork)
    merges: list[str] = []
    assert gate._review_amendment_count(repo, REL, merges) == 1 and merges == [merged]
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _third)
    refusal = f"the history of reviews/{BOB['login']}.yaml on main holds a merge commit ({merged[:12]})"
    _refused(_check(api, repo, remote, head), "fail", refusal)
    with pytest.raises(gate.GateError, match=r"merge refused: the history of .* holds a merge commit .* the owner must look"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []
    unscored: list[dict[str, str]] = []
    reviews.review_tally(repo / "papers", stale_reviews=unscored)
    assert unscored == []


def test_a_linear_add_and_two_amendments_keep_their_score_and_count(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    _land_amendment(repo, _revision(2))
    assert not any(change[4] for change in reviews.review_file_changes(repo / "papers") or [])
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 1, 0) and unscored == []
    merges: list[str] = []
    assert gate._review_amendment_count(repo, REL, merges) == 2 and merges == []
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _third)
    _refused(_check(api, repo, remote, head), "fail", f"at most {gate.REVIEW_MAX_AMENDMENTS} amendments")
    with pytest.raises(gate.GateError, match="at most 2 amendments"):
        _merge(api, repo, remote, head)


def test_a_merge_commit_that_brings_in_another_review_leaves_this_review_alone(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"))
    _land_amendment(repo, _revision(1))
    _git(repo, "checkout", "-qb", "carol-review")
    _land_review_with(repo, pulls, CAROL, _set_plant_verdict("agrees"))
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "Merge pull request from carol-review", "carol-review")
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (1, 1, 1)
    assert [(Path(u["path"]).name, u["reason"]) for u in unscored] == [
        (f"{CAROL['login']}.yaml", reviews.FIRST_FILING_MERGE_COMMIT)
    ]
    merges: list[str] = []
    assert gate._review_amendment_count(repo, REL, merges) == 1 and merges == []
    cls = _classify(repo, [_file(f"reviews/{BOB['login']}.yaml", "modified")])
    assert gate._amendment_main_side(repo, cls, BOB["id"]) == ("ok", [])


def test_a_first_filing_by_another_reviewer_id_earns_nothing_and_is_named(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("conflicts"))
    assert _scores(reviews.review_tally(repo / "papers")) == (1, 1, 1)
    newcomer = {"login": BOB["login"], "id": 5005}
    _delete_and_add_again(repo, _dump(_with(_review_bytes(repo / FOLDER, newcomer), _set_plant_verdict("conflicts"))))
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 0, 0)
    assert [(Path(u["path"]).name, u["reason"]) for u in unscored] == [
        (f"{BOB['login']}.yaml", reviews.FIRST_FILING_OTHER_ACCOUNT)
    ]


def test_a_folder_in_no_repository_is_scored_on_the_file_and_named(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path / "src")
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    plain = tmp_path / "plain" / "papers"
    shutil.copytree(repo / "papers", plain, symlinks=True)
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(plain, stale_reviews=unscored)) == (1, 1, 1)
    assert [(Path(u["path"]).name, u["reason"]) for u in unscored] == [
        (f"{BOB['login']}.yaml", reviews.FIRST_FILING_NOT_IN_GIT)
    ]
    out = tmp_path / "review_exclusions.csv"
    site_mod._write_review_exclusions_csv(out, plain, invalid=[], unscored=unscored, data_changed=[])
    rel = REL.removeprefix("papers/")
    assert out.read_text(encoding="utf-8").splitlines()[1].startswith(f"{rel},scored_on_current_file,")


# ------------------------------------------------------------------ each amendment check, at check and at merge


@pytest.mark.parametrize("reviewer", ["Bob-Reviewer", "someone-else"])
def test_an_amendment_cannot_change_provenance_reviewer_even_in_case(tmp_path: Path, reviewer: str) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _set(["provenance", "reviewer"], reviewer))
    _refused(_check(api, repo, remote, head), "fail", "an amendment cannot change reviewer:")
    with pytest.raises(gate.GateError, match="an amendment cannot change reviewer:"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_the_identity_check_locks_each_identity_field_and_lets_model_and_date_change(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    old = _review_path(repo).read_text(encoding="utf-8")

    def problems(mutate: Mutation) -> list[str]:
        new = _dump(_with(old.encode("utf-8"), mutate)).decode("utf-8")
        return gate._amendment_identity_problems(old, new, label="reviews/bob-reviewer.yaml", pmcid=PMCID, author_id=BOB["id"])

    assert problems(lambda d: d["provenance"].update(model="other-model", reviewed_at="2026-12-08")) == []
    for key, mutate in (
        ("reviewer", _set(["provenance", "reviewer"], "BOB-REVIEWER")),
        ("claims_sha256", _set(["claims_sha256"], "a" * 64)),
        ("claims_content_sha256", _set(["claims_content_sha256"], "b" * 64)),
        ("schema_version", _set(["schema_version"], "review-0.2")),
        ("paper_id", _set(["paper_id"], "PMC1234567")),
    ):
        assert any(p.startswith(f"an amendment cannot change {key}:") for p in problems(mutate)), key
    assert any("only the reviewer may amend a review" in p for p in problems(_set(["provenance", "reviewer_id"], CAROL["id"])))


def test_the_main_side_checks_author_switch_count_and_both_claims_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _ = _landed(tmp_path)
    cls = _classify(repo, [_file("reviews/bob-reviewer.yaml", "modified")])
    assert gate._amendment_main_side(repo, cls, BOB["id"]) == ("ok", [])
    verdict, reasons = gate._amendment_main_side(repo, cls, CAROL["id"])
    assert verdict == "fail" and reasons[0].startswith("only the reviewer may amend a review")
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", False)
    assert gate._amendment_main_side(repo, cls, BOB["id"]) == ("flag", ["claim reviews need owner review"])
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", True)
    _comment_edit(repo, 1)
    verdict, reasons = gate._amendment_main_side(repo, cls, BOB["id"])
    assert verdict == "fail" and reasons[0].startswith("the entry changed after the review")
    _land_amendment(repo, _flip)
    _land_amendment(repo, _reword)
    verdict, reasons = gate._amendment_main_side(repo, cls, BOB["id"])
    assert verdict == "fail" and "already been amended 2 times" in reasons[0]


def test_a_comment_only_edit_of_the_claims_also_refuses_the_merge(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    _comment_edit(repo, 1)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    with pytest.raises(gate.GateError, match="the entry changed after the review"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_the_merge_refuses_another_accounts_amendment_with_the_switch_on(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip, author=CAROL)
    assert gate.REVIEW_AUTO_MERGE
    with pytest.raises(gate.GateError, match="only the reviewer may amend a review"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_the_merge_refuses_an_amendment_of_a_paper_that_no_longer_allows_reviews(tmp_path: Path) -> None:
    repo, pulls = _landed(tmp_path)
    paper = repo / FOLDER / "paper.yaml"
    paper.write_bytes(paper.read_bytes().replace(b'access_status: "open_access_reuse"', b'access_status: "closed"'))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Close access")
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip)
    with pytest.raises(gate.GateError, match="access_status"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_the_count_refuses_a_shallow_clone(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    _land_amendment(repo, _flip)
    clone = tmp_path / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{repo}", str(clone)], check=True)
    with pytest.raises(gate.GateError, match="shallow checkout"):
        gate._review_amendment_count(clone, REL)


@pytest.mark.parametrize("link", ["file", "folder"])
def test_a_symlinked_review_on_main_cannot_be_amended(tmp_path: Path, link: str) -> None:
    repo, _ = _landed(tmp_path)
    reviews_dir = repo / FOLDER / "reviews"
    if link == "file":
        (reviews_dir / "bob-reviewer.yaml").rename(reviews_dir / "kept.yaml")
        (reviews_dir / "bob-reviewer.yaml").symlink_to("kept.yaml")
    else:
        reviews_dir.rename(repo / FOLDER / "kept")
        reviews_dir.symlink_to("kept")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Owner links the review")
    cls = _classify(repo, [_file("reviews/bob-reviewer.yaml", "modified")])
    assert cls.kind == "fail" and "is not a regular file on main" in " ".join(cls.reasons), cls


# ------------------------------------------------------------------ R2-F2..R2-F4 and mutant regression tests


def test_a_move_with_an_edit_keeps_the_first_filing_and_counts_the_edit(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _move_folder(repo, FOLDER, EARLIER)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"), folder=EARLIER)
    _land_amendment(repo, _set_plant_verdict("conflicts"), folder=EARLIER)
    _land_amendment(repo, _revision(2), folder=EARLIER)
    (repo / FOLDER).parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "mv", EARLIER, FOLDER)
    review = _review_path(repo)
    review.write_bytes(review.read_bytes() + b"# moved\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Owner moves the folder and edits the review")
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 1, 0) and unscored == []
    assert _traced(repo)[1] == gate._review_amendment_count(repo, REL) == 3
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _third)
    _refused(_check(api, repo, remote, head), "fail", f"at most {gate.REVIEW_MAX_AMENDMENTS} amendments")
    with pytest.raises(gate.GateError, match="at most 2 amendments"):
        _merge(api, repo, remote, head)


@pytest.mark.parametrize("mode", ["copy_delete", "delete_readd"])
def test_a_copy_then_delete_or_delete_then_readd_elsewhere_keeps_first_filing_and_count(
    tmp_path: Path, mode: str
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _move_folder(repo, FOLDER, EARLIER)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"), folder=EARLIER)
    _land_amendment(repo, _set_plant_verdict("conflicts"), folder=EARLIER)
    _land_amendment(repo, _revision(2), folder=EARLIER)
    if mode == "copy_delete":
        (repo / FOLDER).parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(repo / EARLIER, repo / FOLDER)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Owner copies the folder")
        _git(repo, "rm", "-rq", EARLIER)
        _git(repo, "commit", "-qm", "Owner deletes the old folder")
    else:
        kept = {p.relative_to(repo / EARLIER): p.read_bytes() for p in (repo / EARLIER).rglob("*") if p.is_file()}
        _git(repo, "rm", "-rq", EARLIER)
        _git(repo, "commit", "-qm", "Owner deletes the old folder")
        for rel_p, raw in kept.items():
            dest = repo / FOLDER / rel_p
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(raw)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Owner re-adds the folder under the new layout")
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 1, 0) and unscored == []
    assert _traced(repo)[1] == gate._review_amendment_count(repo, REL) == 2
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _third)
    _refused(_check(api, repo, remote, head), "fail", f"at most {gate.REVIEW_MAX_AMENDMENTS} amendments")
    with pytest.raises(gate.GateError, match="at most 2 amendments"):
        _merge(api, repo, remote, head)


def test_inexact_rename_with_different_review_filename_does_not_inherit_other_reviews_history(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    _land_amendment(repo, _revision(2))
    carol_doc = yaml.safe_load(_review_bytes(repo / FOLDER, CAROL))
    _git(repo, "rm", "-q", str(_review_path(repo, BOB)))
    _review_path(repo, CAROL).parent.mkdir(exist_ok=True)
    _review_path(repo, CAROL).write_bytes(_dump(carol_doc))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Replace bob review with carol review")
    carol_rel = f"{FOLDER}/reviews/{CAROL['login']}.yaml"
    assert _traced(repo, carol_rel)[1] == gate._review_amendment_count(repo, carol_rel) == 0


def test_root_commit_with_review_parses_in_both_walks(tmp_path: Path) -> None:
    repo = tmp_path / "root_repo"
    rev = repo / FOLDER / "reviews" / f"{BOB['login']}.yaml"
    rev.parent.mkdir(parents=True)
    rev.write_text("schema_version: review-0.1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "user@example.org")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Root commit with review")
    changes = reviews.review_file_changes(repo / "papers") or []
    assert len(changes) == 1 and changes[0][1] == "A" and not changes[0][4]
    assert gate._review_amendment_count(repo, REL) == 0


@pytest.mark.parametrize("shard", ["old 0001", "oldé0001", 'old"0001', "old\t0001", "old\n0001"])
def test_exact_move_from_a_path_with_spaces_quotes_tabs_newlines_or_non_ascii_is_followed(
    tmp_path: Path, shard: str
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _plant_claim(repo, BOB)
    odd = f"papers/{shard}/{PMCID}"
    _move_folder(repo, FOLDER, odd)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"), folder=odd)
    _land_amendment(repo, _set_plant_verdict("conflicts"), folder=odd)
    _land_amendment(repo, _revision(2), folder=odd)
    _move_folder(repo, odd, FOLDER)
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(repo / "papers", stale_reviews=unscored)) == (0, 1, 0) and unscored == []
    assert _traced(repo)[1] == gate._review_amendment_count(repo, REL) == 2
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _third)
    _refused(_check(api, repo, remote, head), "fail", f"at most {gate.REVIEW_MAX_AMENDMENTS} amendments")
    with pytest.raises(gate.GateError, match="at most 2 amendments"):
        _merge(api, repo, remote, head)


def test_unparsable_git_log_output_raises_in_both_walks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, _ = _landed(tmp_path)
    bad = b"@" + b"a" * 40 + b"\x00\nBAD_STATUS\x00papers/x/reviews/bob.yaml\x00"
    monkeypatch.setattr(reviews, "_git_stdout", lambda *a, **kw: bad)
    with pytest.raises(reviews.HistoryUnavailable, match="unexpected git log"):
        reviews.review_file_changes(repo / "papers")
    monkeypatch.setattr(gate, "_git", lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=bad, stderr=b""))
    with pytest.raises(gate.GateError, match="unexpected git log"):
        gate._review_amendment_count(repo, REL)


def test_a_copy_inside_another_git_repository_is_named_and_marked_in_csv(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path / "src")
    _plant_claim(repo, BOB)
    _land_review_with(repo, pulls, BOB, _set_plant_verdict("agrees"))
    _land_amendment(repo, _set_plant_verdict("conflicts"))
    other = tmp_path / "other_project"
    subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True)
    _git(other, "config", "user.name", "Test")
    _git(other, "config", "user.email", "user@example.org")
    (other / "README.md").write_text("other\n", encoding="utf-8")
    _git(other, "add", "README.md")
    _git(other, "commit", "-qm", "Init other repo")
    copied = other / "data" / "papers"
    shutil.copytree(repo / "papers", copied, symlinks=True)
    unscored: list[dict[str, str]] = []
    assert _scores(reviews.review_tally(copied, stale_reviews=unscored)) == (1, 1, 1)
    assert [(Path(u["path"]).name, u["reason"]) for u in unscored] == [
        (f"{BOB['login']}.yaml", reviews.FIRST_FILING_UNTRACKED)
    ]
    out = tmp_path / "review_exclusions.csv"
    site_mod._write_review_exclusions_csv(out, copied, invalid=[], unscored=unscored, data_changed=[])
    rel = REL.removeprefix("papers/")
    assert out.read_text(encoding="utf-8").splitlines()[1].startswith(f"{rel},scored_on_current_file,")


def test_the_gate_stage_of_a_new_review_exempts_the_staged_file_from_untracked_naming(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    seen_untracked: list[set[Path] | None] = []
    real_export = site_mod.export_site_data

    def capture_export(*args: Any, allow_untracked_reviews: set[Path] | None = None, **kwargs: Any) -> dict[str, Any]:
        seen_untracked.append(allow_untracked_reviews)
        return real_export(*args, allow_untracked_reviews=allow_untracked_reviews, **kwargs)

    monkeypatch.setattr(site_mod, "export_site_data", capture_export)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    assert _summary(out)["verdict"] == "merge"
    assert seen_untracked == [{_review_path(repo, BOB).resolve()}]
    # Direct review_tally with allow_untracked_reviews suppresses FIRST_FILING_UNTRACKED for that file only.
    _review_path(repo, BOB).parent.mkdir(exist_ok=True)
    _review_path(repo, BOB).write_bytes(_review_bytes(repo / FOLDER, BOB))
    unscored: list[dict[str, str]] = []
    reviews.review_tally(repo / "papers", stale_reviews=unscored, allow_untracked_reviews={_review_path(repo, BOB).resolve()})
    assert unscored == []


def test_amendment_content_problems_checks_staged_claims_hashes_directly(tmp_path: Path) -> None:
    repo, _ = _landed(tmp_path)
    review_rel = f"reviews/{BOB['login']}.yaml"
    cls = _classify(repo, [_file(review_rel, "modified")])
    doc = yaml.safe_load(_review_path(repo).read_bytes())
    _flip(doc)
    raw_blobs = {
        name: (repo / FOLDER / name).read_bytes()
        for name in ("paper.yaml", "claims.yaml")
    }
    raw_blobs[review_rel] = _dump(doc)
    raw_blobs["claims.yaml"] = raw_blobs["claims.yaml"] + b"# edited after review\n"
    probs, not_checked = gate._amendment_content_problems(cls, raw_blobs, repo, BOB["id"], None)
    assert not not_checked
    assert any("the claims hashes no longer match" in p for p in probs), probs


def test_merge_refuses_another_accounts_amendment_via_main_side_check_with_switch_on_and_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _landed(tmp_path)
    api, remote, head = _amend_pr(tmp_path, repo, pulls, _flip, author=CAROL)
    assert gate.REVIEW_AUTO_MERGE
    with pytest.raises(gate.GateError, match="was filed by another account"):
        _merge(api, repo, remote, head)
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", False)
    with pytest.raises(gate.GateError, match="was filed by another account"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []
