"""KAN-240 (+ KAN-241 #2): merge gate rate bounds, sweep last-page comments, duplicate-rescan sticky, site export timeout."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
import time
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402
from test_kan187_paper_gate import (  # noqa: E402
    FOLDER,
    PMCID,
    FakeGitHubAPI,
    _fake_stage_ok,
    _git,
    _init_repo_with_main,
    _sample_yaml_blobs,
)


pytestmark = pytest.mark.usefixtures("no_network")

def _iso_ago(minutes: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_bare_pr_remote_local(
    tmp_path: Path,
    repo: Path,
    folder: str,
    blobs: dict[str, bytes],
    *,
    pr_number: int = 10,
) -> tuple[Path, str, list[dict[str, Any]]]:
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--bare", str(repo), str(bare))
    _git(repo, "remote", "add", "origin", str(bare))

    work = tmp_path / "pr_work"
    _git(tmp_path, "clone", str(bare), str(work))
    _git(work, "config", "user.name", "Submitter")
    _git(work, "config", "user.email", "user@example.org")
    _git(work, "checkout", "-b", f"pr-{pr_number}")
    for rel, content in blobs.items():
        dest = work / folder / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(content)
    _git(work, "add", ".")
    _git(work, "commit", "-m", f"Add {folder}")
    _git(work, "push", "origin", f"HEAD:refs/pull/{pr_number}/head")
    head_sha = _git(work, "rev-parse", "HEAD").strip()

    import hashlib

    files = []
    for rel, content in blobs.items():
        files.append(
            {
                "filename": f"{folder}/{rel}",
                "status": "added",
                "sha": hashlib.sha1(b"blob " + str(len(content)).encode() + b"\x00" + content).hexdigest(),
            }
        )
    return bare, head_sha, files


class _SpyPreflightAPI(FakeGitHubAPI):
    def __init__(self, *args: Any, recent_runs: list[dict[str, Any]] | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[str] = []
        self.recent_workflow_runs = list(recent_runs or [])

    def get_pr(self, pr_number: int) -> dict[str, Any]:
        self.calls.append("get_pr")
        return super().get_pr(pr_number)

    def get_comment(self, comment_id: int) -> dict[str, Any]:
        self.calls.append("get_comment")
        return super().get_comment(comment_id)

    def list_recent_workflow_runs(self, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("list_recent_workflow_runs")
        return list(self.recent_workflow_runs)


class _SpyGateCheckAPI(FakeGitHubAPI):
    def __init__(
        self,
        *args: Any,
        recent_runs: list[dict[str, Any]] | None = None,
        closed_prs: list[dict[str, Any]] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.calls: list[str] = []
        self.recent_workflow_runs = list(recent_runs or [])
        self.recent_closed_prs = list(closed_prs or [])

    def list_pr_files(self, pr_number: int, max_files: int = gate.MAX_PR_FILES) -> list[dict[str, Any]]:
        self.calls.append("list_pr_files")
        return super().list_pr_files(pr_number, max_files=max_files)

    def list_recent_workflow_runs(self, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("list_recent_workflow_runs")
        return list(self.recent_workflow_runs)

    def list_recent_closed_prs(self, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append("list_recent_closed_prs")
        return list(self.recent_closed_prs)


# ---------------------------------------------------------------- 1. Per-commenter trigger bound in preflight


def test_preflight_per_commenter_cap_and_fast_reject(monkeypatch: pytest.MonkeyPatch) -> None:
    head_sha = "a" * 40
    pr = {"number": 5, "state": "open", "draft": False, "head": {"sha": head_sha}}
    ts = _iso_ago(2)
    comment = {
        "id": 99,
        "created_at": ts,
        "updated_at": ts,
        "author_association": "CONTRIBUTOR",
        "user": {"login": "alice", "id": 1001, "type": "User"},
        "body": f"a4b-approve {head_sha}",
    }

    # 14 recent runs (< 15 cap) -> allowed
    under_runs = [{"id": i, "created_at": _iso_ago(10)} for i in range(14)]
    api_ok = _SpyPreflightAPI("owner/repo", pr=pr, comments={99: comment}, recent_runs=under_runs)
    assert gate.run_preflight(api_ok, 5, 99) is True

    # Current GITHUB_RUN_ID excluded so 14 others + current (15 total) still passes; 15 others hits cap
    monkeypatch.setenv("GITHUB_RUN_ID", "9999")
    at_cap_runs = [{"id": i, "created_at": _iso_ago(5)} for i in range(15)] + [
        {"id": 9999, "created_at": _iso_ago(1)}
    ]
    api_cap = _SpyPreflightAPI("owner/repo", pr=pr, comments={99: comment}, recent_runs=at_cap_runs)
    assert gate.run_preflight(api_cap, 5, 99) is False

    # Old runs (>1h ago) do not count toward the 1h cap
    old_runs = [{"id": i, "created_at": _iso_ago(120)} for i in range(25)]
    api_old = _SpyPreflightAPI("owner/repo", pr=pr, comments={99: comment}, recent_runs=old_runs)
    assert gate.run_preflight(api_old, 5, 99) is True

    # Owner / OWNER association exempt even with 30 recent runs
    owner_comment = {**comment, "author_association": "OWNER", "user": {"login": "owner", "id": 1, "type": "User"}}
    api_owner = _SpyPreflightAPI(
        "owner/repo", pr=pr, comments={99: owner_comment}, recent_runs=[{"id": i, "created_at": _iso_ago(3)} for i in range(30)]
    )
    assert gate.run_preflight(api_owner, 5, 99) is True

    # Event payload fast-reject on invalid comment body spends 0 API calls
    api_zero = _SpyPreflightAPI("owner/repo", pr=pr, comments={99: comment}, recent_runs=at_cap_runs)
    assert (
        gate.run_preflight(
            api_zero,
            5,
            99,
            event_payload={"comment": {"user": {"login": "alice", "id": 1001, "type": "User"}, "body": "a4b-approve bad"}},
        )
        is False
    )
    assert api_zero.calls == []

    # Event payload rate-limit block skips get_pr and get_comment
    api_fast_cap = _SpyPreflightAPI("owner/repo", pr=pr, comments={99: comment}, recent_runs=at_cap_runs)
    assert gate.run_preflight(api_fast_cap, 5, 99, event_payload={"comment": comment}) is False
    assert api_fast_cap.calls == ["list_recent_workflow_runs"]


# ---------------------------------------------------------------- 2. Per-account pull_request_target bound (merges exempt)


def _own_pr(number: int, **extra: Any) -> dict[str, Any]:
    return {"number": number, "base": {"repo": {"url": "https://api.github.com/repos/owner/repo"}}, **extra}


def _pushbound_api(runs: list[dict[str, Any]], closed: list[dict[str, Any]] | None = None) -> "_SpyGateCheckAPI":
    return _SpyGateCheckAPI("owner/repo", recent_runs=runs, closed_prs=closed or [])


def test_pushbound_counts_the_triggering_account_and_preserves_merges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_RUN_ID", "77777")

    spam_runs = [
        {"id": i, "created_at": _iso_ago(10), "conclusion": "failure", "pull_requests": [_own_pr(100 + i)]}
        for i in range(60)
    ] + [{"id": 77777, "created_at": _iso_ago(1), "conclusion": None, "pull_requests": [_own_pr(10)]}]
    api_blocked = _pushbound_api(spam_runs)
    assert gate.run_pushbound(api_blocked, "alice-bio") is False
    assert api_blocked.calls == ["list_recent_workflow_runs"]

    under = _pushbound_api(spam_runs[:59])
    assert gate.run_pushbound(under, "alice-bio") is True
    assert under.calls == ["list_recent_workflow_runs"]

    # 65 successful merged PRs (realistic GitHub REST shape: static name, run-name in display_title, [] pull_requests)
    merged_runs = [
        {
            "id": i,
            "created_at": _iso_ago(15),
            "conclusion": "success",
            "name": "Paper gate",
            "display_title": f"Paper gate #{200 + i} {'a' * 40}",
            "pull_requests": [],
        }
        for i in range(65)
    ]
    closed_merged = [{"number": 200 + i, "merged_at": _iso_ago(12)} for i in range(65)]
    assert gate.run_pushbound(_pushbound_api(merged_runs, closed_merged), "alice-bio") is True

    # 1 merged PR excuses at most 1 successful run; 60 failed runs on that same PR still trigger the bound
    same_pr_spam = [{"id": 500, "created_at": _iso_ago(10), "conclusion": "success", "pull_requests": [_own_pr(200)]}] + [
        {"id": 600 + i, "created_at": _iso_ago(5), "conclusion": "cancelled", "pull_requests": [_own_pr(200)]}
        for i in range(60)
    ]
    same = _pushbound_api(same_pr_spam, [{"number": 200, "merged_at": _iso_ago(9)}])
    assert gate.run_pushbound(same, "alice-bio") is False

    # the owner login is never counted and costs no API call
    api_owner = _pushbound_api(spam_runs)
    assert gate.run_pushbound(api_owner, "owner") is True
    assert api_owner.calls == []
    # any other actor is counted
    assert gate.run_pushbound(api_owner, "someone") is False

    with pytest.raises(gate.GateError):
        gate.run_pushbound(api_owner, "bad login;rm")


def test_pushbound_queries_the_runs_of_the_actor_not_the_pr_author(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runs API `actor=` filter matches the account that triggered a run. A second account pushing onto
    the author's PR is therefore counted against that second account and never against the author."""
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    now_runs = {
        "mallory2": [{"id": i, "created_at": _iso_ago(5), "conclusion": "failure", "pull_requests": [_own_pr(300 + i)]} for i in range(60)],
        "mallory": [{"id": 900, "created_at": _iso_ago(50), "conclusion": "success", "pull_requests": [_own_pr(300)]}],
    }

    class _ActorFilterAPI(_SpyGateCheckAPI):
        def list_recent_workflow_runs(self, *, actor: str, event: str, since_iso: str, per_page: int = 100) -> list[dict[str, Any]]:
            self.calls.append(f"runs:{actor}:{event}")
            return list(now_runs.get(actor, []))

    api = _ActorFilterAPI("owner/repo")
    assert gate.run_pushbound(api, "mallory2") is False
    assert gate.run_pushbound(api, "mallory") is True
    assert api.calls[0] == "runs:mallory2:pull_request_target"
    assert "runs:mallory:pull_request_target" in api.calls


def test_run_check_no_longer_reads_the_run_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _init_repo_with_main(tmp_path)
    blobs = _sample_yaml_blobs(PMCID, contributor="alice-bio")
    bare, head_sha, files = _make_bare_pr_remote_local(tmp_path, repo, FOLDER, blobs, pr_number=10)
    pr = {
        "number": 10,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "author_association": "CONTRIBUTOR",
        "changed_files": len(files),
        "commits": 1,
        "body": f"Paper: {PMCID}\nBlocked: no\n",
    }
    spam = [{"id": i, "created_at": _iso_ago(10), "conclusion": "failure"} for i in range(40)]
    for event in ("pull_request_target", "workflow_dispatch"):
        api = _SpyGateCheckAPI("owner/repo", pr=pr, files=files, recent_runs=spam)
        res = gate.run_check(
            api, repo, 10, event, remote_url=str(bare), allow_local_remote=True, stage_runner=_fake_stage_ok,
        )
        assert res is not None and res["verdict"] == "merge"
        assert "list_recent_workflow_runs" not in api.calls and "list_recent_closed_prs" not in api.calls


def test_pushbound_blocked_run_leaves_a_visible_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    runs = [{"id": i, "created_at": _iso_ago(5), "conclusion": "failure", "pull_requests": [_own_pr(400 + i)]} for i in range(60)]
    api = _pushbound_api(runs)
    assert gate.run_pushbound(api, "alice-bio") is False
    assert "::warning title=Paper gate rate limit::" in capsys.readouterr().err
    assert "sweep" in summary.read_text()
    assert api.calls == ["list_recent_workflow_runs"]


def test_pushbound_cli_writes_proceed_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out.txt"

    class _Stub(_SpyGateCheckAPI):
        def list_recent_dispatch_runs(self, **kw: Any) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: _Stub(repo, recent_runs=[]))
    assert gate.main(["pushbound", "--repo", "owner/repo", "--actor", "alice-bio", "--author-id", "42", "--queued", "false", "--github-output", str(out)]) == 0
    assert out.read_text() == "proceed=true\nskip_queue=false\n"


def test_extract_run_pr_number_prefers_title_and_checks_base_repo() -> None:
    repo = "owner/repo"
    sha = "a" * 40
    fork_pr = {"number": 1, "base": {"repo": {"url": "https://api.github.com/repos/other/fork"}}}
    own_pr = {"number": 7, "base": {"repo": {"url": "https://api.github.com/repos/owner/repo"}}}
    # title wins over pull_requests
    assert gate._extract_run_pr_number({"display_title": f"Paper gate #200 {sha}", "pull_requests": [fork_pr]}, repo) == 200
    assert gate._extract_run_pr_number({"display_title": "Paper gate #200", "pull_requests": [own_pr]}, repo) == 200
    # pull_requests used only when the base repository is this one
    assert gate._extract_run_pr_number({"display_title": "x", "pull_requests": [fork_pr]}, repo) is None
    assert gate._extract_run_pr_number({"display_title": "x", "pull_requests": [fork_pr, own_pr]}, repo) == 7
    assert gate._extract_run_pr_number({"pull_requests": [{"number": 3}]}, repo) is None
    # the title is a full match
    for bad in ("Paper gate #200-x", "Paper gate #200 junk", "Paper gate #0", "xPaper gate #5", "Paper gate #5\nPaper gate #6"):
        assert gate._extract_run_pr_number({"display_title": bad}, repo) is None, bad
    assert gate._extract_run_pr_number({"display_title": f"Paper gate #5 {sha} {'b' * 12} id-42"}, repo) == 5


def test_a_fork_pr_listed_on_a_run_does_not_remove_the_merge_exemption(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    fork_pr = {"number": 1, "base": {"repo": {"url": "https://api.github.com/repos/other/fork"}}}
    runs = [
        {
            "id": i,
            "created_at": _iso_ago(15),
            "conclusion": "success",
            "display_title": f"Paper gate #{200 + i} {'a' * 40}",
            "pull_requests": [fork_pr],
        }
        for i in range(65)
    ]
    closed = [{"number": 200 + i, "merged_at": _iso_ago(12)} for i in range(65)]
    assert gate.run_pushbound(_pushbound_api(runs, closed), "alice-bio") is True


# ---------------------------------------------------------------- 3. Sweep reads last comment page when page 1 is full


class _FakeHTTPResp:
    def __init__(self, payload: Any, headers: dict[str, str] | None = None, status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8")
        self.headers = headers or {}
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *_a: Any) -> bool:
        return False


def test_sweep_fetches_last_comment_page_when_page_1_full(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    page1 = [{"id": i, "user": {"id": 999, "type": "User"}, "body": f"spam {i}"} for i in range(1, 101)]
    page4 = [
        {"id": 100, "user": {"id": 999, "type": "User"}, "body": "overlap"},
        {
            "id": 401,
            "user": {"id": sweep.GITHUB_ACTIONS_BOT_ID, "login": sweep.GITHUB_ACTIONS_BOT_LOGIN, "type": "Bot"},
            "body": f"{sweep.STICKY_MARKER}\nverdict\n\n_mode: entry · sha: {'a' * 40}_",
        },
    ]

    link_ok = '<https://api.github.com/repos/owner/repo/issues/17/comments?per_page=100&page=2>; rel="next", <https://api.github.com/repos/owner/repo/issues/17/comments?per_page=100&page=4>; rel="last"'

    def fake_urlopen(req: Any, timeout: Any = None) -> _FakeHTTPResp:
        url = req.full_url
        calls.append(url)
        if "&page=1" in url:
            return _FakeHTTPResp(page1, headers={"Link": link_ok})
        if "&page=4" in url:
            return _FakeHTTPResp(page4)
        raise AssertionError(f"unexpected URL requested: {url}")

    monkeypatch.setattr(sweep.urllib.request, "urlopen", fake_urlopen)
    api = sweep.SweepGitHubAPI("owner/repo", token="t")
    comments = api.list_issue_comments(17)
    assert len(calls) == 2
    assert len(comments) == 101  # id=100 deduplicated
    assert sweep.find_sticky_comment(comments) is not None

    # Malicious or out-of-bounds Link headers must be ignored with only 1 request
    bad_links = [
        '<https://evil.example/repos/owner/repo/issues/17/comments?per_page=100&page=4>; rel="last"',
        '<https://api.github.com/repos/other/repo/issues/17/comments?per_page=100&page=4>; rel="last"',
        '<https://api.github.com/repos/owner/repo/issues/99/comments?per_page=100&page=4>; rel="last"',
        '<https://api.github.com/repos/owner/repo/issues/17/comments?per_page=100&page=999999>; rel="last"',
        '<https://api.github.com/repos/owner/repo/issues/17/comments?per_page=100&page=1>; rel="last"',
        '<https://api.github.com/repos/owner/repo/issues/17/comments?per_page=100&page=²>; rel="last"',
    ]
    for bad in bad_links:
        calls.clear()
        monkeypatch.setattr(
            sweep.urllib.request,
            "urlopen",
            lambda req, timeout=None, _bad=bad: calls.append(req.full_url) or _FakeHTTPResp(page1, headers={"Link": _bad}),
        )
        res = api.list_issue_comments(17)
        assert len(calls) == 1, bad
        assert len(res) == 100


def test_sweep_reads_last_page_even_when_request_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    page1 = [{"id": i, "user": {"id": 999, "type": "User"}, "body": "x"} for i in range(1, 101)]
    link = '<https://api.github.com/repos/owner/repo/issues/17/comments?per_page=100&page=3>; rel="last"'
    calls: list[str] = []

    def fake_urlopen(req: Any, timeout: Any = None) -> _FakeHTTPResp:
        calls.append(req.full_url)
        if "&page=1" in req.full_url:
            return _FakeHTTPResp(page1, headers={"Link": link})
        return _FakeHTTPResp([{"id": 301, "user": {"id": 999, "type": "User"}, "body": "last"}])

    monkeypatch.setattr(sweep.urllib.request, "urlopen", fake_urlopen)
    api = sweep.SweepGitHubAPI("owner/repo", token="t")
    original = sweep.SweepGitHubAPI.request
    monkeypatch.setattr(api, "request", lambda m, p, b=None: original(api, m, p, b))
    assert len(api.list_issue_comments(17)) == 101
    assert len(calls) == 2


# ---------------------------------------------------------------- 4. Post-merge duplicate reason in sticky & label


def test_post_merge_duplicate_writes_output_and_reports_sticky(tmp_path: Path) -> None:
    repo = _init_repo_with_main(tmp_path)
    other_pmcid = "PMC8888888"
    other_folder = f"papers/{other_pmcid[:7]}/{other_pmcid}"
    # PR 20 modifies/adds PMC1234567 with same PMID/DOI as another entry pushed concurrently to main
    blobs = _sample_yaml_blobs(PMCID, contributor="alice-bio", pmid="7654321", doi="10.1000/race")
    bare, head_sha, files = _make_bare_pr_remote_local(tmp_path, repo, FOLDER, blobs, pr_number=20)

    # First merge succeeds cleanly in PR check snapshot, then simulate main receiving conflicting paper right before post-merge rescan
    pr = {
        "number": 20,
        "state": "open",
        "draft": False,
        "base": {"ref": "main"},
        "head": {"sha": head_sha},
        "user": {"login": "alice-bio", "id": 1001},
        "changed_files": len(files),
        "commits": 1,
        "body": f"Paper: {PMCID}\nBlocked: no\n",
    }

    class _RaceDupAPI(FakeGitHubAPI):
        def merge_pr(self, pr_number: int, sha: str, title: str, message: str) -> dict[str, Any]:
            # Inject duplicate PMCID on bare origin main right as merge lands!
            race_work = tmp_path / "race_main"
            _git(tmp_path, "clone", str(bare), str(race_work))
            _git(race_work, "config", "user.name", "Racer")
            _git(race_work, "config", "user.email", "user@example.org")
            conflict_blobs = _sample_yaml_blobs(
                other_pmcid, contributor="bob-bio", pmid="7654321", doi="10.1000/race"
            )
            for rel, content in conflict_blobs.items():
                dest = race_work / other_folder / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(content)
            _git(race_work, "add", ".")
            _git(race_work, "commit", "-m", "Race add conflicting paper")
            _git(race_work, "push", "origin", "HEAD:refs/heads/main")
            return super().merge_pr(pr_number, sha, title, message)

    api = _RaceDupAPI("owner/repo", pr=pr, files=files)
    gh_out = tmp_path / "gh_out.txt"
    with pytest.raises(gate.GateError, match="duplicate id"):
        gate.run_merge(
            api,
            repo,
            20,
            head_sha,
            "pull_request_target",
            remote_url=str(bare),
            allow_local_remote=True,
            refresh_main=True,
            github_output=gh_out,
        )

    out_kv = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert out_kv["merged"] == "false"
    assert out_kv["merge_status"] == gate.MERGE_STATUS_DUP
    assert out_kv["pages_dispatched"] == "false"
    assert other_pmcid in out_kv["merge_detail"]
    assert "<<" not in out_kv["merge_detail"]

    # Feed that merge_status + merge_detail (with attempted injection) into run_report
    api.pr = {**pr, "state": "closed", "merged": True, "merged_at": _iso_ago(0)}
    api.labels = ["checked"]
    summary_b64 = gate.encode_summary({"verdict": "merge", "mode": "entry", "pmcid": PMCID, "reasons": [], "pr_number": 20})
    gate.run_report(
        api,
        20,
        "merge",
        head_sha,
        PMCID,
        summary_b64,
        merge_result="failure",
        merge_status=out_kv["merge_status"],
        merge_detail=f"{out_kv['merge_detail']}\n<<EOF\n@victim-ping",
        pages_dispatched="false",
    )
    assert api.labels == ["needs-owner"]
    sticky = api.issue_comments[-1]["body"]
    assert "**Merged, but post-merge check failed**" in sticky
    assert other_pmcid in sticky
    assert "`@`victim-ping" in sticky
    assert "\n<<EOF" not in sticky

    with pytest.raises(gate.GateError):
        gate.validate_output_token("merge_detail", "ok\x00bad")
    assert "<<" not in gate.validate_output_token("merge_detail", gate._sanitize_merge_detail("<<<<EOF <<<x"))


# ---------------------------------------------------------------- 5. Site export dry-run timeout in _stage_and_check_entry


def test_stage_and_check_entry_times_out_on_slow_site_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess
    from a4b import site as a4b_site
    from a4b.registry import Registry
    from test_kan231_disease_list import _repo

    repo = _repo(tmp_path, "TEST_0000001\n", ("TEST_0000001",))
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    (repo / "papers").mkdir(exist_ok=True)
    blobs = _sample_yaml_blobs(PMCID, contributor="alice-bio")
    files = [{"filename": f"{FOLDER}/{rel}", "status": "added"} for rel in blobs]
    cls = gate.classify_pr_files(files, len(files), repo)

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "check_path_leaks.py" in " ".join(cmd):
            out_payload: dict[str, Any] = {"scanned_count": len(blobs), "skipped_count": 0, "hits": []}
        else:
            out_payload = {
                "result": "passed",
                "text_source": "fetched",
                "identity": "checked against the article's own identifiers",
                "licence": "checked against Europe PMC",
                "errors": [],
            }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out_payload), stderr="")

    def slow_export(*_a: Any, **_kw: Any) -> None:
        try:
            time.sleep(1.0)
        except Exception:
            pass

    reg = Registry.load(REPO_ROOT)
    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))
    monkeypatch.setattr(gate, "SITE_EXPORT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(a4b_site, "export_site_data", slow_export)

    import threading
    threads_before = threading.active_count()
    t0 = time.monotonic()
    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    elapsed = time.monotonic() - t0
    assert out is not None and out["not_checked"] is True
    assert elapsed < 0.8
    assert threading.active_count() == threads_before
    assert len(errs) == 1
    assert errs[0].startswith("not checked: site export dry-run timed out after")


def test_pushbound_rejects_bot_actors_and_malformed_actors() -> None:
    for bad in ("my-app[bot]", "dependabot[bot]", "[bot]", "bad login", "x[bot]y", "alice[BOT]", "alice\n", "-x"):
        with pytest.raises(gate.GateError):
            gate.run_pushbound(_pushbound_api([]), bad)
    with pytest.raises(gate.GateError):
        gate.GitHubAPI("owner/repo").list_recent_workflow_runs(
            actor="my-app[bot]", event="pull_request_target", since_iso="2026-01-01T00:00:00Z"
        )


def _job_if(wf: dict[str, Any], job: str) -> str:
    return " ".join(wf["jobs"][job]["if"].split())


def test_bot_sender_skips_pushbound_and_gate_for_pull_request_target() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text())
    guard = "github.event.sender.type != 'Bot'"
    assert guard in _job_if(wf, "pushbound")
    gate_if = _job_if(wf, "gate")
    assert "github.event_name == 'pull_request_target' && " + guard + " && !github.event.pull_request.draft" in gate_if
    # the dispatch branch of gate carries no sender guard, so the sweep still reaches bot-opened pull requests
    assert "|| github.event_name == 'workflow_dispatch')" in gate_if
    assert "workflow_dispatch" not in _job_if(wf, "pushbound")


def test_pushbound_cli_rejects_a_bot_actor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out.txt"
    monkeypatch.setattr(gate, "GitHubAPI", lambda repo, token=None: _SpyGateCheckAPI(repo, recent_runs=[]))
    with pytest.raises(gate.GateError):
        gate.main(["pushbound", "--repo", "owner/repo", "--actor", "renovate[bot]", "--author-id", "42", "--queued", "false", "--github-output", str(out)])
    assert not out.exists()


def test_pushbound_workflow_queues_instead_of_cancelling_and_ignores_author_association() -> None:
    wf = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "paper_gate.yml").read_text())
    push = wf["jobs"]["pushbound"]
    assert push["concurrency"]["cancel-in-progress"] is False
    assert "author_association" not in yaml.safe_dump(push)
    assert "space the openings" in (REPO_ROOT / "docs" / "JOIN.md").read_text()


def test_stage_and_check_entry_skips_duplicate_claims_map_pass_and_uses_360s_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil
    import subprocess
    from _paper_gate import check as check_mod, common as common_mod
    from a4b import compiler as a4b_compiler, normaliser as a4b_normaliser, site as a4b_site
    from a4b.registry import Registry
    from test_kan231_disease_list import _repo

    assert gate.SITE_EXPORT_TIMEOUT_S == 360
    assert common_mod.SITE_EXPORT_TIMEOUT_S == 360

    repo = _repo(tmp_path, "TEST_0000001\n", ("TEST_0000001",))
    shutil.copytree(REPO_ROOT / "schema", repo / "schema")
    (repo / "papers").mkdir(exist_ok=True)
    blobs = _sample_yaml_blobs(PMCID, contributor="alice-bio")
    files = [{"filename": f"{FOLDER}/{rel}", "status": "added"} for rel in blobs]
    cls = gate.classify_pr_files(files, len(files), repo)

    def fake_run(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        if "check_path_leaks.py" in " ".join(cmd):
            out_payload: dict[str, Any] = {"scanned_count": len(blobs), "skipped_count": 0, "hits": []}
        else:
            out_payload = {
                "result": "passed",
                "text_source": "fetched",
                "identity": "checked against the article's own identifiers",
                "licence": "checked against Europe PMC",
                "errors": [],
            }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(out_payload), stderr="")

    export_calls: list[dict[str, Any]] = []
    build_calls: list[Any] = []

    def fail_duplicate(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("duplicate claims_map pass should not run before export_site_data")

    def fake_export(*_a: Any, **kw: Any) -> dict[str, Any]:
        export_calls.append(kw)
        return {"invalid_reviews": []}

    reg = Registry.load(REPO_ROOT)
    monkeypatch.setattr(gate.subprocess, "run", fake_run)
    monkeypatch.setattr(Registry, "load", classmethod(lambda cls_, *a, **kw: reg))
    monkeypatch.setattr(a4b_normaliser, "view_entry", lambda *_a, **_kw: {})
    monkeypatch.setattr(a4b_site, "claims_map_input", fail_duplicate)
    monkeypatch.setattr(a4b_site, "claims_map", fail_duplicate)
    monkeypatch.setattr(a4b_compiler, "materialize_open_core_views", lambda *_a, **_kw: {})
    monkeypatch.setattr(a4b_site, "export_site_data", fake_export)
    monkeypatch.setattr(check_mod, "_run_site_build_dry_run", lambda *a, **kw: build_calls.append(a))

    out, errs = gate._stage_and_check_entry(repo, cls, blobs)
    assert errs == []
    assert out is not None and not out.get("not_checked")
    assert errs == []
    assert len(export_calls) == 1
    assert len(build_calls) == 1
