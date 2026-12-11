"""KAN-199 Stage-1 data_tables tests: --verify-sources binding and reproduce-data cap enforcement."""

from __future__ import annotations

import http.client
import json
from pathlib import Path
import sys
from typing import Any
import urllib.error
import urllib.request

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from a4b.cli import main as cli_main  # noqa: E402
from a4b.data_tables import (  # noqa: E402
    DATA_SCHEMA_VERSION,
    MAX_REPRODUCTION_FILES,
    MAX_SOURCE_XML_BYTES,
    DataTableError,
    SourceVerificationUnavailable,
    check_data_entry,
    fetch_epmc_fulltext_xml,
    ingest_table,
    reproduce_data_entry,
    verify_data_sources,
)

SYNTHETIC_FEATURE_MAP = {f"GENE{i}": f"MGI:{i:07d}" for i in range(1, 20)}
PMCID = "PMC9876543"


pytestmark = pytest.mark.usefixtures("no_network")

def _table_spec(
    *,
    table_id: str = "TableS1_DE",
    kind: str = "pmc_supplement",
    source_uri: str = "https://pmc.ncbi.nlm.nih.gov/articles/instance/9876543/bin/TableS1.tsv",
    supplement_filename: str | None = "TableS1.tsv",
    repository: str | None = None,
    accession: str | None = None,
    listed_in_section: str | None = None,
) -> dict[str, Any]:
    return {
        "table_id": table_id,
        "context_id": "CTX_DEMO",
        "experiment_id": "EXP_DEMO_01",
        "taxon": "NCBITaxon:10090",
        "feature_namespace": "gene_symbol",
        "source": {
            "kind": kind,
            "source_uri": source_uri,
            "supplement_filename": supplement_filename,
            "repository": repository,
            "accession": accession,
            "listed_in_section": listed_in_section,
            "archive_member": None,
            "sheet": None,
            "cell_range": None,
            "encoding": "utf-8",
            "decimal_separator": ".",
        },
        "columns": {
            "feature": "gene",
            "effect_metric": "log2FC",
            "effect_value": "log2FoldChange",
            "se": "lfcSE",
            "p_value": "pvalue",
            "p_adjust": "padj",
            "author_hit_flag": None,
        },
        "row_filters": {
            "drop_blank_feature": True,
            "duplicate_feature_policy": "error",
        },
        "low_mapping_reason": None,
    }


from conftest import build_data_doc, write_data_entry


def _make_data_doc(tables: list[dict[str, Any]], *, paper_id: str = PMCID) -> dict[str, Any]:
    return build_data_doc(tables, paper_id=paper_id)


def _write_paper_dir(tmp_path: Path, tables: list[dict[str, Any]], *, paper_id: str = PMCID) -> Path:
    return write_data_entry(tmp_path / paper_id, tables, paper_id=paper_id).parent


def _epmc_xml(
    pmcid: str = PMCID,
    *,
    media_hrefs: list[str] | None = None,
    inline_hrefs: list[str] | None = None,
    supp_texts: list[str] | None = None,
    body_text: str = "Methods section.",
    ref_text: str = "",
    extra_attr_on_body: dict[str, str] | None = None,
) -> bytes:
    supp_nodes = []
    for i, href in enumerate(media_hrefs or []):
        supp_nodes.append(
            f'<supplementary-material id="s{i}" mimetype="application" mime-subtype="vnd.ms-excel">'
            f'<media xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="{href}"/>'
            f"</supplementary-material>"
        )
    for i, href in enumerate(inline_hrefs or []):
        supp_nodes.append(
            f'<inline-supplementary-material id="is{i}" xmlns:xlink="http://www.w3.org/1999/xlink" xlink:href="{href}"/>'
        )
    for i, txt in enumerate(supp_texts or []):
        supp_nodes.append(f'<supplementary-material id="st{i}"><caption><p>{txt}</p></caption></supplementary-material>')
    ref_block = f"<back><ref-list><ref id='r1'><mixed-citation>{ref_text}</mixed-citation></ref></ref-list></back>" if ref_text else ""
    body_attrs = "".join(f' {k}="{v}"' for k, v in (extra_attr_on_body or {}).items())
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<article>"
        "<front><article-meta>"
        f'<article-id pub-id-type="pmcid">{pmcid}</article-id>'
        "</article-meta></front>"
        f"<body{body_attrs}><sec><p>{body_text}</p>{''.join(supp_nodes)}</sec></body>"
        f"{ref_block}"
        "</article>"
    )
    return xml.encode("utf-8")


# ---------------------------------------------------------------------------
# 1. --verify-sources paper-to-table binding
# ---------------------------------------------------------------------------


def test_verify_sources_pmc_supplement_and_repository_matching(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")

    tbl_supp = ingest_table(
        _table_spec(table_id="T_supp", supplement_filename="TableS1.tsv"),
        tsv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    tbl_inline = ingest_table(
        _table_spec(
            table_id="T_inline",
            source_uri="https://pmc.ncbi.nlm.nih.gov/articles/instance/9876543/bin/InlineS2.tsv",
            supplement_filename="InlineS2.tsv",
        ),
        tsv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    tbl_repo = ingest_table(
        _table_spec(
            table_id="T_repo",
            kind="paper_named_repository",
            source_uri="https://zenodo.org/records/12345/files/TableS1.tsv",
            supplement_filename=None,
            repository="Zenodo",
            accession="https://doi.org/10.5281/zenodo.12345",
            listed_in_section="Data Availability",
        ),
        tsv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    pdir = _write_paper_dir(tmp_path, [tbl_supp, tbl_inline, tbl_repo])

    # Offline default does NOT call source verification
    res_offline = check_data_entry(
        pdir,
        repo_root=REPO_ROOT,
        source_fetcher=lambda _: (_ for _ in ()).throw(AssertionError("should not fetch offline")),
    )
    assert res_offline["passed"] is True
    assert res_offline["sources_checked"] is False
    assert res_offline["not_checked"] is False

    # Exact href basename match in <media> & <inline-supplementary-material> + DOI prefix stripped in body text
    good_xml = _epmc_xml(
        PMCID,
        media_hrefs=["media/TableS1.tsv"],
        inline_hrefs=["InlineS2.tsv"],
        body_text="Processed tables are archived at 10.5281/ZENODO.12345.",
    )
    res_ok = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: good_xml)
    assert res_ok["passed"] is True
    assert res_ok["not_checked"] is False
    assert res_ok["sources_checked"] is True
    assert res_ok["errors"] == []
    assert [r["status"] for r in res_ok["source_checks"]] == ["verified", "verified", "verified"]


def test_verify_sources_rejects_missing_supplement_accession_and_pmcid_mismatch(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")

    tbl_supp = ingest_table(
        _table_spec(table_id="T_supp", supplement_filename="MissingTable.xlsx"),
        tsv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    tbl_repo = ingest_table(
        _table_spec(
            table_id="T_repo",
            kind="paper_named_repository",
            source_uri="https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc=GSE99999",
            supplement_filename=None,
            repository="GEO",
            accession="GSE99999",
            listed_in_section="Data Availability",
        ),
        tsv_path,
        feature_map=SYNTHETIC_FEATURE_MAP,
    )
    pdir = _write_paper_dir(tmp_path, [tbl_supp, tbl_repo])

    # Putting target strings ONLY in <ref-list> or body without <media xlink:href> fails
    xml_missing = _epmc_xml(
        PMCID,
        media_hrefs=["OtherFile.xlsx"],
        body_text="No accession here; MissingTable.xlsx is only mentioned in body.",
        ref_text="GSE99999",
    )
    res_miss = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: xml_missing)
    assert res_miss["passed"] is False
    assert res_miss["not_checked"] is False
    assert any("MissingTable.xlsx" in e for e in res_miss["errors"])
    assert any("GSE99999" in e for e in res_miss["errors"])

    # Wrong PMCID in XML fails identity check
    xml_wrong_id = _epmc_xml("PMC1111111", media_hrefs=["MissingTable.xlsx"], body_text="GSE99999")
    res_id = check_data_entry(pdir, repo_root=REPO_ROOT, verify_sources=True, source_fetcher=lambda _: xml_wrong_id)
    assert res_id["passed"] is False
    assert res_id["not_checked"] is False
    assert any("does not match data.yaml paper_id" in e for e in res_id["errors"])


def test_verify_sources_pass_b_boundary_and_xml_hardening_adversarial_cases(tmp_path: Path) -> None:
    """Pass B adversarial cases: no substring leaks, exact href basename, full-buffer ENTITY, UTF-16 BOM, unknown kind."""
    def _doc(tables: list[dict[str, Any]]) -> dict[str, Any]:
        return _make_data_doc(tables)

    # 1. GSE1 must NOT match GSE100; 10.5281/zenodo.123 must NOT match 10.5281/zenodo.1234567;
    #    attribute noise id="GSE777" must NOT match; accession "1" rejected as too short
    xml_adv = _epmc_xml(
        PMCID,
        media_hrefs=["mmc10.xlsx", "mmc1.pdf", "nihms12345-1.xlsx"],
        body_text="We deposited data in GSE100 and https://doi.org/10.5281/zenodo.1234567.",
        ref_text="GSE555 and 10.5281/zenodo.555",
        extra_attr_on_body={"id": "GSE777"},
    )
    for bad_acc in ("GSE1", "10.5281/zenodo.123", "https://doi.org/10.5281/zenodo.123", "GSE555", "GSE777", "1", "A"):
        res = verify_data_sources(
            _doc([{"table_id": "T1", "source": {"kind": "paper_named_repository", "accession": bad_acc}}]),
            source_fetcher=lambda _: xml_adv,
        )
        assert res["passed"] is False, f"accession {bad_acc!r} falsely matched"

    # 2. Supplement filename "a", "mmc1", "1.xlsx", "MMC10.XLSX" (wrong case), "sub/mmc10.xlsx", "../mmc10.xlsx" must fail
    for bad_fn in ("a", "mmc1", "1.xlsx", "MMC10.XLSX", "sub/mmc10.xlsx", "../mmc10.xlsx"):
        res = verify_data_sources(
            _doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": bad_fn}}]),
            source_fetcher=lambda _: xml_adv,
        )
        assert res["passed"] is False, f"supplement_filename {bad_fn!r} falsely matched"

    # 3. Unknown source.kind fails loudly and records table_results
    res_unk = verify_data_sources(
        _doc([{"table_id": "T1", "source": {"kind": "shared_resource", "accession": "GSE100"}}]),
        source_fetcher=lambda _: xml_adv,
    )
    assert res_unk["passed"] is False
    assert res_unk["table_results"] == [
        {
            "table_id": "T1",
            "kind": "shared_resource",
            "status": "failed",
            "detail": "table T1: unsupported source.kind 'shared_resource' for source verification",
        }
    ]

    # 4. UTF-16 BOM hiding <!ENTITY> is refused
    utf16_payload = "<!DOCTYPE a [<!ENTITY x 'y'>]><article/>".encode("utf-16")
    res_u16 = verify_data_sources(
        _doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
        source_fetcher=lambda _: utf16_payload,
    )
    assert res_u16["passed"] is False
    assert any("UTF-16/UTF-32 BOM" in e for e in res_u16["errors"])

    # 5. <!ENTITY> placed after >64 KB of XML comments is STILL refused
    padded_entity = (b"<!-- " + (b"x" * 70_000) + b" -->\n<!DOCTYPE a [<!ENTITY x 'y'>]><article/>")
    res_pad = verify_data_sources(
        _doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
        source_fetcher=lambda _: padded_entity,
    )
    assert res_pad["passed"] is False
    assert any("DOCTYPE/ENTITY" in e for e in res_pad["errors"])

    # 6. HTTP 302 redirect -> not_checked=True; HTTP 404 -> explicit open-access subset message; FileNotFoundError -> propagates
    err_302 = urllib.error.HTTPError("https://www.ebi.ac.uk/x", 302, "Found", {}, None)  # type: ignore[arg-type]
    res_302 = verify_data_sources(
        _doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
        source_fetcher=lambda _: (_ for _ in ()).throw(err_302),
    )
    assert res_302["not_checked"] is True and "unexpected redirect" in res_302["reason"]

    err_404 = urllib.error.HTTPError("https://www.ebi.ac.uk/x", 404, "Not Found", {}, None)  # type: ignore[arg-type]
    res_404 = verify_data_sources(
        _doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
        source_fetcher=lambda _: (_ for _ in ()).throw(err_404),
    )
    assert res_404["passed"] is False and res_404["not_checked"] is False
    assert any("open-access fullTextXML subset" in e for e in res_404["errors"])

    with pytest.raises(FileNotFoundError):
        verify_data_sources(
            _doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
            source_fetcher=lambda _: (_ for _ in ()).throw(FileNotFoundError("missing fixture")),
        )


def test_verify_sources_cli_exit_codes_and_transient_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")
    tbl = ingest_table(_table_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = _write_paper_dir(tmp_path, [tbl])

    # Human text mode (no --json) prints RESULT line
    rc_human = cli_main(["check-data", str(pdir)])
    human_out = capsys.readouterr().out
    assert rc_human == 0
    assert human_out.strip().endswith("RESULT: passed")

    # 1. Transient unavailability (503 / Timeout / URLError / SourceVerificationUnavailable) -> exit 2, not_checked=True
    for exc in (
        SourceVerificationUnavailable("down"),
        TimeoutError("timed out"),
        urllib.error.URLError("dns error"),
        urllib.error.HTTPError("https://www.ebi.ac.uk/x", 503, "Service Unavailable", {}, None),  # type: ignore[arg-type]
        http.client.RemoteDisconnected("closed"),
    ):
        monkeypatch.setattr("a4b.data_tables.fetch_epmc_fulltext_xml", lambda *a, _e=exc, **kw: (_ for _ in ()).throw(_e))
        rc = cli_main(["check-data", str(pdir), "--verify-sources", "--json"])
        out = json.loads(capsys.readouterr().out)
        assert rc == 2
        assert out["not_checked"] is True
        assert out["passed"] is False

    # 2. HTTP 404 -> exit 1, not_checked=False
    err_404 = urllib.error.HTTPError("https://www.ebi.ac.uk/x", 404, "Not Found", {}, None)  # type: ignore[arg-type]
    monkeypatch.setattr("a4b.data_tables.fetch_epmc_fulltext_xml", lambda *a, **kw: (_ for _ in ()).throw(err_404))
    rc_404 = cli_main(["check-data", str(pdir), "--verify-sources", "--json"])
    out_404 = json.loads(capsys.readouterr().out)
    assert rc_404 == 1
    assert out_404["not_checked"] is False
    assert out_404["passed"] is False

    # 3. Matching XML via CLI -> exit 0
    monkeypatch.setattr(
        "a4b.data_tables.fetch_epmc_fulltext_xml",
        lambda *a, **kw: _epmc_xml(PMCID, media_hrefs=["TableS1.tsv"]),
    )
    rc_ok = cli_main(["check-data", str(pdir), "--verify-sources", "--json"])
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["passed"] is True
    assert out_ok["sources_checked"] is True


def test_fetch_epmc_fulltext_xml_safety_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_urls: list[str] = []
    seen_timeouts: list[float | None] = []
    captured_handlers: list[Any] = []
    real_build_opener = urllib.request.build_opener

    def fake_build_opener(*handlers: Any) -> Any:
        captured_handlers.extend(handlers)
        opener = real_build_opener(*handlers)

        def fake_open(req: urllib.request.Request, timeout: float | None = None) -> Any:
            seen_urls.append(req.full_url)
            seen_timeouts.append(timeout)

            class _Resp:
                def __init__(self) -> None:
                    self._chunks = [b"<article/>", b""]

                def read(self, n: int = -1) -> bytes:
                    return self._chunks.pop(0) if self._chunks else b""

                def __enter__(self) -> "_Resp":
                    return self

                def __exit__(self, *a: Any) -> bool:
                    return False

            return _Resp()

        opener.open = fake_open  # type: ignore[method-assign]
        return opener

    monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)
    body = fetch_epmc_fulltext_xml(PMCID)
    assert body == b"<article/>"
    assert seen_urls == [f"https://www.ebi.ac.uk/europepmc/webservices/rest/{PMCID}/fullTextXML"]
    assert seen_timeouts == [45.0]
    # Redirects disabled by _NoRedirect
    req = urllib.request.Request(seen_urls[0])
    assert captured_handlers[-1].redirect_request(req, None, 302, "Found", {}, "https://evil.example/") is None

    # Oversized XML (> 4 MB) refused cleanly
    res_big = verify_data_sources(
        _make_data_doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
        source_fetcher=lambda _: b"x" * (MAX_SOURCE_XML_BYTES + 1),
    )
    assert res_big["passed"] is False
    assert res_big["not_checked"] is False
    assert any("hard cap" in e for e in res_big["errors"])

    # XML ENTITY declaration refused
    res_ent = verify_data_sources(
        _make_data_doc([{"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "a.tsv"}}]),
        source_fetcher=lambda _: b"<!DOCTYPE a [<!ENTITY x 'y'>]><a/>",
    )
    assert res_ent["passed"] is False
    assert any("ENTITY" in e for e in res_ent["errors"])


# ---------------------------------------------------------------------------
# 2. reproduce_data_entry MAX_REPRODUCTION_FILES & case-collision guards
# ---------------------------------------------------------------------------


def test_reproduce_data_entry_refuses_fourth_receipt_before_writing(tmp_path: Path) -> None:
    tsv_path = tmp_path / "TableS1.tsv"
    tsv_path.write_text("gene\tlog2FoldChange\tlfcSE\tpvalue\tpadj\nGENE1\t1.5\t0.2\t1e-5\t1e-4\n", encoding="utf-8")
    tbl = ingest_table(_table_spec(), tsv_path, feature_map=SYNTHETIC_FEATURE_MAP)
    pdir = _write_paper_dir(tmp_path, [tbl])

    for i, login in enumerate(("repro-1", "repro-2", "repro-3"), start=3001):
        _, out_path = reproduce_data_entry(
            pdir,
            contributor=login,
            contributor_id=i,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
            repo_root=REPO_ROOT,
        )
        assert out_path is not None and out_path.is_file()

    assert len(list((pdir / "reproductions").glob("*.yaml"))) == MAX_REPRODUCTION_FILES

    # Updating an existing reproducer when at cap 3 is permitted
    _, updated_path = reproduce_data_entry(
        pdir,
        contributor="repro-2",
        contributor_id=3002,
        table_files={"TableS1_DE": tsv_path},
        feature_map=SYNTHETIC_FEATURE_MAP,
        repo_root=REPO_ROOT,
    )
    assert updated_path == pdir / "reproductions" / "repro-2.yaml"

    # Writing a 4th distinct reproducer raises DataTableError and does NOT write file
    with pytest.raises(DataTableError, match="reaching cap of 3"):
        reproduce_data_entry(
            pdir,
            contributor="repro-4",
            contributor_id=3004,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
            repo_root=REPO_ROOT,
        )
    assert not (pdir / "reproductions" / "repro-4.yaml").exists()

    # Symlink at out_path is refused before writing
    (pdir / "reproductions" / "repro-3.yaml").unlink()
    sym_target = tmp_path / "outside.yaml"
    sym_target.write_text("untouched\n", encoding="utf-8")
    (pdir / "reproductions" / "repro-4.yaml").symlink_to(sym_target)
    with pytest.raises(DataTableError, match="symlink"):
        reproduce_data_entry(
            pdir,
            contributor="repro-4",
            contributor_id=3004,
            table_files={"TableS1_DE": tsv_path},
            feature_map=SYNTHETIC_FEATURE_MAP,
            repo_root=REPO_ROOT,
        )
    assert sym_target.read_text(encoding="utf-8") == "untouched\n"

    # Octal / leading-zero contributor_id (052) in data.yaml is refused by check_data_entry
    raw_oct = (pdir / "data.yaml").read_text(encoding="utf-8").replace("contributor_id: 2002", "contributor_id: 052")
    (pdir / "data.yaml").write_text(raw_oct, encoding="utf-8")
    chk_oct = check_data_entry(pdir, repo_root=REPO_ROOT)
    assert chk_oct["passed"] is False
    assert any("canonical decimal positive integer" in e for e in chk_oct["errors"])


def test_verify_data_sources_round3_accession_shapes_doctype_and_tail(tmp_path: Path) -> None:
    """Enforce repository accession shape validation, allow public JATS DOCTYPE, and skip citations preserving tail."""
    jats_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Publishing DTD v1.2 20190208//EN" '
        b'"JATS-journalpublishing1.dtd">\n'
        b"<article><front><article-meta>"
        b'<article-id pub-id-type="pmcid">PMC9876543</article-id>'
        b"</article-meta></front><body>"
        b"<p>The data from RNA-seq GEO studies "
        b"<mixed-citation>Previously reported GSE777 in supplement.</mixed-citation> "
        b"and our new series GSE888 are deposited under 10.5281/zenodo.424242.</p>"
        b"</body></article>"
    )

    # Harmless public JATS DOCTYPE passes; GSE888 recovered from <mixed-citation>.tail
    res_ok = verify_data_sources(
        _make_data_doc([
            {"table_id": "T1", "source": {"kind": "paper_named_repository", "repository": "GEO", "accession": "GSE888"}},
            {"table_id": "T2", "source": {"kind": "paper_named_repository", "repository": "Zenodo", "accession": "https://doi.org/10.5281/zenodo.424242"}},
        ]),
        source_fetcher=lambda _: jats_xml,
    )
    assert res_ok["passed"] is True, res_ok

    # Internal DTD subset without ENTITY is still forbidden
    res_dtd = verify_data_sources(
        _make_data_doc([{"table_id": "T1", "source": {"kind": "paper_named_repository", "repository": "GEO", "accession": "GSE888"}}]),
        source_fetcher=lambda _: b"<!DOCTYPE article [<!ELEMENT article ANY>]><article/>",
    )
    assert res_dtd["passed"] is False
    assert any("DOCTYPE" in e for e in res_dtd["errors"])

    # Citation-only accession GSE777 inside <mixed-citation> is skipped
    res_cit = verify_data_sources(
        _make_data_doc([{"table_id": "T1", "source": {"kind": "paper_named_repository", "repository": "GEO", "accession": "GSE777"}}]),
        source_fetcher=lambda _: jats_xml,
    )
    assert res_cit["passed"] is False

    # Bare English words / biological terms / unsupported repositories fail shape/policy validation
    for repo_name, bad_acc in (
        ("GEO", "data"),
        ("GEO", "GEO"),
        ("GEO", "RNA"),
        ("GEO", "COVID-19"),
        ("GEO", "SARS-CoV-2"),
        ("GEO", "96-well"),
        ("GEO", "TP53"),
        ("ArrayExpress", "the"),
        ("OSF", "HEK293"),
        ("OSF", "H3K27ac"),
        ("UnknownRepo", "COVID-19"),
        ("UnknownRepo", "GSE888"),
        ("UnknownRepo", "1"),
    ):
        res_bad = verify_data_sources(
            _make_data_doc([
                {"table_id": "T1", "source": {"kind": "paper_named_repository", "repository": repo_name, "accession": bad_acc}}
            ]),
            source_fetcher=lambda _: jats_xml,
        )
        assert res_bad["passed"] is False, (repo_name, bad_acc, res_bad)
        assert any(("identifier shape" in e or "unsupported repository" in e) for e in res_bad["errors"]), res_bad

    # Paper's own identifiers (PMCID / DOI / PMID) are rejected even if declared as accession
    realistic_jats = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<!DOCTYPE article PUBLIC "-//NLM//DTD JATS (Z39.96) Journal Archiving and Interchange DTD v1.3 20210610//EN" '
        b'"JATS-archivearticle1-3.dtd">\n'
        b'<article xmlns:xlink="http://www.w3.org/1999/xlink">'
        b"<front><article-meta>"
        b'<article-id pub-id-type="pmcid">PMC9876543</article-id>'
        b'<article-id pub-id-type="pmid">38123456</article-id>'
        b'<article-id pub-id-type="doi">10.1234/journal.pone.0099999</article-id>'
        b"</article-meta></front><body>"
        b'<supplementary-material xlink:href="https://cdn.example.org/suppl/TableS1.tsv"/>'
        b'<p>Processed matrices are archived in Zenodo (<ext-link ext-link-type="uri" '
        b'xlink:href="https://doi.org/10.5281/zenodo.424242">10.5281/zenodo.424242</ext-link>).</p>'
        b"</body></article>"
    )
    res_real = verify_data_sources(
        _make_data_doc([
            {"table_id": "T1", "source": {"kind": "pmc_supplement", "supplement_filename": "TableS1.tsv"}},
            {"table_id": "T2", "source": {"kind": "paper_named_repository", "repository": "Zenodo", "accession": "10.5281/zenodo.424242"}},
        ]),
        source_fetcher=lambda _: realistic_jats,
    )
    assert res_real["passed"] is True, res_real

    for repo_name, own_id in (
        ("GEO", "PMC9876543"),
        ("Zenodo", "10.1234/journal.pone.0099999"),
        ("Zenodo", "https://doi.org/10.1234/journal.pone.0099999"),
    ):
        res_own = verify_data_sources(
            _make_data_doc([
                {"table_id": "T1", "source": {"kind": "paper_named_repository", "repository": repo_name, "accession": own_id}}
            ]),
            source_fetcher=lambda _: realistic_jats,
        )
        assert res_own["passed"] is False, (repo_name, own_id, res_own)
        assert any("own identifier" in e for e in res_own["errors"]), res_own

    # Expat StartDoctypeDeclHandler catches internal DTD subset hidden behind '>' inside SYSTEM literal
    res_sys_gt = verify_data_sources(
        _make_data_doc([{"table_id": "T1", "source": {"kind": "paper_named_repository", "repository": "GEO", "accession": "GSE888"}}]),
        source_fetcher=lambda _: b'<!DOCTYPE a SYSTEM "x>y" [<!ATTLIST a b CDATA #IMPLIED>]><a/>',
    )
    assert res_sys_gt["passed"] is False
    assert any("internal DTD subset" in e for e in res_sys_gt["errors"])

    # Block scalar notes containing `contributor_id: 052` must not trigger false positive in _check_raw_contributor_ids
    from a4b.data_tables import _check_raw_contributor_ids

    blk_yaml = (
        "paper_id: PMC9876543\n"
        "notes: |\n"
        "  Line 1\n"
        "  contributor_id: 052\n"
        "provenance:\n"
        "  contributor: bob-data\n"
        "  contributor_id: 2002\n"
    )
    assert _check_raw_contributor_ids(blk_yaml, "data.yaml") == []
    bad_blk_yaml = blk_yaml.replace("contributor_id: 2002", "contributor_id: 052")
    errs_blk = _check_raw_contributor_ids(bad_blk_yaml, "data.yaml")
    assert len(errs_blk) == 1 and "canonical decimal positive integer" in errs_blk[0]
