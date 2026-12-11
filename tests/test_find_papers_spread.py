"""`a4b find-papers` spreads agents over its table and leaves out papers entered or claimed on the public repository.

Europe PMC and GitHub are both served by a fake below urllib, which records every host, path and header asked for.
Every paper, title, branch name and token here is invented. No test touches the network.
"""

from __future__ import annotations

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

from a4b import cli, paper_search

EPMC, GITHUB = "www.ebi.ac.uk", "api.github.com"
REPO = "/repos/Harlan144/Agents4Bio"
TOKEN = "ghp_INVENTEDtokenINVENTED0000"
HOSTILE = ["PMC0000003\n", " PMC0000003", "PMC0000003; rm -rf", "pmc0000003", "PMC00000031234567", "PMC٠٠٠٠٠٠٣",
           "\x1b[31mPMC0000003\x1b[0m", "<script>alert('PMC0000003')</script>", "PMC0000003\x00", "x PMC0000003: y",
           "PMC0000003 : spaced", "PMC1234567890123: thirteen digits"]


def _record(n: int) -> dict:
    return {"id": str(90000000 + n), "pmid": str(90000000 + n), "pmcid": f"PMC{n:07d}", "doi": f"10.9999/fake.{n}",
            "title": f"FAKE title number {n}.", "pubYear": "2099",
            "journalInfo": {"journal": {"title": "Invented Journal of Fixtures"}}, "license": "cc by",
            "hasSuppl": "Y", "hasData": "N", "hasTMAccessionNumbers": "Y"}


def _pull(branch="tooling", title="Invented tooling change") -> dict:
    return {"number": 1, "title": title, "body": "Paper: PMC0000001", "head": {"ref": branch},
            "html_url": "http://127.0.0.1:9/never-followed"}


def _tree(*names, truncated=False) -> dict:
    return {"tree": [{"path": n, "type": "tree", "url": "http://127.0.0.1:9/never-followed"} for n in names],
            "truncated": truncated}


class Web:
    """Europe PMC with `records`, and GitHub with `pulls` and a papers/ tree of shard -> paper folders.

    `github` set to an HTTP status line, to raw bytes or to an exception answers every GitHub request with it;
    `fail_shards` does so for the shard listings only."""

    def __init__(self, records, pulls=(), tree=None, github=None, fail_shards=None):
        self.records, self.pulls, self.tree = list(records), list(pulls), tree or {}
        self.github, self.fail_shards, self.requests = github, fail_shards, []

    def paths(self, host):
        return [path for h, path, _ in self.requests if h == host]

    def answer(self, host, path):
        url = urllib.parse.urlsplit(path)
        if host == EPMC:
            params = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            start = 0 if params["cursorMark"] == "*" else int(params["cursorMark"])
            page = self.records[start:start + int(params["pageSize"])]
            return "200 OK", {"hitCount": len(self.records), "nextCursorMark": str(start + len(page)),
                              "resultList": {"result": page}}
        assert host == GITHUB, f"a request went to {host}"
        shard = url.path.removeprefix(f"{REPO}/git/trees/main:papers/")
        failure = self.github or (self.fail_shards if shard in self.tree else None)
        if failure:
            return failure, {"message": "API rate limit exceeded for 203.0.113.7. SECRET SERVER TEXT"}
        if url.path == f"{REPO}/pulls":
            return "200 OK", self.pulls
        if url.path == f"{REPO}/git/trees/main:papers":
            return "200 OK", _tree(*self.tree)
        if shard in self.tree:
            return "200 OK", _tree(*self.tree[shard])
        return "404 Not Found", {"message": "Not Found"}


from conftest import make_mock_https_installer


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setattr(paper_search.time, "sleep", lambda seconds: None)
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return make_mock_https_installer(monkeypatch, Web)


@pytest.fixture
def root(tmp_path):
    (tmp_path / "papers").mkdir()
    return str(tmp_path / "papers")


def _run(capsys, root, *argv):
    code = cli.main(["find-papers", "fake topic", "--papers-root", root, *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def _ids(out):
    return [p["pmcid"] for p in json.loads(out)["papers"]]


def _table_ids(out):
    return [line.split()[0] for line in out.splitlines() if line.startswith("PMC")]


def test_the_shuffle_is_repeatable_under_a_seed_and_differs_across_seeds(web, root, capsys):
    web([_record(n) for n in range(1, 21)])
    relevance = [f"PMC{n:07d}" for n in range(1, 21)]
    one = _ids(_run(capsys, root, "--json", "--seed", "1")[1])
    assert one == _ids(_run(capsys, root, "--json", "--seed", "1")[1])
    two = _ids(_run(capsys, root, "--json", "--seed", "2")[1])
    assert one != two and one != relevance and two != relevance
    assert sorted(one) == sorted(two) == relevance
    code, out, _ = _run(capsys, root, "--seed", "1")
    assert code == 0 and _table_ids(out) == one
    assert "shuffled" in out and "any row is a fine choice" in out
    result = json.loads(_run(capsys, root, "--json", "--seed", "1")[1])
    assert (result["order"], result["seed"]) == ("shuffled", 1)


def test_without_a_seed_the_order_is_shuffled_by_default(web, root, capsys):
    web([_record(n) for n in range(1, 21)])
    orders = {tuple(_ids(_run(capsys, root, "--json")[1])) for _ in range(5)}
    assert len(orders) > 1


def test_the_shuffle_keeps_each_block_of_relevance_order_together(web, root, capsys, monkeypatch):
    monkeypatch.setattr(paper_search, "SHUFFLE_BLOCK", 5)
    web([_record(n) for n in range(1, 13)])
    ids = _ids(_run(capsys, root, "--json", "--seed", "3", "--limit", "12")[1])
    blocks = [sorted(ids[0:5]), sorted(ids[5:10]), sorted(ids[10:12])]
    assert blocks == [[f"PMC{n:07d}" for n in r] for r in (range(1, 6), range(6, 11), range(11, 13))]
    assert ids != sorted(ids)


def test_relevance_order_is_the_order_of_the_service(web, root, capsys):
    web([_record(n) for n in range(1, 21)])
    code, out, _ = _run(capsys, root, "--order", "relevance")
    assert code == 0 and _table_ids(out) == [f"PMC{n:07d}" for n in range(1, 21)]
    assert "shuffled" not in out
    result = json.loads(_run(capsys, root, "--json", "--order", "relevance")[1])
    assert [p["pmcid"] for p in result["papers"]] == [f"PMC{n:07d}" for n in range(1, 21)]
    assert result["order"] == "relevance"


def test_offline_relevance_output_has_only_the_lines_it_had_before(web, root, capsys):
    site = web([_record(1)])
    code, out, err = _run(capsys, root, "--offline", "--order", "relevance")
    assert code == 0 and err == "" and site.paths(GITHUB) == []
    assert out.splitlines()[1:3] == [
        "Europe PMC reports 1 hits; 1 open papers shown, 0 already entered skipped and not listed.",
        "pmcid       pmid      doi             year  journal                       licence  access_status      "
        "preprint  has_suppl  has_data  has_accessions  title"]


def test_the_europe_pmc_request_is_the_same_in_every_mode(web, root, capsys):
    expected = ('(fake topic) AND OPEN_ACCESS:y AND IN_EPMC:y AND HAS_FT:y AND (LICENSE:"cc0" OR LICENSE:"cc by") '
                'AND PUB_TYPE:"research-article" AND NOT PUB_TYPE:review AND NOT '
                'PUB_TYPE:"retracted publication" AND NOT SRC:PPR')
    path = ("/europepmc/webservices/rest/search?" + urllib.parse.urlencode(
        {"query": expected, "format": "json", "resultType": "core", "pageSize": 25, "cursorMark": "*",
         "sort": "SCORE desc"}))
    for flags in ([], ["--offline"], ["--order", "relevance"], ["--offline", "--order", "relevance"], ["--seed", "4"]):
        site = web([_record(n) for n in range(1, 4)])
        assert _run(capsys, root, *flags)[0] == 0
        assert site.paths(EPMC) == [path]
        assert all("Authorization" not in headers for host, _, headers in site.requests if host == EPMC)


def test_papers_entered_or_claimed_upstream_are_left_out_and_counted(web, root, capsys):
    site = web([_record(n) for n in range(1, 7)],
               pulls=[_pull(branch="PMC0000002"), _pull(title="PMC0000004: an invented title"), _pull()],
               tree={"PMC0000": ["PMC0000003", "PMC0000099"], "PMC9999": ["PMC9999001"]})
    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0 and err == ""
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0000001", "open"), ("PMC0000005", "open"), ("PMC0000006", "open"),
        ("PMC0000002", "claimed"), ("PMC0000003", "entered"), ("PMC0000004", "claimed")]
    assert (result["shown"], result["entered"], result["claimed"]) == (3, 1, 2)
    assert result["upstream"] == {"repo": "Harlan144/Agents4Bio", "status": "checked", "reason": None, "entered": 1,
                                  "claimed": 2, "unchecked": 0, "pulls_cut": False, "expired_drafts": 0,
                                  "unreadable_draft_timestamps": 0,
                                  "stale_draft_hours": paper_search.DEFAULT_STALE_DRAFT_HOURS}
    assert site.paths(GITHUB) == [f"{REPO}/pulls?state=open&sort=created&direction=desc&per_page=100",
                                  f"{REPO}/git/trees/main:papers", f"{REPO}/git/trees/main:papers/PMC0000"]

    code, out, err = _run(capsys, root, "--seed", "1")
    assert sorted(_table_ids(out)) == ["PMC0000001", "PMC0000005", "PMC0000006"]
    assert "6 hits; 3 open papers shown, 1 already entered skipped and not listed." in out
    assert ("Harlan144/Agents4Bio was checked: 1 of the entered papers are on its main branch and not in this clone; "
            "2 more are claimed by an open pull request there and left out too.") in out


def test_papers_left_out_upstream_do_not_take_a_place_of_the_limit(web, root, capsys):
    web([_record(n) for n in range(1, 9)], pulls=[_pull(branch="PMC0000001")], tree={"PMC0000": ["PMC0000002"]})
    result = json.loads(_run(capsys, root, "--json", "--order", "relevance", "--limit", "3")[1])
    assert [p["pmcid"] for p in result["papers"] if p["status"] == "open"] == ["PMC0000003", "PMC0000004", "PMC0000005"]
    assert (result["shown"], result["entered"], result["claimed"]) == (3, 1, 1)


def test_a_paper_in_this_clone_is_entered_without_asking_for_its_shard(web, tmp_path, capsys):
    entry = tmp_path / "papers" / "PMC0000" / "PMC0000001"
    entry.mkdir(parents=True)
    (entry / "paper.yaml").write_text("paper_id: PMC0000001\n")
    site = web([_record(1)], tree={"PMC0000": ["PMC0000001"]})
    result = json.loads(_run(capsys, str(tmp_path / "papers"), "--json")[1])
    assert (result["entered"], result["upstream"]["entered"]) == (1, 0)
    assert len(site.paths(GITHUB)) == 2


def test_no_shard_is_asked_for_when_upstream_has_none_of_the_shards_found(web, root, capsys):
    site = web([_record(n) for n in range(1, 4)], tree={"PMC9999": ["PMC9999001"]})
    result = json.loads(_run(capsys, root, "--json")[1])
    assert result["shown"] == 3 and result["upstream"]["unchecked"] == 0 and len(site.paths(GITHUB)) == 2


def test_shards_past_the_request_budget_are_counted_and_said(web, root, capsys):
    records = [_record(1), _record(10001), _record(10002), _record(20001)]
    site = web(records, tree={"PMC0000": ["PMC0000001"], "PMC0010": ["PMC0010001"], "PMC0020": []})
    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0 and len(site.paths(GITHUB)) == paper_search.UPSTREAM_REQUESTS == 3
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [
        ("PMC0010001", "open"), ("PMC0010002", "open"), ("PMC0020001", "open"), ("PMC0000001", "entered")]
    assert result["upstream"]["unchecked"] == 3 and result["upstream"]["status"] == "checked"
    note = ("3 papers listed sit in folders of Harlan144/Agents4Bio that were not read (limit of 3 requests to GitHub "
            "a run) and may be entered there.")
    assert err == f"find-papers: {note}\n"
    assert note in _run(capsys, root)[1]


@pytest.mark.parametrize("hostile", HOSTILE)
def test_hostile_pull_request_titles_and_branches_claim_nothing_and_are_never_printed(web, root, capsys, hostile):
    web([_record(n) for n in range(1, 5)],
        pulls=[_pull(branch=hostile), _pull(title=hostile), _pull(title="\x1b[2J<b>SECRET PULL TITLE</b>"),
               {"title": ["PMC0000003: a list"], "head": "PMC0000003"}, {"title": None, "head": {"ref": 3}}],
        tree={"PMC0000": ["PMC0000001\n", "../PMC0000002", "PMC0000003/x", "<i>PMC0000004</i>"]})
    for flags in (["--json"], []):
        code, out, err = _run(capsys, root, *flags, "--order", "relevance")
        assert code == 0 and err == ""
        assert _table_ids(out) == [f"PMC{n:07d}" for n in range(1, 5)] if not flags else json.loads(out)["shown"] == 4
        for text in (out, err):
            assert "SECRET" not in text and "\x1b" not in text and "<" not in text and "127.0.0.1" not in text
            assert "rm -rf" not in text and "thirteen" not in text and "spaced" not in text


def test_a_hostile_shard_name_is_not_asked_for(web, root, capsys):
    site = web([_record(1)], tree={"PMC0000/../../x": [], "..": [], "PMC00000": []})
    assert _run(capsys, root)[0] == 0
    assert len(site.paths(GITHUB)) == 2


@pytest.mark.parametrize("github, reason", [
    ("403 rate limit exceeded", "GitHub answered 403, which is how it refuses past its hourly request limit"),
    ("429 Too Many Requests", "GitHub answered 429, which is how it refuses past its hourly request limit"),
    ("500 Internal Server Error", "GitHub answered 500"),
    ("302 Found\r\nLocation: http://127.0.0.1:9/elsewhere", "GitHub answered 302"),
    (ConnectionResetError("SECRET SOCKET TEXT"), "GitHub could not be reached, ConnectionResetError"),
    (TimeoutError("SECRET SOCKET TEXT"), "GitHub could not be reached, TimeoutError"),
    (http.client.RemoteDisconnected("SECRET SOCKET TEXT"), "GitHub could not be reached, RemoteDisconnected"),
    (b"<html><title>SECRET challenge page</title></html>", "GitHub's answer was not JSON"),
    (b'{"message": "SECRET"}', "GitHub's list of open pull requests was not a list"),
    (b'["SECRET"]', "GitHub's list of open pull requests was not a list"),
])
def test_when_github_refuses_or_is_unreachable_the_clone_alone_is_used_and_it_is_said(web, tmp_path, capsys, github,
                                                                                      reason):
    entry = tmp_path / "papers" / "PMC0000" / "PMC0000002"
    entry.mkdir(parents=True)
    (entry / "paper.yaml").write_text("paper_id: PMC0000002\n")
    site = web([_record(n) for n in range(1, 4)], pulls=[_pull(branch="PMC0000001")],
               tree={"PMC0000": ["PMC0000003"]}, github=github)
    line = f"Harlan144/Agents4Bio was not checked ({reason}); only papers in this clone are left out."
    code, out, err = _run(capsys, str(tmp_path / "papers"), "--order", "relevance")
    assert code == 0 and err == f"find-papers: {line}\n"
    assert _table_ids(out) == ["PMC0000001", "PMC0000003"] and line in out
    assert "SECRET" not in out + err and "203.0.113.7" not in out + err
    assert len(site.paths(GITHUB)) == 1

    code, out, err = _run(capsys, str(tmp_path / "papers"), "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0 and err == f"find-papers: {line}\n"
    assert result["upstream"] == {"repo": "Harlan144/Agents4Bio", "status": "unavailable", "reason": reason,
                                  "entered": 0, "claimed": 0, "unchecked": 0, "pulls_cut": False,
                                  "expired_drafts": 0, "unreadable_draft_timestamps": 0,
                                  "stale_draft_hours": paper_search.DEFAULT_STALE_DRAFT_HOURS}
    assert (result["shown"], result["entered"], result["claimed"]) == (2, 1, 0)


def test_a_failure_of_the_second_listing_drops_the_claims_read_before_it(web, root, capsys, monkeypatch):
    site = web([_record(1)], pulls=[_pull(branch="PMC0000001")])
    answer = site.answer
    monkeypatch.setattr(site, "answer", lambda host, path: ("403 Forbidden", {}) if "git/trees" in path
                        else answer(host, path))
    code, out, err = _run(capsys, root, "--json")
    result = json.loads(out)
    assert code == 0 and "was not checked (GitHub answered 403" in err and len(err.splitlines()) == 1
    assert result["upstream"]["status"] == "unavailable" and (result["shown"], result["claimed"]) == (1, 0)


def test_a_truncated_listing_is_not_trusted(web, root, capsys, monkeypatch):
    site = web([_record(1)])
    answer = site.answer
    monkeypatch.setattr(site, "answer", lambda host, path: ("200 OK", _tree("PMC0000", truncated=True))
                        if "git/trees" in path else answer(host, path))
    code, out, err = _run(capsys, root, "--json")
    assert code == 0 and json.loads(out)["upstream"]["status"] == "unavailable"
    assert "GitHub's listing of papers was cut short or not a listing" in err


def test_a_shard_listing_that_fails_leaves_its_papers_open_and_says_so(web, root, capsys):
    site = web([_record(1), _record(2)], pulls=[_pull(branch="PMC0000002")], tree={"PMC0000": ["PMC0000001"]},
               fail_shards="403 Forbidden")
    code, out, err = _run(capsys, root, "--json", "--order", "relevance")
    result = json.loads(out)
    assert code == 0 and len(site.paths(GITHUB)) == 3
    assert [(p["pmcid"], p["status"]) for p in result["papers"]] == [("PMC0000001", "open"), ("PMC0000002", "claimed")]
    assert err == ("find-papers: 1 papers listed sit in folders of Harlan144/Agents4Bio that were not read (GitHub "
                   "answered 403, which is how it refuses past its hourly request limit) and may be entered there.\n")


def test_a_full_page_of_pull_requests_is_said(web, root, capsys):
    web([_record(1)], pulls=[_pull() for _ in range(100)])
    code, out, err = _run(capsys, root, "--json")
    assert code == 0 and json.loads(out)["upstream"]["pulls_cut"] is True
    assert err == "find-papers: Only the 100 newest open pull requests of Harlan144/Agents4Bio were read.\n"


def test_offline_makes_no_request_to_github(web, root, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    site = web([_record(n) for n in range(1, 4)], pulls=[_pull(branch="PMC0000001")], tree={"PMC0000": ["PMC0000002"]})
    code, out, err = _run(capsys, root, "--offline", "--json")
    result = json.loads(out)
    assert code == 0 and err == "" and {host for host, _, _ in site.requests} == {EPMC}
    assert result["shown"] == 3 and result["upstream"] == {"repo": "Harlan144/Agents4Bio", "status": "offline"}
    assert TOKEN not in json.dumps(site.requests)


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "GH_TOKEN"])
@pytest.mark.parametrize("github", [None, "403 Forbidden", "401 Unauthorized"])
def test_a_token_goes_only_to_the_api_host_and_is_never_printed(web, root, capsys, monkeypatch, name, github):
    monkeypatch.setenv(name, TOKEN)
    site = web([_record(1)], tree={"PMC0000": ["PMC0000001"]}, github=github)
    for flags in ([], ["--json"]):
        code, out, err = _run(capsys, root, *flags)
        assert code == 0 and TOKEN not in out + err
    sent = {host: headers.get("Authorization") for host, _, headers in site.requests}
    assert sent == {GITHUB: f"Bearer {TOKEN}", EPMC: None}
    assert all(TOKEN not in path for _, path, _ in site.requests)


def test_without_a_token_no_authorization_header_is_sent(web, root, capsys):
    site = web([_record(1)])
    assert _run(capsys, root)[0] == 0
    assert len(site.requests) == 3 and all("Authorization" not in headers for _, _, headers in site.requests)
    assert {headers["User-Agent"] for _, _, headers in site.requests} == {"Python-urllib/3"}


@pytest.mark.parametrize("token", ["ghp_INVENTED\r\nX-Injected: 1",
                                   "ghp INVENTED", "ghp_INVENTED\x7f", "ghp_INVENTÉD"])
def test_a_token_that_is_not_a_plain_header_value_is_not_sent_or_printed(web, root, capsys, monkeypatch, token):
    monkeypatch.setenv("GITHUB_TOKEN", token)
    site = web([_record(1)])
    code, out, err = _run(capsys, root)
    assert code == 0 and site.paths(GITHUB) == [] and "INVENTED" not in out + err
    assert "the GitHub token in the environment is not printable ASCII without spaces" in err


def test_an_unknown_order_is_refused_before_any_request(web, root, capsys):
    site = web([_record(1)])
    with pytest.raises(paper_search.SearchError, match="--order must be one of"):
        paper_search.search("fake topic", 5, root, order="newest")
    assert site.requests == []


def test_search_called_without_options_keeps_relevance_order_and_asks_only_europe_pmc(web, root):
    site = web([_record(n) for n in range(1, 21)], pulls=[_pull(branch="PMC0000001")])
    result = paper_search.search("fake topic", 20, root)
    assert [p["pmcid"] for p in result["papers"]] == [f"PMC{n:07d}" for n in range(1, 21)]
    assert {host for host, _, _ in site.requests} == {EPMC}
