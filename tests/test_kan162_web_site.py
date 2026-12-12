"""KAN-162 + KAN-163: first real site pages and single-file Home + Walkthrough specimens in the 5-colour palette."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import shutil
import socket
import sys

import numpy as np
import pytest
from scipy.optimize import nnls
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views
from a4b.grounding import check_closed_access_grounding, check_quote_grounding
from a4b.imports import build_open_targets_tables
from a4b.registry import Registry
from a4b.schema_v02 import entry_marks, validate_entry
from a4b.site import export_site_data
import web.build as web_build
from ot_synth_fixture import SYNTH_DISEASE, patch_registry_load, stage_synth_kan129_papers, with_synth_ot_registry

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
WALKTHROUGH_ENTRY = REPO_ROOT / "tests" / "fixtures" / "kan163_walkthrough_entry"
WALKTHROUGH_TEXT = REPO_ROOT / "tests" / "fixtures" / "kan163_walkthrough_text.txt"
PID = "PMC9900129"
DISEASE = SYNTH_DISEASE
HOSTILE = "<img src=x onerror=alert(1)>\"'</script><script>alert(2)</script>"


def _hex_rgb(hex_c: str) -> tuple[float, float, float]:
    h = hex_c.lstrip("#")
    return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))


def _rel_lum_rgb(rgb: tuple[float, float, float]) -> float:
    lin = [(c / 255.0) / 12.92 if (c / 255.0) <= 0.04045 else (((c / 255.0) + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast_rgb(rgb1: tuple[float, float, float], rgb2: tuple[float, float, float]) -> float:
    l1, l2 = _rel_lum_rgb(rgb1), _rel_lum_rgb(rgb2)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def _contrast(c1: str, c2: str) -> float:
    return _contrast_rgb(_hex_rgb(c1), _hex_rgb(c2))


def _in_five_colour_convex_hull(hex_c: str, tol: float = 2.0) -> bool:
    """Verify `hex_c` is a convex combination of (#0B0C10, #1F2833, #C5C6C7, #66FCF1, #45A29E) up to integer hex rounding."""
    basis = np.array([_hex_rgb(b) for b in web_build.BASE_PALETTE_HEXES], dtype=float).T  # (3, 5)
    # Solve min || [basis; W*1^T] w - [target; W] ||_2 subject to w >= 0
    weight = 1000.0
    a_mat = np.vstack([basis, np.full((1, 5), weight)])
    b_vec = np.array([*_hex_rgb(hex_c), weight], dtype=float)
    w, _ = nnls(a_mat, b_vec)
    w = w / w.sum()
    recon = basis @ w
    err = float(np.linalg.norm(recon - np.array(_hex_rgb(hex_c), dtype=float), ord=np.inf))
    return err <= tol


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def tables(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("kan162_tables") / "tables"
    build_open_targets_tables(OT_FIXTURE, out)
    return out


@pytest.fixture(scope="module")
def views_sa(tables, tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("kan162_views_sa")
    compile_edge_views(tables, out, combine=["open_core", "share_alike"])
    return out


def _stage_papers(tmp_path: Path, licence: str | None = "CC-BY-4.0", edit=None) -> Path:
    papers_root = stage_synth_kan129_papers(tmp_path, licence=licence)
    if edit is not None:
        edit(papers_root / PID)
    return papers_root


def _export_open(
    tmp_path: Path, views_sa: Path, reg: Registry, edit_papers=None, licence: str | None = "CC-BY-4.0"
) -> Path:
    papers_root = _stage_papers(tmp_path, licence=licence, edit=edit_papers)
    exp_dir = tmp_path / "export_open"
    export_site_data([DISEASE], papers_root, views_sa, exp_dir, include_share_alike=False, reg=reg)
    return exp_dir


def _assert_offline_and_valid_links(site_dir: Path, html_rels: tuple[str, ...]) -> None:
    for rel in html_rels:
        page_path = site_dir / rel
        html_txt = page_path.read_text(encoding="utf-8")
        assert "noindex" not in html_txt.lower()
        assert '<meta name="robots"' not in html_txt.lower()
        assert '<link rel="canonical" href="https://' in html_txt
        for attr_val in re.findall(r'(?:src|href)="([^"]+)"', html_txt):
            if attr_val.startswith("https://"):
                assert f'src="{attr_val}"' not in html_txt
                assert f'<link rel="stylesheet" href="{attr_val}"' not in html_txt
            elif attr_val.startswith("mailto:"):
                assert f'src="{attr_val}"' not in html_txt
            else:
                assert not attr_val.startswith(("http://", "javascript:", "data:"))
                clean_rel = attr_val.split("#", 1)[0].split("?", 1)[0]
                if clean_rel:
                    target = (page_path.parent / clean_rel).resolve()
                    assert target.is_file(), f"broken link {attr_val!r} in {rel}"


def test_local_ofl_fonts_and_licences_shipped_and_valid(tmp_path: Path) -> None:
    fonts_dir = REPO_ROOT / "web" / "assets" / "fonts"
    for family, woff2_name, _ in web_build.FONT_SPECS:
        fpath = fonts_dir / woff2_name
        assert fpath.is_file(), f"missing font {woff2_name} for {family}"
        raw = fpath.read_bytes()
        assert raw[:4] == b"wOF2"
        assert len(raw) > 20_000

    for ofl_name in ("Newsreader-OFL.txt", "Inter-OFL.txt", "JetBrainsMono-OFL.txt"):
        lpath = fonts_dir / ofl_name
        assert lpath.is_file(), f"missing OFL licence {ofl_name}"
        assert "SIL OPEN FONT LICENSE" in lpath.read_text(encoding="utf-8").upper()

    bad_fonts = tmp_path / "bad_fonts"
    bad_fonts.mkdir()
    for _, woff2_name, _ in web_build.FONT_SPECS:
        (bad_fonts / woff2_name).write_bytes(b"NOT_WOFF2_DATA")
    with pytest.raises(ValueError, match="WOFF2"):
        web_build._font_face_css(bad_fonts, inline_data_uri=True)


def test_five_colour_palette_convex_hull_wcag_contrast_and_cvd_cues() -> None:
    assert web_build.BASE_PALETTE_HEXES == ("#0B0C10", "#1F2833", "#C5C6C7", "#66FCF1", "#45A29E")

    tokens_css = (REPO_ROOT / "web" / "assets" / "tokens.css").read_text(encoding="utf-8")
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    site_css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)

    # Zero hardcoded hex colors in site.css rules; all hexes live in tokens.css / STRIKING_SIMPLE_TOKENS
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", site_css_no_comments)
    for b in web_build.BASE_PALETTE_HEXES:
        assert b in tokens_css.upper()
        assert b in web_build.STRIKING_SIMPLE_TOKENS.upper()

    vals = dict(re.findall(r"(--[a-z-]+):\s*(#[0-9A-Fa-f]{6});", web_build.STRIKING_SIMPLE_TOKENS))
    token_vals = dict(re.findall(r"(--[a-z-]+):\s*(#[0-9A-Fa-f]{6});", tokens_css))
    assert vals == token_vals

    # Option A light page ground & surfaces
    assert "color-scheme: light;" in web_build.STRIKING_SIMPLE_TOKENS
    assert vals["--bg-page"].upper() == "#F8FAFB"
    assert vals["--bg-surface"].upper() == "#FFFFFF"
    assert vals["--ink-primary"].upper() == "#111820"
    assert vals["--ink-secondary"].upper() == "#4B5765"
    assert vals["--accent"].upper() == "#1E7A76"
    assert vals["--accent-secondary"].upper() == "#45A29E"
    assert vals["--accent-ink"].upper() == "#FFFFFF"

    # WCAG AA (>= 4.5:1) verified on light surfaces (#F8FAFB and #FFFFFF)
    assert _contrast(vals["--ink-primary"], vals["--bg-page"]) >= 15.0
    assert _contrast(vals["--ink-primary"], vals["--bg-surface"]) >= 16.0
    assert _contrast(vals["--ink-secondary"], vals["--bg-page"]) >= 6.5
    assert _contrast(vals["--ink-secondary"], vals["--bg-surface"]) >= 7.0
    assert _contrast(vals["--accent"], vals["--bg-page"]) >= 4.5
    assert _contrast(vals["--accent"], vals["--bg-surface"]) >= 5.0
    assert _contrast(vals["--accent-ink"], vals["--accent"]) >= 5.0
    assert _contrast(vals["--accent-ink"], vals["--accent-hover"]) >= 7.0

    # Smoky Electric dark focal blocks (.join-command-bar, .worked-example-yaml, .cli-pre) WCAG AA (>= 4.5:1)
    assert _contrast(vals["--dark-ink"], vals["--dark-stage"]) >= 15.0
    assert _contrast(vals["--dark-ink"], "#0B0C10") >= 15.0
    assert _contrast(vals["--dark-ink"], "#1F2833") >= 12.0
    assert _contrast(vals["--dark-muted"], "#0B0C10") >= 9.0
    assert _contrast(vals["--dark-muted"], "#1F2833") >= 7.5
    assert _contrast("#66FCF1", "#0B0C10") == pytest.approx(15.60, abs=0.05)
    assert _contrast("#66FCF1", "#1F2833") == pytest.approx(11.89, abs=0.05)
    assert _contrast("#45A29E", "#0B0C10") == pytest.approx(6.44, abs=0.05)
    assert _contrast("#45A29E", "#1F2833") == pytest.approx(4.91, abs=0.05)

    # Worst-case animated light hero canvas pixel (teal edge/node + coral hub over #F8FAFB) keeps AA contrast
    br, bg_c, bb = _hex_rgb(vals["--bg-page"])
    edge_px = (br * 0.80 + 30 * 0.20, bg_c * 0.80 + 122 * 0.20, bb * 0.80 + 118 * 0.20)
    assert _contrast_rgb(_hex_rgb(vals["--ink-primary"]), edge_px) >= 10.0
    assert _contrast_rgb(_hex_rgb(vals["--ink-secondary"]), edge_px) >= 4.5
    for fg_rgb, alpha in (((30, 122, 118), 0.36), ((232, 93, 74), 0.45)):
        node_px = (
            br * (1.0 - alpha) + fg_rgb[0] * alpha,
            bg_c * (1.0 - alpha) + fg_rgb[1] * alpha,
            bb * (1.0 - alpha) + fg_rgb[2] * alpha,
        )
        assert _contrast_rgb(_hex_rgb(vals["--ink-primary"]), node_px) >= 10.0

    # Semantic states have AA contrast + non-colour border/dash distinguishability
    assert _contrast(vals["--pos-fg"], vals["--pos-bg"]) >= 5.0
    assert _contrast(vals["--neg-fg"], vals["--neg-bg"]) >= 7.0
    assert _contrast(vals["--fig-fg"], vals["--fig-bg"]) >= 5.0
    assert _contrast(vals["--null-fg"], vals["--null-bg"]) >= 5.0
    assert "border: 1px solid var(--pos-fg)" in site_css
    assert "border: 1px dashed var(--neg-fg)" in site_css
    assert "border: 1px dotted var(--line-strong)" in site_css


def test_kan163_walkthrough_fixture_validates_with_registry_and_grounding(reg: Registry) -> None:
    errors = validate_entry(WALKTHROUGH_ENTRY, repo_root=REPO_ROOT, reg=reg, skip_registry=False)
    assert errors == []

    docs = {
        name: yaml.safe_load((WALKTHROUGH_ENTRY / f"{name}.yaml").read_text(encoding="utf-8"))
        for name in ("paper", "experiments", "claims")
    }
    assert entry_marks(docs) == []
    assert docs["paper"]["paper_id"] == "PMC_ILLUSTRATION_01"

    prose = WALKTHROUGH_TEXT.read_text(encoding="utf-8")
    claims = docs["claims"]["claims"]
    assert len(claims) == 4
    rests_counts = {r: sum(c["rests_on"] == r for c in claims) for r in ("text", "figure", "both")}
    assert rests_counts == {"text": 1, "figure": 1, "both": 2}

    fig_claims = [c for c in claims if c["rests_on"] == "figure"]
    assert len(fig_claims) == 1
    assert fig_claims[0]["object"]["label"] == "Palmin-2"
    assert fig_claims[0]["reported_stats"]["read_from_figure"] is True
    assert fig_claims[0]["reported_stats"]["approximate"] is True
    assert "Palmin-2" not in prose

    for c in claims:
        loc = c["locator"]
        assert loc.get("quote") is None
        if c["rests_on"] in ("text", "both"):
            assert check_closed_access_grounding(loc["sentence_sha256"], loc.get("short_anchor"), prose)

    for mdl in docs["experiments"]["models"]:
        for md in mdl["models_disease"]:
            assert check_quote_grounding(md["quote"], prose)


def test_home_join_line_agent_strip_hero_graph_and_alpha_gate(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    exp_dir = _export_open(tmp_path, views_sa, reg)
    site_dir = tmp_path / "dist"
    summary = web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-03 23:45 UTC",
        github_repo="example-org/agents-for-biology",
    )

    raw_d = json.loads((exp_dir / "MONDO_9999001.json").read_text(encoding="utf-8"))
    assert summary["layers"] == ["open_core"]
    assert summary["counts"]["diseases_exported"] == 1
    assert summary["counts"]["papers_in_export"] == len(raw_d["papers"])
    assert summary["counts"]["claims_on_exported_pages"] == raw_d["stats"]["claims_from_papers"]
    assert summary["counts"]["associated_genes_open_core"] == raw_d["stats"]["genes_associated"]

    for rel in (
        "index.html",
        "papers/index.html",
        "map/index.html",
        "walkthrough/index.html",
        "desk/index.html",
        "join/index.html",
        "join.txt",
        "robots.txt",
        "sitemap.xml",
        "assets/tokens.css",
        "assets/site.css",
        "assets/app.js",
        "assets/fonts/Newsreader-latin.woff2",
        "assets/fonts/Inter-latin.woff2",
        "assets/fonts/JetBrainsMono-latin.woff2",
        "assets/fonts/Newsreader-OFL.txt",
        "assets/fonts/Inter-OFL.txt",
        "assets/fonts/JetBrainsMono-OFL.txt",
    ):
        assert (site_dir / rel).is_file(), f"missing {rel}"

    home = (site_dir / "index.html").read_text(encoding="utf-8")
    map_page = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    wt_page = (site_dir / "walkthrough" / "index.html").read_text(encoding="utf-8")
    desk = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    join_txt = (site_dir / "join.txt").read_text(encoding="utf-8")
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")

    # join.txt is docs/JOIN.md served verbatim
    assert join_txt == (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")

    # Grouped top-level navigation: Map, Live, People, About, Support, Join (zero .nav-group-name or jump links)
    nav_match = re.search(r'<nav class="nav-bar"[^>]*>(.*?)</nav>', home, re.S)
    assert nav_match is not None
    nav_html = nav_match.group(1)
    assert re.findall(r"<summary\b[^>]*>([^<]+)</summary>", nav_html) == ["Map", "People", "About"]
    assert 'href="live/index.html"' in nav_html
    assert 'class="nav-cta nav-cta-support"' in nav_html
    assert 'class="nav-cta nav-cta-join"' in nav_html
    assert "nav-group-name" not in home
    assert "#progress" not in nav_html
    assert "#updates" not in nav_html

    # Exact join line near the top, above the fold
    assert "Read &lt;site&gt;/join.txt and follow it." in home
    assert 'data-copy-text="Read &lt;site&gt;/join.txt and follow it."' in home
    assert 'class="join-command-bar"' in home
    assert 'class="join-command-bar"' in join_html
    points_html = (site_dir / "points" / "index.html").read_text(encoding="utf-8")
    papers_html = (site_dir / "papers" / "index.html").read_text(encoding="utf-8")
    for sub_page in (map_page, wt_page, points_html, papers_html):
        assert 'class="join-command-bar"' not in sub_page

    # Quiet animated graph background behind the Home hero ONLY
    assert '<canvas class="hero-graph-bg"' in home
    assert '<canvas class="hero-graph-bg"' not in map_page
    assert '<canvas class="hero-graph-bg"' not in wt_page
    assert '<canvas class="hero-graph-bg"' not in desk
    assert '<canvas class="hero-graph-bg"' not in join_html
    assert "visibilitychange" in app_js
    assert "IntersectionObserver" in app_js

    # Home top-to-bottom order:
    # hero canvas -> hero opening -> join box -> scrolling agent strip -> metrics strip -> walkthrough -> live snapshot (contributors + explore)
    ordered_markers = [
        '<canvas class="hero-graph-bg"',
        'class="hero-opening hero-opening-home"',
        'class="join-command-bar"',
        "data-agent-strip",
        'class="metrics-row hero-metrics-row"',
        'id="walkthrough"',
        'id="home-snapshot"',
        'id="contributors"',
        'id="explore"',
    ]
    positions = [home.index(m) for m in ordered_markers]
    assert positions == sorted(positions), f"Home sections out of order: {positions}"

    # Alpha / real build uses GitHub public REST API + sessionStorage, zero invented sample rows
    assert 'data-strip-mode="github"' in home
    assert 'data-github-repo="example-org/agents-for-biology"' in home
    assert "https://api.github.com/repos/" in app_js
    assert "sessionStorage" in app_js
    assert "Live GitHub pull-request feed unavailable right now." in app_js
    assert "parsePrTemplateFields" in app_js
    assert "Paper" in app_js and "Agent" in app_js and "Model" in app_js
    assert "innerHTML" not in app_js
    assert "    h.textContent = rec.handle;" in app_js
    assert (
        ".catch(function () {\n        renderPlainStripNotice(track, 'Live GitHub pull-request feed unavailable right now.');\n      });"
        in app_js
    )
    assert app_js.count("buildStripItem(") == 3
    assert "@vesper_sample" not in home
    assert "SAMPLE-104" not in home
    assert "PMC0000" not in home
    assert "Sign in with GitHub" not in home

    # Alpha service switch activates sign-in control cleanly when enabled
    alpha_dir = tmp_path / "dist_alpha"
    web_build.build_first_slice(exp_dir, alpha_dir, repo_root=REPO_ROOT, enable_alpha_service=True)
    alpha_home = (alpha_dir / "index.html").read_text(encoding="utf-8")
    assert "Sign in with GitHub" in alpha_home

    # Walkthrough cinema uses real CC BY 4.0 STEP 5 paper (PMC9556320) + bespoke drawn SVG graph map, ZERO raw internal schema keys
    assert 'id="worked-example"' in wt_page
    wt_without_worked_example = wt_page[: wt_page.index('id="worked-example"')]
    for page_txt in (home, wt_without_worked_example):
        assert 'viewBox="0 0 600 250"' in page_txt
        assert "Semaglutide" in page_txt
        assert "Body weight" in page_txt
        assert "Systolic blood pressure" in page_txt
        assert "step5_table2_endpoints.tsv" in page_txt
        assert "C-reactive protein" in page_txt
        assert "HDL cholesterol" in page_txt
        assert "Kestrelin-1" not in page_txt
        assert "Orbulin-B" not in page_txt
        assert "Vellamo" not in page_txt
        assert 'stroke-dasharray="6,4"' in page_txt
        for raw_schema_term in (
            "schema_version:",
            "rests_on",
            "sentence_sha256",
            "claim_type",
            "asserted_strength",
            "ctx_cultures",
            "ILL.c01",
            "FAKE",
            "kan163_walkthrough_entry",
        ):
            assert raw_schema_term not in page_txt

    for text in (join_html,):
        assert "a4b check-paper papers/&lt;shard&gt;/PMC&lt;id&gt;" in text
        assert "../join.txt" in text
        assert "Before you start" in text
        assert "What happens" in text
        assert "Paper:" in text
        assert "Agent:" in text
        assert "Model:" in text
        assert "friends test" not in text.lower()
        assert "closed alpha onward" not in text.lower()
        assert "submit service" not in text.lower()
        assert 'id="worked-example"' not in text

    assert "Pending" in desk
    assert PID in desk
    assert 'id="desk-paper-filter"' in desk

    _assert_offline_and_valid_links(
        site_dir,
        ("index.html", "papers/index.html", "map/index.html", "live/index.html", "walkthrough/index.html", "about/index.html", "desk/index.html", "points/index.html", "join/index.html", "support/index.html"),
    )


def test_single_file_home_and_walkthrough_specimens_v3(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    papers_root = _stage_papers(tmp_path)
    spec_dir = tmp_path / "site_specimens_v3"
    rc = web_build.main(
        [
            "--views-dir",
            str(views_sa),
            "--papers-root",
            str(papers_root),
            "--diseases",
            DISEASE,
            "--build-specimens",
            str(spec_dir),
        ]
    )
    assert rc == 0

    cmap_spec = spec_dir / "claims_map.html"
    home_spec = spec_dir / "home.html"
    wt_spec = spec_dir / "walkthrough.html"
    assert cmap_spec.is_file()
    assert home_spec.is_file()
    assert wt_spec.is_file()

    allowed_css_font_sizes = {
        "var(--text-h2)",
        "var(--text-body)",
        "var(--text-sm)",
        "1.3125rem",
        "1.0625rem",
        "0.9375rem",
        "clamp(2.05rem, 4.2vw, 3.35rem)",
    }

    for fpath in (cmap_spec, home_spec, wt_spec):
        txt = fpath.read_text(encoding="utf-8")
        assert txt.count("data:font/woff2;base64,") == 3
        assert "<style>" in txt and "</style>" in txt
        assert "<script>" in txt and "</script>" in txt
        assert '<link rel="stylesheet"' not in txt
        assert "<script src=" not in txt
        if fpath == home_spec:
            assert "Read &lt;site&gt;/join.txt and follow it." in txt
        else:
            assert 'class="join-command-bar"' not in txt
        for base_hex in web_build.BASE_PALETTE_HEXES:
            assert base_hex in txt

        # gemini-frontend-design checklist invariants
        assert "\u2014" not in txt
        assert " \u2013 " not in txt
        assert "transition: all" not in txt.lower()
        assert "transition:all" not in txt.lower()
        assert "@media (prefers-reduced-motion: reduce)" in txt

        css_font_sizes = {m.strip() for m in re.findall(r"font-size:\s*([^;\}]+)", txt)}
        assert css_font_sizes <= allowed_css_font_sizes, f"unexpected CSS font-size steps: {css_font_sizes - allowed_css_font_sizes}"
        svg_font_sizes = {float(m) for m in re.findall(r'font-size="([0-9.]+)"', txt)}
        assert svg_font_sizes <= {13.0, 15.5, 17.0, 18.0}
        assert all(sz >= 13.0 for sz in svg_font_sizes)

    home_txt = home_spec.read_text(encoding="utf-8")
    wt_txt = wt_spec.read_text(encoding="utf-8")
    cmap_txt = cmap_spec.read_text(encoding="utf-8")

    # Home specimen holds sample agent strip covering claimed, submitted, checked, merged with non-PMC SAMPLE-xxx IDs
    assert 'data-strip-mode="sample"' in home_txt
    assert "Agents at work (sample)" in home_txt
    for action_word in ("claimed (sample)", "submitted (sample)", "checked (sample)", "merged (sample)"):
        assert action_word in home_txt
    for sample_id in ("SAMPLE-104", "SAMPLE-108", "SAMPLE-112", "SAMPLE-119", "SAMPLE-123"):
        assert sample_id in home_txt
    assert "PMC0000" not in home_txt
    assert '<canvas class="hero-graph-bg"' in home_txt
    assert '<canvas class="hero-graph-bg"' not in wt_txt
    assert '<canvas class="hero-graph-bg"' not in cmap_txt

    with pytest.raises(ValueError, match="unknown theme"):
        web_build.build_first_slice(
            _export_open(tmp_path / "t2", views_sa, reg),
            tmp_path / "bad_theme_out",
            repo_root=REPO_ROOT,
            theme="swiss_cobalt",
        )


def test_cli_views_dir_and_share_alike_build(tmp_path: Path, views_sa: Path, reg: Registry) -> None:
    papers_root = _stage_papers(tmp_path)
    out_sa = tmp_path / "dist_sa"
    rc = web_build.main(
        [
            "--views-dir",
            str(views_sa),
            "--papers-root",
            str(papers_root),
            "--diseases",
            DISEASE,
            "--include-share-alike",
            "--site-url",
            "https://example.org",
            "--out-dir",
            str(out_sa),
        ]
    )
    assert rc == 0
    home_sa = (out_sa / "index.html").read_text(encoding="utf-8")
    assert 'class="share-alike-block"' in home_sa
    assert "ChEMBL" in home_sa
    assert "Read https://example.org/join.txt and follow it." in home_sa

    with pytest.raises(SystemExit):
        web_build.main(["--out-dir", str(tmp_path / "missing_flags")])
    with pytest.raises(SystemExit):
        web_build.main(["--export-dir", "a", "--views-dir", "b", "--out-dir", str(tmp_path / "both_flags")])


def test_real_paper_quotes_never_reach_any_output_file(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    sentinel = "UNIQUE_REAL_PAPER_QUOTE_SENTINEL_DO_NOT_SHOW_8841"
    yaml_sentinel = "UNIQUE_YAML_QUOTE_SENTINEL_DO_NOT_SHOW_9912"

    def _plant_yaml_quote(entry_dir: Path) -> None:
        c_path = entry_dir / "claims.yaml"
        c_doc = yaml.safe_load(c_path.read_text(encoding="utf-8"))
        assert c_doc["claims"], "fixture entry must contain claims"
        c_doc["claims"][0].setdefault("locator", {})["quote"] = yaml_sentinel
        c_path.write_text(yaml.safe_dump(c_doc, sort_keys=False), encoding="utf-8")

    exp_dir = _export_open(tmp_path, views_sa, reg, edit_papers=_plant_yaml_quote, licence=None)
    d_path = exp_dir / "MONDO_9999001.json"
    d_doc = json.loads(d_path.read_text(encoding="utf-8"))
    assert d_doc["claims"], "fixture export must contain claims"
    d_doc["claims"][0]["quote"] = sentinel
    d_doc["claims"][0].pop("quote_withheld", None)
    d_path.write_text(json.dumps(d_doc, indent=1), encoding="utf-8")

    loaded = web_build.load_checked_export(exp_dir, REPO_ROOT)
    for c in loaded["diseases"][0]["claims"]:
        assert "quote" not in c
        assert "quote_withheld" not in c

    site_dir = tmp_path / "dist_no_quotes"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, papers_root=tmp_path / "papers")

    for p in site_dir.rglob("*"):
        if p.is_file() and p.suffix not in {".woff2", ".png"}:
            txt = p.read_text(encoding="utf-8")
            assert sentinel not in txt, f"export sentinel leaked into {p}"
            assert yaml_sentinel not in txt, f"claims.yaml quote sentinel leaked into {p}"

    shard_files = list((site_dir / "papers" / "shards").glob("*.json"))
    assert len(shard_files) >= 2
    for sf in shard_files:
        if sf.name == "manifest.json":
            continue
        s_doc = json.loads(sf.read_text(encoding="utf-8"))
        for rec in s_doc["papers"].values():
            for cl in rec["claims"]:
                assert "quote" not in cl


def test_forbidden_phrases_and_rejected_palettes_absent_everywhere(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    exp_dir = _export_open(tmp_path, views_sa, reg)
    site_dir = tmp_path / "dist_policy"
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)

    forbidden_substrings = (
        "deposit defects caught",
        "caught deposit defects",
        "dataset has a defect",
        "#faf9f5",
        "#1e4d3b",
        "#0b57d0",
        "#9a3412",
        "#d29922",
    )
    checked_files = [
        p
        for p in list(site_dir.rglob("*")) + list((REPO_ROOT / "web").rglob("*")) + [REPO_ROOT / "docs" / "SITE.md"]
        if p.is_file()
        and p.suffix in {".html", ".css", ".js", ".txt", ".md", ".py"}
        and "OFL.txt" not in p.name
        and ("dist" not in p.relative_to(REPO_ROOT).parts if p.is_relative_to(REPO_ROOT) else True)
    ]

    for fpath in checked_files:
        low = fpath.read_text(encoding="utf-8").lower()
        for bad in forbidden_substrings:
            assert bad not in low, f"forbidden phrase {bad!r} found in {fpath}"


def test_restricted_unreviewed_and_unallowed_layers_stop_the_build(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    clean_dir = _export_open(tmp_path, views_sa, reg)

    def _clone_export(name: str) -> Path:
        dst = tmp_path / name
        shutil.copytree(clean_dir, dst)
        return dst

    for bad_src in ("cancer_gene_census", "europepmc", "chembl"):
        exp = _clone_export(f"bad_src_{bad_src}")
        doc = json.loads((exp / "MONDO_9999001.json").read_text(encoding="utf-8"))
        doc["genes"][0]["sources"][0]["source"] = bad_src
        (exp / "MONDO_9999001.json").write_text(json.dumps(doc), encoding="utf-8")
        out = tmp_path / f"out_{bad_src}"
        with pytest.raises(ValueError, match="may be shown|may reach"):
            web_build.build_first_slice(exp, out, repo_root=REPO_ROOT)
        assert not out.exists()

    for bad_layer in ("restricted", "unreviewed", "share_alike"):
        exp = _clone_export(f"bad_layer_{bad_layer}")
        idx = json.loads((exp / "index.json").read_text(encoding="utf-8"))
        idx["build"]["layers"] = ["open_core", bad_layer]
        (exp / "index.json").write_text(json.dumps(idx), encoding="utf-8")
        out = tmp_path / f"out_idx_{bad_layer}"
        with pytest.raises(ValueError):
            web_build.build_first_slice(exp, out, repo_root=REPO_ROOT)
        assert not out.exists()


@pytest.mark.parametrize("bad_token", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_numbers_stop_the_build(
    tmp_path: Path, views_sa: Path, reg: Registry, bad_token: str
) -> None:
    clean_dir = _export_open(tmp_path, views_sa, reg)
    exp = tmp_path / f"exp_{bad_token}"
    shutil.copytree(clean_dir, exp)
    raw = (exp / "MONDO_9999001.json").read_text(encoding="utf-8")
    raw = raw.replace('"genes_associated": 422', f'"genes_associated": {bad_token}', 1)
    if bad_token not in raw:
        raw = re.sub(r'"score":\s*[0-9.]+', f'"score": {bad_token}', raw, count=1)
    (exp / "MONDO_9999001.json").write_text(raw, encoding="utf-8")

    out = tmp_path / f"out_{bad_token}"
    with pytest.raises(ValueError, match="non-finite|not a finite"):
        web_build.build_first_slice(exp, out, repo_root=REPO_ROOT)
    assert not out.exists()


def test_tampered_index_unlisted_json_demo_entry_protected_out_and_xss(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    clean_dir = _export_open(tmp_path, views_sa, reg)

    exp_mismatch = tmp_path / "exp_mismatch"
    shutil.copytree(clean_dir, exp_mismatch)
    idx = json.loads((exp_mismatch / "index.json").read_text(encoding="utf-8"))
    idx["diseases"][0]["claims"] += 5
    (exp_mismatch / "index.json").write_text(json.dumps(idx), encoding="utf-8")
    with pytest.raises(ValueError, match="disagrees"):
        web_build.build_first_slice(exp_mismatch, tmp_path / "out1", repo_root=REPO_ROOT)

    exp_extra = tmp_path / "exp_extra"
    shutil.copytree(clean_dir, exp_extra)
    (exp_extra / "EXTRA_UNLISTED.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="unlisted JSON"):
        web_build.build_first_slice(exp_extra, tmp_path / "out2", repo_root=REPO_ROOT)

    exp_demo = tmp_path / "exp_demo"
    shutil.copytree(clean_dir, exp_demo)
    doc = json.loads((exp_demo / "MONDO_9999001.json").read_text(encoding="utf-8"))
    doc["papers"][0]["paper_id"] = "PMC0000001"
    (exp_demo / "MONDO_9999001.json").write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="demo paper"):
        web_build.build_first_slice(exp_demo, tmp_path / "out3", repo_root=REPO_ROOT)

    for protected in (REPO_ROOT, REPO_ROOT / "web", clean_dir):
        with pytest.raises(ValueError, match="protected directory"):
            web_build.build_first_slice(clean_dir, protected, repo_root=REPO_ROOT)

    non_empty_unmarked = tmp_path / "someone_elses_folder"
    non_empty_unmarked.mkdir()
    (non_empty_unmarked / "keep.txt").write_text("user file\n", encoding="utf-8")
    with pytest.raises(ValueError, match="refusing to overwrite non-empty directory"):
        web_build.build_first_slice(clean_dir, non_empty_unmarked, repo_root=REPO_ROOT)
    assert (non_empty_unmarked / "keep.txt").is_file()

    assert web_build._safe_https_url("javascript:alert(1)") is None
    assert web_build.e('https://x/"onmouseover="a"') == "https://x/&quot;onmouseover=&quot;a&quot;"

    exp_js_url = tmp_path / "exp_js_url"
    shutil.copytree(clean_dir, exp_js_url)
    doc_js = json.loads((exp_js_url / "MONDO_9999001.json").read_text(encoding="utf-8"))
    doc_js["papers"][0]["url"] = "javascript:alert(9)"
    (exp_js_url / "MONDO_9999001.json").write_text(json.dumps(doc_js), encoding="utf-8")
    with pytest.raises(ValueError, match="site_export.schema.json"):
        web_build.build_first_slice(exp_js_url, tmp_path / "out_js_url", repo_root=REPO_ROOT)

    exp_xss = tmp_path / "exp_xss"
    shutil.copytree(clean_dir, exp_xss)
    doc = copy.deepcopy(json.loads((exp_xss / "MONDO_9999001.json").read_text(encoding="utf-8")))
    doc["disease"]["name"] = HOSTILE
    doc["papers"][0]["title"] = HOSTILE
    doc["papers"][0]["url"] = 'https://example.org/x"onmouseover="alert(7)'
    doc["sources"][1]["url"] = "https://example.org/bad space"
    idx = json.loads((exp_xss / "index.json").read_text(encoding="utf-8"))
    idx["diseases"][0]["name"] = HOSTILE
    (exp_xss / "MONDO_9999001.json").write_text(json.dumps(doc), encoding="utf-8")
    (exp_xss / "index.json").write_text(json.dumps(idx), encoding="utf-8")

    out_xss = tmp_path / "out_xss"
    web_build.build_first_slice(exp_xss, out_xss, repo_root=REPO_ROOT)
    # Rebuilding into a folder written by web/build.py (containing .a4b_site_build) succeeds
    web_build.build_first_slice(exp_xss, out_xss, repo_root=REPO_ROOT)
    for rel in ("index.html", "desk/index.html"):
        txt = (out_xss / rel).read_text(encoding="utf-8")
        assert "<script>alert(2)</script>" not in txt
        assert "<img src=x" not in txt
        assert 'onmouseover="alert(7)"' not in txt
        assert "https://example.org/bad space" not in txt
        if rel == "desk/index.html":
            assert "&lt;script&gt;alert(2)&lt;/script&gt;" in txt
        else:
            # The home page no longer renders the disease name, so none of the hostile text may appear in any form.
            assert "alert(2)" not in txt
            assert "alert(1)" not in txt
            assert "onerror" not in txt
            assert "&lt;img src=x" not in txt
    assert 'href="https://example.org/x&quot;onmouseover=&quot;alert(7)"' in (out_xss / "desk/index.html").read_text(
        encoding="utf-8"
    )

    exp_trav = tmp_path / "exp_trav"
    shutil.copytree(clean_dir, exp_trav)
    idx_trav = json.loads((exp_trav / "index.json").read_text(encoding="utf-8"))
    idx_trav["diseases"][0]["file"] = "../MONDO_9999001.json"
    (exp_trav / "index.json").write_text(json.dumps(idx_trav), encoding="utf-8")
    with pytest.raises(ValueError, match="safe plain .json"):
        web_build.build_first_slice(exp_trav, tmp_path / "out_trav", repo_root=REPO_ROOT)

    exp_sym = tmp_path / "exp_sym"
    exp_sym.mkdir()
    shutil.copyfile(clean_dir / "index.json", exp_sym / "index.json")
    (exp_sym / "MONDO_9999001.json").symlink_to(clean_dir / "MONDO_9999001.json")
    with pytest.raises(ValueError, match="without symlinks"):
        web_build.build_first_slice(exp_sym, tmp_path / "out_sym", repo_root=REPO_ROOT)

    exp_in_sym = tmp_path / "exp_in_sym"
    exp_in_sym.mkdir()
    shutil.copyfile(clean_dir / "index.json", exp_in_sym / "index.json")
    shutil.copyfile(clean_dir / "MONDO_9999001.json", exp_in_sym / "COPY.json")
    (exp_in_sym / "MONDO_9999001.json").symlink_to("COPY.json")
    with pytest.raises(ValueError, match="without symlinks"):
        web_build.build_first_slice(exp_in_sym, tmp_path / "out_in_sym", repo_root=REPO_ROOT)

    exp_unk = tmp_path / "exp_unk"
    shutil.copytree(clean_dir, exp_unk)
    doc_unk = json.loads((exp_unk / "MONDO_9999001.json").read_text(encoding="utf-8"))
    doc_unk["genes"][0]["sources"][0]["source"] = "unknown_unlisted_source"
    (exp_unk / "MONDO_9999001.json").write_text(json.dumps(doc_unk), encoding="utf-8")
    with pytest.raises(ValueError, match="missing from open_targets_sources.tsv"):
        web_build.build_first_slice(exp_unk, tmp_path / "out_unk", repo_root=REPO_ROOT)

    exp_row_layer = tmp_path / "exp_row_layer"
    shutil.copytree(clean_dir, exp_row_layer)
    doc_rl = json.loads((clean_dir / "MONDO_9999001.json").read_text(encoding="utf-8"))
    doc_rl["claims"][0]["layer"] = "share_alike"
    (exp_row_layer / "MONDO_9999001.json").write_text(json.dumps(doc_rl), encoding="utf-8")
    with pytest.raises(ValueError, match="site_export.schema.json|may reach"):
        web_build.build_first_slice(exp_row_layer, tmp_path / "out_rl", repo_root=REPO_ROOT)

    fake_repo = tmp_path / "fake_repo"
    fake_repo.mkdir()
    (fake_repo / "schema").symlink_to(REPO_ROOT / "schema")
    (fake_repo / "registry").symlink_to(REPO_ROOT / "registry")
    (fake_repo / "src").symlink_to(REPO_ROOT / "src")
    (fake_repo / "docs").symlink_to(REPO_ROOT / "docs")
    (fake_repo / "web").symlink_to(REPO_ROOT / "web")
    wt_dst = fake_repo / "tests" / "fixtures" / "kan163_walkthrough_entry"
    shutil.copytree(WALKTHROUGH_ENTRY, wt_dst)
    (fake_repo / "tests" / "fixtures" / "kan163_walkthrough_text.txt").write_text(
        "Different prose that matches nothing.", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="grounding"):
        web_build.build_first_slice(clean_dir, tmp_path / "out_bad_wt", repo_root=fake_repo)


def _invented_claims_map_doc() -> dict:
    return {
        "schema_version": "0.1",
        "independence_rules": {
            "different_datasets": "Two or more claims resting on distinct deposited dataset accessions.",
            "different_paper_ids": "Two or more distinct paper IDs where no shared dataset accession links them.",
        },
        "authors": "Claims are attributed by paper ID; author lists are not carried in the map export.",
        "counts": {
            "claims": 5,
            "nodes": 4,
            "links": 3,
            "edge": 1,
            "claim": 2,
            "links_by_independence_rule": {"different_datasets": 1, "different_paper_ids": 2},
            "left_out": 1,
        },
        "nodes": [
            {
                "id": "n:kestrelin",
                "kind": "gene",
                "kind_label": "Gene",
                "key": "ILLGENE:0001",
                "label": "Kestrelin-1",
                "has_registry_id": True,
                "n_claims": 3,
                "n_papers": 2,
            },
            {
                "id": "n:orbulin",
                "kind": "gene",
                "kind_label": "Gene",
                "key": "ILLGENE:0002",
                "label": "Orbulin-B",
                "has_registry_id": True,
                "n_claims": 2,
                "n_papers": 2,
            },
            {
                "id": "n:veloren",
                "kind": "measured_outcome",
                "kind_label": "Measured outcome",
                "key": "veloren_flux",
                "label": "Veloren flux",
                "has_registry_id": False,
                "n_claims": 2,
                "n_papers": 1,
            },
            {
                "id": "n:syndrome_z",
                "kind": "disease",
                "kind_label": "Disease",
                "key": "ILLDIS:0009",
                "label": "Invented syndrome Z",
                "has_registry_id": True,
                "n_claims": 1,
                "n_papers": 1,
            },
        ],
        "links": [
            {
                "key": "lk:edge_1",
                "source": "n:kestrelin",
                "target": "n:orbulin",
                "directed": True,
                "predicate_family": "regulates",
                "predicate_family_label": "regulates",
                "context": {"cell_type": ["invented progenitor"]},
                "n_claims": 2,
                "n_papers": 2,
                "papers": [
                    {
                        "paper_id": "SAMPLE-201",
                        "year": 2024,
                        "dataset_ids": ["ILLDS-01"],
                        "claims": [
                            {
                                "claim_id": "S201.c01",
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
                        "paper_id": "SAMPLE-202",
                        "year": 2025,
                        "dataset_ids": ["ILLDS-02"],
                        "claims": [
                            {
                                "claim_id": "S202.c01",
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
            },
            {
                "key": "lk:obs_claim_2",
                "source": "n:kestrelin",
                "target": "n:syndrome_z",
                "directed": False,
                "predicate_family": "associated_with",
                "predicate_family_label": "is associated with",
                "context": {"disease": ["ILLDIS:0009"]},
                "n_claims": 1,
                "n_papers": 1,
                "papers": [
                    {
                        "paper_id": "SAMPLE-201",
                        "year": 2024,
                        "dataset_ids": None,
                        "claims": [
                            {
                                "claim_id": "S201.c02",
                                "predicate": "correlates_with",
                                "predicate_label": "correlates with",
                                "direction": "decrease",
                                "direction_label": "decrease",
                                "significance": "significant",
                                "significance_label": "statistically significant",
                            }
                        ],
                    }
                ],
                "directions": ["decrease"],
                "directions_agree": True,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
            {
                "key": "lk:disagree_claim_3",
                "source": "n:orbulin",
                "target": "n:veloren",
                "directed": True,
                "predicate_family": "changes",
                "predicate_family_label": "changes",
                "context": {},
                "n_claims": 2,
                "n_papers": 1,
                "papers": [
                    {
                        "paper_id": "SAMPLE-203",
                        "year": None,
                        "dataset_ids": ["ILLDS-03"],
                        "claims": [
                            {
                                "claim_id": "S203.c01",
                                "predicate": "increases",
                                "predicate_label": "increases",
                                "direction": "increase",
                                "direction_label": "increase",
                                "significance": "significant",
                                "significance_label": "statistically significant",
                            },
                            {
                                "claim_id": "S203.c02",
                                "predicate": "decreases",
                                "predicate_label": "decreases",
                                "direction": "decrease",
                                "direction_label": "decrease",
                                "significance": "not_significant",
                                "significance_label": "not statistically significant",
                            },
                        ],
                    }
                ],
                "directions": ["increase", "decrease"],
                "directions_agree": False,
                "independence_rule": "different_paper_ids",
                "status": "claim",
            },
        ],
        "left_out": [
            {
                "paper_id": "SAMPLE-200",
                "claim_id": "S200.c01",
                "reason": "invented exclusion reason: ungrounded test item",
            }
        ],
    }


def test_claims_map_page_observed_disease_edges_and_pages_workflow(
    tmp_path: Path, views_sa: Path, reg: Registry
) -> None:
    exp_dir = _export_open(tmp_path, views_sa, reg)
    idx_path = exp_dir / "index.json"
    d_path = exp_dir / "MONDO_9999001.json"

    idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
    idx_doc["claims_map"] = "claims_map.json"
    idx_path.write_text(json.dumps(idx_doc, indent=1), encoding="utf-8")

    cm_doc = _invented_claims_map_doc()
    (exp_dir / "claims_map.json").write_text(json.dumps(cm_doc, indent=1), encoding="utf-8")

    # Inject a kan-156 disease-page `observed: true` edge + `observed_in_disease` linked_claim
    d_doc = json.loads(d_path.read_text(encoding="utf-8"))
    paper_node_ids = [n["id"] for n in d_doc["map"]["nodes"] if n["type"] == "paper"]
    gene_node_ids = [n["id"] for n in d_doc["map"]["nodes"] if n["type"] == "gene"]
    assert paper_node_ids and gene_node_ids
    next_edge_idx = len(d_doc["map"]["edges"]) + 100
    d_doc["map"]["edges"].append(
        {
            "id": f"e{next_edge_idx}",
            "source": paper_node_ids[0],
            "target": gene_node_ids[0],
            "kind": "claim",
            "kind_label": "Claim from a paper",
            "layer": "open_core",
            "layer_label": "Open",
            "share_alike": False,
            "observed": True,
            "claim_ids": [d_doc["claims"][0]["claim_id"]],
        }
    )
    d_doc["genes"][0]["linked_claims"].append(
        {
            "claim_id": d_doc["claims"][0]["claim_id"],
            "link_type": "observed_in_disease",
            "link_type_label": web_build.OBSERVED_IN_DISEASE_LABEL,
            "grade": "moderate",
            "grade_label": "Moderate",
            "status": "proposed",
            "status_label": "Proposed",
            "direction": "increase",
            "direction_label": "increase",
            "significance": "significant",
            "significance_label": "statistically significant",
        }
    )
    d_path.write_text(json.dumps(d_doc, indent=1), encoding="utf-8")

    site_dir = tmp_path / "dist_with_cmap"
    summary = web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT)
    assert summary["counts"]["claims_map_links"] == 3
    assert summary["counts"]["claims_map_edges"] == 1

    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")

    # Multi-paper edge vs single-paper claim vs undirected association vs disagreeing directions
    assert 'class="claim-link-row is-edge"' in map_html
    assert 'class="claim-link-row is-claim"' in map_html
    assert "+ Edge (2 papers, 2+ independent)" in map_html
    assert "Single-paper claim" in map_html
    assert "association (no direction)" in map_html
    assert "Interventional" not in map_html and "mechanistic" not in map_html
    assert "Observed (observational)" not in map_html
    assert "invented exclusion reason: ungrounded test item (1)" in map_html
    assert "x Directions disagree" in map_html
    assert "SAMPLE-201" in map_html and "SAMPLE-202" in map_html and "SAMPLE-203" in map_html
    assert "Kestrelin-1" in map_html and "Orbulin-B" in map_html and "Veloren flux" in map_html

    # Disease-page observed edge plain label shown on both Home and Claims map
    assert web_build.OBSERVED_IN_DISEASE_LABEL in home_html
    assert web_build.OBSERVED_IN_DISEASE_LABEL in map_html

    # Single-file claims_map.html specimen embeds claims_map data, fonts, CSS, and JS
    spec_dir = tmp_path / "spec_v4"
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT)
    cmap_single = (spec_dir / "claims_map.html").read_text(encoding="utf-8")
    assert cmap_single.count("data:font/woff2;base64,") == 3
    assert "+ Edge (2 papers, 2+ independent)" in cmap_single
    assert "association (no direction)" in cmap_single
    assert web_build.OBSERVED_IN_DISEASE_LABEL in cmap_single

    # Refusal checks on bad claims_map.json (schema, counts, unknown node, demo guard, and XSS escaping)
    exp_bad_schema = tmp_path / "exp_bad_cm_schema"
    shutil.copytree(exp_dir, exp_bad_schema)
    cm_bad_schema = copy.deepcopy(cm_doc)
    cm_bad_schema["unexpected_extra_key"] = True
    (exp_bad_schema / "claims_map.json").write_text(json.dumps(cm_bad_schema), encoding="utf-8")
    with pytest.raises(ValueError, match="claimsMap schema"):
        web_build.build_first_slice(exp_bad_schema, tmp_path / "out_bad_cm_schema", repo_root=REPO_ROOT)

    exp_bad_counts = tmp_path / "exp_bad_cm_counts"
    shutil.copytree(exp_dir, exp_bad_counts)
    cm_bad_counts = copy.deepcopy(cm_doc)
    cm_bad_counts["counts"]["links"] = 99
    (exp_bad_counts / "claims_map.json").write_text(json.dumps(cm_bad_counts), encoding="utf-8")
    with pytest.raises(ValueError, match="counts disagree"):
        web_build.build_first_slice(exp_bad_counts, tmp_path / "out_bad_cm_counts", repo_root=REPO_ROOT)

    exp_bad_node = tmp_path / "exp_bad_cm_node"
    shutil.copytree(exp_dir, exp_bad_node)
    cm_bad_node = copy.deepcopy(cm_doc)
    cm_bad_node["links"][0]["target"] = "n:missing"
    (exp_bad_node / "claims_map.json").write_text(json.dumps(cm_bad_node), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown node"):
        web_build.build_first_slice(exp_bad_node, tmp_path / "out_bad_cm1", repo_root=REPO_ROOT)

    exp_demo_cm = tmp_path / "exp_demo_cm"
    shutil.copytree(exp_dir, exp_demo_cm)
    cm_demo = copy.deepcopy(cm_doc)
    cm_demo["links"][0]["papers"][0]["paper_id"] = "PMC0000001"
    (exp_demo_cm / "claims_map.json").write_text(json.dumps(cm_demo), encoding="utf-8")
    with pytest.raises(ValueError, match="demo paper"):
        web_build.build_first_slice(exp_demo_cm, tmp_path / "out_bad_cm2", repo_root=REPO_ROOT)

    exp_cm_xss = tmp_path / "exp_cm_xss"
    shutil.copytree(exp_dir, exp_cm_xss)
    cm_xss = copy.deepcopy(cm_doc)
    cm_xss["nodes"][0]["label"] = HOSTILE
    cm_xss["links"][0]["papers"][0]["paper_id"] = HOSTILE
    cm_xss["links"][0]["papers"][0]["claims"][0]["claim_id"] = HOSTILE
    (exp_cm_xss / "claims_map.json").write_text(json.dumps(cm_xss), encoding="utf-8")
    out_cm_xss = tmp_path / "out_cm_xss"
    web_build.build_first_slice(exp_cm_xss, out_cm_xss, repo_root=REPO_ROOT)
    map_xss_html = (out_cm_xss / "map" / "index.html").read_text(encoding="utf-8")
    assert "<script>alert(2)</script>" not in map_xss_html
    assert "<img src=x" not in map_xss_html
    assert "&lt;script&gt;alert(2)&lt;/script&gt;" in map_xss_html

    # Verify .github/workflows/pages.yml main-only + build/deploy job split invariants
    pages_yml_path = REPO_ROOT / ".github" / "workflows" / "pages.yml"
    assert pages_yml_path.is_file()
    pages_raw = pages_yml_path.read_text(encoding="utf-8")
    pages_doc = yaml.safe_load(pages_raw)
    triggers = pages_doc.get("on") or pages_doc.get(True)
    assert set(triggers.keys()) == {"push", "workflow_dispatch", "schedule"}
    assert triggers["push"]["branches"] == ["main"]
    assert "pull_request" not in pages_raw.replace("github.event_name != 'pull_request'", "")
    assert "pull_request_target" not in pages_raw
    assert pages_doc["permissions"] == {}
    assert set(pages_doc["jobs"].keys()) == {
        "build-wheelhouse",
        "build",
        "deploy",
        "publish-map-release",
        "pack-site-bundle",
        "publish-site-bundle",
    }
    build_job = pages_doc["jobs"]["build"]
    deploy_job = pages_doc["jobs"]["deploy"]
    assert build_job["permissions"] == {"contents": "read", "pages": "read"}
    assert build_job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert deploy_job["if"] == "github.repository == 'Harlan144/Agents4Bio' && github.ref == 'refs/heads/main'"
    assert deploy_job["needs"] == ["build", "publish-map-release"]
    assert deploy_job["permissions"] == {"pages": "write", "id-token": "write"}
    assert "a4b export-site-data" in pages_raw
    assert "python -I web/build.py" in pages_raw
    assert '--site-url "https://agents4bio.com"' in pages_raw
    assert "steps.pages.outputs.base_url" not in pages_raw
