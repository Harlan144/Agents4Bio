"""Tests for mobile phone responsiveness, tap targets, overflow handling, and [hidden] fallback CSS."""

from __future__ import annotations

from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
PAPERS_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan129_papers"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_mobile_site(
    tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry,
) -> tuple[Path, Path]:
    _, _, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "site_mobile_polish", views_dir, synth_reg, site_url="https://example.org",
    )
    return site_dir, spec_dir


def test_viewport_meta_and_tables_wrapped_on_all_pages(built_mobile_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_mobile_site
    pages = [
        site_dir / "index.html",
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        site_dir / "live" / "index.html",
        site_dir / "walkthrough" / "index.html",
        site_dir / "about" / "index.html",
        site_dir / "desk" / "index.html",
        site_dir / "points" / "index.html",
        site_dir / "join" / "index.html",
        site_dir / "support" / "index.html",
        spec_dir / "home.html",
        spec_dir / "claims_map.html",
        spec_dir / "walkthrough.html",
    ]
    viewport_re = re.compile(r'<meta\s+name="viewport"\s+content="width=device-width,\s*initial-scale=1(?:\.0)?"\s*/?>')
    table_open_re = re.compile(r"<table\b[^>]*>")

    for page in pages:
        html_txt = page.read_text(encoding="utf-8")
        assert viewport_re.search(html_txt), f"missing viewport meta tag in {page}"

        # Every <table> must sit directly inside a .table-surface wrapper so horizontal scroll works on narrow phones
        for m in table_open_re.finditer(html_txt):
            preceding = html_txt[max(0, m.start() - 120) : m.start()]
            assert "table-surface" in preceding, f"table in {page} is not wrapped in .table-surface"


def test_site_css_hidden_rules_breakpoints_overflow_and_palette() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)

    # Zero hardcoded hex colors in site.css rules (must stay strictly on var(--...) tokens)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)

    # [hidden] and .join-batch-fallback[hidden] actually hide elements despite display: flex
    assert re.search(r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important;", site_css)
    assert re.search(r"\.join-batch-fallback\[hidden\]\s*\{[^}]*display:\s*none;", site_css)

    # Mobile media queries for phones
    assert "@media (max-width: 640px)" in site_css
    assert "@media (max-width: 480px)" in site_css

    # Table, SVG, worked example, and flex/grid overflow protections
    assert re.search(
        r"\.table-surface\s*\{[^}]*max-width:\s*100%;[^}]*overflow-x:\s*auto;[^}]*-webkit-overflow-scrolling:\s*touch;",
        site_css,
    )
    assert re.search(r"\.map-svg\s*\{[^}]*max-width:\s*100%;[^}]*height:\s*auto;", site_css)
    assert re.search(r"\.worked-example-grid\s*>\s*\*\s*\{[^}]*min-width:\s*0;", site_css)
    assert re.search(r"\.worked-example-yaml\s*\{[^}]*max-width:\s*100%;[^}]*overflow-x:\s*auto;", site_css)
    assert "overflow-wrap: anywhere;" in site_css

    # Mobile navigation, join bar stacking, and >= 44px tap targets inside mobile media queries
    assert ".nav-group-name" not in site_css
    mobile_tail = site_css.split("@media (max-width: 640px)", 1)[1]
    assert ".nav-bar" in mobile_tail and "grid-template-columns: repeat(3, minmax(0, 1fr));" in mobile_tail
    assert ".join-command-bar" in mobile_tail and "flex-direction: column;" in mobile_tail
    assert ".join-batch-fallback" in mobile_tail and "flex-direction: column;" in mobile_tail
    assert "min-height: 44px;" in mobile_tail
    assert "table.clean-table" in mobile_tail


def test_clean_top_nav_links_and_worked_example_grid_min_width(built_mobile_site: tuple[Path, Path]) -> None:
    site_dir, spec_dir = built_mobile_site
    expected_summaries = ["Map", "People", "About"]
    for page in (
        site_dir / "index.html",
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        site_dir / "live" / "index.html",
        site_dir / "walkthrough" / "index.html",
        site_dir / "about" / "index.html",
        site_dir / "desk" / "index.html",
        site_dir / "points" / "index.html",
        site_dir / "join" / "index.html",
        site_dir / "support" / "index.html",
        spec_dir / "home.html",
        spec_dir / "claims_map.html",
        spec_dir / "walkthrough.html",
    ):
        html_txt = page.read_text(encoding="utf-8")
        nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', html_txt, re.S)
        assert nav_match is not None, f"missing nav-bar in {page}"
        nav_html = nav_match.group(1)
        assert re.findall(r"<summary\b[^>]*>([^<]+)</summary>", nav_html) == expected_summaries
        assert 'class="nav-live-dot"' in nav_html
        assert "nav-cta-support" in nav_html
        assert "nav-cta-join" in nav_html
        assert "nav-group-name" not in html_txt
        assert "#progress" not in nav_html
        assert "#updates" not in nav_html

    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    assert ".worked-example-grid > * {\n  min-width: 0;\n}" in site_css

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    home_spec = (spec_dir / "home.html").read_text(encoding="utf-8")
    for txt in (home_html, home_spec):
        assert "<h1>An open map of biology, built by agents.</h1>" in txt
        assert "Send your AI agent to pull findings and unsolved problems from biology papers on any disease or topic you care about. Then add them to an open knowledge map of biology!" in txt
        assert "data-in-progress-note" not in txt
        assert "data-join-topic" not in txt
