"""KAN-257: home page restyle (header outside the hero wrapper, simpler claim map, notes off the home page, hero graph)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re

import pytest

from test_home_streamline_and_hero_network import built_streamlined_site  # noqa: F401
import web.build as web_build

pytestmark = pytest.mark.usefixtures("no_network")

REPO_ROOT = Path(__file__).resolve().parents[1]
ASSETS = REPO_ROOT / "web" / "assets"
RULE_NOTE = "Each paper entry counts for"
MAINTAINER_NOTE = "Project maintainer entries are omitted from the leaderboard."
TOP_NOTE_RE = re.compile(r"Showing top \d+ of \d+ contributors\.")
CLAIM_PARTS = ("m-bw", "m-sbp", "m-fig2b", "m-crp", "m-hdl")


def _pages(built: tuple[Path, Path, Path]) -> dict[str, str]:
    _, site_dir, _ = built
    return {
        "home": (site_dir / "index.html").read_text(encoding="utf-8"),
        "walkthrough": (site_dir / "walkthrough" / "index.html").read_text(encoding="utf-8"),
        "points": (site_dir / "points" / "index.html").read_text(encoding="utf-8"),
    }


def test_header_sits_before_the_hero_wrapper(built_streamlined_site) -> None:  # noqa: F811
    home = _pages(built_streamlined_site)["home"]
    wrapper = '<div class="hero-backdrop-wrap hero-band">'
    assert home.count(wrapper) == 1
    assert home.count('<header class="site-header">') == 1
    assert home.index('<header class="site-header">') < home.index(wrapper)
    wrapper_html = home.split(wrapper, 1)[1].split("<main", 1)[0]
    assert "<header" not in wrapper_html
    assert "data-hero-canvas" in wrapper_html


def test_home_notes_removed_but_kept_on_points(built_streamlined_site) -> None:  # noqa: F811
    pages = _pages(built_streamlined_site)
    contributors = pages["home"].split('<section id="contributors"', 1)[1].split("</section>", 1)[0]
    assert RULE_NOTE not in contributors
    assert MAINTAINER_NOTE not in contributors
    assert not TOP_NOTE_RE.search(contributors)
    assert RULE_NOTE not in pages["home"]
    assert RULE_NOTE in pages["points"]


def test_points_table_block_notes_follow_with_notes_flag(built_streamlined_site) -> None:  # noqa: F811
    exp_dir, _, _ = built_streamlined_site
    points_doc = json.loads((exp_dir / "points.json").read_text(encoding="utf-8"))
    points_doc = copy.deepcopy(points_doc)
    maintainer = sorted(web_build.LEADERBOARD_EXCLUDED_CONTRIBUTORS)[0]
    points_doc["rows"].append({**points_doc["rows"][0], "contributor": maintainer, "contributor_label": maintainer})

    with_notes = web_build._render_points_table_block(points_doc, max_rows=5)
    assert RULE_NOTE in with_notes
    assert MAINTAINER_NOTE in with_notes
    assert TOP_NOTE_RE.search(with_notes)

    without_notes = web_build._render_points_table_block(points_doc, max_rows=5, with_notes=False)
    assert RULE_NOTE not in without_notes
    assert MAINTAINER_NOTE not in without_notes
    assert not TOP_NOTE_RE.search(without_notes)
    assert "<table" in without_notes


@pytest.mark.parametrize("page", ["home", "walkthrough"])
def test_claim_map_keeps_hooks_and_is_simpler(built_streamlined_site, page: str) -> None:  # noqa: F811
    html = _pages(built_streamlined_site)[page]
    svg = re.search(r'<svg class="map-svg wt-graph-svg".*?</svg>', html, re.S)
    assert svg is not None
    svg_html = svg.group(0)
    for n in range(1, 6):
        assert f'data-wt-node="{n}"' in svg_html
        assert f'data-wt-trigger="{n}"' in svg_html
        assert f'data-wt-edge="{n}"' in svg_html
    for part in CLAIM_PARTS:
        assert svg_html.count(f'data-map-part="{part}"') == 2
    for marker in ("wt-arrow-coral", "wt-arrow-teal", "wt-arrow-null"):
        assert f'<marker id="{marker}"' in svg_html
    assert svg_html.count('role="button" tabindex="0"') == 5
    assert "Semaglutide 2.4 mg" in svg_html
    assert 'viewBox="0 0 600 250"' in svg_html

    assert "<h3>Claims on the map</h3>" in html
    assert "Click any node or edge target" not in html
    assert "wt-popup-kicker" not in html
    assert "Synced with graph" not in html
    assert html.count('<details class="wt-claim-more"><summary>Fields</summary>') == 5
    assert html.count("<summary>YAML record</summary>") == 5
    assert "Peek at structured YAML fields" not in html
    for n in range(1, 6):
        pane = html.split(f'data-wt-anatomy="{n}"', 1)[1].split("</details>", 2)
        assert 'class="wt-anatomy-pills"' in pane[0]


def test_app_js_has_hero_graph_and_walkthrough_scroll_fix() -> None:
    app_js = (ASSETS / "app.js").read_text(encoding="utf-8")
    assert "[data-hero-canvas]" in app_js
    assert "hero-zoom" not in app_js
    assert "createElement('button')" not in app_js.split("// 2. Sticky header scrolled surface separation", 1)[0]
    assert "sheet.scrollBy(" in app_js
    assert "scrollHeight > sheet.clientHeight" in app_js
    assert "if (!e.ctrlKey && !e.metaKey) return;" in app_js
    max_made = re.search(r"\bMAX_MADE\s*=\s*(\d+)\s*;", app_js)
    assert max_made is not None and int(max_made.group(1)) <= 300
    assert "made.length > MAX_MADE" in app_js


def test_site_css_has_logo_and_full_screen_hero_rules() -> None:
    css = (ASSETS / "site.css").read_text(encoding="utf-8")
    hero_rule = re.search(r"\.hero-opening-home\s*\{([^}]+)\}", css).group(1)
    assert "min-height: calc(100vh - 64px);" in hero_rule
    assert "min-height: calc(100svh - 64px);" in hero_rule
    assert "display: flex;" in hero_rule
    assert "flex-direction: column;" in hero_rule
    for root in (':root[data-theme="light"]', ':root:not([data-theme="dark"])'):
        assert f"{root} .brand-icon {{ border-radius: 0; overflow: visible; }}" in css
        assert f"{root} .brand-icon rect {{ fill: none; }}" in css
        assert f"{root} .brand-icon g {{ stroke: var(--accent); }}" in css
        assert f"{root} .brand-icon circle:nth-of-type(3) {{ fill: var(--brand-emerald); }}" in css
        assert f"{root} .brand-icon circle:last-of-type {{ fill: var(--coral-accent); }}" in css
    assert "transform: scale(1.45);" in css
    assert "transform-origin: 32px 32px;" in css
    light_block = css[css.index("@media (prefers-color-scheme: light)"):]
    light_block = light_block[: light_block.index(".brand-wordmark")]
    assert "transform: scale(1.45);" in light_block
    assert ".hero-opening-home > h1 { margin-top: auto; }" in css
    strip_rule = re.search(r"\.hero-opening-home \.agent-strip\s*\{([^}]+)\}", css).group(1)
    assert "margin-top: auto;" in strip_rule
    stack = css[css.index("@media (max-width: 1080px)"):]
    assert ".wt-reader-grid { grid-template-columns: minmax(0, 1fr);" in stack[: stack.index("@media (max-width: 720px)")]


def test_claim_cards_have_no_padding() -> None:
    css = re.sub(r"/\*.*?\*/", "", (ASSETS / "site.css").read_text(encoding="utf-8"), flags=re.S)
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        names = {name.strip() for name in selector.split(",")}
        if names & {".wt-graph-card", ".wt-anatomy-card"}:
            assert not re.search(r"(^|;)\s*padding\s*:", body), selector.strip()


def test_unboxed_sections_and_phone_copy_button() -> None:
    css = (ASSETS / "site.css").read_text(encoding="utf-8")
    page_section = re.search(r"(?m)^\.page-section\s*\{([^}]*)\}", css).group(1)
    assert "border" not in page_section
    assert re.search(r"\.metric-item \+ \.metric-item\s*\{[^}]*border-left:\s*1px", css) is None
    phone = css[css.index("@media (max-width: 640px) {\n  .hero-opening-home .join-command-text"):]
    phone_button = re.search(r"\.hero-opening-home \.join-command-bar \.btn-primary\s*\{([^}]+)\}", phone).group(1)
    assert "min-height: 48px;" in phone_button
