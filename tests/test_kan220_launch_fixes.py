"""KAN-220 launch fixes: contributor reassignment, /desk/ cleanup, hidden 0-in-progress pill, /map/ empty state, /join/ fallback link, and phone dropdown safety."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.schema_v02 import validate_entry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, SYNTH_DISEASE_NAME  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE
HUMAN = "NCBITaxon:9606"


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def views(views_dir: Path) -> Path:
    return views_dir

from conftest import write_paper_entry


def _write_v02_entry(
    papers_root: Path, paper_id: str, *, contributor: str = "fake_alice", title: str = "FAKE unrelated yeast study",
) -> Path:
    return write_paper_entry(
        papers_root, paper_id, contributor=contributor, title=title, year=2025, include_doi=False,
        include_context_disease=False, disease_id=None, disease_label="FAKE_OTHER_TRAIT",
        gene_label="FAKE_UNRELATED_GENE", comparator_label="FAKE_CTRL",
    )


def test_pmc10724693_reassigned_and_no_dryrun_tsc2_in_live_papers() -> None:
    p_yaml = REPO_ROOT / "papers" / "PMC1072" / "PMC10724693" / "paper.yaml"
    doc = yaml.safe_load(p_yaml.read_text(encoding="utf-8"))
    assert doc["provenance"]["contributor"] == "Harlan144"

    for paper_file in (REPO_ROOT / "papers").rglob("paper.yaml"):
        txt = paper_file.read_text(encoding="utf-8")
        assert "dryrun_tsc2" not in txt, f"found dryrun_tsc2 in {paper_file}"


def test_desk_map_join_inprogress_and_mobile_css_launch_fixes(
    tmp_path: Path, views: Path, reg: Registry
) -> None:
    papers_root = tmp_path / "papers"
    e1 = _write_v02_entry(papers_root, "PMC0000201", title="FAKE gait and cadmium biology study")
    assert validate_entry(e1, reg=reg) == []

    exp_dir = tmp_path / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, reg=reg)

    ip0 = tmp_path / "ip0.json"
    ip0.write_text(
        json.dumps({"status": "ok", "in_progress_drafts": 0, "open_prs": 0, "checked_at": "2026-12-05T12:00:00Z"}),
        encoding="utf-8",
    )

    site_dir = tmp_path / "dist"
    web_build.build_first_slice(
        exp_dir,
        site_dir,
        repo_root=REPO_ROOT,
        site_url="https://agents4bio.com",
        github_repo="Harlan144/Agents4Bio",
        in_progress_json=ip0,
    )

    # 1. /desk/ has <h1>Diseases</h1>, no stale top box, accurate disease summary, and no mislabeled Disease view column
    desk_html = (site_dir / "desk" / "index.html").read_text(encoding="utf-8")
    assert "<h1>Diseases</h1>" in desk_html
    assert "Papers open to claim" not in desk_html
    assert "Unclaimed paper queue" not in desk_html
    assert f"Exported disease coverage (1)" in desk_html
    assert SYNTH_DISEASE_NAME in desk_html
    assert "<th>Disease view</th>" not in desk_html
    desk_table_html = desk_html.split('<table id="desk-papers-table"', 1)[1].split("</table>", 1)[0]
    assert SYNTH_DISEASE_NAME not in desk_table_html
    assert DISEASE not in desk_table_html
    assert "PMC0000201" in desk_table_html

    # 2. Home hides 0 papers in progress right now
    home_html = (site_dir / "index.html").read_text(encoding="utf-8")
    assert "data-in-progress-note" not in home_html
    assert "0 papers in progress right now" not in home_html

    # 3. /map/ empty-state container + safe DOM notice in app.js
    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    assert 'id="map-download"' in map_html
    assert 'id="claims-map-empty"' in map_html
    assert 'data-cmap-empty' in map_html
    assert 'data-download-href="#map-download"' in map_html
    app_js = (site_dir / "assets" / "app.js").read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML"):
        assert forbidden not in app_js
    assert "No match in the " in app_js
    assert "total links)." in app_js
    assert "Browse all papers" in app_js
    assert "a4b_map.sqlite" in app_js

    # 4. /join/ includes raw GitHub JOIN.md fallback link beside join.txt
    join_html = (site_dir / "join" / "index.html").read_text(encoding="utf-8")
    assert 'href="../join.txt"' in join_html
    assert 'href="https://raw.githubusercontent.com/Harlan144/Agents4Bio/main/docs/JOIN.md"' in join_html
    assert "fallback on GitHub" in join_html

    # 5. Phone dropdown containment CSS (<=720px / <=640px / <=480px) with zero hardcoded hexes
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)
    assert "@media (max-width: 720px)" in site_css
    tail_720 = site_css.split("@media (max-width: 720px)", 1)[1]
    assert "position: static;" in tail_720
    assert "max-width: 100%;" in tail_720
    assert "width: 100%;" in tail_720
    assert "grid-column: 1 / -1;" in tail_720
