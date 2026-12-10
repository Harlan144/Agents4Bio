"""KAN-216: the paper gate auto-merges claim reviews (papers/<prefix>/<PMCID>/reviews/<login>.yaml) when every rule holds.

All network access is stubbed. Fixture data are synthetic."""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
import socket
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from a4b import check_paper, reviews  # noqa: E402
from test_kan199_data_gate import (  # noqa: E402
    FOLDER,
    PMCID,
    SHARD,
    FakeGitHubAPI,
    _fake_stage_with_data,
    _git,
    _init_repo_with_main,
    _make_bare_pr_remote,
    _sample_core_blobs,
    _sample_data_bytes,
)
from test_kan218_gate_sweep import NOW, SHA_1, FakeSweepAPI, _pr  # noqa: E402

ALICE = {"login": "alice-bio", "id": 1001}
BOB = {"login": "bob-reviewer", "id": 2002}
CAROL = {"login": "carol-reviewer", "id": 3003}
DAVE = {"login": "dave-reviewer", "id": 4004}
QUOTE = "Synthetic grounded sentence in the paper text."
PAPER_TEXT = f"Results. {QUOTE} More text follows here."
N_CLAIMS = 14
STALE_MESSAGE = "run a4b review-template again"


@pytest.fixture(autouse=True)
def switches_on_and_no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(gate, "DATA_AUTO_MERGE", True)
    monkeypatch.setattr(gate, "REPRODUCTION_AUTO_MERGE", True)
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", True)
    monkeypatch.setattr(reviews, "fetch_open_access_text", lambda pmcid, cache: (PAPER_TEXT, "fetched"))


# ------------------------------------------------------------------ fixtures


def _claims_bytes() -> bytes:
    claims = [
        {"claim_id": f"{PMCID}.c{i:02d}", "rests_on": "text", "direction": "increase" if i % 2 else "decrease",
         "locator": {"quote": "Synthetic grounded sentence in paper."}}
        for i in range(1, N_CLAIMS + 1)
    ]
    return yaml.safe_dump({"schema_version": "0.4", "claims": claims, "citations": []}, sort_keys=False).encode("utf-8")


def _core(access: str = "open_access_reuse") -> dict[str, bytes]:
    core = _sample_core_blobs(contributor=ALICE["login"])
    core["claims.yaml"] = _claims_bytes()
    core["paper.yaml"] = core["paper.yaml"].replace(b'access_status: "open_access_reuse"', f'access_status: "{access}"'.encode())
    return core


def _review_bytes(
    folder: Path, user: dict[str, Any], *, reviewer: str | None = None, reviewer_id: int | None = None,
    claims_sha: str | None = None, **top: Any,
) -> bytes:
    """A passing review for `user`, with the sample the checker will ask for; keyword overrides tamper with it."""
    claims_raw = (folder / "claims.yaml").read_bytes()
    claims = yaml.safe_load(claims_raw)["claims"]
    rid = user["id"] if reviewer_id is None else reviewer_id
    backed = reviews.data_evidence(folder, {c["claim_id"] for c in claims})
    verdicts = []
    for c in reviews.review_task(PMCID, user["id"] if reviewer_id is None else reviewer_id, claims):
        v: dict[str, Any] = {"claim_id": c["claim_id"], "verdict": "agrees", "quote": QUOTE, "where": "Results"}
        if c["claim_id"] in backed:
            v["data_supports"] = "yes"
        verdicts.append(v)
    doc = {
        "schema_version": "review-0.1",
        "paper_id": PMCID,
        "claims_sha256": claims_sha or hashlib.sha256(claims_raw).hexdigest(),
        "claims_content_sha256": gate.claims_content_sha256(claims_raw),
        "provenance": {"reviewer": reviewer or user["login"], "reviewer_id": rid, "model": "fake-model", "reviewed_at": "2026-12-06"},
        "verdicts": verdicts,
    }
    doc.update(top)
    return yaml.safe_dump(doc, sort_keys=False).encode("utf-8")


def _main_repo(tmp: Path, *, access: str = "open_access_reuse", data: bool = False) -> tuple[Path, dict[str, list[dict[str, Any]]]]:
    repo = _init_repo_with_main(tmp / "repo")
    (repo / FOLDER).mkdir(parents=True)
    for name, raw in _core(access).items():
        (repo / FOLDER / name).write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add paper")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls = {sha: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": sha, "user": ALICE}]}
    if data:
        raw, _ = _sample_data_bytes(tmp, contributor="bob-data", contributor_id=BOB["id"], claim_id=f"{PMCID}.c01")
        (repo / FOLDER / "data.yaml").write_bytes(raw)
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "Add data")
        dsha = _git(repo, "rev-parse", "HEAD")
        pulls[dsha] = [{"number": 2, "merged_at": "2026-12-04T01:00:00Z", "merge_commit_sha": dsha, "user": {"login": "bob-data", "id": BOB["id"]}}]
    return repo, pulls


def _merge_review_to_main(repo: Path, pulls: dict[str, list[dict[str, Any]]], user: dict[str, Any], *, record_author: bool = True) -> str:
    """Land `user`'s review on main, as the gate would have, and record who added it."""
    path = repo / FOLDER / "reviews" / f"{user['login'].lower()}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_review_bytes(repo / FOLDER, user))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add review by {user['login']}")
    sha = _git(repo, "rev-parse", "HEAD")
    if record_author:
        pulls[sha] = [{"number": 9, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": user}]
    return sha


def _open_review_pr(
    tmp: Path, repo: Path, pulls: dict[str, list[dict[str, Any]]], user: dict[str, Any], *, number: int = 40,
    stem: str | None = None, raw: bytes | None = None, status: str = "added", author: dict[str, Any] | None = None,
) -> tuple[FakeGitHubAPI, str, str]:
    rel = f"{FOLDER}/reviews/{stem or user['login'].lower()}.yaml"
    content = raw if raw is not None else _review_bytes(repo / FOLDER, user)
    remote, head, shas = _make_bare_pr_remote(tmp, repo, number, {rel: content})
    files = [{"filename": rel, "status": status, "sha": shas[rel]}]
    pr = {
        "number": number, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
        "user": author or user, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n",
    }
    api = FakeGitHubAPI(pr=pr, files=files, commit_pulls=pulls)
    api.remote = remote  # type: ignore[attr-defined]
    return api, remote, head


def _stage(repo_root: Path, cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
    out, errs = _fake_stage_with_data(repo_root, cls, raw_blobs)
    out["docs"]["reviews"] = {r: yaml.safe_load(b.decode("utf-8")) for r, b in raw_blobs.items() if r.startswith("reviews/")}
    return out, errs


def _check(api: FakeGitHubAPI, repo: Path, remote: str, head: str, number: int = 40, event: str = "pull_request_target") -> dict[str, str] | None:
    return gate.run_check(
        api, repo, number, event, expected_sha=head, remote_url=remote, allow_local_remote=True, stage_runner=_stage,
    )


def _merge(api: FakeGitHubAPI, repo: Path, remote: str, head: str, number: int = 40, event: str = "pull_request_target") -> dict[str, str]:
    return gate.run_merge(api, repo, number, head, event, remote_url=remote, allow_local_remote=True)


def _summary(out: dict[str, str] | None) -> dict[str, Any]:
    assert out is not None
    return gate.decode_summary(out["summary_b64"])


def _refused(out: dict[str, str] | None, verdict: str, fragment: str) -> None:
    summary = _summary(out)
    assert summary["verdict"] == verdict, summary
    assert any(fragment in r for r in summary["reasons"]), summary["reasons"]


def _stub_real_stage(monkeypatch: pytest.MonkeyPatch, repo: Path) -> dict[str, Any]:
    """Let gate._stage_and_check_entry run for real except its subprocesses, the registry and the map export."""
    import subprocess

    from a4b.registry import Registry
    import a4b.compiler as compiler_mod
    import a4b.normaliser as norm_mod
    import a4b.site as site_mod

    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "check_path_leaks.py").write_text("# stub\n", encoding="utf-8")
    (repo / "imports" / "open_targets_open_core" / "MONDO_0001734").mkdir(parents=True, exist_ok=True)
    (repo / "imports" / "open_targets_open_core" / "diseases.txt").write_text("MONDO_0001734\n", encoding="utf-8")
    seen: dict[str, Any] = {"cmds": []}
    real_run = subprocess.run

    def fake_run(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[0] == "git":
            return real_run(cmd, **kwargs)
        seen["cmds"].append(list(cmd))
        if "check-data" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"passed": true, "not_checked": false, "orphaned_claims": []}', stderr="")
        n = sum(1 for t in cmd if t.endswith(".yaml"))
        return subprocess.CompletedProcess(cmd, 0, stdout=f'{{"scanned_count": {n}, "skipped_count": 0, "hits": []}}', stderr="")

    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: object()))
    monkeypatch.setattr(norm_mod, "view_entry", lambda *a, **kw: {})
    monkeypatch.setattr(site_mod, "claims_map_input", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(site_mod, "claims_map", lambda *a, **kw: {})
    monkeypatch.setattr(compiler_mod, "materialize_open_core_views", lambda *a, **kw: None)
    monkeypatch.setattr(site_mod, "export_site_data", lambda *a, **kw: None)
    monkeypatch.setattr(gate, "_run_site_build_dry_run", lambda *a, **kw: None)
    return seen


# ------------------------------------------------------------------ rule 1 and 9: one added file, switch


def test_one_review_merges_end_to_end_and_the_merge_group_is_the_pmcid(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge" and out["pmcid"] == PMCID
    assert _summary(out)["mode"] == "review_add"
    result = _merge(api, repo, remote, head)
    assert result["merged"] == "true"
    assert len(api.merged_calls) == 1
    assert api.merged_calls[0]["title"] == f"Add claim review for {PMCID} by {BOB['login']} (#40)"


def test_review_switch_off_flags_every_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", False)
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    _refused(_check(api, repo, remote, head), "flag", "claim reviews need owner review")
    with pytest.raises(gate.GateError, match="classification is 'flag'"):
        _merge(api, repo, remote, head)


def _classify(repo: Path, files: list[dict[str, Any]]) -> gate.FileClassification:
    return gate.classify_pr_files(files, len(files), repo)


def _file(name: str, status: str = "added", **extra: Any) -> dict[str, Any]:
    return {"filename": f"{FOLDER}/{name}", "status": status, "sha": "a" * 40, **extra}


def test_extra_files_riding_along_with_a_review_are_refused(tmp_path: Path) -> None:
    repo, _ = _main_repo(tmp_path, data=False)
    review = _file("reviews/bob-reviewer.yaml")
    assert _classify(repo, [review]).kind == "review_add"
    for extra in (
        {"filename": "README.md", "status": "modified"},
        {"filename": "scripts/ci_paper_gate.py", "status": "modified"},
        _file("data.yaml"),
        _file("claims.yaml", "modified"),
        _file("paper.yaml", "modified"),
        _file("reviews/carol-reviewer.yaml"),
        _file("reproductions/carol-reviewer.yaml"),
        _file("notes.txt"),
        {"filename": "papers/PMC9999/PMC9999999/reviews/bob-reviewer.yaml", "status": "added", "sha": "a" * 40},
    ):
        cls = _classify(repo, [review, extra])
        assert cls.kind == "fail", (extra, cls)


def test_review_path_attacks_are_refused(tmp_path: Path) -> None:
    repo, _ = _main_repo(tmp_path)
    for name in (
        "reviews/Bob-Reviewer.yaml", "reviews/bob.yml", "reviews/bob-reviewer.yaml.txt", "reviews/../paper.yaml",
        "reviews/sub/bob.yaml", "reviews/-bob.yaml", "reviews/.yaml", "reviews/" + "a" * 40 + ".yaml", "review/bob.yaml",
    ):
        assert _classify(repo, [_file(name)]).kind == "fail", name
    wrong_shard = {"filename": f"papers/PMC1111111/{PMCID}/reviews/bob.yaml", "status": "added", "sha": "a" * 40}
    assert _classify(repo, [wrong_shard]).kind == "fail"


def test_modified_deleted_or_renamed_review_is_flagged_never_merged(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    for status in ("removed", "changed", "copied"):
        cls = _classify(repo, [_file("reviews/bob-reviewer.yaml", status)])
        assert cls.kind == "flag" and any("append-only" in r or "owner" in r for r in cls.reasons), (status, cls)
    renamed = _file("reviews/dave-reviewer.yaml", "renamed", previous_filename=f"{FOLDER}/reviews/bob-reviewer.yaml")
    assert _classify(repo, [renamed]).kind == "flag"
    elsewhere = _file("reviews/dave-reviewer.yaml", "renamed", previous_filename=f"{FOLDER}/claims.yaml")
    assert _classify(repo, [elsewhere]).kind == "flag"
    out_of_reviews = _file("claims.yaml", "renamed", previous_filename=f"{FOLDER}/reviews/bob-reviewer.yaml")
    assert _classify(repo, [out_of_reviews]).kind == "flag"
    cross_folder = {"filename": f"papers/PMC1111111/PMC1111112/reviews/bob.yaml", "status": "renamed",
                    "previous_filename": f"{FOLDER}/reviews/bob-reviewer.yaml", "sha": "a" * 40}
    assert _classify(repo, [cross_folder]).kind == "fail"


def test_modified_review_pull_request_is_flagged_by_the_gate_and_refused_at_merge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "REVIEW_AUTO_MERGE", False)
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=_review_bytes(repo / FOLDER, BOB, model="other"), status="modified")
    assert _summary(_check(api, repo, remote, head))["verdict"] == "flag"
    with pytest.raises(gate.GateError, match="owner review"):
        _merge(api, repo, remote, head)


def test_review_needs_a_merged_paper_on_main(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    cls = _classify(repo, [_file("reviews/bob-reviewer.yaml")])
    assert cls.kind == "fail" and any("core files do not exist on main" in r for r in cls.reasons)
    (repo / FOLDER).mkdir(parents=True)
    (repo / FOLDER / "paper.yaml").write_bytes(_core()["paper.yaml"])
    cls = _classify(repo, [_file("reviews/bob-reviewer.yaml")])
    assert cls.kind == "fail"


def test_oversized_review_blob_is_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = _review_bytes(repo / FOLDER, BOB) + b"# " + b"x" * gate.MAX_REVIEW_YAML_BYTES + b"\n"
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    out = _check(api, repo, remote, head)
    assert _summary(out)["verdict"] == "fail"
    assert any("exceeds hard limit" in r or "size" in r for r in _summary(out)["reasons"])


@pytest.mark.parametrize(
    "tail, fragment",
    [
        (b"x: &a [1]\ny: *a\n", "alias"),
        (b"x: !!python/object/apply:os.system [1]\n", "tag"),
        (b"x: " + b"[" * 14 + b"1" + b"]" * 14 + b"\n", "nesting"),
        (b"\x00", "forbidden"),
    ],
)
def test_review_yaml_safety_aliases_tags_depth_and_control_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tail: bytes, fragment: str
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    raw = _review_bytes(repo / FOLDER, BOB) + tail
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    summary = _summary(out)
    assert summary["verdict"] == "fail"
    assert fragment in " ".join(summary["reasons"]).lower() or "parse error" in " ".join(summary["reasons"]).lower(), summary


# ------------------------------------------------------------------ rule 2: open access reuse only


def test_paper_without_reuse_licence_is_flagged(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path, access="free_to_read_no_reuse")
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    _refused(_check(api, repo, remote, head), "flag", "open_access_reuse")
    with pytest.raises(gate.GateError, match="open_access_reuse"):
        _merge(api, repo, remote, head)


# ------------------------------------------------------------------ rule 3: identity comes from the event


def test_filename_must_be_the_lowercased_author_login(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, stem="carol-reviewer")
    _refused(_check(api, repo, remote, head), "fail", "must match pull request author")
    with pytest.raises(gate.GateError, match="does not match"):
        _merge(api, repo, remote, head)


def test_mixed_case_login_matches_a_lowercase_file_and_either_case_in_provenance(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    mixed = {"login": "Bob-Reviewer", "id": BOB["id"]}
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, mixed, stem="bob-reviewer")
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge"
    assert _merge(api, repo, remote, head)["merged"] == "true"
    repo2, pulls2 = _main_repo(tmp_path / "second")
    api2, remote2, head2 = _open_review_pr(tmp_path / "second", repo2, pulls2, mixed, stem="bob-reviewer",
                                          raw=_review_bytes(repo2 / FOLDER, mixed, reviewer="bob-reviewer"))
    assert _check(api2, repo2, remote2, head2)["verdict"] == "merge"  # type: ignore[index]


def test_provenance_reviewer_must_be_the_author(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = _review_bytes(repo / FOLDER, BOB, reviewer="somebody-else")
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    _refused(_check(api, repo, remote, head), "fail", "provenance.reviewer")
    with pytest.raises(gate.GateError, match="provenance.reviewer"):
        _merge(api, repo, remote, head)


def test_reviewer_id_spoofed_in_the_file_is_refused_and_never_picks_the_sample(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    claims = yaml.safe_load((repo / FOLDER / "claims.yaml").read_text())["claims"]
    sample_for = lambda uid: {c["claim_id"] for c in reviews.review_task(PMCID, uid, claims)}  # noqa: E731
    spoof_id = next(uid for uid in range(5000, 5100) if sample_for(uid) != sample_for(BOB["id"]))
    raw = _review_bytes(repo / FOLDER, BOB, reviewer_id=spoof_id)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    _refused(_check(api, repo, remote, head), "fail", "provenance.reviewer_id")
    with pytest.raises(gate.GateError, match="provenance.reviewer_id"):
        _merge(api, repo, remote, head)


def test_sample_chosen_for_another_account_is_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    claims = yaml.safe_load((repo / FOLDER / "claims.yaml").read_text())["claims"]
    other = next(uid for uid in range(5000, 5100)
                 if {c["claim_id"] for c in reviews.review_task(PMCID, uid, claims)} != {c["claim_id"] for c in reviews.review_task(PMCID, BOB["id"], claims)})
    stolen = yaml.safe_load(_review_bytes(repo / FOLDER, {"login": BOB["login"], "id": other}))
    stolen["provenance"]["reviewer_id"] = BOB["id"]
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=yaml.safe_dump(stolen, sort_keys=False).encode())
    _refused(_check(api, repo, remote, head), "fail", "verdicts must cover exactly the sample")


def test_review_for_another_paper_id_is_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    raw = _review_bytes(repo / FOLDER, BOB, paper_id="PMC1111111")
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    _refused(_check(api, repo, remote, head), "fail", "paper_id")


def test_identity_parsers_agree_or_the_review_is_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    good = _review_bytes(repo / FOLDER, BOB).decode()
    spoofed = good.replace("provenance:", "provenance:\n  reviewer_id: 9\n", 1)  # a duplicate key PyYAML keeps the last of
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=spoofed.encode())
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail"
    assert any("duplicate" in r or "mismatch" in r for r in summary["reasons"])


def test_stdlib_identity_reader_skips_verdict_text_but_not_identity_keys() -> None:
    folded = (
        "schema_version: review-0.1\n"
        "paper_id: PMC1234567\n"
        f"claims_sha256: '{'a' * 64}'\n"
        f"claims_content_sha256: '{'b' * 64}'\n"
        "provenance:\n  reviewer: Bob-Reviewer\n  reviewer_id: 2002\n  model: m\n  reviewed_at: '2026-12-06'\n"
        "verdicts:\n"
        "- claim_id: PMC1234567.c01\n  verdict: agrees\n"
        "  quote: 'a quote that the dumper folded\n    over two lines [with] {brackets} & *stars*'\n"
        "  note: !!str tagged text\n"
    )
    ident = gate.extract_review_identity_stdlib(folded)
    assert ident == {"paper_id": "PMC1234567", "reviewer": "Bob-Reviewer", "reviewer_id": 2002, "claims_sha256": "a" * 64,
                     "claims_content_sha256": "b" * 64}
    for text in (
        folded + "reviewer_id: 7\nprovenance:\n  reviewer: x\n",
        folded.replace("reviewer_id: 2002", "reviewer_id: 0x7d2"),
        folded.replace("reviewer_id: 2002", "reviewer_id: '2002'"),
        folded.replace("reviewer: Bob-Reviewer", "reviewer: Bob-Reviewer\n  reviewer: Other"),
        folded.replace("verdicts:\n", "verdicts: [1, 2]\n"),
        folded.replace("paper_id: PMC1234567", "paper_id: &a PMC1234567"),
        folded.replace("paper_id: PMC1234567\n", "paper_id: PMC1234567\npaper_id: PMC1\n"),
    ):
        with pytest.raises(gate.GateError):
            gate.extract_review_identity_stdlib(text)


def test_contributor_reader_still_behaves_the_same_with_default_keys() -> None:
    text = 'paper_id: "PMC1234567"\nprovenance:\n  contributor: "alice-bio"\n  contributor_id: 1001\n'
    assert gate.extract_data_provenance_stdlib(text) == {"paper_id": "PMC1234567", "contributor": "alice-bio", "contributor_id": 1001}
    with pytest.raises(gate.GateError, match="provenance.contributor_id must not be quoted"):
        gate.extract_data_provenance_stdlib(text.replace("1001", "'1001'"))
    skipping_off = text + "verdicts:\n  - note: 'a\n    b'\n"
    with pytest.raises(gate.GateError, match="multiline"):
        gate.extract_data_provenance_stdlib(skipping_off)


# ------------------------------------------------------------------ rule 4: no self-review


def test_paper_contributor_cannot_review_their_own_paper_by_login_or_by_id(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    for user, fragment in (
        (ALICE, "self-review refused"),
        ({"login": "Alice-Bio", "id": 7777}, "self-review refused"),
        ({"login": "alice-renamed", "id": ALICE["id"]}, "contributor id"),
    ):
        api, remote, head = _open_review_pr(tmp_path / user["login"], repo, pulls, user)
        _refused(_check(api, repo, remote, head), "fail", fragment)
        with pytest.raises(gate.GateError, match="self-review"):
            _merge(api, repo, remote, head)


def test_data_contributor_cannot_review_by_login_or_by_id(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path, data=True)
    bob_data = {"login": "bob-data", "id": 8888}
    bob_renamed = {"login": "bob-renamed", "id": BOB["id"]}
    for user in (bob_data, bob_renamed):
        api, remote, head = _open_review_pr(tmp_path / user["login"], repo, pulls, user)
        _refused(_check(api, repo, remote, head), "fail", "data.yaml provenance")
        with pytest.raises(gate.GateError, match="self-review"):
            _merge(api, repo, remote, head)
    api, remote, head = _open_review_pr(tmp_path / "ok", repo, pulls, CAROL)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"


def test_unknown_paper_contributor_id_goes_to_owner_review(tmp_path: Path) -> None:
    repo, _ = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, {}, BOB)
    _refused(_check(api, repo, remote, head), "flag", "could not be identified")
    with pytest.raises(gate.GateError, match="could not be identified"):
        _merge(api, repo, remote, head)


def test_ghost_paper_contributor_is_treated_as_unknown(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    for plist in pulls.values():
        plist[0]["user"] = {"login": "ghost", "id": gate.GHOST_USER_ID}
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    _refused(_check(api, repo, remote, head), "flag", "could not be identified")


def test_bound_contributor_id_is_passed_to_check_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    seen: dict[str, Any] = {}
    real = reviews.check_review

    def spy(paper_dir: Path, path: Path, **kwargs: Any) -> list[str]:
        seen.update(kwargs)
        return real(paper_dir, path, **kwargs)

    monkeypatch.setattr(reviews, "check_review", spy)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    assert _check(api, repo, remote, head)["verdict"] == "merge"  # type: ignore[index]
    assert seen == {"contributor_id": ALICE["id"], "verify_quotes": True}


# ------------------------------------------------------------------ rule 5: two slots, one review per account


def test_third_review_is_refused_when_both_slots_are_taken(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    assert gate.REVIEW_SLOTS == 2
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE)
    out = _check(api, repo, remote, head)
    assert _summary(out)["verdict"] == "fail"
    assert any("slots" in r for r in _summary(out)["reasons"])
    with pytest.raises(gate.GateError, match="slots"):
        _merge(api, repo, remote, head)


def test_second_review_by_a_different_account_still_merges(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, CAROL)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"


def test_same_account_cannot_review_twice_even_after_renaming_its_login(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    old = {"login": "bob-old-name", "id": BOB["id"]}
    _merge_review_to_main(repo, pulls, old)
    renamed = {"login": "bob-new-name", "id": BOB["id"]}
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, renamed)
    _refused(_check(api, repo, remote, head), "fail", "one review per account")
    with pytest.raises(gate.GateError, match="one review per account"):
        _merge(api, repo, remote, head)


def test_same_account_is_found_through_the_merged_pull_request_when_the_file_hides_it(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    path = repo / FOLDER / "reviews" / "someone.yaml"
    path.parent.mkdir()
    path.write_bytes(_review_bytes(repo / FOLDER, {"login": "someone", "id": 9999}))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add review")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 9, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": BOB}]
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, {"login": "bob-again", "id": BOB["id"]})
    _refused(_check(api, repo, remote, head), "fail", "already added by contributor id")


def test_unknown_adder_of_an_existing_review_goes_to_owner_review(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB, record_author=False)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, CAROL)
    _refused(_check(api, repo, remote, head), "flag", "could not be identified")


def test_review_file_colliding_in_case_with_an_existing_one_is_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    cls = _classify(repo, [_file("reviews/bob-reviewer.yaml")])
    assert cls.kind == "fail" and any("collides" in r for r in cls.reasons)


# ------------------------------------------------------------------ rule 6: the checker, on the staged copy


def test_stale_claims_hash_fails_with_a_regenerate_message(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=_review_bytes(repo / FOLDER, BOB, claims_content_sha256="0" * 64))
    out = _check(api, repo, remote, head)
    _refused(out, "fail", STALE_MESSAGE)


def test_quote_missing_from_the_paper_text_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reviews, "fetch_open_access_text", lambda pmcid, cache: ("A different paper text altogether.", "fetched"))
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    _refused(_check(api, repo, remote, head), "fail", "is not found in the paper text")


def test_unreachable_europe_pmc_is_not_checked_so_the_sweep_retries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from a4b.paper_text import PaperTextError

    def down(pmcid: str, cache: Any) -> Any:
        raise PaperTextError("EPMC 503")

    monkeypatch.setattr(reviews, "fetch_open_access_text", down)
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail" and summary["not_checked"] is True
    assert any(r.startswith("not checked:") for r in summary["reasons"])


def test_paper_without_full_text_is_a_hard_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from a4b.paper_text import NoFullText

    def none(pmcid: str, cache: Any) -> Any:
        raise NoFullText("no full text")

    monkeypatch.setattr(reviews, "fetch_open_access_text", none)
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "fail" and not summary["not_checked"]


def test_missing_verdict_data_supports_and_other_schema_breaks_are_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, BOB))
    doc["verdicts"].pop()
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=yaml.safe_dump(doc, sort_keys=False).encode())
    _refused(_check(api, repo, remote, head), "fail", "verdicts must cover exactly the sample")
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, BOB))
    doc["verdicts"][0]["quote"] = "   "
    api, remote, head = _open_review_pr(tmp_path / "b", repo, pulls, BOB, raw=yaml.safe_dump(doc, sort_keys=False).encode())
    assert _summary(_check(api, repo, remote, head))["verdict"] == "fail"


# ------------------------------------------------------------------ rule 7: comments never merge a review


def _approval(sha: str, user: dict[str, Any]) -> dict[str, Any]:
    return {"id": 501, "user": user, "author_association": "OWNER", "body": f"a4b-approve {sha}",
            "created_at": "2026-12-06T00:00:00Z", "updated_at": "2026-12-06T00:00:00Z"}


def test_comment_approval_never_merges_a_review(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    owner = {"login": api.repo.split("/", 1)[0], "id": 1}
    for approver in (owner, ALICE):
        api.comments_by_id = {501: _approval(head, approver)}
        out = gate.run_check(
            api, repo, 40, "issue_comment", expected_sha=head, comment_id=501, remote_url=remote,
            allow_local_remote=True, stage_runner=_stage,
        )
        assert out is None
        with pytest.raises(gate.GateError, match="never merged from an issue_comment"):
            gate.run_merge(api, repo, 40, head, "issue_comment", comment_id=501, remote_url=remote, allow_local_remote=True)
    assert api.merged_calls == []


# ------------------------------------------------------------------ the sweep


def test_sweep_dispatches_a_review_pull_request_and_the_dispatched_run_merges_it(tmp_path: Path) -> None:
    review_file = {"filename": f"{FOLDER}/reviews/bob-reviewer.yaml"}
    api = FakeSweepAPI(prs=[_pr(10, SHA_1, f"Paper: {PMCID}\n", user=BOB)], files_by_pr={10: [review_file]})
    out = sweep.run_sweep(api, now=NOW)
    assert [d["pr_number"] for d in out["dispatched"]] == [10]

    repo, pulls = _main_repo(tmp_path)
    gate_api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    result = _check(gate_api, repo, remote, head, event="workflow_dispatch")
    assert result is not None and result["verdict"] == "merge"
    assert _merge(gate_api, repo, remote, head, event="workflow_dispatch")["merged"] == "true"


# ------------------------------------------------------------------ merge time re-check against the then-current main


def test_main_changing_after_the_check_is_caught_at_merge(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    assert _check(api, repo, remote, head)["verdict"] == "merge"  # type: ignore[index]
    _merge_review_to_main(repo, pulls, CAROL)
    with pytest.raises(gate.GateError, match="changed on main since this branch diverged"):
        _merge(api, repo, remote, head)
    assert api.merged_calls == []


def test_claims_changing_on_main_after_the_check_is_caught_at_merge(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    assert _check(api, repo, remote, head)["verdict"] == "merge"  # type: ignore[index]
    (repo / FOLDER / "claims.yaml").write_bytes(_claims_bytes() + b"# edited\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Edit claims")
    with pytest.raises(gate.GateError, match="claims.yaml: changed on main"):
        _merge(api, repo, remote, head)


def test_paper_losing_its_reuse_licence_on_main_is_caught_at_merge(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    assert _check(api, repo, remote, head)["verdict"] == "merge"  # type: ignore[index]
    (repo / FOLDER / "paper.yaml").write_bytes(_core("free_to_read_no_reuse")["paper.yaml"])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Change licence")
    with pytest.raises(gate.GateError, match="merge refused"):
        _merge(api, repo, remote, head)


def test_merge_rechecks_identity_slots_and_duplicates_on_the_checked_out_main(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    cls = gate.classify_pr_files(api.files, 1, repo)
    assert cls.kind == "review_add"
    assert gate._review_main_side(api, repo, cls, BOB["login"], BOB["id"])[0] == "ok"
    _merge_review_to_main(repo, pulls, {"login": "bob-twin", "id": BOB["id"]})
    verdict, reasons, _ = gate._review_main_side(api, repo, cls, BOB["login"], BOB["id"])
    assert verdict == "fail" and any("one review per account" in r for r in reasons)
    _merge_review_to_main(repo, pulls, CAROL)
    verdict, reasons, _ = gate._review_main_side(api, repo, cls, DAVE["login"], DAVE["id"])
    assert verdict == "fail" and any("slots" in r for r in reasons)


def test_merge_checks_the_blob_identity_without_a_prior_check(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    for n, kwargs in enumerate(({"reviewer_id": 123456}, {"reviewer": "someone-else"}, {"claims_content_sha256": "1" * 64}), start=50):
        api, remote, head = _open_review_pr(
            tmp_path / str(n), repo, pulls, BOB, number=n, raw=_review_bytes(repo / FOLDER, BOB, **kwargs),
        )
        with pytest.raises(gate.GateError, match="merge refused"):
            _merge(api, repo, remote, head, number=n)


# ------------------------------------------------------------------ the folder allow-lists accept reviews/ with the same strictness


def _entry_folder(tmp: Path) -> Path:
    folder = tmp / "papers" / SHARD / PMCID
    folder.mkdir(parents=True)
    for name in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        (folder / name).write_text("x: 1\n")
    return folder


def test_check_paper_accepts_a_reviews_folder_and_still_refuses_anything_else(tmp_path: Path) -> None:
    folder = _entry_folder(tmp_path)
    (folder / "reviews").mkdir()
    (folder / "reviews" / "bob-reviewer.yaml").write_text("x: 1\n")
    assert check_paper._extra_entries(folder) == []
    (folder / "notes").mkdir()
    assert any("notes: a folder that is not an entry file" in p for p in check_paper._extra_entries(folder))


def test_check_paper_refuses_bad_files_inside_reviews(tmp_path: Path) -> None:
    folder = _entry_folder(tmp_path)
    review_dir = folder / "reviews"
    review_dir.mkdir()
    (review_dir / "Bob.yaml").write_text("x: 1\n")
    (review_dir / "bob.yml").write_text("x: 1\n")
    (review_dir / ".hidden.yaml").write_text("x: 1\n")
    (review_dir / "sub.yaml").mkdir()
    (review_dir / "link.yaml").symlink_to(folder / "paper.yaml")
    problems = check_paper._extra_entries(folder)
    for name in ("Bob.yaml", "bob.yml", ".hidden.yaml", "sub.yaml", "link.yaml"):
        assert any(f"reviews/{name}" in p for p in problems), (name, problems)


def test_check_paper_refuses_a_reviews_link_or_file(tmp_path: Path) -> None:
    folder = _entry_folder(tmp_path)
    (folder / "reviews").symlink_to(tmp_path)
    assert any("reviews: a symbolic link that is not an entry file" in p for p in check_paper._extra_entries(folder))
    (folder / "reviews").unlink()
    (folder / "reviews").write_text("x")
    assert any("reviews: a file that is not an entry file" in p for p in check_paper._extra_entries(folder))


def test_tree_walk_allows_review_paths_and_caps_their_size_and_count() -> None:
    assert gate._validate_rel_in_folder("reviews/bob-reviewer.yaml") == gate.MAX_REVIEW_YAML_BYTES
    for rel in ("reviews/Bob.yaml", "reviews/a/b.yaml", "reviews/bob.yml", "review/bob.yaml", "reviews/"):
        assert gate._validate_rel_in_folder(rel) is None, rel


# ------------------------------------------------------------------ site export dry run and the staging step


def test_staging_writes_reviews_and_the_dry_run_exports_only_the_staged_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import a4b.site as site_mod

    repo, _ = _main_repo(tmp_path)
    seen = _stub_real_stage(monkeypatch, repo)

    def fake_export(disease_ids: Any, papers_root: Path, *args: Any, only_dirs: set[Path] | None = None, **kwargs: Any) -> dict[str, Any]:
        seen["export_root"] = papers_root
        seen["only_dirs"] = only_dirs
        seen["staged"] = sorted(p.name for p in (papers_root / SHARD / PMCID / "reviews").glob("*.yaml"))
        return {"invalid_reviews": []}

    monkeypatch.setattr(site_mod, "export_site_data", fake_export)
    core = _core()
    review = _review_bytes(repo / FOLDER, BOB)
    cls = gate.FileClassification(
        "review_add", PMCID, SHARD, FOLDER, {"reviews/bob-reviewer.yaml": {"filename": f"{FOLDER}/reviews/bob-reviewer.yaml"}},
    )
    out, errs = gate._stage_and_check_entry(repo, cls, {**core, "reviews/bob-reviewer.yaml": review})
    assert errs == [] and out is not None
    assert not any("check-paper" in c for c in seen["cmds"])
    assert seen["staged"] == ["bob-reviewer.yaml"]
    assert seen["export_root"] == repo / "papers"
    assert {p.name for p in seen["only_dirs"]} == {PMCID}
    assert set(out["docs"]["reviews"]) == {"reviews/bob-reviewer.yaml"}
    assert not (repo / FOLDER / "reviews").exists()

    def broken_export(*args: Any, **kwargs: Any) -> Any:
        raise reviews.ReviewError("a review would stop the site build")

    monkeypatch.setattr(site_mod, "export_site_data", broken_export)
    out, errs = gate._stage_and_check_entry(repo, cls, {**core, "reviews/bob-reviewer.yaml": review})
    assert out is None and any("site export dry-run failed" in e and "stop the site build" in e for e in errs)


def test_real_stage_with_the_real_agreement_merges_a_review_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    _stub_real_stage(monkeypatch, repo)
    _merge_review_to_main(repo, pulls, BOB)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, CAROL)
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"


def test_a_later_data_change_keeps_a_merged_review_counted_and_names_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    seen = _stub_real_stage(monkeypatch, repo)
    claims = yaml.safe_load((repo / FOLDER / "claims.yaml").read_text())["claims"]
    reviewer = next(
        {"login": f"rev-{uid}", "id": uid} for uid in range(6000, 6100)
        if f"{PMCID}.c01" in {c["claim_id"] for c in reviews.review_task(PMCID, uid, claims)}
    )
    _merge_review_to_main(repo, pulls, reviewer)
    before = reviews.contributor_claim_agreement(repo / "papers")
    assert before != {}
    data_raw, _ = _sample_data_bytes(tmp_path, contributor=ALICE["login"], contributor_id=ALICE["id"], claim_id=f"{PMCID}.c01")
    cls = gate.FileClassification("data_add", PMCID, SHARD, FOLDER, {"data.yaml": {"filename": f"{FOLDER}/data.yaml"}})
    blobs = {**_core(), "data.yaml": data_raw, f"reviews/{reviewer['login']}.yaml": (repo / FOLDER / "reviews" / f"{reviewer['login']}.yaml").read_bytes()}
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert errs == [] and out is not None
    assert seen["cmds"]
    (repo / FOLDER / "data.yaml").write_bytes(data_raw)
    stale: list[dict[str, str]] = []
    changed: list[dict[str, str]] = []
    after = reviews.contributor_claim_agreement(repo / "papers", stale_reviews=stale, data_changed_reviews=changed)
    assert stale == []
    assert [r["reason"] for r in changed] == ["data.yaml changed after the review"]
    assert {k: v["checked"] for k, v in after.items()} == {k: v["checked"] for k, v in before.items()}
    changed_plants: list[dict[str, str]] = []
    record = reviews.reviewer_plant_record(repo / "papers", data_changed_reviews=changed_plants)
    assert record and [r["reason"] for r in changed_plants] == ["data.yaml changed after the review"]
    problems = reviews.check_review(repo / FOLDER, repo / FOLDER / "reviews" / f"{reviewer['login']}.yaml")
    assert any("data_supports is required" in p for p in problems), problems


def _tolerant_export(seen: dict[str, Any]) -> Any:
    """Stands in for site.export_site_data with its real review and receipt tallies, scoped as the export scopes them."""
    import a4b.site as site_mod

    def export(disease_ids: Any, papers_root: Any, *args: Any, only_dirs: set[Path] | None = None, **kwargs: Any) -> dict[str, Any]:
        seen["only_dirs"] = only_dirs
        entries = [{"dir": str(p.parent)} for p in sorted(Path(papers_root).glob("*/*/paper.yaml"))]
        scan = site_mod.review_and_rerun_tallies(Path(papers_root), entries, only_dirs=only_dirs)
        reviews.contributor_claim_agreement(
            Path(papers_root), only_dirs=scan["keep"], invalid_reviews=scan["invalid_reviews"], history_cache=scan["history"]
        )
        return {"invalid_reviews": list({i["path"]: i for i in scan["invalid_reviews"]}.values())}

    return export


def test_dry_run_is_scoped_to_the_staged_folder_so_a_bad_review_or_receipt_elsewhere_fails_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import a4b.site as site_mod

    repo, _ = _main_repo(tmp_path)
    other = "PMC9999991"
    other_dir = repo / "papers" / other[:7] / other
    (other_dir / "reviews").mkdir(parents=True)
    (other_dir / "reproductions").mkdir()
    for name, raw in _sample_core_blobs(pmcid=other, contributor="zed-author").items():
        (other_dir / name).write_bytes(raw)
    (other_dir / "reviews" / "broken.yaml").write_text("x: 1\n")
    (other_dir / "reproductions" / "broken.yaml").write_text("not: a receipt\n")
    with pytest.raises(reviews.ReviewError):
        reviews.contributor_claim_agreement(repo / "papers")
    seen: dict[str, Any] = {}
    _stub_real_stage(monkeypatch, repo)
    monkeypatch.setattr(site_mod, "export_site_data", _tolerant_export(seen))
    cls = gate.FileClassification(
        "review_add", PMCID, SHARD, FOLDER, {"reviews/bob-reviewer.yaml": {"filename": f"{FOLDER}/reviews/bob-reviewer.yaml"}},
    )
    blobs = {**_core(), "reviews/bob-reviewer.yaml": _review_bytes(repo / FOLDER, BOB)}
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert errs == [] and out is not None
    assert len(seen["only_dirs"]) == 1 and next(iter(seen["only_dirs"])).name == PMCID
    (repo / FOLDER / "reviews").mkdir()
    bad = {**blobs, "reviews/bob-reviewer.yaml": b"x: 1\n"}
    out, errs = gate._stage_and_check_entry(repo, cls, bad)
    assert out is None and any("bob-reviewer.yaml" in e for e in errs)


def test_the_real_data_checker_and_check_paper_accept_a_folder_with_reviews(tmp_path: Path) -> None:
    from a4b.data_tables import check_data_entry

    repo, _ = _main_repo(tmp_path, data=True)
    review_dir = repo / FOLDER / "reviews"
    review_dir.mkdir()
    (review_dir / "carol-reviewer.yaml").write_bytes(_review_bytes(repo / FOLDER, CAROL))
    assert check_paper._extra_entries(repo / FOLDER) == []
    result = check_data_entry(repo / FOLDER, repo_root=REPO_ROOT)
    assert not result.get("errors"), result.get("errors")
    assert reviews.check_review(repo / FOLDER, review_dir / "carol-reviewer.yaml", contributor_id=ALICE["id"], paper_text=PAPER_TEXT, verify_quotes=True) == []


def test_review_soft_limit_flags_overlong_strings() -> None:
    cls = gate.FileClassification("review_add", PMCID, SHARD, FOLDER, {"reviews/bob.yaml": {}})
    assert gate.check_soft_limits({}, {"reviews": {"reviews/bob.yaml": {"note": "x" * 10}}}, classification=cls) == []
    reasons = gate.check_soft_limits({}, {"reviews": {"reviews/bob.yaml": {"note": "x" * 3000}}}, classification=cls)
    assert len(reasons) == 1 and "reviews/bob.yaml" in reasons[0]
    with pytest.raises(gate.GateError):
        gate.check_soft_limits({}, {}, classification=cls)


def test_join_documents_the_review_pull_request() -> None:
    text = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    section = text.split("## 10. Reviewing another contributor's claims", 1)[1].split("\n## Never", 1)[0]
    for needle in ("review-template", "check-review", "reviews/", "one file", "Paper: PMC"):
        assert needle in section, needle
    assert "`reviews/<login>.yaml` claim reviews alongside it" in text


# ------------------------------------------------------------------ main-side flags wait for the content checks


def test_flagged_review_with_a_non_yaml_file_fails_instead_of_flagging(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path, access="free_to_read_no_reuse")
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=b"not: [yaml\n")
    out = gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    assert _summary(out)["verdict"] == "fail"
    unknown, _ = _main_repo(tmp_path / "u")
    api, remote, head = _open_review_pr(tmp_path / "u", unknown, {}, BOB, raw=b"not: [yaml\n")
    out = gate.run_check(api, unknown, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True)
    assert _summary(out)["verdict"] == "fail"


def test_flagged_review_that_passes_every_content_check_still_flags(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path, access="free_to_read_no_reuse")
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    summary = _summary(_check(api, repo, remote, head))
    assert summary["verdict"] == "flag" and len(summary["reasons"]) == 1 and "open_access_reuse" in summary["reasons"][0]
    repo2, _ = _main_repo(tmp_path / "b")
    api2, remote2, head2 = _open_review_pr(tmp_path / "b", repo2, {}, BOB)
    _refused(_check(api2, repo2, remote2, head2), "flag", "could not be identified")
    broken = _review_bytes(repo2 / FOLDER, BOB, reviewer_id=999)
    api3, remote3, head3 = _open_review_pr(tmp_path / "c", repo2, {}, BOB, raw=broken)
    assert _summary(_check(api3, repo2, remote3, head3))["verdict"] == "fail"


def test_bad_review_gets_the_dedicated_message_before_the_export_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, pulls = _main_repo(tmp_path)
    seen = _stub_real_stage(monkeypatch, repo)
    raw = _review_bytes(repo / FOLDER, BOB, claims_content_sha256="0" * 64)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB, raw=raw)
    summary = _summary(gate.run_check(api, repo, 40, "pull_request_target", expected_sha=head, remote_url=remote, allow_local_remote=True))
    assert summary["verdict"] == "fail"
    assert any(STALE_MESSAGE in r for r in summary["reasons"]), summary
    assert not any("site export dry-run" in r for r in summary["reasons"])
    assert seen["cmds"] == []


def test_main_data_yaml_that_is_not_a_regular_file_fails_the_main_side_check(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    (repo / FOLDER / "data.yaml").mkdir()
    (repo / FOLDER / "data.yaml" / "x").write_text("x")
    cls = gate.FileClassification("review_add", PMCID, SHARD, FOLDER, {"reviews/bob-reviewer.yaml": {}})
    verdict, reasons, _ = gate._review_main_side(FakeGitHubAPI(commit_pulls=pulls), repo, cls, BOB["login"], BOB["id"])
    assert verdict == "fail" and any("data.yaml must be a regular file" in r for r in reasons)


def test_plant_record_and_agreement_only_read_the_named_folders(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    other = "PMC9999991"
    other_dir = repo / "papers" / other[:7] / other
    (other_dir / "reviews").mkdir(parents=True)
    (other_dir / "reviews" / "broken.yaml").write_text("x: 1\n")
    only = {(repo / FOLDER).resolve()}
    assert reviews.reviewer_plant_record(repo / "papers", only_dirs=only) is not None
    assert reviews.contributor_claim_agreement(repo / "papers", only_dirs=only) is not None
    with pytest.raises(reviews.ReviewError):
        reviews.reviewer_plant_record(repo / "papers")


# ------------------------------------------------------------------ stale reviews free their slots; history survives edits

EVE = {"login": "eve-reviewer", "id": 5005}
FRANK = {"login": "frank-reviewer", "id": 6006}


_EDITS = [0]


def _edit_claims_on_main(repo: Path) -> None:
    """An author's one-line claims.yaml edit that changes its content, merged: every earlier review is now stale."""
    path = repo / FOLDER / "claims.yaml"
    _EDITS[0] += 1
    path.write_bytes(path.read_bytes() + f"reworded: {_EDITS[0]}\n".encode())
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Edit claims")


def _conflicts_review_bytes(folder: Path, user: dict[str, Any]) -> bytes:
    doc = yaml.safe_load(_review_bytes(folder, user))
    for v in doc["verdicts"]:
        v["verdict"] = "conflicts"
        v["note"] = "The paper says the opposite."
    return yaml.safe_dump(doc, sort_keys=False).encode()


def _land_conflicts_review(repo: Path, pulls: dict[str, Any], user: dict[str, Any]) -> None:
    path = repo / FOLDER / "reviews" / f"{user['login'].lower()}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(_conflicts_review_bytes(repo / FOLDER, user))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Add review by {user['login']}")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 9, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": user}]


def test_a_claims_edit_does_not_erase_the_reviews_from_the_agreement_record(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _land_conflicts_review(repo, pulls, CAROL)
    before = reviews.contributor_claim_agreement(repo / "papers")
    assert before[ALICE["login"]]["conflicts"] >= 10
    _edit_claims_on_main(repo)
    stale: list[dict[str, str]] = []
    after = reviews.contributor_claim_agreement(repo / "papers", stale_reviews=stale)
    assert after == before
    assert stale == []


def test_a_reviewed_claims_version_missing_from_history_is_named_and_left_out(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    shutil.copytree(repo / "papers", tmp_path / "no_git" / "papers")
    path = tmp_path / "no_git" / FOLDER / "claims.yaml"
    path.write_bytes(path.read_bytes() + b"edited: and this copy has no history\n")
    stale: list[dict[str, str]] = []
    assert reviews.contributor_claim_agreement(tmp_path / "no_git" / "papers", stale_reviews=stale) == {}
    assert [Path(s["path"]).name for s in stale] == ["bob-reviewer.yaml"]


def test_stale_reviews_free_their_slots_so_a_third_account_can_file(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    _edit_claims_on_main(repo)
    assert gate._fresh_review_count(repo / FOLDER) == 0
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)
    assert _merge(api, repo, remote, head)["merged"] == "true"


def test_a_fresh_review_takes_a_slot_back_and_a_fourth_account_is_refused(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    _edit_claims_on_main(repo)
    _merge_review_to_main(repo, pulls, DAVE)
    _merge_review_to_main(repo, pulls, EVE)
    assert gate._fresh_review_count(repo / FOLDER) == 2
    assert len(list((repo / FOLDER / "reviews").iterdir())) == 4
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, FRANK)
    out = _check(api, repo, remote, head)
    assert _summary(out)["verdict"] == "fail" and any("slots" in r for r in _summary(out)["reasons"])
    with pytest.raises(gate.GateError, match="slots"):
        _merge(api, repo, remote, head)


def test_one_fresh_review_leaves_one_slot_after_a_claims_edit(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _edit_claims_on_main(repo)
    _merge_review_to_main(repo, pulls, DAVE)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, EVE)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)


def test_an_earlier_reviewer_cannot_file_again_after_a_claims_edit(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    _edit_claims_on_main(repo)
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, {"login": "bob-renamed", "id": BOB["id"]})
    _refused(_check(api, repo, remote, head), "fail", "one review per account")
    with pytest.raises(gate.GateError, match="one review per account"):
        _merge(api, repo, remote, head)
    again = gate.classify_pr_files(
        [{"filename": f"{FOLDER}/reviews/{BOB['login']}.yaml", "status": "added", "sha": "a" * 40}], 1, repo)
    assert again.kind == "fail" and "collides" in again.reasons[0]


def test_an_unreadable_review_file_on_main_never_frees_a_slot(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    (repo / FOLDER / "reviews" / "carol-reviewer.yaml").write_bytes(b"not: [a review\n")
    assert gate._fresh_review_count(repo / FOLDER) == 2


# ------------------------------------------------------------------ the original adder survives a folder move


def test_original_adder_is_found_across_a_folder_move(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    parked = repo / "papers" / SHARD / "parked"
    _git(repo, "mv", FOLDER, str(parked.relative_to(repo)))
    _git(repo, "commit", "-qm", "Move paper away")
    _git(repo, "mv", str(parked.relative_to(repo)), FOLDER)
    _git(repo, "commit", "-qm", "Move paper back")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 7, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": BOB}]
    api = FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls)
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == ALICE["id"]


def test_the_mover_of_a_folder_is_not_treated_as_the_original_contributor(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    parked = str((repo / "papers" / SHARD / "parked").relative_to(repo))
    _git(repo, "mv", FOLDER, parked)
    _git(repo, "commit", "-qm", "Move paper away")
    _git(repo, "mv", parked, FOLDER)
    _git(repo, "commit", "-qm", "Move paper back")
    sha = _git(repo, "rev-parse", "HEAD")
    pulls[sha] = [{"number": 7, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": sha, "user": BOB}]
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, BOB)
    out = _check(api, repo, remote, head)
    assert out is not None and out["verdict"] == "merge", _summary(out)


def test_a_file_added_twice_has_an_ambiguous_adder_and_is_unknown(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _git(repo, "rm", "-q", f"{FOLDER}/paper.yaml")
    _git(repo, "commit", "-qm", "Remove paper.yaml")
    (repo / FOLDER / "paper.yaml").write_bytes(_core()["paper.yaml"])
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add paper.yaml again")
    api = FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls)
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


# ------------------------------------------------------------------ the git-history reader scans cheaply and stays bounded


def _history_folder(tmp: Path, versions: int) -> tuple[Path, list[str]]:
    """A repository whose claims.yaml has `versions` committed versions; returns the folder and the version hashes, oldest first."""
    folder = tmp / "hist" / "papers" / SHARD / PMCID
    folder.mkdir(parents=True)
    _git(folder, "init", "-q")
    _git(folder, "config", "user.email", "fake-address")
    _git(folder, "config", "user.name", "t")
    hashes = []
    for v in range(versions):
        raw = _claims_bytes() + f"# version {v}\n".encode()
        (folder / "claims.yaml").write_bytes(raw)
        _git(folder, "add", "-A")
        _git(folder, "commit", "-qm", f"v{v}")
        hashes.append(hashlib.sha256(raw).hexdigest())
    return folder, hashes


def test_history_lookup_parses_only_the_wanted_version_and_uses_two_git_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    folder, hashes = _history_folder(tmp_path, 12)
    parses: list[int] = []
    real_load = reviews._safe_load_no_aliases
    monkeypatch.setattr(reviews, "_safe_load_no_aliases", lambda text: parses.append(1) or real_load(text))
    spawned: list[Any] = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or real_popen(*a, **k))
    found, truncated = reviews.claims_versions_from_git(folder, {hashes[3]})
    assert list(found) == [hashes[3]] and not truncated
    assert len(parses) == 1
    assert len(spawned) == 2
    parses.clear()
    spawned.clear()
    assert reviews.claims_doc_at(folder, hashes[0]) is not None
    assert len(parses) == 2 and len(spawned) == 2  # the working file, then the one old version


def _commit_claims_edits(repo: Path, count: int, *, content: bool = False) -> None:
    """`count` committed edits of claims.yaml: comment-only, or with `content` a new top-level key each time."""
    path = repo / FOLDER / "claims.yaml"
    for i in range(count):
        path.write_bytes(path.read_bytes() + (f"reworded_{i}: {i}\n" if content else f"# edit {i}\n").encode())
        _git(repo, "commit", "-aqm", f"edit {i}")


def _review_added_after_edits(repo: Path, pulls: dict[str, Any], user: dict[str, Any], edits: int) -> str:
    """A review of the current claims is generated, the claims are edited `edits` times, then the review file is added
    (as an owner push would), so the claims.yaml in its add commit is not the version it reviewed."""
    raw = _conflicts_review_bytes(repo / FOLDER, user)
    _commit_claims_edits(repo, edits, content=True)
    path = repo / FOLDER / "reviews" / f"{user['login']}.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", f"Owner adds review by {user['login']}")
    return yaml.safe_load(raw)["claims_sha256"]


def test_over_a_hundred_comment_only_claims_edits_leave_the_record_and_the_points_unchanged(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _land_conflicts_review(repo, pulls, CAROL)
    before_agreement = reviews.contributor_claim_agreement(repo / "papers")
    before_tally = reviews.review_tally(repo / "papers")
    assert before_agreement[ALICE["login"]]["conflicts"] >= 20
    assert before_tally["bob-reviewer"]["reviews"] == 1 and before_tally["carol-reviewer"]["reviews"] == 1
    _commit_claims_edits(repo, reviews.MAX_HISTORY_VERSIONS + 20, content=True)
    stale: list[dict[str, str]] = []
    assert reviews.contributor_claim_agreement(repo / "papers", stale_reviews=stale) == before_agreement
    assert reviews.review_tally(repo / "papers", stale_reviews=stale) == before_tally
    assert stale == []


def test_anchoring_costs_one_log_per_review_and_one_cat_file_whatever_the_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _land_conflicts_review(repo, pulls, CAROL)
    _commit_claims_edits(repo, 30, content=True)
    stale = reviews._stale_reviews(repo / FOLDER, (repo / FOLDER / "claims.yaml").read_bytes())
    assert sorted(stale) == ["bob-reviewer.yaml", "carol-reviewer.yaml"]
    parses: list[int] = []
    real_load = reviews._safe_load_no_aliases
    monkeypatch.setattr(reviews, "_safe_load_no_aliases", lambda text: parses.append(1) or real_load(text))
    spawned: list[Any] = []
    real_popen = subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spawned.append(a) or real_popen(*a, **k))
    history = reviews._FolderHistory(repo / FOLDER, stale)
    assert len(spawned) == 3 and not history.truncated and not history.mismatched
    assert len(parses) == 1  # both reviews reviewed the same version
    assert all(history.get(digest) is not None for digest in stale.values())


def test_a_review_whose_add_commit_blob_does_not_match_takes_the_bounded_fallback_and_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, pulls = _main_repo(tmp_path)
    _review_added_after_edits(repo, pulls, BOB, 5)
    monkeypatch.setattr(reviews, "MAX_HISTORY_VERSIONS", 3)
    stale: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale) == {}
    assert [s["reason"] for s in stale] == [reviews.NOT_SCANNED]
    stale = []
    assert reviews.contributor_claim_agreement(repo / "papers", stale_reviews=stale) == {}
    assert [s["reason"] for s in stale] == [reviews.NOT_SCANNED]
    monkeypatch.setattr(reviews, "MAX_HISTORY_VERSIONS", 100)
    stale = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale)["bob-reviewer"]["reviews"] == 1
    assert stale == []


def test_a_review_of_a_version_that_exists_nowhere_in_history_gets_its_own_reason(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["claims_sha256"] = "b" * 64
    doc["claims_content_sha256"] = "b" * 64
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    _git(repo, "commit", "-aqm", "Hand-edited review")
    stale: list[dict[str, str]] = []
    assert reviews.review_tally(repo / "papers", stale_reviews=stale) == {}
    assert [s["reason"] for s in stale] == [reviews.ANCHOR_MISMATCH]


def test_history_of_one_paper_is_dropped_before_the_next_paper_is_tallied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import weakref

    repo, pulls = _main_repo(tmp_path)
    second = "PMC1234567"
    folder2 = repo / "papers" / second[:7] / second
    folder2.mkdir(parents=True)
    for name, raw in _sample_core_blobs(pmcid=second, contributor=ALICE["login"]).items():
        (folder2 / name).write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "second paper")
    for folder, pmcid in ((repo / FOLDER, PMCID), (folder2, second)):
        for user in (BOB,):
            (folder / "reviews").mkdir(exist_ok=True)
            rev = yaml.safe_load(_review_bytes(repo / FOLDER, user)) if pmcid == PMCID else None
            if rev is None:
                claims_raw = (folder / "claims.yaml").read_bytes()
                claims = yaml.safe_load(claims_raw)["claims"]
                rev = {"schema_version": "review-0.1", "paper_id": pmcid,
                       "claims_sha256": hashlib.sha256(claims_raw).hexdigest(),
                       "provenance": {"reviewer": user["login"], "reviewer_id": user["id"], "model": "fake-model",
                                      "reviewed_at": "2026-12-06"},
                       "verdicts": [{"claim_id": c["claim_id"], "verdict": "agrees", "quote": QUOTE, "where": "Results"}
                                    for c in reviews.review_task(pmcid, user["id"], claims)]}
            (folder / "reviews" / f"{user['login']}.yaml").write_text(yaml.safe_dump(rev, sort_keys=False))
        path = folder / "claims.yaml"
        path.write_bytes(path.read_bytes() + b"edit: 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "reviews then edits")
    made: list[weakref.ref] = []
    alive_at_creation: list[bool] = []
    real_init = reviews._FolderHistory.__init__

    def spy(self: Any, paper_dir: Path, wanted: set[str]) -> None:
        alive_at_creation.append(any(r() is not None for r in made))
        made.append(weakref.ref(self))
        real_init(self, paper_dir, wanted)

    monkeypatch.setattr(reviews._FolderHistory, "__init__", spy)
    reviews.review_tally(repo / "papers", stale_reviews=[])
    assert len(made) == 2 and alive_at_creation == [False, False]


def test_a_claim_id_containing_data_supports_cannot_hide_duplicate_or_coverage_errors(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    path = repo / FOLDER / "reviews" / "bob-reviewer.yaml"
    path.parent.mkdir(exist_ok=True)
    doc = yaml.safe_load(_review_bytes(repo / FOLDER, BOB))
    for v in doc["verdicts"][:2]:
        v["claim_id"] = "fake_data_supports"
    path.write_text(yaml.safe_dump(doc, sort_keys=False))
    with pytest.raises(reviews.ReviewError, match="appears more than once"):
        reviews.review_tally(repo / "papers", stale_reviews=[])
    with pytest.raises(reviews.ReviewError, match="appears more than once"):
        reviews.contributor_claim_agreement(repo / "papers", stale_reviews=[])


def test_an_unreadable_data_yaml_is_named_and_does_not_make_the_tallies_raise(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    (repo / FOLDER / "data.yaml").write_text("provenance:\n  contributor_id: 7\ntables: null\n")
    listed: list[dict[str, str]] = []
    out = reviews.review_tally(repo / "papers", stale_reviews=[], data_changed_reviews=listed)
    assert out["bob-reviewer"]["reviews"] == 1
    assert [x["reason"] for x in listed] == [reviews.DATA_UNUSABLE]
    listed = []
    agree = reviews.contributor_claim_agreement(repo / "papers", stale_reviews=[], data_changed_reviews=listed)
    assert agree[ALICE["login"]]["checked"] == 10
    assert [x["reason"] for x in listed] == [reviews.DATA_UNUSABLE]


def test_claims_doc_at_refuses_a_symlinked_file_and_a_missing_file_matches_nothing(tmp_path: Path) -> None:
    folder = tmp_path / "plain" / "papers" / SHARD / PMCID
    folder.mkdir(parents=True)
    assert reviews.claims_doc_at(folder, hashlib.sha256(b"").hexdigest()) is None
    target = tmp_path / "elsewhere.yaml"
    target.write_bytes(_claims_bytes())
    (folder / "claims.yaml").symlink_to(target)
    assert reviews.claims_doc_at(folder, hashlib.sha256(_claims_bytes()).hexdigest()) is None


# ------------------------------------------------------------------ exact renames only; moves keep history; broken git raises


MALLORY = {"login": "mallory-bio", "id": 8008}
OTHER_PAPER = "PMC1234567"
OTHER_FOLDER = f"papers/{OTHER_PAPER[:7]}/{OTHER_PAPER}"


def _alice_then_mallory(tmp: Path) -> tuple[Path, dict[str, Any]]:
    """ALICE's paper lands first; MALLORY's own, similar paper (the fixture PMCID) is a pure add in a later merge."""
    repo = _init_repo_with_main(tmp / "repo")
    (repo / OTHER_FOLDER).mkdir(parents=True)
    for name, raw in _sample_core_blobs(pmcid=OTHER_PAPER, contributor=ALICE["login"]).items():
        (repo / OTHER_FOLDER / name).write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add the first paper")
    c1 = _git(repo, "rev-parse", "HEAD")
    (repo / FOLDER).mkdir(parents=True)
    core = _sample_core_blobs(contributor=MALLORY["login"])
    core["claims.yaml"] = _claims_bytes()
    for name, raw in core.items():
        (repo / FOLDER / name).write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Add the second paper, a pure add")
    c2 = _git(repo, "rev-parse", "HEAD")
    pulls = {
        c1: [{"number": 1, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": c1, "user": ALICE}],
        c2: [{"number": 2, "merged_at": "2026-12-05T00:00:00Z", "merge_commit_sha": c2, "user": MALLORY}],
    }
    return repo, pulls


def test_a_new_paper_that_resembles_an_existing_one_keeps_its_own_adder(tmp_path: Path) -> None:
    repo, pulls = _alice_then_mallory(tmp_path)
    api = FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls)
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == MALLORY["id"]
    assert gate.lookup_original_contributor_id(api, repo, OTHER_FOLDER) == ALICE["id"]


def test_two_similar_review_files_added_in_separate_commits_each_keep_their_own_adder(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _merge_review_to_main(repo, pulls, CAROL)
    api = FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls)
    assert gate.lookup_original_contributor_id(api, repo, f"{FOLDER}/reviews/bob-reviewer.yaml") == BOB["id"]
    assert gate.lookup_original_contributor_id(api, repo, f"{FOLDER}/reviews/carol-reviewer.yaml") == CAROL["id"]


def test_an_author_cannot_review_her_own_resembling_paper_after_renaming(tmp_path: Path) -> None:
    repo, pulls = _alice_then_mallory(tmp_path)
    renamed = {"login": "mallory-new", "id": MALLORY["id"]}
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, renamed)
    _refused(_check(api, repo, remote, head), "fail", "self-review refused")


def _paper_edit_pr(tmp: Path, repo: Path, pulls: dict[str, Any], user: dict[str, Any], new_paper: bytes, number: int) -> tuple[Any, str, str]:
    rel = f"{FOLDER}/paper.yaml"
    remote, head, shas = _make_bare_pr_remote(tmp, repo, number, {rel: new_paper})
    pr = {"number": number, "state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": head},
          "user": user, "changed_files": 1, "body": f"Paper: {PMCID}\nBlocked: none\n"}
    return FakeGitHubAPI(pr=pr, files=[{"filename": rel, "status": "modified", "sha": shas[rel]}], commit_pulls=pulls), remote, head


def test_another_contributor_cannot_take_over_a_resembling_paper_with_an_own_edit(tmp_path: Path) -> None:
    repo, pulls = _alice_then_mallory(tmp_path)
    paper = (repo / FOLDER / "paper.yaml").read_bytes()
    api, remote, head = _paper_edit_pr(tmp_path, repo, pulls, ALICE, paper.replace(b"mallory-bio", b"alice-bio"), 70)
    out = gate.run_check(api, repo, 70, "pull_request_target", expected_sha=head, remote_url=remote,
                         allow_local_remote=True, stage_runner=_stage)
    assert out is not None and out["verdict"] != "merge", _summary(out)


def test_an_exact_folder_move_is_followed_for_the_adder(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    moved = "papers/PMC9999/" + PMCID
    (repo / "papers" / "PMC9999").mkdir()
    _git(repo, "mv", FOLDER, moved)
    _git(repo, "commit", "-qm", "Move the folder")
    api = FakeGitHubAPI(pr={}, files=[], commit_pulls=pulls)
    assert gate.lookup_original_contributor_id(api, repo, moved) == ALICE["id"]


def test_moving_a_folder_keeps_its_stale_reviews_scored(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _edit_claims_on_main(repo)
    (repo / "papers" / "PMC9999").mkdir()
    _git(repo, "mv", FOLDER, "papers/PMC9999/" + PMCID)
    _git(repo, "commit", "-qm", "Move the folder")
    stale: list[dict[str, str]] = []
    out = reviews.review_tally(repo / "papers", stale_reviews=stale)
    assert out["bob-reviewer"]["reviews"] == 1 and stale == []


def test_a_broken_git_raises_instead_of_reading_as_missing_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    repo, pulls = _main_repo(tmp_path)
    _land_conflicts_review(repo, pulls, BOB)
    _edit_claims_on_main(repo)
    real_run = subprocess.run

    def fail(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[:1] == ["git"] and "log" in cmd:
            return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"fatal: detected dubious ownership in repository")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(reviews.subprocess, "run", fail)
    with pytest.raises(reviews.HistoryUnavailable, match="dubious ownership"):
        reviews.review_tally(repo / "papers", stale_reviews=[], invalid_reviews=[])
    with pytest.raises(reviews.HistoryUnavailable):
        reviews.contributor_claim_agreement(repo / "papers", stale_reviews=[], invalid_reviews=[])

    def not_a_repo(cmd: list[str], **kwargs: Any) -> Any:
        if cmd[:1] == ["git"] and "log" in cmd:
            return subprocess.CompletedProcess(cmd, 128, stdout=b"", stderr=b"fatal: not a git repository")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(reviews.subprocess, "run", not_a_repo)
    with pytest.raises(reviews.HistoryUnavailable, match="not a git repository"):
        reviews.review_tally(repo / "papers", stale_reviews=[])


def test_a_plain_folder_has_no_history_and_a_broken_git_link_raises(tmp_path: Path) -> None:
    folder, hashes = _history_folder(tmp_path, 2)
    assert set(reviews.claims_versions_from_git(folder, {hashes[0]})[0]) == {hashes[0]}
    plain = tmp_path / "plain" / "papers" / SHARD / PMCID
    plain.mkdir(parents=True)
    (plain / "claims.yaml").write_bytes(_claims_bytes())
    assert reviews.claims_versions_from_git(plain, {hashes[0]}) == ({}, False)
    (folder / ".git").rename(tmp_path / "moved.git")
    (folder / ".git").write_text(f"gitdir: {tmp_path / 'missing.git'}\n", encoding="utf-8")
    with pytest.raises(
        reviews.HistoryUnavailable,
        match=r"git log failed:.*(not a git repository|does not point to a valid repository)",
    ):
        reviews.claims_versions_from_git(folder, {hashes[0]})


def test_the_history_reader_keeps_its_framing_after_a_non_blob_entry(tmp_path: Path) -> None:
    folder, hashes = _history_folder(tmp_path, 6)
    commit = _git(folder, "rev-parse", "HEAD")
    _git(folder, "rm", "-q", "--cached", "claims.yaml")
    _git(folder, "update-index", "--add", "--cacheinfo", f"160000,{commit},claims.yaml")
    _git(folder, "commit", "-qm", "claims.yaml becomes a gitlink")
    _git(folder, "rm", "-q", "--cached", "claims.yaml")
    (folder / "claims.yaml").write_bytes(_claims_bytes() + b"# last\n")
    _git(folder, "add", "claims.yaml")
    _git(folder, "commit", "-qm", "claims.yaml is a file again")
    found, truncated = reviews.claims_versions_from_git(folder, {hashes[0], hashes[1]})
    assert set(found) == {hashes[0], hashes[1]} and not truncated


# ------------------------------------------------------------------ at most 20 review files per paper


def test_a_paper_with_twenty_review_files_takes_no_more_even_when_all_are_stale(tmp_path: Path) -> None:
    repo, pulls = _main_repo(tmp_path)
    review_dir = repo / FOLDER / "reviews"
    review_dir.mkdir()
    raw = _review_bytes(repo / FOLDER, BOB, claims_sha="a" * 64, claims_content_sha256="b" * 64)
    for i in range(gate.REVIEW_MAX_FILES):
        (review_dir / f"user{i:02d}.yaml").write_bytes(raw)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "Twenty stale reviews")
    assert gate._fresh_review_count(repo / FOLDER) == 0
    again = gate.classify_pr_files(
        [{"filename": f"{FOLDER}/reviews/{DAVE['login']}.yaml", "status": "added", "sha": "a" * 40}], 1, repo)
    assert again.kind == "fail" and "20" in again.reasons[0]
    api, remote, head = _open_review_pr(tmp_path, repo, pulls, DAVE)
    assert _summary(_check(api, repo, remote, head))["verdict"] == "fail"
    with pytest.raises(gate.GateError, match="20"):
        _merge(api, repo, remote, head)


# ------------------------------------------------------------------ an invalid review already on main does not block unrelated pull requests


def _staged_review_add(repo: Path, user: dict[str, Any], paper_yaml: bytes | None = None) -> tuple[gate.FileClassification, dict[str, bytes]]:
    rel = f"reviews/{user['login']}.yaml"
    cls = gate.FileClassification("review_add", PMCID, SHARD, FOLDER, {rel: {"filename": f"{FOLDER}/{rel}"}})
    core = _core()
    if paper_yaml is not None:
        core["paper.yaml"] = paper_yaml
    return cls, {**core, rel: _review_bytes(repo / FOLDER, user)}


def test_a_review_already_invalid_on_main_does_not_block_a_valid_review_but_a_new_one_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import a4b.site as site_mod

    repo, pulls = _main_repo(tmp_path)
    (repo / FOLDER / "reviews").mkdir()
    (repo / FOLDER / "reviews" / "zed-reviewer.yaml").write_text("x: 1\n")
    _stub_real_stage(monkeypatch, repo)
    monkeypatch.setattr(site_mod, "export_site_data", _tolerant_export({}))
    cls, blobs = _staged_review_add(repo, BOB)
    blobs["reviews/zed-reviewer.yaml"] = b"x: 1\n"
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert errs == [] and out is not None
    assert len(out["existing_invalid_reviews"]) == 1 and "zed-reviewer.yaml" in out["existing_invalid_reviews"][0]
    out, errs = gate._stage_and_check_entry(repo, cls, {**blobs, "reviews/bob-reviewer.yaml": b"x: 1\n"})
    assert out is None and any("bob-reviewer.yaml" in e for e in errs) and not any("zed-reviewer" in e for e in errs)


def test_a_pull_request_that_makes_a_valid_review_on_main_invalid_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import a4b.site as site_mod

    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    _stub_real_stage(monkeypatch, repo)
    monkeypatch.setattr(site_mod, "export_site_data", _tolerant_export({}))
    cls, blobs = _staged_review_add(repo, CAROL, _core()["paper.yaml"].replace(ALICE["login"].encode(), BOB["login"].encode()))
    blobs["reviews/bob-reviewer.yaml"] = (repo / FOLDER / "reviews" / "bob-reviewer.yaml").read_bytes()
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert out is None and any("bob-reviewer.yaml" in e and "is the paper's contributor" in e for e in errs)


# ------------------------------------------------------------------ the export writes out the reviews it left out


def test_the_export_writes_invalid_and_unscored_reviews_to_a_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import a4b.site as site_mod

    repo, pulls = _main_repo(tmp_path)
    _merge_review_to_main(repo, pulls, BOB)
    (repo / FOLDER / "reviews" / "zed-reviewer.yaml").write_text("x: 1\n")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    invalid = [{"path": str(repo / FOLDER / "reviews" / "zed-reviewer.yaml"), "reason": "schema problem"}]
    unscored = [{"path": str(repo / FOLDER / "reviews" / "bob-reviewer.yaml"), "reason": reviews.NOT_IN_HISTORY}]
    site_mod._write_review_exclusions_csv(out_dir / "review_exclusions.csv", repo / "papers", invalid=invalid,
                                          unscored=unscored, data_changed=[])
    rows = (out_dir / "review_exclusions.csv").read_text().splitlines()
    assert rows[0] == "review,outcome,reason"
    assert any(f"{FOLDER[len('papers/'):]}/reviews/zed-reviewer.yaml,invalid_left_out,schema problem" in r for r in rows)
    assert any("bob-reviewer.yaml,unscored," in r for r in rows)
