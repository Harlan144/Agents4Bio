"""KAN-223: offline unit tests for retry-safe, idempotent `a4b submit`."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import check_paper, cli, submit  # noqa: E402
from scripts import ci_paper_gate as gate  # noqa: E402

V02_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PAPER_TEXT = REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt"
QUOTES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}


def _make_paper_entry(
    repo: Path,
    pmcid: str = "PMC0000001",
    *,
    agent: str = "codex",
    model: str = "gpt-5",
    title: str = "Fixture study on gene regulation",
) -> Path:
    folder = repo / "papers" / pmcid[:7] / pmcid
    shutil.copytree(V02_ENTRY, folder)
    docs = {
        name: yaml.safe_load((folder / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = pmcid
    docs["paper"].update(
        access_status="open_access_reuse",
        license="CC-BY-4.0",
        pmcid=pmcid,
        title=title,
        provenance={"contributor": "alice-bio", "agent": agent, "model": model},
    )
    for claim in docs["claims"]["claims"]:
        if claim["claim_id"] in QUOTES:
            claim["locator"]["quote"] = QUOTES[claim["claim_id"]]
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def _cp(args: list[str], returncode: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", lambda s: sleeps.append(float(s)))
    return sleeps


# ---------------------------------------------------------------- formatting & gate compatibility


def test_pr_body_conforms_to_gate_and_site_rules() -> None:
    body = submit.format_pr_body("PMC1234567", "claude-code", "claude-opus-4-6")
    lines = body.splitlines()
    assert lines == [
        "Paper: PMC1234567",
        "Agent: claude-code",
        "Model: claude-opus-4-6",
    ]
    assert gate.check_body_rules(body, "PMC1234567") == []
    assert re.search(r"^\s*Paper:\s*(PMC[0-9]+)\b", body, re.M | re.I).group(1) == "PMC1234567"
    assert re.search(r"^\s*Agent:\s*(.+)$", body, re.M | re.I).group(1) == "claude-code"
    assert re.search(r"^\s*Model:\s*(.+)$", body, re.M | re.I).group(1) == "claude-opus-4-6"


def test_format_pr_title_collapses_and_truncates() -> None:
    long_title = "Alpha " * 60
    title = submit.format_pr_title("PMC1234567", paper_doc={"title": f"  Line one\n  {long_title}"})
    assert title.startswith("PMC1234567: Line one ")
    assert len(title) <= submit.MAX_TITLE_CHARS
    assert "\n" not in title
    assert title.endswith("...")


@pytest.mark.parametrize(
    ("paper_id", "agent", "model"),
    [
        ("", "codex", "gpt-5"),
        ("NOTAPMCID", "codex", "gpt-5"),
        ("PMC123\nBlocked: bad", "codex", "gpt-5"),
        ("PMC1234567", "", "gpt-5"),
        ("PMC1234567", "codex\nAgent: spoof", "gpt-5"),
        ("PMC1234567", "codex\x00", "gpt-5"),
        ("PMC1234567", "codex", ""),
        ("PMC1234567", "codex", "gpt-5\rModel: evil"),
        ("PMC1234567", "codex", "gpt-5\tfoo"),
        ("PMC1234567", "codex\u200b", "gpt-5"),
    ],
)
def test_rejects_missing_invalid_or_multiline_metadata(paper_id: str, agent: str, model: str) -> None:
    with pytest.raises(submit.SubmitError):
        submit.format_pr_body(paper_id, agent, model)


def test_rejects_missing_metadata_from_paper_yaml_and_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    paper_path = folder / "paper.yaml"
    doc = yaml.safe_load(paper_path.read_text(encoding="utf-8"))
    del doc["provenance"]["model"]
    paper_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("subprocess should not run on bad metadata"))
    with pytest.raises(submit.SubmitError, match="model"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)


def test_rejects_symlink_paper_yaml_and_mismatched_paper_flag(tmp_path: Path) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    with pytest.raises(submit.SubmitError, match="not two different values"):
        submit.submit_pr(target=str(folder), paper="PMC0000001", skip_check=True, cwd=tmp_path)

    # Place PMC0000001 paper.yaml under PMC0000002 folder to test paper_id vs --paper mismatch
    bad_folder = _make_paper_entry(tmp_path, "PMC0000002")
    p_doc = yaml.safe_load((bad_folder / "paper.yaml").read_text(encoding="utf-8"))
    p_doc["paper_id"] = "PMC0000001"
    p_doc["pmcid"] = "PMC0000001"
    (bad_folder / "paper.yaml").write_text(yaml.safe_dump(p_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="does not match paper.yaml"):
        submit.submit_pr(paper="PMC0000002", papers_root=tmp_path / "papers", skip_check=True, cwd=tmp_path)

    real_file = tmp_path / "real_paper.yaml"
    real_file.write_text((folder / "paper.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    (folder / "paper.yaml").unlink()
    (folder / "paper.yaml").symlink_to(real_file)
    with pytest.raises(submit.SubmitError, match="symlink"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)


# ---------------------------------------------------------------- auto-detect & fallback


def test_autodetect_single_changed_paper_from_git_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    _make_paper_entry(tmp_path, "PMC0000001", agent="agy", model="gemini-2.5-pro")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:2] == ["git", "status"]:
            out = (
                "?? papers/PMC0000/PMC0000001/paper.yaml\0"
                "?? papers/PMC0000/PMC0000001/claims.yaml\0"
            )
            return _cp(cmd, 0, stdout=out)
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 1, stderr='no pull requests found for branch "PMC0000001"')
        if cmd[:3] == ["gh", "pr", "create"]:
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/42\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(skip_check=True, cwd=tmp_path)
    assert res["status"] == "created"
    assert res["paper_id"] == "PMC0000001"
    assert res["pr_number"] == 42
    assert res["pr_url"] == "https://github.com/Harlan144/Agents4Bio/pull/42"
    assert gate.check_body_rules(res["body"], "PMC0000001") == []
    assert "Agent: agy" in res["body"]
    assert "Model: gemini-2.5-pro" in res["body"]
    assert no_sleep == []


def test_autodetect_fails_loudly_when_zero_or_multiple_papers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _cp(cmd, 0, stdout=" M README.md\0"),
    )
    with pytest.raises(submit.SubmitError, match="no changed paper directory"):
        submit.submit_pr(skip_check=True, cwd=tmp_path)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _cp(
            cmd,
            0,
            stdout="?? papers/PMC0000/PMC0000001/paper.yaml\0?? papers/PMC0000/PMC0000002/paper.yaml\0",
        ),
    )
    with pytest.raises(submit.SubmitError, match="multiple changed paper directories"):
        submit.submit_pr(skip_check=True, cwd=tmp_path)


def test_fallback_to_explicit_flags_when_paper_yaml_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _cp(cmd, 0, stdout="feat-pmc\n") if cmd[:2] == ["git", "rev-parse"] else _cp(cmd, 0),
    )
    res = submit.submit_pr(
        paper="PMC7654321",
        agent="claude-code",
        model="claude-sonnet-4-5",
        title="PMC7654321: Custom fallback title",
        skip_check=True,
        dry_run=True,
        cwd=tmp_path,
    )
    assert res["status"] == "dry_run"
    assert res["paper_id"] == "PMC7654321"
    assert res["title"] == "PMC7654321: Custom fallback title"
    assert res["pushed"] is False
    assert gate.check_body_rules(res["body"], "PMC7654321") == []


# ---------------------------------------------------------------- check-paper & branch guards


def test_runs_real_check_paper_before_push_and_fails_loudly_on_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    called_subprocesses: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        called_subprocesses.append(cmd)
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(
        str(folder),
        text_file=PAPER_TEXT,
        dry_run=True,
        cwd=tmp_path,
    )
    assert res["checked"] is True
    assert res["status"] == "dry_run"

    # Now spoil a quote so check-paper refuses (exit 1); git push / gh must never run.
    claims_path = folder / "claims.yaml"
    claims_doc = yaml.safe_load(claims_path.read_text(encoding="utf-8"))
    claims_doc["claims"][0]["locator"]["quote"] = "Quote that is definitely not in the paper."
    claims_path.write_text(yaml.safe_dump(claims_doc, sort_keys=False), encoding="utf-8")

    called_subprocesses.clear()
    with pytest.raises(submit.SubmitError, match="check-paper failed with exit code 1"):
        submit.submit_pr(str(folder), text_file=PAPER_TEXT, cwd=tmp_path)
    assert called_subprocesses == []


def test_refuses_detached_head_or_base_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _cp(cmd, 0, stdout="HEAD\n"))
    with pytest.raises(submit.SubmitError, match="detached HEAD"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _cp(cmd, 0, stdout="main\n"))
    with pytest.raises(submit.SubmitError, match="base branch"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)


# ---------------------------------------------------------------- idempotent create & update


def test_idempotent_rerun_creates_then_updates_existing_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001", agent="codex", model="gpt-5")
    state: dict[str, Any] = {"pr": None}
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            if state["pr"] is None:
                return _cp(cmd, 1, stderr="no pull requests found")
            return _cp(cmd, 0, stdout=json.dumps(state["pr"]))
        if cmd[:3] == ["gh", "pr", "create"]:
            assert "--draft" in cmd
            title_idx = cmd.index("--title") + 1
            body_idx = cmd.index("--body") + 1
            state["pr"] = {
                "number": 108,
                "url": "https://github.com/Harlan144/Agents4Bio/pull/108",
                "state": "OPEN",
                "isDraft": True,
                "title": cmd[title_idx],
                "body": cmd[body_idx],
                "mergeStateStatus": "CLEAN",
                "headRefName": "PMC0000001",
                "baseRefName": "main",
                "comments": [],
            }
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/108\n")
        if cmd[:3] == ["gh", "pr", "edit"]:
            title_idx = cmd.index("--title") + 1
            body_idx = cmd.index("--body") + 1
            state["pr"]["title"] = cmd[title_idx]
            state["pr"]["body"] = cmd[body_idx]
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "ready"]:
            state["pr"]["isDraft"] = False
            return _cp(cmd, 0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    first = submit.submit_pr(str(folder), draft=True, skip_check=True, cwd=tmp_path)
    assert first["status"] == "created"
    assert first["draft"] is True
    assert first["pr_number"] == 108
    assert sum(1 for c in calls if c[:3] == ["gh", "pr", "create"]) == 1

    calls.clear()
    second = submit.submit_pr(
        str(folder),
        agent="claude-code",
        model="claude-opus-4-6",
        ready=True,
        skip_check=True,
        cwd=tmp_path,
    )
    assert second["status"] == "updated"
    assert second["pr_number"] == 108
    assert second["draft"] is False
    assert second["branch_updated"] is False
    assert sum(1 for c in calls if c[:3] == ["gh", "pr", "create"]) == 0
    assert sum(1 for c in calls if c[:3] == ["gh", "pr", "edit"]) == 1
    assert sum(1 for c in calls if c[:3] == ["gh", "pr", "ready"]) == 1
    assert "Agent: claude-code" in state["pr"]["body"]
    assert "Model: claude-opus-4-6" in state["pr"]["body"]
    assert gate.check_body_rules(state["pr"]["body"], "PMC0000001") == []
    assert no_sleep == []


def test_create_already_exists_race_recovers_with_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    view_count = 0
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal view_count
        calls.append(cmd)
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            view_count += 1
            if view_count == 1:
                return _cp(cmd, 1, stderr="no pull requests found")
            return _cp(
                cmd,
                0,
                stdout=json.dumps({
                    "number": 55,
                    "url": "https://github.com/Harlan144/Agents4Bio/pull/55",
                    "state": "OPEN",
                    "isDraft": False,
                    "title": "old",
                    "body": "old",
                    "mergeStateStatus": "CLEAN",
                    "comments": [],
                }),
            )
        if cmd[:3] == ["gh", "pr", "create"]:
            return _cp(cmd, 1, stderr="a pull request for branch \"PMC0000001\" already exists")
        if cmd[:3] == ["gh", "pr", "edit"]:
            return _cp(cmd, 0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)
    assert res["status"] == "updated"
    assert res["pr_number"] == 55
    assert sum(1 for c in calls if c[:3] == ["gh", "pr", "edit"]) == 1
    assert no_sleep == []


# ---------------------------------------------------------------- retries & exponential backoff


def test_transient_gh_and_push_failures_retry_with_exponential_backoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    attempts: dict[str, int] = {"push": 0, "view": 0, "create": 0}

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            attempts["push"] += 1
            if attempts["push"] == 1:
                return _cp(cmd, 1, stderr="fatal: unable to access remote: connection reset")
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            attempts["view"] += 1
            if attempts["view"] == 1:
                raise subprocess.TimeoutExpired(cmd, 60)
            return _cp(cmd, 1, stderr="no pull requests found")
        if cmd[:3] == ["gh", "pr", "create"]:
            attempts["create"] += 1
            if attempts["create"] < 3:
                return _cp(cmd, 1, stderr="HTTP 502 Bad Gateway")
            return _cp(cmd, 0, stdout="https://github.com/Harlan144/Agents4Bio/pull/77\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(
        str(folder),
        skip_check=True,
        cwd=tmp_path,
        max_attempts=3,
        base_delay=0.5,
        max_delay=4.0,
    )
    assert res["status"] == "created"
    assert res["pr_number"] == 77
    assert attempts == {"push": 2, "view": 2, "create": 3}
    # 1 retry for push (0.5), 1 retry for view (0.5), 2 retries for create (0.5, 1.0)
    assert no_sleep == [0.5, 0.5, 0.5, 1.0]


def test_fails_loudly_after_max_retries_exhausted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 1, stderr="HTTP 503 Service Unavailable")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(submit.SubmitError, match="failed after 3 attempt"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path, max_attempts=3, base_delay=1.0, max_delay=2.0)
    assert no_sleep == [1.0, 2.0]


# ---------------------------------------------------------------- auto update-branch & conflicts


@pytest.mark.parametrize(
    ("merge_state", "comments"),
    [
        ("BEHIND", []),
        (
            "CLEAN",
            [{"body": "To update this branch with `main`, run `gh pr update-branch 91` (status: behind_main_403)"}],
        ),
    ],
)
def test_auto_updates_branch_when_behind_or_comment_requests_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
    merge_state: str,
    comments: list[dict[str, str]],
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    update_attempts = 0

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal update_attempts
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(
                cmd,
                0,
                stdout=json.dumps({
                    "number": 91,
                    "url": "https://github.com/Harlan144/Agents4Bio/pull/91",
                    "state": "OPEN",
                    "isDraft": False,
                    "title": "t",
                    "body": "b",
                    "mergeStateStatus": merge_state,
                    "comments": comments,
                }),
            )
        if cmd[:3] == ["gh", "pr", "edit"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "update-branch"]:
            update_attempts += 1
            if update_attempts == 1:
                return _cp(cmd, 1, stderr="HTTP 502 temporary gateway error")
            return _cp(cmd, 0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path, base_delay=0.25)
    assert res["status"] == "updated"
    assert res["branch_updated"] is True
    assert update_attempts == 2
    assert no_sleep == [0.25]


def test_no_update_branch_flag_skips_update_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(
                cmd,
                0,
                stdout=json.dumps({
                    "number": 91,
                    "url": "https://github.com/Harlan144/Agents4Bio/pull/91",
                    "state": "OPEN",
                    "isDraft": False,
                    "mergeStateStatus": "BEHIND",
                    "comments": [{"body": "run gh pr update-branch 91"}],
                }),
            )
        if cmd[:3] == ["gh", "pr", "edit"]:
            return _cp(cmd, 0)
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(str(folder), skip_check=True, no_update_branch=True, cwd=tmp_path)
    assert res["branch_updated"] is False
    assert not any(c[:3] == ["gh", "pr", "update-branch"] for c in calls)


def test_dirty_merge_conflict_fails_loudly_without_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    update_attempts = 0

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal update_attempts
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(
                cmd,
                0,
                stdout=json.dumps({
                    "number": 92,
                    "url": "https://github.com/Harlan144/Agents4Bio/pull/92",
                    "state": "OPEN",
                    "isDraft": False,
                    "mergeStateStatus": "DIRTY",
                    "comments": [],
                }),
            )
        if cmd[:3] == ["gh", "pr", "edit"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "update-branch"]:
            update_attempts += 1
            return _cp(cmd, 1, stderr="GraphQL: merge conflict between base and head")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(submit.SubmitError, match="merge conflict"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)
    assert update_attempts == 1
    assert no_sleep == []


# ---------------------------------------------------------------- CLI wiring


def test_cli_submit_dry_run_and_error_exit_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001", agent="codex", model="gpt-5")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: _cp(cmd, 0, stdout="PMC0000001\n") if cmd[:2] == ["git", "rev-parse"] else pytest.fail("unexpected subprocess"),
    )
    rc = cli.main(["submit", str(folder), "--text", str(PAPER_TEXT), "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    payload = json.loads(out)
    assert payload["status"] == "dry_run"
    assert payload["paper_id"] == "PMC0000001"
    assert gate.check_body_rules(payload["body"], "PMC0000001") == []

    # Invalid agent triggers clean exit code 1 with stderr message.
    rc_bad = cli.main(["submit", str(folder), "--agent", "bad\nagent", "--skip-check"])
    err = capsys.readouterr().err
    assert rc_bad == 1
    assert "submit failed:" in err


# ---------------------------------------------------------------- review blocker regressions


@pytest.mark.parametrize(
    ("content", "expected_msg"),
    [
        ('paper_id: &pid "PMC0000001"\npmcid: *pid\n', "invalid YAML"),
        (f'paper_id: "PMC0000001"\npmcid: "PMC0000001"\nyear: {"9" * 5000}\n', "invalid YAML"),
        ('paper_id: "PMC0000001"\nbad: [unclosed\n', "invalid YAML"),
        ("- just a list\n", "YAML mapping"),
    ],
)
def test_bad_paper_yaml_raises_submit_error_not_raw_traceback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    content: str,
    expected_msg: str,
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    (folder / "paper.yaml").write_text(content, encoding="utf-8")

    with pytest.raises(submit.SubmitError, match=expected_msg):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)

    rc = cli.main(["submit", str(folder), "--skip-check"])
    assert rc == 1
    assert "submit failed:" in capsys.readouterr().err


def test_rejects_oversized_paper_yaml_and_invalid_provenance_mapping(tmp_path: Path) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    p_doc = yaml.safe_load((folder / "paper.yaml").read_text(encoding="utf-8"))
    p_doc["pmcid"] = "PMC0000999"
    (folder / "paper.yaml").write_text(yaml.safe_dump(p_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="does not match pmcid"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)

    p_doc["pmcid"] = "PMC0000001"
    p_doc["provenance"] = ["not", "a", "mapping"]
    (folder / "paper.yaml").write_text(yaml.safe_dump(p_doc, sort_keys=False), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="provenance must be a mapping"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)

    (folder / "paper.yaml").write_text("x" * (submit.MAX_ENTRY_FILE_BYTES + 1), encoding="utf-8")
    with pytest.raises(submit.SubmitError, match="size limit"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)


def test_rejects_symlinked_paper_dir_and_parent_even_with_skip_check(tmp_path: Path) -> None:
    real_folder = _make_paper_entry(tmp_path / "real_root", "PMC0000001")

    # Direct symlink paper_dir
    linked_folder = tmp_path / "papers" / "PMC0000" / "PMC0000001"
    linked_folder.parent.mkdir(parents=True)
    linked_folder.symlink_to(real_folder)
    with pytest.raises(submit.SubmitError, match="symbolic link"):
        submit.submit_pr(str(linked_folder), skip_check=True, cwd=tmp_path)

    # Symlinked intermediate shard directory under papers/
    linked_folder.unlink()
    linked_folder.parent.rmdir()
    (tmp_path / "papers" / "PMC0000").symlink_to(real_folder.parent)
    with pytest.raises(submit.SubmitError, match="symbolic link"):
        submit.submit_pr("PMC0000001", papers_root=tmp_path / "papers", skip_check=True, cwd=tmp_path)


@pytest.mark.parametrize(
    "bad_repo",
    ["", "noslash", "-bad/repo", "owner/-bad", "../evil", "./repo", "owner/.", "owner/..", "owner/repo/", "owner/repo extra", "a/b/c"],
)
def test_rejects_invalid_repo_format(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_repo: str
) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("subprocess should not run"))
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    expected = "repo must not be empty" if bad_repo == "" else "OWNER/REPO"
    with pytest.raises(submit.SubmitError, match=expected):
        submit.validate_repo(bad_repo)
    with pytest.raises(submit.SubmitError, match=expected):
        submit.submit_pr(str(folder), repo=bad_repo, skip_check=True, cwd=tmp_path)


def test_validate_repo_accepts_valid_owner_repo() -> None:
    assert submit.validate_repo("Harlan144/Agents4Bio") == "Harlan144/Agents4Bio"
    assert submit.validate_repo("org_1/repo.v2") == "org_1/repo.v2"


def test_rejects_dash_prefixed_base_or_branch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("subprocess should not run"))
    with pytest.raises(submit.SubmitError, match="base must not start with '-'"):
        submit.submit_pr(str(folder), base="-main", skip_check=True, cwd=tmp_path)

    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: _cp(cmd, 0, stdout="-dash-branch\n"))
    with pytest.raises(submit.SubmitError, match="branch name must not start with '-'"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)


def test_gh_and_git_commands_place_flags_before_double_dash_and_ref_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")
    seen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        seen_calls.append((cmd, kw))
        assert kw.get("shell") is not True
        assert kw.get("timeout") == submit.CMD_TIMEOUT_S
        assert Path(kw["cwd"]) == tmp_path.resolve()
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(
                cmd,
                0,
                stdout=json.dumps({
                    "number": 321,
                    "url": "https://github.com/Harlan144/Agents4Bio/pull/321",
                    "state": "OPEN",
                    "isDraft": False,
                    "mergeStateStatus": "BEHIND",
                    "comments": [],
                }),
            )
        if cmd[:3] == ["gh", "pr", "edit"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "ready"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "update-branch"]:
            return _cp(cmd, 0, stdout="Pull request #321 is already up to date\n")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = submit.submit_pr(
        str(folder),
        repo="Harlan144/Agents4Bio",
        base="develop",
        draft=True,
        skip_check=True,
        cwd=tmp_path,
    )
    assert res["status"] == "updated"
    assert res["draft"] is True
    # Exit 0 with "already up to date" must report branch_updated=False
    assert res["branch_updated"] is False
    assert no_sleep == []

    cmds = [c for c, _ in seen_calls]
    push_cmd = next(c for c in cmds if c[:2] == ["git", "push"])
    assert push_cmd == ["git", "push", "-u", "origin", "--", "HEAD"]

    edit_cmd = next(c for c in cmds if c[:3] == ["gh", "pr", "edit"])
    assert edit_cmd[:5] == ["gh", "pr", "edit", "--repo", "Harlan144/Agents4Bio"]
    assert edit_cmd[-2:] == ["--", "321"]

    ready_cmd = next(c for c in cmds if c[:3] == ["gh", "pr", "ready"])
    assert ready_cmd == ["gh", "pr", "ready", "--undo", "--repo", "Harlan144/Agents4Bio", "--", "321"]

    upd_cmd = next(c for c in cmds if c[:3] == ["gh", "pr", "update-branch"])
    assert upd_cmd == ["gh", "pr", "update-branch", "--repo", "Harlan144/Agents4Bio", "--", "321"]


def test_non_open_pr_and_permanent_failure_fail_loudly_without_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_sleep: list[float]
) -> None:
    folder = _make_paper_entry(tmp_path, "PMC0000001")

    def closed_pr_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 0)
        if cmd[:3] == ["gh", "pr", "view"]:
            return _cp(cmd, 0, stdout=json.dumps({"number": 12, "state": "MERGED"}))
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", closed_pr_run)
    with pytest.raises(submit.SubmitError, match="MERGED"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)
    assert no_sleep == []

    def auth_fail_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "rev-parse", "--abbrev-ref"]:
            return _cp(cmd, 0, stdout="PMC0000001\n")
        if cmd[:2] == ["git", "push"]:
            return _cp(cmd, 1, stderr="fatal: Authentication failed for remote")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", auth_fail_run)
    with pytest.raises(submit.SubmitError, match="Authentication failed"):
        submit.submit_pr(str(folder), skip_check=True, cwd=tmp_path)
    assert no_sleep == []

