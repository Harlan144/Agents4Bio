"""Tests for the interactive 2D Canvas claims network (`web/map_network.py`, `web/assets/map_network.js`, `web/build.py`)."""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT / "tests"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.compiler import compile_edge_views  # noqa: E402
from a4b.imports import build_open_targets_tables  # noqa: E402
from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
from ot_synth_fixture import HUMAN, SYNTH_DISEASE, stage_synth_kan129_papers  # noqa: E402
import web.build as web_build  # noqa: E402
import web.map_network as map_network  # noqa: E402

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"
DISEASE = SYNTH_DISEASE


pytestmark = pytest.mark.usefixtures("no_network", "patch_synth_registry")

@pytest.fixture(scope="module")
def reg(synth_reg: Registry) -> Registry:
    return synth_reg

@pytest.fixture(scope="module")
def base_export(tmp_path_factory: pytest.TempPathFactory, reg: Registry) -> Path:
    root = tmp_path_factory.mktemp("map_net_exp")
    tables = root / "tables"
    views = root / "views"
    build_open_targets_tables(OT_FIXTURE, tables)
    compile_edge_views(tables, views, combine=["open_core", "share_alike"])
    papers_root = stage_synth_kan129_papers(root / "papers")
    exp_dir = root / "export"
    export_site_data([DISEASE], papers_root, views, exp_dir, include_share_alike=False, reg=reg)
    return exp_dir


def _make_synthetic_cm(n_nodes: int, n_links: int, *, n_edges: int = 10, hub_label: str = "SYNTH_HUB_0") -> dict[str, Any]:
    nodes = [
        {
            "id": f"n{i}",
            "kind": ("gene" if i % 4 == 0 else ("disease" if i % 4 == 1 else ("drug_or_perturbation" if i % 4 == 2 else "measured_outcome"))),
            "kind_label": "gene",
            "key": f"ENSG{i:011d}",
            "label": hub_label if i == 0 else f"ENTITY_{i:04d}",
            "has_registry_id": i % 5 != 0 or i == 0,
            "n_claims": max(1, (20 if i < 15 else 2)),
            "n_papers": 5 if i < 12 else 1,
        }
        for i in range(n_nodes)
    ]
    links = []
    for j in range(n_links):
        # Mix multi-component clusters with hub stars
        if j < n_links // 2:
            src_idx = j % min(25, n_nodes)
            tgt_idx = (j % max(1, n_nodes - 1)) + 1
            if src_idx == tgt_idx:
                tgt_idx = (src_idx + 1) % n_nodes
        else:
            comp = (j - n_links // 2) % max(1, (n_nodes // 8))
            base = (comp * 8) % n_nodes
            src_idx = base
            tgt_idx = (base + 1 + (j % 7)) % n_nodes
            if src_idx == tgt_idx:
                tgt_idx = (base + 1) % n_nodes
        is_edge = j < n_edges
        n_pap = 3 if is_edge else 1
        pred_family = "associated_with" if j % 3 == 0 else "differs_between"
        link_key = json.dumps(
            [
                pred_family,
                [json.dumps({"id": f"n{src_idx}"}), json.dumps({"id": f"n{tgt_idx}"})],
                json.dumps({"taxon": HUMAN}),
                None,
                {"idx": j},
            ],
            sort_keys=True,
        )
        links.append(
            {
                "key": link_key,
                "source": f"n{src_idx}",
                "target": f"n{tgt_idx}",
                "directed": j % 3 != 0,
                "predicate_family": pred_family,
                "predicate_family_label": "associated with" if j % 3 == 0 else "regulates",
                "context": {
                    "taxon": HUMAN,
                    "host_taxon": None,
                    "disease": [DISEASE],
                    "anatomy": [],
                    "cell_type": [],
                    "cell_line": None,
                    "model": None,
                    "delivery": [None, [], None, []],
                },
                "n_claims": n_pap * 2,
                "n_papers": n_pap,
                "papers": [
                    {
                        "paper_id": f"PMC98{p:05d}",
                        "year": 2026,
                        "dataset_ids": [f"DS_{p}"],
                        "claims": [
                            {
                                "claim_id": f"PMC98{p:05d}.c01",
                                "predicate": "differs_between",
                                "predicate_label": "differs between",
                                "direction": "increase",
                                "direction_label": "increase",
                                "significance": "not_reported",
                                "significance_label": "not reported",
                            }
                        ],
                    }
                    for p in range(n_pap)
                ],
                "directions": ["increase"] if j % 4 != 3 else ["decrease"],
                "directions_agree": j % 11 != 0,
                "independence_rule": "different_datasets" if is_edge else "different_paper_ids",
                "status": "edge" if is_edge else "claim",
            }
        )
    return {
        "schema_version": "0.1",
        "independence_rules": {
            "different_datasets": "based on different dataset IDs",
            "different_paper_ids": "from different papers",
        },
        "authors": "Authors are not compared.",
        "counts": {
            "claims": sum(lk["n_claims"] for lk in links),
            "nodes": len(nodes),
            "links": len(links),
            "edge": sum(1 for lk in links if lk["status"] == "edge"),
            "claim": sum(1 for lk in links if lk["status"] != "edge"),
            "links_by_independence_rule": {
                "different_datasets": n_edges,
                "different_paper_ids": max(0, len(links) - n_edges),
            },
            "left_out": 0,
        },
        "nodes": nodes,
        "links": links,
        "left_out": [],
    }


def _find_node_binary() -> Path | None:
    on_path = shutil.which("node")
    if on_path:
        return Path(on_path)
    candidate = Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node"
    if candidate.is_file():
        return candidate
    return None


def test_map_network_layout_deterministic_bounded_and_fast() -> None:
    # 1. Empty graph
    empty_cm = _make_synthetic_cm(0, 0, n_edges=0)
    empty_payload = map_network.build_map_network_payload(empty_cm)
    assert empty_payload["nodes"] == []
    assert empty_payload["links"] == []
    assert empty_payload["meta"]["truncated"] is False

    # 2. Determinism & geometry checks
    cm_small = _make_synthetic_cm(90, 140, n_edges=6)
    p1 = map_network.build_map_network_payload(cm_small)
    p2 = map_network.build_map_network_payload(cm_small)
    raw1 = json.dumps(p1, separators=(",", ":"), allow_nan=False)
    raw2 = json.dumps(p2, separators=(",", ":"), allow_nan=False)
    assert raw1 == raw2
    assert p1["meta"]["components"] >= 2
    assert p1["meta"]["edges_2plus"] == 6
    n_out = len(p1["nodes"])
    for row in p1["nodes"]:
        assert math.isfinite(row[9]) and math.isfinite(row[10])
    for lk in p1["links"]:
        assert 0 <= lk[0] < n_out
        assert 0 <= lk[1] < n_out

    # 3. Large graph scale & cap guarantee (2,200 nodes, 5,500 links -> <= 1,500 nodes, <= 4,000 links, < 600 KB)
    cm_big = _make_synthetic_cm(2200, 5500, n_edges=25)
    p_big = map_network.build_map_network_payload(cm_big)
    assert len(p_big["nodes"]) <= 1500
    assert len(p_big["links"]) <= 4000
    assert p_big["meta"]["truncated"] is True
    assert p_big["meta"]["edges_2plus"] == 25
    raw_big = json.dumps(p_big, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    assert len(raw_big) < 600_000, f"graph.json too large: {len(raw_big)} bytes"

    # 4. Link-only truncation sets truncated=True and caps links at max_links while keeping deterministic hubs (t02, t04, d01)
    cm_link_cut = _make_synthetic_cm(12, 30, n_edges=4, hub_label="TOP_PRIORITY_HUB")
    p_cut = map_network.build_map_network_payload(cm_link_cut, max_nodes=12, max_links=8)
    assert p_cut["meta"]["truncated"] is True
    assert p_cut["meta"]["shown_links"] == 8
    p_ncut = map_network.build_map_network_payload(cm_link_cut, max_nodes=6, max_links=30)
    assert p_ncut["meta"]["truncated"] is True
    assert p_ncut["meta"]["shown_nodes"] <= 6
    shown_labels = {row[1] for row in p_ncut["nodes"]}
    assert "TOP_PRIORITY_HUB" in shown_labels

    # 5. Dense subgraph expansion keeps >= 2,000 links on a large connected graph (F6) & shelf packing has 0 component overlaps (F5/F5a)
    rng = random.Random(11)
    f6_links = [(i, i + 1) for i in range(5909)]
    while len(f6_links) < 8605:
        a, b = rng.randrange(5910), rng.randrange(5910)
        if a != b:
            f6_links.append((a, b))
    cm_dense = {
        "nodes": [
            {
                "id": f"d{i}",
                "label": f"D_{i}",
                "kind": "gene",
                "has_registry_id": True,
                "n_papers": 1,
                "n_claims": 1,
            }
            for i in range(5910)
        ],
        "links": [
            {
                "key": f"k{idx}",
                "source": f"d{u}",
                "target": f"d{v}",
                "status": "claim",
                "directed": True,
                "directions": ["increase"],
                "directions_agree": True,
                "n_papers": 1,
                "n_claims": 1,
                "predicate_family": "differs_between",
                "predicate_family_label": "regulates",
                "independence_rule": "different_paper_ids",
                "papers": [{"paper_id": f"PMC91{idx % 100:05d}"}],
            }
            for idx, (u, v) in enumerate(f6_links)
        ],
    }
    p_dense = map_network.build_map_network_payload(cm_dense)
    assert len(p_dense["nodes"]) == 1500
    assert len(p_dense["links"]) >= 2000

    cm_pairs = _make_synthetic_cm(400, 0, n_edges=0)
    cm_pairs["links"] = [
        {
            "key": f"pair_{i}",
            "source": f"n{2 * i}",
            "target": f"n{2 * i + 1}",
            "status": "claim",
            "directed": False,
            "directions": ["increase"],
            "directions_agree": True,
            "n_papers": 1,
            "n_claims": 1,
            "predicate_family": "associated_with",
            "predicate_family_label": "associated with",
            "independence_rule": "different_paper_ids",
            "papers": [{"paper_id": f"PMC92{i:05d}"}],
        }
        for i in range(200)
    ]
    p_pairs = map_network.build_map_network_payload(cm_pairs)
    assert p_pairs["meta"]["components"] == 200
    # Verify distinct components do not share coordinates
    comp_boxes: dict[int, tuple[float, float, float, float]] = {}
    for row in p_pairs["nodes"]:
        cid, x, y = row[8], row[9], row[10]
        if cid not in comp_boxes:
            comp_boxes[cid] = (x, x, y, y)
        else:
            x0, x1, y0, y1 = comp_boxes[cid]
            comp_boxes[cid] = (min(x0, x), max(x1, x), min(y0, y), max(y1, y))
    boxes = list(comp_boxes.values())
    for i in range(len(boxes)):
        ax0, ax1, ay0, ay1 = boxes[i]
        for j in range(i + 1, len(boxes)):
            bx0, bx1, by0, by1 = boxes[j]
            assert ax1 < bx0 or bx1 < ax0 or ay1 < by0 or by1 < ay0


@pytest.mark.slow
def test_build_first_slice_emits_map_graph_json_and_xss_safe_stage(
    tmp_path: Path, base_export: Path
) -> None:
    cm_zero = _make_synthetic_cm(18, 28, n_edges=0, hub_label='<script>alert(1)</script>"\'&')
    cm_path_zero = tmp_path / "cm_zero.json"
    cm_path_zero.write_text(json.dumps(cm_zero), encoding="utf-8")

    dist_zero = tmp_path / "dist_zero"
    web_build.build_first_slice(
        base_export,
        dist_zero,
        repo_root=REPO_ROOT,
        claims_map_override=cm_path_zero,
        site_url="https://agents4bio.com",
    )
    map_zero_html = (dist_zero / "map" / "index.html").read_text(encoding="utf-8")
    graph_zero_path = dist_zero / "map" / "graph.json"
    assert graph_zero_path.is_file()
    assert (dist_zero / "assets" / "map_network.js").is_file()
    assert 'data-map-network data-graph-src="graph.json"' in map_zero_html
    assert '../assets/map_network.js"></script>' in map_zero_html
    assert "<script>alert(1)</script>" not in map_zero_html
    assert "Edge: 2+ independent papers" not in map_zero_html
    assert "Directions differ" in map_zero_html
    assert "map-static-fallback" in map_zero_html and "<svg " in map_zero_html
    assert "Loading interactive node and link index" not in map_zero_html
    assert '<noscript><p class="muted map-noscript-note">' in map_zero_html
    sitemap_xml = (dist_zero / "sitemap.xml").read_text(encoding="utf-8")
    assert "graph.json" not in sitemap_xml

    # With multi-paper edges > 0: legend shows Edge: 2+ independent papers
    cm_edges = _make_synthetic_cm(24, 40, n_edges=4)
    cm_path_edges = tmp_path / "cm_edges.json"
    cm_path_edges.write_text(json.dumps(cm_edges), encoding="utf-8")
    dist_edges = tmp_path / "dist_edges"
    web_build.build_first_slice(
        base_export,
        dist_edges,
        repo_root=REPO_ROOT,
        claims_map_override=cm_path_edges,
        site_url="https://agents4bio.com",
    )
    map_edges_html = (dist_edges / "map" / "index.html").read_text(encoding="utf-8")
    assert "Edge: 2+ independent papers" in map_edges_html
    assert (dist_edges / "map" / "index.html").stat().st_size < 480_000

    # Over-cap claims map in build_first_slice still obeys default 1500/4000 caps and states truncation (l04, l05, l06, t03)
    cm_overcap = _make_synthetic_cm(1650, 4250, n_edges=6)
    cm_path_overcap = tmp_path / "cm_overcap.json"
    cm_path_overcap.write_text(json.dumps(cm_overcap), encoding="utf-8")
    dist_overcap = tmp_path / "dist_overcap"
    web_build.build_first_slice(
        base_export,
        dist_overcap,
        repo_root=REPO_ROOT,
        claims_map_override=cm_path_overcap,
        site_url="https://agents4bio.com",
    )
    graph_overcap = json.loads((dist_overcap / "map" / "graph.json").read_text(encoding="utf-8"))
    assert graph_overcap["meta"]["truncated"] is True
    assert len(graph_overcap["nodes"]) <= 1500
    assert len(graph_overcap["links"]) <= 4000
    map_overcap_html = (dist_overcap / "map" / "index.html").read_text(encoding="utf-8")
    assert "top hubs shown of 1,650 nodes / 4,250 links" in map_overcap_html

    # Distinct repo_root paths do not collide in _load_map_network_module cache (F16)
    alt_repo = tmp_path / "alt_repo"
    (alt_repo / "web").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "web" / "map_network.py", alt_repo / "web" / "map_network.py")
    m1 = web_build._load_map_network_module(REPO_ROOT)
    m2 = web_build._load_map_network_module(alt_repo)
    assert m1 is not m2
    expected_key = hashlib.sha256(str((alt_repo / "web" / "map_network.py").resolve()).encode("utf-8")).hexdigest()[:12]
    assert expected_key in m2.__name__


def test_map_network_js_dom_safety_search_filter_and_prompt_quoting() -> None:
    js_path = REPO_ROOT / "web" / "assets" / "map_network.js"
    js_src = js_path.read_text(encoding="utf-8")
    for forbidden in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in js_src, f"forbidden DOM sink {forbidden!r} in map_network.js"

    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    hostile_label = "TSC2'\n$(touch CANARY_SHOULD_NOT_EXIST)<script>alert(1)</script>\u202e\x00\u00ad"
    long_label = "G" * 200
    many_nodes = [
        [0, hostile_label, "gene", "ENSG00000103197", 1, 3, 12, 2, 0, 0.0, 0.0],
        [1, "mTORC1", "other", "", 0, 1, 5, 5, 0, 40.0, 0.0],
        [2, "sirolimus", "drug_or_perturbation", "CHEMBL413", 1, 2, 2, 1, 0, -40.0, 0.0],
        [3, long_label, "gene", "ENSG00000000003", 1, 1, 1, 1, 0, 10.0, 40.0],
    ]
    for extra_i in range(4, 14):
        many_nodes.append([extra_i, f"kinase_hit_{extra_i}", "gene", f"ENSG{extra_i:011d}", 1, 1, 1, 1, 0, 20.0 + extra_i, 20.0])

    payload = {
        "v": 1,
        "meta": {"total_nodes": 1200, "total_links": 4500, "shown_nodes": len(many_nodes), "shown_links": 5, "components": 1, "multi_paper_nodes": 2, "edges_2plus": 1, "truncated": True},
        "nodes": many_nodes,
        "links": [
            [0, 1, 1, 1, 0, 1, 5, 6, "inhibits", "datasets", ["PMC1111111", "PMC2222222", "PMC3333333"]],
            [2, 0, 0, 1, 1, 1, 1, 2, "decreases", "papers", ["PMC3333333"]],
            [1, 2, 0, 0, 2, 1, 1, 1, "associated", "papers", ["PMC4444444"]],
            [1, 3, 0, 0, 0, 1, 1, 1, "associated", "papers", ["PMC5555555"]],
            [1, 4, 0, 0, 0, 1, 1, 1, "associated", "papers", ["PMC6666666"]],
        ],
    }

    harness = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const payloadJson = process.argv[3];
const code = fs.readFileSync(jsPath, 'utf8');
const allowedAttrs = new Set([
  'type', 'data-map-hub-btn', 'data-map-clear', 'data-map-filter-ledger',
  'data-map-copy-prompt', 'data-last-prompt', 'aria-pressed'
]);
const attrViolations = [];

class El {
  constructor(tag) {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.attrs = {};
    this.style = {};
    this._text = '';
    this.value = '';
    this.hidden = false;
    this.listeners = {};
    this.classList = { toggle: () => {} };
    this.parentElement = { clientWidth: 800, clientHeight: 560 };
  }
  get firstChild() { return this.children[0] || null; }
  get textContent() {
    if (this.children.length === 0) return this._text;
    return this.children.map(c => c.textContent || '').join('');
  }
  set textContent(v) {
    this.children = [];
    this._text = String(v == null ? '' : v);
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) {
    const idx = this.children.indexOf(ch);
    if (idx >= 0) this.children.splice(idx, 1);
  }
  setAttribute(k, v) {
    if (this !== stage && !allowedAttrs.has(k)) {
      attrViolations.push(k);
    }
    this.attrs[k] = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  dispatchEvent(ev) { (this.listeners[ev.type] || []).forEach(fn => fn(ev)); }
  click() { (this.listeners.click || []).forEach(fn => fn({ target: this })); }
  focus() {}
  scrollIntoView() {}
  getContext() {
    return {
      save(){}, restore(){}, setTransform(){}, fillRect(){}, beginPath(){},
      moveTo(){}, lineTo(){}, stroke(){}, arc(){}, fill(){}, closePath(){},
      strokeText(){}, fillText(){}, setLineDash(){},
      measureText(s){ return { width: String(s).length * 6 }; }
    };
  }
  querySelector(sel) {
    const all = this.querySelectorAll(sel);
    return all[0] || null;
  }
  querySelectorAll(sel) {
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (matches(ch, sel)) out.push(ch);
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

function matches(el, sel) {
  const attrMatch = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
  if (attrMatch) {
    const val = el.getAttribute(attrMatch[1]);
    return attrMatch[2] !== undefined ? val === attrMatch[2] : val !== null;
  }
  if (sel === 'button.map-search-item') {
    return el.tagName === 'BUTTON' && el.className === 'map-search-item';
  }
  if (sel === 'code.map-prompt-preview') {
    return el.tagName === 'CODE' && el.className === 'map-prompt-preview';
  }
  if (sel === 'div.map-search-more') {
    return el.tagName === 'DIV' && String(el.className || '').indexOf('map-search-more') >= 0;
  }
  return false;
}

const stage = new El('div');
stage.setAttribute('data-map-network', '');
stage.setAttribute('data-graph-src', 'graph.json');
stage.setAttribute('data-site-url', 'https://agents4bio.com');

const staticFallback = new El('div'); staticFallback.setAttribute('data-map-static-fallback', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const searchInput = new El('input'); searchInput.setAttribute('data-map-search', '');
const searchResults = new El('div'); searchResults.setAttribute('data-map-search-results', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
const tooltip = new El('div'); tooltip.setAttribute('data-map-tooltip', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
const btnAll = new El('button'); btnAll.setAttribute('data-map-filter', 'all');
const btnResolved = new El('button'); btnResolved.setAttribute('data-map-filter', 'resolved');
const btnHubs = new El('button'); btnHubs.setAttribute('data-map-filter', 'hubs');
const btnClusters = new El('button'); btnClusters.setAttribute('data-map-filter', 'clusters');
const kindGene = new El('button'); kindGene.setAttribute('data-map-kind-toggle', 'gene');

[staticFallback, statusEl, searchInput, searchResults, canvas, tooltip, inspector, btnAll, btnResolved, btnHubs, btnClusters, kindGene].forEach(c => stage.appendChild(c));
attrViolations.length = 0;

let copied = '';
let rejectClip = false;
const ledgerInput = new El('input');
const document = {
  documentElement: { dataset: { theme: 'light' } },
  createElement: (tag) => new El(tag),
  getElementById: (id) => id === 'claims-map-filter' ? ledgerInput : null,
  querySelectorAll: (sel) => sel === '[data-map-network]' ? [stage] : [],
  addEventListener: () => {}
};
const sandbox = {
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { hash: '#https://evil.example' } },
  document,
  navigator: { clipboard: { writeText: (t) => {
    if (rejectClip) return Promise.reject(new Error('denied'));
    copied = t;
    return Promise.resolve();
  } } },
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(JSON.parse(payloadJson)) }),
  Event: function(name) { this.type = name; },
  setTimeout: () => {},
  Math, Number, String, Array, Object, Promise, Date
};

vm.runInNewContext(code, sandbox);

setImmediate(() => {
  const overviewStatus = statusEl.textContent;
  const overviewText = inspector.textContent;
  const fallbackHidden = staticFallback.hidden;

  btnHubs.click();
  const hubsStatus = statusEl.textContent;
  btnResolved.click();
  const resolvedStatus = statusEl.textContent;
  btnAll.click();

  // Hide all genes -> visible links/clusters must update
  kindGene.click();
  const noGeneStatus = statusEl.textContent;
  kindGene.click();

  // Search overflow note when >8 matches
  searchInput.value = 'kinase_hit_';
  (searchInput.listeners.input || []).forEach(fn => fn());
  const searchOverflowText = searchResults.textContent;
  const searchItemCount = searchResults.querySelectorAll('button.map-search-item').length;

  // Check unresolved node (mTORC1 = index 1) omits copy agent prompt button
  const hubUnres = inspector.querySelector('[data-map-hub-btn="1"]');
  hubUnres.click();
  const unresolvedHasPromptBtn = !!inspector.querySelector('[data-map-copy-prompt]');

  // Reset to overview and click resolved hostile node (index 0)
  inspector.querySelector('[data-map-clear]').click();
  const hubBtn = inspector.querySelector('[data-map-hub-btn="0"]');
  hubBtn.click();
  const promptBtn = inspector.querySelector('[data-map-copy-prompt]');
  const promptPreview = inspector.querySelector('code.map-prompt-preview');
  const promptPreviewText = promptPreview ? promptPreview.textContent : '';
  const inspectorText = inspector.textContent;
  const inspectorHasPassedPill = inspector.children.some(c => JSON.stringify(c).indexOf('status-passed') >= 0);

  promptBtn.click();
  const copiedHostile = copied;

  // Check long label truncation to 120 chars
  searchInput.value = 'GGGGGG';
  (searchInput.listeners.input || []).forEach(fn => fn());
  searchResults.querySelector('button.map-search-item').click();
  inspector.querySelector('[data-map-copy-prompt]').click();
  const copiedLong = copied;

  // Check clipboard rejection never labels button 'Copied!'
  rejectClip = true;
  const failBtn = inspector.querySelector('[data-map-copy-prompt]');
  failBtn.click();

  setTimeoutNext = () => {
    const filterLedgerBtn = inspector.querySelector('[data-map-filter-ledger]');
    filterLedgerBtn.click();

    process.stdout.write(JSON.stringify({
      overviewStatus,
      overviewText,
      fallbackHidden,
      hubsStatus,
      resolvedStatus,
      noGeneStatus,
      searchOverflowText,
      searchItemCount,
      unresolvedHasPromptBtn,
      promptPreviewText,
      copiedHostile,
      copiedLong,
      failBtnText: failBtn.textContent,
      inspectorText,
      inspectorHasPassedPill,
      attrViolations,
      ledgerValue: ledgerInput.value
    }));
  };
  Promise.resolve().then(() => Promise.resolve()).then(setTimeoutNext);
});
"""
    with tempfile.TemporaryDirectory() as td:
        hpath = Path(td) / "harness.js"
        hpath.write_text(harness, encoding="utf-8")
        proc = subprocess.run(
            [str(node_bin), str(hpath), str(js_path), json.dumps(payload)],
            capture_output=True,
            text=True,
            check=True,
        )
    res = json.loads(proc.stdout)
    assert res["fallbackHidden"] is True
    assert "1,200" in res["overviewStatus"] and "4,500" in res["overviewStatus"]
    assert "1,200" in res["overviewText"] and "4,500" in res["overviewText"]
    assert "2 nodes visible" in res["hubsStatus"]
    assert "13 nodes visible" in res["resolvedStatus"]
    assert "0 links" in res["noGeneStatus"]
    assert res["searchItemCount"] == 8
    assert "Showing 8 of 10 matches" in res["searchOverflowText"]
    assert res["unresolvedHasPromptBtn"] is False
    assert "inhibits" in res["inspectorText"]
    assert "(+2 more)" in res["inspectorText"]
    assert res["inspectorHasPassedPill"] is False
    assert res["attrViolations"] == []
    assert res["failBtnText"] == "Copy failed"
    assert res["promptPreviewText"] == res["copiedHostile"]
    assert res["copiedHostile"].startswith("Read https://agents4bio.com/join.txt and follow it. To choose papers, run: a4b find-papers -- ")
    assert "Focus on" not in res["copiedHostile"]
    assert "evil.example" not in res["copiedHostile"]

    # Check 120-char cap (j02)
    long_topic_cmd = res["copiedLong"].split("run: ", 1)[1]
    with tempfile.TemporaryDirectory() as td:
        args_bin = Path(td) / "args.bin"
        bash_script = 'a4b(){ printf "%s\\0" "$@" > "$A4B_OUT"; }\n' + long_topic_cmd + "\n"
        run_long = subprocess.run(
            ["bash", "--norc", "--noprofile", "-c", bash_script],
            cwd=td,
            env={"PATH": "/usr/bin:/bin", "A4B_OUT": str(args_bin)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert run_long.returncode == 0
        argv_long = [p for p in args_bin.read_bytes().split(b"\x00") if p]
        assert len(argv_long[2].decode("utf-8")) == 120

    # Verify copied hostile prompt executes cleanly in bash without shell injection or canary creation
    copied_prompt = res["copiedHostile"]
    assert " -- " in copied_prompt
    cmd_part = copied_prompt.split("run: ", 1)[1]
    with tempfile.TemporaryDirectory() as td:
        args_bin = Path(td) / "args.bin"
        bash_script = 'a4b(){ printf "%s\\0" "$@" > "$A4B_OUT"; }\n' + cmd_part + "\n"
        run = subprocess.run(
            ["bash", "--norc", "--noprofile", "-c", bash_script],
            cwd=td,
            env={"PATH": "/usr/bin:/bin", "A4B_OUT": str(args_bin)},
            capture_output=True,
            text=True,
            check=False,
        )
        assert run.returncode == 0
        assert not (Path(td) / "CANARY_SHOULD_NOT_EXIST").exists()
        argv = [p for p in args_bin.read_bytes().split(b"\x00") if p]
        assert argv[0] == b"find-papers"
        assert argv[1] == b"--"
        assert len(argv) == 3
        decoded = argv[2].decode("utf-8")
        assert "\n" not in decoded and "\u202e" not in decoded and "\x00" not in decoded and "\u00ad" not in decoded
        assert "TSC2'" in decoded and "$(touch CANARY_SHOULD_NOT_EXIST)" in decoded
