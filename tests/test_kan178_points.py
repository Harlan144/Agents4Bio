"""KAN-178: contributor points per format 0.2 entry under papers/, exported in points.json and rendered on the site.

All test data are invented: FAKE_ labels, PMC0000xxx paper IDs, and invented contributor account names.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import shutil
import socket
import sys

from jsonschema import Draft202012Validator
import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views
from a4b.imports import build_open_targets_tables
from a4b.normaliser import read_entry
from a4b.registry import Registry
from a4b.schema_v02 import validate_entry
from a4b import site
from a4b.site import export_site_data
import web.build as web_build
from ot_synth_fixture import (
    SYNTH_DISEASE,
    SYNTH_MOUSE_B,
    SYNTH_MOUSE_J,
    SYNTH_MOUSE_OBJ,
    with_synth_ot_registry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
V01_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan129_papers" / "PMC9900129"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("kan178_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _points_schema() -> dict:
    raw = json.loads(site.SCHEMA_FILE.read_text(encoding="utf-8"))
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$defs": raw["$defs"],
        "$ref": "#/$defs/contributorPoints",
    }


def _make_claim(idx: int) -> dict:
    return {
        "claim_id": f"c{idx:02d}",
        "subject": {"kind": "rna", "label": f"FAKE_GENE_{idx}"},
        "predicate": "differs_between",
        "object": {"kind": "disease", "label": "FAKE_DISEASE_A"},
        "direction": "increase",
        "comparison": {"type": "two_group", "comparator": {"label": "FAKE_HEALTHY_GROUP"}},
        "context_id": "ctx1",
        "significance": "not_reported",
        "claim_type": "qualitative_result",
        "asserted_strength": "associational",
        "author_certainty": "demonstrated",
        "backed_by": ["exp1"],
        "rests_on": "text",
        "locator": {"section": "Results"},
    }


def _write_v02_entry(
    papers_root: Path,
    paper_id: str,
    n_claims: int,
    *,
    contributor: str | None = "fake_acct_default",
    omit_provenance: bool = False,
    kind: str = "research",
) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper_doc: dict = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": kind,
        "pmcid": paper_id,
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
    }
    if not omit_provenance:
        paper_doc["provenance"] = {
            "contributor": "" if contributor is None else contributor,
            "agent": "fake-agent",
            "model": "fake-model-1",
        }

    contexts = [
        {
            "context_id": "ctx1",
            "taxon": HUMAN,
            "anatomy": [{"kind": "anatomy", "label": "FAKE_TISSUE"}],
            "cell_type": [],
            "model_system": "human_in_vivo",
            "sex": "not_reported",
            "age_or_stage": "not_reported",
        }
    ]
    experiments = (
        [
            {
                "experiment_id": "exp1",
                "locator": "Figure 1",
                "assay": "UNRESOLVED:FAKE_ASSAY",
                "design": "cross_sectional",
                "context_id": "ctx1",
                "reported_n": "not_reported",
                "reported_unit": "not_reported",
                "data_availability": {"kind": "not_deposited", "accession_or_file": None},
            }
        ]
        if n_claims > 0
        else []
    )
    claims = [_make_claim(i + 1) for i in range(n_claims)]

    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts if n_claims > 0 else [], "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


def _write_v01_entry(
    papers_root: Path,
    paper_id: str = "PMC0000799",
    contributor: str = "fake_acct_v01",
    *,
    empty_claims: bool = False,
) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    for src_yaml in V01_FIXTURE.glob("*.yaml"):
        txt = (
            src_yaml.read_text(encoding="utf-8")
            .replace(V01_FIXTURE.name, paper_id)
            .replace("MONDO:0001734", SYNTH_DISEASE)
            .replace("ENSMUSG00000026812", SYNTH_MOUSE_B)
            .replace("ENSMUSG00000028495", SYNTH_MOUSE_OBJ)
            .replace("ENSMUSG00000032855", SYNTH_MOUSE_J)
        )
        doc = yaml.safe_load(txt)
        if src_yaml.name == "paper.yaml":
            doc["title"] = f"FAKE legacy v0.1 paper {paper_id}"
            doc["provenance"] = {"contributor": contributor, "agent": "fake-agent", "model": "fake-model-0"}
        elif src_yaml.name == "claims.yaml" and empty_claims:
            doc["claims"] = []
        (dest / src_yaml.name).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return dest


def _extract_table_rows(section_html: str) -> list[tuple[str, str, str, str]]:
    tbody_m = re.search(r"<tbody>(.*?)</tbody>", section_html, re.S)
    assert tbody_m, "expected <tbody> in points section"
    rows = []
    for tr_html in re.findall(r"<tr>(.*?)</tr>", tbody_m.group(1), re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr_html, re.S)
        name_m = re.search(r'class="code-id contributor-link"[^>]*>([^<]+)</a>', tds[0])
        if name_m is None:
            name_m = re.search(r'<span class="muted">([^<]+)</span>', tds[0])
        who = name_m.group(1).strip() if name_m else re.sub(r"<[^>]+>", "", tds[0]).strip()
        rest = [re.sub(r"<[^>]+>", "", td).strip() for td in tds[1:]]
        rows.append((who, *rest))
    return rows


def test_points_counts_casefold_merge_padding_ordering_and_v01_left_out(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    assert site.POINT_WEIGHTS == {"paper": 10, "claim": 1, "review": 5, "rerun": 8}
    assert site.MAX_CLAIM_POINTS_PER_PAPER == 100
    assert not hasattr(site, "points_from_papers")

    papers_root = tmp_path / "papers"
    # Fake_Acct_Top on PMC0000701 (first in sorted paper order) + padded lower-case variant on PMC0000702:
    # must merge into one row with spelling "Fake_Acct_Top", 2 papers (3 + 2 = 5 claims) -> 25 points.
    e1 = _write_v02_entry(papers_root, "PMC0000701", 3, contributor="Fake_Acct_Top")
    e2 = _write_v02_entry(papers_root, "PMC0000702", 2, contributor="  fake_acct_top ")
    # Missing contributor across TWO entries (one omitted provenance, one whitespace contributor):
    # 2 papers (2 + 1 = 3 claims) -> 23 points, grouped into one row
    e3 = _write_v02_entry(papers_root, "PMC0000703", 2, omit_provenance=True)
    e4 = _write_v02_entry(papers_root, "PMC0000704", 1, contributor="   ")
    # Tie at 22 points across three distinct accounts with different paper/claim splits and casing:
    # fake_acct_beta: 2 papers (1 + 1 = 2 claims) -> 22 points
    # fake_acct_alpha: 1 paper (12 claims) -> 22 points
    # Fake_Acct_Alpha2: 1 paper (12 claims) -> 22 points
    e5 = _write_v02_entry(papers_root, "PMC0000705", 1, contributor="fake_acct_beta")
    e6 = _write_v02_entry(papers_root, "PMC0000706", 1, contributor="fake_acct_beta")
    e7 = _write_v02_entry(papers_root, "PMC0000707", 12, contributor="fake_acct_alpha")
    e8 = _write_v02_entry(papers_root, "PMC0000708", 12, contributor="Fake_Acct_Alpha2")
    # Review v0.2 entry with 0 claims -> 1 paper, 0 claims, 0 points (no paper bonus without claims)
    e9 = _write_v02_entry(papers_root, "PMC0000709", 0, contributor="fake_acct_review", kind="review")
    # Legacy v0.1 entry -> left out of format 0.2 points, counted in counts.entries_left_out
    _write_v01_entry(papers_root, "PMC0000799", contributor="fake_acct_v01_only")

    v02_dirs = (e1, e2, e3, e4, e5, e6, e7, e8, e9)
    for entry_dir in v02_dirs:
        assert validate_entry(entry_dir, reg=reg) == []

    # Shared claims_map_input helper preserves paper years and left-out v0.1 claims
    cm_rows, cm_years, cm_left_out = site.claims_map_input(papers_root, reg)
    assert cm_years["PMC0000701"] == 2026
    assert len(cm_rows) == 34
    assert len(cm_left_out) == 2

    # Passing entries in reverse order still picks spelling of first entry in sorted paper order ("Fake_Acct_Top")
    loaded_reversed = [read_entry(d, reg, REPO_ROOT) for d in reversed(v02_dirs)]
    pts_direct = site.contributor_points(loaded_reversed, entries_left_out=1)

    schema = _points_schema()
    Draft202012Validator.check_schema(schema)
    assert list(Draft202012Validator(schema).iter_errors(pts_direct)) == []

    expected_rows = [
        {"contributor": "Fake_Acct_Top", "contributor_label": "Fake_Acct_Top", "papers": 2, "claims": 5, "reviews": 0, "reruns": 0, "points": 25},
        {"contributor": None, "contributor_label": site.NO_CONTRIBUTOR_LABEL, "papers": 2, "claims": 3, "reviews": 0, "reruns": 0, "points": 23},
        {"contributor": "fake_acct_alpha", "contributor_label": "fake_acct_alpha", "papers": 1, "claims": 12, "reviews": 0, "reruns": 0, "points": 22},
        {"contributor": "Fake_Acct_Alpha2", "contributor_label": "Fake_Acct_Alpha2", "papers": 1, "claims": 12, "reviews": 0, "reruns": 0, "points": 22},
        {"contributor": "fake_acct_beta", "contributor_label": "fake_acct_beta", "papers": 2, "claims": 2, "reviews": 0, "reruns": 0, "points": 22},
        {"contributor": "fake_acct_review", "contributor_label": "fake_acct_review", "papers": 1, "claims": 0, "reviews": 0, "reruns": 0, "points": 0},
    ]
    assert pts_direct["weights"] == {"paper": 10, "claim": 1, "review": 5, "rerun": 8}
    assert pts_direct["rows"] == expected_rows
    assert pts_direct["counts"] == {
        "contributors": 6,
        "papers": 9,
        "claims": 34,
        "reviews": 0,
        "reruns": 0,
        "points": 114,
        "entries_left_out": 1,
    }

    exp_dir = tmp_path / "export"
    exp_summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    assert exp_summary["points"] == {
        "file": "points.json",
        "contributors": 6,
        "papers": 9,
        "claims": 34,
        "reviews": 0,
        "reruns": 0,
        "points": 114,
        "entries_left_out": 1,
    }
    assert json.loads((exp_dir / "index.json").read_text(encoding="utf-8"))["points"] == "points.json"
    assert json.loads((exp_dir / "points.json").read_text(encoding="utf-8")) == pts_direct

    site_dir = tmp_path / "site_dist"
    build_summary = web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-04 08:30 UTC",
    )
    assert build_summary["counts"]["contributors_with_points"] == 6
    assert build_summary["counts"]["total_points"] == 114

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    home_contrib_sec = home_html.split('<section id="contributors"', 1)[1].split("</section>", 1)[0]
    points_sec = points_html.split('<section id="points"', 1)[1].split("</section>", 1)[0]

    assert 'href="points/index.html"' in home_html
    assert '<a href="points/index.html" style="font-size:var(--text-sm);">Full leaderboard &rarr;</a>' in home_contrib_sec
    assert '<summary class="nav-drop-summary is-active">People</summary>' in points_html
    assert '<a href="../points/index.html" class="is-active">' in points_html

    expected_table_cells = [
        ("Fake_Acct_Top", "2", "5", "0", "0", "25"),
        (site.NO_CONTRIBUTOR_LABEL, "2", "3", "0", "0", "23"),
        ("fake_acct_alpha", "1", "12", "0", "0", "22"),
        ("Fake_Acct_Alpha2", "1", "12", "0", "0", "22"),
        ("fake_acct_beta", "2", "2", "0", "0", "22"),
        ("fake_acct_review", "1", "0", "0", "0", "0"),
    ]
    expected_home_cells = [(row[0], row[1], row[5]) for row in expected_table_cells[:5]]
    left_out_sentence = "1 legacy entry is left out of this count."
    for sec, expected_rows in ((points_sec, expected_table_cells), (home_contrib_sec, expected_home_cells)):
        rule_sentence = (
            "Each paper entry counts for 10 points plus 1 point per claim entered "
            "(capped at 100 claim points per paper)."
        )
        unverified_sentence = "Claims are not yet verified, so points count entries, not correctness."
        table_idx = sec.index("<table")
        table_end_idx = sec.index("</table>")
        left_out_idx = sec.index(left_out_sentence)
        if sec is points_sec:
            rule_idx = sec.index(rule_sentence)
            unverified_idx = sec.index(unverified_sentence)
            assert rule_idx < unverified_idx < table_idx < table_end_idx < left_out_idx
        else:
            assert rule_sentence not in sec
            assert unverified_sentence not in sec
            assert table_idx < table_end_idx < left_out_idx
        assert _extract_table_rows(sec) == expected_rows
        assert "fake_acct_v01_only" not in sec
    assert "Showing top 5 of 6 contributors." not in home_contrib_sec


def test_reserved_label_and_non_printable_names_are_refused(reg: Registry) -> None:
    def _syn(contrib, paper_id: str = "PMC0000750") -> dict:
        return {
            "paper_id": paper_id,
            "dir": f"papers/PMC0000/{paper_id}",
            "paper": {"paper_id": paper_id, "provenance": {"contributor": contrib}},
            "claims": [{}],
        }

    # F1: reserved no-contributor label refused regardless of case or surrounding whitespace
    for spoof in (
        site.NO_CONTRIBUTOR_LABEL,
        "no contributor recorded",
        "NO CONTRIBUTOR RECORDED",
        f"  {site.NO_CONTRIBUTOR_LABEL}  ",
    ):
        with pytest.raises(ValueError, match="PMC0000750.*reserved label"):
            site.contributor_points([_syn(spoof)])

    # F2: non-printable characters (zero-width space, bidi mark, interior newline/tab, NUL) refused
    for non_printable in (
        "\u200b",
        "fake_acct\u200b",
        "fake\u202eacct",
        "line1\nline2",
        "fake\tacct",
        "fake\x00acct",
    ):
        with pytest.raises(ValueError, match="PMC0000750.*non-printable"):
            site.contributor_points([_syn(non_printable)])

    # Non-string contributor values refused directly
    for bad_type in (123, ["fake_a"], {"acct": "x"}, True):
        with pytest.raises(ValueError, match="must be a string"):
            site.contributor_points([_syn(bad_type)])


def test_missing_contributor_tie_zero_left_out_sentence_omitted_and_single_weight_source(
    tmp_path: Path, views: Path, reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000711", 2, omit_provenance=True)
    e2 = _write_v02_entry(papers_root, "PMC0000712", 2, contributor="fake_acct_zeta")
    for entry_dir in (e1, e2):
        assert validate_entry(entry_dir, reg=reg) == []

    loaded = [read_entry(e1, reg, REPO_ROOT), read_entry(e2, reg, REPO_ROOT)]
    pts = site.contributor_points(loaded)
    assert [r["contributor"] for r in pts["rows"]] == ["fake_acct_zeta", None]
    assert [r["points"] for r in pts["rows"]] == [12, 12]
    assert pts["counts"]["entries_left_out"] == 0

    # Changing site.POINT_WEIGHTS in that one place updates both points.json and rendered rule + totals,
    # and when entries_left_out == 0 no left-out sentence appears under the table.
    monkeypatch.setattr(site, "POINT_WEIGHTS", {"paper": 20, "claim": 3, "review": 7, "rerun": 9})
    exp_dir = tmp_path / "export_custom_weights"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    pts_custom = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    assert pts_custom["weights"] == {"paper": 20, "claim": 3, "review": 7, "rerun": 9}
    assert pts_custom["counts"]["entries_left_out"] == 0
    assert [r["points"] for r in pts_custom["rows"]] == [26, 26]

    site_dir = tmp_path / "site_custom_weights"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert (
        "Each paper entry counts for 20 points plus 3 points per claim entered "
        "(capped at 100 claim points per paper)."
    ) in points_html
    assert "left out of this count" not in points_html
    assert _extract_table_rows(points_html) == [
        ("fake_acct_zeta", "1", "2", "0", "0", "26"),
        (site.NO_CONTRIBUTOR_LABEL, "1", "2", "0", "0", "26"),
    ]


def test_empty_v02_cases_and_plural_left_out_entries_counted(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    pts_empty = site.contributor_points([])
    assert pts_empty["rows"] == []
    assert pts_empty["counts"] == {
        "contributors": 0,
        "papers": 0,
        "claims": 0,
        "reviews": 0,
        "reruns": 0,
        "points": 0,
        "entries_left_out": 0,
    }
    assert "left out of this count" not in web_build._render_points_table_block(pts_empty)

    # Full export + site build when papers/ holds two format 0.1 entries (one with 0 claims) and zero format 0.2 entries
    v01_only_papers = tmp_path / "v01_only_papers"
    _write_v01_entry(v01_only_papers, "PMC0000797", contributor="fake_acct_v01_a")
    _write_v01_entry(v01_only_papers, "PMC0000798", contributor="fake_acct_v01_b", empty_claims=True)
    exp_v01 = tmp_path / "export_v01"
    export_site_data([DISEASE], v01_only_papers, views, exp_v01, reg=reg)
    pts_v01 = json.loads((exp_v01 / "points.json").read_text(encoding="utf-8"))
    assert pts_v01["rows"] == []
    assert pts_v01["counts"] == {
        "contributors": 0,
        "papers": 0,
        "claims": 0,
        "reviews": 0,
        "reruns": 0,
        "points": 0,
        "entries_left_out": 2,
    }

    site_v01 = tmp_path / "site_v01"
    web_build.build_first_slice(exp_v01, site_v01, repo_root=REPO_ROOT)

    points_page = (site_v01 / "points" / "index.html").read_text(encoding="utf-8")
    home_page = (site_v01 / "index.html").read_text(encoding="utf-8")
    home_contrib_sec = home_page.split('<section id="contributors"', 1)[1].split("</section>", 1)[0]

    assert "<table" not in points_page
    assert "<table" not in home_contrib_sec
    unverified_sentence = "Claims are not yet verified, so points count entries, not correctness."
    assert unverified_sentence in points_page
    assert unverified_sentence not in home_contrib_sec
    for fragment in (points_page, home_contrib_sec):
        assert "No paper entries are in the repository yet, so there are no contributor points to show." in fragment
        assert "2 legacy entries are left out of this count." in fragment


def test_account_names_are_html_escaped_and_all_points_build_checks_are_enforced(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    hostile_acct = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>&fake_acct"
    papers_root = tmp_path / "papers_xss"
    e_xss = _write_v02_entry(papers_root, "PMC0000721", 3, contributor=hostile_acct)
    assert validate_entry(e_xss, reg=reg) == []

    exp_dir = tmp_path / "export_xss"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    site_dir = tmp_path / "site_xss"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)

    escaped_acct = web_build.e(hostile_acct)
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in escaped_acct
    assert "&quot;" in escaped_acct and "&#x27;" in escaped_acct and "&amp;fake_acct" in escaped_acct

    for rel in ("points/index.html", "index.html"):
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert "<script>alert(2)</script>" not in html_txt
        assert "<img src=x" not in html_txt
        assert 'onerror="alert(1)"' not in html_txt
        assert escaped_acct in html_txt

    # Export path refuses demo_seed contributor and examples/
    demo_papers = tmp_path / "papers_demo"
    _write_v02_entry(demo_papers, "PMC0000722", 1, contributor="demo_seed")
    with pytest.raises(ValueError, match="demo entry"):
        export_site_data([DISEASE], demo_papers, views, tmp_path / "exp_demo_1", reg=reg)
    with pytest.raises(ValueError, match="demo entry"):
        export_site_data([DISEASE], REPO_ROOT / "examples", views, tmp_path / "exp_demo_2", reg=reg)
    with pytest.raises(FileNotFoundError):
        export_site_data([DISEASE], tmp_path / "missing_papers_dir", views, tmp_path / "exp_missing", reg=reg)

    base_pts = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))

    def _clone_with_pts(name: str, mutated_pts: dict) -> Path:
        dst = tmp_path / name
        shutil.copytree(exp_dir, dst)
        (dst / "points.json").write_text(json.dumps(mutated_pts, indent=1), encoding="utf-8")
        return dst

    # web01: schema violation raises failed contributorPoints schema
    bad_schema = copy.deepcopy(base_pts)
    bad_schema["unexpected_extra_key"] = 1
    with pytest.raises(ValueError, match="failed contributorPoints schema"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_schema", bad_schema), tmp_path / "out_bad_schema", repo_root=REPO_ROOT)

    # web02: demo_seed contributor in points.json
    bad_demo = copy.deepcopy(base_pts)
    bad_demo["rows"][0]["contributor"] = "demo_seed"
    bad_demo["rows"][0]["contributor_label"] = "demo_seed"
    with pytest.raises(ValueError, match="demo contributor"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_demo", bad_demo), tmp_path / "out_bad_demo", repo_root=REPO_ROOT)

    # web03: duplicate contributor in points.json (plus case-variant duplicate)
    bad_dup = {
        "schema_version": "0.1",
        "weights": {"paper": 10, "claim": 1, "review": 5, "rerun": 8},
        "counts": {"contributors": 2, "papers": 2, "claims": 2, "reviews": 0, "reruns": 0, "points": 22, "entries_left_out": 0},
        "rows": [
            {"contributor": "fake_dup", "contributor_label": "fake_dup", "papers": 1, "claims": 1, "reviews": 0, "reruns": 0, "points": 11},
            {"contributor": "fake_dup", "contributor_label": "fake_dup", "papers": 1, "claims": 1, "reviews": 0, "reruns": 0, "points": 11},
        ],
    }
    with pytest.raises(ValueError, match="duplicate contributor"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_dup", bad_dup), tmp_path / "out_bad_dup", repo_root=REPO_ROOT)

    bad_case_dup = copy.deepcopy(bad_dup)
    bad_case_dup["rows"][0]["contributor"] = "Fake_Dup"
    bad_case_dup["rows"][0]["contributor_label"] = "Fake_Dup"
    with pytest.raises(ValueError, match="case-variant duplicate contributor"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_case_dup", bad_case_dup), tmp_path / "out_bad_case_dup", repo_root=REPO_ROOT)

    # web04: untrimmed contributor in points.json
    bad_trim = copy.deepcopy(base_pts)
    bad_trim["rows"][0]["contributor"] = "fake_pad "
    bad_trim["rows"][0]["contributor_label"] = "fake_pad "
    with pytest.raises(ValueError, match="must be trimmed"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_trim", bad_trim), tmp_path / "out_bad_trim", repo_root=REPO_ROOT)

    # web05: contributor_label disagrees with contributor
    bad_label = copy.deepcopy(base_pts)
    bad_label["rows"][0]["contributor"] = "fake_acct_a"
    bad_label["rows"][0]["contributor_label"] = "fake_acct_b"
    with pytest.raises(ValueError, match="contributor_label disagrees with contributor"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_label", bad_label), tmp_path / "out_bad_label", repo_root=REPO_ROOT)

    # web06: wrong points arithmetic
    bad_math = copy.deepcopy(base_pts)
    bad_math["rows"][0]["points"] = 999
    bad_math["counts"]["points"] = 999
    with pytest.raises(ValueError, match="expected 13"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_math", bad_math), tmp_path / "out_bad_math", repo_root=REPO_ROOT)

    # web07: unsorted rows
    bad_order = {
        "schema_version": "0.1",
        "weights": {"paper": 10, "claim": 1, "review": 5, "rerun": 8},
        "counts": {"contributors": 2, "papers": 2, "claims": 5, "reviews": 0, "reruns": 0, "points": 25, "entries_left_out": 0},
        "rows": [
            {"contributor": "fake_b", "contributor_label": "fake_b", "papers": 1, "claims": 1, "reviews": 0, "reruns": 0, "points": 11},
            {"contributor": "fake_a", "contributor_label": "fake_a", "papers": 1, "claims": 4, "reviews": 0, "reruns": 0, "points": 14},
        ],
    }
    with pytest.raises(ValueError, match="not sorted"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_ord", bad_order), tmp_path / "out_bad_ord", repo_root=REPO_ROOT)

    # web08: counts.contributors wrong while papers, claims, points, and entries_left_out are right
    bad_contrib_cnt = copy.deepcopy(base_pts)
    bad_contrib_cnt["counts"]["contributors"] = 99
    with pytest.raises(ValueError, match="counts disagree"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_ccnt", bad_contrib_cnt), tmp_path / "out_bad_ccnt", repo_root=REPO_ROOT)

    bad_claims_cnt = copy.deepcopy(base_pts)
    bad_claims_cnt["counts"]["claims"] = 99
    with pytest.raises(ValueError, match="counts disagree"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_cnt", bad_claims_cnt), tmp_path / "out_bad_cnt", repo_root=REPO_ROOT)

    # web09: unsafe or reserved points filename in index.json ("../points.json" and "index.json")
    for bad_fname in ("../points.json", "index.json"):
        safe_name = bad_fname.replace(".", "_").replace("/", "_")
        dst_fn = tmp_path / f"exp_bad_fname_{safe_name}"
        shutil.copytree(exp_dir, dst_fn)
        idx_doc = json.loads((dst_fn / "index.json").read_text(encoding="utf-8"))
        idx_doc["points"] = bad_fname
        (dst_fn / "index.json").write_text(json.dumps(idx_doc, indent=1), encoding="utf-8")
        with pytest.raises(ValueError, match="not a safe plain .json filename"):
            web_build.build_first_slice(dst_fn, tmp_path / f"out_bad_fname_{safe_name}", repo_root=REPO_ROOT)

    # web10: symlinked points.json
    bad_sym = tmp_path / "exp_sym_pts"
    shutil.copytree(exp_dir, bad_sym)
    (bad_sym / "points.json").unlink()
    (bad_sym / "points_copy.json").write_text(json.dumps(base_pts), encoding="utf-8")
    (bad_sym / "points.json").symlink_to("points_copy.json")
    with pytest.raises(ValueError, match="without symlinks"):
        web_build.build_first_slice(bad_sym, tmp_path / "out_sym_pts", repo_root=REPO_ROOT)

    # web18: export folder whose index.json omits "points" builds cleanly and shows "Not available yet"
    exp_no_pts = tmp_path / "exp_no_pts"
    shutil.copytree(exp_dir, exp_no_pts)
    (exp_no_pts / "points.json").unlink()
    idx_no_pts = json.loads((exp_no_pts / "index.json").read_text(encoding="utf-8"))
    del idx_no_pts["points"]
    (exp_no_pts / "index.json").write_text(json.dumps(idx_no_pts, indent=1), encoding="utf-8")
    site_no_pts = tmp_path / "site_no_pts"
    web_build.build_first_slice(exp_no_pts, site_no_pts, repo_root=REPO_ROOT)
    pts_missing_html = (site_no_pts / "points" / "index.html").read_text(encoding="utf-8")
    home_missing_sec = (site_no_pts / "index.html").read_text(encoding="utf-8").split('<section id="contributors"', 1)[1].split("</section>", 1)[0]
    for frag in (pts_missing_html, home_missing_sec):
        assert "Not available yet" in frag
        assert "points.json" in frag

    # web22: non-printable contributor in points.json
    bad_non_print = copy.deepcopy(base_pts)
    bad_non_print["rows"][0]["contributor"] = "fake\u200bacct"
    bad_non_print["rows"][0]["contributor_label"] = "fake\u200bacct"
    with pytest.raises(ValueError, match="non-printable"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_non_print", bad_non_print), tmp_path / "out_bad_non_print", repo_root=REPO_ROOT)

    # web23: reserved no-contributor label in points.json
    bad_reserved = copy.deepcopy(base_pts)
    bad_reserved["rows"][0]["contributor"] = "no contributor recorded"
    bad_reserved["rows"][0]["contributor_label"] = "no contributor recorded"
    with pytest.raises(ValueError, match="reserved label"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_reserved", bad_reserved), tmp_path / "out_bad_reserved", repo_root=REPO_ROOT)

    # web25: null contributor with wrong contributor_label in points.json
    bad_null_label = copy.deepcopy(base_pts)
    bad_null_label["rows"][0]["contributor"] = None
    bad_null_label["rows"][0]["contributor_label"] = "Fake Custom Label"
    with pytest.raises(ValueError, match="must be 'No contributor recorded' when contributor is null"):
        web_build.build_first_slice(_clone_with_pts("exp_bad_null_label", bad_null_label), tmp_path / "out_bad_null_label", repo_root=REPO_ROOT)


def test_per_paper_claim_points_cap_and_validation(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers_cap"
    # Single-paper boundary counts around the 100 claim-point cap: 99, 100, 101, 250 claims
    e99 = _write_v02_entry(papers_root, "PMC0000801", 99, contributor="fake_cap_099")
    e100 = _write_v02_entry(papers_root, "PMC0000802", 100, contributor="fake_cap_100")
    e101 = _write_v02_entry(papers_root, "PMC0000803", 101, contributor="fake_cap_101")
    e250 = _write_v02_entry(papers_root, "PMC0000804", 250, contributor="fake_cap_250")
    # Multi-paper contributor: 150 claims on one paper (capped to 100 + 10 = 110) + 20 on another (20 + 10 = 30) -> 140
    e_multi_a = _write_v02_entry(papers_root, "PMC0000805", 150, contributor="fake_cap_multi")
    e_multi_b = _write_v02_entry(papers_root, "PMC0000806", 20, contributor="fake_cap_multi")

    for entry_dir in (e99, e100, e101, e250, e_multi_a, e_multi_b):
        assert validate_entry(entry_dir, reg=reg) == []

    exp_dir = tmp_path / "export_cap"
    exp_summary = export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)
    pts_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))

    expected_rows = [
        {"contributor": "fake_cap_multi", "contributor_label": "fake_cap_multi", "papers": 2, "claims": 170, "reviews": 0, "reruns": 0, "points": 140},
        {"contributor": "fake_cap_100", "contributor_label": "fake_cap_100", "papers": 1, "claims": 100, "reviews": 0, "reruns": 0, "points": 110},
        {"contributor": "fake_cap_101", "contributor_label": "fake_cap_101", "papers": 1, "claims": 101, "reviews": 0, "reruns": 0, "points": 110},
        {"contributor": "fake_cap_250", "contributor_label": "fake_cap_250", "papers": 1, "claims": 250, "reviews": 0, "reruns": 0, "points": 110},
        {"contributor": "fake_cap_099", "contributor_label": "fake_cap_099", "papers": 1, "claims": 99, "reviews": 0, "reruns": 0, "points": 109},
    ]
    assert pts_doc["rows"] == expected_rows
    assert pts_doc["counts"] == {
        "contributors": 5,
        "papers": 6,
        "claims": 720,
        "reviews": 0,
        "reruns": 0,
        "points": 579,
        "entries_left_out": 0,
    }
    assert exp_summary["points"] == {"file": "points.json", **pts_doc["counts"]}

    site_dir = tmp_path / "site_cap"
    build_summary = web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    assert build_summary["counts"]["total_points"] == 579

    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert _extract_table_rows(points_html) == [
        ("fake_cap_multi", "2", "170", "0", "0", "140"),
        ("fake_cap_100", "1", "100", "0", "0", "110"),
        ("fake_cap_101", "1", "101", "0", "0", "110"),
        ("fake_cap_250", "1", "250", "0", "0", "110"),
        ("fake_cap_099", "1", "99", "0", "0", "109"),
    ]

    # _validate_points_doc accepts valid capped rows and rejects impossible points
    assert web_build._validate_points_doc(pts_doc, REPO_ROOT) == pts_doc

    def _single_row_doc(papers: int, claims: int, points: int) -> dict:
        return {
            "schema_version": "0.1",
            "weights": {"paper": 10, "claim": 1, "review": 5, "rerun": 8},
            "counts": {"contributors": 1, "papers": papers, "claims": claims, "reviews": 0, "reruns": 0, "points": points, "entries_left_out": 0},
            "rows": [
                {
                    "contributor": "fake_check",
                    "contributor_label": "fake_check",
                    "papers": papers,
                    "claims": claims,
                    "reviews": 0,
        "reruns": 0,
                    "points": points,
                }
            ],
        }

    # Valid multi-paper capped cases accepted (including 1 paper with 150 claims + 1 paper with 0 claims -> 110)
    for valid_args in ((1, 0, 0), (1, 250, 110), (2, 170, 140), (2, 150, 110), (2, 150, 121), (2, 300, 220)):
        doc = _single_row_doc(*valid_args)
        assert web_build._validate_points_doc(doc, REPO_ROOT) == doc

    # Impossible points rejected:
    # - 0-claim entry with non-zero bonus
    # - uncapped single-paper > 110
    # - multi-paper > 10 * papers + claims (even when <= 110 * papers)
    # - multi-paper > 110 * papers
    # - unachievable split between active papers
    # - multi-paper under-count below min achievable (2 papers, 150 claims -> min 110)
    for bad_args in ((1, 0, 10), (1, 250, 260), (2, 150, 171), (2, 300, 221), (2, 5, 19), (2, 150, 109), (2, 150, 115), (2, 150, 119)):
        with pytest.raises(ValueError, match="expected"):
            web_build._validate_points_doc(_single_row_doc(*bad_args), REPO_ROOT)
