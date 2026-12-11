"""KAN-186: papers that are free to read without a reuse licence are found, located by sentence hash and checked.

Every paper, sentence, licence row and identifier here is invented. No test touches the network: the search service
and the full-text fetch are replaced by fakes.
"""

from __future__ import annotations

import copy
import io
import json
from pathlib import Path
import re
import shutil
import sys
import urllib.parse
from typing import Any, Callable

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import catalogue, cli, paper_search, paper_text, site
from a4b.grounding import MAX_ANCHOR_WORDS, sentence_locator, word_runs
from a4b.paper_check_v02 import MAX_ENTRY_FILE_BYTES, check_entry
from a4b.paper_search import reuse_licence

VALID = REPO_ROOT / "tests" / "fixtures" / "kan152" / "valid_entry"
PAPER_TEXT = (REPO_ROOT / "tests" / "fixtures" / "kan155" / "paper.txt").read_text(encoding="utf-8")
PMCID = "PMC0000001"
SENTENCES = {
    "K152.c01": "FAKE_GENE_1 RNA was higher in fixture disease A donors than in fixture healthy donors.",
    "K152.c02": "FAKE_GENE_1 and FAKE_GENE_2 levels rose together across fixture donors.",
    "K152.c04": "Fixture sign A marked fixture disease A in every cohort.",
    "K152.c05": "Higher FAKE_GENE_3 predicted fixture outcome B.",
}
DISEASE_SENTENCE = "Fixture cells serve as a model of fixture disease A."
REUSE_CLAUSE = '(LICENSE:"cc0" OR LICENSE:"cc by")'
REST = ('PUB_TYPE:"research-article" AND NOT PUB_TYPE:review AND NOT PUB_TYPE:"retracted publication" '
        "AND NOT SRC:PPR")
SHARED = "(fake topic) AND OPEN_ACCESS:y AND IN_EPMC:y AND HAS_FT:y AND "


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(url: str) -> bytes:
        raise AssertionError(f"a test made a network request: {url}")

    monkeypatch.setattr(paper_text, "_http_get", refuse)
    monkeypatch.setattr(catalogue, "http_get", refuse)
    monkeypatch.setattr(paper_search.time, "sleep", lambda seconds: None)
    monkeypatch.delenv(paper_text.CACHE_ENV, raising=False)


# find-papers --access

def _record(n: int, licence: str | None, journal: str = "Invented Journal of Fixtures") -> dict[str, Any]:
    record = {
        "id": str(90000000 + n), "source": "MED", "pmid": str(90000000 + n), "pmcid": f"PMC0000{n:03d}",
        "doi": f"10.9999/fake.{n}", "title": f"FAKE title number {n}.", "pubYear": "2099",
        "journalInfo": {"journal": {"title": journal}}, "hasSuppl": "N", "hasData": "N", "hasTMAccessionNumbers": "N",
    }
    if licence is not None:
        record["license"] = licence
    return record


def _find(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path, records: list[dict[str, Any]],
          *argv: str) -> tuple[int, str, str, list[str]]:
    queries: list[str] = []

    def respond(url: str) -> bytes:
        queries.append(urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["query"][0])
        return json.dumps({"hitCount": len(records), "resultList": {"result": records}}).encode()

    monkeypatch.setattr(catalogue, "http_get", respond)
    (tmp_path / "papers").mkdir(exist_ok=True)
    code = cli.main(["find-papers", "fake topic", "--offline", "--order", "relevance",
                     "--papers-root", str(tmp_path / "papers"), *argv])
    out = capsys.readouterr()
    return code, out.out, out.err, queries


def _statuses(out: str) -> list[tuple[str | None, str]]:
    return [(p["licence"], p["access_status"]) for p in json.loads(out)["papers"]]


def test_the_default_search_is_the_reuse_search_and_names_the_access_status(monkeypatch, capsys, tmp_path) -> None:
    records = [_record(1, "cc by"), _record(2, "cc0")]
    code, out, _, queries = _find(monkeypatch, capsys, tmp_path, records, "--json")
    code_reuse, out_reuse, _, queries_reuse = _find(monkeypatch, capsys, tmp_path, records, "--json", "--access", "reuse")
    assert code == code_reuse == 0 and out == out_reuse
    assert queries == queries_reuse == [f"{SHARED}{REUSE_CLAUSE} AND {REST}"]
    assert _statuses(out) == [("cc by", "open_access_reuse"), ("cc0", "open_access_reuse")]


def test_access_free_asks_for_papers_outside_the_reuse_licences(monkeypatch, capsys, tmp_path) -> None:
    records = [_record(1, "cc by-nc"), _record(2, "cc by-nc-nd"), _record(3, None), _record(4, "cc by-nd", "FAKErxiv")]
    code, out, _, queries = _find(monkeypatch, capsys, tmp_path, records, "--json", "--access", "free")
    assert code == 0 and queries == [f"{SHARED}NOT {REUSE_CLAUSE} AND {REST}"]
    assert _statuses(out) == [
        ("cc by-nc", "free_to_read_no_reuse"), ("cc by-nc-nd", "free_to_read_no_reuse"),
        (None, "free_to_read_no_reuse"), ("cc by-nd", "free_to_read_no_reuse"),
    ]
    assert [p["preprint"] for p in json.loads(out)["papers"]] == [False, False, False, True]


def test_the_table_has_the_licence_and_the_access_status_of_each_row(monkeypatch, capsys, tmp_path) -> None:
    code, out, _, _ = _find(monkeypatch, capsys, tmp_path, [_record(1, "cc by-nc"), _record(3, None)], "--access", "free")
    header, first, second = out.splitlines()[2:]
    assert code == 0 and header.split()[5:8] == ["licence", "access_status", "preprint"]
    assert "  cc by-nc  free_to_read_no_reuse  no  " in first
    assert re.search(r"  - +free_to_read_no_reuse  no  ", second)


def test_access_any_has_no_licence_clause_and_labels_each_row_by_its_licence(monkeypatch, capsys, tmp_path) -> None:
    records = [_record(1, "cc by"), _record(2, "cc by-nc"), _record(3, "cc by-sa"), _record(4, None)]
    code, out, _, queries = _find(monkeypatch, capsys, tmp_path, records, "--json", "--access", "any")
    assert code == 0 and queries == [f"{SHARED}{REST}"]
    assert _statuses(out) == [
        ("cc by", "open_access_reuse"), ("cc by-nc", "free_to_read_no_reuse"),
        ("cc by-sa", "free_to_read_no_reuse"), (None, "free_to_read_no_reuse"),
    ]


@pytest.mark.parametrize("access, licence", [("free", "cc by"), ("reuse", "cc by-nc"), ("reuse", None), ("any", 7)])
def test_a_row_whose_licence_contradicts_the_search_stops_it(monkeypatch, capsys, tmp_path, access, licence) -> None:
    record = _record(1, None)
    record["license"] = licence
    code, out, err, _ = _find(monkeypatch, capsys, tmp_path, [record], "--access", access)
    assert code == 2 and out == "" and "unexpected response: PMC0000001 has" in err


def test_an_unknown_access_value_is_refused(monkeypatch, capsys, tmp_path) -> None:
    with pytest.raises(SystemExit) as stop:
        _find(monkeypatch, capsys, tmp_path, [], "--access", "closed")
    assert stop.value.code == 2


# sentence-locator and the check

def make_entry(tmp_path: Path, access_status: str, edit: Callable[[dict[str, Any]], None] | None = None) -> Path:
    folder = tmp_path / "entry"
    shutil.copytree(VALID, folder)
    docs = {n: yaml.safe_load((folder / f"{n}.yaml").read_text(encoding="utf-8")) for n in ("paper", "experiments", "claims")}
    for doc in docs.values():
        doc["schema_version"] = "0.4"
        doc["paper_id"] = PMCID
    docs["paper"].update(access_status=access_status, license="CC-BY-NC-4.0", pmcid=PMCID)
    if edit:
        edit(docs)
    for name, doc in docs.items():
        (folder / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return folder


def _locators(docs: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["claim_id"]: c["locator"] for c in docs["claims"]["claims"] if c["claim_id"] in SENTENCES}


def _article() -> bytes:
    body = "".join(f"<p>{line}</p>" for line in PAPER_TEXT.splitlines()[3:])
    return (f'<article><front><article-meta><article-id pub-id-type="pmcid">{PMCID}</article-id></article-meta></front>'
            f"<body><sec><title>Results</title>{body}</sec></body></article>").encode()


def _locate(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], sentence: str | bytes, *argv: str) -> tuple[int, str, str]:
    raw = sentence if isinstance(sentence, bytes) else sentence.encode("utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="ascii"))
    code = cli.main(["sentence-locator", PMCID, *argv])
    out = capsys.readouterr()
    return code, out.out, out.err


def _located(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], *argv: str) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        for cid, locator in _locators(docs).items():
            code, out, _ = _locate(monkeypatch, capsys, SENTENCES[cid] + "\n", *argv)
            assert code == 0
            printed = yaml.safe_load(out)
            assert sorted(printed) == ["sentence_sha256", "short_anchor"]
            assert len(printed["short_anchor"].split()) <= MAX_ANCHOR_WORDS and SENTENCES[cid] not in out
            locator.update(printed)

    return edit


def test_a_located_entry_passes_against_the_fetched_text(monkeypatch, capsys, tmp_path) -> None:
    urls: list[str] = []

    def serve(url: str) -> bytes:
        urls.append(url)
        return _article()

    monkeypatch.setattr(paper_text, "_http_get", serve)
    entry = make_entry(tmp_path, "free_to_read_no_reuse", _located(monkeypatch, capsys))
    assert len(set(urls)) == 1 and urls[0].endswith(f"/{PMCID}/fullTextXML")
    assert "quote" not in (entry / "claims.yaml").read_text(encoding="utf-8")
    assert cli.main(["check-paper", str(entry)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "RESULT: passed (text from fetched, europepmc; paper identity checked against the article's own identifiers)"
    )


def test_a_located_entry_passes_against_a_text_file_and_a_changed_sentence_fails(monkeypatch, capsys, tmp_path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    entry = make_entry(tmp_path, "free_to_read_no_reuse", _located(monkeypatch, capsys, "--text", str(text_file)))
    assert check_entry(entry, text_file)["result"] == "passed"
    changed = tmp_path / "changed.txt"
    changed.write_text(PAPER_TEXT.replace("Higher FAKE_GENE_3", "Lower FAKE_GENE_3"), encoding="utf-8")
    out = check_entry(entry, changed)
    assert out["result"] == "refused"
    assert [e["message"].split(":")[0] for e in out["errors"]] == ["K152.c05"]


@pytest.mark.parametrize("sentence, said", [
    ("Lower FAKE_GENE_3 predicted fixture outcome B.", "are not in the text"),
    ("FAKE_GENE_3 predicted fixture outcome B.", "are in the text but are not one sentence of it"),
    (SENTENCES["K152.c04"] + " " + SENTENCES["K152.c05"], "are in the text but are not one sentence of it"),
    ("", "are not in the text"),
])
def test_words_that_are_not_one_sentence_of_the_text_get_no_locator(monkeypatch, capsys, tmp_path, sentence, said) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    code, out, err = _locate(monkeypatch, capsys, sentence, "--text", str(text_file))
    assert code == 1 and out == "" and said in err


def test_the_sentence_is_read_as_utf8_whatever_the_locale(monkeypatch, capsys, tmp_path) -> None:
    sentence = "FAKE_GENE_9 rose 2 \u00b1 1 fold in fixture \u03b1 cells."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(f"## Results\nA first FAKE sentence. {sentence}\n", encoding="utf-8")
    code, out, _ = _locate(monkeypatch, capsys, sentence, "--text", str(text_file))
    assert code == 0 and yaml.safe_load(out)["short_anchor"] == "FAKE_GENE_9 rose 2 \u00b1 1"
    code, out, err = _locate(monkeypatch, capsys, sentence.encode("latin-1", "replace"), "--text", str(text_file))
    assert code == 2 and out == "" and "sentence-locator failed" in err


def test_the_locator_of_a_paper_with_no_text_fails(monkeypatch, capsys, tmp_path) -> None:
    def fail(url: str) -> bytes:
        raise OSError("FAKE outage")

    monkeypatch.setattr(paper_text, "_http_get", fail)
    monkeypatch.setattr(paper_text, "PAUSE_SECONDS", 0)
    code, out, err = _locate(monkeypatch, capsys, SENTENCES["K152.c05"])
    assert code == 2 and out == "" and "fetch failed" in err
    code, out, err = _locate(monkeypatch, capsys, SENTENCES["K152.c05"], "--text", str(tmp_path / "absent.txt"))
    assert code == 2 and out == "" and "not a file" in err


# what a free_to_read_no_reuse entry may not store

def _refusals(tmp_path: Path, edit: Callable[[dict[str, Any]], None], status: str = "free_to_read_no_reuse") -> list[str]:
    tmp_path.mkdir(exist_ok=True)
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    out = check_entry(make_entry(tmp_path, status, edit), text_file)
    assert out["result"] == ("refused" if out["errors"] else "passed")
    return [e["message"] for e in out["errors"]]


def _hashed(docs: dict[str, Any]) -> None:
    for cid, locator in _locators(docs).items():
        located = sentence_locator(SENTENCES[cid], PAPER_TEXT)
        assert located is not None
        locator.update(located)


def test_a_quote_in_a_free_to_read_entry_is_refused(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _locators(docs)["K152.c01"]["quote"] = SENTENCES["K152.c01"]

    assert _refusals(tmp_path, edit) == [
        "K152.c01: the paper is free_to_read_no_reuse, which does not permit reuse, so the locator must not hold a "
        "quote; store sentence_sha256 and short_anchor instead"
    ]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_a_sentence_stored_as_the_anchor_is_refused(tmp_path, status) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _locators(docs)["K152.c01"]["short_anchor"] = SENTENCES["K152.c01"]

    assert _refusals(tmp_path, edit, status) == [
        f"K152.c01: the paper is {status}, which does not permit reuse, so short_anchor holds at most "
        f"{MAX_ANCHOR_WORDS} words"
    ]


def _with_model_quote(docs: dict[str, Any]) -> None:
    docs["experiments"]["models"] = [{
        "model_id": "m_fixture", "taxon": "NCBITaxon:9606", "perturbations": [], "delivery": {"mode": "in_culture"},
        "models_disease": [{"disease": {"kind": "disease", "label": "fixture disease A"}, "quote": DISEASE_SENTENCE}],
    }]


def _with_discrepancy(docs: dict[str, Any], **second: Any) -> None:
    docs["claims"]["discrepancies"] = [{
        "discrepancy_id": "d01", "kind": "within_paper", "claim_ids": [],
        "statements": [
            {"quote": SENTENCES["K152.c04"], "locator": {"section": "Results"}},
            {"quote": SENTENCES["K152.c05"], "locator": {"section": "Results"}, **second},
        ],
    }]


def test_a_models_disease_quote_in_a_free_to_read_entry_is_refused(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _with_model_quote(docs)

    assert _refusals(tmp_path, edit) == [
        "model m_fixture: the paper is free_to_read_no_reuse, which does not permit reuse, so models_disease must not "
        "hold a quote; store sentence_sha256 and short_anchor instead"
    ]


def test_a_discrepancy_statement_quoted_from_the_text_of_a_free_to_read_paper_is_refused(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _with_discrepancy(docs)

    assert _refusals(tmp_path, edit) == [
        "discrepancy d01: the paper is free_to_read_no_reuse, which does not permit reuse, so a statement from the "
        "paper's text must not hold a quote; store sentence_sha256 and short_anchor instead",
        "discrepancy d01: the paper is free_to_read_no_reuse, which does not permit reuse, so a statement from the "
        "paper's text must not hold a quote; store sentence_sha256 and short_anchor instead",
    ]


# an open-access entry is checked as before

def test_an_open_access_entry_with_quotes_passes_unchanged(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["license"] = "CC-BY-4.0"
        for cid, locator in _locators(docs).items():
            locator["quote"] = SENTENCES[cid]
        _locators(docs)["K152.c01"].update(sentence_locator(SENTENCES["K152.c01"], PAPER_TEXT))
        _locators(docs)["K152.c01"]["short_anchor"] = SENTENCES["K152.c01"]
        _with_model_quote(docs)
        _with_discrepancy(docs)

    assert _refusals(tmp_path, edit, "open_access_reuse") == []


def test_a_closed_access_entry_is_still_not_fetched(tmp_path) -> None:
    out = check_entry(make_entry(tmp_path, "closed_access", _hashed))
    assert out["result"] == "not checked" and "closed_access, so its text is not fetched" in out["reason"]


# access_status against license

@pytest.mark.parametrize("licence, name", [
    ("CC-BY-4.0", "cc by"), ("CC BY 4.0", "cc by"), ("cc by", "cc by"), ("CC-BY", "cc by"), ("CC_BY_3.0", "cc by"),
    ("https://creativecommons.org/licenses/by/4.0/", "cc by"), ("http://creativecommons.org/licenses/by/3.0", "cc by"),
    ("https://creativecommons.org/licenses/by/4.0/legalcode", "cc by"),
    ("CC BY 4.0 (Creative Commons Attribution 4.0 International License)", "cc by"),
    ("cc by (Creative Commons Attribution License, http://creativecommons.org/licenses/by/4.0/)", "cc by"),
    ("CC BY 4.0 (FAKE note about the licence)", None), ("CC BY (not really)", None),
    ("CC BY 4.0 (non-commercial only)", None), ("CC BY (CC BY-NC 4.0)", None),
    ("CC BY (https://creativecommons.org/licenses/by-nc/4.0/)", None), ("(CC BY 4.0)", None),
    ("CC BY (Creative Commons Attribution-NonCommercial License)", None),
    ("https://creativecommons.org/licenses/by/.../", None),
    ("CC\u2011BY\u20114.0", "cc by"), ("CC\u2010BY\u20104.0", "cc by"), ("CC\u2013BY\u20134.0", "cc by"),
    ("CC BY 3.0 IGO", "cc by"), ("https://creativecommons.org/licenses/by/3.0/igo/", "cc by"),
    ("CC BY-SA 3.0 IGO", None), ("https://creativecommons.org/licenses/by/4.0/deed.en", "cc by"),
    ("CC BY-NC 3.0 IGO", None), ("https://creativecommons.org/licenses/by-nd/3.0/igo/", None),
    ("Creative Commons Attribution 4.0 International License", "cc by"),
    ("CC0-1.0", "cc0"), ("CC0", "cc0"), ("cc0", "cc0"), ("https://creativecommons.org/publicdomain/zero/1.0/", "cc0"),
    ("CC-BY-SA-4.0", None), ("cc by-sa", None), ("https://creativecommons.org/licenses/by-sa/4.0/", None),
    ("CC BY-SA 4.0 (Creative Commons Attribution-ShareAlike 4.0 International License)", None),
    ("Creative Commons Attribution-ShareAlike 4.0 International License", None),
    ("CC BY 4.0 (CC BY 4.0, CC BY-NC 4.0)", None), ("CC BY 4.0 (CC BY 4.0; CC BY-NC 4.0)", None),
    ("CC-BY-NC-4.0", None), ("CC BY-NC-ND", None), ("cc by-nd", None), ("CC-BY-NC-SA-4.0", None),
    ("https://creativecommons.org/licenses/by-nc/4.0/", None), ("https://example.org/licenses/by/4.0/", None),
    ("", None), ("   ", None), ("FAKE open licence", None), ("CC BY 4.0 or later, see FAKE", None), ("CC", None),
    ("CC-BYE-4.0", None), ("not CC-BY-4.0", None), (None, None), (4.0, None), (["CC-BY-4.0"], None),
])
def test_a_licence_is_read_as_a_reuse_licence_or_not(licence, name) -> None:
    assert reuse_licence(licence) == name


def _with_licence(licence: str | None) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["license"] = licence
        for cid, locator in _locators(docs).items():
            locator["quote"] = SENTENCES[cid]

    return edit


@pytest.mark.parametrize("licence", ["CC-BY-NC-4.0", "CC BY-NC-ND", "CC-BY-SA-4.0", "FAKE open licence", "", None])
def test_an_open_access_entry_whose_licence_is_not_a_reuse_licence_is_refused(tmp_path, capsys, licence) -> None:
    entry = make_entry(tmp_path, "open_access_reuse", _with_licence(licence))
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    assert cli.main(["check-paper", str(entry), "--text", str(text_file)]) == 1
    assert capsys.readouterr().out.splitlines() == [
        f"FORMAT  paper.yaml: access_status is open_access_reuse but license {licence!r} is not one of CC0, CC BY; "
        "write the licence as its short identifier (for example CC-BY-4.0), or use free_to_read_no_reuse",
        "RESULT: refused (1 problem(s))",
    ]


@pytest.mark.parametrize("licence", ["CC BY 4.0", "CC0-1.0", "https://creativecommons.org/licenses/by/4.0/"])
def test_an_open_access_entry_under_a_reuse_licence_passes(tmp_path, licence) -> None:
    assert _refusals(tmp_path, _with_licence(licence), "open_access_reuse") == []


@pytest.mark.parametrize("licence", ["CC-BY-4.0", "CC-BY-NC-4.0", "CC-BY-SA-4.0", None])
def test_the_licence_of_a_free_to_read_entry_is_not_compared(tmp_path, licence) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        docs["paper"]["license"] = licence

    assert _refusals(tmp_path, edit) == []


# one judge of the licence, for the search, the check and the site

def test_the_search_reads_a_licence_as_the_check_does(monkeypatch, capsys, tmp_path) -> None:
    code, out, _, _ = _find(monkeypatch, capsys, tmp_path, [_record(1, "CC BY"), _record(2, "cc by-nc")], "--json", "--access", "any")
    assert code == 0 and _statuses(out) == [("CC BY", "open_access_reuse"), ("cc by-nc", "free_to_read_no_reuse")]
    code, out, err, _ = _find(monkeypatch, capsys, tmp_path, [_record(1, "CC BY")], "--access", "free")
    assert code == 2 and out == "" and "which the search left out" in err


@pytest.mark.parametrize("licence, status, shown", [
    ("https://creativecommons.org/licenses/by/4.0/", "open_access_reuse", True),
    ("https://creativecommons.org/publicdomain/zero/1.0/", "open_access_reuse", True),
    ("CC-BY-4.0", "open_access_reuse", True),
    ("CC-BY-4.0", "free_to_read_no_reuse", False), ("CC-BY-4.0", "closed_access", False), ("CC-BY-4.0", None, False),
    ("CC BY (not really)", "open_access_reuse", False), ("CC-BY-SA-4.0", "open_access_reuse", False),
    ("CC-BY-NC-4.0", "open_access_reuse", False),
])
def test_the_site_shows_a_quote_only_for_an_open_access_entry_under_its_quote_licences(licence, status, shown) -> None:
    assert site.quote_permitted(licence, status) is shown


def test_the_site_claim_export_checks_access_status_even_when_licence_is_cc_by() -> None:
    class _EmptyRegistry:
        def get(self, term_id: str) -> None:
            return None

    claim = yaml.safe_load((VALID / "claims.yaml").read_text(encoding="utf-8"))["claims"][0]
    claim["locator"]["quote"] = SENTENCES["K152.c01"]
    papers = {
        PMCID: {
            "title": "FAKE title", "year": 2099, "licence": "CC-BY-4.0",
            "access_status": "free_to_read_no_reuse", "retracted": False, "url": None,
            "contexts": {}, "claims": {claim["claim_id"]: claim},
        }
    }
    rec = site._Export(_EmptyRegistry(), papers, site._Sources({})).claim(claim["claim_id"], "open_core", True)
    assert "quote" not in rec and "quote_withheld" in rec


# anchors of an entry without a reuse licence

def _anchor(words: int) -> Callable[[dict[str, Any]], None]:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _locators(docs)["K152.c01"]["short_anchor"] = " ".join(SENTENCES["K152.c01"].split()[:words])

    return edit


def test_an_anchor_of_eight_words_passes_and_one_of_nine_is_refused(tmp_path) -> None:
    assert MAX_ANCHOR_WORDS == 8
    assert _refusals(tmp_path / "eight", _anchor(8)) == []
    assert _refusals(tmp_path / "nine", _anchor(9)) == [
        "K152.c01: the paper is free_to_read_no_reuse, which does not permit reuse, so short_anchor holds at most 8 words"
    ]


def _second_claim(docs: dict[str, Any], source: str, **locator: Any) -> None:
    claim = copy.deepcopy(next(c for c in docs["claims"]["claims"] if c["claim_id"] == source))
    claim["claim_id"] = source + "b"
    claim["locator"].update(locator)
    docs["claims"]["claims"].append(claim)


def test_one_sentence_has_one_anchor_in_the_whole_entry(tmp_path) -> None:
    def same(docs: dict[str, Any]) -> None:
        _hashed(docs)
        anchor = _locators(docs)["K152.c01"]["short_anchor"]
        _second_claim(docs, "K152.c01", short_anchor=anchor.upper().replace(" ", "  "))

    def different(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _second_claim(docs, "K152.c01", short_anchor="donors than in fixture healthy donors.")

    assert _refusals(tmp_path / "same", same) == []
    sha = sentence_locator(SENTENCES["K152.c01"], PAPER_TEXT)["sentence_sha256"]
    assert _refusals(tmp_path / "different", different) == [
        f"K152.c01b: the paper is free_to_read_no_reuse, which does not permit reuse, so claims that share "
        f"sentence_sha256 {sha[:12]}... share one short_anchor"
    ]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
def test_an_anchor_with_no_sentence_hash_is_refused(tmp_path, status) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        figure_claim = next(c for c in docs["claims"]["claims"] if c["claim_id"] == "K152.c03")
        assert figure_claim["rests_on"] == "figure" and "sentence_sha256" not in figure_claim["locator"]
        figure_claim["locator"]["short_anchor"] = "FAKE_GENE_1 RNA was higher"

    assert _refusals(tmp_path, edit, status) == [
        f"K152.c03: the paper is {status}, which does not permit reuse, so a short_anchor is stored only beside a "
        "sentence_sha256"
    ]


# no field of an entry without a reuse licence holds a run of the paper's words

RUN = " ".join(SENTENCES["K152.c01"].split()[2:11])


def _claim(docs: dict[str, Any], cid: str) -> dict[str, Any]:
    return next(c for c in docs["claims"]["claims"] if c["claim_id"] == cid)


COPIES: dict[str, tuple[str, Callable[[dict[str, Any]], Any]]] = {
    "notes": ("claims.yaml: $.claims[0].notes", lambda d: _claim(d, "K152.c01").update(notes=f"FAKE note: {RUN} (copied)")),
    "upper case and line breaks": (
        "claims.yaml: $.claims[0].notes", lambda d: _claim(d, "K152.c01").update(notes=RUN.upper().replace(" ", "\n  "))),
    "description": (
        "claims.yaml: $.claims[3].subject.description",
        lambda d: _claim(d, "K152.c04").update(subject={"kind": "other", "label": "fixture item", "description": RUN})),
    "described_as": (
        "experiments.yaml: $.experiments[0].datasets[0].described_as",
        lambda d: d["experiments"]["experiments"][0].update(
            datasets=[{"use": "reused", "described_as": RUN, "source_kind": "consortium", "locatable": False}])),
    "qualifiers value": (
        "claims.yaml: $.claims[0].qualifiers.<key 1>", lambda d: _claim(d, "K152.c01").update(qualifiers={"note": RUN})),
    "qualifiers key": (
        "claims.yaml: $.claims[0].qualifiers.<key 1>", lambda d: _claim(d, "K152.c01").update(qualifiers={RUN: 1})),
    "reported_stats key": (
        "claims.yaml: $.claims[0].reported_stats.<key 1>",
        lambda d: _claim(d, "K152.c01").update(reported_stats={RUN: 1})),
    "qualifiers word list": (
        "claims.yaml: $.claims[0].qualifiers.<key 1>",
        lambda d: _claim(d, "K152.c01").update(qualifiers={"words": RUN.split()})),
    "qualifiers chunk objects": (
        "claims.yaml: $.claims[0].qualifiers.<key 1>",
        lambda d: _claim(d, "K152.c01").update(
            qualifiers={"chunks": [{"a": " ".join(RUN.split()[:4])}, {"b": " ".join(RUN.split()[4:])}]})),
    "quoted run": ("claims.yaml: $.claims[0].notes", lambda d: _claim(d, "K152.c01").update(notes=f'"{RUN}"')),
    "parenthesised run": ("claims.yaml: $.claims[0].notes", lambda d: _claim(d, "K152.c01").update(notes=f"({RUN})")),
    "comma-separated words": (
        "claims.yaml: $.claims[0].notes", lambda d: _claim(d, "K152.c01").update(notes=", ".join(RUN.split()))),
    "slash-joined words": (
        "claims.yaml: $.claims[0].notes", lambda d: _claim(d, "K152.c01").update(notes="/".join(RUN.split()))),
    "fi ligature in word": (
        "claims.yaml: $.claims[0].notes",
        lambda d: _claim(d, "K152.c01").update(notes=RUN.replace("fixture", "\ufb01xture"))),
    "a statement read from a figure": (
        "claims.yaml: $.discrepancies[0].statements[0].quote", lambda d: _with_figure_discrepancy(d, RUN)),
}


INVISIBLE_COPIES: dict[str, str] = {
    "zero-width space in word": RUN.replace("fixture", "fix\u200bture"),
    "word joiner in word": RUN.replace("fixture", "fix\u2060ture"),
    "soft hyphen in word": RUN.replace("fixture", "fix\u00adture"),
}


def _with_figure_discrepancy(docs: dict[str, Any], first: str = "FAKE bars higher in group A") -> None:
    docs["claims"]["discrepancies"] = [{
        "discrepancy_id": "d01", "kind": "within_paper", "claim_ids": [],
        "statements": [
            {"quote": first, "locator": {"section": "Results", "figure_or_table": "Figure 1"}, "read_from_figure": True},
            {"quote": "FAKE bars lower in group A", "locator": {"section": "Results", "figure_or_table": "Figure 2"},
             "read_from_figure": True},
        ],
    }]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize("where", list(COPIES))
def test_nine_words_of_the_paper_in_any_field_are_refused(tmp_path, where, status) -> None:
    path, copy_in = COPIES[where]

    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        copy_in(docs)

    assert len(RUN.split()) == MAX_ANCHOR_WORDS + 1 and RUN in PAPER_TEXT
    assert _refusals(tmp_path, edit, status) == [
        f"{path}: the paper is {status}, which does not permit reuse, so no field holds 9 or more consecutive words of "
        "its text; write this in your own words"
    ]


@pytest.mark.parametrize("status", ["free_to_read_no_reuse", "closed_access"])
@pytest.mark.parametrize("kind", list(INVISIBLE_COPIES))
def test_invisible_format_chars_caught_by_word_runs_and_refused_at_format(tmp_path, kind, status) -> None:
    text = INVISIBLE_COPIES[kind]
    assert word_runs(text, MAX_ANCHOR_WORDS + 1) & word_runs(PAPER_TEXT, MAX_ANCHOR_WORDS + 1, paper=True)

    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _claim(docs, "K152.c01")["notes"] = text

    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    out = check_entry(make_entry(tmp_path, status, edit), text_file)
    assert out["result"] == "refused"
    assert [e["kind"] for e in out["errors"]] == ["FORMAT"]
    assert "disallowed control or format character" in out["errors"][0]["message"]


def test_eight_words_of_the_paper_and_words_in_another_order_pass(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        words = DISEASE_SENTENCE.split()
        _claim(docs, "K152.c01")["notes"] = " ".join(words[:8]) + " FAKE " + " ".join(words[8:])
        _claim(docs, "K152.c02")["notes"] = " ".join(reversed(words))

    assert _refusals(tmp_path, edit) == []


def test_a_statement_read_from_a_figure_in_the_contributors_words_passes(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _with_figure_discrepancy(docs)

    assert _refusals(tmp_path, edit) == []


def test_the_title_and_the_headings_of_the_paper_are_not_its_text(tmp_path) -> None:
    title = "FAKE title of nine or more words about fixture disease A"
    heading = "FAKE heading of nine or more words about fixture donors"
    text = (PAPER_TEXT.replace("# Fixture entry paper", f"# {title}").replace("## Results", f"## {heading}")
            + f"\n{title}.\n")
    assert title in text and heading in text
    text_file = tmp_path / "paper.txt"
    text_file.write_text(text, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        docs["paper"]["title"] = title
        for locator in _locators(docs).values():
            locator["section"] = heading

    assert check_entry(make_entry(tmp_path, "free_to_read_no_reuse", edit), text_file)["result"] == "passed"


def test_a_nine_word_run_crossing_a_paragraph_boundary_passes(tmp_path) -> None:
    text = PAPER_TEXT + "\nAlpha beta gamma delta.\n\nEpsilon zeta eta theta iota.\n"
    text_file = tmp_path / "paper.txt"
    text_file.write_text(text, encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _claim(docs, "K152.c01")["notes"] = "Alpha beta gamma delta Epsilon zeta eta theta iota"

    assert check_entry(make_entry(tmp_path, "free_to_read_no_reuse", edit), text_file)["result"] == "passed"


def test_numbers_and_units_without_trailing_period_are_refused(tmp_path) -> None:
    sentence = "Mean dose 12.4 mg/kg across 40 donors lowered FAKE_GENE_1."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT + f"\n{sentence}\n", encoding="utf-8")

    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        _claim(docs, "K152.c01")["notes"] = sentence[:-1]

    out = check_entry(make_entry(tmp_path, "free_to_read_no_reuse", edit), text_file)
    assert out["result"] == "refused" and out["errors"][0]["message"].startswith("claims.yaml: $.claims[0].notes:")


@pytest.mark.parametrize("where, edit_extra", [
    ("locator", lambda d: _locators(d)["K152.c01"].update(part1="extra")),
    ("provenance", lambda d: d["paper"]["provenance"].update(part1="extra")),
    ("data_availability", lambda d: d["experiments"]["experiments"][0]["data_availability"].update(part1="extra")),
])
def test_extra_keys_on_locator_provenance_and_data_availability_are_refused(tmp_path, where, edit_extra) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        edit_extra(docs)

    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    out = check_entry(make_entry(tmp_path, "free_to_read_no_reuse", edit), text_file)
    assert out["result"] == "refused" and out["errors"][0]["kind"] == "FORMAT"


def test_citations_are_refused_in_non_reuse_entries(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        _hashed(docs)
        docs["claims"]["citations"] = [{"a": "short"}]

    assert _refusals(tmp_path, edit) == [
        "citations: the paper is free_to_read_no_reuse, which does not permit reuse, so citations, which may hold "
        "copied text, must be empty"
    ]


def test_rebuilding_a_sentence_across_fields_or_distinct_anchors_is_refused(tmp_path) -> None:
    s1 = "FAKE_GENE_10 alpha beta gamma delta epsilon zeta eta."
    s2 = "FAKE_GENE_10 alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu."
    text_file = tmp_path / "paper.txt"
    text_file.write_text(f"## Results\n{s1} {s2}\n" + PAPER_TEXT, encoding="utf-8")

    def two_notes(docs: dict[str, Any]) -> None:
        _hashed(docs)
        words = s2[:-1].split()
        _claim(docs, "K152.c01")["notes"] = " ".join(words[:7])
        _claim(docs, "K152.c02")["notes"] = " ".join(words[7:])

    out_notes = check_entry(make_entry(tmp_path / "notes", "free_to_read_no_reuse", two_notes), text_file)
    assert out_notes["result"] == "refused"

    def two_anchors(docs: dict[str, Any]) -> None:
        _hashed(docs)
        words = s2[:-1].split()
        loc1 = sentence_locator(s1, text_file.read_text(encoding="utf-8"))
        loc2 = sentence_locator(s2, text_file.read_text(encoding="utf-8"))
        assert loc1 and loc2
        _locators(docs)["K152.c01"].update(sentence_sha256=loc1["sentence_sha256"], short_anchor=" ".join(words[:7]))
        _locators(docs)["K152.c02"].update(sentence_sha256=loc2["sentence_sha256"], short_anchor=" ".join(words[7:]))

    out_anchors = check_entry(make_entry(tmp_path / "anchors", "free_to_read_no_reuse", two_anchors), text_file)
    assert out_anchors["result"] == "refused"

    def honest_two_hashes(docs: dict[str, Any]) -> None:
        _hashed(docs)
        loc1 = sentence_locator(s1, text_file.read_text(encoding="utf-8"))
        loc2 = sentence_locator(s2, text_file.read_text(encoding="utf-8"))
        assert loc1 and loc2
        _locators(docs)["K152.c01"].update(loc1)
        _locators(docs)["K152.c02"].update(loc2)

    out_honest = check_entry(make_entry(tmp_path / "honest", "free_to_read_no_reuse", honest_two_hashes), text_file)
    assert out_honest["result"] == "passed"


def test_an_open_access_entry_may_hold_the_papers_words_in_any_field(tmp_path) -> None:
    def edit(docs: dict[str, Any]) -> None:
        docs["paper"]["license"] = "CC-BY-4.0"
        for cid, locator in _locators(docs).items():
            locator["quote"] = SENTENCES[cid]
        _claim(docs, "K152.c01")["notes"] = RUN

    assert _refusals(tmp_path, edit, "open_access_reuse") == []


# sentence-locator: the PMCID, the size of the input, short words, the cache

def test_the_locator_refuses_a_bad_pmcid_and_an_oversized_sentence(monkeypatch, capsys, tmp_path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(SENTENCES["K152.c05"].encode()), encoding="ascii"))
    assert cli.main(["sentence-locator", "NOT_A_PMCID", "--text", str(text_file)]) == 2
    out = capsys.readouterr()
    assert out.out == "" and "not a PMCID" in out.err
    code, out, err = _locate(monkeypatch, capsys, b"A" * (MAX_ENTRY_FILE_BYTES + 1), "--text", str(text_file))
    assert code == 2 and out == "" and "larger than" in err


def test_a_short_word_of_the_text_is_said_to_be_in_it(monkeypatch, capsys, tmp_path) -> None:
    text_file = tmp_path / "paper.txt"
    text_file.write_text(PAPER_TEXT, encoding="utf-8")
    code, out, err = _locate(monkeypatch, capsys, "FAKE_GENE_3", "--text", str(text_file))
    assert code == 1 and out == "" and "are in the text but are not one sentence of it" in err


def test_the_locator_keeps_the_text_in_the_cache_folder(monkeypatch, capsys, tmp_path) -> None:
    urls: list[str] = []

    def serve(url: str) -> bytes:
        urls.append(url)
        return _article()

    monkeypatch.setattr(paper_text, "_http_get", serve)
    monkeypatch.setenv(paper_text.CACHE_ENV, str(tmp_path / "cache"))
    first = _locate(monkeypatch, capsys, SENTENCES["K152.c05"])
    assert first[0] == 0 and _locate(monkeypatch, capsys, SENTENCES["K152.c05"]) == first
    assert len(urls) == 1 and (tmp_path / "cache" / f"{PMCID}.txt").is_file()
