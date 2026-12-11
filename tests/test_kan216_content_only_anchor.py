"""KAN-216: a review with a content hash is judged against a claims version by that content hash and never by the raw
hash it carries, also after an owner step (a folder move, a delete and restore) gives it a later add commit."""

from __future__ import annotations

import hashlib
import importlib.util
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

from a4b import claims_hash, reviews  # noqa: E402
from a4b import site as site_mod  # noqa: E402
from test_kan199_data_gate import FOLDER, PMCID, _git  # noqa: E402
from test_kan216_content_only_tally import (  # noqa: E402,F401
    ALICE,
    BOB,
    CAROL,
    EDITS,
    _comment_edit,
    _conflicts_review_bytes,
    _land,
    _main_repo,
    _old_content_hash,
    _own_edit,
    _real_stage,
    _reorder,
    _through_gate,
    _value_edit,
    no_hint_left_over,
    switches_on_and_no_network,
)

MOVED = f"papers/moved00/{PMCID}"


def _content_edit(repo: Path, n: int, folder: str = FOLDER) -> bytes:
    path = repo / folder / "claims.yaml"
    path.write_bytes(path.read_bytes() + f"reworded_{n}: {n}\n".encode())
    _git(repo, "add", str(path))
    _git(repo, "commit", "-qm", "Own claims edit")
    return path.read_bytes()


def _scan(repo: Path, folder: str = FOLDER) -> dict[str, Any]:
    scan = site_mod.review_and_rerun_tallies(repo / "papers", [{"dir": str(repo / folder)}],
                                             only_dirs={(repo / folder).resolve()})
    unscored: list[dict[str, str]] = list(scan["unscored_reviews"])
    agree = reviews.contributor_claim_agreement(repo / "papers", stale_reviews=unscored, only_dirs=scan["keep"],
                                                invalid_reviews=scan["invalid_reviews"], history_cache=scan["history"])
    return {"tally": scan["reviews"], "agree": agree, "invalid": scan["invalid_reviews"], "unscored": unscored}


def _strip(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k != "login"}


def _judged_bytes(repo: Path, user: dict[str, Any], folder: str = FOLDER) -> bytes | None:
    """The claims.yaml bytes the tally judges `user`'s review against (None when no version is found)."""
    paper = repo / folder
    cur = (paper / "claims.yaml").read_bytes()
    doc = yaml.safe_load((paper / "reviews" / f"{user['login']}.yaml").read_bytes())
    key = reviews._review_key(doc)
    if reviews._key_is_current(key, cur):
        return cur
    hit = reviews._FolderHistory(paper, reviews._stale_reviews(paper, cur)).get(key)
    return None if hit is None else hit[0]


_LEGACY_CLAIMS_HASH_SRC = (
    '"""The content hash of a claims.yaml: sha256 of the canonical form of its parsed value.\n'
    '\n'
    'Comments, whitespace, quoting and mapping key order do not change it; types, values and list order do. It decides when a\n'
    'review of the claims is out of date. The merge gate (scripts/ci_paper_gate.py) keeps its own copy, and a test holds the\n'
    'two equal. This module imports only PyYAML so that the desk feed can use it."""\n'
    '\n'
    'from __future__ import annotations\n'
    '\n'
    'import datetime\n'
    'import hashlib\n'
    'import json\n'
    'from typing import Any\n'
    '\n'
    'import yaml\n'
    '\n'
    'from a4b.yaml_bounds import BoundedSafeLoader\n'
    '\n'
    '\n'
    'class ClaimsHashError(ValueError):\n'
    '    """The claims.yaml bytes do not parse to a value that can be hashed."""\n'
    '\n'
    '\n'
    'def _canonical(obj: Any) -> str:\n'
    '    """A deterministic text for a parsed YAML value: types are kept apart (1, 1.0, "1" and true all differ), mapping keys\n'
    '    are sorted, and list order counts."""\n'
    '    if obj is None:\n'
    '        return "n"\n'
    '    if isinstance(obj, bool):\n'
    '        return f"b{int(obj)}"\n'
    '    if isinstance(obj, int):\n'
    '        return f"i{obj:x}"\n'
    '    if isinstance(obj, float):\n'
    '        return f"f{obj!r}"\n'
    '    if isinstance(obj, str):\n'
    '        return "s" + json.dumps(obj, ensure_ascii=True)\n'
    '    if isinstance(obj, (datetime.datetime, datetime.date)):\n'
    '        return f"t{type(obj).__name__}:{obj.isoformat()}"\n'
    '    if isinstance(obj, bytes):\n'
    '        return "x" + obj.hex()\n'
    '    if isinstance(obj, (list, tuple)):\n'
    '        return "[" + ",".join(_canonical(v) for v in obj) + "]"\n'
    '    if isinstance(obj, (set, frozenset)):\n'
    '        return "<" + ",".join(sorted(_canonical(v) for v in obj)) + ">"\n'
    '    if isinstance(obj, dict):\n'
    '        return "{" + ",".join(sorted(f"{_canonical(k)}:{_canonical(v)}" for k, v in obj.items())) + "}"\n'
    '    raise ClaimsHashError(f"cannot canonicalise a {type(obj).__name__}")\n'
    '\n'
    '\n'
    'def claims_content_sha256(raw: bytes) -> str:\n'
    '    """The content hash of claims.yaml bytes. Raises ClaimsHashError when they do not parse."""\n'
    '    try:\n'
    '        doc = yaml.load(raw.decode("utf-8"), Loader=BoundedSafeLoader)\n'
    '        return hashlib.sha256(_canonical(doc).encode("utf-8")).hexdigest()\n'
    '    except ClaimsHashError:\n'
    '        raise\n'
    '    except Exception as exc:\n'
    '        raise ClaimsHashError(f"claims.yaml cannot be parsed for its content hash: {type(exc).__name__}: {exc}") from exc\n'
)


def _legacy_hash_module() -> Any:
    """a4b.claims_hash exactly as it was before the claims were sorted."""
    spec = importlib.util.spec_from_loader("legacy_claims_hash", loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec(compile(_LEGACY_CLAIMS_HASH_SRC, "legacy_claims_hash.py", "exec"), mod.__dict__)  # noqa: S102
    return mod


def _bob_predicts_x(repo: Path, pulls: dict[str, Any], tmp_path: Path, edit: Any = _value_edit) -> tuple[bytes, bytes]:
    """BOB reviews V0 but sets claims_sha256 = sha256(X), X being the author's open edit; it lands, and so does an honest
    review by CAROL. Then X lands. Returns (V0, X)."""
    v0 = (repo / FOLDER / "claims.yaml").read_bytes()
    x = edit(v0)
    raw = _conflicts_review_bytes(repo / FOLDER, BOB).replace(
        hashlib.sha256(v0).hexdigest().encode(), hashlib.sha256(x).hexdigest().encode())
    assert _through_gate(tmp_path, repo, pulls, BOB, raw, 40).get("merged") == "true"
    _land(repo, pulls, BOB, raw)
    _land(repo, pulls, CAROL, _conflicts_review_bytes(repo / FOLDER, CAROL))
    _own_edit(repo, lambda _raw: x)
    assert claims_hash.claims_content_sha256(x) != claims_hash.claims_content_sha256(v0)
    return v0, x


def _move(repo: Path) -> None:
    (repo / "papers" / "moved00").mkdir()
    _git(repo, "mv", FOLDER, MOVED)
    _git(repo, "commit", "-qm", "Owner moves the paper folder")


def _delete_and_restore(repo: Path) -> None:
    for user in (BOB, CAROL):
        path = repo / FOLDER / "reviews" / f"{user['login']}.yaml"
        keep = path.read_bytes()
        _git(repo, "rm", "-q", str(path))
        _git(repo, "commit", "-qm", "Delete review")
        path.write_bytes(keep)
        _git(repo, "add", str(path))
        _git(repo, "commit", "-qm", "Restore review")


def _add_claim(raw: bytes) -> bytes:
    doc = yaml.safe_load(raw)
    new = yaml.safe_load(yaml.safe_dump(doc["claims"][0]))
    new["claim_id"] = f"{PMCID}.c{len(doc['claims']) + 1:02d}"
    doc["claims"].append(new)
    return yaml.safe_dump(doc, sort_keys=False).encode()


# ------------------------------------------------------------------ an in-flight review across a value edit and the history window


@pytest.mark.parametrize("kind", ["comment", "reorder"])
def test_an_in_flight_review_stays_tallied_through_a_value_edit_and_more_than_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    bob = _conflicts_review_bytes(repo / FOLDER, BOB)
    v1 = _comment_edit(repo, 0) if kind == "comment" else _own_edit(repo, _reorder)
    assert _through_gate(tmp_path, repo, pulls, BOB, bob, 40).get("merged") == "true"
    _land(repo, pulls, BOB, bob)
    carol = _conflicts_review_bytes(repo / FOLDER, CAROL)
    assert _through_gate(tmp_path, repo, pulls, CAROL, carol, 41).get("merged") == "true"
    _land(repo, pulls, CAROL, carol)
    before = _scan(repo)
    conflicts = before["agree"][ALICE["login"]]["conflicts"]
    assert conflicts >= 20
    _own_edit(repo, _value_edit)
    for n in range(1, EDITS + 1):
        (_content_edit if n % 2 else _comment_edit)(repo, n)
    after = _scan(repo)
    assert set(after["tally"]) == {BOB["login"], CAROL["login"]}
    assert _strip(after["tally"][BOB["login"]]) == _strip(after["tally"][CAROL["login"]]) == _strip(before["tally"][BOB["login"]])
    assert after["agree"][ALICE["login"]]["conflicts"] == conflicts
    assert after["unscored"] == [] and after["invalid"] == []
    assert _judged_bytes(repo, BOB) == v1


# ------------------------------------------------------------------ a raw hash cannot pick a version after an owner step


def test_the_predicted_raw_hash_does_not_pick_x_with_one_add_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    v0, _ = _bob_predicts_x(repo, pulls, tmp_path)
    assert _judged_bytes(repo, BOB) == v0
    for n in range(EDITS):
        _content_edit(repo, n)
    assert _judged_bytes(repo, BOB) == v0 and _judged_bytes(repo, CAROL) == v0


@pytest.mark.parametrize("step", ["move", "restore"])
def test_an_owner_step_does_not_let_the_predicted_raw_hash_pick_x(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    v0, _ = _bob_predicts_x(repo, pulls, tmp_path)
    folder = FOLDER
    if step == "move":
        _move(repo)
        folder = MOVED
    else:
        _delete_and_restore(repo)
    for n in range(EDITS):
        _content_edit(repo, n, folder)
    assert _judged_bytes(repo, BOB, folder) == v0 and _judged_bytes(repo, CAROL, folder) == v0
    scan = _scan(repo, folder)
    assert set(scan["tally"]) == {BOB["login"], CAROL["login"]} and scan["invalid"] == [] and scan["unscored"] == []
    assert scan["agree"][ALICE["login"]]["conflicts"] == 20


def test_when_x_changes_the_sample_the_move_keeps_bob_tallied_and_in_the_agreement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _real_stage(monkeypatch, repo)
    v0, _ = _bob_predicts_x(repo, pulls, tmp_path, edit=_add_claim)
    before = _scan(repo)
    assert _judged_bytes(repo, BOB) == v0 and set(before["tally"]) == {BOB["login"], CAROL["login"]}
    _move(repo)
    after = _scan(repo, MOVED)
    assert _judged_bytes(repo, BOB, MOVED) == v0
    assert set(after["tally"]) == {BOB["login"], CAROL["login"]} and after["invalid"] == []
    assert after["tally"] == before["tally"]
    assert after["agree"][ALICE["login"]]["conflicts"] == before["agree"][ALICE["login"]]["conflicts"] == 20


# ------------------------------------------------------------------ the rule before the claim sort


@pytest.mark.slow
def test_the_unsorted_content_hash_equals_the_one_the_gate_used_before_the_claim_sort() -> None:
    legacy = _legacy_hash_module()
    listing = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "log", "--raw", "--no-abbrev", "--format=", "--", "papers", "tests", "examples"],
        capture_output=True, text=True, check=True).stdout
    blobs = sorted({line.split()[3] for line in listing.splitlines()
                    if line.endswith("claims.yaml") and set(line.split()[3]) != {"0"}})
    samples: list[bytes] = [b"claims: []\n", b"a: 1\nclaims: [{claim_id: b}, {claim_id: a}]\n",
                            b"claims: [{claim_id: 2}, {claim_id: x}, 3]\n"]
    for blob in blobs[:300]:
        samples.append(subprocess.run(["git", "-C", str(REPO_ROOT), "cat-file", "blob", blob], capture_output=True, check=True).stdout)
    for raw in samples:
        try:
            want = legacy.claims_content_sha256(raw)
        except legacy.ClaimsHashError:
            with pytest.raises(claims_hash.ClaimsHashError):
                claims_hash.claims_content_sha256(raw, sort=False)
            continue
        assert claims_hash.claims_content_sha256(raw, sort=False) == want


def test_a_pre_sort_review_added_by_an_owner_push_with_other_claims_is_found_in_the_window(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    path = repo / FOLDER / "claims.yaml"
    path.write_bytes(_reorder(path.read_bytes()))
    _git(repo, "commit", "-aqm", "claims in descending id order")
    raw = path.read_bytes()
    assert _old_content_hash(raw) != claims_hash.claims_content_sha256(raw)
    doc = yaml.safe_load(_conflicts_review_bytes(repo / FOLDER, BOB))
    doc["claims_sha256"] = hashlib.sha256(raw).hexdigest()
    doc["claims_content_sha256"] = _old_content_hash(raw)
    review = yaml.safe_dump(doc, sort_keys=False).encode()
    _own_edit(repo, _value_edit)
    target = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(review)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Owner adds a pre-sort review after an edit")
    stale: list[dict[str, str]] = []
    invalid: list[dict[str, str]] = []
    assert BOB["login"] in reviews.review_tally(repo / "papers", stale_reviews=stale, invalid_reviews=invalid)
    assert stale == [] and invalid == []


def test_a_pre_sort_review_made_before_an_own_comment_edit_stays_tallied_after_a_value_edit(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    path = repo / FOLDER / "claims.yaml"
    path.write_bytes(_reorder(path.read_bytes()))
    _git(repo, "commit", "-aqm", "claims in descending id order")
    v0 = path.read_bytes()
    assert _old_content_hash(v0) != claims_hash.claims_content_sha256(v0)
    doc = yaml.safe_load(_conflicts_review_bytes(repo / FOLDER, BOB))
    doc["claims_sha256"] = hashlib.sha256(v0).hexdigest()
    doc["claims_content_sha256"] = _old_content_hash(v0)
    review = yaml.safe_dump(doc, sort_keys=False).encode()
    v1 = _comment_edit(repo, 0)
    assert hashlib.sha256(v1).hexdigest() != hashlib.sha256(v0).hexdigest()
    _land(repo, pulls, BOB, review)
    before = reviews.review_tally(repo / "papers")
    assert BOB["login"] in before
    _own_edit(repo, _value_edit)
    for n in range(EDITS):
        _content_edit(repo, n)
    stale: list[dict[str, str]] = []
    invalid: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale, invalid_reviews=invalid) == before
    assert stale == [] and invalid == []
