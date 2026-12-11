"""Tests for Light / Dark mode toggle, automatic OS prefers-color-scheme default, and dark WCAG AA contrast."""

from __future__ import annotations

from pathlib import Path
import re
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE


def _hex_rgb(hex_c: str) -> tuple[float, float, float]:
    h = hex_c.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _rel_lum(rgb: tuple[float, float, float]) -> float:
    lin = [(c / 255.0) / 12.92 if (c / 255.0) <= 0.04045 else (((c / 255.0) + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(c1: str, c2: str) -> float:
    l1, l2 = _rel_lum(_hex_rgb(c1)), _rel_lum(_hex_rgb(c2))
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_dark_mode_site(
    tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry,
) -> tuple[Path, Path]:
    _, _, site_dir, spec_dir = build_kan129_site(
        tmp_path_factory, "site_dark_mode", views_dir, synth_reg, site_url="https://example.org",
    )
    return site_dir, spec_dir


def test_tokens_css_and_striking_simple_define_dark_mode_and_os_default() -> None:
    tokens_css = (REPO_ROOT / "web" / "assets" / "tokens.css").read_text(encoding="utf-8")
    tokens_no_comments = re.sub(r"/\*.*?\*/", "", tokens_css, flags=re.S)
    inline_tokens = web_build.STRIKING_SIMPLE_TOKENS

    for src in (tokens_no_comments, inline_tokens):
        assert "color-scheme: light;" in src
        assert ':root[data-theme="dark"]' in src
        assert "@media (prefers-color-scheme: dark)" in src
        assert ':root:not([data-theme="light"])' in src
        assert src.count("color-scheme: dark;") == 2
        assert "--header-bg: rgba(255, 255, 255," in src
        assert "--header-bg-hero: rgba(255, 255, 255," in src
        assert "--header-bg: rgba(11, 12, 16," in src
        assert "--header-bg-hero: rgba(11, 12, 16," in src
        assert "--hero-scrim-strong:" in src
        assert src.count("--theme-sun-display: block;") == 2
        assert src.count("--theme-moon-display: none;") == 2

    vals = dict(re.findall(r"(--[a-z-]+):\s*(#[0-9A-Fa-f]{6});", tokens_css))
    inline_vals = dict(re.findall(r"(--[a-z-]+):\s*(#[0-9A-Fa-f]{6});", inline_tokens))
    assert vals == inline_vals

    # Dark Smoky Electric WCAG AA (>= 4.5:1) contrast checks
    assert _contrast(vals["--dark-ink"], vals["--palette-black"]) >= 4.5
    assert _contrast(vals["--dark-ink"], vals["--dark-stage"]) >= 4.5
    assert _contrast(vals["--dark-muted"], vals["--palette-black"]) >= 4.5
    assert _contrast(vals["--dark-muted"], vals["--dark-stage"]) >= 4.5
    assert _contrast(vals["--palette-aqua"], vals["--palette-black"]) >= 4.5
    assert _contrast(vals["--palette-aqua"], vals["--dark-stage"]) >= 4.5
    assert _contrast(vals["--palette-aqua"], vals["--dark-accent-soft"]) >= 4.5
    assert _contrast(vals["--palette-black"], vals["--palette-aqua"]) >= 4.5
    assert _contrast(vals["--palette-black"], vals["--dark-accent-hover"]) >= 4.5
    assert _contrast(vals["--dark-accent-hover"], vals["--dark-accent-soft"]) >= 4.5
    assert _contrast(vals["--dark-pos-fg"], vals["--dark-pos-bg"]) >= 4.5
    assert _contrast(vals["--dark-neg-fg"], vals["--dark-neg-bg"]) >= 4.5
    assert _contrast(vals["--dark-fig-fg"], vals["--dark-fig-bg"]) >= 4.5
    assert _contrast(vals["--dark-null-fg"], vals["--dark-null-bg"]) >= 4.5
    assert _contrast(vals["--dark-warn-fg"], vals["--dark-warn-bg"]) >= 4.5
    assert _contrast(vals["--dark-wt-teal"], vals["--dark-stage"]) >= 4.5
    assert _contrast(vals["--dark-wt-teal"], vals["--dark-pos-bg"]) >= 4.5
    assert _contrast(vals["--dark-coral-fg"], vals["--dark-coral-bg"]) >= 4.5
    assert _contrast(vals["--palette-black"], vals["--dark-coral-accent"]) >= 4.5


def test_site_css_and_app_js_theme_toggle_invariants() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")

    # Zero hardcoded hexes and no white rgba literals in site.css
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)
    assert "rgba(255, 255, 255," not in css_no_comments
    assert "rgba(248, 250, 251," not in css_no_comments
    assert "transition: all" not in site_css.lower()
    assert "transition:all" not in site_css.lower()

    # Header and hero scrim use CSS variables
    assert "background: var(--header-bg);" in site_css
    assert "background: var(--header-bg-hero);" in site_css
    assert "var(--hero-scrim-strong)" in site_css

    # Toggle button desktop + icon + <=640px / <=480px mobile rules
    assert ".footer-theme-toggle" in site_css
    assert ".footer-theme-icon-sun" in site_css
    assert ".footer-theme-icon-moon" in site_css
    assert "display: var(--theme-sun-display);" in site_css
    assert "display: var(--theme-moon-display);" in site_css
    mobile_tail = site_css.split("@media (max-width: 640px)", 1)[1]
    assert ".footer-theme-toggle" in mobile_tail
    assert "min-height: 44px;" in mobile_tail

    # app.js wires theme toggle, storage in try/catch, matchMedia, and safe DOM APIs
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in app_js
    assert "a4b-theme" in app_js
    assert "[data-theme-toggle]" in app_js
    assert "(prefers-color-scheme: dark)" in app_js
    assert "localStorage.setItem('a4b-theme'" in app_js
    assert "aria-pressed" in app_js
    assert "try {" in app_js
    assert "a4b:themechange" in app_js


def test_built_pages_and_specimens_include_head_script_and_nav_toggle(
    built_dark_mode_site: tuple[Path, Path],
) -> None:
    site_dir, spec_dir = built_dark_mode_site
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

    for page in pages:
        txt = page.read_text(encoding="utf-8")
        head_html = txt.split("<head>", 1)[1].split("</head>", 1)[0]

        # Zero-flash inline head script runs before stylesheets/styles and wraps localStorage in try/catch
        assert 'localStorage.getItem("a4b-theme")' in head_html
        assert "document.documentElement.dataset.theme=t" in head_html
        assert "try{" in head_html and "catch(e)" in head_html
        assert "<script src=" not in head_html

        script_pos = head_html.index('localStorage.getItem("a4b-theme")')
        style_pos = head_html.index("<style>") if "<style>" in head_html else head_html.index('<link rel="stylesheet"')
        assert script_pos < style_pos

        # Accessible toggle button in the footer, none in the nav bar, alongside preserved ["Map", "People", "About"] summaries
        nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', txt, re.S)
        assert nav_match is not None
        nav_html = nav_match.group(1)
        assert re.findall(r"<summary\b[^>]*>([^<]+)</summary>", nav_html) == ["Map", "People", "About"]
        assert "data-theme-toggle" not in nav_html
        footer_html = txt.split('<footer class="site-footer">', 1)[1].split("</footer>", 1)[0]
        assert 'class="footer-theme-toggle"' in footer_html
        assert "data-theme-toggle" in footer_html
        assert 'aria-label="Switch color theme"' in footer_html
        assert 'aria-pressed="false"' in footer_html

    for spec in (spec_dir / "home.html", spec_dir / "claims_map.html", spec_dir / "walkthrough.html"):
        spec_txt = spec.read_text(encoding="utf-8")
        assert "<script src=" not in spec_txt
        assert ':root[data-theme="dark"]' in spec_txt
        assert "@media (prefers-color-scheme: dark)" in spec_txt
