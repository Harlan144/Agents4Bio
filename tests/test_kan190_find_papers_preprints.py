"""KAN-190: `a4b find-papers --include-preprints` lists eligible preprints while skipping those with published versions (KAN-202).

All Europe PMC and GitHub responses are served by in-memory fakes; no test touches the network.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
import io
import json
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import catalogue, cli, paper_search  # noqa: E402

EPMC, GITHUB = "www.ebi.ac.uk", "api.github.com"
REPO = "/repos/Harlan144/Agents4Bio"
SECRET = "SECRET_ABSTRACT_OR_NOTE"
FIXED_NOW = datetime(2026, 12, 4, 12, 0, 0, tzinfo=timezone.utc)


def _pmc_record(n: int, **over) -> dict:
    record = {
        "id": str(90000000 + n),
        "source": "MED",
        "pmid": str(90000000 + n),
        "pmcid": f"PMC{n:07d}",
        "doi": f"10.9999/journal.{n}",
        "title": f"FAKE journal title {n}.",
        "pubYear": "2026",
        "journalInfo": {"journal": {"title": "Invented Journal of Fixtures"}},
        "license": "cc by",
        "hasSuppl": "Y",
        "hasData": "N",
        "hasTMAccessionNumbers": "Y",
        "abstractText": SECRET,
    }
    record.update(over)
    return record


def _ppr_record(n: int, server: str = "bioRxiv", **over) -> dict:
    record = {
        "id": f"PPR{n:07d}",
        "source": "PPR",
        "pmid": None,
        "pmcid": None,
        "doi": f"10.1101/2026.01.01.{n:06d}",
        "title": f"FAKE preprint title {n}.",
        "pubYear": "2026",
        "journalInfo": None,
        "bookOrReportDetails": {"publisher": server, "yearOfPublication": 2026},
        "pubTypeList": {"pubType": ["Preprint"]},
        "license": "cc by",
        "hasSuppl": "Y",
        "hasData": "Y",
        "hasTMAccessionNumbers": "N",
        "commentCorrectionList": None,
        "versionList": {"version": [{"id": f"PPR{n:07d}", "source": "PPR", "versionNumber": 1}]},
        "abstractText": SECRET,
        "affiliation": SECRET,
        "authorString": SECRET,
    }
    record.update(over)
    return record


def _pull(*, branch="tooling", title="Invented PR", draft=False, updated_at="2026-12-04T11:00:00Z") -> dict:
    return {
        "number": 1,
        "title": title,
        "body": "",
        "head": {"ref": branch},
        "draft": draft,
        "updated_at": updated_at,
        "html_url": "http://127.0.0.1:9/never-followed",
    }


def _tree(*names: str) -> dict:
    return {
        "tree": [{"path": n, "type": "tree", "url": "http://127.0.0.1:9/never-followed"} for n in names],
        "truncated": False,
    }


class _Web:
    def __init__(self, records, pulls=(), tree=None):
        self.records = list(records)
        self.pulls = list(pulls)
        self.tree = tree or {}
        self.epmc_calls: list[dict[str, str]] = []
        self.github_paths: list[str] = []

    def answer(self, host: str, path: str):
        url = urllib.parse.urlsplit(path)
        if host == EPMC:
            params = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            self.epmc_calls.append(params)
            start = 0 if params["cursorMark"] == "*" else int(params["cursorMark"])
            page = self.records[start:start + int(params["pageSize"])]
            return "200 OK", {
                "hitCount": len(self.records),
                "nextCursorMark": str(start + len(page)),
                "resultList": {"result": page},
            }
        assert host == GITHUB, f"unexpected host {host}"
        self.github_paths.append(url.path)
        if url.path == f"{REPO}/pulls":
            return "200 OK", self.pulls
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
    return make_mock_https_installer(monkeypatch, _Web, record_headers=False)


@pytest.fixture
def root(tmp_path) -> Path:
    p = tmp_path / "papers"
    p.mkdir()
    return p


def _run(capsys, root: Path, *argv: str) -> tuple[int, str, str]:
    code = cli.main(["find-papers", "fake topic", "--papers-root", str(root), "--order", "relevance", *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize(
    ("access", "expected_access", "licence"),
    [
        ("reuse", '(LICENSE:"cc0" OR LICENSE:"cc by") AND ', "cc by"),
        ("free", 'NOT (LICENSE:"cc0" OR LICENSE:"cc by") AND ', "cc by-nc"),
        ("any", "", "cc by"),
    ],
)
def test_include_preprints_query_construction(web, root, capsys, access, expected_access, licence):
    site = web([_ppr_record(1, license=licence)])
    code, _, err = _run(capsys, root, "--offline", "--include-preprints", "--access", access)
    assert code == 0 and err == ""
    expected = (
        f'(fake topic) AND OPEN_ACCESS:y AND IN_EPMC:y AND HAS_FT:y AND {expected_access}'
        '(PUB_TYPE:"research-article" OR SRC:PPR) AND NOT PUB_TYPE:review AND NOT PUB_TYPE:"retracted publication"'
    )
    assert site.epmc_calls[0]["query"] == expected
    assert "NOT SRC:PPR" not in site.epmc_calls[0]["query"]


def test_default_query_keeps_pmc_only_filters(web, root, capsys):
    site = web([_pmc_record(1)])
    code, _, _ = _run(capsys, root, "--offline")
    assert code == 0
    assert site.epmc_calls[0]["query"].endswith('PUB_TYPE:"research-article" AND NOT PUB_TYPE:review AND '
                                                'NOT PUB_TYPE:"retracted publication" AND NOT SRC:PPR')


def test_invalid_include_preprints_type_raises(root):
    with pytest.raises(paper_search.SearchError, match="--include-preprints"):
        paper_search.build_query("fake topic", include_preprints="yes")  # type: ignore[arg-type]


def test_unpublished_preprint_records_are_accepted_and_rendered(web, root, capsys):
    ppr1 = _ppr_record(1, server="bioRxiv")
    ppr2 = _ppr_record(
        2,
        server="medRxiv",
        commentCorrectionList={
            "commentCorrection": [{"source": "PPR", "id": "PPR0000099", "type": "Update in", "orderIn": 1}]
        },
    )
    pmc = _pmc_record(3)
    web([ppr1, pmc, ppr2])

    code, out_json, err = _run(capsys, root, "--offline", "--include-preprints", "--json")
    assert code == 0 and err == ""
    data = json.loads(out_json)
    assert SECRET not in out_json
    assert data["include_preprints"] is True
    assert data["published_preprints_skipped"] == 0
    assert data["published_preprints"] == []
    assert data["shown"] == 3
    assert [(p["paper_id"], p["ppr_id"], p["pmcid"], p["journal"], p["preprint"]) for p in data["papers"]] == [
        ("PPR0000001", "PPR0000001", None, "bioRxiv", True),
        ("PMC0000003", None, "PMC0000003", "Invented Journal of Fixtures", False),
        ("PPR0000002", "PPR0000002", None, "medRxiv", True),
    ]

    code, out_txt, err = _run(capsys, root, "--offline", "--include-preprints")
    assert code == 0 and err == ""
    assert SECRET not in out_txt
    lines = out_txt.strip().splitlines()
    header = lines[2]
    assert header.split()[0] == "paper_id"
    assert "PPR0000001" in lines[3] and "bioRxiv" in lines[3] and "10.1101/2026.01.01.000001" in lines[3]
    assert "2026" in lines[3] and "[preprint] FAKE preprint title 1." in lines[3]
    assert "PMC0000003" in lines[4] and "[preprint]" not in lines[4]
    assert "PPR0000002" in lines[5] and "medRxiv" in lines[5] and "[preprint] FAKE preprint title 2." in lines[5]


@pytest.mark.parametrize(
    ("overrides", "expected_pub_id"),
    [
        ({"pmcid": "PMC7654321"}, "PMC7654321"),
        ({"pmid": "42864355"}, "PMID:42864355"),
        (
            {
                "commentCorrectionList": {
                    "commentCorrection": [
                        {
                            "source": "MED",
                            "id": "42864355",
                            "reference": f"Nature. 2026; {SECRET}",
                            "note": SECRET,
                            "type": "Preprint of",
                        }
                    ]
                }
            },
            "PMID:42864355",
        ),
        (
            {
                "commentCorrectionList": {
                    "commentCorrection": [{"source": "PMC", "id": "PMC9876543", "type": "Preprint of"}]
                }
            },
            "PMC9876543",
        ),
        (
            {
                "commentCorrectionList": {
                    "commentCorrection": [{"source": "MED", "id": "41111111", "type": "Update in"}]
                }
            },
            "PMID:41111111",
        ),
        (
            {
                "versionList": {
                    "version": [
                        {"id": "PPR0000001", "source": "PPR", "versionNumber": 1},
                        {"id": "PMC5555555", "source": "PMC", "versionNumber": 2},
                    ]
                }
            },
            "PMC5555555",
        ),
        ({"hasPublishedVersion": "Y"}, "published"),
        ({"isPublished": True}, "published"),
        ({"publishedVersion": {"source": "PMC", "id": "PMC4444444"}}, "PMC4444444"),
    ],
)
def test_preprint_with_published_version_is_skipped_counted_and_reported(
    web, root, capsys, overrides, expected_pub_id
):
    published_ppr = _ppr_record(1, **overrides)
    open_ppr = _ppr_record(2, server="medRxiv")
    web([published_ppr, open_ppr])

    code, out_json, err = _run(capsys, root, "--offline", "--include-preprints", "--json")
    assert code == 0
    assert SECRET not in out_json and SECRET not in err
    data = json.loads(out_json)
    assert data["shown"] == 1
    assert [p["paper_id"] for p in data["papers"]] == ["PPR0000002"]
    assert data["published_preprints_skipped"] == 1
    assert data["published_preprints"] == [
        {"ppr_id": "PPR0000001", "doi": "10.1101/2026.01.01.000001", "published_id": expected_pub_id}
    ]
    assert "1 preprint skipped because Europe PMC lists a peer-reviewed published version" in err

    code, out_txt, err = _run(capsys, root, "--offline", "--include-preprints")
    assert code == 0
    assert SECRET not in out_txt and SECRET not in err
    assert "1 preprint skipped because Europe PMC lists a peer-reviewed published version" in out_txt
    assert "PPR0000001" not in "\n".join(out_txt.splitlines()[3:])
    assert "PPR0000002" in out_txt


def test_skipped_published_preprints_do_not_consume_limit_and_page_cleanly(web, root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "PAGE_SIZE", 2)
    records = [
        _ppr_record(1, hasPublishedVersion="Y"),
        _ppr_record(2, isPublished=True),
        _ppr_record(3, commentCorrectionList={"commentCorrection": [{"source": "MED", "id": "99", "type": "Preprint of"}]}),
        _ppr_record(4),
        _ppr_record(5),
    ]
    web(records)

    code, out_json, _ = _run(capsys, root, "--offline", "--include-preprints", "--limit", "2", "--json")
    assert code == 0
    data = json.loads(out_json)
    assert data["published_preprints_skipped"] == 3
    assert data["shown"] == 2
    assert [p["paper_id"] for p in data["papers"]] == ["PPR0000004", "PPR0000005"]


def test_hostile_published_ref_id_is_not_echoed(web, root, capsys):
    ppr = _ppr_record(
        1,
        commentCorrectionList={
            "commentCorrection": [{"source": "MED", "id": "123\nINJECTED_BAD", "type": "Preprint of"}]
        },
    )
    web([ppr])
    code, out_json, err = _run(capsys, root, "--offline", "--include-preprints", "--json")
    assert code == 0
    assert "INJECTED_BAD" not in out_json and "INJECTED_BAD" not in err
    data = json.loads(out_json)
    assert data["published_preprints_skipped"] == 1
    assert data["published_preprints"][0]["published_id"] == "published"


def test_deduplication_against_local_papers_root_and_upstream_github(web, root, capsys):
    # Local entries: by PPR paper_id, by DOI, and by preprint_of on a published paper.
    for folder, body in {
        "PPR0000/PPR0000001": 'paper_id: "PPR0000001"\npmcid: null\ndoi: null\n',
        "DOI_10_/DOI_10_1101_2026_01_01_000002": 'paper_id: "DOI_10_1101_2026_01_01_000002"\ndoi: "10.1101/2026.01.01.000002"\n',
        "PMC0000/PMC0000099": 'paper_id: "PMC0000099"\npmcid: "PMC0000099"\npreprint_of: "10.1101/2026.01.01.000003"\n',
    }.items():
        (root / folder).mkdir(parents=True)
        (root / folder / "paper.yaml").write_text(body)

    stale = (FIXED_NOW - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    fresh = (FIXED_NOW - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    site = web(
        [_ppr_record(n) for n in range(1, 8)],
        pulls=[
            _pull(branch="PPR0000005", draft=False),
            _pull(title="PPR0000006: active draft preprint", draft=True, updated_at=fresh),
            _pull(branch="PPR0000007", draft=True, updated_at=stale),
        ],
        tree={"PPR0000": ["PPR0000004"]},
    )

    code, out_json, err = _run(capsys, root, "--include-preprints", "--json")
    assert code == 0
    data = json.loads(out_json)
    assert [(p["paper_id"], p["status"]) for p in data["papers"]] == [
        ("PPR0000007", "open"),
        ("PPR0000001", "entered"),
        ("PPR0000002", "entered"),
        ("PPR0000003", "entered"),
        ("PPR0000004", "entered"),
        ("PPR0000005", "claimed"),
        ("PPR0000006", "claimed"),
    ]
    assert (data["shown"], data["entered"], data["claimed"]) == (1, 4, 2)
    assert data["upstream"]["entered"] == 1
    assert data["upstream"]["claimed"] == 2
    assert data["upstream"]["expired_drafts"] == 1
    assert f"{REPO}/git/trees/main:papers/PPR0000" in site.github_paths
    assert "1 expired draft pull request" in err


@pytest.mark.parametrize(
    "bad_over",
    [
        {"id": None},
        {"id": "PMC0000001"},
        {"id": "PPR0000001\nbad"},
        {"license": "cc by-nc"},
        {"bookOrReportDetails": "bad"},
        {"bookOrReportDetails": {"publisher": 42}},
        {"commentCorrectionList": "bad"},
        {"commentCorrectionList": {"commentCorrection": "bad"}},
        {"commentCorrectionList": {"commentCorrection": ["bad"]}},
        {"versionList": "bad"},
        {"versionList": {"version": "bad"}},
        {"versionList": {"version": ["bad"]}},
        {"pmcid": "NOT_A_PMC"},
    ],
)
def test_malformed_preprint_records_fail_loudly(web, root, capsys, bad_over):
    web([_ppr_record(1, **bad_over)])
    code, out, err = _run(capsys, root, "--offline", "--include-preprints")
    assert code == 2 and out == "" and "unexpected response" in err


def test_cli_help_and_join_md_document_include_preprints(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["find-papers", "--help"])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    assert "--include-preprints" in help_text

    join_md = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert "--include-preprints" in join_md
    assert "SRC:PPR" in join_md
