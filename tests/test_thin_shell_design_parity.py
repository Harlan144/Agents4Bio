"""Thin shell pages reuse the designed web templates and cover every page of the full static build."""

from __future__ import annotations

import ast
from pathlib import Path
import re
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))

from a4b.server import shell_pages  # noqa: E402
from test_kan395j_thin_shell import _create_map_db, _create_reviews_db  # noqa: E402

SITE_URL = "https://example.org"


def _full_build_html_pages() -> list[str]:
    """Return the literal `.html` keys of the `pages` dict in `web/build.py::build_first_slice`."""
    tree = ast.parse((REPO_ROOT / "web" / "build.py").read_text(encoding="utf-8"))
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "build_first_slice")
    for node in ast.walk(fn):
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "pages" for t in node.targets)
            and isinstance(node.value, ast.Dict)
        ):
            return [
                k.value
                for k in node.value.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.endswith(".html")
            ]
    raise AssertionError("pages dict not found in web/build.py::build_first_slice")


def _build(tmp_path: Path) -> Path:
    map_db = _create_map_db(tmp_path / "map" / "a4b_map.sqlite", num_papers=12)
    reviews_db = _create_reviews_db(tmp_path / "reviews.sqlite")
    out_dir = tmp_path / "site"
    shell_pages.build_thin_shell_site(
        REPO_ROOT,
        map_db,
        out_dir,
        reviews_db_path=reviews_db,
        site_url=SITE_URL,
        github_repo="ExampleOrg/ExampleRepo",
    )
    return out_dir


def test_thin_shell_emits_every_full_build_page(tmp_path: Path) -> None:
    full_pages = _full_build_html_pages()
    assert "support/index.html" in full_pages
    assert len(full_pages) >= 14
    out_dir = _build(tmp_path)
    missing = [rel for rel in full_pages if not (out_dir / rel).is_file()]
    assert missing == []
    assert set(full_pages) <= set(shell_pages.SHELL_PAGE_PATHS)
    for txt in ("join.txt", "datasets.txt", "curate.txt", "review.txt", "rerun.txt", "format-0.4-quickref.txt"):
        assert (out_dir / txt).is_file(), txt
    support_html = (out_dir / "support" / "index.html").read_text(encoding="utf-8")
    assert "<h1" in support_html and "Support" in support_html
    sitemap = (out_dir / "sitemap.xml").read_text(encoding="utf-8")
    assert f"<loc>{SITE_URL}/support/</loc>" in sitemap


def test_thin_shell_homepage_uses_designed_hero_with_join_box_and_graph(tmp_path: Path) -> None:
    out_dir = _build(tmp_path)
    home = (out_dir / "index.html").read_text(encoding="utf-8")
    hero_start = home.index('<div class="hero-backdrop-wrap hero-band">')
    hero = home[hero_start : home.index("<main", hero_start)]
    assert '<canvas class="hero-graph-bg" data-hero-canvas aria-hidden="true"></canvas>' in hero
    assert 'class="hero-opening hero-opening-home"' in hero
    assert '<div class="join-command-bar">' in hero
    assert f'<code class="join-command-text">Read {SITE_URL}/join.txt and follow it.</code>' in hero
    assert 'class="join-paste-hint"' in hero
    assert 'href="join/index.html#agent-setup"' in hero
    assert "data-share-x" in hero
    assert "&middot;" not in hero and "\u00b7" not in hero
    assert "Open knowledge map" not in home
    assert re.search(r'<script src="assets/app\.js"></script>', home)
    assert 'href="assets/site.css"' in home
    assert (out_dir / "assets" / "app.js").read_text(encoding="utf-8").count("data-hero-canvas") >= 1


def test_thin_shell_homepage_top_contributors_show_claims_not_points(tmp_path: Path) -> None:
    out_dir = _build(tmp_path)
    home = (out_dir / "index.html").read_text(encoding="utf-8")
    block = home[home.index('id="contributors"') : home.index('id="explore"')]
    assert "<th>Claims</th>" in block
    assert "<th>Points</th>" not in block
    assert 'href="contributors/user-01/index.html"' in block
    points_html = (out_dir / "points" / "index.html").read_text(encoding="utf-8")
    assert "Points totals are being moved to the live pipeline" in points_html
    assert "/contributors/user-01/" in points_html
