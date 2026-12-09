"""Tests for site visual polish, mobile walkthrough fixes, /map/ layout nits, and radial graph packing."""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE, with_synth_ot_registry  # noqa: E402
from test_kan213_papers_list_capped_map import (  # noqa: E402
    _make_synthetic_claims_map,
    _write_v02_entry,
)
from test_map_interactive_network import _find_node_binary, _make_synthetic_cm  # noqa: E402
import web.build as web_build  # noqa: E402
import web.map_network as map_network  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tests must not touch the network")

    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(scope="module")
def export_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    base = tmp_path_factory.mktemp("visual_polish")
    build_open_targets_tables(OT_FIXTURE, base / "tables")
    compile_edge_views(base / "tables", base / "views", combine=["open_core", "share_alike"])
    papers_root = base / "papers"
    _write_v02_entry(papers_root, "PMC0000965", 2, contributor="fake_alice")
    reg = with_synth_ot_registry(Registry.load(REPO_ROOT))
    out = base / "export"
    export_site_data([SYNTH_DISEASE], papers_root, base / "views", out, reg=reg)
    return out


def test_hero_share_on_own_row_without_stray_middot(tmp_path: Path, export_dir: Path) -> None:
    site = tmp_path / "dist_hero"
    web_build.build_first_slice(export_dir, site, repo_root=REPO_ROOT, site_url="https://agents4bio.com")
    home_html = (site / "index.html").read_text(encoding="utf-8")

    assert 'See the setup guide</a>.</p>' in home_html
    assert '&middot; <a class="share-x-pill"' not in home_html
    assert '<div class="join-share-row"><a class="share-x-pill"' in home_html


def test_home_compact_contributors_vs_full_points_leaderboard(tmp_path: Path, export_dir: Path) -> None:
    site = tmp_path / "dist_lb"
    web_build.build_first_slice(export_dir, site, repo_root=REPO_ROOT, site_url="https://agents4bio.com")
    home_html = (site / "index.html").read_text(encoding="utf-8")
    points_html = (site / "points" / "index.html").read_text(encoding="utf-8")

    contrib_sec = home_html.split('<section id="contributors"', 1)[1].split("</section>", 1)[0]
    home_headers = re.findall(r"<th>([^<]+)</th>", contrib_sec)
    assert home_headers == ["Contributor", "Papers", "Points"]

    points_sec = points_html.split('<section id="points"', 1)[1].split("</section>", 1)[0]
    points_headers = re.findall(r"<th>([^<]+)</th>", points_sec)[:6]
    assert points_headers == ["Contributor", "Papers entered", "Claims entered", "Reviews", "Reruns", "Points"]


def test_map_two_stat_kpi_row_and_nowrap_date(tmp_path: Path, export_dir: Path) -> None:
    cm_two = _make_synthetic_claims_map(n_edges=0, n_single=6)
    cm_two_path = tmp_path / "cm_two.json"
    cm_two_path.write_text(json.dumps(cm_two), encoding="utf-8")
    site_two = tmp_path / "dist_two"
    web_build.build_first_slice(export_dir, site_two, repo_root=REPO_ROOT, built_at="2026-12-08 12:00 UTC", claims_map_override=cm_two_path)
    map_two = (site_two / "map" / "index.html").read_text(encoding="utf-8")
    assert 'class="metrics-row metrics-row-2"' in map_two
    assert '<span class="map-date-nowrap">built <strong>2026-12-08</strong></span>' in map_two

    cm_four = _make_synthetic_claims_map(n_edges=2, n_single=6)
    cm_four_path = tmp_path / "cm_four.json"
    cm_four_path.write_text(json.dumps(cm_four), encoding="utf-8")
    site_four = tmp_path / "dist_four"
    web_build.build_first_slice(export_dir, site_four, repo_root=REPO_ROOT, built_at="2026-12-08 12:00 UTC", claims_map_override=cm_four_path)
    map_four = (site_four / "map" / "index.html").read_text(encoding="utf-8")
    assert 'class="metrics-row"' in map_four
    assert 'metrics-row-2' not in map_four


def test_css_walkthrough_clearance_mobile_scroll_tsv_tabs_and_hit_areas() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)
    assert not re.findall(r"#[0-9A-Fa-f]{3,8}\b", css_no_comments)

    # Fig. 2b highlight box clearance & outside-top badge
    bbox_body = site_css.split(".wt-fig-bbox {", 1)[1].split("}", 1)[0]
    assert "top: -6px;" in bbox_body
    assert "bottom: -6px;" in bbox_body
    label_body = site_css.split(".wt-fig-bbox-label {", 1)[1].split("}", 1)[0]
    assert "bottom: calc(100% + 5px);" in label_body

    # TSV numeric/CI columns nowrap
    assert ".wt-tsv-table th:nth-child(n+2)," in site_css
    assert ".wt-tsv-table td:nth-child(n+2)" in site_css

    # No nested vertical scroll on mobile .wt-paper-sheet
    assert "@media (max-width: 900px)" in site_css
    tail_900 = site_css.split("@media (max-width: 900px)", 1)[1]
    assert ".wt-paper-sheet { max-height: none; overflow-y: visible; }" in tail_900

    # 5-tab spacing on <= 480px & hit targets on <= 640px
    assert ".wt-step-bar" in site_css.split("@media (max-width: 480px)", 2)[2]
    assert ".site-footer a" in site_css
    assert ".metrics-row-2" in site_css
    assert ".map-date-nowrap" in site_css
    assert ".join-share-row" in site_css

    # .join-paste-hint a must stay inline (not inline-block) so the trailing period
    # after "See the setup guide</a>." never wraps orphaned onto its own line.
    paste_hint_rules = re.findall(r"\.join-paste-hint\s+a\s*\{([^}]*)\}", css_no_comments)
    assert paste_hint_rules
    for rule_body in paste_hint_rules:
        assert not re.search(r"\bdisplay\s*:\s*inline-block\b", rule_body)
        assert not re.search(r"\bdisplay\s*:\s*inline-flex\b", rule_body)
        assert not re.search(r"\bdisplay\s*:\s*block\b", rule_body)


def test_css_metrics_row_cascade_and_responsive_overrides() -> None:
    site_css = (REPO_ROOT / "web" / "assets" / "site.css").read_text(encoding="utf-8")
    css_no_comments = re.sub(r"/\*.*?\*/", "", site_css, flags=re.S)

    desktop_part, media_920_tail = css_no_comments.split("@media (max-width: 920px)", 1)
    base_match = re.search(r"(?m)^\s*\.metrics-row\s*\{[^}]*grid-template-columns:\s*repeat\(4,\s*1fr\);", desktop_part)
    assert base_match is not None

    # No .metrics-row-2 / .metrics-row-3 rule may precede .metrics-row in desktop CSS
    before_base = desktop_part[: base_match.start()]
    assert ".metrics-row-2" not in before_base
    assert ".metrics-row-3" not in before_base

    after_base = desktop_part[base_match.end() :]
    r2_match = re.search(
        r"\.metrics-row\.metrics-row-2\s*\{[^}]*grid-template-columns:\s*repeat\(2,\s*1fr\);",
        after_base,
    )
    r3_match = re.search(
        r"\.metrics-row\.metrics-row-3\s*\{[^}]*grid-template-columns:\s*repeat\(3,\s*1fr\);",
        after_base,
    )
    assert r2_match is not None
    assert r3_match is not None

    # Tablet (<= 920px) and mobile (<= 640px) must match desktop specificity
    assert re.search(r"\.metrics-row\.metrics-row-2\s*\{\s*grid-template-columns:\s*repeat\(2,\s*1fr\);", media_920_tail)
    assert re.search(r"\.metrics-row\.metrics-row-3\s*\{\s*grid-template-columns:\s*repeat\(2,\s*1fr\);", media_920_tail)

    media_640_tail = media_920_tail.split("@media (max-width: 640px)", 1)[1]
    assert re.search(r"\.metrics-row\s*\{\s*grid-template-columns:\s*1fr;", media_640_tail)
    assert re.search(r"\.metrics-row\.metrics-row-2\s*\{\s*grid-template-columns:\s*1fr;", media_640_tail)
    assert re.search(r"\.metrics-row\.metrics-row-3\s*\{\s*grid-template-columns:\s*1fr;", media_640_tail)


def test_radial_component_packing_and_map_js_entities_plural() -> None:
    # Build a graph with 1 main cluster + many small components and verify radial layout
    cm = _make_synthetic_cm(120, 180, n_edges=6)
    payload = map_network.build_map_network_payload(cm)
    assert payload["meta"]["components"] >= 2

    # Component 0 (largest) should sit near the origin (0, 0), surrounded radially by smaller components
    comp0_pts = [(r[9], r[10]) for r in payload["nodes"] if r[8] == 0]
    other_pts = [(r[9], r[10]) for r in payload["nodes"] if r[8] != 0]
    mean_r0 = sum(math.hypot(x, y) for x, y in comp0_pts) / len(comp0_pts)
    mean_ro = sum(math.hypot(x, y) for x, y in other_pts) / len(other_pts)
    assert mean_ro > mean_r0

    # Verify pluralization fix ("multi-paper entities", never "multi-paper entitys")
    js_path = REPO_ROOT / "web" / "assets" / "map_network.js"
    js_src = js_path.read_text(encoding="utf-8")
    assert "multi-paper entitys" not in js_src
    assert "'multi-paper entities'" in js_src
    assert "fitClusterCore" in js_src

    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    payload_2 = {
        "v": 1,
        "meta": {"total_nodes": 2, "total_links": 1, "shown_nodes": 2, "shown_links": 1, "components": 1, "multi_paper_nodes": 2, "edges_2plus": 1, "truncated": False},
        "nodes": [
            [0, "GENE_A", "gene", "ENSG00000000001", 1, 2, 3, 1, 0, 0.0, 0.0],
            [1, "GENE_B", "gene", "ENSG00000000002", 1, 3, 4, 1, 0, 30.0, 0.0],
        ],
        "links": [[0, 1, 1, 1, 0, 1, 2, 2, "regulates", "papers", ["PMC1111111"]]],
    }
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[2], 'utf8');
const payloadJson = process.argv[3];
class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase(); this.children = []; this.attrs = {}; this.style = {};
    this._text = ''; this.hidden = false; this.listeners = {};
    this.classList = { toggle: () => {} }; this.parentElement = { clientWidth: 800, clientHeight: 560 };
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() { return this.children.length ? this.children.map(c => c.textContent || '').join('') : this._text; }
  set textContent(v) { this.children = []; this._text = String(v == null ? '' : v); }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  getContext() {
    return { save(){}, restore(){}, setTransform(){}, fillRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, arc(){}, fill(){}, closePath(){}, strokeText(){}, fillText(){}, setLineDash(){}, measureText(s){ return { width: String(s).length * 6 }; } };
  }
  querySelector(sel) {
    const attr = sel.match(/^\[([^\]]+)\]$/);
    if (!attr) return null;
    for (const c of this.children) { if (c.getAttribute(attr[1]) !== null) return c; }
    return null;
  }
  querySelectorAll() { return []; }
}
const stage = new El('div');
stage.setAttribute('data-map-network', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
[statusEl, inspector, canvas].forEach(c => stage.appendChild(c));
const document = {
  documentElement: { dataset: { theme: 'light' } },
  createElement: (tag) => new El(tag),
  querySelectorAll: (sel) => sel === '[data-map-network]' ? [stage] : [],
  addEventListener: () => {}
};
vm.runInNewContext(code, {
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {} },
  document,
  navigator: {},
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(JSON.parse(payloadJson)) }),
  Math, Number, String, Array, Object, Promise, Date
});
setImmediate(() => {
  process.stdout.write(inspector.textContent);
});
"""
    with tempfile.TemporaryDirectory() as td:
        hpath = Path(td) / "h.js"
        hpath.write_text(harness, encoding="utf-8")
        proc = subprocess.run(
            [str(node_bin), str(hpath), str(js_path), json.dumps(payload_2)],
            capture_output=True,
            text=True,
            check=True,
        )
    assert "2 multi-paper entities" in proc.stdout
    assert "entitys" not in proc.stdout


def _count_component_overlaps(
    coords_by_idx: dict[int, tuple[float, float]],
    components: list[list[int]],
) -> tuple[int, int]:
    boxes: list[tuple[float, float, float, float]] = []
    circles: list[tuple[float, float, float]] = []
    for comp in components:
        pts = [coords_by_idx[u] for u in comp]
        for x, y in pts:
            assert math.isfinite(x) and math.isfinite(y)
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        cx = sum(xs) / len(xs)
        cy = sum(ys) / len(ys)
        n = len(comp)
        pad = 8.0 if n <= 3 else (12.0 if n <= 10 else 18.0)
        rad = max((math.hypot(x - cx, y - cy) for x, y in pts), default=0.0) + pad
        circles.append((cx, cy, rad))
        boxes.append((min(xs), max(xs), min(ys), max(ys)))

    circle_overlaps = 0
    aabb_overlaps = 0
    for i in range(len(components)):
        x0, x1, y0, y1 = boxes[i]
        cx, cy, r = circles[i]
        for j in range(i + 1, len(components)):
            ox0, ox1, oy0, oy1 = boxes[j]
            ocx, ocy, orad = circles[j]
            if math.hypot(cx - ocx, cy - ocy) < r + orad:
                circle_overlaps += 1
            if not (x1 < ox0 or ox1 < x0 or y1 < oy0 or oy1 < y0):
                aabb_overlaps += 1
    return circle_overlaps, aabb_overlaps


def test_pack_components_non_overlap_and_scaling_stress() -> None:
    # 1. 250 4-node squares [-75, 75]^2 + 1 4-node square [-35, 35]^2 (1,004 nodes)
    comps_sq = [[i * 4 + k for k in range(4)] for i in range(251)]
    coords_sq = [[(-75.0, -75.0), (75.0, -75.0), (75.0, 75.0), (-75.0, 75.0)] for _ in range(250)]
    coords_sq.append([(-35.0, -35.0), (35.0, -35.0), (35.0, 35.0), (-35.0, 35.0)])
    packed_sq = map_network._pack_components(comps_sq, coords_sq)
    assert packed_sq == map_network._pack_components(comps_sq, coords_sq)
    assert _count_component_overlaps(packed_sq, comps_sq) == (0, 0)

    # 2. 250 pair components [-100, 0]..[100, 0] + 1 pair [-50, 0]..[50, 0] (502 nodes)
    comps_pair = [[i * 2, i * 2 + 1] for i in range(251)]
    coords_pair = [[(-100.0, 0.0), (100.0, 0.0)] for _ in range(250)]
    coords_pair.append([(-50.0, 0.0), (50.0, 0.0)])
    packed_pair = map_network._pack_components(comps_pair, coords_pair)
    assert _count_component_overlaps(packed_pair, comps_pair) == (0, 0)

    # 3. 400 disjoint pair components (800 nodes) through build_map_network_payload under 2s
    nodes = [
        {
            "id": f"n{i}",
            "kind": "gene",
            "label": f"G{i}",
            "n_claims": 1,
            "n_papers": 1,
        }
        for i in range(800)
    ]
    links = [
        {
            "key": f"k{i}",
            "source": f"n{2 * i}",
            "target": f"n{2 * i + 1}",
            "directed": False,
            "predicate_family": "associated_with",
            "predicate_family_label": "associated with",
            "n_claims": 1,
            "n_papers": 1,
            "papers": [{"paper_id": "PMC1"}],
            "directions": ["increase"],
            "directions_agree": True,
            "independence_rule": "different_paper_ids",
            "status": "claim",
        }
        for i in range(400)
    ]
    t0 = time.perf_counter()
    payload = map_network.build_map_network_payload({"nodes": nodes, "links": links})
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0, f"400-component payload took {elapsed:.3f}s (>= 2.0s)"
    assert payload["meta"]["shown_nodes"] == 800
    assert payload["meta"]["components"] == 400

    coords_out = {r[0]: (r[9], r[10]) for r in payload["nodes"]}
    by_comp: dict[int, list[int]] = {}
    for r in payload["nodes"]:
        by_comp.setdefault(r[8], []).append(r[0])
    assert _count_component_overlaps(coords_out, list(by_comp.values())) == (0, 0)

    # 4. 1,500 singleton components pack deterministically without overlap via spiral cursor carry-forward
    comps_single = [[i] for i in range(1500)]
    coords_single = [[(0.0, 0.0)] for _ in range(1500)]
    packed_single = map_network._pack_components(comps_single, coords_single)
    assert packed_single == map_network._pack_components(comps_single, coords_single)
    assert _count_component_overlaps(packed_single, comps_single) == (0, 0)
