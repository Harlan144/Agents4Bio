"""KAN-226: Streamlined 4-section Home page + interactive right-weighted hero pathway network."""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import socket
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


def _write_v02_entry(papers_root: Path, paper_id: str, contributor: str, n_claims: int = 1) -> Path:
    dest = papers_root / paper_id[:7] / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "doi": None,
        "title": f"FAKE study for {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {"contributor": contributor, "agent": "fake-agent", "model": "fake-model"},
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
            "disease_state": {"kind": "disease", "id": DISEASE, "label": "lymphangioleiomyomatosis"},
        }
    ]
    experiments = [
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
    claims = [
        {
            "claim_id": f"c{i + 1:02d}",
            "subject": {"kind": "rna", "label": f"FAKE_GENE_{i + 1}"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "id": DISEASE, "label": "lymphangioleiomyomatosis"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_CONTROL"}},
            "context_id": "ctx1",
            "significance": "not_reported",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results"},
        }
        for i in range(n_claims)
    ]
    (dest / "paper.yaml").write_text(yaml.safe_dump(paper_doc, sort_keys=False), encoding="utf-8")
    (dest / "experiments.yaml").write_text(
        yaml.safe_dump({**head, "models": [], "contexts": contexts, "experiments": experiments}, sort_keys=False),
        encoding="utf-8",
    )
    (dest / "claims.yaml").write_text(
        yaml.safe_dump({**head, "claims": claims, "citations": []}, sort_keys=False),
        encoding="utf-8",
    )
    return dest


@pytest.fixture(scope="module")
def built_streamlined_site(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    base = tmp_path_factory.mktemp("kan226_home")
    tables_dir = base / "tables"
    views_dir = base / "views"
    papers_root = base / "papers"
    exp_dir = base / "export"
    site_dir = base / "dist"
    spec_dir = base / "specimens"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])

    # Create 7 contributors with distinct scores to verify Top-5 truncation on Home vs full list on Points
    contributors = [
        ("fake_contrib_01", 8),
        ("fake_contrib_02", 7),
        ("fake_contrib_03", 6),
        ("fake_contrib_04", 5),
        ("fake_contrib_05", 4),
        ("fake_contrib_06", 2),
        ("fake_contrib_07", 1),
    ]
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    for idx, (handle, n_claims) in enumerate(contributors, start=1):
        entry = _write_v02_entry(papers_root, f"PMC000097{idx}", contributor=handle, n_claims=n_claims)
        assert validate_entry(entry, reg=reg) == []

    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg)
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-05 12:00 UTC",
        site_url="https://agents4bio.com",
    )
    web_build.build_single_file_specimens(
        exp_dir,
        spec_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-05 12:00 UTC",
        site_url="https://agents4bio.com",
    )
    return exp_dir, site_dir, spec_dir


def test_home_four_section_structure_and_removed_sections(
    built_streamlined_site: tuple[Path, Path, Path],
) -> None:
    _, site_dir, spec_dir = built_streamlined_site
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    home_spec = (spec_dir / "home.html").read_text(encoding="utf-8")
    wt_html = (site_dir / "walkthrough" / "index.html").read_text(encoding="utf-8")

    ordered_markers = [
        'class="hero-backdrop-wrap hero-band"',
        'class="hero-graph-bg" data-hero-canvas',
        'class="hero-opening hero-opening-home"',
        'class="join-command-bar"',
        'class="metrics-row hero-metrics-row"',
        'id="walkthrough"',
        'id="home-snapshot"',
        'id="contributors"',
        'id="explore"',
    ]
    positions = [home_html.index(m) for m in ordered_markers]
    assert positions == sorted(positions), f"Home sections out of order: {positions}"

    for removed_marker in (
        'id="records"',
        'id="updates"',
        'id="where-to-start"',
        'id="progress"',
        "Browse exported diseases, papers, and sources",
        "Check verdict not available yet",
        'id="worked-example"',
        'class="join-env-note"',
        'class="join-batch-fallback"',
        "Batch / spare quota:",
    ):
        assert removed_marker not in home_html, f"unexpected {removed_marker!r} on Home"
        assert removed_marker not in home_spec, f"unexpected {removed_marker!r} in home.html specimen"

    for removed_home in ("Multiple papers", "Contribute 1 paper", "data-join-mode="):
        assert removed_home not in home_html
        assert removed_home not in home_spec
    for expected_home in (
        "Read https://agents4bio.com/join.txt and follow it.",
        "to add 1 paper, a batch, or set up a recurring run.",
    ):
        assert expected_home in home_html
        assert expected_home in home_spec

    # Dedicated Walkthrough page preserves the full worked example
    assert 'id="worked-example"' in wt_html


def test_home_top5_contributors_and_explore_portal_cards(
    built_streamlined_site: tuple[Path, Path, Path],
) -> None:
    _, site_dir, _ = built_streamlined_site
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")

    contrib_sec = home_html.split('<section id="contributors"', 1)[1].split("</section>", 1)[0]
    tbody_match = re.search(r"<tbody>(.*?)</tbody>", contrib_sec, re.S)
    assert tbody_match is not None
    home_rows = re.findall(r"<tr>(.*?)</tr>", tbody_match.group(1), re.S)
    assert len(home_rows) == 5
    for i in range(1, 6):
        assert f"fake_contrib_0{i}" in contrib_sec
    assert "fake_contrib_06" not in contrib_sec
    assert "fake_contrib_07" not in contrib_sec
    assert "Showing top 5 of 7 contributors." not in contrib_sec
    assert '<a href="points/index.html" style="font-size:var(--text-sm);">Full leaderboard &rarr;</a>' in contrib_sec

    # Points page retains the full 7-contributor leaderboard
    pts_tbody = re.search(r"<tbody>(.*?)</tbody>", points_html, re.S)
    assert pts_tbody is not None
    assert len(re.findall(r"<tr>(.*?)</tr>", pts_tbody.group(1), re.S)) == 7

    # Right snapshot column: portal cards for Claims map and Papers (Diseases unlinked before launch)
    explore_sec = home_html.split('<section id="explore"', 1)[1].split("</section>", 1)[0]
    assert 'href="map/index.html"' in explore_sec
    assert "<h3>Claims map</h3>" in explore_sec
    assert 'href="papers/index.html"' in explore_sec
    assert "<h3>Papers</h3>" in explore_sec
    assert "Last updated" not in explore_sec
    assert "2026-12-05" not in explore_sec
    assert "Last built 2026-12-05 &middot;" in home_html
    assert "12:00 UTC" not in home_html
    assert 'href="desk/index.html"' not in explore_sec
    assert "<h3>Diseases</h3>" not in explore_sec
    assert "Not available yet" not in explore_sec


def test_home_points_none_fallback_renders_cleanly(
    tmp_path: Path, built_streamlined_site: tuple[Path, Path, Path]
) -> None:
    exp_dir, _, _ = built_streamlined_site
    exp_no_pts = tmp_path / "exp_no_pts"
    shutil.copytree(exp_dir, exp_no_pts)
    (exp_no_pts / "points.json").unlink()
    idx = json.loads((exp_no_pts / "index.json").read_text(encoding="utf-8"))
    idx.pop("points", None)
    (exp_no_pts / "index.json").write_text(json.dumps(idx, indent=1), encoding="utf-8")

    out_dir = tmp_path / "dist_no_pts"
    web_build.build_first_slice(exp_no_pts, out_dir, repo_root=REPO_ROOT)
    home_html = (out_dir / "index.html").read_text(encoding="utf-8")
    contrib_sec = home_html.split('<section id="contributors"', 1)[1].split("</section>", 1)[0]
    assert "Not available yet" in contrib_sec
    assert "points.json" in contrib_sec


def test_hero_network_js_and_css_invariants() -> None:
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")

    # Zero innerHTML anywhere in app.js
    assert "innerHTML" not in app_js

    # Pointer interactivity, cascading pulses, and lifecycle controls in app.js
    for tok in (
        "[data-hero-canvas]",
        ".hero-band",
        "pointermove",
        "pointerdown",
        "pointerup",
        "pointercancel",
        "glows",
        "GLOW_MS",
        "IntersectionObserver",
        "visibilitychange",
        "prefers-reduced-motion",
        "'15, 118, 110'",
        "'30, 122, 118'",
        "'232, 93, 74'",
    ):
        assert tok in app_js, f"missing {tok!r} in web/assets/app.js"
    assert "20, 184, 166" not in app_js

    # Centered Home hero with soft radial backdrop and responsive snapshot CSS (zero hex colors)
    hero_home_m = re.search(r"\.hero-opening-home\s*\{([^}]+)\}", site_css)
    assert hero_home_m is not None
    hero_home_body = hero_home_m.group(1)
    assert "text-align: left" not in hero_home_body
    assert "max-width: 680px" not in hero_home_body
    assert "radial-gradient(" in hero_home_body
    assert ".home-snapshot-grid" in site_css
    assert ".portal-card" in site_css
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)

    # Homepage copy bar and paste hint (rendered without .join-widget) must stay selectable and keep cursor: auto
    pointerdown_m = re.search(
        r"band\.addEventListener\('pointerdown',\s*function\s*\(e\)\s*\{.*?e\.target\.closest\('([^']+)'\)",
        app_js,
        flags=re.S,
    )
    assert pointerdown_m is not None
    skip_selectors = {s.strip() for s in pointerdown_m.group(1).split(",")}
    assert {".join-widget", ".join-command-bar", ".join-paste-hint", ".agent-strip"} <= skip_selectors

    cursor_auto_selectors = {
        part.strip()
        for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css_no_comments)
        if re.search(r"\bcursor\s*:\s*auto\b", body)
        for part in sel.split(",")
    }
    assert {
        ".hero-band .join-widget",
        ".hero-band .join-command-bar",
        ".hero-band .join-paste-hint",
        ".hero-band .agent-strip",
    } <= cursor_auto_selectors
