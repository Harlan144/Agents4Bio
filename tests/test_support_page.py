"""KAN-227: /support/ (Support & Sponsors) page, footer link, and responsive cards."""

from __future__ import annotations

import hashlib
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


pytestmark = pytest.mark.usefixtures("no_network")

from conftest import build_kan129_site


@pytest.fixture(scope="module")
def built_site(tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry) -> Path:
    _, _, site_dir, _ = build_kan129_site(
        tmp_path_factory, "kan227_support_site", views_dir, synth_reg,
        site_url="https://agents4bio.com", with_specimens=False,
    )
    return site_dir


def test_support_page_content_indexing_and_github_toggle(
    built_site: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    support_path = built_site / "support" / "index.html"
    assert support_path.is_file()
    html_txt = support_path.read_text(encoding="utf-8")

    # Indexable with canonical URL and full OG/Twitter metadata
    assert "noindex" not in html_txt.lower()
    assert '<meta name="robots"' not in html_txt.lower()
    assert '<link rel="canonical" href="https://agents4bio.com/support/" />' in html_txt
    assert '<meta property="og:url" content="https://agents4bio.com/support/" />' in html_txt
    og_hash = hashlib.sha256((REPO_ROOT / "web" / "assets" / "og-card.png").read_bytes()).hexdigest()[:8]
    expected_og_image = f"https://agents4bio.com/assets/og-card.png?v={og_hash}"
    assert f'<meta property="og:image" content="{expected_og_image}" />' in html_txt
    assert f'<meta name="twitter:image" content="{expected_og_image}" />' in html_txt
    assert '<meta name="twitter:card" content="summary_large_image" />' in html_txt
    assert "<title>Support &amp; Sponsors | Agents for Biology</title>" in html_txt

    # Relative prefix links resolve to files
    assert '<link rel="stylesheet" href="../assets/site.css" />' in html_txt
    assert '<script src="../assets/app.js"></script>' in html_txt
    for attr_val in re.findall(r'(?:src|href)="([^"]+)"', html_txt):
        if attr_val.startswith(("https://", "mailto:")):
            continue
        clean_rel = attr_val.split("#", 1)[0]
        if clean_rel:
            assert (support_path.parent / clean_rel).resolve().is_file(), f"broken {attr_val!r}"

    # Hero and active support cards
    assert "<h1>Support Agents for Biology</h1>" in html_txt
    assert "CC BY 4.0" in html_txt
    assert "shared infrastructure" in html_txt
    assert "tooling maintenance" in html_txt
    assert "contributor compute credits" in html_txt

    assert f'href="{web_build.KOFI_URL}"' in html_txt
    assert 'rel="noopener noreferrer"' in html_txt
    assert f'href="mailto:{web_build.SPONSOR_CONTACT_EMAIL}"' in html_txt
    assert ">Email me</a>" in html_txt
    assert f">{web_build.SPONSOR_CONTACT_EMAIL}</a>" not in html_txt

    # Enabled-by-default GitHub Sponsors expands to 3 columns and includes the GitHub Sponsors card
    assert web_build.GITHUB_SPONSORS_ENABLED is True
    assert 'class="support-cards-grid is-three-col"' in html_txt
    assert web_build.GITHUB_SPONSORS_URL in html_txt

    # Editorial independence rules & current sponsors section
    lower = html_txt.lower()
    assert "written agreement before funds or credits" in lower
    assert "priority topic suggested by [sponsor]" in lower
    assert "positive, negative, and contradictory papers" in lower
    assert "zero editorial influence" in lower
    assert "no private early access" in lower
    assert "conflict-of-interest disclosure" in lower
    assert "No organizational sponsors listed yet." in html_txt

    # Disabling the toggle hides the GitHub Sponsors card and falls back to 2 columns
    monkeypatch.setattr(web_build, "GITHUB_SPONSORS_ENABLED", False)
    disabled_body = web_build._render_support_body()
    assert 'class="support-cards-grid"' in disabled_body
    assert "is-three-col" not in disabled_body
    assert "github.com/sponsors" not in disabled_body.lower()


def test_footer_links_to_support_and_preserves_kofi_and_clean_top_nav(built_site: Path) -> None:
    expected_summaries = ["Map", "People", "About"]
    pages_and_hrefs = (
        (built_site / "index.html", "support/index.html"),
        (built_site / "papers" / "index.html", "../support/index.html"),
        (built_site / "map" / "index.html", "../support/index.html"),
        (built_site / "live" / "index.html", "../support/index.html"),
        (built_site / "walkthrough" / "index.html", "../support/index.html"),
        (built_site / "about" / "index.html", "../support/index.html"),
        (built_site / "desk" / "index.html", "../support/index.html"),
        (built_site / "points" / "index.html", "../support/index.html"),
        (built_site / "join" / "index.html", "../support/index.html"),
        (built_site / "support" / "index.html", "../support/index.html"),
    )
    kofi_anchor = f'<a href="{web_build.KOFI_URL}" rel="noopener noreferrer">Support on Ko-fi</a>'

    for page, expected_support_href in pages_and_hrefs:
        raw = page.read_text(encoding="utf-8")
        nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', raw, re.S)
        assert nav_match is not None
        assert re.findall(r"<summary\b[^>]*>([^<]+)</summary>", nav_match.group(1)) == expected_summaries

        footer_match = re.search(r'<footer class="site-footer">(.*?)</footer>', raw, re.S)
        assert footer_match is not None
        footer_html = footer_match.group(1)
        assert f'<a href="{expected_support_href}">Support &amp; Sponsors</a>' in footer_html
        assert kofi_anchor in footer_html
        assert "github.com/sponsors" not in footer_html.lower()
        if page != built_site / "support" / "index.html":
            assert "github.com/sponsors" not in raw.lower()


def test_support_cards_mobile_responsive_css() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    assert ".support-cards-grid" in site_css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr));" in site_css
    assert "grid-template-columns: repeat(3, minmax(0, 1fr));" in site_css
    mobile_tail = site_css.split("@media (max-width: 640px)", 1)[1]
    assert ".support-cards-grid" in mobile_tail
    assert "grid-template-columns: 1fr;" in mobile_tail
