"""KAN-284: auto-close workflow-managed site-health issues when a later run passes."""

from __future__ import annotations

import email.message
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
from typing import Any
import urllib.error
import urllib.request
import urllib.response

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "check_site_health.py"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "health_check.yml"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import check_site_health as csh  # noqa: E402


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: Any) -> Any:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _managed_issue(
    number: int,
    *,
    repo: str = "Harlan144/Agents4Bio",
    with_marker: bool = True,
    title: str = csh.HEALTH_ISSUE_TITLE,
    labels: list[Any] | None = None,
    user: dict[str, Any] | None = None,
    state: str = "open",
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    owner = repo.split("/", 1)[0]
    body = (
        f"@{owner} Daily site health check failed for `{repo}`.\n\n- **Main commit:** `deadbeef`\n"
    )
    if with_marker:
        body += f"\n{csh.HEALTH_ISSUE_MARKER}\n"
    issue: dict[str, Any] = {
        "number": number,
        "state": state,
        "title": title,
        "html_url": f"https://github.com/{repo}/issues/{number}",
        "labels": [{"name": csh.HEALTH_ISSUE_LABEL}] if labels is None else labels,
        "user": (
            {"login": csh.GITHUB_ACTIONS_BOT_LOGIN, "id": csh.GITHUB_ACTIONS_BOT_ID, "type": "Bot"}
            if user is None
            else user
        ),
        "body": body,
    }
    if extra:
        issue.update(extra)
    return issue


@pytest.mark.parametrize("with_marker", [True, False])
def test_close_on_recovery_comments_and_closes_matching_issue(with_marker: bool) -> None:
    calls: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[int, Any, str | None]:
        assert headers["User-Agent"] == "Python-urllib/3"
        assert headers["Authorization"] == "Bearer tok-test"
        assert timeout > 0
        calls.append((method, url, headers, payload))
        if method == "GET" and url.endswith("&page=1"):
            return (
                200,
                [{"number": 9, "state": "open", "pull_request": {}}],
                '<https://api.github.com/repos/Harlan144/Agents4Bio/issues?state=open&labels=site-health&per_page=100&page=2>; rel="next"',
            )
        if method == "GET" and url.endswith("&page=2"):
            return (200, [_managed_issue(42, with_marker=with_marker)], None)
        if method == "POST":
            assert url == "https://api.github.com/repos/Harlan144/Agents4Bio/issues/42/comments"
            return (201, {"html_url": "https://github.com/Harlan144/Agents4Bio/issues/42#issuecomment-7"}, None)
        assert method == "PATCH"
        assert url == "https://api.github.com/repos/Harlan144/Agents4Bio/issues/42"
        return (
            200,
            {
                "number": 42,
                "state": "closed",
                "state_reason": "completed",
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/42",
            },
            None,
        )

    report = {
        "status": "ok",
        "site_url": "https://agents4bio.com",
        "checked_at": "2026-12-10T12:40:00Z",
        "live_built_at": "2026-12-10T12:00:00Z",
        "age_hours": 0.667,
        "max_age_hours": 36.0,
    }
    res = csh.close_open_health_issues(
        "Harlan144/Agents4Bio",
        token="tok-test",
        report=report,
        sha="cafebabe1234",
        run_url="https://github.com/Harlan144/Agents4Bio/actions/runs/9876",
        request_fn=fake_request,
    )
    assert res == {
        "action": "closed",
        "closed_issues": [
            {
                "issue_number": 42,
                "html_url": "https://github.com/Harlan144/Agents4Bio/issues/42",
                "comment_url": "https://github.com/Harlan144/Agents4Bio/issues/42#issuecomment-7",
            }
        ],
    }
    assert [c[0] for c in calls] == ["GET", "GET", "POST", "PATCH"]
    comment_body = calls[2][3]["body"]
    assert "2026-12-10T12:40:00Z" in comment_body
    assert "cafebabe1234" in comment_body
    assert "https://github.com/Harlan144/Agents4Bio/actions/runs/9876" in comment_body
    assert "2026-12-10T12:00:00Z" in comment_body
    assert calls[3][3] == {"state": "closed", "state_reason": "completed"}


def test_close_on_recovery_skips_unrelated_issues_strictly() -> None:
    unrelated = [
        _managed_issue(1, extra={"pull_request": {"url": "..."}}),
        _managed_issue(2, state="closed"),
        _managed_issue(3, labels=[{"name": "bug"}]),
        _managed_issue(4, title="[site-health] unrelated manual issue"),
        _managed_issue(5, user={"login": "Harlan144", "id": 123, "type": "User"}),
        _managed_issue(6, user={"login": "github-actions[bot]", "id": 999, "type": "Bot"}),
        _managed_issue(7, extra={"body": "Unrelated body without marker or prefix"}),
    ]
    calls: list[tuple[str, str]] = []

    def fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[int, Any, str | None]:
        calls.append((method, url))
        if method == "GET":
            return (200, unrelated, None)
        raise AssertionError(f"unexpected mutating call {method} {url}")

    res = csh.close_open_health_issues(
        "Harlan144/Agents4Bio",
        token="tok-test",
        request_fn=fake_request,
    )
    assert res == {"action": "noop", "closed_issues": []}
    assert len(calls) == 1


def test_close_on_recovery_zero_open_issues_returns_noop() -> None:
    calls: list[str] = []

    def fake_request(
        method: str,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any] | None,
        timeout: float,
    ) -> tuple[int, Any, str | None]:
        calls.append(method)
        assert method == "GET"
        return (200, [], None)

    res = csh.close_open_health_issues(
        "Harlan144/Agents4Bio",
        token="tok-test",
        request_fn=fake_request,
    )
    assert res == {"action": "noop", "closed_issues": []}
    assert calls == ["GET"]


def test_close_on_recovery_api_errors_fail_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    def err_get(method: str, url: str, headers: dict[str, str], payload: Any, timeout: float):
        return (502, {"message": "bad gateway"}, None)

    with pytest.raises(csh.GitHubApiError, match="HTTP 502"):
        csh.close_open_health_issues("Harlan144/Agents4Bio", token="tok", request_fn=err_get)

    def err_patch(method: str, url: str, headers: dict[str, str], payload: Any, timeout: float):
        if method == "GET":
            return (200, [_managed_issue(55)], None)
        if method == "POST":
            return (201, {"html_url": "https://github.com/Harlan144/Agents4Bio/issues/55#c1"}, None)
        return (403, {"message": "forbidden"}, None)

    with pytest.raises(csh.GitHubApiError, match="HTTP 403"):
        csh.close_open_health_issues("Harlan144/Agents4Bio", token="tok", request_fn=err_patch)

    # Verify _default_github_request translates HTTPError into GitHubApiError and sends Generic UA.
    seen_ua: list[str | None] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 15.0):
        seen_ua.append(req.get_header("User-agent"))
        raise urllib.error.HTTPError(
            req.full_url,
            500,
            "Internal Server Error",
            email.message.Message(),
            io.BytesIO(b'{"message":"boom"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(csh.GitHubApiError, match="HTTP 500"):
        csh.close_open_health_issues("Harlan144/Agents4Bio", token="tok")
    assert seen_ua == ["Python-urllib/3"]


def test_cli_close_on_recovery_and_report_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "tok-cli")

    # Missing or unhealthy --report-json must fail before touching GitHub API.
    def fail_if_called(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("GitHub API must not be called when report-json check fails")

    with monkeypatch.context() as m:
        m.setattr(csh, "_default_github_request", fail_if_called)

        missing = tmp_path / "missing.json"
        with pytest.raises(SystemExit, match="report not found"):
            csh.main(["--close-on-recovery", "--repo", "Harlan144/Agents4Bio", "--report-json", str(missing)])

        unhealthy = tmp_path / "bad.json"
        unhealthy.write_text(json.dumps({"status": "unhealthy", "errors": ["boom"]}), encoding="utf-8")
        with pytest.raises(SystemExit, match="expected 'ok'"):
            csh.main(["--close-on-recovery", "--repo", "Harlan144/Agents4Bio", "--report-json", str(unhealthy)])

    with pytest.raises(SystemExit):
        csh.main(["--report-failure", "--close-on-recovery", "--repo", "Harlan144/Agents4Bio"])

    # Healthy --report-json proceeds and closes via _default_github_request (mocked via urlopen).
    healthy = tmp_path / "ok.json"
    healthy.write_text(
        json.dumps({"status": "ok", "site_url": "https://agents4bio.com", "checked_at": "2026-12-10T12:45:00Z"}),
        encoding="utf-8",
    )

    seen_calls: list[tuple[str, str, bytes | None]] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 15.0):
        assert req.get_header("User-agent") == "Python-urllib/3"
        seen_calls.append((req.get_method(), req.full_url, req.data))
        if req.get_method() == "GET":
            body = json.dumps([_managed_issue(77)]).encode("utf-8")
            code = 200
        elif req.get_method() == "POST":
            body = json.dumps({"html_url": "https://github.com/Harlan144/Agents4Bio/issues/77#c1"}).encode("utf-8")
            code = 201
        else:
            body = json.dumps({"number": 77, "state": "closed", "state_reason": "completed"}).encode("utf-8")
            code = 200
        return urllib.response.addinfourl(io.BytesIO(body), email.message.Message(), req.full_url, code)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    rc = csh.main(
        [
            "--close-on-recovery",
            "--repo",
            "Harlan144/Agents4Bio",
            "--report-json",
            str(healthy),
            "--sha",
            "0123abcd",
            "--run-url",
            "https://github.com/Harlan144/Agents4Bio/actions/runs/555",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "closed"
    assert [c["issue_number"] for c in out["closed_issues"]] == [77]
    assert [m for m, _, _ in seen_calls] == ["GET", "POST", "PATCH"]
    assert json.loads(seen_calls[2][2].decode("utf-8")) == {"state": "closed", "state_reason": "completed"}

    # Isolated stdlib-only subprocess check for new CLI flag.
    proc = subprocess.run([sys.executable, "-I", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert proc.returncode == 0
    assert "--close-on-recovery" in proc.stdout


def test_health_check_workflow_recovery_step_and_lockfile_compat() -> None:
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = wf["jobs"]["health-check"]["steps"]

    # KAN-234 lockfile step remains intact.
    lock_steps = [s for s in steps if "verify_ci_lockfile.py" in s.get("run", "")]
    assert len(lock_steps) == 1
    assert "requirements/ci-datasets-lock.txt" in lock_steps[0]["run"]

    close_steps = [s for s in steps if "--close-on-recovery" in s.get("run", "")]
    assert len(close_steps) == 1
    close_step = close_steps[0]
    assert close_step.get("if") == "success()"
    assert "${{" not in close_step["run"]
    assert close_step["env"] == {
        "GITHUB_TOKEN": "${{ github.token }}",
        "GH_REPO": "${{ github.repository }}",
        "GITHUB_SHA_VAL": "${{ github.sha }}",
        "RUN_URL": "${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}",
    }
