"""KAN-327 (KAN-293 Ticket 5b): trusted attribution trailer reader tests."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import ci_paper_gate as gate  # noqa: E402
from conftest import init_git_repo as _init_repo_with_main, run_git as _git  # noqa: E402

PMCID = "PMC9876543"
SHARD = PMCID[:7]
FOLDER = f"papers/{SHARD}/{PMCID}"
REVIEW_REL = f"{FOLDER}/reviews/alice-reviewer.yaml"
SHA_OTHER = "b" * 40

ALICE = {"id": 1001, "login": "alice-bio", "type": "User"}
BOB = {"id": 1002, "login": "bob-bio", "type": "User"}
APP_BOT = {"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "Bot"}
GH_ACTIONS_BOT = {"id": gate.GITHUB_ACTIONS_BOT_ID, "login": gate.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"}
READ_APP_BOT = {"id": gate.READ_APP_BOT_ID, "login": gate.READ_APP_BOT_LOGIN, "type": "Bot"}
GHOST_USER = {"id": gate.GHOST_USER_ID, "login": gate.GHOST_USER_LOGIN, "type": "User"}

pytestmark = pytest.mark.usefixtures("no_network")


class _BatchAttributionFakeAPI(gate.GitHubAPI):
    def __init__(
        self,
        repo: str = "Harlan144/Agents4Bio",
        *,
        pr: dict[str, Any] | None = None,
        prs_by_number: dict[int, dict[str, Any]] | None = None,
        files: list[dict[str, Any]] | None = None,
        commit_pulls: dict[str, list[dict[str, Any]]] | None = None,
        forbid_list_pr_files_on: set[int] | None = None,
        pr_errors: dict[int, int] | None = None,
    ) -> None:
        super().__init__(repo, token="fake-token")
        self.pr = dict(pr or {})
        self.prs_by_number = dict(prs_by_number or {})
        if self.pr and "number" in self.pr and self.pr["number"] not in self.prs_by_number:
            self.prs_by_number[int(self.pr["number"])] = self.pr
        self.files = list(files or [])
        self.commit_pulls = dict(commit_pulls or {})
        self.forbid_list_pr_files_on = set(forbid_list_pr_files_on or set())
        self.pr_errors = dict(pr_errors or {})
        self.get_pr_calls: list[int] = []

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        self.get_pr_calls.append(pr_number)
        if pr_number in self.pr_errors:
            status = self.pr_errors[pr_number]
            raise gate.GitHubHTTPError(status, f"HTTP {status} for PR #{pr_number}")
        if pr_number in self.prs_by_number:
            return dict(self.prs_by_number[pr_number])
        raise gate.GitHubHTTPError(404, f"PR #{pr_number} not found")

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        if pr_number in self.forbid_list_pr_files_on:
            raise AssertionError(f"list_pr_files must not be called for source PR #{pr_number}")
        return list(self.files)

    def list_commit_pulls(self, commit_sha: str) -> list[dict[str, Any]]:
        return list(self.commit_pulls.get(commit_sha, []))


def _sample_blobs(
    *,
    pmcid: str = PMCID,
    contributor: str = "alice-bio",
    pmid: str = "12345678",
    doi: str = "10.1234/t5b.2026",
) -> dict[str, bytes]:
    paper = (
        'schema_version: "0.4"\n'
        f'paper_id: "{pmcid}"\n'
        "kind: research\n"
        f'pmcid: "{pmcid}"\n'
        f'pmid: "{pmid}"\n'
        f'doi: "{doi}"\n'
        'title: "Synthetic batch attribution paper"\n'
        "year: 2026\n"
        'access_status: "open_access_reuse"\n'
        'license: "CC-BY-4.0"\n'
        "provenance:\n"
        f'  contributor: "{contributor}"\n'
        '  agent: "test-agent"\n'
        '  model: "test-model"\n'
    ).encode("utf-8")
    experiments = b'schema_version: "0.4"\nmodels: []\n'
    claims = yaml.safe_dump(
        {
            "schema_version": "0.4",
            "claims": [
                {
                    "claim_id": f"{pmcid}.c001",
                    "rests_on": "text",
                    "locator": {"quote": "Synthetic grounded sentence in paper."},
                }
            ],
            "citations": [],
        },
        sort_keys=False,
    ).encode("utf-8")
    return {"paper.yaml": paper, "experiments.yaml": experiments, "claims.yaml": claims}


def _commit_with_message(repo: Path, rel_files: dict[str, bytes], message: str) -> str:
    for rel, raw in rel_files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    _git(repo, "add", "-A")
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-q", "-F", "-"],
        input=message.encode("utf-8"),
        check=True,
    )
    return _git(repo, "rev-parse", "HEAD")


def _bot_pr(
    commit_sha: str,
    *,
    number: int = 200,
    user: dict[str, Any] = APP_BOT,
    merged_at: str | None = "2026-12-12T00:00:00Z",
    merge_commit_sha: str | None = None,
    base_ref: str = "main",
    head_ref: str = "bot/batch-merge-142-abcdef012345",
    head_repo_full_name: str | None = "Harlan144/Agents4Bio",
    omit_head_repo: bool = False,
) -> dict[str, Any]:
    head: dict[str, Any] = {"ref": head_ref}
    if not omit_head_repo:
        head["repo"] = None if head_repo_full_name is None else {"full_name": head_repo_full_name}
    return {
        "number": number,
        "merged_at": merged_at,
        "merge_commit_sha": commit_sha if merge_commit_sha is None else merge_commit_sha,
        "base": {"ref": base_ref},
        "head": head,
        "user": dict(user),
    }


def _make_bare_pr_remote(
    tmp_path: Path,
    base_repo: Path,
    pr_number: int,
    files_to_write: dict[str, bytes],
) -> tuple[str, str, dict[str, str]]:
    remote = tmp_path / f"remote_{pr_number}.git"
    work = tmp_path / f"work_{pr_number}"
    subprocess.run(["git", "clone", "-q", "--bare", str(base_repo), str(remote)], check=True)
    subprocess.run(["git", "clone", "-q", str(base_repo), str(work)], check=True)
    _git(work, "config", "user.name", "Contributor")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-qb", f"pr-{pr_number}")
    for rel, content in files_to_write.items():
        p = work / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", f"PR {pr_number}")
    head_sha = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(remote), f"HEAD:refs/pull/{pr_number}/head")
    blob_shas = {rel: _git(work, "rev-parse", f"HEAD:{rel}") for rel in files_to_write}
    return str(remote), head_sha, blob_shas


def _fake_stage_ok(_repo_root: Path, _cls: gate.FileClassification, raw_blobs: dict[str, bytes]) -> tuple[dict[str, Any], list[str]]:
    docs = {name[:-5]: yaml.safe_load(raw_blobs[name].decode("utf-8")) for name in gate.ENTRY_FILES}
    return {"docs": docs, "check_paper": {"result": "passed"}}, []


# ---------------------------------------------------------------- valid bot batch-merge attribution


def test_valid_bot_batch_merge_pr_resolves_contributor_and_never_reads_orig_files(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _sample_blobs()
    msg = (
        "Automated trusted paper gate partial merge (PR #142, 22 papers).\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/{k}": v for k, v in blobs.items()}, msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
        forbid_list_pr_files_on={142},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == ALICE["id"]
    assert api.get_pr_calls == [142]


def test_valid_bot_batch_merge_pr_resolves_review_yaml_and_survives_exact_move(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _sample_blobs()
    paper_sha = _commit_with_message(
        repo,
        {f"{FOLDER}/{k}": v for k, v in blobs.items()},
        "Add paper (#10)\n\nA4B-Source-PR: #10\n" f"A4B-Contributor-Id: {ALICE['id']}\n",
    )
    review_sha = _commit_with_message(
        repo,
        {REVIEW_REL: b'schema_version: "0.4"\n'},
        "Add review (#11)\n\nA4B-Source-PR: #11\n" f"A4B-Contributor-Id: {BOB['id']}\n",
    )
    moved_folder = f"papers/PMC9999/{PMCID}"
    (repo / "papers" / "PMC9999").mkdir(parents=True)
    _git(repo, "mv", FOLDER, moved_folder)
    _git(repo, "commit", "-qm", "Move folder cleanly")

    api = _BatchAttributionFakeAPI(
        prs_by_number={
            10: {"number": 10, "user": ALICE},
            11: {"number": 11, "user": BOB},
        },
        commit_pulls={
            paper_sha: [_bot_pr(paper_sha, number=201, head_ref="bot/batch-merge-10-111111111111")],
            review_sha: [_bot_pr(review_sha, number=202, head_ref="bot/batch-merge-11-222222222222")],
        },
        forbid_list_pr_files_on={10, 11},
    )
    assert gate.lookup_original_contributor_id(api, repo, moved_folder) == ALICE["id"]
    assert gate.lookup_original_contributor_id(api, repo, f"{moved_folder}/reviews/alice-reviewer.yaml") == BOB["id"]


# ---------------------------------------------------------------- spoofed / unauthorized actor / wrong branch rejection


def test_forged_trailers_on_human_pr_fail_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _sample_blobs()
    msg = (
        "Mallory PR with spoofed trailers\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/{k}": v for k, v in blobs.items()}, msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={
            add_sha: [
                {
                    "number": 300,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": add_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": "mallory/spoof", "repo": {"full_name": "Harlan144/Agents4Bio"}},
                    "user": BOB,
                }
            ]
        },
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.get_pr_calls == []


def test_human_pr_on_bot_batch_branch_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, "Human branch spoof")
    api = _BatchAttributionFakeAPI(
        commit_pulls={
            add_sha: [
                {
                    "number": 301,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": add_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": "bot/batch-merge-142-abcdef012345", "repo": {"full_name": "Harlan144/Agents4Bio"}},
                    "user": BOB,
                }
            ]
        }
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


@pytest.mark.parametrize(
    ("actor", "branch"),
    [
        (GH_ACTIONS_BOT, "bot/batch-merge-142-abcdef012345"),
        (READ_APP_BOT, "bot/batch-merge-142-abcdef012345"),
        (APP_BOT, "trusted-verifications/update"),
        (APP_BOT, "bot/other-merge-142"),
        (APP_BOT, "main"),
        ({"id": gate.APP_BOT_ID, "login": gate.APP_BOT_LOGIN, "type": "User"}, "bot/batch-merge-142-abcdef012345"),
        ({"id": gate.APP_BOT_ID, "login": gate.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"}, "bot/batch-merge-142-abcdef012345"),
        ({"id": gate.APP_BOT_ID, "type": "Bot"}, "bot/batch-merge-142-abcdef012345"),
        ({"id": gate.APP_BOT_ID, "login": None, "type": "Bot"}, "bot/batch-merge-142-abcdef012345"),
        ({"id": gate.APP_BOT_ID, "login": "", "type": "Bot"}, "bot/batch-merge-142-abcdef012345"),
        ({"id": 99999999, "login": "rogue[bot]", "type": "Bot"}, "bot/batch-merge-142-abcdef012345"),
    ],
)
def test_disallowed_bot_actor_or_branch_always_fails_closed(
    tmp_path: Path,
    actor: dict[str, Any],
    branch: str,
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Automated merge\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={add_sha: [_bot_pr(add_sha, user=actor, head_ref=branch)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.get_pr_calls == []


# ---------------------------------------------------------------- PR metadata & trailer validation failures


def test_bot_pr_metadata_mismatches_fail_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Automated trusted paper gate partial merge (PR #142).\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)

    bad_prs = [
        _bot_pr(add_sha, merged_at=None),
        _bot_pr(add_sha, merge_commit_sha=SHA_OTHER),
        _bot_pr(add_sha, base_ref="develop"),
        _bot_pr(add_sha, head_repo_full_name="attacker/Agents4Bio"),
        _bot_pr(add_sha, head_repo_full_name=None),
        _bot_pr(add_sha, omit_head_repo=True),
    ]
    for bad in bad_prs:
        api = _BatchAttributionFakeAPI(
            prs_by_number={142: {"number": 142, "user": ALICE}},
            commit_pulls={add_sha: [bad]},
        )
        assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


@pytest.mark.parametrize(
    "bad_msg",
    [
        "Missing both trailers\n",
        f"Missing source PR\n\nA4B-Contributor-Id: {ALICE['id']}\n",
        "Missing contributor id\n\nA4B-Source-PR: #142\n",
        f"Duplicate same contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {ALICE['id']}\nA4B-Contributor-Id: {ALICE['id']}\n",
        f"Conflicting contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {ALICE['id']}\nA4B-Contributor-Id: {BOB['id']}\n",
        f"Case-variant duplicate contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {ALICE['id']}\na4b-contributor-id: {BOB['id']}\n",
        f"Duplicate source PR\n\nA4B-Source-PR: #142\nA4B-Source-PR: #142\nA4B-Contributor-Id: {ALICE['id']}\n",
        f"Conflicting source PR\n\nA4B-Source-PR: #142\nA4B-Source-PR: #143\nA4B-Contributor-Id: {ALICE['id']}\n",
        "Non-int contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: alice\n",
        "Zero contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: 0\n",
        "Negative contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: -1001\n",
        "Leading zero contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: 01001\n",
        f"Ghost contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {gate.GHOST_USER_ID}\n",
        f"App bot contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {gate.APP_BOT_ID}\n",
        f"Actions bot contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {gate.GITHUB_ACTIONS_BOT_ID}\n",
        f"Read app bot contributor\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {gate.READ_APP_BOT_ID}\n",
        f"Missing hash on source PR\n\nA4B-Source-PR: 142\nA4B-Contributor-Id: {ALICE['id']}\n",
        f"Zero source PR\n\nA4B-Source-PR: #0\nA4B-Contributor-Id: {ALICE['id']}\n",
        f"Negative source PR\n\nA4B-Source-PR: #-5\nA4B-Contributor-Id: {ALICE['id']}\n",
        f"Indented trailer\n\nA4B-Source-PR: #142\n  A4B-Contributor-Id: {ALICE['id']}\n",
        f"Folded continuation\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {ALICE['id']}\n  {BOB['id']}\n",
        f"Wrong key case\n\nA4B-Source-PR: #142\na4b-contributor-id: {ALICE['id']}\n",
        f"Trailers in body paragraph\n\nA4B-Source-PR: #142\nA4B-Contributor-Id: {ALICE['id']}\n\nTrailing non-trailer body paragraph.\n",
    ],
)
def test_malformed_or_ambiguous_trailers_fail_closed(tmp_path: Path, bad_msg: str) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, bad_msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={
            142: {"number": 142, "user": ALICE},
            143: {"number": 143, "user": BOB},
        },
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


@pytest.mark.parametrize(
    "orig_pr_obj",
    [
        None,  # 404 from get_pr
        {"number": 142, "user": BOB},  # user id mismatch
        {"number": 142, "user": GHOST_USER},
        {"number": 142, "user": APP_BOT},
        {"number": 142, "user": GH_ACTIONS_BOT},
        {"number": 142, "user": READ_APP_BOT},
        {"number": 142, "user": {"id": ALICE["id"], "login": "alice-bot[bot]", "type": "Bot"}},
        {"number": 999, "user": ALICE},  # unexpected PR number mismatch
    ],
)
def test_source_pr_crosscheck_failures_fail_closed(
    tmp_path: Path,
    orig_pr_obj: dict[str, Any] | None,
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Automated merge\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    prs_by_number = {142: orig_pr_obj} if orig_pr_obj is not None else {}
    api = _BatchAttributionFakeAPI(
        prs_by_number=prs_by_number,
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


def test_source_pr_pointing_to_bot_pr_itself_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Self-referential trailer\n\n"
        "A4B-Source-PR: #200\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={200: {"number": 200, "user": ALICE}},
        commit_pulls={add_sha: [_bot_pr(add_sha, number=200)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


# ---------------------------------------------------------------- first-parent main enforcement


def test_non_first_parent_branch_commit_is_bypassed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    _git(repo, "checkout", "-qb", "side-spoof")
    side_msg = (
        "Side branch commit with trailers\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    side_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, side_msg)

    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-qm", "Merge side-spoof without trailers", "side-spoof")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    assert side_sha != merge_sha

    # Even if commit_pulls grants a bot PR on side_sha, first-parent main sees merge_sha only.
    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={
            side_sha: [_bot_pr(side_sha)],
            merge_sha: [_bot_pr(merge_sha)],  # merge_sha itself lacks trailers -> None
        },
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


def test_first_parent_merge_commit_with_valid_bot_pr_and_trailers_resolves(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    _git(repo, "checkout", "-qb", "side-work")
    side_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, "Side add")

    _git(repo, "checkout", "-q", "main")
    merge_msg = (
        "Automated merge on main\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    _git(repo, "merge", "--no-ff", "-q", "-m", merge_msg, "side-work")
    merge_sha = _git(repo, "rev-parse", "HEAD")
    assert side_sha != merge_sha

    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={merge_sha: [_bot_pr(merge_sha)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == ALICE["id"]


# ---------------------------------------------------------------- normal human PR & dependent gate flow


def test_normal_human_pr_attribution_unaffected(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    add_sha = _commit_with_message(
        repo,
        {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]},
        f"Add paper {PMCID} (#55)",
    )
    api = _BatchAttributionFakeAPI(
        commit_pulls={
            add_sha: [
                {"number": 55, "merged_at": "2026-12-04T00:00:00Z", "merge_commit_sha": add_sha, "user": {"id": 1001}},
            ]
        }
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) == 1001
    assert api.get_pr_calls == []


def test_multiple_merged_prs_on_same_commit_sha_fail_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Automated merge\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    bot_p = _bot_pr(add_sha, number=200)
    bot_p2 = _bot_pr(add_sha, number=201, head_ref="bot/batch-merge-143-999999999999")
    human_p = {
        "number": 202,
        "merged_at": "2026-12-12T01:00:00Z",
        "merge_commit_sha": add_sha,
        "base": {"ref": "main"},
        "head": {"ref": "bob/patch", "repo": {"full_name": "Harlan144/Agents4Bio"}},
        "user": BOB,
    }
    unmerged_p = _bot_pr(add_sha, number=203, merged_at=None)
    other_sha_p = _bot_pr(add_sha, number=204, merge_commit_sha=SHA_OTHER)

    for pulls in ([bot_p, human_p], [human_p, bot_p], [bot_p, bot_p2]):
        api = _BatchAttributionFakeAPI(
            prs_by_number={142: {"number": 142, "user": ALICE}},
            commit_pulls={add_sha: pulls},
        )
        assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
        assert api.get_pr_calls == []

    api_unique = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={add_sha: [unmerged_p, bot_p, other_sha_p]},
    )
    assert gate.lookup_original_contributor_id(api_unique, repo, FOLDER) == ALICE["id"]


def test_trailers_parsed_only_from_final_non_blank_paragraph(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    ok_msg = (
        "Automated merge\n\n"
        "Body paragraph describing batch.\n\n"
        "Co-authored-by: Alice <user@example.org>\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n\n\n"
    )
    ok_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, ok_msg)
    ok_api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={ok_sha: [_bot_pr(ok_sha)]},
    )
    assert gate.lookup_original_contributor_id(ok_api, repo, FOLDER) == ALICE["id"]

    # Human commit with spoofed trailers in an earlier body paragraph must still fail closed.
    repo_human = _init_repo_with_main(tmp_path / "repo_human")
    human_msg = (
        "Human PR\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n\n"
        "Trailing human prose.\n"
    )
    human_sha = _commit_with_message(repo_human, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, human_msg)
    human_api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={
            human_sha: [
                {
                    "number": 305,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": human_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": "bob/paper", "repo": {"full_name": "Harlan144/Agents4Bio"}},
                    "user": BOB,
                }
            ]
        },
    )
    assert gate.lookup_original_contributor_id(human_api, repo_human, FOLDER) is None
    assert human_api.get_pr_calls == []


def test_dependent_edit_routes_to_merge_when_valid_and_flag_when_failed_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    blobs = _sample_blobs()
    msg = (
        "Automated trusted paper gate partial merge (PR #142).\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/{k}": v for k, v in blobs.items()}, msg)

    edited_claims = blobs["claims.yaml"] + b"# contributor update\n"
    remote, head_sha, shas = _make_bare_pr_remote(tmp_path, repo, 310, {f"{FOLDER}/claims.yaml": edited_claims})
    files = [{"filename": f"{FOLDER}/claims.yaml", "status": "modified", "sha": shas[f"{FOLDER}/claims.yaml"]}]
    edit_pr = {
        "number": 310,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": ALICE,
        "commits": 1,
        "changed_files": 1,
        "body": f"Paper: {PMCID}\nBlocked: none\n",
    }

    ok_api = _BatchAttributionFakeAPI(
        pr=edit_pr,
        prs_by_number={142: {"number": 142, "user": ALICE}, 310: edit_pr},
        files=files,
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
        forbid_list_pr_files_on={142},
    )
    out_ok = gate.run_check(
        ok_api, repo, 310, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_ok is not None and out_ok["verdict"] == "merge"

    # When attribution fails closed (e.g. github-actions[bot] PR), the edit becomes a suggestion (needs owner/contributor approval).
    bad_api = _BatchAttributionFakeAPI(
        pr=edit_pr,
        prs_by_number={142: {"number": 142, "user": ALICE}, 310: edit_pr},
        files=files,
        commit_pulls={add_sha: [_bot_pr(add_sha, user=GH_ACTIONS_BOT)]},
    )
    out_suggest = gate.run_check(
        bad_api, repo, 310, "pull_request_target",
        expected_sha=head_sha, remote_url=remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_suggest is not None and out_suggest["verdict"] == "suggest"

    # For data_add, failed-closed attribution routes directly to flag (owner review).
    data_yaml = (
        'schema_version: "0.4"\n'
        f'paper_id: "{PMCID}"\n'
        "provenance:\n"
        f'  contributor: "{ALICE["login"]}"\n'
        f'  contributor_id: {ALICE["id"]}\n'
    ).encode("utf-8")
    d_remote, d_head, d_shas = _make_bare_pr_remote(tmp_path, repo, 311, {f"{FOLDER}/data.yaml": data_yaml})
    d_files = [{"filename": f"{FOLDER}/data.yaml", "status": "added", "sha": d_shas[f"{FOLDER}/data.yaml"]}]
    data_pr = {
        "number": 311,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": d_head},
        "user": ALICE,
        "commits": 1,
        "changed_files": 1,
        "body": f"Paper: {PMCID}\nBlocked: none\n",
    }
    bad_data_api = _BatchAttributionFakeAPI(
        pr=data_pr,
        prs_by_number={142: {"number": 142, "user": ALICE}, 311: data_pr},
        files=d_files,
        commit_pulls={add_sha: [_bot_pr(add_sha, user=READ_APP_BOT)]},
    )
    out_data_flag = gate.run_check(
        bad_data_api, repo, 311, "pull_request_target",
        expected_sha=d_head, remote_url=d_remote, allow_local_remote=True, stage_runner=_fake_stage_ok,
    )
    assert out_data_flag is not None and out_data_flag["verdict"] == "flag"


@pytest.mark.parametrize(
    ("head_ref", "head_repo"),
    [
        ("bot/batch-merge-spoof", {"full_name": "contributor/Agents4Bio"}),
        ("trusted-verifications/update", {"full_name": "contributor/Agents4Bio"}),
        ("bot/batch-merge-spoof", None),
    ],
)
def test_human_fork_pr_on_reserved_branch_name_resolves_to_author(
    tmp_path: Path,
    head_ref: str,
    head_repo: dict[str, str] | None,
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    contributor = {"id": 12345, "login": "contributor", "type": "User"}
    add_sha = _commit_with_message(
        repo,
        {f"{FOLDER}/reviews/contributor.yaml": b"reviewer: contributor\n"},
        "Add review from fork",
    )
    api = _BatchAttributionFakeAPI(
        commit_pulls={
            add_sha: [
                {
                    "number": 410,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": add_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": head_ref, "repo": head_repo},
                    "user": contributor,
                }
            ]
        }
    )
    assert gate.lookup_original_contributor_id(api, repo, f"{FOLDER}/reviews/contributor.yaml") == 12345
    assert api.get_pr_calls == []


def test_human_fork_pr_on_reserved_branch_with_trailers_still_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    contributor = {"id": 12345, "login": "contributor", "type": "User"}
    msg = (
        "Fork PR with spoofed trailers\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": ALICE}},
        commit_pulls={
            add_sha: [
                {
                    "number": 411,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": add_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": "bot/batch-merge-spoof", "repo": {"full_name": "contributor/Agents4Bio"}},
                    "user": contributor,
                }
            ]
        },
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.get_pr_calls == []


def test_same_repo_human_pr_on_trusted_verifications_branch_fails_closed(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, "Same-repo branch")
    api = _BatchAttributionFakeAPI(
        commit_pulls={
            add_sha: [
                {
                    "number": 412,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": add_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": "trusted-verifications/update", "repo": {"full_name": "Harlan144/Agents4Bio"}},
                    "user": BOB,
                }
            ]
        }
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None


@pytest.mark.parametrize("status_code", [404, 410, 422])
def test_source_pr_missing_or_unprocessable_http_errors_return_none(tmp_path: Path, status_code: int) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Automated merge\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    api = _BatchAttributionFakeAPI(
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
        pr_errors={142: status_code},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.get_pr_calls == [142]


@pytest.mark.parametrize("status_code", [403, 500])
def test_source_pr_transient_or_auth_http_errors_propagate(tmp_path: Path, status_code: int) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    msg = (
        "Automated merge\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {ALICE['id']}\n"
    )
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    api = _BatchAttributionFakeAPI(
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
        pr_errors={142: status_code},
    )
    with pytest.raises(gate.GitHubHTTPError) as exc_info:
        gate.lookup_original_contributor_id(api, repo, FOLDER)
    assert exc_info.value.status_code == status_code
    assert api.get_pr_calls == [142]


@pytest.mark.parametrize(
    ("bot_user", "head_ref"),
    [
        (GH_ACTIONS_BOT, "update/paper"),
        (READ_APP_BOT, "update/paper"),
        ({"id": 49699333, "login": "dependabot[bot]", "type": "Bot"}, "dependabot/pip/pkg"),
        ({"id": 88888888, "login": "custom-app", "type": "Bot"}, "feature/normal-branch"),
    ],
)
def test_non_app_bot_actor_on_normal_pr_never_takes_human_path(
    tmp_path: Path,
    bot_user: dict[str, Any],
    head_ref: str,
) -> None:
    repo = _init_repo_with_main(tmp_path / "repo")
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, "Normal bot commit")
    api = _BatchAttributionFakeAPI(
        commit_pulls={
            add_sha: [
                {
                    "number": 420,
                    "merged_at": "2026-12-12T00:00:00Z",
                    "merge_commit_sha": add_sha,
                    "base": {"ref": "main"},
                    "head": {"ref": head_ref, "repo": {"full_name": "Harlan144/Agents4Bio"}},
                    "user": bot_user,
                }
            ]
        }
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.get_pr_calls == []


@pytest.mark.parametrize(
    "disallowed_id",
    [
        gate.GHOST_USER_ID,
        gate.APP_BOT_ID,
        gate.GITHUB_ACTIONS_BOT_ID,
        gate.READ_APP_BOT_ID,
    ],
)
def test_trailer_parser_refuses_bot_and_ghost_contributor_ids(tmp_path: Path, disallowed_id: int) -> None:
    msg = (
        "Automated merge\n\n"
        "A4B-Source-PR: #142\n"
        f"A4B-Contributor-Id: {disallowed_id}\n"
    )
    assert gate._parse_batch_attribution_trailers(msg) is None

    repo = _init_repo_with_main(tmp_path / "repo")
    add_sha = _commit_with_message(repo, {f"{FOLDER}/paper.yaml": _sample_blobs()["paper.yaml"]}, msg)
    api = _BatchAttributionFakeAPI(
        prs_by_number={142: {"number": 142, "user": {"id": disallowed_id, "login": "actor", "type": "Bot"}}},
        commit_pulls={add_sha: [_bot_pr(add_sha)]},
    )
    assert gate.lookup_original_contributor_id(api, repo, FOLDER) is None
    assert api.get_pr_calls == []

