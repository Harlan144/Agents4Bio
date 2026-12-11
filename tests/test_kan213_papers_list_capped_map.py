"""KAN-213: Papers list browsing page (`papers/index.html`) and capped Map preview (`MAP_PREVIEW_LINK_CAP`)."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"
HOSTILE = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>&acct"


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def views(views_dir: Path) -> Path:
    return views_dir

from conftest import write_paper_entry


def _write_v02_entry(
    papers_root: Path,
    paper_id: str,
    n_claims: int,
    *,
    contributor: str | None,
    title: str | None = None,
    journal: str | None = "FAKE Journal",
    year: int | None = 2026,
    doi: str | None = None,
    use_pmcid: bool = True,
) -> Path:
    return write_paper_entry(
        papers_root, paper_id, n_claims=n_claims, contributor=contributor, model="fake-model-1",
        title=title or f"FAKE study on {paper_id}", journal=journal, year=year, doi=doi,
        use_pmcid=use_pmcid, include_context_disease=False, disease_id=None,
        disease_label="FAKE_DISEASE_A", comparator_label="FAKE_HEALTHY_GROUP",
        empty_context_when_zero_claims=True,
    )


def test_papers_list_page_rows_links_search_table_surface_and_indexing(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(
        papers_root,
        "PMC0000951",
        4,
        contributor="Fake_Alice",
        title="FAKE alpha study",
        journal="Journal of Synthetic Biology",
        year=2025,
    )
    e2 = _write_v02_entry(
        papers_root,
        "PMC0000952",
        2,
        contributor="fake_alice",
        title="FAKE beta study",
        journal="Open Assay Letters",
        year=2026,
        doi="10.1234/fake.952",
        use_pmcid=False,
    )
    e3 = _write_v02_entry(
        papers_root,
        "PMC0000953",
        1,
        contributor=None,
        title="FAKE unattributed study",
        journal=None,
        year=2024,
    )
    e4 = _write_v02_entry(
        papers_root,
        "PMC0000954",
        1,
        contributor=HOSTILE,
        title=HOSTILE,
        journal=HOSTILE,
        year=2026,
    )
    for d in (e1, e2, e3, e4):
        assert validate_entry(d, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        site_url="https://agents4bio.com",
        github_repo="example-org/Agents4Bio",
        built_at="2026-12-04 18:30 UTC",
    )

    papers_html_path = site_dir / "papers" / "index.html"
    assert papers_html_path.is_file()
    papers_html = papers_html_path.read_text(encoding="utf-8")

    # Canonical URL + indexable (no robots noindex) + OG URL + viewport
    assert "noindex" not in papers_html.lower()
    assert '<meta name="robots"' not in papers_html.lower()
    assert '<link rel="canonical" href="https://agents4bio.com/papers/" />' in papers_html
    assert '<meta property="og:url" content="https://agents4bio.com/papers/" />' in papers_html
    assert '<meta name="viewport" content="width=device-width, initial-scale=1.0" />' in papers_html

    # Top nav includes Map dropdown with Papers active on papers/index.html
    nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', papers_html, re.S)
    assert nav_match is not None
    nav_html = nav_match.group(1)
    assert re.findall(r"<summary\b[^>]*>([^<]+)</summary>", nav_html) == ["Map", "People", "About"]
    assert '<summary class="nav-drop-summary is-active">Map</summary>' in nav_html
    assert '<a href="../papers/index.html" class="is-active">' in nav_html

    # Table wrapped in .table-surface + search controls wired in app.js
    assert '<div class="table-surface">\n          <table id="papers-list-table" class="clean-table">' in papers_html
    assert 'id="papers-list-filter"' in papers_html
    assert 'id="papers-list-count"' in papers_html
    assert "4 of 4 papers" in papers_html
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    assert "papers-list-filter" in app_js and "papers-list-table" in app_js

    # Row contents: PMC & DOI links, journal & year, claims count, contributor links, GitHub entry links
    assert 'href="https://pmc.ncbi.nlm.nih.gov/articles/PMC0000951/"' in papers_html
    assert "FAKE alpha study" in papers_html
    assert "Journal of Synthetic Biology &middot; 2025" in papers_html
    assert "<td>4</td>" in papers_html

    assert 'href="https://doi.org/10.1234/fake.952"' in papers_html
    assert "FAKE beta study" in papers_html
    assert "Open Assay Letters &middot; 2026" in papers_html

    assert '<a class="code-id contributor-link" href="../contributors/fake_alice/index.html">Fake_Alice</a>' in papers_html
    assert '<a class="code-id contributor-link" href="../contributors/fake_alice/index.html">fake_alice</a>' in papers_html
    assert '<span class="muted">Not recorded</span>' in papers_html

    assert (
        '<a href="https://github.com/example-org/Agents4Bio/tree/main/papers/PMC0000/PMC0000951" '
        'target="_blank" rel="noopener noreferrer">papers/PMC0000/PMC0000951</a>'
    ) in papers_html

    # XSS escaping on hostile title, journal, contributor
    assert "<script>alert(2)</script>" not in papers_html
    assert "<img src=x" not in papers_html
    assert web_build.e(HOSTILE) in papers_html

    # Every relative href/src on papers/index.html resolves to a real file
    for attr_val in re.findall(r'(?:src|href)="([^"]+)"', papers_html):
        if not attr_val.startswith("https://"):
            clean_rel = attr_val.split("#", 1)[0].split("?", 1)[0]
            if clean_rel:
                assert (papers_html_path.parent / clean_rel).resolve().is_file(), f"broken {attr_val!r}"

    # Without --github-repo, entry path stays plain text (not a broken link)
    site_no_repo = tmp_path / "dist_no_repo"
    web_build.build_first_slice(exp_dir, site_no_repo, repo_root=REPO_ROOT, github_repo="")
    papers_no_repo = (site_no_repo / "papers" / "index.html").read_text(encoding="utf-8")
    assert '<span class="muted">papers/PMC0000/PMC0000951</span>' in papers_no_repo
    papers_no_repo_table = papers_no_repo.split('<table id="papers-list-table"', 1)[1].split("</table>", 1)[0]
    assert "https://github.com/" not in papers_no_repo_table


def _make_synthetic_claims_map(n_edges: int, n_single: int) -> dict:
    """Build a schema-valid claims_map.json with `n_edges` 2-paper edges and `n_single` 1-paper claims."""
    nodes = [
        {
            "id": "n:hub",
            "kind": "gene",
            "kind_label": "Gene",
            "key": "ILLGENE:0000",
            "label": "HubGene",
            "has_registry_id": True,
            "n_claims": n_edges * 2 + n_single,
            "n_papers": 10,
        }
    ]
    links = []
    # Put single-paper claims FIRST in input order with high claim counts to verify sorting always puts 2+ paper edges first
    for i in range(n_single):
        nid = f"n:single_{i:04d}"
        # Give earlier items higher node connectivity/claims so selection is deterministic
        node_claims = 500 - i if i < 200 else 1
        nodes.append(
            {
                "id": nid,
                "kind": "gene",
                "kind_label": "Gene",
                "key": f"ILLGENE:S{i:04d}",
                "label": f"SingleTarget-{i:04d}",
                "has_registry_id": True,
                "n_claims": node_claims,
                "n_papers": 1,
            }
        )
        n_claims_on_link = 25 if i < 10 else (5 if i < 195 else 1)
        links.append(
            {
                "key": f"lk:single_{i:04d}",
                "source": "n:hub",
                "target": nid,
                "directed": True,
                "predicate_family": "regulates",
                "predicate_family_label": "regulates",
                "context": {},
                "n_claims": n_claims_on_link,
                "n_papers": 1,
                "papers": [
                    {
                        "paper_id": f"SYN-S-{i:04d}",
                        "year": 2025,
                        "dataset_ids": None,
                        "claims": [
                            {
                                "claim_id": f"SS{i:04d}.c01",
                                "predicate": "activates",
                                "predicate_label": "activates",
                                "direction": "increase",
                                "direction_label": "increase",
                                "significance": "significant",
                                "significance_label": "statistically significant",
                            }
                        ],
                    }
                ],
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            }
        )

    for j in range(n_edges):
        nid = f"n:edge_{j:04d}"
        nodes.append(
            {
                "id": nid,
                "kind": "gene",
                "kind_label": "Gene",
                "key": f"ILLGENE:E{j:04d}",
                "label": f"EdgeTarget-{j:04d}",
                "has_registry_id": True,
                "n_claims": 2,
                "n_papers": 2,
            }
        )
        links.append(
            {
                "key": f"lk:edge_{j:04d}",
                "source": "n:hub",
                "target": nid,
                "directed": True,
                "predicate_family": "regulates",
                "predicate_family_label": "regulates",
                "context": {},
                "n_claims": 2,
                "n_papers": 2,
                "papers": [
                    {
                        "paper_id": f"SYN-E1-{j:04d}",
                        "year": 2024,
                        "dataset_ids": [f"ILLDS-A{j:04d}"],
                        "claims": [
                            {
                                "claim_id": f"SE1{j:04d}.c01",
                                "predicate": "activates",
                                "predicate_label": "activates",
                                "direction": "increase",
                                "direction_label": "increase",
                                "significance": "significant",
                                "significance_label": "statistically significant",
                            }
                        ],
                    },
                    {
                        "paper_id": f"SYN-E2-{j:04d}",
                        "year": 2025,
                        "dataset_ids": [f"ILLDS-B{j:04d}"],
                        "claims": [
                            {
                                "claim_id": f"SE2{j:04d}.c01",
                                "predicate": "activates",
                                "predicate_label": "activates",
                                "direction": "increase",
                                "direction_label": "increase",
                                "significance": "significant",
                                "significance_label": "statistically significant",
                            }
                        ],
                    },
                ],
                "directions": ["increase"],
                "directions_agree": True,
                "independence_rule": "different_datasets",
                "status": "edge",
            }
        )

    total = n_edges + n_single
    return {
        "schema_version": "0.1",
        "independence_rules": {
            "different_datasets": "Two or more claims resting on distinct deposited dataset accessions.",
            "different_paper_ids": "Two or more distinct paper IDs where no shared dataset accession links them.",
        },
        "authors": "Synthetic claims map test fixture.",
        "counts": {
            "claims": sum(lk["n_claims"] for lk in links),
            "nodes": len(nodes),
            "links": total,
            "edge": n_edges,
            "claim": n_single,
            "links_by_independence_rule": {"different_datasets": n_edges, "different_paper_ids": n_single},
            "left_out": 0,
        },
        "nodes": nodes,
        "links": links,
        "left_out": [],
    }


def test_map_preview_cap_prioritizes_multi_paper_links_and_labels_preview(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    assert web_build.MAP_PREVIEW_LINK_CAP == 200

    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000961", 2, contributor="fake_alice")
    assert validate_entry(e1, reg=reg) == []
    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    # 1. Under-cap map still labels itself a preview and links to Papers
    site_small = tmp_path / "dist_small"
    web_build.build_first_slice(exp_dir, site_small, repo_root=REPO_ROOT)
    small_map_html = (site_small / "map" / "index.html").read_text(encoding="utf-8")
    assert 'data-map-preview-banner="preview"' in small_map_html
    assert "Map preview" in small_map_html
    assert f"capped at {web_build.MAP_PREVIEW_LINK_CAP} links so the page stays fast" in small_map_html
    assert 'href="../papers/index.html">Papers</a> for the full list' in small_map_html

    # 2. Over-cap synthetic claims_map (>200 links): 8 multi-paper edges + 240 single-paper claims = 248 links
    cm_doc = _make_synthetic_claims_map(n_edges=8, n_single=240)
    cm_path = tmp_path / "large_claims_map.json"
    cm_path.write_text(json.dumps(cm_doc), encoding="utf-8")

    site_large = tmp_path / "dist_large"
    web_build.build_first_slice(
        exp_dir,
        site_large,
        repo_root=REPO_ROOT,
        claims_map_override=cm_path,
    )
    large_map_html = (site_large / "map" / "index.html").read_text(encoding="utf-8")

    # Preview banner clearly announces capped preview
    assert 'data-map-preview-banner="capped"' in large_map_html
    assert "Showing top 200 of 248 map links (multi-paper links prioritized) &mdash; preview." in large_map_html
    assert "Preview of top 200 of 248 links" in large_map_html
    assert 'href="../papers/index.html">Papers</a> for the full list' in large_map_html

    # Total rendered rows <= MAP_PREVIEW_LINK_CAP (specifically 200), with all 8 multi-paper edges first
    rendered_statuses = re.findall(r'data-cmap-link data-cmap-status="(edge|claim)"', large_map_html)
    assert len(rendered_statuses) == web_build.MAP_PREVIEW_LINK_CAP
    assert rendered_statuses[:8] == ["edge"] * 8
    assert rendered_statuses[8:] == ["claim"] * (web_build.MAP_PREVIEW_LINK_CAP - 8)

    # Every multi-paper edge target is present; low-ranked single-paper tail targets are omitted
    for j in range(8):
        assert f"EdgeTarget-{j:04d}" in large_map_html
    assert "SingleTarget-0000" in large_map_html
    assert "SingleTarget-0239" not in large_map_html

    # Ledger counts match rendered preview rows; top summary metrics still reflect full map counts (248)
    assert "200 of 200 links shown" in large_map_html
    assert "All (200)" in large_map_html
    assert "Edges: 2+ papers (8)" in large_map_html
    assert "Single-paper (192)" in large_map_html
    assert '<div class="metric-value">248</div>' in large_map_html

    # Direct helper check: 2+ paper links with status='claim' still sort ahead of single-paper links
    nodes_by_id = {n["id"]: n for n in cm_doc["nodes"]}
    extra_multi_claim = dict(cm_doc["links"][0])
    extra_multi_claim["key"] = "lk:multi_paper_claim"
    extra_multi_claim["n_papers"] = 2
    extra_multi_claim["n_claims"] = 2
    extra_multi_claim["status"] = "claim"
    selected, capped = web_build._select_map_preview_links([cm_doc["links"][1], extra_multi_claim], nodes_by_id, cap=1)
    assert capped is True
    assert [lk["key"] for lk in selected] == ["lk:multi_paper_claim"]


def test_site_css_keeps_zero_hex_colors_and_maps_preview_banner() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)
    assert ".map-preview-banner" in site_css
