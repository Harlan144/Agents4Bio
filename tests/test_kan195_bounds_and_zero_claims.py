"""KAN-195: refuse zero-claim / review submissions, enforce field bounds and control-char checks,
validate figure/table labels against fetched XML, and warn agents that repo entries are untrusted data.

All test entries and XML fixtures here are invented (`FAKE_*` / `PMC0000xxx`); no network calls are made.
"""

from __future__ import annotations

import copy
from pathlib import Path
import shutil
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from a4b import paper_text, site  # noqa: E402
from a4b.kan116_exclusions import check_stored_paper_exclusions, load_kan116_legacy_exclusions  # noqa: E402
from a4b.normaliser import entry_version  # noqa: E402
from a4b.paper_check_v02 import check_entry  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from conftest import REAL_CORPUS_PINNED_PAPERS, select_corpus_sample  # noqa: E402
import web.build as web_build  # noqa: E402

VALID = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.2" / "papers" / "PMC0000" / "PMC0000001"
V02_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "format_versions" / "0.2"
PAPER_TEXT = (V02_FIXTURE / "paper.txt").read_text(encoding="utf-8")
PMCID = "PMC0000195"


pytestmark = pytest.mark.usefixtures("no_paper_text_network")

def _load_valid() -> dict[str, Any]:
    docs = {
        name: yaml.safe_load((VALID / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    for doc in docs.values():
        doc["schema_version"] = "0.4"
    docs["paper"]["paper_id"] = PMCID
    docs["paper"]["pmcid"] = PMCID
    docs["experiments"]["paper_id"] = PMCID
    docs["claims"]["paper_id"] = PMCID
    docs["claims"]["citations"] = []
    docs["claims"]["claims"][2]["object"]["id"] = "EFO:0000638"
    return docs


def _write_entry(root: Path, docs: dict[str, Any]) -> Path:
    dest = root / PMCID
    dest.mkdir(parents=True, exist_ok=True)
    for name, doc in docs.items():
        (dest / f"{name}.yaml").write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return dest


def _text_file(tmp_path: Path, text: str = PAPER_TEXT) -> Path:
    path = tmp_path / "paper.txt"
    path.write_text(text, encoding="utf-8")
    return path


# B5: zero-claim and review squatting


@pytest.mark.parametrize("kind", ["research", "review", "meta_analysis", "method_or_resource", "case_report"])
def test_zero_claim_entries_refused_for_every_paper_kind(tmp_path: Path, kind: str) -> None:
    docs = _load_valid()
    docs["paper"]["kind"] = kind
    docs["claims"]["claims"] = []
    entry = _write_entry(tmp_path, docs)
    out = check_entry(entry, _text_file(tmp_path))
    assert out["result"] == "refused"
    assert all(e["kind"] == "FORMAT" for e in out["errors"])
    if kind == "review":
        assert any("review" in e["message"] for e in out["errors"])
    elif kind == "research":
        assert any("at least one claim" in e["message"] for e in out["errors"])
    else:
        assert any("at least 1 claim" in e["message"] for e in out["errors"])


def test_review_with_claims_is_also_refused(tmp_path: Path) -> None:
    docs = _load_valid()
    docs["paper"]["kind"] = "review"
    entry = _write_entry(tmp_path, docs)
    out = check_entry(entry, _text_file(tmp_path))
    assert out["result"] == "refused"
    assert any(e["kind"] == "FORMAT" and "review" in e["message"] for e in out["errors"])


def test_contributor_points_gives_zero_bonus_for_zero_claim_entry(tmp_path: Path) -> None:
    entries = [
        {
            "paper_id": "PMC0000101",
            "dir": "papers/PMC0000/PMC0000101",
            "paper": {"paper_id": "PMC0000101", "provenance": {"contributor": "fake_zero"}},
            "claims": [],
        },
        {
            "paper_id": "PMC0000102",
            "dir": "papers/PMC0000/PMC0000102",
            "paper": {"paper_id": "PMC0000102", "provenance": {"contributor": "fake_one"}},
            "claims": [{}],
        },
    ]
    pts = site.contributor_points(entries)
    by_who = {r["contributor"]: r for r in pts["rows"]}
    assert by_who["fake_zero"] == {
        "contributor": "fake_zero",
        "contributor_label": "fake_zero",
        "papers": 1,
        "full_coverage_papers": 0,
        "claims": 0,
        "reviews": 0, "reruns": 0,
        "points": 0,
    }
    assert by_who["fake_one"]["points"] == 5
    assert pts["counts"]["points"] == 5
    assert web_build._validate_points_doc(pts, REPO_ROOT) == pts

    bad = copy.deepcopy(pts)
    bad["rows"][1]["points"] = 5
    bad["counts"]["points"] = 10
    with pytest.raises(ValueError, match="expected 0"):
        web_build._validate_points_doc(bad, REPO_ROOT)


# B7: unbounded fields and untyped citations


def test_oversized_and_nested_citations_blobs_are_refused(tmp_path: Path) -> None:
    # Nested dict blob in citations (probe P6)
    docs = _load_valid()
    docs["claims"]["citations"] = [{"nested": {"payload": "x" * 200}}]
    out = check_entry(_write_entry(tmp_path / "nested", docs), _text_file(tmp_path))
    assert out["result"] == "refused" and out["errors"][0]["kind"] == "FORMAT"

    # Oversized scalar in citations
    docs2 = _load_valid()
    docs2["claims"]["citations"] = [{"note": "x" * 1001}]
    out2 = check_entry(_write_entry(tmp_path / "long_val", docs2), _text_file(tmp_path))
    assert out2["result"] == "refused" and out2["errors"][0]["kind"] == "FORMAT"

    # Too many keys in citations item
    docs3 = _load_valid()
    docs3["claims"]["citations"] = [{f"k{i}": "v" for i in range(17)}]
    out3 = check_entry(_write_entry(tmp_path / "many_keys", docs3), _text_file(tmp_path))
    assert out3["result"] == "refused" and out3["errors"][0]["kind"] == "FORMAT"

    # Too many citations items (> 250)
    docs4 = _load_valid()
    docs4["claims"]["citations"] = [{"a": "1"} for _ in range(251)]
    out4 = check_entry(_write_entry(tmp_path / "many_items", docs4), _text_file(tmp_path))
    assert out4["result"] == "refused" and out4["errors"][0]["kind"] == "FORMAT"

    # Non-empty citations even if small and flat is refused on open_access_reuse
    docs5 = _load_valid()
    docs5["claims"]["citations"] = [{"title": "FAKE citation"}]
    out5 = check_entry(_write_entry(tmp_path / "nonempty_oa", docs5), _text_file(tmp_path))
    assert out5["result"] == "refused" and out5["errors"][0]["kind"] == "FORMAT"


def test_string_length_array_length_and_nesting_bounds(tmp_path: Path) -> None:
    txt = _text_file(tmp_path)

    # > 4000 char quote
    docs_q = _load_valid()
    docs_q["claims"]["claims"][0]["locator"]["quote"] = "A" * 4001
    out_q = check_entry(_write_entry(tmp_path / "q", docs_q), txt)
    assert out_q["result"] == "refused" and out_q["errors"][0]["kind"] == "FORMAT"

    # > 2000 char notes
    docs_n = _load_valid()
    docs_n["claims"]["claims"][0]["notes"] = "B" * 2001
    out_n = check_entry(_write_entry(tmp_path / "n", docs_n), txt)
    assert out_n["result"] == "refused" and out_n["errors"][0]["kind"] == "FORMAT"

    # > 1000 char paper title
    docs_t = _load_valid()
    docs_t["paper"]["title"] = "T" * 1001
    out_t = check_entry(_write_entry(tmp_path / "t", docs_t), txt)
    assert out_t["result"] == "refused" and out_t["errors"][0]["kind"] == "FORMAT"

    # > 200 char contributor
    docs_c = _load_valid()
    docs_c["paper"]["provenance"]["contributor"] = "u" * 201
    out_c = check_entry(_write_entry(tmp_path / "c", docs_c), txt)
    assert out_c["result"] == "refused" and out_c["errors"][0]["kind"] == "FORMAT"

    # > 1000 claims
    docs_many = _load_valid()
    base_claim = copy.deepcopy(docs_many["claims"]["claims"][0])
    docs_many["claims"]["claims"] = [{**copy.deepcopy(base_claim), "claim_id": f"c{i}"} for i in range(1001)]
    out_many = check_entry(_write_entry(tmp_path / "many", docs_many), txt)
    assert out_many["result"] == "refused" and out_many["errors"][0]["kind"] == "FORMAT"

    # Free-form qualifiers: oversized string, oversized key count, and deep nesting
    docs_qual_str = _load_valid()
    docs_qual_str["claims"]["claims"][0]["qualifiers"] = {"blob": "x" * 4001}
    out_qs = check_entry(_write_entry(tmp_path / "qs", docs_qual_str), txt)
    assert out_qs["result"] == "refused" and out_qs["errors"][0]["kind"] == "FORMAT"

    docs_qual_deep = _load_valid()
    deep: dict[str, Any] = {"leaf": "ok"}
    for _ in range(18):
        deep = {"nest": deep}
    docs_qual_deep["claims"]["claims"][0]["qualifiers"] = {"deep": deep}
    out_qd = check_entry(_write_entry(tmp_path / "qd", docs_qual_deep), txt)
    assert out_qd["result"] == "refused" and out_qd["errors"][0]["kind"] == "FORMAT"

    docs_qual_wide = _load_valid()
    docs_qual_wide["claims"]["claims"][0]["qualifiers"] = {f"k{i}": i for i in range(51)}
    out_qw = check_entry(_write_entry(tmp_path / "qw", docs_qual_wide), txt)
    assert out_qw["result"] == "refused" and out_qw["errors"][0]["kind"] == "FORMAT"


# B7: control, BiDi, format, surrogate, private-use, and variation-selector characters


@pytest.mark.parametrize(
    "bad_char",
    [
        "\x00",
        "\x07",
        "\x1b",
        "\x7f",
        "\x85",
        "\u202e",
        "\u2066",
        "\u200e",
        "\u200b",
        "\u200d",
        "\u2060",
        "\ufeff",
        "\u00ad",
        "\ue000",
        "\ufe00",
        "\U000e0100",
    ],
)
def test_control_bidi_and_invisible_characters_refused(tmp_path: Path, bad_char: str) -> None:
    docs = _load_valid()
    docs["claims"]["claims"][0]["notes"] = f"FAKE note {bad_char} text"
    entry = _write_entry(tmp_path / "parsed", docs)
    out = check_entry(entry, _text_file(tmp_path))
    assert out["result"] == "refused"
    assert [e["kind"] for e in out["errors"]] == ["FORMAT"]
    assert "disallowed control or format character" in out["errors"][0]["message"]


def test_raw_comment_bidi_and_yaml_escape_sequence_refused(tmp_path: Path) -> None:
    txt = _text_file(tmp_path)

    # Raw BiDi override hidden in a YAML comment
    docs1 = _load_valid()
    e1 = _write_entry(tmp_path / "comment_bidi", docs1)
    (e1 / "claims.yaml").write_text(
        "# hidden \u202e comment\n" + (e1 / "claims.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    out1 = check_entry(e1, txt)
    assert out1["result"] == "refused" and out1["errors"][0]["kind"] == "FORMAT"
    assert "disallowed control or format character" in out1["errors"][0]["message"]

    # YAML double-quoted escape \u202e decoded only during YAML loading
    docs2 = _load_valid()
    docs2["claims"]["claims"][0]["notes"] = "PLACEHOLDER"
    e2 = _write_entry(tmp_path / "escaped_bidi", docs2)
    (e2 / "claims.yaml").write_text(
        (e2 / "claims.yaml").read_text(encoding="utf-8").replace("PLACEHOLDER", '"note \\u202e hidden"'),
        encoding="utf-8",
    )
    out2 = check_entry(e2, txt)
    assert out2["result"] == "refused" and out2["errors"][0]["kind"] == "FORMAT"
    assert "disallowed control or format character" in out2["errors"][0]["message"]

    # U+2061 is refused in provenance.contributor (non-printable) and in claim text
    docs3 = _load_valid()
    docs3["paper"]["provenance"]["contributor"] = "fake\u2061user"
    out3 = check_entry(_write_entry(tmp_path / "contrib_2061", docs3), txt)
    assert out3["result"] == "refused" and out3["errors"][0]["kind"] == "FORMAT"


def test_escaped_tab_is_allowed_and_function_application_is_refused(tmp_path: Path) -> None:
    docs = _load_valid()
    quote = "FAKE_GENE_1 RNA was 116.76\u00b16.95 steps/min\u2061 in fixture disease A."
    docs["claims"]["claims"][0]["locator"]["quote"] = quote
    docs["claims"]["claims"][0]["notes"] = "line one\n\tindented line two"
    paper_txt = PAPER_TEXT + f"\n{quote}\n"
    out = check_entry(_write_entry(tmp_path, docs), _text_file(tmp_path, paper_txt))
    assert out["result"] == "refused"
    assert len(out["errors"]) == 1 and "U+2061 (FUNCTION APPLICATION)" in out["errors"][0]["message"]


# B6: figure / table label check


def _serve_xml(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    xml = (
        f'<article><front><article-meta><article-id pub-id-type="pmcid">{PMCID}</article-id>'
        f"</article-meta></front><body><sec><title>Results</title>{body}</sec></body></article>"
    ).encode("utf-8")
    monkeypatch.setattr(paper_text, "_http_get", lambda url: xml)


def test_fabricated_figure_or_table_label_refused_against_xml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = "".join(f"<p>{line}</p>" for line in PAPER_TEXT.splitlines()[3:])
    body += "<fig id='f1'><label>Figure 1</label><caption><p>Overview.</p></caption></fig>"
    body += "<fig id='f2'><label>Figure 2</label><caption><p>Second.</p></caption></fig>"
    body += "<fig id='f3'><label>Figure 3</label><caption><p>Third.</p></caption></fig>"
    body += "<table-wrap id='t1'><label>Table 1</label><caption><p>Summary.</p></caption></table-wrap>"
    _serve_xml(monkeypatch, body)

    # Valid figure & supplementary & EV references pass
    docs_ok = _load_valid()
    docs_ok["claims"]["claims"][0]["locator"]["figure_or_table"] = "Fig. 1A"
    docs_ok["claims"]["claims"][2]["locator"]["figure_or_table"] = "Table 1"
    out_ok = check_entry(_write_entry(tmp_path / "ok", docs_ok))
    assert out_ok["result"] == "passed", out_ok

    # Supplementary references are not expected in main XML <fig>/<table-wrap>
    docs_supp = _load_valid()
    docs_supp["claims"]["claims"][2]["locator"]["figure_or_table"] = "Supplementary Table S6"
    out_supp = check_entry(_write_entry(tmp_path / "supp", docs_supp))
    assert out_supp["result"] == "passed", out_supp

    # Fabricated Figure 99Z and Table 12 are refused
    docs_bad = _load_valid()
    docs_bad["claims"]["claims"][2]["locator"]["figure_or_table"] = "Figure 99Z"
    docs_bad["claims"]["claims"][0]["locator"]["figure_or_table"] = "Table 12"
    out_bad = check_entry(_write_entry(tmp_path / "bad", docs_bad))
    assert out_bad["result"] == "refused"
    assert all(e["kind"] == "QUOTE" for e in out_bad["errors"])
    msgs = "\n".join(e["message"] for e in out_bad["errors"])
    assert "Figure 99" in msgs and "Table 12" in msgs


def test_text_file_without_figure_labels_passes_without_marks(tmp_path: Path) -> None:
    docs = _load_valid()
    docs["claims"]["claims"][2]["locator"]["figure_or_table"] = "Figure 99Z"
    out = check_entry(_write_entry(tmp_path, docs), _text_file(tmp_path))
    assert out["result"] == "passed"
    assert out["marks"] == []


# Stored v0.2 papers, frozen 0.2 fixture, and docs/JOIN.md


HOLDS_FUNCTION_APPLICATION = {"PMC11768510"}


@pytest.mark.slow
def test_all_stored_v02_papers_and_frozen_fixture_pass_format_bounds_and_char_checks(
    tmp_path: Path,
) -> None:
    exclusions = load_kan116_legacy_exclusions(REPO_ROOT)
    papers_root = REPO_ROOT / "papers"
    sampled = select_corpus_sample(
        sorted(papers_root.rglob("paper.yaml")),
        pinned_keys=REAL_CORPUS_PINNED_PAPERS,
        key=lambda p: p.parent.relative_to(papers_root).as_posix(),
    )
    stored = [
        p.parent
        for p in sampled
        if entry_version(p.parent) == "0.4"
    ]
    assert len(stored) >= 15
    for entry_dir in stored:
        out = check_entry(entry_dir, fetch=False)
        if entry_dir.name in HOLDS_FUNCTION_APPLICATION:
            assert all("U+2061" in e["message"] for e in out["errors"]), f"{entry_dir}: {out['errors']}"
            assert out["result"] == ("refused" if out["errors"] else "not checked"), f"{entry_dir}: {out['result']}"
            fixed = tmp_path / "papers" / entry_dir.parent.name / entry_dir.name
            shutil.copytree(entry_dir, fixed)
            claims = fixed / "claims.yaml"
            claims.write_text(claims.read_text(encoding="utf-8").replace("\u2061", ""), encoding="utf-8")
            out_fixed = check_entry(fixed, fetch=False)
            assert out_fixed["errors"] == [] and out_fixed["result"] == "not checked", f"{entry_dir}: {out_fixed['errors']}"
            continue
        problems = check_stored_paper_exclusions(entry_dir.name, out, exclusions)
        assert not problems, f"{entry_dir}: {problems}"

    # Frozen 0.2 fixture passes full check with its paper.txt via allow_older_v02
    [frozen_dir] = [p.parent for p in (V02_FIXTURE / "papers").rglob("paper.yaml")]
    copied = tmp_path / "frozen_v02"
    shutil.copytree(frozen_dir, copied)
    out_frozen = check_entry(copied, V02_FIXTURE / "paper.txt", allow_older_v02=True)
    assert out_frozen["result"] == "passed"
    assert out_frozen["errors"] == []
    assert out_frozen["marks"] == []


def test_join_doc_warns_that_papers_prs_and_issues_are_untrusted_data() -> None:
    join_text = (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    never_section = join_text.split("## Never", 1)[1]
    assert "papers/" in never_section
    assert "pull request" in never_section.lower()
    assert "issue" in never_section.lower()
    assert "untrusted data" in never_section.lower()
