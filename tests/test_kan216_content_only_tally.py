"""KAN-216: the review tally finds a review's claims version by the content hash the gate enforces, so a review made
before an own comment edit or reorder is never erased from the tally by later edits."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
from a4b import claims_hash, reviews  # noqa: E402
from a4b import site as site_mod  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, SHARD, _git  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    _conflicts_review_bytes,
    _main_repo,
    _merge,
    _open_review_pr,
    _stub_real_stage,
    _summary,
    _tolerant_export,
    switches_on_and_no_network,
)

EDITS = reviews.MAX_HISTORY_VERSIONS + 5


@pytest.fixture(autouse=True)
def no_hint_left_over():
    gate.set_checked_claims(None)
    yield
    gate.set_checked_claims(None)


def _real_stage(monkeypatch: pytest.MonkeyPatch, repo: Path) -> None:
    """The real _stage_and_check_entry, with the real review tallies in its export dry run and a passing check-paper."""
    seen = _stub_real_stage(monkeypatch, repo)
    monkeypatch.setattr(site_mod, "export_site_data", _tolerant_export(seen))
    inner = gate.subprocess.run

    def run(cmd: list[str], **kw: Any) -> Any:
        if "check-paper" in cmd:
            out = {"result": "passed", "text_source": "fetched", "identity": "checked against the article's own identifiers",
                   "licence": "checked against Europe PMC"}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out), stderr="")
        return inner(cmd, **kw)

    monkeypatch.setattr(gate.subprocess, "run", run)


def _own_edit(repo: Path, edit: Any) -> bytes:
    path = repo / FOLDER / "claims.yaml"
    path.write_bytes(edit(path.read_bytes()))
    _git(repo, "add", str(path))
    _git(repo, "commit", "-qm", "Own claims edit")
    return path.read_bytes()


def _comment_edit(repo: Path, n: int) -> bytes:
    return _own_edit(repo, lambda raw: raw + f"# own edit {n}\n".encode())


def _reorder(raw: bytes) -> bytes:
    doc = yaml.safe_load(raw)
    doc["claims"].reverse()
    return yaml.safe_dump(doc, sort_keys=False).encode()


def _value_edit(raw: bytes) -> bytes:
    doc = yaml.safe_load(raw)
    doc["claims"][0]["direction"] = "increase" if doc["claims"][0]["direction"] == "decrease" else "decrease"
    return yaml.safe_dump(doc, sort_keys=False).encode()


def _land(repo: Path, pulls: dict[str, Any], user: dict[str, Any], raw: bytes) -> None:
    """The commit the gate's merge makes: the review file added on top of main as it is now."""
    path = repo / FOLDER / "reviews" / f"{user['login'].lower()}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    _git(repo, "add", str(path))
    _git(repo, "commit", "-qm", f"Add claim review by {user['login']}")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 9, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": user}]


def _through_gate(tmp: Path, repo: Path, pulls: dict[str, Any], user: dict[str, Any], raw: bytes, number: int) -> dict[str, Any]:
    """run_check (real stage) and run_merge on a review PR: the summary, plus `merged` when it merged."""
    api, remote, head = _open_review_pr(tmp / f"pr{number}", repo, pulls, user, raw=raw, number=number)
    out = gate.run_check(api, repo, number, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    if summary["verdict"] == "merge":
        summary["merged"] = _merge(api, repo, remote, head, number=number)["merged"]
    return summary


def _scan(repo: Path) -> dict[str, Any]:
    """What the site export computes: the tally, the author's agreement row, and the named exclusions."""
    entries = [{"dir": str(repo / FOLDER)}]
    scan = site_mod.review_and_rerun_tallies(repo / "papers", entries, only_dirs={(repo / FOLDER).resolve()})
    unscored: list[dict[str, str]] = list(scan["unscored_reviews"])
    agree = reviews.contributor_claim_agreement(repo / "papers", stale_reviews=unscored, only_dirs=scan["keep"],
                                                invalid_reviews=scan["invalid_reviews"], history_cache=scan["history"])
    return {"tally": scan["reviews"], "agree": agree, "invalid": scan["invalid_reviews"], "unscored": unscored}


def _desk_row(repo: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from a4b import desk_feed

    monkeypatch.chdir(repo)
    monkeypatch.setattr(desk_feed, "review_sampled", lambda *a: True)
    rows, _ = desk_feed.review_tasks(Path("papers"), None, None)
    return rows.get((PMCID, "review"), {})


# ------------------------------------------------------------------ an in-flight review across an own edit stays tallied


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["comment", "reorder"])
def test_a_review_made_before_an_own_edit_is_still_tallied_after_more_than_the_history_window_of_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    bob = _conflicts_review_bytes(repo / FOLDER, BOB)
    if kind == "comment":
        _comment_edit(repo, 0)
    else:
        _own_edit(repo, _reorder)
    assert _through_gate(tmp_path, repo, pulls, BOB, bob, 40).get("merged") == "true"
    _land(repo, pulls, BOB, bob)
    carol = _conflicts_review_bytes(repo / FOLDER, CAROL)
    assert _through_gate(tmp_path, repo, pulls, CAROL, carol, 41).get("merged") == "true"
    _land(repo, pulls, CAROL, carol)
    before = _scan(repo)
    assert set(before["tally"]) == {BOB["login"], CAROL["login"]} and before["unscored"] == [] and before["invalid"] == []
    conflicts = before["agree"][ALICE["login"]]["conflicts"]
    assert conflicts >= 20
    for n in range(1, EDITS + 1):
        _comment_edit(repo, n)
    after = _scan(repo)
    assert after["tally"] == before["tally"] and after["agree"] == before["agree"]
    assert after["unscored"] == [] and after["invalid"] == []
    assert after["agree"][ALICE["login"]]["conflicts"] == conflicts
    assert gate._fresh_review_count(repo / FOLDER) == 2
    assert _desk_row(repo, monkeypatch).get("slots", 0) == 0


def test_the_same_holds_when_the_review_is_the_only_one_of_its_raw_version(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    bob = _conflicts_review_bytes(repo / FOLDER, BOB)
    _comment_edit(repo, 0)
    _land(repo, pulls, BOB, bob)
    before = reviews.review_tally(repo / "papers")
    for n in range(1, EDITS + 1):
        _comment_edit(repo, n)
    stale: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale) == before and stale == []
    assert reviews.contributor_claim_agreement(repo / "papers", stale_reviews=stale)[ALICE["login"]]["conflicts"] >= 10


def test_a_real_content_edit_still_judges_the_review_against_the_version_it_reviewed(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    bob = _conflicts_review_bytes(repo / FOLDER, BOB)
    _own_edit(repo, _value_edit)
    _land(repo, pulls, BOB, bob)
    for n in range(1, EDITS + 1):
        _own_edit(repo, lambda raw, n=n: raw + f"reworded_{n}: {n}\n".encode())
    stale: list[dict[str, str]] = []
    reviews.review_tally(repo / "papers", stale_reviews=stale)
    assert [Path(s["path"]).name for s in stale] == ["bob-reviewer.yaml"]


# ------------------------------------------------------------------ a reviewer cannot pick the version by the raw hash


def test_an_arbitrary_raw_hash_does_not_hide_a_review_whose_content_hash_is_right(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    cur = hashlib.sha256((repo / FOLDER / "claims.yaml").read_bytes()).hexdigest()
    raw = _conflicts_review_bytes(repo / FOLDER, BOB).replace(cur.encode(), b"ab" * 32)
    _land(repo, pulls, BOB, raw)
    for n in range(EDITS):
        _comment_edit(repo, n)
    stale: list[dict[str, str]] = []
    assert BOB["login"] in reviews.review_tally(repo / "papers", stale_reviews=stale) and stale == []


def test_a_raw_hash_of_the_authors_next_bytes_does_not_make_a_review_fresh_or_block_that_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    _land(repo, pulls, CAROL, _conflicts_review_bytes(repo / FOLDER, CAROL))
    cur = (repo / FOLDER / "claims.yaml").read_bytes()
    x = _value_edit(cur)
    raw = _conflicts_review_bytes(repo / FOLDER, BOB).replace(
        hashlib.sha256(cur).hexdigest().encode(), hashlib.sha256(x).hexdigest().encode())
    assert _through_gate(tmp_path, repo, pulls, BOB, raw, 40).get("merged") == "true"
    _land(repo, pulls, BOB, raw)
    cls = gate.FileClassification("edit", PMCID, SHARD, FOLDER, {"claims.yaml": {"filename": f"{FOLDER}/claims.yaml"}})
    blobs = {p.relative_to(repo / FOLDER).as_posix(): p.read_bytes() for p in sorted((repo / FOLDER).rglob("*.yaml"))}
    blobs["claims.yaml"] = x
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert errs == [] and out is not None, errs


def test_a_raw_hash_cannot_pick_a_version_with_other_content_for_a_review_with_a_content_hash(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    v0 = (repo / FOLDER / "claims.yaml").read_bytes()
    _own_edit(repo, _value_edit)
    cur = hashlib.sha256((repo / FOLDER / "claims.yaml").read_bytes()).hexdigest()
    raw = _conflicts_review_bytes(repo / FOLDER, BOB).replace(cur.encode(), hashlib.sha256(v0).hexdigest().encode())
    _land(repo, pulls, BOB, raw)
    stale: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale) != {} and stale == []
    path = repo / FOLDER / "claims.yaml"
    path.write_bytes(path.read_bytes() + b"reworded: 1\n")
    _git(repo, "commit", "-aqm", "content edit")
    key = reviews._review_key(yaml.safe_load(raw))
    assert not reviews._key_is_current(key, v0)
    assert not reviews._key_is_current(key, path.read_bytes())


# ------------------------------------------------------------------ reviews landed before this change


def _old_content_hash(raw: bytes) -> str:
    """The content hash as the gate computed it before claims were sorted by claim_id."""
    return hashlib.sha256(claims_hash._canonical(yaml.safe_load(raw)).encode("utf-8")).hexdigest()


def _main_with_unsorted_ids(tmp_path: Path) -> tuple[Path, dict[str, Any]]:
    repo, pulls = _main_repo(tmp_path)
    path = repo / FOLDER / "claims.yaml"
    path.write_bytes(_reorder(path.read_bytes()))
    _git(repo, "commit", "-aqm", "claims in descending id order")
    raw = path.read_bytes()
    assert _old_content_hash(raw) != claims_hash.claims_content_sha256(raw)
    return repo, pulls


def _legacy_review(repo: Path, user: dict[str, Any]) -> bytes:
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    doc = yaml.safe_load(_conflicts_review_bytes(repo / FOLDER, user))
    doc["claims_sha256"] = hashlib.sha256(raw).hexdigest()
    doc["claims_content_sha256"] = _old_content_hash(raw)
    return yaml.safe_dump(doc, sort_keys=False).encode()


def test_a_review_with_a_content_hash_from_before_the_claim_sort_is_tallied_and_survives_edits(tmp_path: Path) -> None:
    repo, pulls = _main_with_unsorted_ids(tmp_path)
    _land(repo, pulls, BOB, _legacy_review(repo, BOB))
    stale: list[dict[str, str]] = []
    now = reviews.review_tally(repo / "papers", stale_reviews=stale, invalid_reviews=(invalid := []))
    assert BOB["login"] in now and stale == [] and invalid == []
    agree = reviews.contributor_claim_agreement(repo / "papers")[ALICE["login"]]["conflicts"]
    assert agree >= 10
    for n in range(EDITS):
        _comment_edit(repo, n)
    _own_edit(repo, lambda raw: raw + b"reworded: 1\n")
    for n in range(EDITS):
        _comment_edit(repo, 1000 + n)
    assert reviews.review_tally(repo / "papers", stale_reviews=stale, invalid_reviews=invalid) == now
    assert stale == [] and invalid == []
    assert reviews.contributor_claim_agreement(repo / "papers")[ALICE["login"]]["conflicts"] == agree


def test_the_gate_counts_such_a_review_as_stale_for_slots_and_the_desk_agrees(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_with_unsorted_ids(tmp_path)
    _land(repo, pulls, BOB, _legacy_review(repo, BOB))
    assert gate._fresh_review_count(repo / FOLDER) == 0
    row = _desk_row(repo, monkeypatch)
    assert row.get("slots") == 2


# ------------------------------------------------------------------ the same tally on the old raw-hash rule for reviews with no content hash


def test_a_review_without_a_content_hash_is_still_judged_by_its_raw_hash(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    doc = yaml.safe_load(_conflicts_review_bytes(repo / FOLDER, BOB))
    del doc["claims_content_sha256"]
    _land(repo, pulls, BOB, yaml.safe_dump(doc, sort_keys=False).encode())
    for n in range(EDITS):
        _own_edit(repo, lambda raw, n=n: raw + f"reworded_{n}: {n}\n".encode())
    stale: list[dict[str, str]] = []
    assert BOB["login"] in reviews.review_tally(repo / "papers", stale_reviews=stale) and stale == []
    _comment_edit(repo, 0)
    stale = []
    assert BOB["login"] in reviews.review_tally(repo / "papers", stale_reviews=stale) and stale == []


def test_the_fallback_scan_does_not_judge_a_review_against_a_version_its_raw_hash_names_when_the_content_differs(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = _conflicts_review_bytes(repo / FOLDER, BOB)
    for n in range(3):
        v = _own_edit(repo, lambda b, n=n: b + f"reworded_{n}: {n}\n".encode())
        if n == 0:
            first = hashlib.sha256(v).hexdigest()
    cur = hashlib.sha256((repo / FOLDER / "claims.yaml").read_bytes()).hexdigest()
    old = yaml.safe_load(raw)["claims_sha256"]
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw.replace(old.encode(), first.encode()))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Owner adds a review")
    stale: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale) == {}
    assert [Path(s["path"]).name for s in stale] == ["bob-reviewer.yaml"]
    assert cur != first
