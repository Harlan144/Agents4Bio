"""KAN-211: turn on search-engine indexing cleanly (robots.txt, canonical links, and sitemap.xml)."""

from __future__ import annotations

from pathlib import Path
import re
import socket
import sys
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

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
from ot_synth_fixture import SYNTH_DISEASE, patch_registry_load, with_synth_ot_registry  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    patch_registry_load(monkeypatch)


@pytest.fixture(scope="module")
def reg() -> Registry:
    return with_synth_ot_registry(Registry.load(REPO_ROOT))


@pytest.fixture(scope="module")
def views(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("kan211_views")
    build_open_targets_tables(OT_FIXTURE, out / "tables")
    compile_edge_views(out / "tables", out / "views", combine=["open_core", "share_alike"])
    return out / "views"


def _write_v02_entry(papers_root: Path, paper_id: str, contributor: str) -> Path:
    shard = paper_id[:7]
    dest = papers_root / shard / paper_id
    dest.mkdir(parents=True, exist_ok=True)
    head = {"schema_version": "0.2", "paper_id": paper_id}
    paper_doc = {
        **head,
        "registry_version": "2026.12.ensembl-verified-v0.2",
        "kind": "research",
        "pmcid": paper_id,
        "title": f"FAKE study on {paper_id}",
        "year": 2026,
        "journal": "FAKE Journal",
        "access_status": "open_access_reuse",
        "license": "CC-BY-4.0",
        "retracted": False,
        "provenance": {
            "contributor": contributor,
            "agent": "fake-agent",
            "model": "fake-model-1",
        },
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
            "claim_id": "c01",
            "subject": {"kind": "rna", "label": "FAKE_GENE_1"},
            "predicate": "differs_between",
            "object": {"kind": "disease", "label": "FAKE_DISEASE_A"},
            "direction": "increase",
            "comparison": {"type": "two_group", "comparator": {"label": "FAKE_HEALTHY_GROUP"}},
            "context_id": "ctx1",
            "significance": "not_reported",
            "claim_type": "qualitative_result",
            "asserted_strength": "associational",
            "author_certainty": "demonstrated",
            "backed_by": ["exp1"],
            "rests_on": "text",
            "locator": {"section": "Results"},
        }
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


def test_built_site_is_indexable_with_valid_robots_canonical_and_sitemap(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    for pid, contrib in (("PMC0000971", "Fake_Alice"), ("PMC0000972", "fake_bob")):
        assert validate_entry(_write_v02_entry(papers_root, pid, contrib), reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-06 14:30 UTC",
        site_url="https://agents4bio.com/",
    )

    html_files = sorted(site_dir.rglob("*.html"))
    assert len(html_files) >= 12  # 10 core pages + 2 contributor pages

    canonical_urls: set[str] = set()
    for html_path in html_files:
        text = html_path.read_text(encoding="utf-8")
        assert not re.search(r'<meta[^>]+name=["\']robots["\']', text, re.IGNORECASE), f"robots meta tag in {html_path}"
        assert "noindex" not in text.lower(), f"noindex found in {html_path}"
        assert "nofollow" not in text.lower(), f"nofollow found in {html_path}"

        canon_matches = re.findall(r'<link\s+rel="canonical"\s+href="([^"]+)"\s*/?>', text)
        assert len(canon_matches) == 1, f"expected 1 canonical link in {html_path}, got {canon_matches}"
        og_matches = re.findall(r'<meta\s+property="og:url"\s+content="([^"]+)"\s*/?>', text)
        assert canon_matches == og_matches
        canonical_urls.add(canon_matches[0])

    robots_txt = (site_dir / "robots.txt").read_text(encoding="utf-8")
    assert "User-agent: *" in robots_txt
    assert "Allow: /" in robots_txt
    assert "Sitemap: https://agents4bio.com/sitemap.xml" in robots_txt
    assert "Disallow: /" not in robots_txt

    sitemap_path = site_dir / "sitemap.xml"
    assert sitemap_path.is_file()
    sitemap_raw = sitemap_path.read_text(encoding="utf-8")
    root = ET.fromstring(sitemap_raw)
    assert root.tag == f"{{{SITEMAP_NS}}}urlset"

    sitemap_locs: list[str] = []
    for url_el in root.findall(f"{{{SITEMAP_NS}}}url"):
        loc = url_el.findtext(f"{{{SITEMAP_NS}}}loc")
        lastmod = url_el.findtext(f"{{{SITEMAP_NS}}}lastmod")
        assert loc is not None
        assert lastmod == "2026-12-06"
        parsed = urlparse(loc)
        assert parsed.scheme == "https"
        assert parsed.netloc == "agents4bio.com"
        sitemap_locs.append(loc)

    expected_urls = {
        "https://agents4bio.com/",
        "https://agents4bio.com/papers/",
        "https://agents4bio.com/paper/",
        "https://agents4bio.com/disease/",
        "https://agents4bio.com/map/",
        "https://agents4bio.com/live/",
        "https://agents4bio.com/walkthrough/",
        "https://agents4bio.com/about/",
        "https://agents4bio.com/desk/",
        "https://agents4bio.com/points/",
        "https://agents4bio.com/quests/",
        "https://agents4bio.com/join/",
        "https://agents4bio.com/support/",
        "https://agents4bio.com/contributors/fake_alice/",
        "https://agents4bio.com/contributors/fake_bob/",
    }
    assert len(sitemap_locs) == len(set(sitemap_locs))
    assert set(sitemap_locs) == expected_urls
    assert set(sitemap_locs) == canonical_urls

    # Zero local paths or private/non-HTTPS URLs in sitemap.xml or robots.txt
    for artifact_text in (sitemap_raw, robots_txt):
        assert str(tmp_path) not in artifact_text
        assert str(REPO_ROOT) not in artifact_text
        assert "file://" not in artifact_text
        assert "localhost" not in artifact_text
        assert "127.0.0.1" not in artifact_text
        # Only the XML namespace declaration uses http://; every <loc> / Sitemap: is https://
        non_ns = artifact_text.replace(f'xmlns="{SITEMAP_NS}"', "")
        assert "http://" not in non_ns

    # Single-file specimens also omit noindex/nofollow and keep canonical links
    spec_dir = tmp_path / "specimens"
    web_build.build_single_file_specimens(exp_dir, spec_dir, repo_root=REPO_ROOT)
    for spec_name, expected_canon in (
        ("home.html", "https://agents4bio.com/"),
        ("claims_map.html", "https://agents4bio.com/map/"),
        ("walkthrough.html", "https://agents4bio.com/walkthrough/"),
    ):
        spec_txt = (spec_dir / spec_name).read_text(encoding="utf-8")
        assert "noindex" not in spec_txt.lower()
        assert "nofollow" not in spec_txt.lower()
        assert not re.search(r'<meta[^>]+name=["\']robots["\']', spec_txt, re.IGNORECASE)
        assert f'<link rel="canonical" href="{expected_canon}" />' in spec_txt


def test_robots_and_sitemap_fallback_for_non_https_site_url_and_xml_escaping(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    assert validate_entry(_write_v02_entry(papers_root, "PMC0000973", "fake_carol"), reg=reg) == []
    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    # Non-HTTPS / placeholder site_url safely falls back to _public_site_url(site_url)
    site_dir = tmp_path / "dist_fallback"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        site_url=str(tmp_path / "local_preview"),
    )
    robots_txt = (site_dir / "robots.txt").read_text(encoding="utf-8")
    assert "Allow: /" in robots_txt
    assert f"Sitemap: {web_build.PUBLIC_SITE_URL}/sitemap.xml" in robots_txt
    assert str(tmp_path) not in robots_txt

    sitemap_raw = (site_dir / "sitemap.xml").read_text(encoding="utf-8")
    assert str(tmp_path) not in sitemap_raw
    root = ET.fromstring(sitemap_raw)
    locs = [el.text for el in root.findall(f".//{{{SITEMAP_NS}}}loc")]
    assert f"{web_build.PUBLIC_SITE_URL}/" in locs
    assert f"{web_build.PUBLIC_SITE_URL}/contributors/fake_carol/" in locs

    # XML entity escaping in sitemap.xml
    xml_out = web_build._render_sitemap_xml(
        ["index.html", "a&b'\"<tag>/index.html"],
        site_url="https://example.org/?x=1&y=2",
        lastmod="2026-12-06&<bad>",
    )
    parsed = ET.fromstring(xml_out)
    parsed_locs = [el.text for el in parsed.findall(f".//{{{SITEMAP_NS}}}loc")]
    assert parsed_locs == [
        "https://example.org/?x=1&y=2/",
        "https://example.org/?x=1&y=2/a&b'\"<tag>/",
    ]
    assert parsed.findtext(f".//{{{SITEMAP_NS}}}lastmod") == "2026-12-06&<bad>"
