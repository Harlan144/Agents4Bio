"""KAN-295 tests: incremental paper gate sweep state cache and O(1) steady-state API usage."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any
import urllib.parse

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import ci_paper_gate as gate  # noqa: E402
import sweep_paper_gate as sweep  # noqa: E402

pytestmark = pytest.mark.usefixtures("no_network")

SWEEP_YML = REPO_ROOT / ".github" / "workflows" / "paper_gate_sweep.yml"
SHA_1 = "a" * 40
SHA_2 = "b" * 40
NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
BOT_USER = {"id": sweep.GITHUB_ACTIONS_BOT_ID, "type": "Bot", "login": sweep.GITHUB_ACTIONS_BOT_LOGIN}


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(
    number: int,
    sha: str = SHA_1,
    body: str = "Paper: PMC1234567\n",
    *,
    draft: bool = False,
    state: str = "open",
    base_ref: str = "main",
    labels: list[str] | None = None,
    updated_at: datetime | None = None,
    user: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "number": number,
        "state": state,
        "draft": draft,
        "body": body,
        "head": {"sha": sha},
        "base": {"ref": base_ref},
        "labels": [{"name": lb} for lb in (labels or [])],
        "updated_at": _iso(updated_at or NOW),
    }
    if user is not None:
        rec["user"] = user
    return rec


def _sticky(
    body: str,
    *,
    cid: int = 10,
    updated_at: datetime | None = None,
) -> dict[str, Any]:
    return {
        "id": cid,
        "user": dict(BOT_USER),
        "body": body,
        "updated_at": _iso(updated_at or NOW),
    }


class _FakeHTTPResp:
    def __init__(self, payload: Any, status: int = 200) -> None:
        self._raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
        self.headers: dict[str, str] = {}
        self.status = status

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeHTTPResp":
        return self

    def __exit__(self, *_a: Any) -> bool:
        return False


class _MockGitHubServer:
    """In-memory GitHub REST handler tracking every HTTP call made by SweepGitHubAPI."""

    def __init__(self) -> None:
        self.prs: list[dict[str, Any]] = []
        self.comments_by_pr: dict[int, list[dict[str, Any]]] = {}
        self.files_by_pr: dict[int, list[dict[str, Any]]] = {}
        self.active_runs: list[dict[str, Any]] = []
        self.dispatch_runs: list[dict[str, Any]] = []
        self.sweep_runs: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.dispatches: list[dict[str, Any]] = []
        self.fail_dispatch_prs: set[int] = set()
        self.fail_comment_prs: set[int] = set()

    def handle(self, req: Any, timeout: Any = None) -> _FakeHTTPResp:
        parsed = urllib.parse.urlsplit(req.full_url)
        path_and_query = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        method = req.get_method()
        self.calls.append((method, path_and_query))

        if method == "GET" and parsed.path.endswith("/pulls"):
            qs = urllib.parse.parse_qs(parsed.query)
            page = int(qs.get("page", ["1"])[0])
            per_page = int(qs.get("per_page", ["100"])[0])
            start = (page - 1) * per_page
            return _FakeHTTPResp(self.prs[start : start + per_page])

        m_comments = re.search(r"/issues/(\d+)/comments$", parsed.path)
        if method == "GET" and m_comments:
            pr_num = int(m_comments.group(1))
            if pr_num in self.fail_comment_prs:
                raise OSError(f"injected comment failure for #{pr_num}")
            return _FakeHTTPResp(self.comments_by_pr.get(pr_num, []))

        m_files = re.search(r"/pulls/(\d+)/files$", parsed.path)
        if method == "GET" and m_files:
            pr_num = int(m_files.group(1))
            return _FakeHTTPResp(
                self.files_by_pr.get(pr_num, [{"filename": f"papers/PMC0001/PMC{pr_num:07d}/paper.yaml"}])
            )

        if method == "GET" and f"/workflows/{sweep.SWEEP_WORKFLOW_FILE}/runs" in parsed.path:
            return _FakeHTTPResp({"workflow_runs": self.sweep_runs})

        if method == "GET" and f"/workflows/{sweep.WORKFLOW_FILE}/runs" in parsed.path:
            qs = urllib.parse.parse_qs(parsed.query)
            if "status" in qs:
                status = qs["status"][0]
                return _FakeHTTPResp({"workflow_runs": [r for r in self.active_runs if r.get("status") == status]})
            return _FakeHTTPResp({"workflow_runs": self.dispatch_runs})

        if method == "POST" and f"/workflows/{sweep.WORKFLOW_FILE}/dispatches" in parsed.path:
            payload = json.loads(req.data.decode("utf-8"))
            pr_num = int(payload["inputs"]["pr_number"])
            if pr_num in self.fail_dispatch_prs:
                raise OSError(f"injected dispatch failure for #{pr_num}")
            self.dispatches.append(payload)
            return _FakeHTTPResp(None, status=204)

        raise AssertionError(f"unexpected HTTP call: {method} {path_and_query}")


def _settled_sticky(pr_num: int, sha: str, body: str, *, status_403: bool = False) -> str:
    bh = sweep.compute_body_hash(body)
    if status_403:
        return gate.render_sticky_comment(
            "merge",
            f"PMC{pr_num:07d}",
            sha,
            {"mode": "new", "body_hash": bh, "reasons": ["HTTP 403"], "merge_403": True, "pr_number": pr_num},
        )
    return gate.render_sticky_comment(
        "fail",
        f"PMC{pr_num:07d}",
        sha,
        {"mode": "new", "body_hash": bh, "reasons": ["claims.yaml: quote mismatch"], "pr_number": pr_num},
    )


def _seed_100_settled_prs(server: _MockGitHubServer) -> None:
    for i in range(1, 101):
        sha = f"{i:040x}"
        body = f"Paper: PMC{i:07d}\n"
        if i <= 70:
            labels = ["suggestion"] if i % 3 == 0 else []
            server.prs.append(_pr(i, sha, body, labels=labels, user={"id": 1000 + i, "login": f"u{i}"}))
            server.comments_by_pr[i] = [_sticky(_settled_sticky(i, sha, body))]
        elif i <= 85:
            server.prs.append(_pr(i, sha, body, user={"id": 1000 + i, "login": f"u{i}"}))
            server.comments_by_pr[i] = [_sticky(_settled_sticky(i, sha, body, status_403=True))]
        else:
            server.prs.append(_pr(i, sha, body, user={"id": 1000 + i, "login": f"u{i}"}))
            server.comments_by_pr[i] = []
            server.files_by_pr[i] = [{"filename": "scripts/helper.py"}]


def test_100_unchanged_open_prs_use_o1_github_api_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _MockGitHubServer()
    _seed_100_settled_prs(server)
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    monkeypatch.setenv("GITHUB_RUN_ID", "5001")

    state_file = tmp_path / "sweep_state.json"
    gh_out = tmp_path / "gh_out.txt"

    # Cold run: inspects all 100 PRs and populates state_file.
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file), "--github-output", str(gh_out)]) == 0
    cold_summary = json.loads(capsys.readouterr().out)
    assert cold_summary["inspected"] == 100
    assert cold_summary["cache_hits"] == 0
    assert cold_summary["cache_misses"] == 100
    assert cold_summary["state_changed"] is True
    assert "state_changed=true\n" in gh_out.read_text(encoding="utf-8")
    assert len(server.calls) > 100

    # Simulate a comment storm bumping updated_at on all 100 PRs, with unchanged head_sha / body / labels.
    for pr in server.prs:
        pr["updated_at"] = _iso(NOW + timedelta(hours=1))

    server.calls.clear()
    gh_out.write_text("", encoding="utf-8")

    # Warm run: fixed O(1) API calls regardless of the 100 open PRs.
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file), "--github-output", str(gh_out)]) == 0
    warm_summary = json.loads(capsys.readouterr().out)
    assert warm_summary["inspected"] == 100
    assert warm_summary["dispatched"] == []
    assert warm_summary["cache_hits"] == 100
    assert warm_summary["cache_misses"] == 0
    assert warm_summary["state_changed"] is False
    assert gh_out.read_text(encoding="utf-8") == "state_changed=false\n"

    # Exactly 3 calls: 2 pages of /pulls (100 + empty page 2) + 1 /paper_gate_sweep.yml/runs.
    assert len(server.calls) == 3
    assert [p.split("?")[0] for _, p in server.calls] == [
        "/repos/Harlan144/Agents4Bio/pulls",
        "/repos/Harlan144/Agents4Bio/pulls",
        "/repos/Harlan144/Agents4Bio/actions/workflows/paper_gate_sweep.yml/runs",
    ]
    assert not any("/comments" in p or "/files" in p or "/dispatches" in p for _, p in server.calls)


def test_moved_head_sha_immediately_rechecks_only_moved_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _MockGitHubServer()
    _seed_100_settled_prs(server)
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)

    state_file = tmp_path / "sweep_state.json"
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    capsys.readouterr()

    # PR #42 moves head_sha; the other 99 stay unchanged.
    server.calls.clear()
    pr42 = next(p for p in server.prs if p["number"] == 42)
    pr42["head"]["sha"] = SHA_2

    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["cache_hits"] == 99
    assert out["cache_misses"] == 1
    assert [d["pr_number"] for d in out["dispatched"]] == [42]
    assert out["dispatched"][0]["head_sha"] == SHA_2
    assert out["dispatched"][0]["reason"] == "sticky comment SHA mismatch"
    assert out["state_changed"] is True

    comment_paths = [p for _, p in server.calls if "/comments" in p]
    file_paths = [p for _, p in server.calls if "/files" in p]
    assert comment_paths == ["/repos/Harlan144/Agents4Bio/issues/42/comments?per_page=100&page=1"]
    assert file_paths == ["/repos/Harlan144/Agents4Bio/pulls/42/files?per_page=100&page=1"]
    assert "42" not in sweep.load_sweep_state(state_file)["prs"]

    # After the gate posts a sticky for SHA_2, one sweep caches it and the following sweep is back to O(1).
    server.comments_by_pr[42] = [_sticky(_settled_sticky(42, SHA_2, pr42["body"]))]
    server.calls.clear()
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["cache_hits"] == 99 and out2["cache_misses"] == 1 and out2["dispatched"] == []
    assert "42" in sweep.load_sweep_state(state_file)["prs"]

    server.calls.clear()
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["cache_hits"] == 100 and out3["cache_misses"] == 0
    assert len(server.calls) == 2  # only the 2 /pulls pages


def test_body_change_403_and_tooling_cache_invalidation(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _MockGitHubServer()
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    body1 = "Paper: PMC0000001\nv1\n"
    body2 = "Paper: PMC0000002\nv1\n"
    server.prs = [
        _pr(1, SHA_1, body1, user={"id": 1}),
        _pr(2, SHA_1, body2, user={"id": 2}),
        _pr(3, SHA_1, "Tooling\n", user={"id": 3}),
    ]
    server.comments_by_pr[1] = [_sticky(_settled_sticky(1, SHA_1, body1))]
    server.comments_by_pr[2] = [_sticky(_settled_sticky(2, SHA_1, body2, status_403=True))]
    server.comments_by_pr[3] = []
    server.files_by_pr[3] = [{"filename": "docs/README.md"}]

    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    state: dict[str, Any] = {}
    out1 = sweep.run_sweep(api, now=NOW, state=state)
    assert out1["cache_misses"] == 3 and out1["dispatched"] == []

    # Edit PR descriptions on all three without changing head_sha.
    server.prs[0]["body"] = "Paper: PMC0000001\nv2\n"
    server.prs[1]["body"] = "Paper: PMC0000002\nv2\n"
    server.prs[2]["body"] = "Tooling edited\n"
    server.calls.clear()

    out2 = sweep.run_sweep(api, now=NOW, state=state)
    # PR #1 re-checked ("PR description changed"), PR #2 (403) and #3 (tooling) stay cached.
    assert out2["cache_hits"] == 2
    assert out2["cache_misses"] == 1
    assert [d["pr_number"] for d in out2["dispatched"]] == [1]
    assert out2["dispatched"][0]["reason"] == "PR description changed"
    assert [p for _, p in server.calls if "/comments" in p] == [
        "/repos/Harlan144/Agents4Bio/issues/1/comments?per_page=100&page=1"
    ]

    # Moving head_sha on PR #2 (403) and PR #3 (tooling) invalidates both.
    server.prs[1]["head"]["sha"] = SHA_2
    server.prs[2]["head"]["sha"] = SHA_2
    server.files_by_pr[3] = [{"filename": "papers/PMC0000/PMC0000003/paper.yaml"}]
    out3 = sweep.run_sweep(api, now=NOW, max_dispatches=5, state=state)
    assert {d["pr_number"] for d in out3["dispatched"]} == {1, 2, 3}


def test_label_changes_and_queued_label_bypass_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _MockGitHubServer()
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    body = "Paper: PMC0000010\n"
    server.prs = [
        _pr(10, SHA_1, body, labels=["suggestion"], user={"id": 10}),
        _pr(11, SHA_1, body, labels=["checked"], user={"id": 11}),
    ]
    server.comments_by_pr[10] = [_sticky(_settled_sticky(10, SHA_1, body))]
    server.comments_by_pr[11] = [_sticky(_settled_sticky(11, SHA_1, body))]

    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    state: dict[str, Any] = {}
    sweep.run_sweep(api, now=NOW, state=state)
    assert set(state["prs"]) == {"10", "11"}

    # Simulate a4b-approve -> merge_cancelled on PR #10 (suggestion label removed, sticky updated)
    # and gate-queued label added on PR #11, with head_sha and body unchanged.
    server.prs[0]["labels"] = []
    server.comments_by_pr[10] = [
        _sticky(
            gate.render_sticky_comment(
                "fail",
                "PMC0000010",
                SHA_1,
                {"mode": "edit", "body_hash": sweep.compute_body_hash(body), "retry_status": "merge_cancelled", "reasons": ["cancelled"]},
            )
        )
    ]
    server.prs[1]["labels"] = [{"name": "checked"}, {"name": sweep.QUEUED_LABEL}]

    server.calls.clear()
    out = sweep.run_sweep(api, now=NOW, state=state)
    assert out["cache_hits"] == 0
    assert out["cache_misses"] == 2
    assert [d["pr_number"] for d in out["dispatched"]] == [10]
    assert out["dispatched"][0]["reason"] == "previous merge job cancelled"
    assert "10" not in state["prs"]
    # PR #11 still had gate-queued, so even though its sticky was up_to_date, it will keep re-checking until report removes the label.
    assert any(s == {"pr_number": 11, "reason": "up to date"} for s in out["skipped"])


def test_missing_verdict_and_retryable_statuses_never_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _MockGitHubServer()
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    body = "Paper: PMC0000020\n"
    bh = sweep.compute_body_hash(body)
    server.prs = [
        _pr(20, SHA_1, body, user={"id": 20}),
        _pr(21, SHA_1, body, user={"id": 21}),
        _pr(22, SHA_1, body, user={"id": 22}),
    ]
    server.comments_by_pr[20] = []  # missing sticky verdict
    server.comments_by_pr[21] = [
        _sticky(gate.render_sticky_comment("fail", "PMC0000021", SHA_1, {"mode": "new", "body_hash": bh, "not_checked": True, "reasons": ["timeout"]}))
    ]
    server.comments_by_pr[22] = [
        _sticky(gate.render_sticky_comment("fail", "PMC0000022", SHA_1, {"mode": "new", "body_hash": bh, "retry_status": "merge_failed", "reasons": ["failed"]}))
    ]
    # #22 is blocked by an active run, which also sets effective_max_dispatches=1, so #20 dispatches and #21 hits cap.
    server.active_runs = [{"display_title": f"Paper gate #22 {SHA_1}", "status": "in_progress", "event": "pull_request_target"}]

    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    state: dict[str, Any] = {}
    out1 = sweep.run_sweep(api, now=NOW, state=state)
    assert [d["pr_number"] for d in out1["dispatched"]] == [20]
    assert state["prs"] == {}

    # Once #20 settles and #22's active run clears, next sweep immediately picks up #21 and #22.
    server.comments_by_pr[20] = [_sticky(_settled_sticky(20, SHA_1, body))]
    server.active_runs = []
    out2 = sweep.run_sweep(api, now=NOW, state=state)
    assert [d["pr_number"] for d in out2["dispatched"]] == [21, 22]
    assert set(state["prs"]) == {"20"}


def test_failed_dispatch_clears_stale_cache_and_retries_next_sweep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _MockGitHubServer()
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    body = "Paper: PMC0000007\n"
    server.prs = [_pr(7, SHA_1, body, user={"id": 7}), _pr(8, SHA_1, body, user={"id": 8})]
    server.comments_by_pr[7] = [_sticky(_settled_sticky(7, SHA_1, body))]
    server.comments_by_pr[8] = [_sticky(_settled_sticky(8, SHA_1, body))]

    state_file = tmp_path / "sweep_state.json"
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    capsys.readouterr()
    assert set(sweep.load_sweep_state(state_file)["prs"]) == {"7", "8"}

    # PR #7 moves to SHA_2, PR #8 moves to SHA_2; #7 fails comment fetch, #8 fails dispatch.
    server.prs[0]["head"]["sha"] = SHA_2
    server.prs[1]["head"]["sha"] = SHA_2
    server.fail_comment_prs.add(7)
    server.fail_dispatch_prs.add(8)

    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 1
    err_summary = json.loads(capsys.readouterr().out)
    assert {e["pr_number"] for e in err_summary["errors"]} == {7, 8}
    assert err_summary["state_changed"] is True
    # Stale SHA_1 entries for both #7 and #8 were cleared and persisted.
    assert sweep.load_sweep_state(state_file)["prs"] == {}

    # Transient failures clear -> next sweep retries and dispatches both.
    server.fail_comment_prs.clear()
    server.fail_dispatch_prs.clear()
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    ok_summary = json.loads(capsys.readouterr().out)
    assert {d["pr_number"] for d in ok_summary["dispatched"]} == {7, 8}


def test_corrupt_and_malformed_state_files_rebuild_safely(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{corrupt", encoding="utf-8")
    assert sweep.load_sweep_state(bad_json) == {"version": 1, "prs": {}}

    empty_file = tmp_path / "empty.json"
    empty_file.write_text("", encoding="utf-8")
    assert sweep.load_sweep_state(empty_file) == {"version": 1, "prs": {}}

    wrong_ver = tmp_path / "ver.json"
    wrong_ver.write_text(json.dumps({"version": 99, "prs": {"1": {}}}), encoding="utf-8")
    assert sweep.load_sweep_state(wrong_ver) == {"version": 1, "prs": {}}

    partial = tmp_path / "partial.json"
    partial.write_text(
        json.dumps(
            {
                "version": 1,
                "prs": {
                    "bad_key": {"head_sha": SHA_1, "body_hash": "0" * 12, "labels": [], "outcome": "up_to_date"},
                    "1": {"head_sha": "short", "body_hash": "0" * 12, "labels": [], "outcome": "up_to_date"},
                    "2": {"head_sha": SHA_1, "body_hash": "bad", "labels": [], "outcome": "up_to_date"},
                    "3": {"head_sha": SHA_1, "body_hash": "0" * 12, "labels": [], "outcome": "unknown"},
                    "4": {"head_sha": SHA_1, "body_hash": "0" * 12, "labels": "not-a-list", "outcome": "up_to_date"},
                    "5": {"head_sha": SHA_1, "body_hash": "0" * 12, "labels": ["b", "a", "a"], "outcome": "up_to_date"},
                },
            }
        ),
        encoding="utf-8",
    )
    loaded = sweep.load_sweep_state(partial)
    assert loaded == {
        "version": 1,
        "prs": {"5": {"head_sha": SHA_1, "body_hash": "0" * 12, "labels": ["a", "b"], "outcome": "up_to_date"}},
    }

    big_file = tmp_path / "big.json"
    big_file.write_text("x", encoding="utf-8")
    monkeypatch.setattr(sweep, "MAX_STATE_BYTES", 0)
    assert sweep.load_sweep_state(big_file) == {"version": 1, "prs": {}}


def test_closed_draft_and_non_main_prs_pruned_unless_page_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    server = _MockGitHubServer()
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    body = "Paper: PMC0000001\n"
    server.prs = [
        _pr(1, SHA_1, body, user={"id": 1}),
        _pr(2, SHA_1, body, user={"id": 2}),
        _pr(3, SHA_1, body, user={"id": 3}),
    ]
    for i in (1, 2, 3):
        server.comments_by_pr[i] = [_sticky(_settled_sticky(i, SHA_1, body))]

    api = sweep.SweepGitHubAPI("Harlan144/Agents4Bio", token="tok")
    state: dict[str, Any] = {}
    sweep.run_sweep(api, now=NOW, state=state)
    assert set(state["prs"]) == {"1", "2", "3"}

    # PR #1 closed (absent), PR #2 became draft, PR #3 changed base branch to dev.
    server.prs = [
        _pr(2, SHA_1, body, draft=True, user={"id": 2}),
        _pr(3, SHA_1, body, base_ref="dev", user={"id": 3}),
    ]
    server.calls.clear()
    out = sweep.run_sweep(api, now=NOW, state=state)
    assert state["prs"] == {}
    assert out["state_changed"] is True
    assert not any("/comments" in p for _, p in server.calls)

    # When listing reaches MAX_PR_PAGES * 100, older cached PRs beyond the cap are not pruned.
    monkeypatch.setattr(sweep, "MAX_PR_PAGES", 1)
    state_capped = {
        "version": 1,
        "prs": {"999": {"head_sha": SHA_1, "body_hash": sweep.compute_body_hash(body), "labels": [], "outcome": "up_to_date"}},
    }
    capped_prs = [_pr(100 + i, SHA_1, body, user={"id": 100 + i}) for i in range(100)]
    for i in range(100):
        server.comments_by_pr[100 + i] = [_sticky(_settled_sticky(100 + i, SHA_1, body))]
    server.prs = capped_prs
    sweep.run_sweep(api, now=NOW, prs=capped_prs, state=state_capped)
    assert "999" in state_capped["prs"]


def test_dry_run_reads_cache_without_mutating_state_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    server = _MockGitHubServer()
    monkeypatch.setattr(sweep.urllib.request, "urlopen", server.handle)
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    body = "Paper: PMC0000001\n"
    server.prs = [_pr(1, SHA_1, body, user={"id": 1})]
    server.comments_by_pr[1] = [_sticky(_settled_sticky(1, SHA_1, body))]

    state_file = tmp_path / "sweep_state.json"
    gh_out = tmp_path / "gh_out.txt"

    # Dry run on cold cache does not create state_file.
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--dry-run", "--state-file", str(state_file), "--github-output", str(gh_out)]) == 0
    capsys.readouterr()
    assert not state_file.exists()
    assert gh_out.read_text(encoding="utf-8") == "state_changed=false\n"

    # Real run populates state_file; subsequent dry-run uses cache and does not modify file even if PR #2 appears.
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--state-file", str(state_file)]) == 0
    capsys.readouterr()
    before = state_file.read_text(encoding="utf-8")

    server.prs.append(_pr(2, SHA_1, body, user={"id": 2}))
    server.comments_by_pr[2] = [_sticky(_settled_sticky(2, SHA_1, body))]
    server.calls.clear()
    gh_out.write_text("", encoding="utf-8")
    assert sweep.main(["--repo", "Harlan144/Agents4Bio", "--dry-run", "--state-file", str(state_file), "--github-output", str(gh_out)]) == 0
    dry_summary = json.loads(capsys.readouterr().out)
    assert dry_summary["cache_hits"] == 1 and dry_summary["cache_misses"] == 1
    assert state_file.read_text(encoding="utf-8") == before
    assert gh_out.read_text(encoding="utf-8") == "state_changed=false\n"


def test_paper_gate_sweep_workflow_cache_and_cli_invariants() -> None:
    wf = yaml.safe_load(SWEEP_YML.read_text(encoding="utf-8"))
    steps = wf["jobs"]["sweep"]["steps"]
    restore = next(s for s in steps if str(s.get("uses", "")).startswith("actions/cache/restore@"))
    save = next(s for s in steps if str(s.get("uses", "")).startswith("actions/cache/save@"))
    sweep_step = next(s for s in steps if s.get("id") == "sweep")

    assert restore["continue-on-error"] is True
    assert restore["with"]["path"] == ".paper_gate_sweep_state.json"
    assert "a4b-paper-gate-sweep-state-v1-" in restore["with"]["restore-keys"]

    assert save["continue-on-error"] is True
    assert save["with"]["path"] == ".paper_gate_sweep_state.json"
    assert "!cancelled()" in save["if"]
    assert "steps.sweep.outputs.state_changed == 'true'" in save["if"]
    assert "hashFiles('.paper_gate_sweep_state.json') != ''" in save["if"]

    assert "--state-file" in sweep_step["run"]
    assert "--github-output" in sweep_step["run"]
    assert "python3 -I" in sweep_step["run"]
    assert "${{" not in sweep_step["run"]
