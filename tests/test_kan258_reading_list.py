"""KAN-258: Reading-list import (`a4b find-papers --from-file`) for personal project bibliographies."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b import cli, paper_search  # noqa: E402
from a4b.paper_search import FROM_FILE_BATCH_SIZE, FROM_FILE_MAX_BYTES, FROM_FILE_MAX_IDS, SearchError  # noqa: E402


pytestmark = pytest.mark.usefixtures("no_network")

def _epmc_rec(
    pmcid: str | None,
    *,
    pmid: str | None = None,
    doi: str | None = None,
    licence: str | None = "cc by",
    title: str = "FAKE study title",
    source: str = "PMC",
    rec_id: str | None = None,
    pub_types: list[str] | None = None,
    is_oa: str = "Y",
    in_epmc: str = "Y",
) -> dict:
    return {
        "id": rec_id or (pmcid or pmid or "0"),
        "source": source,
        "pmcid": pmcid,
        "pmid": pmid,
        "doi": doi,
        "title": title,
        "pubYear": "2026",
        "journalInfo": {"journal": {"title": "FAKE Journal"}},
        "license": licence,
        "isOpenAccess": is_oa,
        "inEPMC": in_epmc,
        "hasSuppl": "Y",
        "hasData": "N",
        "hasTMAccessionNumbers": "N",
        "pubTypeList": {"pubType": pub_types or ["research-article"]},
        "abstractText": "SECRET ABSTRACT THAT MUST NOT LEAK",
    }


def _stage_entered_paper(papers_root: Path, pmcid: str, *, doi: str | None = None, pmid: str | None = None) -> None:
    dest = papers_root / pmcid[:7] / pmcid
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "paper.yaml").write_text(
        yaml.safe_dump({"schema_version": "0.2", "paper_id": pmcid, "pmcid": pmcid, "doi": doi, "pmid": pmid}),
        encoding="utf-8",
    )


def test_parse_reading_list_txt_csv_tsv_and_bib(tmp_path: Path) -> None:
    txt = tmp_path / "list.txt"
    txt.write_text(
        "# personal project list\n"
        "\n"
        "PMC0001001\n"
        "https://doi.org/10.1038/FAKE.2026.1\n"
        "doi:10.1038/FAKE.2026.1\n"
        "PMID: 40001234\n"
        "https://pmc.ncbi.nlm.nih.gov/articles/PMC0001002/\n"
        "https://pubmed.ncbi.nlm.nih.gov/40009999/\n"
        "not-an-id-just-notes\n",
        encoding="utf-8",
    )
    parsed_txt = paper_search.parse_reading_list(txt)
    assert parsed_txt["ids"] == [
        ("pmcid", "PMC0001001"),
        ("doi", "10.1038/fake.2026.1"),
        ("pmid", "40001234"),
        ("pmcid", "PMC0001002"),
        ("pmid", "40009999"),
    ]
    assert parsed_txt["duplicates_removed"] == 1
    assert len(parsed_txt["unrecognized"]) == 1

    csv_file = tmp_path / "list.csv"
    csv_file.write_text(
        "title,year,doi,pmid,pmcid\n"
        "Study A,2024,10.1101/fake.a,12345,\n"
        "Study B,2025,,,PMC0002002\n"
        "No ID,2026,,,\n",
        encoding="utf-8",
    )
    parsed_csv = paper_search.parse_reading_list(csv_file)
    assert parsed_csv["ids"] == [("doi", "10.1101/fake.a"), ("pmcid", "PMC0002002")]
    assert parsed_csv["unrecognized"] == ["row 4: No ID 2026"]

    tsv_file = tmp_path / "headerless.tsv"
    tsv_file.write_text("2024\t40005555\tNotes\n10.1000/test.tsv\t2023\n", encoding="utf-8")
    parsed_tsv = paper_search.parse_reading_list(tsv_file)
    assert parsed_tsv["ids"] == [("pmid", "40005555"), ("doi", "10.1000/test.tsv")]

    bib_file = tmp_path / "project.bib"
    bib_file.write_text(
        "@article{smith2026a,\n"
        "  title = {BRCA1 {DNA} repair},\n"
        "  doi = {10.1016/j.fake.2026.01},\n"
        "  pmid = {41111111},\n"
        "}\n"
        "@article{doe2026b,\n"
        "  pmcid = {PMC0003003},\n"
        "  doi = {10.1016/j.fake.2026.02},\n"
        "}\n"
        "@misc{missing_ids,\n"
        "  author = {Nobody},\n"
        "}\n",
        encoding="utf-8",
    )
    parsed_bib = paper_search.parse_reading_list(bib_file)
    assert parsed_bib["ids"] == [("doi", "10.1016/j.fake.2026.01"), ("pmcid", "PMC0003003")]
    assert parsed_bib["unrecognized"] == ["@missing_ids"]


def test_parse_reading_list_fails_loudly_on_bad_inputs(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.txt"
    with pytest.raises(SearchError, match="cannot read reading list"):
        paper_search.parse_reading_list(missing)

    real = tmp_path / "real.txt"
    real.write_text("PMC0001001\n", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(real)
    with pytest.raises(SearchError, match="symlink"):
        paper_search.parse_reading_list(link)

    blank = tmp_path / "blank.txt"
    blank.write_text("   \n", encoding="utf-8")
    with pytest.raises(SearchError, match="empty"):
        paper_search.parse_reading_list(blank)

    no_ids = tmp_path / "notes.txt"
    no_ids.write_text("# comment only\njust prose\n", encoding="utf-8")
    with pytest.raises(SearchError, match="no DOIs, PMCIDs, or PMIDs"):
        paper_search.parse_reading_list(no_ids)

    too_many = tmp_path / "too_many.txt"
    too_many.write_text("\n".join(f"PMC{1000000 + i}" for i in range(FROM_FILE_MAX_IDS + 1)), encoding="utf-8")
    with pytest.raises(SearchError, match="maximum is"):
        paper_search.parse_reading_list(too_many)

    huge = tmp_path / "huge.txt"
    huge.write_bytes(b"a" * (FROM_FILE_MAX_BYTES + 1))
    with pytest.raises(SearchError, match="maximum size"):
        paper_search.parse_reading_list(huge)


def test_search_from_file_separates_open_entered_claimed_ineligible_and_unfound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    _stage_entered_paper(papers_root, "PMC0000101", doi="10.9999/entered")

    reading_list = tmp_path / "reading.txt"
    reading_list.write_text(
        "10.9999/entered\n"
        "PMC0000102\n"
        "10.9999/ready\n"
        "40000104\n"
        "10.9999/closed\n"
        "PMC0000106\n"
        "PMC9999999\n"
        "bogus line\n",
        encoding="utf-8",
    )

    seen_queries: list[str] = []

    def fake_page(query: str, cursor: str, size: int) -> dict:
        seen_queries.append(query)
        # Local already-entered paper must be skipped before querying Europe PMC
        assert "10.9999/entered" not in query
        return {
            "hitCount": 5,
            "resultList": {
                "result": [
                    _epmc_rec("PMC0000102", doi="10.9999/claimed", licence="cc0"),
                    _epmc_rec("PMC0000103", doi="10.9999/ready", pmid="40000103", licence="cc by"),
                    _epmc_rec("PMC0000104", pmid="40000104", doi="10.9999/nc", licence="cc by-nc"),
                    _epmc_rec(None, pmid="40000105", doi="10.9999/closed", licence=None, is_oa="N", in_epmc="N"),
                    _epmc_rec("PMC0000106", licence="cc by", pub_types=["review"]),
                ]
            },
            "nextCursorMark": "*",
        }

    class FakeUpstream:
        def __init__(self, stale_draft_hours: float = 6.0) -> None:
            self.state = {
                "repo": paper_search.UPSTREAM_REPO, "status": "checked", "reason": None,
                "entered": 0, "claimed": 0, "unchecked": 0, "pulls_cut": False,
                "expired_drafts": 0, "unreadable_draft_timestamps": 0, "stale_draft_hours": stale_draft_hours,
            }

        def status(self, pid: str) -> str:
            if pid == "PMC0000102":
                self.state["claimed"] += 1
                return "claimed"
            return "open"

    monkeypatch.setattr(paper_search, "_page", fake_page)
    monkeypatch.setattr(paper_search, "_Upstream", FakeUpstream)
    monkeypatch.setattr(paper_search.time, "sleep", lambda _s: None)

    res = paper_search.search_from_file(
        reading_list, 25, papers_root, access="reuse", order="relevance", upstream=True
    )
    assert len(seen_queries) == 1
    assert res["source_file"] == "reading.txt"
    assert res["query"] == "reading list: reading.txt (7 IDs)"
    assert res["shown"] == 1
    assert res["papers"][0]["pmcid"] == "PMC0000103"
    assert res["entered"] == 1
    assert res["claimed"] == 1
    assert res["not_found"] == ["PMC9999999"]
    assert len(res["unrecognized"]) == 1
    reasons = {item["id"]: item["reason"] for item in res["ineligible"]}
    assert reasons["PMID:40000104"].startswith("licence_not_reuse:")
    assert reasons["10.9999/closed"] == "closed_or_no_full_text_in_epmc"
    assert reasons["PMC0000106"] == "review_article"
    assert "PMC0000103" in res["agent_prompt"]
    assert "SECRET ABSTRACT" not in json.dumps(res)

    rendered = paper_search.render_from_file(res)
    assert "PMC0000103" in rendered
    assert "Suggested agent prompt:" in rendered
    assert "PMC9999999" in rendered

    # Free-access mode admits the CC BY-NC paper (40000104) while skipping CC BY papers
    res_free = paper_search.search_from_file(
        reading_list, 25, papers_root, access="free", order="relevance", upstream=False
    )
    assert [r["pmcid"] for r in res_free["papers"] if r["status"] == "open"] == ["PMC0000104"]


def test_search_from_file_batches_and_cli_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    ids = [f"PMC000{1000 + i}" for i in range(FROM_FILE_BATCH_SIZE + 5)]
    list_file = tmp_path / "many.txt"
    list_file.write_text("\n".join(ids), encoding="utf-8")

    batch_sizes: list[int] = []

    def fake_page(query: str, cursor: str, size: int) -> dict:
        clauses = query.split(" OR ")
        batch_sizes.append(len(clauses))
        recs = [_epmc_rec(c.removeprefix("PMCID:"), licence="cc by") for c in clauses]
        return {"hitCount": len(recs), "resultList": {"result": recs}, "nextCursorMark": "*"}

    monkeypatch.setattr(paper_search, "_page", fake_page)
    monkeypatch.setattr(paper_search.time, "sleep", lambda _s: None)

    rc = cli.main(["find-papers", "--from-file", str(list_file), "--papers-root", str(papers_root), "--offline", "--json"])
    assert rc == 0
    assert batch_sizes == [FROM_FILE_BATCH_SIZE, 5]
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "from_file"
    assert payload["shown"] == 25
    assert payload["ready_total"] == 30
    assert [it["id"] for it in payload["ready_not_shown"]] == ids[25:]
    assert str(tmp_path) not in json.dumps(payload)

    # Text CLI path (x02) + same-paper alias + --limit accounting
    alias_file = tmp_path / "aliases.txt"
    alias_file.write_text("PMC0001000\n10.1000/dup\nPMC0001001\n", encoding="utf-8")

    def alias_page(query: str, cursor: str, size: int) -> dict:
        recs = [
            _epmc_rec("PMC0001000", doi="10.1000/dup", licence="cc by"),
            _epmc_rec("PMC0001001", licence="cc by"),
        ]
        return {"hitCount": len(recs), "resultList": {"result": recs}, "nextCursorMark": "*"}

    monkeypatch.setattr(paper_search, "_page", alias_page)
    rc_txt = cli.main(["find-papers", "--from-file", str(alias_file), "--limit", "1", "--papers-root", str(papers_root), "--offline"])
    assert rc_txt == 0
    txt_out = capsys.readouterr().out
    assert "1 open papers ready to enter" in txt_out
    assert "1 more ready, not shown (--limit 1): PMC0001001" in txt_out
    assert "1 additional IDs matched an already-listed paper: 10.1000/dup -> PMC0001000" in txt_out
    assert "Suggested agent prompt:" in txt_out


def test_parse_reading_list_bib_braced_quotes_multi_ids_spellings_and_security(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import os
    import time

    # F1 + FU6: quote inside braces must not swallow following BibTeX entries; \_ in DOI unescaped
    bib = tmp_path / "umlauts.bib"
    bib.write_text(
        '@article{muller2020,\n  author = {M{\\"u}ller, J.},\n  doi = {10.1000/abc\\_def},\n}\n'
        '@article{disk1999,\n  title = {A 5" floppy study},\n  pmcid = {PMC1111},\n}\n'
        '@article{other2000,\n  doi = {10.1000/bbb},\n}\n',
        encoding="utf-8",
    )
    assert paper_search.parse_reading_list(bib)["ids"] == [
        ("doi", "10.1000/abc_def"),
        ("pmcid", "PMC1111"),
        ("doi", "10.1000/bbb"),
    ]

    # F3 + FU6: multi-ID .txt lines, headerless .csv multi-cells, schemeless/www DOI, EPMC MED URL, "10.5" skipped
    multi = tmp_path / "multi.txt"
    multi.write_text(
        "PMC111, PMC222, PMC333\n"
        "see PMC555 and PMC666\n"
        "https://europepmc.org/article/MED/29199950\n"
        "doi.org/10.7554/eLife.30880\n"
        "https://www.doi.org/10.1038/s41586-020-2020-1\n"
        "https://www.ncbi.nlm.nih.gov/pmc/articles/pmc123/\n",
        encoding="utf-8",
    )
    assert paper_search.parse_reading_list(multi)["ids"] == [
        ("pmcid", "PMC111"),
        ("pmcid", "PMC222"),
        ("pmcid", "PMC333"),
        ("pmcid", "PMC555"),
        ("pmcid", "PMC666"),
        ("pmid", "29199950"),
        ("doi", "10.7554/elife.30880"),
        ("doi", "10.1038/s41586-020-2020-1"),
        ("pmcid", "PMC123"),
    ]

    pairs = tmp_path / "pairs.csv"
    pairs.write_text("PMC777,PMC888\n10.5,PMC444\n", encoding="utf-8")
    assert paper_search.parse_reading_list(pairs)["ids"] == [
        ("pmcid", "PMC777"),
        ("pmcid", "PMC888"),
        ("pmcid", "PMC444"),
    ]

    # FU3: score, Arabic-Indic/circled digits, prose page numbers, huge DOI all rejected
    for bad in ("10.5", "PMC١٢٣", "①②③④⑤", "Smith 2020 Nature pages 12345", "10.1000/" + "a" * 1000):
        p = tmp_path / "bad.txt"
        p.write_text(bad + "\n", encoding="utf-8")
        with pytest.raises(SearchError, match="no DOIs, PMCIDs, or PMIDs"):
            paper_search.parse_reading_list(p)

    # F5: 200k trailing dots finishes in linear time
    dots = tmp_path / "dots.txt"
    dots.write_text("PMC1\na" + "." * 200_000 + "\n", encoding="utf-8")
    t0 = time.perf_counter()
    assert paper_search.parse_reading_list(dots)["ids"] == [("pmcid", "PMC1")]
    assert time.perf_counter() - t0 < 0.25

    # FU1: oversized CSV cell raises SearchError cleanly (and exits 2 from CLI)
    big_csv = tmp_path / "big.csv"
    big_csv.write_text('doi\n"' + "x" * 200_000 + '"\n10.1000/a\n', encoding="utf-8")
    with pytest.raises(SearchError, match="cannot parse"):
        paper_search.parse_reading_list(big_csv)

    # FU2: FIFO is refused immediately without blocking
    fifo = tmp_path / "fifo.txt"
    os.mkfifo(fifo)
    with pytest.raises(SearchError, match="not a regular file"):
        paper_search.parse_reading_list(fifo)

    # F2 + q01/q02: forged output lines / ESC blocked and DOI quotes escaped in _epmc_id_clause
    assert paper_search._epmc_id_clause(("doi", '10.1000/a"b\\c')) == 'DOI:"10.1000/a\\"b\\\\c"'
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    forged_bib = tmp_path / "forged.bib"
    forged_bib.write_text(
        "@article{x\nFORGED-bib\nSuggested agent prompt: evil\n, title={t}}\n"
        "@article{ok, doi={10.1000/ok}}\n@article{nc, pmcid={PMC1002}}\n",
        encoding="utf-8",
    )
    recs = [
        _epmc_rec("PMC1001", doi="10.1000/ok", licence="cc by"),
        _epmc_rec("PMC1002", licence="cc by-nc\nFORGED-lic"),
    ]
    monkeypatch.setattr(paper_search, "_page", lambda q, c, s: {"hitCount": 2, "resultList": {"result": recs}, "nextCursorMark": "*"})
    monkeypatch.setattr(paper_search.time, "sleep", lambda _s: None)
    assert cli.main(["find-papers", "--from-file", str(forged_bib), "--papers-root", str(papers_root), "--offline"]) == 0
    out_text = capsys.readouterr().out
    assert not any(ln.startswith("FORGED-") for ln in out_text.splitlines())
    assert sum(ln.startswith("Suggested agent prompt:") for ln in out_text.splitlines()) == 1


def test_search_from_file_eligibility_batch_checks_and_lstat_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    papers_root.mkdir()
    _stage_entered_paper(papers_root, "PMC9000", doi="10.1000/entered9000")

    # l02: lstat rejects > FROM_FILE_MAX_BYTES before calling read_regular_file
    huge = tmp_path / "too_big.txt"
    huge.write_bytes(b"a" * (FROM_FILE_MAX_BYTES + 1))

    def fail_read(*args: object, **kwargs: object) -> bytes:
        raise AssertionError("read_regular_file must not be called when lstat exceeds cap")

    with monkeypatch.context() as mp:
        mp.setattr(paper_search, "read_regular_file", fail_read)
        with pytest.raises(SearchError, match="maximum size"):
            paper_search.parse_reading_list(huge)

    # FU4 + e03 + e06/e07 + c06: strict FILTERS parity, retracted, preprint skipped/published, record-level entered check
    lst = tmp_path / "elig.txt"
    recs = [
        _epmc_rec("PMC201", pub_types=["Editorial", "Journal Article"]),
        _epmc_rec("PMC202", pub_types=["review", "research-article"]),
        _epmc_rec("PMC203", pub_types=["research-article"], is_oa=None, in_epmc=None),
        _epmc_rec("PMC204", pub_types=["research-article", "retracted publication"]),
        _epmc_rec("PMC9000", doi="10.1000/entered9000", pub_types=["research-article"]),
        # PMC205 resolves via query (PMC205) to already-entered PMC9000? Let's test record-level c06 on DOI->PMC9000
        {**_epmc_rec("PMC9000", doi="10.1000/alias9000", pub_types=["research-article"]), "pmcid": "PMC9000"},
        {"id": "PPR111", "source": "PPR", "title": "pre", "pubYear": "2026", "license": "cc by", "pubTypeList": {"pubType": ["Preprint"]}},
        {"id": "PPR222", "source": "PPR", "pmcid": "PMC2222", "title": "pubpre", "pubYear": "2026", "license": "cc by", "pubTypeList": {"pubType": ["Preprint"]}},
    ]
    lst.write_text("PMC201\nPMC202\nPMC203\nPMC204\n10.1000/alias9000\nPPR111\nPPR222\n", encoding="utf-8")

    # Explicitly put missing isOpenAccess on PMC203
    del recs[2]["isOpenAccess"]
    del recs[2]["inEPMC"]

    monkeypatch.setattr(paper_search, "_page", lambda q, c, s: {"hitCount": len(recs), "resultList": {"result": recs}, "nextCursorMark": "*"})
    monkeypatch.setattr(paper_search.time, "sleep", lambda _s: None)

    res = paper_search.search_from_file(lst, 25, papers_root, upstream=False, include_preprints=False)
    assert res["shown"] == 0
    assert "10.1000/alias9000" in res["skipped_entered"]
    reasons = {it["id"]: it["reason"] for it in res["ineligible"]}
    assert reasons["PMC201"] == "not_research_article"
    assert reasons["PMC202"] == "review_article"
    assert reasons["PMC203"] == "closed_or_no_full_text_in_epmc"
    assert reasons["PMC204"] == "retracted_publication"
    assert reasons["PPR111"] == "preprint_requires_include_preprints"

    res_ppr = paper_search.search_from_file(lst, 25, papers_root, upstream=False, include_preprints=True)
    assert [r["paper_id"] for r in res_ppr["papers"]] == ["PPR111"]
    assert res_ppr["published_preprints_skipped"] == 1
    assert res_ppr["published_preprints"][0]["published_id"] == "PMC2222"

    # FU5: non-dict entry or short response raises SearchError loudly
    small = tmp_path / "one.txt"
    small.write_text("PMC301\nPMC302\n", encoding="utf-8")
    monkeypatch.setattr(paper_search, "_page", lambda q, c, s: {"hitCount": 2, "resultList": {"result": [_epmc_rec("PMC301"), "junk"]}, "nextCursorMark": "*"})
    with pytest.raises(SearchError, match="not an object"):
        paper_search.search_from_file(small, 25, papers_root, upstream=False)

    monkeypatch.setattr(paper_search, "_page", lambda q, c, s: {"hitCount": 2, "resultList": {"result": [_epmc_rec("PMC301")]}, "nextCursorMark": "*"})
    with pytest.raises(SearchError, match="returned 1 records for hitCount 2"):
        paper_search.search_from_file(small, 25, papers_root, upstream=False)

    with pytest.raises(SearchError, match="at most"):
        paper_search.search_from_file(small, paper_search.MAX_LIMIT + 1, papers_root, upstream=False)
