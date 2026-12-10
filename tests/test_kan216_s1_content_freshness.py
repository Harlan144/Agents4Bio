"""KAN-216 S1: only a change to the parsed content of claims.yaml frees review slots, in the gate and in the desk."""

from __future__ import annotations

import copy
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
from test_kan199_data_gate import FOLDER, PMCID, _git  # noqa: E402
from test_kan216_gate_reviews import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    DAVE,
    EVE,
    FRANK,
    _check,
    _claims_bytes,
    _land_conflicts_review,
    _main_repo,
    _merge,
    _merge_review_to_main,
    _open_review_pr,
    _review_bytes,
    _summary,
    switches_on_and_no_network,
)

NAMES = ["bob-reviewer", "carol-reviewer"]


def _doc(raw: bytes) -> dict[str, Any]:
    return yaml.safe_load(raw)


def _dump(doc: Any, **kw: Any) -> bytes:
    return yaml.safe_dump(doc, **kw).encode("utf-8")


def _comment(raw: bytes) -> bytes:
    return b"# a note from the author\n" + raw + b"# trailing note\n"


def _whitespace(raw: bytes) -> bytes:
    return raw.replace(b"\n", b"  \n", 3) + b"\n\n   \n"


def _reformatted(raw: bytes) -> bytes:
    return _dump(_doc(raw), default_flow_style=True, width=60)


def _quoted(raw: bytes) -> bytes:
    return _dump(_doc(raw), default_style='"', sort_keys=False)


def _key_reordered(raw: bytes) -> bytes:
    return _dump(_doc(raw), sort_keys=True)


def _value_changed(raw: bytes) -> bytes:
    doc = _doc(raw)
    doc["claims"][0]["direction"] = "increase" if doc["claims"][0]["direction"] == "decrease" else "decrease"
    return _dump(doc, sort_keys=False)


def _list_reordered(raw: bytes) -> bytes:
    doc = _doc(raw)
    doc["claims"].reverse()
    return _dump(doc, sort_keys=False)


def _claim_added(raw: bytes) -> bytes:
    doc = _doc(raw)
    doc["claims"].append({**copy.deepcopy(doc["claims"][0]), "claim_id": f"{PMCID}.c99"})
    return _dump(doc, sort_keys=False)


def _type_changed(raw: bytes) -> bytes:
    doc = _doc(raw)
    doc["schema_version"] = 0.3
    return _dump(doc, sort_keys=False)


def _extra_key(raw: bytes) -> bytes:
    return raw + b"reworded: true\n"


# (edit, whether it changes the content)
CASES = {
    "comment": (_comment, False),
    "whitespace": (_whitespace, False),
    "flow style": (_reformatted, False),
    "quoting": (_quoted, False),
    "key reorder": (_key_reordered, False),
    "value change": (_value_changed, True),
    "claim order": (_list_reordered, False),
    "claim added": (_claim_added, True),
    "string to number": (_type_changed, True),
    "new top-level key": (_extra_key, True),
}


def _edit_main(repo: Path, edit: Any) -> bytes:
    path = repo / FOLDER / "claims.yaml"
    path.write_bytes(edit(path.read_bytes()))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Edit claims")
    return path.read_bytes()


@pytest.mark.parametrize("name", sorted(CASES))
def test_gate_and_desk_agree_on_every_edit_and_only_content_changes_free_the_slots(tmp_path: Path, name: str) -> None:
    edit, changes = CASES[name]
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    before = (repo / FOLDER / "claims.yaml").read_bytes()
    after = _edit_main(repo, edit)
    assert after != before
    assert (gate.claims_content_sha256(before) != gate.claims_content_sha256(after)) is changes
    assert gate.claims_content_sha256(after) == claims_hash.claims_content_sha256(after) == reviews.claims_content_sha256(after)
    expected = 0 if changes else 2
    assert gate._fresh_review_count(repo / FOLDER) == expected
    assert len(desk_feed._fresh_names(repo / FOLDER, NAMES, after)) == expected
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE)
    if changes:
        out = _check(api, repo, remote, head)
        assert out is not None and out["verdict"] == "merge", _summary(out)
    else:
        summary = _summary(_check(api, repo, remote, head))
        assert summary["verdict"] == "fail" and any("slots" in r for r in summary["reasons"]), summary
        with pytest.raises(gate.GateError, match="slots"):
            _merge(api, repo, remote, head)


def test_comment_edits_cannot_cycle_the_slots_the_round_three_author_attack(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _land_conflicts_review(repo, pulls, CAROL)
    before = reviews.contributor_claim_agreement(repo / "papers")[ALICE["login"]]
    for n in range(3):
        _edit_main(repo, _comment)
        assert gate._fresh_review_count(repo / FOLDER) == 2
        api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE, number=80 + n)
        summary = _summary(_check(api, repo, remote, head, number=80 + n))
        assert summary["verdict"] == "fail" and any("slots" in r for r in summary["reasons"]), summary
    assert reviews.contributor_claim_agreement(repo / "papers")[ALICE["login"]] == before
    assert len(list((repo / FOLDER / "reviews").glob("*.yaml"))) == 2


def test_comment_edits_cannot_reach_the_cap_the_round_four_attack(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    users = [{"login": f"rev-{i:02d}", "id": 7100 + i} for i in range(4)]
    _merge_review_to_main(repo, pulls, users[0])
    _merge_review_to_main(repo, pulls, users[1])
    for user in users[2:]:
        _edit_main(repo, _comment)
        api, remote, head = _open_review_pr(tmp_path / user["login"], repo, pulls, user)
        summary = _summary(_check(api, repo, remote, head))
        assert summary["verdict"] == "fail" and any("slots" in r for r in summary["reasons"]), summary
    assert len(list((repo / FOLDER / "reviews").glob("*.yaml"))) == 2


def test_a_forged_content_hash_is_refused_at_check_and_at_merge(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    wrong = gate.claims_content_sha256(_value_changed((repo / FOLDER / "claims.yaml").read_bytes()))
    for n, forged in enumerate((wrong, "0" * 64, "not-a-hash"), start=60):
        raw = _review_bytes(repo / FOLDER, BOB, claims_content_sha256=forged)
        api, remote, head = _open_review_pr(tmp_path / str(n), repo, pulls, BOB, number=n, raw=raw)
        summary = _summary(_check(api, repo, remote, head, number=n))
        assert summary["verdict"] == "fail" and any("claims_content_sha256" in r for r in summary["reasons"]), summary
        with pytest.raises(gate.GateError, match="claims_content_sha256"):
            _merge(api, repo, remote, head, number=n)


def test_a_review_without_the_content_hash_is_refused_at_check_and_at_merge(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    doc = _doc(_review_bytes(repo / FOLDER, BOB))
    del doc["claims_content_sha256"]
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=_dump(doc, sort_keys=False))
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail" and any("claims_content_sha256" in r for r in summary["reasons"]), summary
    with pytest.raises(gate.GateError, match="claims_content_sha256"):
        _merge(api, repo, remote, head)


def test_a_content_hash_of_an_older_version_is_refused_after_a_content_edit(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = _review_bytes(repo / FOLDER, BOB)
    _edit_main(repo, _value_changed)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail" and any("claims_content_sha256" in r or "claims_sha256" in r for r in summary["reasons"])


def test_a_review_filed_after_a_comment_edit_is_still_accepted_with_both_hashes_of_the_new_bytes(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _edit_main(repo, _comment)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)


def _put_review(repo: Path, name: str, text: str) -> None:
    path = repo / FOLDER / "reviews" / f"{name}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")


LEGACY_CASES = {
    "legacy raw match": (lambda raw: f"claims_sha256: '{hashlib.sha256(raw).hexdigest()}'\n", True),
    "legacy raw mismatch": (lambda raw: f"claims_sha256: '{'a' * 64}'\n", False),
    "legacy no hash": (lambda raw: "paper_id: PMC1\n", True),
    "content match": (lambda raw: f"claims_content_sha256: '{claims_hash.claims_content_sha256(raw)}'\n", True),
    "content mismatch": (lambda raw: f"claims_content_sha256: '{'a' * 64}'\n", False),
    "content mismatch beats a raw match": (
        lambda raw: f"claims_sha256: '{hashlib.sha256(raw).hexdigest()}'\nclaims_content_sha256: '{'a' * 64}'\n", False),
    "content match beats a raw mismatch": (
        lambda raw: f"claims_sha256: '{'a' * 64}'\nclaims_content_sha256: '{claims_hash.claims_content_sha256(raw)}'\n", True),
    "content not hex": (lambda raw: "claims_content_sha256: nonsense\n", True),
    "content not a string": (lambda raw: "claims_content_sha256: 12\n", True),
    "content empty": (lambda raw: "claims_content_sha256:\n", True),
}


@pytest.mark.parametrize("name", sorted(LEGACY_CASES))
def test_gate_and_desk_read_every_shape_of_review_file_the_same_way(tmp_path: Path, name: str) -> None:
    make, fresh = LEGACY_CASES[name]
    repo, _ = _main_repo(tmp_path)
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    _put_review(repo, "bob-reviewer", make(raw))
    assert gate._fresh_review_count(repo / FOLDER) == int(fresh)
    assert desk_feed._fresh_names(repo / FOLDER, ["bob-reviewer"], raw) == (["bob-reviewer"] if fresh else [])


def test_an_unparseable_claims_file_never_frees_a_slot_in_the_gate_and_stops_the_desk_row(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    broken = b"claims: [unclosed\n"
    (repo / FOLDER / "claims.yaml").write_bytes(broken)
    assert gate._fresh_review_count(repo / FOLDER) == 2
    with pytest.raises(claims_hash.ClaimsHashError):
        desk_feed._fresh_names(repo / FOLDER, NAMES, broken)


def test_the_gate_and_the_package_hash_alike() -> None:
    samples = [
        b"a: 1\nb: [1, 2]\n", b"b: [1, 2]\na: 1\n", b"a: '1'\n", b"a: 1.0\n", b"a: 2026-12-06\n", b"a: '2026-12-06'\n",
        b"a: null\n", b"a: ~\n", b"{}\n", b"- 1\n- 2\n", b"- 2\n- 1\n", b"a: !!binary aGk=\n", b"a: !!set {x, y}\n",
        b"a: [true, false]\n", b"a: 2026-12-06 10:00:00\n", b"a: 0x" + b"f" * 62 + b"\n", b"a: -0x" + b"f" * 61 + b"\n",
        b"a: 0" + b"7" * 63 + b"\n", b"a: 0b" + b"1" * 62 + b"\n", b"a: -0x1f\n", b"a: 190:20:30\n", b"a: [0, -1, true, false, 1]\n",
        b"a: " + b":".join([b"59"] * 21) + b"\n", b"a: 1e3\n", b"1: x\n'1': y\n", b"a: caf\xc3\xa9\n",
    ]
    for raw in samples:
        assert gate.claims_content_sha256(raw) == claims_hash.claims_content_sha256(raw), raw
    assert gate.claims_content_sha256(b"a: 1\nb: 2\n") == gate.claims_content_sha256(b"b: 2   # c\na: 1\n")
    assert len({gate.claims_content_sha256(s) for s in (b"a: 1\n", b"a: '1'\n", b"a: 1.0\n", b"a: true\n")}) == 4
    for raw in (b"a: *x\n", b"a: [unclosed\n", b"\xff\xfe", b"a: 0x" + b"f" * 5000 + b"\n", b"a: " + b":".join([b"59"] * 2500) + b"\n",
                b"a: " + b"[" * 13 + b"]" * 13 + b"\n", b"a: !!pairs [" * 1 + b"{k: " * 161 + b"1" + b"}" * 161 + b"]\n"):
        with pytest.raises(gate.GateError):
            gate.claims_content_sha256(raw)
        with pytest.raises(claims_hash.ClaimsHashError):
            claims_hash.claims_content_sha256(raw)


def test_the_review_template_writes_both_hashes_and_check_review_reads_them(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    doc = _doc(_review_bytes(repo / FOLDER, BOB))
    assert doc["claims_sha256"] == hashlib.sha256(raw).hexdigest()
    assert doc["claims_content_sha256"] == claims_hash.claims_content_sha256(raw)
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_dump(doc, sort_keys=False))
    assert reviews.check_review(repo / FOLDER, path, contributor_id=ALICE["id"]) == []
    doc["claims_content_sha256"] = "a" * 64
    path.write_bytes(_dump(doc, sort_keys=False))
    assert any("claims_content_sha256" in p for p in reviews.check_review(repo / FOLDER, path, contributor_id=ALICE["id"]))


# ------------------------------------------------------------------ the desk's reopen date counts content edits only

GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "none", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "none", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _commit_at(repo: Path, when: int, message: str) -> None:
    env = {**GIT_ENV, "GIT_COMMITTER_DATE": f"{when} +0000", "GIT_AUTHOR_DATE": f"{when} +0000"}
    subprocess.run(["git", "add", "-A", "papers"], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=repo, env=env, check=True, capture_output=True)


def test_claims_times_lists_the_add_and_the_content_edits_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    folder = repo / "papers" / "PMC1" / "PMC1"
    folder.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=GIT_ENV, check=True)
    monkeypatch.chdir(repo)
    base = _claims_bytes()
    steps = [
        (1_700_000_000, base),
        (1_700_000_100, _comment(base)),
        (1_700_000_200, _key_reordered(base)),
        (1_700_000_300, _whitespace(base)),
        (1_700_000_400, _value_changed(base)),
        (1_700_000_500, _comment(_value_changed(base))),
        (1_700_000_600, _value_changed(_value_changed(base))),
        (1_700_000_700, b"claims: [unclosed\n"),
        (1_700_000_800, b"claims: [unclosed  # c\n"),
    ]
    for when, raw in steps:
        (folder / "claims.yaml").write_bytes(raw)
        _commit_at(repo, when, "step")
    assert desk_feed.claims_times(repo / "papers") == {
        "PMC1": [1_700_000_000, 1_700_000_400, 1_700_000_600, 1_700_000_700, 1_700_000_800]}


def test_a_comment_only_edit_does_not_move_the_desk_reopen_date_but_a_content_edit_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    folder = repo / "papers" / "PMC1" / "PMC1"
    (folder / "reviews").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, env=GIT_ENV, check=True)
    monkeypatch.chdir(repo)
    base = _claims_bytes()
    (folder / "paper.yaml").write_text(yaml.safe_dump({"paper_id": "PMC1", "access_status": "open_access_reuse", "provenance": {"contributor": "alice", "contributor_id": 7}}))
    (folder / "claims.yaml").write_bytes(base)
    _commit_at(repo, 1_700_000_000, "alice")
    (folder / "reviews" / "cy.yaml").write_text(yaml.safe_dump({
        "claims_sha256": hashlib.sha256(base).hexdigest(), "claims_content_sha256": claims_hash.claims_content_sha256(base)}))
    _commit_at(repo, 1_700_100_000, "cy")
    (folder / "claims.yaml").write_bytes(_comment(base))
    _commit_at(repo, 1_700_200_000, "alice")
    monkeypatch.setattr(desk_feed, "review_sampled", lambda *a: True)
    resolve = lambda c: desk_feed.PrAuthor(1 if "alice" in subprocess.run(
        ["git", "log", "-1", "--format=%s", c], cwd=repo, env=GIT_ENV, capture_output=True, text=True).stdout else 2, None, "NONE")
    rows, _ = desk_feed.review_tasks(repo / "papers", resolve=resolve)
    row = rows[("PMC1", "review")]
    assert row["slots"] == 1 and row["merged_at"] == 1_700_000_000
    (folder / "claims.yaml").write_bytes(_value_changed(base))
    _commit_at(repo, 1_700_300_000, "alice")
    rows, _ = desk_feed.review_tasks(repo / "papers", resolve=resolve)
    row = rows[("PMC1", "review")]
    assert row["slots"] == 2 and row["merged_at"] == 1_700_300_000


# ------------------------------------------------------------------ the merge job has no PyYAML and takes the checked hash


@pytest.fixture(autouse=True)
def no_checked_claims_left_over():
    gate.set_checked_claims(None)
    yield
    gate.set_checked_claims(None)


def _no_yaml(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "yaml", None)


def test_the_check_output_carries_the_raw_and_content_hash_of_the_claims(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = (repo / FOLDER / "claims.yaml").read_bytes()
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    out = _check(api, repo, remote, head)
    assert out is not None and out["claims_hash"] == f"{hashlib.sha256(raw).hexdigest()}:{gate.claims_content_sha256(raw)}"
    assert gate.validate_output_token("claims_hash", out["claims_hash"]) == out["claims_hash"]
    for bad in ("x", "a" * 64, f"{'a' * 64}:{'b' * 63}"):
        with pytest.raises(gate.GateError):
            gate.validate_output_token("claims_hash", bad)
    assert gate.validate_output_token("claims_hash", "") == ""


def test_merge_without_pyyaml_uses_the_checked_hash_and_merges_after_a_content_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    _edit_main(repo, _value_changed)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    gate.set_checked_claims(out["claims_hash"])
    _no_yaml(monkeypatch)
    assert _merge(api, repo, remote, head)["merged"] == "true"


def test_merge_without_pyyaml_refuses_when_the_slots_fill_after_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    gate.set_checked_claims(out["claims_hash"])
    _no_yaml(monkeypatch)
    with pytest.raises(gate.GateError):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_merge_without_pyyaml_and_without_the_checked_hash_refuses_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    assert _check(api, repo, remote, head)["verdict"] == "merge"  # type: ignore[index]
    _no_yaml(monkeypatch)
    with pytest.raises(gate.GateError, match="claims_content_sha256"):
        _merge(api, repo, remote, head)


def test_a_checked_hash_applies_only_to_the_bytes_it_names(tmp_path: Path) -> None:
    gate.set_checked_claims(f"{'a' * 64}:{'b' * 64}")
    assert gate._main_content_sha(b"a: 1\n") == gate.claims_content_sha256(b"a: 1\n")
    raw = b"a: 1\n"
    gate.set_checked_claims(f"{hashlib.sha256(raw).hexdigest()}:{'c' * 64}")
    assert gate._main_content_sha(raw) == "c" * 64
    with pytest.raises(gate.GateError):
        gate.set_checked_claims("not-a-hash")


def test_a_forged_content_hash_is_refused_at_merge_even_without_pyyaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    good_api, good_remote, good_head = _open_review_pr(tmp_path / "g", repo, pulls, BOB)
    out = _check(good_api, repo, good_remote, good_head)
    assert out is not None
    forged = _review_bytes(repo / FOLDER, BOB, claims_content_sha256="d" * 64)
    api, remote, head = _open_review_pr(tmp_path / "f", repo, pulls, BOB, number=61, raw=forged)
    gate.set_checked_claims(out["claims_hash"])
    _no_yaml(monkeypatch)
    with pytest.raises(gate.GateError, match="claims_content_sha256"):
        _merge(api, repo, remote, head, number=61)
