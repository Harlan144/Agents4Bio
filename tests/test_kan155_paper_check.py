"""KAN-155: the paper text at check time and the one command that checks an entry (format, quotes, marks)."""

from __future__ import annotations

import builtins
import http.client
import http.server
import threading
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from typing import Any, Callable

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import paper_check_v02, paper_text, schema_v02
from a4b.grounding import check_closed_access_grounding, sentence_sha256
from a4b.paper_check_v02 import check_entry, main
from a4b.paper_text import NoFullText, PaperTextError, fetch_open_access_text, jats_to_text

REAL_HTTP_GET = paper_text._http_get
REAL_SOCKET_CONNECT = socket.socket.connect
REAL_CREATE_CONNECTION = socket.create_connection
FIX = REPO_ROOT / "tests" / "fixtures" / "kan155"
VALID = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PAPER_TEXT = (FIX / "paper.txt").read_text(encoding="utf-8")
PMCID = "PMC0000001"
QUOTES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}
DISEASE_QUOTE = "Fixture cells serve as a model of fixture disease A."


def _claim(docs: dict[str, Any], cid: str) -> dict[str, Any]:
    return next(c for c in docs["claims"]["claims"] if c["claim_id"] == cid)


def make_entry(tmp_path: Path, edit: Callable[[dict[str, Any]], None] | None = None) -> Path:
    folder = tmp_path / "entry"
    shutil.copytree(VALID, folder)
    docs = {n: yaml.safe_load((folder / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"].update(access_status="open_access_reuse", license="CC-BY-4.0", pmcid=PMCID)
    for cid, quote in QUOTES.items():
        _claim(docs, cid)["locator"]["quote"] = quote
    docs["experiments"]["models"] = [{
        "model_id": "m_fixture", "taxon": "NCBITaxon:9606", "perturbations": [], "delivery": {"mode": "in_culture"},
        "models_disease": [{"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": DISEASE_QUOTE}],
    }]
    if edit:
        edit(docs)
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def make_no_reuse(docs: dict[str, Any], status: str = "closed_access") -> None:
    docs["paper"]["access_status"] = status
    for model in docs["experiments"]["models"]:
        model["models_disease"] = []
    for claim in docs["claims"]["claims"]:
        quote = claim["locator"].pop("quote", None)
        if quote:
            claim["locator"].update(sentence_sha256=sentence_sha256(quote), short_anchor=quote.split()[0])


@pytest.fixture
def text_file(tmp_path: Path) -> Path:
    path = tmp_path / "paper.txt"
    path.write_text(PAPER_TEXT, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> Any:
    calls: list[str] = []

    def refuse(url: str) -> bytes:
        calls.append(url)
        raise AssertionError(f"a test made a network request: {url}")

    def refuse_socket(*args: object, **kwargs: object) -> None:
        calls.append("socket")
        raise AssertionError("a test opened a network connection")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse_socket)
    monkeypatch.setattr(socket, "create_connection", refuse_socket)
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)
    yield calls
    assert calls == [], "a test reached for the network without stubbing it"


def _lines(capsys: pytest.CaptureFixture[str]) -> list[str]:
    return capsys.readouterr().out.splitlines()


# jats_to_text

def test_jats_to_text() -> None:
    text = jats_to_text((FIX / "article.xml").read_bytes())
    lines = text.splitlines()
    assert "# Fixture article about FAKE_GENE_1 in fixture disease A" in lines
    assert "## Results" in lines
    assert "[Figure 1]" in lines and "[Table 1]" in lines
    assert "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors (Figure 1)." in lines
    assert "Fixture legend text with italic words." in lines
    assert "Gene\tFold change" in lines and "FAKE_GENE_1\t2.0" in lines
    assert "Fixture Author" not in text and "References" not in text


# fetch_open_access_text

def test_fetch_three_failures_then_an_error_naming_the_pmcid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def fail(url: str) -> bytes:
        calls.append(url)
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(paper_text, "_http_get", fail)
    with pytest.raises(PaperTextError) as err:
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert len(calls) == 3
    assert PMCID in str(err.value) and "connection reset" in str(err.value)
    assert not isinstance(err.value, NoFullText)


def test_fetch_succeeds_after_a_failure_and_pauses_between_tries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls, sleeps = [], []

    def flaky(url: str) -> bytes:
        calls.append(url)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return (FIX / "article.xml").read_bytes()

    monkeypatch.setattr(paper_text, "_http_get", flaky)
    monkeypatch.setattr(paper_text.time, "sleep", sleeps.append)
    assert "## Results" in fetch_open_access_text(PMCID, tmp_path / "cache")[0]
    assert len(calls) == 2 and len(sleeps) == 1


def test_fetch_is_cached_and_the_second_call_makes_no_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def ok(url: str) -> bytes:
        calls.append(url)
        return (FIX / "article.xml").read_bytes()

    monkeypatch.setattr(paper_text, "_http_get", ok)
    cache = tmp_path / "cache"
    first, first_source = fetch_open_access_text(PMCID, cache)
    second, second_source = fetch_open_access_text(PMCID, cache)
    assert first == second and "FAKE_GENE_1 RNA was higher" in first
    assert (first_source, second_source) == ("fetched", "cache")
    assert calls == [f"https://www.ebi.ac.uk/europepmc/webservices/rest/{PMCID}/fullTextXML"]
    assert paper_text.cache_path(PMCID, cache).read_text(encoding="utf-8") == first
    assert sorted(p.name for p in cache.iterdir()) == [
        f"{PMCID}.ids.json", f"{PMCID}.sentences.tsv", f"{PMCID}.source", f"{PMCID}.txt",
    ]


class _Resp:
    def __init__(self, body: bytes = b"x") -> None:
        self.body = body
        self.asked: list[int] = []

    def __enter__(self) -> "_Resp":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self, n: int = -1) -> bytes:
        self.asked.append(n)
        return self.body if n < 0 else self.body[:n]


class _FakeOpener:
    def __init__(self, resp: _Resp) -> None:
        self.resp, self.requests = resp, []

    def open(self, req: urllib.request.Request, timeout: float) -> _Resp:
        self.requests.append((req, timeout))
        return self.resp


def test_the_request_carries_only_the_plain_user_agent_and_goes_to_https(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = _FakeOpener(_Resp())
    monkeypatch.setattr(paper_text, "_OPENER", opener)
    assert REAL_HTTP_GET("https://www.ebi.ac.uk/x") == b"x"
    (req, timeout), = opener.requests
    assert req.headers == {"User-agent": "python-urllib"}
    assert req.unredirected_hdrs == {} and req.data is None and req.get_method() == "GET"
    assert timeout == 60


def test_fetch_asks_for_the_https_address_of_the_one_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opener = _FakeOpener(_Resp((FIX / "article.xml").read_bytes()))
    monkeypatch.setattr(paper_text, "_OPENER", opener)
    monkeypatch.setattr(paper_text, "_http_get", REAL_HTTP_GET)
    fetch_open_access_text(PMCID, tmp_path / "cache")
    assert [r.full_url for r, _ in opener.requests] == [
        "https://www.ebi.ac.uk/europepmc/webservices/rest/PMC0000001/fullTextXML"
    ]


def test_a_redirect_is_a_failed_try_and_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    class Fake(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> urllib.response.addinfourl:
            asked.append(req.full_url)
            headers = Message()
            headers["Location"] = "https://other.invalid/elsewhere"
            resp = urllib.response.addinfourl(io.BytesIO(b""), headers, req.full_url, 302)
            resp.msg = "Found"
            return resp

    monkeypatch.setattr(paper_text, "_OPENER", paper_text._make_opener(Fake()))
    with pytest.raises(urllib.error.HTTPError) as err:
        REAL_HTTP_GET("https://www.ebi.ac.uk/x")
    assert err.value.code == 302
    assert asked == ["https://www.ebi.ac.uk/x"]


def test_a_redirect_is_retried_then_reported_as_a_failed_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def redirected(url: str) -> bytes:
        calls.append(url)
        raise urllib.error.HTTPError(url, 302, "Found", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(paper_text, "_http_get", redirected)
    with pytest.raises(PaperTextError) as err:
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert len(calls) == 3 and not isinstance(err.value, NoFullText)


def test_a_reply_is_read_up_to_the_limit_and_no_further(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_text, "MAX_REPLY_BYTES", 10)
    resp = _Resp(b"0123456789")
    monkeypatch.setattr(paper_text, "_OPENER", _FakeOpener(resp))
    assert REAL_HTTP_GET("https://www.ebi.ac.uk/x") == b"0123456789"
    assert resp.asked == [11]
    monkeypatch.setattr(paper_text, "_OPENER", _FakeOpener(_Resp(b"01234567890")))
    with pytest.raises(OSError, match="larger than 10 bytes"):
        REAL_HTTP_GET("https://www.ebi.ac.uk/x")


def test_a_reply_over_the_limit_is_a_failure_that_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(paper_text, "MAX_REPLY_BYTES", 10)
    monkeypatch.setattr(paper_text, "_OPENER", _FakeOpener(_Resp(b"x" * 11)))
    monkeypatch.setattr(paper_text, "_http_get", REAL_HTTP_GET)
    with pytest.raises(PaperTextError, match="larger than 10 bytes"):
        fetch_open_access_text(PMCID, tmp_path / "cache")


@pytest.mark.parametrize("failure", [
    http.client.IncompleteRead(b"abc"), http.client.BadStatusLine("junk"), http.client.RemoteDisconnected("closed"),
])
def test_a_connection_that_breaks_mid_reply_is_retried_then_a_failed_fetch(failure: Exception, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def broken(url: str) -> bytes:
        calls.append(url)
        raise failure

    monkeypatch.setattr(paper_text, "_http_get", broken)
    with pytest.raises(PaperTextError, match=type(failure).__name__):
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert len(calls) == 3


def test_a_reply_that_is_not_xml_is_retried_then_a_failed_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def html(url: str) -> bytes:
        calls.append(url)
        return b"<html><body>Service unavailable"

    monkeypatch.setattr(paper_text, "_http_get", html)
    with pytest.raises(PaperTextError, match="ParseError") as err:
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert len(calls) == 3 and not isinstance(err.value, NoFullText)


@pytest.mark.parametrize("code", [403, 429, 500, 503])
def test_an_http_error_other_than_404_is_not_taken_for_no_full_text(code: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def failing(url: str) -> bytes:
        calls.append(url)
        raise urllib.error.HTTPError(url, code, "Error", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(paper_text, "_http_get", failing)
    with pytest.raises(PaperTextError) as err:
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert not isinstance(err.value, NoFullText) and str(code) in str(err.value)
    assert len(calls) == 3


def test_an_article_with_no_text_is_no_full_text_and_is_not_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def empty(url: str) -> bytes:
        calls.append(url)
        return b"<article><body><sec/></body></article>"

    monkeypatch.setattr(paper_text, "_http_get", empty)
    cache = tmp_path / "cache"
    with pytest.raises(NoFullText, match="no text"):
        fetch_open_access_text(PMCID, cache)
    assert len(calls) == 1 and list(cache.iterdir()) == []


def test_fetch_no_full_text_is_a_specific_error_with_one_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def missing(url: str) -> bytes:
        calls.append(url)
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(paper_text, "_http_get", missing)
    with pytest.raises(NoFullText, match=PMCID):
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert len(calls) == 1


@pytest.mark.parametrize("bad", ["PMC", "pmc123", "PMC12x", "PMC_FIXTURE", "123", "", "PMC1 2"])
def test_fetch_refuses_a_malformed_pmcid_before_any_request(bad: str, tmp_path: Path, no_network: list[str]) -> None:
    with pytest.raises(PaperTextError, match="not a PMCID"):
        fetch_open_access_text(bad, tmp_path / "cache")
    assert no_network == []


def test_fetch_refuses_a_cache_inside_a_git_working_tree(tmp_path: Path, no_network: list[str]) -> None:
    inside_repo = REPO_ROOT / "tests" / "kan155_cache_never_created"
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        fetch_open_access_text(PMCID, inside_repo)
    assert not inside_repo.exists()
    other = tmp_path / "clone"
    (other / ".git").mkdir(parents=True)
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        fetch_open_access_text(PMCID, other / "sub" / "cache")
    assert no_network == []


def test_default_cache_dir_reads_the_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    assert paper_text.default_cache_dir() is None
    monkeypatch.setenv(paper_text.CACHE_ENV, str(tmp_path))
    assert paper_text.default_cache_dir() == tmp_path


# the command

def test_passed(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path)
    assert main([str(entry), "--text", str(text_file)]) == 0
    lines = _lines(capsys)
    assert lines == ["RESULT: passed (text from file; paper identity not checked: a --text file states no identifiers to compare)"]


def test_refused_for_a_format_reason_and_quotes_are_not_run(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c03")["predicate"] = "not_a_predicate"
        _claim(docs, "K152.c01")["locator"]["quote"] = "A sentence that is not in the paper at all."

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines[0].startswith("FORMAT ")
    assert not any(line.startswith("QUOTE") for line in lines)
    assert lines[-1].startswith("RESULT: refused")


def test_an_identifier_the_registry_does_not_hold_is_a_format_refusal(tmp_path: Path, text_file: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["experiments"]["experiments"][0]["assay"] = "OBI:9999999"

    entry = make_entry(tmp_path, edit)
    out = check_entry(entry, text_file)
    assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["FORMAT"]
    assert "is not an assay in the registry" in out["errors"][0]["message"]
    assert main([str(entry), "--text", str(text_file)]) == 1


def test_refused_for_a_quote_not_in_the_text(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c05")["locator"]["quote"] = "A sentence that is not in the paper at all."

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert len([line for line in lines if line.startswith("QUOTE")]) == 1
    assert "K152.c05" in lines[0] and lines[-1].startswith("RESULT: refused")


def test_refused_for_a_disease_model_quote_not_in_the_text(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["experiments"]["models"][0]["models_disease"][0]["quote"] = "A model sentence that is not in the paper."

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    assert "QUOTE   model m_fixture: models_disease quote not found" in _lines(capsys)[0]


def test_refused_for_text_with_no_quote(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c04")["locator"].pop("quote")

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    assert "K152.c04: rests_on is text but locator has neither quote nor sentence_sha256" in _lines(capsys)[0]


def test_refused_for_both_with_no_quote(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c01")["locator"].pop("quote")

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    assert "K152.c01: rests_on is both" in _lines(capsys)[0]


def test_refused_for_figure_with_no_figure(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c03")["locator"]["figure_or_table"] = None

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    assert "K152.c03: rests_on is figure but locator.figure_or_table is empty" in _lines(capsys)[0]


def test_a_missing_quote_refuses_even_when_no_text_could_be_had(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c04")["locator"].pop("quote")

    assert main([str(make_entry(tmp_path, edit)), "--no-fetch"]) == 1
    assert _lines(capsys)[-1].startswith("RESULT: refused")


@pytest.mark.parametrize("cid, rests_on, field, closed", [
    ("K152.c03", "figure", "figure_or_table", False), ("K152.c01", "both", "figure_or_table", False),
    ("K152.c04", "text", "quote", False), ("K152.c04", "text", "sentence_sha256", True),
])
def test_a_locator_field_of_only_spaces_is_empty(cid: str, rests_on: str, field: str, closed: bool, tmp_path: Path, text_file: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        if closed:
            make_no_reuse(docs)
        _claim(docs, cid)["locator"][field] = "  \n "

    entry = make_entry(tmp_path, edit)
    for text in (text_file, None):
        out = check_entry(entry, text, fetch=False)
        assert out["result"] == "refused"
        assert any(e["message"].startswith(f"{cid}: rests_on is {rests_on} but locator") for e in out["errors"]), out["errors"]
    assert main([str(entry), "--no-fetch"]) == 1


def test_marks_are_printed_and_the_entry_still_passes(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c02")["asserted_strength"] = "causal"

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 0
    lines = _lines(capsys)
    assert lines[0].startswith("MARK    K152.c02: wording_beyond_design: ")
    assert lines[-1].startswith("RESULT: passed")


def test_json_output(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c02")["asserted_strength"] = "causal"

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "passed" and out["errors"] == [] and out["text_source"] == "file"
    assert out["counts"] == {"text": 2, "figure": 1, "both": 2}
    assert [m["mark"] for m in out["marks"]] == ["wording_beyond_design"]


def test_json_output_of_a_refusal(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _claim(docs, "K152.c05")["locator"]["quote"] = "A sentence that is not in the paper at all."

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file), "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "refused" and out["errors"][0]["kind"] == "QUOTE"


# not checked

def _not_checked(entry: Path, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    assert main([str(entry), *args]) == 2
    out = capsys.readouterr().out
    assert "passed" not in out
    last = out.splitlines()[-1]
    assert last.startswith("RESULT: not checked: ")
    return last


def test_not_checked_when_the_paper_is_not_open_access(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert "closed_access" in _not_checked(make_entry(tmp_path, make_no_reuse), capsys)


def test_not_checked_when_there_is_no_pmcid(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paper_text.CACHE_ENV, str(tmp_path / "cache"))

    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["pmcid"] = None

    assert "no pmcid" in _not_checked(make_entry(tmp_path, edit), capsys)


def test_not_checked_with_no_fetch_and_no_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert "--no-fetch" in _not_checked(make_entry(tmp_path), capsys, "--no-fetch")


def test_with_no_cache_folder_the_text_is_fetched_into_memory_and_nothing_is_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def ok(url: str) -> bytes:
        calls.append(url)
        return _article()

    entry = make_entry(tmp_path, _set_paper_id(PMCID, PMCID))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr(paper_text, "_http_get", ok)
    out = check_entry(entry)
    assert (out["result"], out["text_source"]) == ("passed", "fetched")
    assert len(calls) == 1 and list(work.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["entry", "work"]


def test_no_fetch_makes_no_request_even_with_a_cache_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paper_text.CACHE_ENV, str(tmp_path / "cache"))
    assert "--no-fetch" in _not_checked(make_entry(tmp_path), capsys, "--no-fetch")
    assert not (tmp_path / "cache").exists()


def test_not_checked_when_the_cache_folder_is_in_a_repository(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(paper_text.CACHE_ENV, str(REPO_ROOT / "tests" / "kan155_cache_never_created"))
    assert "inside a git working tree" in _not_checked(make_entry(tmp_path), capsys)


def test_not_checked_when_the_fetch_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(url: str) -> bytes:
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(paper_text, "_http_get", fail)
    monkeypatch.setenv(paper_text.CACHE_ENV, str(tmp_path / "cache"))
    reason = _not_checked(make_entry(tmp_path), capsys)
    assert "could not be fetched" in reason and PMCID in reason


def test_not_checked_when_europe_pmc_has_no_full_text(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(url: str) -> bytes:
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(paper_text, "_http_get", missing)
    monkeypatch.setenv(paper_text.CACHE_ENV, str(tmp_path / "cache"))
    assert "no full text" in _not_checked(make_entry(tmp_path), capsys)


def test_not_checked_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(make_entry(tmp_path)), "--no-fetch", "--json"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["result"] == "not checked" and out["text_source"] == "none" and "--no-fetch" in out["reason"]


# text sources

def test_text_from_the_cache_and_from_a_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))
    entry = make_entry(tmp_path, _set_paper_id(PMCID, PMCID))
    monkeypatch.setattr(paper_check_v02, "fetch_open_access_record", lambda pmcid, cache_dir: paper_text.ArticleRecord(PAPER_TEXT, "fetched", {"pmcid": PMCID}, "europepmc", [], None))
    fetched = check_entry(entry)
    assert (fetched["result"], fetched["text_source"]) == ("passed", "fetched")
    monkeypatch.setattr(paper_check_v02, "fetch_open_access_record", lambda pmcid, cache_dir: paper_text.ArticleRecord(PAPER_TEXT, "cache", {"pmcid": PMCID}, "europepmc", [], None))
    cached = check_entry(entry)
    assert (cached["result"], cached["text_source"]) == ("passed", "cache")


def test_a_text_file_is_used_without_any_fetch(tmp_path: Path, text_file: Path, no_network: list[str]) -> None:
    out = check_entry(make_entry(tmp_path, make_no_reuse), text_file)
    assert out["result"] == "passed" and out["text_source"] == "file" and no_network == []


def test_a_missing_text_file_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(make_entry(tmp_path)), "--text", str(tmp_path / "absent.txt")]) == 3
    assert "not a file" in capsys.readouterr().err


# fingerprint form of the locator

def _fingerprint_edit(sha: str) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        make_no_reuse(docs, "free_to_read_no_reuse")
        _claim(docs, "K152.c05")["locator"].update(sentence_sha256=sha, short_anchor="FAKE_GENE_3 predicted")

    return edit


def test_a_fingerprint_locator_is_checked_against_the_text(tmp_path: Path, text_file: Path) -> None:
    out = check_entry(make_entry(tmp_path, _fingerprint_edit(sentence_sha256(QUOTES["K152.c05"]))), text_file)
    assert out["result"] == "passed"


def test_a_fingerprint_that_matches_no_sentence_is_refused(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path, _fingerprint_edit(sentence_sha256("A sentence that is not in the paper at all.")))
    assert main([str(entry), "--text", str(text_file)]) == 1
    assert "K152.c05: no sentence in the paper matches sentence_sha256" in _lines(capsys)[0]


def test_a_fingerprint_whose_anchor_is_not_in_the_sentence_is_refused(tmp_path: Path, text_file: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _fingerprint_edit(sentence_sha256(QUOTES["K152.c05"]))(docs)
        _claim(docs, "K152.c05")["locator"]["short_anchor"] = "words that are not there"

    assert check_entry(make_entry(tmp_path, edit), text_file)["result"] == "refused"


# older format

def test_a_v0_1_entry_is_refused_as_no_longer_accepted(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["schema_version"] = "0.1"

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines[0].startswith("FORMAT ") and "no longer accepted for new entries" in lines[0]
    assert lines[-1].startswith("RESULT: refused")


def test_a_folder_that_is_not_an_entry_is_refused(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(tmp_path / "nothing_here"), "--text", str(text_file)]) == 1
    assert _lines(capsys)[0].startswith("FORMAT ")


# exit codes

def test_a_wrong_flag_or_a_missing_argument_exits_3(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for argv in ([], [str(tmp_path), "--bogus"], [str(tmp_path), "--text"], [str(tmp_path), "extra_positional"]):
        with pytest.raises(SystemExit) as stop:
            main(argv)
        assert stop.value.code == 3
        assert "usage:" in capsys.readouterr().err


def _run(*args: str, env: dict[str, str] | None = None, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "a4b.paper_check_v02", *args], capture_output=True, text=True, timeout=timeout,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src"), **(env or {})},
    )


@pytest.mark.slow
def test_exit_codes_as_the_shell_sees_them(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    assert _run(str(entry), "--text", str(text_file)).returncode == 0
    assert _run(str(tmp_path / "nothing")).returncode == 1
    assert _run(str(entry), "--no-fetch").returncode == 2
    assert _run().returncode == 3
    assert _run(str(entry), "--bogus").returncode == 3
    assert _run(str(entry), "--text", str(tmp_path / "absent.txt")).returncode == 3


def test_help_exits_3_because_0_means_passed(tmp_path: Path) -> None:
    done = _run("--help")
    assert done.returncode == 3 and "usage:" in done.stdout
    assert _run("-h").returncode == 3
    with pytest.raises(SystemExit) as stop:
        main(["--help"])
    assert stop.value.code == 3


def test_an_unexpected_exception_is_a_traceback_and_exit_4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("boom FAKE")

    monkeypatch.setattr(paper_check_v02, "check_entry", boom)
    assert main([str(tmp_path)]) == 4
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Traceback" in captured.err and "RuntimeError: boom FAKE" in captured.err


def test_an_unexpected_exception_with_json_still_prints_a_json_object(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def boom(*args: object, **kwargs: object) -> None:
        raise KeyError("missing FAKE")

    monkeypatch.setattr(paper_check_v02, "check_entry", boom)
    assert main([str(tmp_path), "--json"]) == 4
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"result": "error", "error_type": "KeyError", "message": "'missing FAKE'"}
    assert "Traceback" in captured.err


# pmcid

@pytest.mark.parametrize("bad", ["PMC\u0663\u0664\u0665", "pmc123", "PMC", "PMC12 3", "", "PMC1\n", "PMC_FIXTURE", "123", "PMC\uff11"])
def test_a_pmcid_that_is_not_pmc_and_ascii_digits_refuses_the_entry(bad: str, tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str], no_network: list[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["pmcid"] = bad

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines[0].startswith("FORMAT  paper.yaml: pmcid ") and "ASCII digits" in lines[0]
    assert lines[-1] == "RESULT: refused (1 problem(s))"
    assert no_network == []


def test_a_non_ascii_pmcid_is_refused_and_printed_on_a_terminal_that_cannot_show_it(tmp_path: Path, text_file: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["pmcid"] = "PMC\u0663\u0664\u0665"

    entry = make_entry(tmp_path, edit)
    done = _run(str(entry), "--text", str(text_file), env={"PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"})
    assert done.returncode == 1 and "Traceback" not in done.stderr
    assert "\\u0663" in done.stdout


def test_fetch_refuses_a_pmcid_with_non_ascii_digits_before_any_request(tmp_path: Path, no_network: list[str]) -> None:
    with pytest.raises(PaperTextError, match="not a PMCID"):
        fetch_open_access_text("PMC\u0663\u0664", tmp_path / "cache")
    assert no_network == []


# the paper the quotes are checked against

def _set_paper_id(paper_id: str, pmcid: str | None) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        for doc in docs.values():
            doc["paper_id"] = paper_id
        docs["paper"]["pmcid"] = pmcid

    return edit


def test_a_pmc_paper_id_with_another_pmcid_is_refused_naming_both(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path, _set_paper_id("PMC0000009", "PMC0000001"))
    assert main([str(entry), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines == [
        "FORMAT  paper.yaml: paper_id is 'PMC0000009' but pmcid is 'PMC0000001'; for a paper_id that is a PMCID the pmcid must be the same",
        "RESULT: refused (1 problem(s))",
    ]


def test_a_pmc_paper_id_with_no_pmcid_is_refused(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(make_entry(tmp_path, _set_paper_id("PMC0000009", None))), "--text", str(text_file)]) == 1
    assert "pmcid is None" in _lines(capsys)[0]


def test_a_pmc_paper_id_with_the_same_pmcid_passes(tmp_path: Path, text_file: Path) -> None:
    assert check_entry(make_entry(tmp_path, _set_paper_id("PMC0000001", "PMC0000001")), text_file)["result"] == "passed"


@pytest.mark.parametrize("paper_id", ["PMID1234567", "DOI_10_0000_FAKE", "PMC_FIXTURE_KAN152"])
def test_another_form_of_paper_id_leaves_the_pmcid_as_given(paper_id: str, tmp_path: Path, text_file: Path) -> None:
    assert check_entry(make_entry(tmp_path, _set_paper_id(paper_id, "PMC0000001")), text_file)["result"] == "passed"


def test_the_pmc_paper_id_check_runs_when_there_is_no_text(tmp_path: Path) -> None:
    out = check_entry(make_entry(tmp_path, _set_paper_id("PMC0000009", "PMC0000001")), fetch=False)
    assert out["result"] == "refused"


def _paper_id_and(paper_id: str, **fields: str | None) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        _set_paper_id(paper_id, PMCID)(docs)
        docs["paper"].update(fields)

    return edit


@pytest.mark.parametrize("paper_id, fields, named", [
    ("PMID1234567", {"pmid": "9999999"}, "paper.yaml: paper_id is 'PMID1234567' but pmid is '9999999'"),
    ("DOI_10_0000_FAKE", {"doi": "10.0000/other"}, "paper.yaml: paper_id is 'DOI_10_0000_FAKE' but doi is '10.0000/other'"),
])
def test_a_paper_id_that_contradicts_the_entrys_own_pmid_or_doi_is_refused_with_no_article(
    paper_id: str, fields: dict[str, str], named: str, tmp_path: Path, text_file: Path
) -> None:
    entry = make_entry(tmp_path, _paper_id_and(paper_id, **fields))
    for text in (text_file, None):
        out = check_entry(entry, text, fetch=False)
        assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["FORMAT"]
        assert out["errors"][0]["message"].startswith(named)


@pytest.mark.parametrize("paper_id, fields", [
    ("PMID1234567", {"pmid": "1234567"}), ("PMID1234567", {"pmid": None}), ("PMID1234567", {"doi": "10.0000/other"}),
    ("DOI_10_0000_FAKE", {"doi": "https://doi.org/10.0000/FAKE"}), ("DOI_10_0000_FAKE", {"doi": "doi:10.0000/fake"}),
    ("DOI_10_0000_FAKE", {"doi": None, "pmid": "9999999"}),
])
def test_a_paper_id_that_agrees_with_the_entrys_own_pmid_or_doi_passes(paper_id: str, fields: dict[str, str | None], tmp_path: Path, text_file: Path) -> None:
    assert check_entry(make_entry(tmp_path, _paper_id_and(paper_id, **fields)), text_file)["result"] == "passed"


# papers that do not permit reuse

@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_a_quote_on_a_paper_that_does_not_permit_reuse_is_refused(status: str, tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["access_status"] = status

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    quoted = [line for line in lines if line.startswith("QUOTE")]
    assert len(quoted) == 5
    assert quoted[0] == (
        f"QUOTE   K152.c01: the paper is {status}, which does not permit reuse, so the locator must not hold a quote; "
        "store sentence_sha256 and short_anchor instead"
    )
    assert quoted[4] == (
        f"QUOTE   model m_fixture: the paper is {status}, which does not permit reuse, so models_disease must not "
        "hold a quote; store sentence_sha256 and short_anchor instead"
    )
    assert lines[-1] == "RESULT: refused (5 problem(s))"


def test_a_quote_on_a_paper_that_does_not_permit_reuse_is_refused_with_no_text(tmp_path: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["access_status"] = "closed_access"

    assert check_entry(make_entry(tmp_path, edit), fetch=False)["result"] == "refused"


def test_a_null_quote_on_a_paper_that_does_not_permit_reuse_is_fine(tmp_path: Path, text_file: Path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        make_no_reuse(docs)
        for claim in docs["claims"]["claims"]:
            claim["locator"]["quote"] = None

    assert check_entry(make_entry(tmp_path, edit), text_file)["result"] == "passed"


def test_a_disease_model_quote_is_still_checked_for_a_paper_that_does_not_permit_reuse(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        make_no_reuse(docs)
        docs["experiments"]["models"][0]["models_disease"] = [
            {"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": "A model sentence that is not in the paper."}
        ]

    assert main([str(make_entry(tmp_path, edit)), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines[0] == (
        "QUOTE   model m_fixture: the paper is closed_access, which does not permit reuse, so models_disease must not "
        "hold a quote; store sentence_sha256 and short_anchor instead"
    )
    assert "models_disease quote not found" in lines[1]


# text that is empty

@pytest.mark.parametrize("content", ["", "   \n\t \n"])
def test_an_empty_text_file_is_a_usage_error(content: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text(content, encoding="utf-8")
    assert main([str(make_entry(tmp_path)), "--text", str(empty)]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.strip() == f"{empty}: the file is empty"


def test_an_empty_text_file_is_a_usage_error_even_when_the_entry_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    assert main([str(tmp_path / "nothing_here"), "--text", str(empty)]) == 3


def test_a_text_file_that_is_not_utf8_is_a_usage_error_with_one_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    latin = tmp_path / "latin.txt"
    latin.write_bytes("caf\u00e9 fixture text".encode("latin-1"))
    assert main([str(make_entry(tmp_path)), "--text", str(latin)]) == 3
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err.count("\n") == 1
    assert captured.err.startswith(f"{latin}: not UTF-8 text (byte 3: ")


def test_a_text_file_that_is_a_folder_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main([str(make_entry(tmp_path)), "--text", str(tmp_path)]) == 3
    assert "not a file" in capsys.readouterr().err


@pytest.mark.parametrize("no_text", [True, False])
def test_the_fingerprint_of_an_empty_sentence_never_matches(no_text: bool, tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    def edit(docs: dict[str, Any]) -> None:
        make_no_reuse(docs)
        _claim(docs, "K152.c05")["locator"].update(sentence_sha256=sentence_sha256(""), short_anchor=None)

    entry = make_entry(tmp_path, edit)
    args = [str(entry), "--no-fetch"] if no_text else [str(entry), "--text", str(text_file)]
    assert main(args) == 1
    assert "K152.c05: sentence_sha256 is the fingerprint of an empty sentence" in _lines(capsys)[0]


def test_an_empty_cached_file_is_treated_as_absent_and_fetched_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def ok(url: str) -> bytes:
        calls.append(url)
        return (FIX / "article.xml").read_bytes()

    monkeypatch.setattr(paper_text, "_http_get", ok)
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path(PMCID, cache).write_text("  \n", encoding="utf-8")
    text, source = fetch_open_access_text(PMCID, cache)
    assert source == "fetched" and "## Results" in text and len(calls) == 1
    assert paper_text.cache_path(PMCID, cache).read_text(encoding="utf-8") == text


# the cache folder

def _ok_fetch(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def ok(url: str) -> bytes:
        calls.append(url)
        return (FIX / "article.xml").read_bytes()

    monkeypatch.setattr(paper_text, "_http_get", ok)
    return calls


def test_the_cache_folder_is_made_before_the_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []
    cache = tmp_path / "a" / "b"

    def fail(url: str) -> bytes:
        seen.append(cache.is_dir())
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(paper_text, "_http_get", fail)
    with pytest.raises(PaperTextError):
        fetch_open_access_text(PMCID, cache)
    assert seen == [True, True, True]
    assert list(cache.iterdir()) == []


def test_a_cache_folder_that_is_a_file_is_found_before_any_request(tmp_path: Path, no_network: list[str]) -> None:
    cache = tmp_path / "cache"
    cache.write_text("not a folder", encoding="utf-8")
    with pytest.raises(PaperTextError, match="cannot be used"):
        fetch_open_access_text(PMCID, cache)
    assert no_network == []


def test_a_cached_entry_that_is_a_folder_is_found_before_any_request(tmp_path: Path, no_network: list[str]) -> None:
    cache = tmp_path / "cache"
    paper_text.cache_path(PMCID, cache).mkdir(parents=True)
    with pytest.raises(PaperTextError, match="cannot be used"):
        fetch_open_access_text(PMCID, cache)
    assert no_network == []


def test_a_cached_file_that_is_not_utf8_is_reported(tmp_path: Path, no_network: list[str]) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path(PMCID, cache).write_bytes(b"\xff\xfe")
    with pytest.raises(PaperTextError, match="cannot be used"):
        fetch_open_access_text(PMCID, cache)
    assert no_network == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
def test_a_cache_folder_with_no_permission_is_found_before_any_request(tmp_path: Path, no_network: list[str]) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    cache.chmod(0o500)
    try:
        with pytest.raises(PaperTextError, match="cannot be used"):
            fetch_open_access_text(PMCID, cache)
    finally:
        cache.chmod(0o700)
    assert no_network == []


def test_a_cache_folder_that_cannot_be_used_is_not_checked_with_the_reason(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, no_network: list[str]) -> None:
    cache = tmp_path / "cache"
    cache.write_text("not a folder", encoding="utf-8")
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))
    reason = _not_checked(make_entry(tmp_path), capsys)
    assert "the text could not be fetched" in reason and "cannot be used" in reason
    assert no_network == []


def test_the_temporary_file_cannot_be_a_planted_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _ok_fetch(monkeypatch)
    target = tmp_path / "victim.txt"
    target.write_text("untouched", encoding="utf-8")
    cache = tmp_path / "cache"
    cache.mkdir()
    for name in (f"{PMCID}.tmp", f"{PMCID}.txt.tmp", f"{PMCID}.ids.json"):
        (cache / name).symlink_to(target)
    text, _ = fetch_open_access_text(PMCID, cache)
    assert target.read_text(encoding="utf-8") == "untouched"
    cached = paper_text.cache_path(PMCID, cache)
    cached_ids = paper_text.ids_path(PMCID, cache)
    assert cached.read_text(encoding="utf-8") == text and not cached.is_symlink() and not cached_ids.is_symlink()
    assert sorted(p.name for p in cache.iterdir()) == sorted(
        [f"{PMCID}.tmp", f"{PMCID}.txt.tmp", f"{PMCID}.txt", f"{PMCID}.ids.json", f"{PMCID}.sentences.tsv", f"{PMCID}.source"]
    )


def test_the_temporary_file_is_removed_when_the_fetch_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(url: str) -> bytes:
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(paper_text, "_http_get", missing)
    with pytest.raises(NoFullText):
        fetch_open_access_text(PMCID, tmp_path / "cache")
    assert list((tmp_path / "cache").iterdir()) == []


def test_a_cache_folder_reached_through_a_link_into_a_repository_is_refused(tmp_path: Path, no_network: list[str]) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    link = tmp_path / "link"
    link.symlink_to(repo / "sub")
    with pytest.raises(PaperTextError, match="inside a git working tree"):
        fetch_open_access_text(PMCID, link / "cache")
    assert list((repo / "sub").iterdir()) == []
    assert no_network == []


def test_a_relative_cache_folder_given_from_inside_a_repository_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, no_network: list[str]) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    monkeypatch.chdir(repo / "sub")
    for relative in ("cache", "../cache", "."):
        with pytest.raises(PaperTextError, match="inside a git working tree"):
            fetch_open_access_text(PMCID, relative)
    assert sorted(p.name for p in repo.iterdir()) == [".git", "sub"] and list((repo / "sub").iterdir()) == []
    assert no_network == []


# jats_to_text

HAND_BUILT_JATS = (
    b"<article><front><title-group><article-title>T <italic>i</italic></article-title></title-group></front><body>"
    b"<sec><title>S</title><p>a<p>inner</p>b</p><table-wrap><label>L</label><table>"
    b"<tr><td>1</td><td><p>q</p></td></tr><tr><th>h</th><tr><td>nested</td></tr></tr></table></table-wrap>"
    b"<ref-list><title>R</title><p>no</p></ref-list><fig><label>F</label><p>cap</p></fig><label>stray</label></sec>"
    b"</body><back><article-title>no</article-title><object-id>zz</object-id><p>back</p></back></article>"
)


def test_jats_to_text_on_a_hand_built_article() -> None:
    assert jats_to_text(HAND_BUILT_JATS) == "# T i\n\n## S\n\nainnerb\n\n[L]\n1\tq\nh\n\n[F]\n\ncap\n\nback\n"


def test_an_unpunctuated_paragraph_does_not_run_into_the_next_one() -> None:
    xml = (
        b"<article><body><sec><title>Results</title>"
        b"<fig><label>Figure 1</label><caption><p>Figure 1 overview without full stop</p></caption></fig>"
        b"<p>" + QUOTES["K152.c01"].encode() + b"</p><p><bold>Subgroup analysis</bold></p>"
        b"<p>" + QUOTES["K152.c04"].encode() + b"</p></sec></body></article>"
    )
    text = jats_to_text(xml)
    for sentence in ("Figure 1 overview without full stop", QUOTES["K152.c01"], "Subgroup analysis", QUOTES["K152.c04"]):
        assert check_closed_access_grounding(sentence_sha256(sentence), None, text)
    assert not check_closed_access_grounding(sentence_sha256("Subgroup analysis " + QUOTES["K152.c04"]), None, text)


@pytest.mark.parametrize("make", [
    lambda n: b"<article>" + b"<sec>" * n + b"<p>x</p>" + b"</sec>" * n + b"</article>",
    lambda n: b"<article>" + b"<p>" * n + b"x" + b"</p>" * n + b"</article>",
    lambda n: b"<article><table>" + b"<tr>" * n + b"<td>x</td>" + b"</tr>" * n + b"</table></article>",
])
def test_jats_to_text_takes_time_in_proportion_to_the_size_of_a_deep_document(make: Callable[[int], bytes]) -> None:
    xml = make(8000)
    start = time.perf_counter()
    jats_to_text(xml)
    assert time.perf_counter() - start < 0.5


# entry files that are hostile

def _format_messages(entry: Path, text_file: Path) -> list[str]:
    out = check_entry(entry, text_file)
    assert out["result"] == "refused" and {e["kind"] for e in out["errors"]} == {"FORMAT"}
    return [e["message"] for e in out["errors"]]


def test_a_symbolic_link_as_an_entry_file_is_refused(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    real = tmp_path / "real_claims.yaml"
    (entry / "claims.yaml").replace(real)
    (entry / "claims.yaml").symlink_to(real)
    assert _format_messages(entry, text_file) == ["claims.yaml: is a symbolic link, not a regular file"]


def test_a_symbolic_link_to_a_folder_and_a_dangling_link_are_refused(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    (entry / "links.yaml").symlink_to(tmp_path / "does_not_exist.yaml")
    (entry / "experiments.yaml").unlink()
    (entry / "experiments.yaml").symlink_to(tmp_path)
    assert _format_messages(entry, text_file) == [
        "experiments.yaml: is a symbolic link, not a regular file",
        "links.yaml: is a symbolic link, not a regular file",
    ]


def test_an_entry_file_that_is_not_a_regular_file_is_refused_without_being_opened(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    os.mkfifo(entry / "links.yaml")
    done = _run(str(entry), "--text", str(text_file), timeout=15)
    assert done.returncode == 1 and "FORMAT  links.yaml: is not a regular file" in done.stdout


def test_an_entry_file_over_five_megabytes_is_refused_and_one_of_five_is_not(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    (entry / "links.yaml").write_bytes(b"#" * 5_000_001)
    assert _format_messages(entry, text_file) == ["links.yaml: is larger than 5000000 bytes"]
    (entry / "links.yaml").write_bytes(b"#" * 5_000_000)
    assert not any("larger than" in m for m in _format_messages(entry, text_file))


@pytest.mark.parametrize("name", ["paper", "experiments", "claims"])
def test_an_alias_in_an_entry_file_is_refused(name: str, tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    path = entry / f"{name}.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "extra: &a [1, 2]\nmore: *a\n", encoding="utf-8")
    assert _format_messages(entry, text_file) == [f"{name}.yaml: YAML aliases are not used in entries; write each value out"]


def test_an_alias_bomb_is_refused_at_once(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    lines = ['a0: &a0 ["x","x","x","x","x","x","x","x","x","x"]']
    lines += [f"a{i}: &a{i} [" + ",".join([f"*a{i - 1}"] * 10) + "]" for i in range(1, 12)]
    (entry / "claims.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    start = time.perf_counter()
    assert _format_messages(entry, text_file) == ["claims.yaml: YAML aliases are not used in entries; write each value out"]
    assert time.perf_counter() - start < 2


@pytest.mark.parametrize("name", ["paper", "experiments", "claims"])
@pytest.mark.parametrize("depth", [100, 500, 1000, 20000])
def test_an_entry_file_nested_very_deeply_is_a_format_refusal(name: str, depth: int, tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path)
    (entry / f"{name}.yaml").write_text("[" * depth + "]" * depth, encoding="utf-8")
    assert main([str(entry), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines[0].startswith(f"FORMAT  {name}.yaml: ") and lines[-1].startswith("RESULT: refused")


def test_nesting_that_loads_but_fails_in_the_checks_is_a_format_refusal(tmp_path: Path, text_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def too_deep(*args: object, **kwargs: object) -> None:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(paper_check_v02, "validate_entry_docs", too_deep)
    assert _format_messages(make_entry(tmp_path), text_file) == ["entry: nested too deeply"]


def test_a_nested_value_in_an_otherwise_valid_file_is_a_format_refusal(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    path = entry / "claims.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "zz: " + "[" * 3000 + "]" * 3000 + "\n", encoding="utf-8")
    assert _format_messages(entry, text_file) == ["claims.yaml: nested too deeply"]


def test_an_impossible_date_is_a_format_refusal(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    path = entry / "claims.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "zz: 2026-13-45\n", encoding="utf-8")
    (message,) = _format_messages(entry, text_file)
    assert message.startswith("claims.yaml: invalid YAML: ")


def _break_claims(entry: Path) -> None:
    (entry / "claims.yaml").unlink()


def _folder_claims(entry: Path) -> None:
    (entry / "claims.yaml").unlink()
    (entry / "claims.yaml").mkdir()


def _latin_paper(entry: Path) -> None:
    (entry / "paper.yaml").write_bytes("title: caf\u00e9\n".encode("latin-1"))


def _bad_yaml(entry: Path) -> None:
    (entry / "experiments.yaml").write_text("a: [unclosed\nb: {\n", encoding="utf-8")


def _two_documents(entry: Path) -> None:
    (entry / "paper.yaml").write_text("a: 1\n---\nb: 2\n", encoding="utf-8")


@pytest.mark.parametrize("damage", [_break_claims, _folder_claims, _latin_paper, _bad_yaml, _two_documents])
def test_the_file_refusals_read_as_validate_entry_words_them(damage: Callable[[Path], None], tmp_path: Path, text_file: Path) -> None:
    from a4b.schema_v02 import validate_entry

    entry = make_entry(tmp_path)
    damage(entry)
    assert _format_messages(entry, text_file) == validate_entry(entry)


def test_a_folder_that_is_not_an_entry_reads_as_validate_entry_words_it(tmp_path: Path, text_file: Path) -> None:
    from a4b.schema_v02 import validate_entry

    assert _format_messages(tmp_path / "nothing_here", text_file) == validate_entry(tmp_path / "nothing_here")


def test_each_entry_file_is_read_once(tmp_path: Path, text_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = make_entry(tmp_path)
    opened: list[str] = []
    real_open = builtins.open

    def spy(file: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(file, (str, Path)) and Path(file).parent == entry:
            opened.append(Path(file).name)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    assert check_entry(entry, text_file)["result"] == "passed"
    assert sorted(opened) == ["claims.yaml", "experiments.yaml", "paper.yaml"]


def test_a_file_named_links_that_is_absent_is_not_an_error(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    assert not (entry / "links.yaml").exists()
    assert check_entry(entry, text_file)["result"] == "passed"


# schema_version

def test_an_unquoted_schema_version_is_told_to_be_written_in_quotes(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path)
    path = entry / "paper.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("schema_version: '0.4'", "schema_version: 0.4"), encoding="utf-8")
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["schema_version"] == 0.4
    assert main([str(entry), "--text", str(text_file)]) == 1
    lines = _lines(capsys)
    assert lines[0] == 'FORMAT  schema_version is the number 0.4; write it in quotes: schema_version: "0.4"'
    assert "check-paper" not in "\n".join(lines)


# redirects, through the opener the request uses

def test_a_redirect_from_a_real_server_is_not_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    hits: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.end_headers()
            else:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"followed")

        def log_message(self, *args: object) -> None:
            return None

    def loopback_only(addr: tuple[str, int], *args: Any, **kwargs: Any) -> socket.SocketType:
        assert addr[0] == "127.0.0.1"
        return REAL_CREATE_CONNECTION(addr, *args, **kwargs)

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setattr(socket.socket, "connect", REAL_SOCKET_CONNECT)
    monkeypatch.setattr(socket, "create_connection", loopback_only)
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(urllib.error.HTTPError) as err:
            REAL_HTTP_GET(f"http://127.0.0.1:{server.server_port}/start")
    finally:
        server.shutdown()
        server.server_close()
    assert err.value.code == 302
    assert hits == ["/start"]


# the paper the quotes are checked against is the one the entry names

def _article(pmcid: str | None = PMCID, pmid: str | None = None, doi: str | None = None) -> bytes:
    ids = "".join(
        f'<article-id pub-id-type="{kind}">{value}</article-id>'
        for kind, value in (("pmcid", pmcid), ("pmid", pmid), ("doi", doi)) if value
    )
    body = "".join(f"<p>{line}</p>" for line in PAPER_TEXT.splitlines()[3:])
    return f"<article><front><article-meta>{ids}</article-meta></front><body><sec><title>Results</title>{body}</sec></body></article>".encode("utf-8")


def _serve(monkeypatch: pytest.MonkeyPatch, xml: bytes) -> None:
    monkeypatch.setattr(paper_text, "_http_get", lambda url: xml)


def test_article_ids_reads_what_the_article_states_about_itself() -> None:
    assert paper_text.article_ids(_article("PMC0000007", "1234567", "10.0000/fake")) == {
        "pmcid": "PMC0000007", "pmid": "1234567", "doi": "10.0000/fake"}
    assert paper_text.article_ids(_article("PMC0000007")) == {"pmcid": "PMC0000007"}
    assert paper_text.article_ids(_article(None)) == {}
    bare_and_sub = (
        b'<article><front><article-meta><article-id pub-id-type="pmc">0000007</article-id>'
        b'<article-id pub-id-type="doi">10.0000/main</article-id></article-meta></front>'
        b'<sub-article><front-stub><article-id pub-id-type="doi">10.0000/sub</article-id></front-stub></sub-article></article>'
    )
    assert paper_text.article_ids(bare_and_sub) == {"pmcid": "PMC0000007", "doi": "10.0000/main"}


def test_a_pmid_paper_id_is_checked_against_the_articles_pmid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = make_entry(tmp_path, _set_paper_id("PMID1234567", PMCID))
    _serve(monkeypatch, _article(pmid="1234567"))
    assert check_entry(entry)["result"] == "passed"
    _serve(monkeypatch, _article(pmid="7654321"))
    out = check_entry(entry)
    assert out["result"] == "refused"
    assert [e["kind"] for e in out["errors"]] == ["IDENTITY"]
    assert "'7654321'" in out["errors"][0]["message"] and "'1234567'" in out["errors"][0]["message"]


@pytest.mark.parametrize("paper_id", ["DOI_10_0000_FAKE", "DOI_10_0000_Fake"])
def test_a_doi_paper_id_is_checked_against_the_articles_doi(paper_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = make_entry(tmp_path, _set_paper_id(paper_id, PMCID))
    _serve(monkeypatch, _article(doi="10.0000/fake"))
    assert check_entry(entry)["result"] == "passed"
    _serve(monkeypatch, _article(doi="10.0000/other"))
    assert [e["kind"] for e in check_entry(entry)["errors"]] == ["IDENTITY"]


@pytest.mark.parametrize("paper_id", ["PMCA", "PMC_FIXTURE_KAN152", "PMC_0000002"])
def test_a_pmc_paper_id_with_letters_is_refused_against_another_papers_article(paper_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = make_entry(tmp_path, _set_paper_id(paper_id, "PMC0000002"))
    _serve(monkeypatch, _article(pmcid="PMC0000002"))
    out = check_entry(entry)
    assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["IDENTITY"]
    assert "'PMC0000002'" in out["errors"][0]["message"] and repr(paper_id) in out["errors"][0]["message"]


def test_an_article_that_is_another_pmcid_than_the_entry_names_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = make_entry(tmp_path, _set_paper_id("PMC0000001", PMCID))
    _serve(monkeypatch, _article(pmcid="PMC0000002"))
    out = check_entry(entry)
    assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["IDENTITY"]
    assert "'PMC0000002'" in out["errors"][0]["message"]


def test_a_cached_text_of_another_paper_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path("PMC0000002", cache).write_text(PAPER_TEXT, encoding="utf-8")
    paper_text.ids_path("PMC0000002", cache).write_text(json.dumps({"pmcid": "PMC0000002", "pmid": "99999"}), encoding="utf-8")
    paper_text.source_path("PMC0000002", cache).write_text(paper_text.EPMC_SOURCE, encoding="utf-8")
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))
    for paper_id in ("PMCA", "PMID12345"):
        out = check_entry(make_entry(tmp_path / paper_id, _set_paper_id(paper_id, "PMC0000002")))
        assert out["result"] == "refused" and out["text_source"] == "cache"
        assert [e["kind"] for e in out["errors"]] == ["IDENTITY"]


def test_an_article_that_states_no_identifier_to_compare_is_not_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = make_entry(tmp_path, _set_paper_id("PMID1234567", PMCID))
    _serve(monkeypatch, _article())
    out = check_entry(entry)
    assert out["result"] == "not checked" and "states no pmid" in out["reason"]
    _serve(monkeypatch, _article(pmcid=None))
    out = check_entry(make_entry(tmp_path / "b", _set_paper_id("PMC0000001", PMCID)))
    assert out["result"] == "not checked" and "states no pmcid" in out["reason"]


def test_a_matching_article_passes_and_says_its_identity_was_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _serve(monkeypatch, _article())
    assert main([str(make_entry(tmp_path, _set_paper_id(PMCID, PMCID)))]) == 0
    assert _lines(capsys) == ["RESULT: passed (text from fetched, europepmc; paper identity checked against the article's own identifiers)"]


def test_a_text_file_says_the_paper_identity_was_not_checked(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path)
    out = check_entry(entry, text_file)
    assert out["result"] == "passed" and out["identity"].startswith("not checked")
    assert main([str(entry), "--text", str(text_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["identity"].startswith("not checked")
    assert main([str(entry), "--text", str(text_file)]) == 0
    assert "paper identity not checked" in _lines(capsys)[-1]


def test_a_cache_with_text_but_no_identifiers_is_fetched_again(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path(PMCID, cache).write_text("stale text\n", encoding="utf-8")
    _serve(monkeypatch, _article(pmid="1"))
    text, source, ids = paper_text.fetch_open_access_article(PMCID, cache)
    assert source == "fetched" and "FAKE_GENE_1 RNA" in text and ids == {"pmcid": PMCID, "pmid": "1"}
    assert paper_text.fetch_open_access_article(PMCID, cache)[1:] == ("cache", ids)


# quotes in discrepancy statements

def _discrepancy(first: str, second_statement: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        docs["claims"]["discrepancies"] = [{
            "discrepancy_id": "K152.d01",
            "kind": "paper_vs_repository" if "repository" in second_statement else "within_paper",
            "statements": [{"quote": first, "locator": {"section": "Results"}}, second_statement],
            "claim_ids": ["K152.c01"],
        }]

    return edit


PAPER_STATEMENT = {"quote": QUOTES["K152.c02"], "locator": {"section": "Results"}}


def test_discrepancy_statements_from_the_paper_are_found_in_the_text(tmp_path: Path, text_file: Path) -> None:
    out = check_entry(make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], PAPER_STATEMENT)), text_file)
    assert out["result"] == "passed"


@pytest.mark.parametrize("which", [0, 1])
def test_an_invented_discrepancy_statement_is_refused(which: int, tmp_path: Path, text_file: Path) -> None:
    invented = "An invented sentence that appears nowhere in the paper at all."
    first = invented if which == 0 else QUOTES["K152.c01"]
    second = {"quote": invented, "locator": {"section": "Methods"}} if which == 1 else PAPER_STATEMENT
    out = check_entry(make_entry(tmp_path, _discrepancy(first, second)), text_file)
    assert out["result"] == "refused"
    assert [e["kind"] for e in out["errors"]] == ["QUOTE"]
    assert out["errors"][0]["message"].startswith("discrepancy K152.d01: statement quote not found in the paper:")


def test_a_repository_statement_is_not_looked_for_in_the_paper(tmp_path: Path, text_file: Path) -> None:
    repository = {"quote": "a record text that is not in the paper", "repository": "GEO", "accession": "GSE000000", "field": "source name"}
    out = check_entry(make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], repository)), text_file)
    assert out["result"] == "passed"


# the first sentence under a heading

def test_the_first_sentence_under_a_heading_matches_its_fingerprint(tmp_path: Path, text_file: Path) -> None:
    first = QUOTES["K152.c01"]
    assert PAPER_TEXT.splitlines()[0] == "# Fixture entry paper" and "## Results\n" + first in PAPER_TEXT
    assert check_closed_access_grounding(sentence_sha256(first), "FAKE_GENE_1 RNA", PAPER_TEXT)
    entry = make_entry(tmp_path, lambda docs: make_no_reuse(docs, "closed_access"))
    assert check_entry(entry, text_file)["result"] == "passed"


def test_a_line_end_separates_a_heading_label_or_table_row_from_the_next_sentence() -> None:
    text = (
        "# Title words\n\n## Results\nFirst sentence. Second sentence.\n\n"
        "[Figure 1]\nCaption one.\n\nGene\t2.0\nAfter table.\n"
    )
    for sentence in ("# Title words", "## Results", "First sentence.", "Second sentence.", "Caption one.", "After table."):
        assert check_closed_access_grounding(sentence_sha256(sentence), None, text)
    assert not check_closed_access_grounding(sentence_sha256("## Results First sentence."), None, text)


def test_a_heading_label_or_table_row_is_not_joined_to_an_unpunctuated_line_before_it() -> None:
    text = "Lead line without full stop\n## Results\nPanel note without full stop\n[Figure 1]\nCaption without full stop\nGene\tCount\n"
    for sentence in ("Lead line without full stop", "## Results", "Panel note without full stop", "[Figure 1]", "Caption without full stop", "Gene\tCount"):
        assert check_closed_access_grounding(sentence_sha256(sentence), None, text)
    for glued in ("Lead line without full stop ## Results", "Panel note without full stop [Figure 1]", "Caption without full stop Gene\tCount"):
        assert not check_closed_access_grounding(sentence_sha256(glued), None, text)
    xml = (
        b"<article><body><sec><title>Results</title><table-wrap><label>Table 1</label>"
        b"<caption><p>Fixture cohort summary</p></caption><table><tr><th>Group</th><th>Count</th></tr></table>"
        b"</table-wrap></sec></body></article>"
    )
    converted = jats_to_text(xml)
    assert check_closed_access_grounding(sentence_sha256("Fixture cohort summary"), None, converted)
    assert check_closed_access_grounding(sentence_sha256("Group\tCount"), None, converted)


WRAPPED ="FAKE_GENE_1 RNA was higher in fixture disease A donors\nthan in fixture healthy donors. A second\nsentence follows it.\n"


def test_a_sentence_wrapped_over_two_lines_matches_whole_and_its_first_line_does_not() -> None:
    assert check_closed_access_grounding(sentence_sha256(QUOTES["K152.c01"]), "FAKE_GENE_1 RNA", WRAPPED)
    assert check_closed_access_grounding(sentence_sha256("A second sentence follows it."), None, WRAPPED)
    assert not check_closed_access_grounding(sentence_sha256("FAKE_GENE_1 RNA was higher in fixture disease A donors"), None, WRAPPED)
    assert not check_closed_access_grounding(sentence_sha256("A second"), None, WRAPPED)


def test_a_wrapped_text_file_passes_an_entry_with_fingerprints(tmp_path: Path) -> None:
    wrapped = tmp_path / "wrapped.txt"
    lines = PAPER_TEXT.splitlines()
    wrapped.write_text("\n".join(lines[:3] + [" ".join(w.split()[:4]) + "\n" + " ".join(w.split()[4:]) for w in lines[3:]]) + "\n", encoding="utf-8")
    entry = make_entry(tmp_path, lambda docs: make_no_reuse(docs, "closed_access"))
    assert check_entry(entry, wrapped)["result"] == "passed"


@pytest.mark.parametrize("separator", ["\f", "\x85", "\u2028", "\r\n"])
def test_only_a_blank_line_or_a_marked_line_ends_a_block(separator: str) -> None:
    text = f"First half of a sentence{separator}and its second half. Next one.\n"
    assert check_closed_access_grounding(sentence_sha256("First half of a sentence and its second half."), None, text)
    assert not check_closed_access_grounding(sentence_sha256("First half of a sentence"), None, text)
    parted = "A paragraph with no full stop\n\nAnother paragraph.\n"
    assert check_closed_access_grounding(sentence_sha256("Another paragraph."), None, parted)
    assert not check_closed_access_grounding(sentence_sha256("A paragraph with no full stop Another paragraph."), None, parted)


@pytest.mark.parametrize("text", ["One sentence.\n\n\nAnother sentence.\n", "## Results\n\nOne sentence.\n", "One sentence.\n \t \nAnother.\n", "\n"])
def test_blank_lines_give_no_candidate_sentences(text: str) -> None:
    assert not check_closed_access_grounding(sentence_sha256(""), None, text)


# many schema errors

def test_a_claims_file_with_100000_bad_items_gives_a_short_answer_quickly(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    head = 'schema_version: "0.4"\npaper_id: "PMC_FIXTURE_KAN152"\nclaims: ['
    (entry / "claims.yaml").write_text(head + ",".join(["1"] * 100_000) + "]\n", encoding="utf-8")
    start = time.perf_counter()
    out = check_entry(entry, text_file)
    assert time.perf_counter() - start < 20
    assert out["result"] == "refused" and len(out["errors"]) <= 101
    assert len(json.dumps(out)) < 50_000
    assert "more problems not shown; stopped after" in out["errors"][-1]["message"]


def test_a_few_hundred_schema_errors_are_capped_and_the_rest_counted(tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path)
    head = 'schema_version: "0.4"\npaper_id: "PMC_FIXTURE_KAN152"\nclaims: ['
    (entry / "claims.yaml").write_text(head + ",".join(["1"] * 150) + "]\n", encoding="utf-8")
    out = check_entry(entry, text_file)
    assert len(out["errors"]) == 101
    last = out["errors"][-1]["message"]
    assert last.endswith("more problems not shown") and "stopped" not in last


def test_no_more_schema_errors_are_drawn_than_the_read_limit(tmp_path: Path, text_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    drawn: list[int] = []
    real = schema_v02._validators

    class Counting:
        def __init__(self, validator: Any) -> None:
            self.validator = validator

        def iter_errors(self, doc: Any) -> Any:
            for err in self.validator.iter_errors(doc):
                drawn.append(1)
                yield err

        def __getattr__(self, name: str) -> Any:
            return getattr(self.validator, name)

    monkeypatch.setattr(schema_v02, "_validators", lambda schema_dir: {name: Counting(v) for name, v in real(schema_dir).items()})
    entry = make_entry(tmp_path)
    head = 'schema_version: "0.4"\npaper_id: "PMC_FIXTURE_KAN152"\nclaims: ['
    (entry / "claims.yaml").write_text(head + ",".join(["1"] * 5000) + "]\n", encoding="utf-8")
    out = check_entry(entry, text_file)
    assert out["result"] == "refused" and "stopped after" in out["errors"][-1]["message"]
    assert len(drawn) == schema_v02.MAX_SCHEMA_ERRORS_READ + 1


def test_errors_cut_off_at_the_read_limit_say_so_even_when_fewer_than_the_cap_are_shown(
    tmp_path: Path, text_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(schema_v02, "MAX_SCHEMA_ERRORS_READ", 5)
    entry = make_entry(tmp_path)
    head = 'schema_version: "0.4"\npaper_id: "PMC_FIXTURE_KAN152"\nclaims: ['
    (entry / "claims.yaml").write_text(head + ",".join(["1"] * 10) + "]\n", encoding="utf-8")
    out = check_entry(entry, text_file)
    assert out["result"] == "refused" and len(out["errors"]) <= schema_v02.MAX_SCHEMA_ERRORS
    assert out["errors"][-1]["message"].endswith("at least 1 more problems not shown; stopped after 5 errors")


# the cache write

def test_a_failed_write_of_the_cache_is_reported_as_an_unusable_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _article())

    def full(*args: object, **kwargs: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(paper_text.os, "replace", full)
    cache = tmp_path / "cache"
    with pytest.raises(PaperTextError, match="the text cache cannot be used: OSError"):
        fetch_open_access_text(PMCID, cache)
    assert not any(p.name.endswith(".tmp") for p in cache.iterdir())
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))
    out = check_entry(make_entry(tmp_path, _set_paper_id(PMCID, PMCID)))
    assert out["result"] == "not checked" and "cannot be used: OSError" in out["reason"]


@pytest.mark.parametrize("content, error", [
    ("[1, 2]", "ValueError"), ('"PMC0000001"', "ValueError"), ('{"pmcid": 123}', "ValueError"), ("{not json", "JSONDecodeError"),
])
def test_a_cached_identifiers_file_that_is_not_an_object_of_strings_is_not_checked(
    content: str, error: str, tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, no_network: list[str]
) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path(PMCID, cache).write_text(PAPER_TEXT, encoding="utf-8")
    paper_text.ids_path(PMCID, cache).write_text(content, encoding="utf-8")
    monkeypatch.setenv(paper_text.CACHE_ENV, str(cache))
    reason = _not_checked(make_entry(tmp_path, _set_paper_id(PMCID, PMCID)), capsys)
    assert f"the text cache cannot be used: {error}" in reason
    assert no_network == []


# the entry's own pmid and doi

def _own_ids(**fields: str) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        _set_paper_id(PMCID, PMCID)(docs)
        docs["paper"].update(fields)

    return edit


@pytest.mark.parametrize("fields, named", [
    ({"pmid": "12345"}, "the article is pmid '99999' but the entry names pmid '12345'"),
    ({"doi": "10.0000/wrong"}, "the article is doi '10.0000/fake' but the entry names doi '10.0000/wrong'"),
])
def test_a_pmid_or_doi_field_that_contradicts_the_article_is_refused(
    fields: dict[str, str], named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _serve(monkeypatch, _article(pmid="99999", doi="10.0000/fake"))
    entry = make_entry(tmp_path, _own_ids(**fields))
    out = check_entry(entry)
    assert out["result"] == "refused" and out["identity"] == "mismatch"
    assert [(e["kind"], e["message"]) for e in out["errors"]] == [("IDENTITY", named)]
    assert main([str(entry)]) == 1
    capsys.readouterr()


@pytest.mark.parametrize("fields", [
    {"pmid": "99999", "doi": "10.0000/fake"}, {"doi": "https://doi.org/10.0000/FAKE"}, {"doi": "doi:10.0000/fake"},
])
def test_pmid_and_doi_fields_that_agree_with_the_article_pass(fields: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _article(pmid="99999", doi="10.0000/fake"))
    out = check_entry(make_entry(tmp_path, _own_ids(**fields)))
    assert out["result"] == "passed" and out["identity"] == "checked against the article's own identifiers"


def test_a_pmid_or_doi_field_is_not_compared_when_the_article_states_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _serve(monkeypatch, _article())
    out = check_entry(make_entry(tmp_path, _own_ids(pmid="12345", doi="10.0000/wrong")))
    assert out["result"] == "passed"


# discrepancy statements read from a figure

FIGURE_STATEMENT = {
    "quote": "The bar for fixture disease A donors is lower than the bar for fixture healthy donors.",
    "locator": {"section": "Results", "figure_or_table": "Figure 1B"}, "read_from_figure": True,
}


def test_a_statement_read_from_a_figure_is_not_matched_and_is_counted(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], FIGURE_STATEMENT))
    out = check_entry(entry, text_file)
    assert out["result"] == "passed" and out["statements_read_from_figure"] == 1
    assert main([str(entry), "--text", str(text_file)]) == 0
    lines = _lines(capsys)
    assert lines[-2].startswith("NOTE    1 discrepancy statement(s) read from a figure, not matched") and lines[-1].startswith("RESULT: passed")
    assert main([str(entry), "--text", str(text_file), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["statements_read_from_figure"] == 1
    assert main([str(entry), "--no-fetch"]) == 2
    assert any(line.startswith("NOTE    1 discrepancy statement(s)") for line in _lines(capsys))


def test_an_entry_with_no_statement_read_from_a_figure_counts_none(tmp_path: Path, text_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    entry = make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], PAPER_STATEMENT))
    assert check_entry(entry, text_file)["statements_read_from_figure"] == 0
    assert main([str(entry), "--text", str(text_file)]) == 0
    assert not any(line.startswith("NOTE") for line in _lines(capsys))


@pytest.mark.parametrize("locator", [{"section": "Results"}, {"section": "Figure 1B"}])
def test_read_from_figure_with_no_figure_in_the_locator_is_refused(locator: dict[str, str], tmp_path: Path, text_file: Path) -> None:
    statement = {**FIGURE_STATEMENT, "locator": locator}
    for text in (text_file, None):
        out = check_entry(make_entry(tmp_path / str(text is None), _discrepancy(QUOTES["K152.c01"], statement)), text, fetch=False)
        assert out["result"] == "refused"
        assert [e["kind"] for e in out["errors"]] == ["FORMAT"]
        message = out["errors"][0]["message"]
        assert "discrepancies[0].statements[1].locator" in message and "names the figure or table panel in locator.figure_or_table" in message


@pytest.mark.parametrize("locator", [{"section": "Results", "figure_or_table": "   "}, {"section": " \n", "figure_or_table": "Figure 1B"}])
def test_a_statement_read_from_a_figure_with_a_blank_panel_or_section_is_refused(locator: dict[str, str], tmp_path: Path, text_file: Path) -> None:
    entry = make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], {**FIGURE_STATEMENT, "locator": locator}))
    out = check_entry(entry, text_file)
    assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["FORMAT"]
    assert "discrepancies[0].statements[1].locator." in out["errors"][0]["message"]
    assert "this field holds words, not only spaces or line breaks" in out["errors"][0]["message"]


@pytest.mark.parametrize("flag", [None, False])
def test_a_figure_locator_without_the_flag_is_still_matched_against_the_text(flag: bool | None, tmp_path: Path, text_file: Path) -> None:
    statement = {k: v for k, v in FIGURE_STATEMENT.items() if k != "read_from_figure"}
    if flag is not None:
        statement["read_from_figure"] = flag
    out = check_entry(make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], statement)), text_file)
    assert out["result"] == "refused" and out["statements_read_from_figure"] == 0
    assert [e["kind"] for e in out["errors"]] == ["QUOTE"]
    assert out["errors"][0]["message"].startswith("discrepancy K152.d01: statement quote not found in the paper:")


@pytest.mark.parametrize("figure_first", [False, True])
def test_a_statement_read_from_a_figure_does_not_excuse_the_other_statement(figure_first: bool, tmp_path: Path, text_file: Path) -> None:
    invented = "An invented sentence that appears nowhere in the paper at all."

    def edit(docs: dict[str, Any]) -> None:
        _discrepancy(invented, FIGURE_STATEMENT)(docs)
        if figure_first:
            docs["claims"]["discrepancies"][0]["statements"].reverse()

    out = check_entry(make_entry(tmp_path, edit), text_file)
    assert out["result"] == "refused" and out["statements_read_from_figure"] == 1
    assert [e["message"][:61] for e in out["errors"]] == ["discrepancy K152.d01: statement quote not found in the paper:"]


@pytest.mark.parametrize("value", ["true", 1, "yes"])
def test_read_from_figure_is_true_or_false(value: Any, tmp_path: Path, text_file: Path) -> None:
    out = check_entry(make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], {**FIGURE_STATEMENT, "read_from_figure": value})), text_file)
    assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["FORMAT"]


def test_read_from_figure_on_a_repository_statement_is_refused(tmp_path: Path, text_file: Path) -> None:
    repository = {"quote": "a record text that is not in the paper", "repository": "GEO", "accession": "GSE000000", "field": "source name", "read_from_figure": True}
    out = check_entry(make_entry(tmp_path, _discrepancy(QUOTES["K152.c01"], repository)), text_file)
    assert out["result"] == "refused" and [e["kind"] for e in out["errors"]] == ["FORMAT"]


def test_a_folder_in_place_of_the_cached_identifiers_file_is_found_before_any_request(tmp_path: Path, no_network: list[str]) -> None:
    cache = tmp_path / "cache"
    cache.mkdir()
    paper_text.cache_path(PMCID, cache).write_text(PAPER_TEXT, encoding="utf-8")
    paper_text.ids_path(PMCID, cache).mkdir()
    with pytest.raises(PaperTextError, match="the text cache cannot be used: IsADirectoryError"):
        paper_text.fetch_open_access_article(PMCID, cache)
    assert no_network == []
