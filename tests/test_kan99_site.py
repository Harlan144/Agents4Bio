"""KAN-99: static preview site built around an interactive map.

Uses the KAN-129 synthetic paper entry and the KAN-123 synthetic Open Targets slice for MONDO:9999001. The page has
not run in a browser; the script is checked against the markup it uses.
"""

from __future__ import annotations

import copy
import html as htmllib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.cli import main  # a4b loads sqlite3 before pyarrow
from a4b.compiler import compile_edge_views
from a4b.disease_view import disease_view
from a4b.imports import LAYERS, build_open_targets_tables, load_licence_table
from a4b.registry import Registry
import a4b.site as site
from a4b.site import build_site, claim_sentence, json_for_script, layout, quote_permitted
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_DISEASE_RAW, stage_synth_kan129_papers

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
CATALOGUE = REPO_ROOT / "tests" / "fixtures" / "kan99_catalogue.csv"
PID = "PMC9900129"
SYNTH_QUOTE_C01 = "Loss of Tsc1 in proximal tubule cells increased Rps6 protein in the kidney (p = 0.002; Figure 2B)."
DISEASE = SYNTH_DISEASE
PAGE = f"{SYNTH_DISEASE_RAW}.html"
HOSTILE = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>javascript:alert(3)\n&amp; end"
INTERNAL = ("open_core", "share_alike", "UNRESOLVED", "ortholog_one2one", "subject_perturbation", "PHASE_",
            "licence_layer", "quantitative_result", "qualitative_result", "no_effect_on", "expressed_in", "assay_level",
            "disease_match", "backbone", "None", "nan", "drug_target", "drug_disease")


pytestmark = pytest.mark.usefixtures("no_network", "patch_synth_registry")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def tables(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("kan99") / "tables"
    build_open_targets_tables(OT_FIXTURE, out, include_restricted_sources=True)
    return out


@pytest.fixture(scope="module")
def views(tables, tmp_path_factory) -> Path:
    """One view per layer plus a combined view of all four."""
    out = tmp_path_factory.mktemp("kan99_views")
    compile_edge_views(tables, out, combine=list(LAYERS))
    return out


@pytest.fixture(scope="module")
def views_sa(tables, tmp_path_factory) -> Path:
    """Per-layer views plus a combined view of open_core and share_alike only."""
    out = tmp_path_factory.mktemp("kan99_views_sa")
    compile_edge_views(tables, out, combine=["open_core", "share_alike"])
    return out


def _papers(tmp_path: Path, licence="CC-BY-4.0", edit=None) -> Path:
    papers_root = stage_synth_kan129_papers(tmp_path, licence=licence)
    if edit:
        edit(papers_root / PID)
    return papers_root


def _build(tmp_path, views, reg, papers=None, **kw) -> str:
    out = tmp_path / "site"
    build_site([DISEASE], papers or _papers(tmp_path), views, out, reg=reg, **kw)
    return (out / PAGE).read_text(encoding="utf-8")


def _data(page: str) -> dict:
    m = re.search(r'<script type="application/json" id="map-data">(.*?)</script>', page, re.S)
    assert m, "no map data block"
    return json.loads(m.group(1))


def _strings(obj, skip=("id", "type", "kind", "source", "target", "href", "anchor", "edge", "node")):
    """Every string a reader can see in the inline data."""
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k not in skip:
                yield from _strings(v, skip)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v, skip)


def _visible(page: str) -> str:
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S)
    text = re.sub(r'\s(?:href|data-[a-z-]+|id|class|aria-sort|data-v)="[^"]*"', " ", text)
    return htmllib.unescape(re.sub(r"<[^>]+>", " ", text)) + " " + " ".join(_strings(_data(page)))


def _layer_rows(views: Path, layer: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"file:{views / f'edges_{layer}.sqlite'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("SELECT * FROM edges"))
    finally:
        conn.close()


# Page and numbers


def test_page_has_preview_mark_noindex_robots_and_every_section(reg, views, tmp_path):
    page = _build(tmp_path, views, reg)
    assert site.PREVIEW_MARK in page and site.CAVEAT in page
    assert '<meta name="robots" content="noindex, nofollow">' in page and "color-scheme" in page
    assert (tmp_path / "site" / "robots.txt").read_text() == "User-agent: *\nDisallow: /\n"
    assert '<meta name="robots" content="noindex, nofollow">' in (tmp_path / "site" / "index.html").read_text()
    for anchor in ("map", "genes", "regulation", "tissues", "drugs", "claims", "papers", "sources"):
        assert f'id="{anchor}"' in page and f'href="#{anchor}"' in page
    assert not re.search(r"<(script|link|img|iframe)[^>]+(src|href)=", page)


def test_page_numbers_match_the_view(reg, views, views_sa, tmp_path):
    papers = _papers(tmp_path)
    v = disease_view(DISEASE, papers, views, "open_core", reg)
    for flag, vd in ((False, views), (True, views_sa)):
        page = _build(tmp_path / str(flag), vd, reg, papers=papers, include_share_alike=flag)
        tiles = dict((t, int(n)) for n, t in re.findall(r'<div><dd class="mono">(\d+)</dd><dt>([^<]+)</dt></div>', page))
        assert tiles == {"genes associated": len(v["parts"]["genes_associated"]["rows"]),
                         "claims from papers": v["n_claims_linked"], "papers read": v["n_papers"],
                         "drugs": len(v["parts"]["drugs"]["rows"]) + len(v["drugs_linked_without_target"]),
                         "tissues and cell types": len(v["parts"]["tissues_affected"]["rows"])
                         + len(v["parts"]["cell_types_affected"]["rows"])}
        symbols = re.findall(r'<tr data-filter="[^"]*"><td data-v="[^"]*">([^<]+)<br>', page)
        assert symbols == [g["symbol"] for g in v["parts"]["genes_associated"]["rows"]]


def test_every_source_is_named_with_its_own_terms(reg, views, tmp_path):
    page = _build(tmp_path, views, reg)
    table = site._source_table()
    sources = page.split('id="sources"')[1]
    used = {x["source"] for x in _layer_rows(views, "open_core") for x in [{"source": x["original_source"]}]}
    assert {"aact", "ema", "pmda"} <= used  # drugs with no target in the open view
    for sid in used:
        name = site.SOURCE_NAMES.get(sid) or table[sid]["name_on_licence_page"]
        assert htmllib.escape(name, quote=True) in sources, sid
        row = sources.split(htmllib.escape(name, quote=True))[1].split("</tr>")[0]
        assert htmllib.escape(table[sid]["licence_as_read"], quote=True) in row, sid
    assert "Open (CC BY 4.0)" not in page and "The open data on this page is licensed" not in page
    assert sources.count("ClinVar, germline (via EVA)") == 1 and "ClinVar, somatic (via EVA)" in sources


# Layer and source guard: every row of every part


PART_ROWS = {
    "gene edge": lambda v: v["parts"]["genes_associated"]["rows"][0]["edges"][0],
    "drug disease link (no target)": lambda v: v["drugs_linked_without_target"][0]["disease_links"][0],
    "link": lambda v: v["links"][0],
    "link assertion": lambda v: v["links"][0]["assertion"],
    "tissue row": lambda v: v["parts"]["tissues_affected"]["rows"][0],
    "cell type row": lambda v: v["parts"]["cell_types_affected"]["rows"][0],
    "regulation row": lambda v: v["parts"]["genes_regulating"]["rows"][0],
}


def _sa_drug_rows(v):
    return {"drug target": v["parts"]["drugs"]["rows"][0]["targets"][0],
            "drug disease link": v["parts"]["drugs"]["rows"][0]["disease_links"][0]}


@pytest.mark.parametrize("bad", ["restricted", "unreviewed", "share_alike"])
def test_a_forbidden_layer_in_any_part_is_refused(reg, views, views_sa, tmp_path, bad):
    table = site._source_table()
    clean = disease_view(DISEASE, _papers(tmp_path), views, "open_core", reg)
    site._check_view(clean, ("open_core",), table)
    for name, get in PART_ROWS.items():
        v = copy.deepcopy(clean)
        get(v)["licence_layer"] = bad
        with pytest.raises(ValueError, match="may be rendered"):
            site._check_view(v, ("open_core",), table)
    v = copy.deepcopy(clean)
    v["parts"]["genes_associated"]["rows"][0]["linked_claims"] = [{"claim_id": "x", "licence_layers": [bad]}]
    with pytest.raises(ValueError, match="may be rendered"):
        site._check_view(v, ("open_core",), table)
    no_effect = copy.deepcopy(clean)
    no_effect["parts"]["tissues_affected"]["studied_no_effect"] = [dict(PART_ROWS["tissue row"](clean),
                                                                       licence_layer=bad)]
    with pytest.raises(ValueError, match="may be rendered"):
        site._check_view(no_effect, ("open_core",), table)
    combined = disease_view(DISEASE, _papers(tmp_path / "c"), views_sa, "combined", reg)
    for name, row in _sa_drug_rows(combined).items():
        v = copy.deepcopy(combined)
        _sa_drug_rows(v)[name]["licence_layer"] = "restricted"
        with pytest.raises(ValueError, match="may be rendered"):
            site._check_view(v, ("open_core", "share_alike"), table)


def test_an_unknown_source_in_any_part_stops_the_build(reg, views, views_sa, tmp_path):
    table = site._source_table()
    clean = disease_view(DISEASE, _papers(tmp_path), views, "open_core", reg)
    for name in ("gene edge", "drug disease link (no target)", "link assertion"):
        v = copy.deepcopy(clean)
        PART_ROWS[name](v)["source"] = "no_such_source"
        with pytest.raises(ValueError, match="not in open_targets_sources.tsv"):
            site._check_view(v, ("open_core",), table)
    combined = disease_view(DISEASE, _papers(tmp_path / "c"), views_sa, "combined", reg)
    for name in ("drug target", "drug disease link"):
        v = copy.deepcopy(combined)
        _sa_drug_rows(v)[name]["source"] = "no_such_source"
        with pytest.raises(ValueError, match="not in open_targets_sources.tsv"):
            site._check_view(v, ("open_core", "share_alike"), table)
    with pytest.raises(ValueError, match="not in open_targets_sources.tsv"):
        site._Sources(table).use("no_such_source", "open_core")


def test_a_source_listed_under_a_layer_the_build_may_not_show_is_refused(reg, views, views_sa, tmp_path):
    table = site._source_table()
    assert table["cancer_gene_census"]["licence_layer"] == "restricted"
    assert table["europepmc"]["licence_layer"] == "unreviewed"
    clean = disease_view(DISEASE, _papers(tmp_path), views, "open_core", reg)
    for name in ("gene edge", "drug disease link (no target)", "link assertion"):
        for source in ("cancer_gene_census", "europepmc"):
            v = copy.deepcopy(clean)
            row = PART_ROWS[name](v)
            assert row["licence_layer"] == "open_core"
            row["source"] = source
            with pytest.raises(ValueError, match="in the licence table; only .* may be rendered"):
                site._check_view(v, ("open_core",), table)
    combined = disease_view(DISEASE, _papers(tmp_path / "c"), views_sa, "combined", reg)
    for name in ("drug target", "drug disease link"):
        v = copy.deepcopy(combined)
        _sa_drug_rows(v)[name]["source"] = "cancer_gene_census"
        with pytest.raises(ValueError, match="in the licence table; only .* may be rendered"):
            site._check_view(v, ("open_core", "share_alike"), table)
    share_alike_source = next(k for k, r in table.items() if r["licence_layer"] == "share_alike")
    v = copy.deepcopy(clean)
    PART_ROWS["gene edge"](v)["source"] = share_alike_source
    with pytest.raises(ValueError, match="in the licence table; only .* may be rendered"):
        site._check_view(v, ("open_core",), table)
    site._check_view(clean, ("open_core",), table)
    site._check_view(combined, ("open_core", "share_alike"), table)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_number_that_is_not_finite_stops_the_build(reg, views, tmp_path, monkeypatch, bad):
    table = site._source_table()
    clean = disease_view(DISEASE, _papers(tmp_path), views, "open_core", reg)
    v = copy.deepcopy(clean)
    v["parts"]["genes_associated"]["rows"][0]["order_score"] = bad
    with pytest.raises(ValueError, match=r"rows\[0\]\.order_score of view .* is not a finite number"):
        site._check_view(v, ("open_core",), table)
    v = copy.deepcopy(clean)
    PART_ROWS["gene edge"](v)["nested"] = {"values": [1.0, bad]}
    with pytest.raises(ValueError, match="is not a finite number"):
        site._check_view(v, ("open_core",), table)
    with pytest.raises(ValueError, match="is not a finite number"):
        site._scalar(bad)
    with pytest.raises(ValueError):
        site.json_for_script({"weight": bad})
    real = site.disease_view

    def doctored(*args, **kwargs):
        view = real(*args, **kwargs)
        view["parts"]["genes_associated"]["rows"][0]["order_score"] = bad
        return view
    monkeypatch.setattr(site, "disease_view", doctored)
    with pytest.raises(ValueError, match="is not a finite number"):
        _build(tmp_path / "b", views, reg)
    assert not (tmp_path / "b" / "site" / PAGE).exists()


def test_the_build_checks_the_view_it_renders(reg, views, tmp_path, monkeypatch):
    real = site.disease_view

    def doctored(*args, **kwargs):
        v = real(*args, **kwargs)
        v["drugs_linked_without_target"][0]["disease_links"][0]["licence_layer"] = "restricted"
        return v
    monkeypatch.setattr(site, "disease_view", doctored)
    with pytest.raises(ValueError, match="may be rendered"):
        _build(tmp_path, views, reg)
    assert not (tmp_path / "site" / PAGE).exists()


def test_restricted_and_unreviewed_rows_never_reach_the_page(reg, views, views_sa, tmp_path):
    table = load_licence_table()
    core = _layer_rows(views, "open_core") + _layer_rows(views, "share_alike")
    core_ids = {r["subject_id"] for r in core} | {r["object_id"] for r in core}
    core_sources = {r["original_source"] for r in core}
    pages = [_build(tmp_path / str(f), v, reg, include_share_alike=f) for f, v in ((False, views), (True, views_sa))]
    for layer in ("restricted", "unreviewed"):
        rows = _layer_rows(views, layer)
        only_ids = ({r["subject_id"] for r in rows} | {r["object_id"] for r in rows}) - core_ids
        sources = {r["original_source"] for r in rows} - core_sources
        assert sources and (only_ids or layer == "restricted")
        names = {table[s]["name_on_licence_page"] for s in sources if s in table} - {"(not listed)", "Open Targets"}
        for page in pages:
            for x in only_ids | names:
                assert x not in page, (layer, x)


def test_default_build_never_opens_any_view_but_open_core(reg, views, tmp_path):
    only = tmp_path / "only_open_core"
    only.mkdir()
    shutil.copyfile(views / "edges_open_core.sqlite", only / "edges_open_core.sqlite")
    assert 'id="map-svg"' in _build(tmp_path, only, reg)


def test_only_the_view_files_the_build_may_show_are_staged(reg, views_sa, tmp_path, monkeypatch):
    seen = []
    real = site.disease_view

    def spy(disease, papers, views_dir, layer, reg):
        seen.append(sorted(p.name for p in Path(views_dir).iterdir()))
        return real(disease, papers, views_dir, layer, reg)
    monkeypatch.setattr(site, "disease_view", spy)
    _build(tmp_path / "a", views_sa, reg)
    assert seen == [["edges_open_core.sqlite"]]
    seen.clear()
    _build(tmp_path / "b", views_sa, reg, include_share_alike=True)
    assert seen == [["edges_combined.sqlite", "edges_open_core.sqlite"]] * 2


def test_a_combined_view_that_holds_restricted_rows_is_refused(reg, views, tmp_path):
    with pytest.raises(ValueError, match="may be rendered"):
        _build(tmp_path, views, reg, include_share_alike=True)


def test_share_alike_rows_are_marked_and_the_open_map_is_contained_in_the_share_alike_map(reg, views_sa, tmp_path):
    papers = _papers(tmp_path)
    open_page = _build(tmp_path / "o", views_sa, reg, papers=papers)
    sa_page = _build(tmp_path / "s", views_sa, reg, papers=papers, include_share_alike=True)
    o, s = _data(open_page), _data(sa_page)
    assert "ChEMBL" not in open_page and "Share-alike" not in _visible(open_page)
    label = {d["id"]: (d["type"], d["label"]) for d in s["nodes"]}
    olabel = {d["id"]: (d["type"], d["label"]) for d in o["nodes"]}
    assert set(olabel.values()) <= set(label.values())
    o_edges = {(olabel[x["source"]], olabel[x["target"]], x["kind"]) for x in o["edges"]}
    s_edges = {(label[x["source"]], label[x["target"]], x["kind"]): x for x in s["edges"]}
    assert o_edges <= set(s_edges)
    extra = [k for k in s_edges if k not in o_edges]
    assert extra
    for k in extra:
        x = s_edges[k]
        assert f'data-edge="{x["id"]}"' in sa_page
        assert re.search(rf'<g class="[^"]* sa" data-edge="{x["id"]}"', sa_page), k
    hollow = [n for n in s["nodes"] if (n["type"], n["label"]) not in set(olabel.values())]
    assert hollow and all(n["type"] == "gene" for n in hollow)
    for n in hollow:
        [sec] = [x for x in n["panel"]["sections"] if x["heading"].startswith("Drug target rows")]
        assert sec["items"] and all("Share-alike" in it["marks"] and "CC BY-SA 3.0" in it["marks"] for it in sec["items"])
    nodes_legend = sa_page.split('aria-label="Kinds of node"')[1].split("</ul>")[0]
    assert "drawn from drug target rows: ChEMBL, Share-alike, CC BY-SA 3.0" in nodes_legend
    assert "Drugs with share-alike target rows: ChEMBL, CC BY-SA 3.0" in sa_page
    legend = sa_page.split('aria-label="Kinds of link"')[1].split("</ul>")[0]
    assert "share-alike source (ChEMBL, CC BY-SA 3.0)" in legend
    assert "ChEMBL" in sa_page.split('id="sources"')[1] and "CC BY-SA 3.0" in sa_page.split('id="sources"')[1]


# Demo entries


def test_demo_entries_are_never_rendered(reg, views, tmp_path, monkeypatch):
    demo = REPO_ROOT / "examples" / "papers"
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="demo entry"):
        build_site([DISEASE], demo, views, tmp_path / "a", reg=reg)
    copied = tmp_path / "copied_demo"
    shutil.copytree(demo, copied)
    for p in copied.rglob("paper.yaml"):
        doc = yaml.safe_load(p.read_text())
        doc["provenance"]["contributor"] = "someone_else"
        p.write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="demo entry"):
        build_site([DISEASE], copied, views, tmp_path / "b", reg=reg)

    def marked(dest):
        doc = yaml.safe_load((dest / "paper.yaml").read_text())
        doc["provenance"]["contributor"] = "demo_seed"
        (dest / "paper.yaml").write_text(yaml.safe_dump(doc))
    with pytest.raises(ValueError, match="demo entry"):
        build_site([DISEASE], _papers(tmp_path / "c", edit=marked), views, tmp_path / "c_out", reg=reg)
    fake_examples = tmp_path / "repo_examples"
    shutil.copytree(_papers(tmp_path / "d"), fake_examples / "papers")
    monkeypatch.setattr(site, "_demo_root", lambda: fake_examples.resolve())
    with pytest.raises(ValueError, match="demo entry"):
        build_site([DISEASE], fake_examples / "papers", views, tmp_path / "d_out", reg=reg)
    for out in ("a", "b", "c_out", "d_out"):
        assert not (tmp_path / out / PAGE).exists()


# Quotes and claim sentences


@pytest.mark.parametrize("licence,ok", [("CC-BY-4.0", True), ("CC BY 4.0", True), ("cc0-1.0", True), ("CC0", True),
                                        ("CC-BY-NC-4.0", False), ("CC-BY-SA-4.0", False), (None, False),
                                        ("all rights reserved", False),
                                        ("CC BY 3.0 (http://creativecommons.org/licenses/by/3.0/)", True),
                                        ("cc by (Creative Commons Attribution License, "
                                         "http://creativecommons.org/licenses/by/4.0/)", True),
                                        ("CC BY 4.0 (Creative Commons Attribution 4.0 International License)", True),
                                        ("CC BY-NC (Creative Commons Attribution-NonCommercial License)", False),
                                        ("CC BY-ND 4.0 (Creative Commons Attribution-NoDerivatives License)", False),
                                        ("CC BY-SA 4.0 (Creative Commons Attribution-ShareAlike License)", False),
                                        ("(CC BY 4.0)", False)])
def test_only_cc_by_and_cc0_permit_a_quote(licence, ok):
    assert quote_permitted(licence) is ok


def test_quote_is_shown_only_when_the_paper_licence_permits(reg, views, tmp_path):
    quote = SYNTH_QUOTE_C01
    shown = _build(tmp_path / "a", views, reg, papers=_papers(tmp_path / "a", "CC-BY-4.0"))
    hidden = _build(tmp_path / "b", views, reg, papers=_papers(tmp_path / "b", "CC-BY-NC-4.0"))
    assert htmllib.escape(quote, quote=True) in shown and quote in json.dumps(_data(shown))
    assert htmllib.escape(quote, quote=True) not in hidden and quote not in json.dumps(_data(hidden))
    assert "Where in the paper: Results, Figure 2B." in hidden


def _c(**kw):
    claim = {
        "claim_id": "PMC9900129.c01",
        "subject": {"type": "perturbation", "kind": "knockout", "target": "ENSMUSG00000026812"},
        "predicate": "increases",
        "object": {"type": "gene", "id": "ENSMUSG00000028495"},
        "direction": "increase",
        "magnitude": None,
        "context_id": "ctx_kidney_tsc1_ko",
        "claim_type": "qualitative_result",
        "asserted_strength": "causal",
        "author_certainty": "demonstrated",
        "backed_by": ["PMC9900129.e01"],
        "reported_stats": {"p": 0.002, "n_per_group": 6},
        "locator": {
            "section": "Results",
            "figure_or_table": "Figure 2B",
            "quote": SYNTH_QUOTE_C01,
        },
    }
    claim.update(kw)
    return claim


def test_claim_sentences_say_only_what_the_claim_says(reg):
    text, marks = claim_sentence(reg, _c(qualifiers={"assay_level": "phospho-protein, region A"}))
    assert text.startswith("Knockout of Tsc1 increases ") and "measured as: phospho-protein, region A" in text
    text, _ = claim_sentence(reg, _c(predicate="expressed_in", direction="present",
                                     object={"type": "phenotype", "id": "UNRESOLVED:Sox2-positive cells"}))
    assert text == "With knockout of Tsc1, the paper records Sox2-positive cells as present."
    text, marks = claim_sentence(reg, _c(claim_type="interpretation"))
    assert text.startswith("The authors interpret: ") and "the authors' interpretation, not a direct result" in marks
    text, marks = claim_sentence(reg, _c(author_certainty="speculated"))
    assert text.startswith("The authors speculate: ") and "the authors speculate" in marks
    text, marks = claim_sentence(reg, _c(direction="decrease"))
    assert "(recorded direction: a decrease)" in text and "predicate and recorded direction disagree" in marks
    text, marks = claim_sentence(reg, _c(predicate="no_effect_on", direction="null"))
    assert "has no effect on" in text and "disagree" not in " ".join(marks)
    with pytest.raises(ValueError, match="no plain-language text for qualifier"):
        claim_sentence(reg, _c(qualifiers={"new_key": 1}))


def test_regulation_rows_with_different_conditions_stay_apart_on_the_page(reg, views, tmp_path):
    def two(dest):
        doc = yaml.safe_load((dest / "claims.yaml").read_text())
        a = copy.deepcopy(doc["claims"][0])
        a["claim_id"] = "q2"
        a["object"] = {"kind": "gene", "label": "FAKE_REGION_B"}
        doc["claims"][0]["object"] = {"kind": "gene", "label": "FAKE_REGION_A"}
        doc["claims"].append(a)
        (dest / "claims.yaml").write_text(yaml.safe_dump(doc))
    page = _build(tmp_path, views, reg, papers=_papers(tmp_path, edit=two))
    reg_html = page.split('id="regulation"')[1].split("</section>")[0]
    assert "FAKE_REGION_A" in reg_html and "FAKE_REGION_B" in reg_html


def test_a_no_effect_claim_is_kept_apart_from_affected_tissues(reg, views, tmp_path):
    def null(dest):
        doc = yaml.safe_load((dest / "claims.yaml").read_text())
        for c in doc["claims"]:
            c["predicate"], c["direction"] = "no_effect_on", "null"
        (dest / "claims.yaml").write_text(yaml.safe_dump(doc))
    page = _build(tmp_path, views, reg, papers=_papers(tmp_path, edit=null))
    tissues = page.split('id="tissues"')[1].split("</section>")[0]
    assert "Tissues studied, no effect found" in tissues and "kidney" in tissues.split("studied, no effect found")[1]
    assert re.search(r"<dd class=\"mono\">0</dd><dt>tissues and cell types</dt>", page)


# Escaping: every rendered field, generated from the entry files and the view columns


def _leaves(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaves(v, path + (k,))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _leaves(v, path + (i,))
    else:
        yield path


def _entry_fields(sample_dir: Path) -> list[tuple[str, tuple]]:
    fields = []
    for name in ("paper.yaml", "experiments.yaml", "claims.yaml"):
        doc = yaml.safe_load((sample_dir / name).read_text())
        fields += [(name, p) for p in _leaves(doc)]
    schema = json.loads((REPO_ROOT / "schema" / "v0.4" / "claims.schema.json").read_text())
    locator = schema["$defs"]["locator"]["properties"]
    for i in (0, 1):
        fields += [("claims.yaml", ("claims", i, "locator", k)) for k in locator]
    return list(dict.fromkeys(fields))


def _assert_safe(page: str) -> bool:
    """No live markup from HOSTILE; returns whether the escaped value is on the page."""
    assert "<img src=x" not in page and "<script>alert" not in page
    assert not re.search(r'href="\s*javascript:', page, re.I)
    for href in re.findall(r'href="([^"]*)"', page):
        assert re.fullmatch(r"https://\S+|#[A-Za-z0-9_-]+|[A-Za-z0-9_]+\.html", href), href
    _data(page)
    return "&lt;img src=x onerror=alert(1)&gt;" in page or "\\u003cimg src=x" in page


def test_a_hostile_value_in_any_entry_field_is_escaped_or_refused(reg, views_sa, tmp_path):
    sample_root = _papers(tmp_path / "sample")
    shown, refused, failures = [], [], []
    for i, (name, path) in enumerate(_entry_fields(sample_root / PID)):
        def edit(dest, name=name, path=path):
            doc = yaml.safe_load((dest / name).read_text())
            parent = doc
            for key in path[:-1]:
                parent = parent.setdefault(key, {}) if isinstance(parent, dict) else parent[key]
            parent[path[-1]] = HOSTILE
            (dest / name).write_text(yaml.safe_dump(doc))
        try:
            papers = _papers(tmp_path / str(i), edit=edit)
            for flag in (False, True):
                page = _build(tmp_path / f"{i}_{flag}", views_sa, reg, papers=papers, include_share_alike=flag)
                if _assert_safe(page):
                    shown.append((name, path))
        except (ValueError, FileNotFoundError):
            refused.append((name, path))
        except AssertionError as exc:
            failures.append(f"{name} {path}: {exc}")
    assert failures == []
    shown_paths = {p for _, p in shown}
    for must in (("claims", 0, "claim_id"), ("claims", 0, "locator", "quote"),
                 ("claims", 0, "locator", "figure_or_table"),
                 ("claims", 0, "locator", "section")):
        assert must in shown_paths, must
    assert len(shown_paths) >= 8 and refused


@pytest.mark.slow
def test_a_hostile_value_in_any_view_column_is_escaped_or_refused(reg, views_sa, tmp_path):
    conn = sqlite3.connect(views_sa / "edges_open_core.sqlite")
    columns = [r[1] for r in conn.execute("PRAGMA table_info(edges)") if r[2] == "TEXT"]
    conn.close()
    papers = _papers(tmp_path)
    shown, failures = [], []
    detail = json.dumps({"clinicalStages": ["PHASE_2"], "reportIds": [HOSTILE], "reportSources": [HOSTILE]})
    cases = [(c, HOSTILE) for c in columns] + [("source_detail", detail)]
    for i, (col, value) in enumerate(cases):
        vd = tmp_path / f"v{i}"
        shutil.copytree(views_sa, vd)
        for f in ("edges_open_core.sqlite", "edges_combined.sqlite"):
            conn = sqlite3.connect(vd / f)
            with conn:
                conn.execute(f"UPDATE edges SET {col} = ?", (value,))
            conn.close()
        for flag in (False, True):
            try:
                page = _build(tmp_path / f"{i}_{flag}", vd, reg, papers=papers, include_share_alike=flag)
                if _assert_safe(page):
                    shown.append(col)
            except ValueError:
                pass
            except AssertionError as exc:
                failures.append(f"{col}: {exc}")
    assert failures == []
    assert {"subject_name", "object_name"} <= set(shown)


def test_inline_json_is_safe_inside_a_script_element():
    text = json_for_script({"a": HOSTILE + "  "})
    assert not set("<>&") & set(text) and " " not in text and " " not in text
    assert json.loads(text) == {"a": HOSTILE + "  "}


# Plain language


def test_no_internal_word_reaches_the_visible_text_or_the_panels(reg, views_sa, tmp_path):
    for flag in (False, True):
        text = _visible(_build(tmp_path / str(flag), views_sa, reg, include_share_alike=flag))
        for word in INTERNAL:
            assert word not in text, (flag, word)
        assert not re.search(r"\b[a-z]+_[a-z_]+\b", text), re.search(r"\b[a-z]+_[a-z_]+\b", text).group(0)


def test_a_value_with_no_plain_language_text_fails_the_build(reg, views, views_sa, tmp_path, monkeypatch):
    monkeypatch.setattr(site, "PREDICATES", {k: v for k, v in site.PREDICATES.items() if k != "increases"})
    with pytest.raises(ValueError, match="no plain-language text for predicate"):
        _build(tmp_path / "a", views, reg)
    monkeypatch.undo()
    monkeypatch.setattr(site, "STAGES", {k: v for k, v in site.STAGES.items() if k != "PHASE_2"})
    with pytest.raises(ValueError, match="no plain-language text for trial stage"):
        _build(tmp_path / "b", views, reg)
    monkeypatch.undo()
    monkeypatch.setattr(site, "ACTIONS", {})
    with pytest.raises(ValueError, match="no plain-language text for drug action"):
        _build(tmp_path / "c", views_sa, reg, include_share_alike=True)


def test_drug_names_and_trial_stages_read_from_the_data():
    assert site.drug_name("EVEROLIMUS") == "Everolimus" and site.drug_name("ABT-737") == "ABT-737"
    assert [
        site.plain(site.STAGES, x, "trial stage")
        for x in ("APPROVAL", "WITHDRAWN", "WITHDRAWAL", "EARLY_PHASE_1", "PREAPPROVAL")
    ] == ["approved", "withdrawn", "withdrawn", "early phase 1", "preapproval"]


def test_each_trial_stage_is_given_with_its_own_source(reg, views_sa, tmp_path):
    page = _build(tmp_path, views_sa, reg, include_share_alike=True)
    drugs = page.split('id="drugs"')[1].split("</section>")[0]
    row = drugs.split("Synthdrug gamma")[1].split("</tr>")[0]
    assert "AACT (ClinicalTrials.gov): phase 4" in row and "European Medicines Agency: approved" in row
    assert "PMDA (Japan): approved" in row
    assert re.search(r"ChEMBL: approved <span class=\"mark sa\">Share-alike</span>", row)


# The map: layout, data and script


def test_layout_is_deterministic_and_keeps_nodes_apart():
    nodes = {"disease": {"type": "disease"}}
    edges = []
    for i in range(60):
        nodes[f"g{i}"] = {"type": "gene", "associated": True}
        edges.append({"source": "disease", "target": f"g{i}", "kind": "association"})
    for i in range(25):
        nodes[f"d{i}"] = {"type": "drug"}
        nodes[f"t{i}"] = {"type": "gene", "associated": False}
        edges.append({"source": f"d{i}", "target": f"t{i}", "kind": "drug_target"})
        edges.append({"source": f"d{i}", "target": f"g{i % 3}", "kind": "drug_target"})
    for i in range(30):
        nodes[f"r{i}"] = {"type": "readout"}
        edges.append({"source": "g0", "target": f"r{i}", "kind": "claim"})
    for i in range(15):
        nodes[f"x{i}"] = {"type": "drug"}
        edges.append({"source": f"x{i}", "target": "disease", "kind": "drug_disease"})
    keys = list(nodes)
    a, b = layout(nodes, edges, keys), layout(copy.deepcopy(nodes), copy.deepcopy(edges), list(keys))
    assert a == b and set(a) == set(keys)
    pts = list(a.values())
    assert min(((p[0] - q[0]) ** 2 + (p[1] - q[1]) ** 2) ** 0.5
               for i, p in enumerate(pts) for q in pts[i + 1:]) >= site.DMIN


def test_layout_spread_repeating_fraction_and_check_apart_tolerance():
    ys = site._spread([1038.0, 1039.0, 1039.0], site.ROW_GAP)
    assert len(ys) == 3
    gap = ys[1] - ys[0]
    assert site.DMIN - 1e-6 < gap < site.DMIN

    col_x = 4 * site.COLUMN_GAP
    pos = {f"n{i}": (col_x, y, None) for i, y in enumerate(ys)}
    site._check_apart(pos, ["n0", "n1", "n2"])

    # Exercise the list-cell branch in _check_apart for both repeating-fraction pass and true overlap failure.
    list_pos = {
        "n0": (0.0, ys[0], None),
        "n0_peer": (23.9, 1026.6666666666666, None),
        "n1": (0.0, ys[1], None),
    }
    site._check_apart(list_pos, ["n0", "n0_peer", "n1"])

    with pytest.raises(ValueError, match=rf"closer than {site.DMIN}"):
        site._check_apart({"a": (0.0, 1000.0, None), "b": (0.0, 1023.99, None)}, ["a", "b"])

    with pytest.raises(ValueError, match=rf"closer than {site.DMIN}"):
        site._check_apart(
            {"a": (0.0, 1000.0, None), "peer": (23.9, 995.0, None), "b": (0.0, 1023.99, None)},
            ["a", "peer", "b"],
        )


def test_map_data_parses_and_every_edge_names_existing_nodes(reg, views_sa, tmp_path):
    page = _build(tmp_path, views_sa, reg, include_share_alike=True)
    data = _data(page)
    ids = {n["id"] for n in data["nodes"]}
    assert len(ids) == len(data["nodes"]) and all(x["source"] in ids and x["target"] in ids for x in data["edges"])
    for n in data["nodes"]:
        assert f'data-node="{n["id"]}"' in page
    for x in data["edges"]:
        assert f'data-edge="{x["id"]}"' in page
    assert re.search(r'class="node t-more"[^>]*href="#genes"', page) or "more genes" not in page
    assert sum(n["type"] == "gene" for n in data["nodes"]) <= site.MAP_GENES + len(
        {x["target"] for x in data["edges"] if x["kind"] == "drug_target"})


def test_the_script_uses_only_elements_and_attributes_the_page_has(reg, views_sa, tmp_path):
    page = _build(tmp_path, views_sa, reg, include_share_alike=True)
    [script] = re.findall(r"<script>(.*?)</script>", page, re.S)
    assert script == site.SCRIPT
    markup = page.replace(script, "")
    ids = set(re.findall(r"getElementById\('([^']+)'\)", script)) | set(re.findall(r"\bon\('([^']+)'", script))
    assert ids and all(f'id="{i}"' in markup for i in ids), [i for i in ids if f'id="{i}"' not in markup]
    created = {"data-pick"}
    for attr in set(re.findall(r"data-[a-z-]+", script)) - created:
        assert re.search(rf"<[^>]*\s{attr}[\s=>]", markup), attr
    for cls in ("t-more", "hl", "sel", "dim"):
        assert cls in site.CSS or cls in markup
    for leftover in ("{{", "{e(", "${", "{model", "None", "{SITE", "{n["):
        assert leftover not in script


# Papers page and command


def test_papers_page_from_a_catalogue_fixture(reg, views, tmp_path):
    out = tmp_path / "site"
    build_site([DISEASE], _papers(tmp_path), views, out, reg=reg, catalogue=CATALOGUE)
    page = (out / "papers.html").read_text()
    assert "Tsc2 coordinates H+ transport" in htmllib.unescape(page) and "<i>" not in page and "&lt;i&gt;" not in page
    assert "open_access" not in page and "claims_extracted" not in page
    assert 'href="papers.html"' in (out / "index.html").read_text()
    bad = tmp_path / "bad.csv"
    bad.write_text("pmcid,name\nPMC1,x\n")
    with pytest.raises(ValueError, match="paper_id and title"):
        build_site([DISEASE], _papers(tmp_path / "b"), views, tmp_path / "o2", reg=reg, catalogue=bad)


def test_inputs_are_required(reg, views, tmp_path):
    papers = _papers(tmp_path / "p")
    with pytest.raises(ValueError):
        build_site([], papers, views, tmp_path / "o", reg=reg)
    with pytest.raises(FileNotFoundError):
        build_site([DISEASE], tmp_path / "nope", views, tmp_path / "o", reg=reg)
    with pytest.raises(FileNotFoundError):
        build_site([DISEASE], papers, tmp_path / "no_views", tmp_path / "o", reg=reg)


def test_cli_build_site(views_sa, tmp_path, capsys):
    out = tmp_path / "site"
    papers = _papers(tmp_path / "p")
    assert main(["build-site", SYNTH_DISEASE_RAW, "--papers-root", str(papers), "--views-dir", str(views_sa),
                 "--out-dir", str(out), "--include-share-alike"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["layers"] == ["open_core", "share_alike"] and (out / PAGE).is_file()
    assert summary["diseases"][0]["share_alike_edges"] > 0


# The data contract and the layout switch


def test_export_site_data_writes_checked_structured_json_that_matches_its_schema(reg, views, views_sa, tmp_path):
    import jsonschema
    schema = json.loads(site.SCHEMA_FILE.read_text())
    jsonschema.Draft202012Validator.check_schema(schema)
    table = load_licence_table()
    hidden = {r["original_source"] for layer in ("restricted", "unreviewed") for r in _layer_rows(views, layer)}
    hidden -= {r["original_source"] for r in _layer_rows(views, "open_core") + _layer_rows(views, "share_alike")}
    names = {table[s]["name_on_licence_page"] for s in hidden if s in table} - {"(not listed)", "Open Targets"}
    for flag in (False, True):
        out = tmp_path / f"json{flag}"
        papers = _papers(tmp_path / str(flag))
        summary = site.export_site_data([DISEASE], papers, views_sa, out, include_share_alike=flag, reg=reg)
        data = json.loads((out / f"{SYNTH_DISEASE_RAW}.json").read_text())
        assert list(jsonschema.Draft202012Validator(schema).iter_errors(data)) == []
        index = json.loads((out / "index.json").read_text())
        assert index["diseases"][0]["file"] == f"{SYNTH_DISEASE_RAW}.json" and index["schema_version"] == data["schema_version"]
        v = disease_view(DISEASE, papers, views_sa, "open_core", reg)
        assert summary["diseases"][0]["genes"] == data["stats"]["genes_associated"] == len(
            v["parts"]["genes_associated"]["rows"])
        assert data["map"]["layout"] == "columns" and all("effect" not in r for r in data["regulation"])
        assert data["build"]["share_alike"] is flag and bool(data["share_alike_sources"]) is flag
        layers = {r["layer"] for _, r in site._walk_rows(data) if "layer" in r}
        assert layers == ({"open_core", "share_alike"} if flag else {"open_core"})
        values = " ".join(_strings(data, skip=()))
        for name in names | {"restricted", "unreviewed"}:
            assert not re.search(rf"\b{re.escape(name)}\b", values), name
        for c in data["claims"]:
            assert ("quote" in c) != ("quote_withheld" in c)
        page = site.render_disease_page(data)
        assert _data(page)["nodes"] and 'class="col-head"' in page
        bad = copy.deepcopy(data)
        bad["drugs"][0]["disease_links"][0]["layer"] = "restricted"
        assert list(jsonschema.Draft202012Validator(schema).iter_errors(bad))
    with pytest.raises(ValueError, match="may be rendered"):
        site.export_site_data([DISEASE], _papers(tmp_path / "bad"), views, tmp_path / "bad_out",
                              include_share_alike=True, reg=reg)
    assert not (tmp_path / "bad_out").exists()
    assert main(["export-site-data", SYNTH_DISEASE_RAW, "--papers-root", str(_papers(tmp_path / "cli_p")), "--views-dir",
                 str(views_sa), "--out-dir", str(tmp_path / "cli")]) == 0
    assert (tmp_path / "cli" / f"{SYNTH_DISEASE_RAW}.json").is_file()


def test_quotes_are_absent_from_the_export_when_the_licence_forbids_them(reg, views, tmp_path):
    quote = SYNTH_QUOTE_C01
    site.export_site_data([DISEASE], _papers(tmp_path, "CC-BY-NC-4.0"), views, tmp_path / "o", reg=reg)
    text = (tmp_path / "o" / f"{SYNTH_DISEASE_RAW}.json").read_text()
    assert quote not in text and "does not permit reuse of its text" in text


def test_the_radial_layout_stays_available_behind_the_switch(reg, views_sa, tmp_path, monkeypatch):
    monkeypatch.setattr(site, "LAYOUT", "radial")
    page = _build(tmp_path, views_sa, reg, include_share_alike=True)
    assert 'transform="rotate(' in page and 'class="col-head"' not in page
