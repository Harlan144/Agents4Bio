"""KAN-216 S1 round 2: a claims.yaml that cannot be hashed is refused and never holds slots, the desk reads only the
papers it needs, and the licence flag reads main's paper.yaml with the trusted loader."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import claims_hash, desk_feed, reviews  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, FakeGitHubAPI, _git, _make_bare_pr_remote  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    _check,
    _claims_bytes,
    _core,
    _land_conflicts_review,
    _main_repo,
    _merge,
    _merge_review_to_main,
    _open_review_pr,
    _review_bytes,
    _stub_real_stage,
    _summary,
    switches_on_and_no_network,
)
from test_kan216_s1_content_freshness import GIT_ENV, _commit_at, _edit_main  # noqa: E402

FORMS = {
    "hex": "0x" + "f" * 3700,
    "octal": "0" + "7" * 4800,
    "binary": "0b" + "1" * 15000,
    "base 60": ":".join(["59"] * 2500),
}


def _with_big(raw: bytes, literal: str) -> bytes:
    doc = yaml.safe_load(raw)
    text = raw.decode()
    assert "claims" in doc
    return (text + f"big_value: {literal}\n").encode()


def _edit_pr(tmp: Path, repo: Path, pulls: dict[str, Any], new_claims: bytes) -> tuple[FakeGitHubAPI, str, str]:
    rel = f"{FOLDER}/claims.yaml"
    remote, head, shas = _make_bare_pr_remote(tmp, repo, 40, {rel: new_claims})
    pr = {"number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
          "user": ALICE, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n"}
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls)
    return api, remote, head


LIMIT_FORMS = {
    "hex": "0x" + "f" * (gate.MAX_INT_TEXT - 2),
    "octal": "0" + "7" * (gate.MAX_INT_TEXT - 1),
    "binary": "0b" + "1" * (gate.MAX_INT_TEXT - 2),
    "base 60": ":".join(["59"] * 21),
}


@pytest.mark.parametrize("form", sorted(LIMIT_FORMS))
def test_the_hash_is_total_for_ints_up_to_the_limit_and_both_copies_agree(form: str) -> None:
    raw = f"a: {LIMIT_FORMS[form]}\nb: -{LIMIT_FORMS[form][:-1]}\nc: [true, false, 0, -1]\n".encode()
    assert gate.claims_content_sha256(raw) == claims_hash.claims_content_sha256(raw)
    assert gate.claims_content_sha256(b"a: 0x10\n") == gate.claims_content_sha256(b"a: 16\n")
    assert gate.claims_content_sha256(b"a: -0x10\n") == gate.claims_content_sha256(b"a: -16\n")
    assert gate.claims_content_sha256(b"a: true\n") != gate.claims_content_sha256(b"a: 1\n")
    assert gate.claims_content_sha256(b"a: -1\n") != gate.claims_content_sha256(b"a: 1\n")


@pytest.mark.parametrize("form", sorted(FORMS))
def test_both_hash_copies_refuse_an_over_long_int_before_building_it(form: str) -> None:
    raw = f"a: {FORMS[form]}\n".encode()
    with pytest.raises(gate.GateError, match="integer longer"):
        gate.claims_content_sha256(raw)
    with pytest.raises(claims_hash.ClaimsHashError, match="integer longer"):
        claims_hash.claims_content_sha256(raw)


@pytest.mark.parametrize("form", sorted(FORMS))
def test_a_hash_failure_refuses_the_edit_at_check_with_the_real_stage_when_the_hash_is_forced_to_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    new = _with_big((repo / FOLDER / "claims.yaml").read_bytes(), FORMS[form])
    monkeypatch.setattr(gate, "claims_content_sha256", lambda raw: (_ for _ in ()).throw(gate.GateError("forced")))
    api, remote, head = _edit_pr(tmp_path, repo, pulls, new)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    assert summary["verdict"] == "fail" and any("cannot be hashed" in r for r in summary["reasons"]), summary


@pytest.mark.parametrize("form", sorted(FORMS))
def test_an_own_edit_with_an_over_long_int_is_refused_at_check_by_the_real_stage_and_a_review_still_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    new = _with_big((repo / FOLDER / "claims.yaml").read_bytes(), FORMS[form])
    api, remote, head = _edit_pr(tmp_path, repo, pulls, new)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    assert summary["verdict"] == "fail" and any("integer longer than" in r for r in summary["reasons"]), summary
    api2, remote2, head2 = _open_review_pr(tmp_path / "bob", repo, pulls, BOB)
    out2 = _check(api2, repo, remote2, head2)
    assert out2 is not None and out2["verdict"] == "merge", _summary(out2)


def test_a_claims_file_that_cannot_be_hashed_is_refused_at_add_and_at_edit_by_the_stage_parse_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    cls = gate.FileClassification("edit", PMCID, FOLDER.split("/")[1], FOLDER, {"claims.yaml": {"filename": f"{FOLDER}/claims.yaml"}})
    blobs = {name: (repo / FOLDER / name).read_bytes() for name in gate.ENTRY_FILES}
    blobs["claims.yaml"] = raw
    monkeypatch.setattr(gate, "claims_content_sha256", lambda raw: (_ for _ in ()).throw(gate.GateError("forced")))
    _, problems = gate._stage_and_check_entry(repo, cls, blobs)
    assert any("cannot be hashed" in p for p in problems), problems
    cls_new = gate.FileClassification("new", PMCID, FOLDER.split("/")[1], FOLDER, {n: {"filename": f"{FOLDER}/{n}"} for n in gate.ENTRY_FILES})
    _, problems = gate._stage_and_check_entry(repo, cls_new, blobs)
    assert any("cannot be hashed" in p for p in problems), problems


def test_the_desk_offers_no_slots_and_counts_the_paper_excluded_when_claims_cannot_be_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "papers"
    folder = root / "PMC1" / "PMC1"
    (folder / "reviews").mkdir(parents=True)
    (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": "PMC1", "access_status": "open_access_reuse", "provenance": {"contributor": "alice", "contributor_id": 7}}))
    raw = b"claims: [{claim_id: c1}]\nbig: *x\n"
    (folder / "claims.yaml").write_bytes(raw)
    (folder / "reviews" / "bob.yaml").write_text(yaml.safe_dump({"claims_sha256": hashlib.sha256(raw).hexdigest()}))
    monkeypatch.setattr(desk_feed, "review_sampled", lambda *a: True)
    monkeypatch.setattr(desk_feed, "merge_times", lambda root, name="paper.yaml": {"PMC1": 5})
    monkeypatch.setattr(desk_feed, "merge_commits", lambda root, name="paper.yaml": {"PMC1": "c" * 40})
    monkeypatch.setattr(desk_feed, "bound_commits", lambda root, name="paper.yaml": {"PMC1": "c" * 40})
    monkeypatch.setattr(desk_feed, "filed_commits", lambda root: {})
    monkeypatch.setattr(desk_feed, "claims_times", lambda root, papers=None: {})
    monkeypatch.setattr(desk_feed, "review_times", lambda root: {})
    rows, counts = desk_feed.review_tasks(root, resolve=lambda c: desk_feed.PrAuthor(1, "alice", "NONE"))
    assert rows == {} and counts["claims_unreadable"] == 1


def test_claims_times_reads_only_the_papers_it_is_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    for name in ("PMC1", "PMC2"):
        (repo / "papers" / name / name).mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=GIT_ENV, check=True)
    monkeypatch.chdir(repo)
    base = _claims_bytes()
    for n in range(4):
        for name in ("PMC1", "PMC2"):
            (repo / "papers" / name / name / "claims.yaml").write_bytes(base + f"v: {n}\n".encode())
        _commit_at(repo, 1_700_000_000 + n * 100, "step")
    hashed: list[bytes] = []
    real = desk_feed.claims_content_sha256
    monkeypatch.setattr(desk_feed, "claims_content_sha256", lambda raw: hashed.append(raw) or real(raw))
    times = desk_feed.claims_times(repo / "papers", {"PMC1"})
    assert list(times) == ["PMC1"] and len(times["PMC1"]) == 4
    assert len(hashed) == 4 and all(b"v: " in raw for raw in hashed)
    hashed.clear()
    assert desk_feed.claims_times(repo / "papers", set()) == {} and hashed == []
    assert sorted(desk_feed.claims_times(repo / "papers")) == ["PMC1", "PMC2"]


def test_review_tasks_hashes_nothing_for_a_paper_with_no_stale_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    folders = {n: repo / "papers" / n / n for n in ("PMC1", "PMC2")}
    for name, folder in folders.items():
        (folder / "reviews").mkdir(parents=True)
        (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": name, "access_status": "open_access_reuse", "provenance": {"contributor": "alice", "contributor_id": 7}}))
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=GIT_ENV, check=True)
    monkeypatch.chdir(repo)
    base = _claims_bytes()
    for n in range(3):
        for name, folder in folders.items():
            (folder / "claims.yaml").write_bytes(base + f"{'v' if name == 'PMC1' else 'w'}: {n}\n".encode())
        _commit_at(repo, 1_700_000_000 + n * 100, "alice")
    (folders["PMC1"] / "reviews" / "bob.yaml").write_text(yaml.safe_dump({"claims_sha256": "a" * 64, "claims_content_sha256": "b" * 64}))
    _commit_at(repo, 1_700_001_000, "bob")
    monkeypatch.setattr(desk_feed, "review_sampled", lambda *a: True)
    hashed: list[bytes] = []
    real = desk_feed.claims_content_sha256
    monkeypatch.setattr(desk_feed, "claims_content_sha256", lambda raw: hashed.append(raw) or real(raw))
    desk_feed.review_tasks(repo / "papers", resolve=lambda c: desk_feed.PrAuthor(1, "alice", "NONE"))
    assert hashed and not any(b"w: " in raw for raw in hashed)
    assert any(b"v: 0" in raw for raw in hashed)


def test_a_two_line_access_status_is_read_with_the_trusted_loader_and_the_licence_flag_still_fires(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    path = repo / FOLDER / "paper.yaml"
    path.write_bytes(path.read_bytes().replace(b'access_status: "open_access_reuse"', b"access_status:\n  open_access_reuse"))
    assert yaml.safe_load(path.read_bytes())["access_status"] == "open_access_reuse"
    _git(repo, "commit", "-aqm", "access_status on two lines")
    rel = f"{FOLDER}/paper.yaml"
    new = path.read_bytes().replace(b"access_status:\n  open_access_reuse", b'access_status: "free_to_read_no_reuse"')
    remote, head, shas = _make_bare_pr_remote(tmp_path / "pr", repo, 40, {rel: new})
    pr = {"number": 40, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
          "user": ALICE, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n"}
    api = FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "flag" and any("whose reviews store quotes" in r for r in summary["reasons"]), summary


def test_the_tally_names_an_unhashable_claims_file_as_a_review_problem_not_a_hash_error(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    path = repo / FOLDER / "claims.yaml"
    doc = yaml.safe_load(path.read_bytes())
    raw = path.read_bytes()
    review = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    path.write_bytes(raw)
    original = claims_hash.claims_content_sha256
    # a review that is raw-fresh and carries a content key, against a claims file the hash refuses
    review.write_text(yaml.safe_dump({**yaml.safe_load(review.read_text()), "claims_sha256": hashlib.sha256(raw).hexdigest()}, sort_keys=False))

    def refuse(_raw: bytes) -> str:
        raise claims_hash.ClaimsHashError("cannot hash")

    import a4b.reviews as reviews_mod

    reviews_mod.claims_content_sha256 = refuse
    try:
        problems = reviews.check_review(repo / FOLDER, review, contributor_id=ALICE["id"])
        invalid: list[dict[str, str]] = []
        reviews.review_tally(repo / "papers", invalid_reviews=invalid)
        with pytest.raises(reviews.ReviewError) as caught:
            reviews.review_tally(repo / "papers")
    finally:
        reviews_mod.claims_content_sha256 = original
    assert any("cannot be checked" in p for p in problems)
    assert len(invalid) == 1 and not isinstance(caught.value, claims_hash.ClaimsHashError)
    assert doc


def test_pyyaml_is_pinned_below_the_next_major() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert '"PyYAML>=6.0,<7"' in text
