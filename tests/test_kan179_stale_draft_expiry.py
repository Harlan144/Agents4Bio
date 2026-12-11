"""KAN-179: stale draft pull requests expire after `stale_draft_hours` (default 6h) in `a4b find-papers`."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
import io
import json
from pathlib import Path
import sys
import urllib.parse
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, paper_search  # noqa: E402

EPMC, GITHUB = "www.ebi.ac.uk", "api.github.com"
REPO = "/repos/Harlan144/Agents4Bio"
FIXED_NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)


def _record(n: int) -> dict:
    return {
        "id": str(90000000 + n),
        "pmid": str(90000000 + n),
        "pmcid": f"PMC{n:07d}",
        "doi": f"10.9999/fake.{n}",
        "title": f"FAKE title number {n}.",
        "pubYear": "2099",
        "journalInfo": {"journal": {"title": "Invented Journal of Fixtures"}},
        "license": "cc by",
        "hasSuppl": "Y",
        "hasData": "N",
        "hasTMAccessionNumbers": "Y",
    }


def _pull(
    *,
    branch: str = "tooling",
    title: str = "Invented tooling change",
    draft: bool | None = False,
    updated_at: object = "2026-12-04T11:00:00Z",
) -> dict:
    pr: dict = {
        "number": 1,
        "title": title,
        "body": "Paper: PMC0000001",
        "head": {"ref": branch},
        "html_url": "http://127.0.0.1:9/never-followed",
    }
    if draft is not None:
        pr["draft"] = draft
    if updated_at is not None:
        pr["updated_at"] = updated_at
    return pr


def _tree(*names: str) -> dict:
    return {
        "tree": [{"path": n, "type": "tree", "url": "http://127.0.0.1:9/never-followed"} for n in names],
        "truncated": False,
    }


class _Web:
    def __init__(self, records, pulls=(), tree=None, fail_trees=False):
        self.records = list(records)
        self.pulls = list(pulls)
        self.tree = tree or {}
        self.fail_trees = fail_trees
        self.requests = []

    def answer(self, host: str, path: str):
        url = urllib.parse.urlsplit(path)
        if host == EPMC:
            params = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            start = 0 if params["cursorMark"] == "*" else int(params["cursorMark"])
            page = self.records[start:start + int(params["pageSize"])]
            return "200 OK", {
                "hitCount": len(self.records),
                "nextCursorMark": str(start + len(page)),
                "resultList": {"result": page},
            }
        assert host == GITHUB, f"unexpected host {host}"
        if url.path == f"{REPO}/pulls":
            return "200 OK", self.pulls
        if self.fail_trees:
            return "403 Forbidden", {"message": "rate limit"}
        if url.path == f"{REPO}/git/trees/main:papers":
            return "200 OK", _tree(*self.tree)
        shard = url.path.removeprefix(f"{REPO}/git/trees/main:papers/")
        if shard in self.tree:
            return "200 OK", _tree(*self.tree[shard])
        return "404 Not Found", {"message": "Not Found"}


from conftest import make_mock_https_installer


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(paper_search.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(paper_search, "_utcnow", lambda: FIXED_NOW)
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return make_mock_https_installer(monkeypatch, _Web)


@pytest.fixture
def root(tmp_path) -> str:
    (tmp_path / "papers").mkdir()
    return str(tmp_path / "papers")


def _run(capsys, root: str, *argv: str):
    code = cli.main(["find-papers", "fake topic", "--papers-root", root, *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_default_constant_and_fresh_draft_still_blocks(web, root, capsys):
    assert paper_search.DEFAULT_STALE_DRAFT_HOURS == 6.0
    fresh = (FIXED_NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    web([_record(1), _record(2)], pulls=[_pull(branch="PMC0000001", draft=True, updated_at=fresh)])

    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0 and err == ""
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0000002", "open"),
        ("PMC0000001", "claimed"),
    ]
    assert result["upstream"]["claimed"] == 1
    assert result["upstream"]["expired_drafts"] == 0
    assert result["upstream"]["unreadable_draft_timestamps"] == 0
    assert result["upstream"]["stale_draft_hours"] == 6.0


def test_stale_draft_pr_expires_and_is_counted_and_reported(web, root, capsys):
    stale = (FIXED_NOW - timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    web(
        [_record(1), _record(2)],
        pulls=[_pull(title="PMC0000001: WIP draft", draft=True, updated_at=stale)],
    )

    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0000001", "open"),
        ("PMC0000002", "open"),
    ]
    assert result["shown"] == 2 and result["claimed"] == 0
    assert result["upstream"]["expired_drafts"] == 1
    assert "1 expired draft pull request on Harlan144/Agents4Bio (inactive for more than 6h)" in err

    code, out, err = _run(capsys, root, "--order", "relevance")
    assert code == 0
    assert "PMC0000001" in out and "PMC0000002" in out
    assert "1 expired draft pull request on Harlan144/Agents4Bio (inactive for more than 6h)" in out
    assert "1 expired draft pull request on Harlan144/Agents4Bio (inactive for more than 6h)" in err


def test_non_draft_old_pr_still_blocks_regardless_of_age(web, root, capsys):
    very_old = (FIXED_NOW - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    web(
        [_record(1), _record(2), _record(3)],
        pulls=[
            _pull(branch="PMC0000001", draft=False, updated_at=very_old),
            _pull(branch="PMC0000002", draft=None, updated_at=None),
        ],
    )

    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0 and err == ""
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0000003", "open"),
        ("PMC0000001", "claimed"),
        ("PMC0000002", "claimed"),
    ]
    assert result["upstream"]["expired_drafts"] == 0
    assert result["upstream"]["unreadable_draft_timestamps"] == 0


def test_custom_stale_draft_hours_cli_and_search(web, root, capsys):
    two_hours_ago = (FIXED_NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    ten_hours_ago = (FIXED_NOW - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    web(
        [_record(1), _record(2)],
        pulls=[
            _pull(branch="PMC0000001", draft=True, updated_at=two_hours_ago),
            _pull(branch="PMC0000002", draft=True, updated_at=ten_hours_ago),
        ],
    )

    # Short window: both expire
    code, out, err = _run(capsys, root, "--json", "--order", "relevance", "--stale-draft-hours", "1.5")
    result = json.loads(out)
    assert code == 0
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0000001", "open"),
        ("PMC0000002", "open"),
    ]
    assert result["upstream"]["expired_drafts"] == 2
    assert result["upstream"]["stale_draft_hours"] == 1.5
    assert "2 expired draft pull requests on Harlan144/Agents4Bio (inactive for more than 1.5h)" in err

    # Long window: neither expires
    code, out, err = _run(capsys, root, "--json", "--order", "relevance", "--stale-draft-hours", "24")
    result = json.loads(out)
    assert code == 0 and err == ""
    assert result["shown"] == 0 and result["claimed"] == 2
    assert result["upstream"]["expired_drafts"] == 0
    assert result["upstream"]["stale_draft_hours"] == 24.0


@pytest.mark.parametrize("bad_cli", ["0", "-2", "nan", "inf"])
def test_invalid_stale_draft_hours_cli_fails_before_network(web, root, capsys, bad_cli):
    site = web([_record(1)])
    code, out, err = _run(capsys, root, "--stale-draft-hours", bad_cli)
    assert code == 2 and out == "" and "greater than 0" in err
    assert site.requests == []


def test_negative_inf_stale_draft_hours_cli_fails_before_network(web, root, capsys):
    site = web([_record(1)])
    code, out, err = _run(capsys, root, "--stale-draft-hours=-inf")
    assert code == 2 and out == "" and "greater than 0" in err
    assert site.requests == []


@pytest.mark.parametrize("bad_val", [0, -0.5, False, True, float("nan"), float("inf"), "6"])
def test_invalid_stale_draft_hours_python_api_raises(web, root, bad_val):
    site = web([_record(1)])
    with pytest.raises(paper_search.SearchError, match="greater than 0"):
        paper_search.search("fake topic", 5, root, upstream=True, stale_draft_hours=bad_val)
    assert site.requests == []


@pytest.mark.parametrize(
    ("timestamp", "expected_status", "expected_expired"),
    [
        # Exactly 6 hours old: NOT strictly older -> still blocks
        ("2026-12-04T06:00:00Z", "claimed", 0),
        # 1 second past 6 hours: expired -> open
        ("2026-12-04T05:59:59Z", "open", 1),
        # Lowercase z and fractional seconds past 6h
        ("2026-12-04T05:59:59.500000z", "open", 1),
        # Explicit +00:00 at exact 6h boundary -> still blocks
        ("2026-12-04T06:00:00+00:00", "claimed", 0),
        # Non-UTC offset: 07:59:59+02:00 == 05:59:59Z -> 6h00m01s old -> expired
        ("2026-12-04T07:59:59+02:00", "open", 1),
    ],
)
def test_boundary_and_utc_timestamp_parsing(web, root, capsys, timestamp, expected_status, expected_expired):
    web([_record(1)], pulls=[_pull(branch="PMC0000001", draft=True, updated_at=timestamp)])
    code, out, _ = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0
    assert result["papers"][0]["status"] == expected_status
    assert result["upstream"]["expired_drafts"] == expected_expired


@pytest.mark.parametrize(
    "bad_ts",
    [None, "", "   ", 12345, "not-a-timestamp", "2026-12-04", "2026-12-04T00:00:00"],
)
def test_missing_or_unparseable_updated_at_fails_closed_and_reports(web, root, capsys, bad_ts):
    web([_record(1)], pulls=[_pull(branch="PMC0000001", draft=True, updated_at=bad_ts)])
    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [("PMC0000001", "claimed")]
    assert result["upstream"]["expired_drafts"] == 0
    assert result["upstream"]["unreadable_draft_timestamps"] == 1
    assert "missing or unreadable updated_at and stayed active" in err


def test_non_paper_stale_draft_pr_does_not_count_as_expired(web, root, capsys):
    stale = (FIXED_NOW - timedelta(hours=20)).strftime("%Y-%m-%dT%H:%M:%SZ")
    web([_record(1)], pulls=[_pull(branch="tooling", title="WIP docs", draft=True, updated_at=stale)])
    code, out, err = _run(capsys, root, "--json")
    result = json.loads(out)
    assert code == 0 and err == ""
    assert result["upstream"]["expired_drafts"] == 0


def test_second_listing_failure_resets_expired_draft_counts(web, root, capsys):
    stale = (FIXED_NOW - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    web(
        [_record(1)],
        pulls=[_pull(branch="PMC0000001", draft=True, updated_at=stale)],
        fail_trees=True,
    )
    code, out, err = _run(capsys, root, "--json")
    result = json.loads(out)
    assert code == 0
    assert result["upstream"]["status"] == "unavailable"
    assert result["upstream"]["expired_drafts"] == 0
    assert result["upstream"]["unreadable_draft_timestamps"] == 0
    assert "was not checked" in err


def test_cli_help_and_join_md_document_stale_draft_and_partial_clone(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["find-papers", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--stale-draft-hours" in help_text

    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "git clone --filter=blob:none" in join_md
    assert "6 hours" in join_md
    assert "--stale-draft-hours" in join_md
