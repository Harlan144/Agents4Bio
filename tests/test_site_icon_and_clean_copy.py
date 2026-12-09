"""Tests for site favicon + header brand SVG mark, tagline removal, and clean user-facing copy."""

from __future__ import annotations

import base64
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
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, stage_synth_kan129_papers, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
PAPERS_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan129_papers"
DISEASE = SYNTH_DISEASE
PID = "PMC9900129"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def built_outputs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, Path]:
    base = tmp_path_factory.mktemp("site_icon_copy")
    tables_dir = base / "tables"
    views_dir = base / "views"
    papers_root = base / "papers"
    exp_dir = base / "export"
    site_dir = base / "dist"
    spec_dir = base / "specimens"

    build_open_targets_tables(OT_FIXTURE, tables_dir)
    compile_edge_views(tables_dir, views_dir, combine=["open_core", "share_alike"])

    stage_synth_kan129_papers(base, licence="CC-BY-4.0")

    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    export_site_data([DISEASE], papers_root, views_dir, exp_dir, include_share_alike=False, reg=reg)
    web_build.build_first_slice(exp_dir, site_dir, repo_root=REPO_ROOT, site_url="https://example.org")
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT, site_url="https://example.org")
    return exp_dir, site_dir, spec_dir


def test_favicon_and_header_brand_svg_render_in_multipage_and_specimens(
    built_outputs: tuple[Path, Path, Path],
) -> None:
    _, site_dir, spec_dir = built_outputs
    favicon_src = REPO_ROOT / "web" / "assets" / "favicon.svg"
    assert favicon_src.is_file()
    favicon_bytes = favicon_src.read_bytes()
    assert (site_dir / "assets" / "favicon.svg").read_bytes() == favicon_bytes

    multipage_rels = (
        ("index.html", "assets/favicon.svg"),
        ("papers/index.html", "../assets/favicon.svg"),
        ("map/index.html", "../assets/favicon.svg"),
        ("walkthrough/index.html", "../assets/favicon.svg"),
        ("desk/index.html", "../assets/favicon.svg"),
        ("points/index.html", "../assets/favicon.svg"),
        ("join/index.html", "../assets/favicon.svg"),
    )
    for rel, expected_href in multipage_rels:
        html_txt = (site_dir / rel).read_text(encoding="utf-8")
        assert f'<link rel="icon" type="image/svg+xml" href="{expected_href}" />' in html_txt
        assert '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">' in html_txt
        assert "#34D399" in html_txt
        assert "#FF7A59" in html_txt
        assert '<span class="brand-wordmark">Agents for Biology</span>' in html_txt
        assert "brand-tag" not in html_txt

    for fname in ("home.html", "claims_map.html", "walkthrough.html"):
        html_txt = (spec_dir / fname).read_text(encoding="utf-8")
        m = re.search(r'<link rel="icon" type="image/svg\+xml" href="data:image/svg\+xml;base64,([^"]+)" />', html_txt)
        assert m is not None, f"missing data-URI SVG favicon in {fname}"
        assert base64.b64decode(m.group(1)) == favicon_bytes
        assert '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">' in html_txt
        assert "#34D399" in html_txt
        assert "#FF7A59" in html_txt
        assert '<span class="brand-wordmark">Agents for Biology</span>' in html_txt
        assert "brand-tag" not in html_txt


def test_tagline_and_internal_format_jargon_removed_while_join_md_untouched(
    built_outputs: tuple[Path, Path, Path],
) -> None:
    _, site_dir, spec_dir = built_outputs
    jargon_re = re.compile(
        r"(format\s+0\.[12]|version\s+0\.[12]|\bv0\.[12]\b|biology,\s*revisited|seed\s+entry)",
        re.IGNORECASE,
    )
    visible_seed_re = re.compile(r"\bseed\b", re.IGNORECASE)

    pages = [
        site_dir / "index.html",
        site_dir / "papers" / "index.html",
        site_dir / "map" / "index.html",
        site_dir / "walkthrough" / "index.html",
        site_dir / "desk" / "index.html",
        site_dir / "points" / "index.html",
        site_dir / "join" / "index.html",
        spec_dir / "home.html",
        spec_dir / "claims_map.html",
        spec_dir / "walkthrough.html",
    ]
    for page in pages:
        txt = page.read_text(encoding="utf-8")
        match = jargon_re.search(txt)
        assert match is None, f"unexpected jargon/tagline {match.group(0)!r} in {page}"
        visible_txt = re.sub(r"<script.*?</script>|<style.*?</style>", " ", txt, flags=re.S)
        seed_match = visible_seed_re.search(visible_txt)
        assert seed_match is None, f"unexpected visitor-facing {seed_match.group(0)!r} in {page}"

    join_txt = (site_dir / "join.txt").read_text(encoding="utf-8")
    assert join_txt == (REPO_ROOT / "docs" / "JOIN.md").read_text(encoding="utf-8")
    assert 'schema_version: "0.4"' in join_txt


def test_missing_favicon_fails_loudly(tmp_path: Path) -> None:
    empty_assets = tmp_path / "assets"
    empty_assets.mkdir()
    with pytest.raises(FileNotFoundError, match="favicon.svg"):
        web_build._load_favicon_assets(empty_assets)
