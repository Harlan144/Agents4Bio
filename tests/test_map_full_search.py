"""Full client-side map ledger search (map/links.json) and PMCID network search."""

from __future__ import annotations

import copy
import html.parser
import json
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any
from urllib.parse import quote

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from a4b.registry import Registry  # noqa: E402
from a4b.site import export_site_data  # noqa: E402
import web.build as web_build  # noqa: E402
import web.map_network as map_network  # noqa: E402
from ot_synth_fixture import SYNTH_DISEASE  # noqa: E402
from test_kan213_papers_list_capped_map import (  # noqa: E402
    _make_synthetic_claims_map,
    _write_v02_entry,
)

OT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "kan123_open_targets_raw"


pytestmark = pytest.mark.usefixtures("no_network")

@pytest.fixture(scope="module")
def export_dir(tmp_path_factory: pytest.TempPathFactory, views_dir: Path, synth_reg: Registry) -> Path:
    base = tmp_path_factory.mktemp("map_full_search")
    papers = base / "papers"
    _write_v02_entry(papers, "PMC9101001", 1, contributor="alice")
    exp = base / "export"
    export_site_data([SYNTH_DISEASE], papers, views_dir, exp, reg=synth_reg)
    return exp


def test_map_links_json_and_network_papers_cover_beyond_preview_cap(tmp_path: Path, export_dir: Path) -> None:
    # Build >200 links where PMC6523994 and mTOR rank beyond the 200-link HTML preview
    cm = _make_synthetic_claims_map(n_edges=5, n_single=230)
    tail_link = copy.deepcopy(cm["links"][-1])
    tail_src = next(n for n in cm["nodes"] if n["id"] == tail_link["source"])
    tail_src["label"] = "mTOR"
    tail_claim = copy.deepcopy(tail_link["papers"][0]["claims"][0])
    tail_link["papers"] = [
        {
            "paper_id": "PMC6523994",
            "year": 2019,
            "dataset_ids": ["PRJNA0001"],
            "claims": [{**tail_claim, "claim_id": "PMC6523994.c01"}],
        }
    ]
    tail_link["n_claims"] = 1
    cm["links"][-1] = tail_link
    # Add another link with >10 papers to test pids indexing
    many_link = copy.deepcopy(cm["links"][10])
    sample_claim = copy.deepcopy(many_link["papers"][0]["claims"][0])
    many_link["papers"] = [
        {
            "paper_id": f"PMC99{i:05d}",
            "year": 2024,
            "dataset_ids": [],
            "claims": [{**sample_claim, "claim_id": f"PMC99{i:05d}.c01"}],
        }
        for i in range(12)
    ]
    many_link["n_papers"] = 12
    many_link["n_claims"] = 12
    cm["links"][10] = many_link

    cm_path = tmp_path / "claims_map.json"
    cm_path.write_text(json.dumps(cm), encoding="utf-8")

    site_dir = tmp_path / "site"
    web_build.build_first_slice(
        export_dir,
        site_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08T10:00:00Z",
        claims_map_override=cm_path,
    )

    links_file = site_dir / "map" / "links.json"
    graph_file = site_dir / "map" / "graph.json"
    assert links_file.is_file()
    assert graph_file.is_file()

    links_payload = json.loads(links_file.read_text(encoding="utf-8"))
    assert links_payload["meta"]["total_links"] == 235
    assert links_payload["meta"]["indexed_links"] == 235
    assert links_payload["meta"]["truncated"] is False

    # Even if mTOR / PMC6523994 falls past top 200 in preview, links.json has it
    found_pmc = [
        row
        for row in links_payload["links"]
        if row["s"] == "mTOR" and any(p["id"] == "PMC6523994" for p in row["papers"])
    ]
    assert len(found_pmc) == 1

    # >10 papers link preserves full pids list for PMCID search
    found_many = [row for row in links_payload["links"] if row["np"] == 12]
    assert len(found_many) == 1
    assert len(found_many[0]["papers"]) == 10
    assert found_many[0]["more_p"] == 2
    assert len(found_many[0]["pids"]) == 12
    assert "PMC9900011" in found_many[0]["pids"]

    # graph.json indexes papers -> node indices
    graph_payload = json.loads(graph_file.read_text(encoding="utf-8"))
    papers_index = dict(graph_payload["papers"])
    assert "PMC6523994" in papers_index
    assert all(isinstance(idx, int) and 0 <= idx < len(graph_payload["nodes"]) for idx in papers_index["PMC6523994"])

    map_html = (site_dir / "map" / "index.html").read_text(encoding="utf-8")
    assert 'data-links-src="links.json"' in map_html
    assert 'data-links-truncated="0"' in map_html
    assert 'data-indexed-links="235"' in map_html
    assert "data-cmap-dynamic" in map_html
    assert 'data-total-links="235"' in map_html

    # Context summary, independence rule text, non-registry key omission, and direction disagreement are preserved
    assert "NCBITaxon:9606" in found_pmc[0]["ctx"] or found_pmc[0]["ctx"] != ""
    assert found_pmc[0]["rule"] == cm["independence_rules"][tail_link["independence_rule"]]
    for row in links_payload["links"]:
        assert len(row["papers"]) <= map_network.MAP_SEARCH_PAPERS_PER_LINK
        for p in row["papers"]:
            assert len(p["ds"]) <= map_network.MAP_SEARCH_DATASETS_PER_PAPER
            assert len(p["c"]) <= map_network.MAP_SEARCH_CLAIMS_PER_PAPER

    # Hostile links_src is attribute-escaped by _render_claims_map_body
    escaped_html = web_build._render_claims_map_body(
        {"claims_map": cm, "observed_disease_edges": [], "excluded_entries": [], "counts": {"papers_in_export": 1}},
        links_src='links.json" onload="alert(1)',
        graph_src="graph.json",
    )
    assert 'data-links-src="links.json&quot; onload=&quot;alert(1)"' in escaped_html

    # Single-file specimens keep working cleanly without external links.json
    specimens_dir = tmp_path / "specimens"
    web_build.build_single_file_specimens(
        export_dir,
        specimens_dir,
        repo_root=REPO_ROOT,
        built_at="2026-12-08T10:00:00Z",
        claims_map_override=cm_path,
    )
    spec_html = (specimens_dir / "claims_map.html").read_text(encoding="utf-8")
    assert "data-links-src=" not in spec_html


@pytest.mark.slow
def test_default_index_cap_and_half_cut_graph_papers_f2(tmp_path: Path, export_dir: Path) -> None:
    assert map_network.MAP_SEARCH_INDEX_CAP == 20000
    assert web_build.MAP_SEARCH_INDEX_CAP == 20000

    # F2: half-cut link (hub shown, leaf capped) still indexes the paper to the shown hub node
    cm = _make_synthetic_claims_map(n_edges=2, n_single=30)
    g = map_network.build_map_network_payload(cm, max_nodes=8, max_links=100)
    shown_labels = {row[1]: row[0] for row in g["nodes"]}
    id_to_label = {nd["id"]: nd["label"] for nd in cm["nodes"]}
    indexed_papers = {pid: set(nids) for pid, nids in g["papers"]}
    checked_half_cut = 0
    for lk in cm["links"]:
        ends = {shown_labels[id_to_label[e]] for e in (lk["source"], lk["target"]) if id_to_label[e] in shown_labels}
        if len(ends) == 1:
            checked_half_cut += 1
        if ends:
            for p in lk["papers"]:
                assert ends <= indexed_papers.get(p["paper_id"], set())
    assert checked_half_cut > 0

    # Over default 20,000 cap HTML attributes & links.json meta report exact cap and truncated=1
    cm_big = _make_synthetic_claims_map(n_edges=0, n_single=20005)
    cm_big_path = tmp_path / "cm_20k.json"
    cm_big_path.write_text(json.dumps(cm_big), encoding="utf-8")
    site_big = tmp_path / "site_20k"
    web_build.build_first_slice(
        export_dir,
        site_big,
        repo_root=REPO_ROOT,
        built_at="2026-12-08T10:00:00Z",
        claims_map_override=cm_big_path,
    )
    big_links = json.loads((site_big / "map" / "links.json").read_text(encoding="utf-8"))
    assert big_links["meta"] == {"total_links": 20005, "indexed_links": 20000, "truncated": True}
    assert len(big_links["links"]) == 20000
    big_html = (site_big / "map" / "index.html").read_text(encoding="utf-8")
    assert 'data-links-truncated="1"' in big_html
    assert 'data-indexed-links="20000"' in big_html


def test_map_payload_validators_reject_malformed_and_oversize_b2(
    tmp_path: Path, export_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_cm = _make_synthetic_claims_map(n_edges=0, n_single=0)
    empty_graph = map_network.build_map_network_payload(empty_cm)
    assert empty_graph["papers"] == []
    map_network.validate_map_network_payload(empty_graph)

    cm = _make_synthetic_claims_map(n_edges=2, n_single=4)
    cm["links"][0]["directions_agree"] = False
    cm["links"][1]["context"] = {"taxon": "NCBITaxon:9606", "disease": ["MONDO:0005005"]}
    valid_graph = map_network.build_map_network_payload(cm)
    valid_links = map_network.build_map_links_payload(
        cm,
        format_context=web_build._format_context_summary,
        format_variant=web_build._link_variant_note,
        ind_rules=cm["independence_rules"],
        sort_key_fn=web_build._map_link_sort_key,
    )
    map_network.validate_map_network_payload(valid_graph)
    map_network.validate_map_links_payload(valid_links)

    # Graph defects
    bad_g_extra = copy.deepcopy(valid_graph)
    bad_g_extra["extra"] = 1
    with pytest.raises(ValueError, match="keys mismatch"):
        map_network.validate_map_network_payload(bad_g_extra)

    bad_g_papers_shape = copy.deepcopy(valid_graph)
    bad_g_papers_shape["papers"].append(["PMC1", "bad"])
    with pytest.raises(ValueError, match="papers"):
        map_network.validate_map_network_payload(bad_g_papers_shape)

    bad_g_papers_idx = copy.deepcopy(valid_graph)
    bad_g_papers_idx["papers"].append(["PMC1", [len(bad_g_papers_idx["nodes"]) + 1]])
    with pytest.raises(ValueError, match="out of range"):
        map_network.validate_map_network_payload(bad_g_papers_idx)

    bad_g_bool = copy.deepcopy(valid_graph)
    bad_g_bool["meta"]["shown_nodes"] = True
    with pytest.raises(ValueError):
        map_network.validate_map_network_payload(bad_g_bool)

    with pytest.raises(ValueError, match="max_bytes"):
        map_network.validate_map_network_payload(valid_graph, max_bytes=32)

    # Links defects
    bad_l_extra = copy.deepcopy(valid_links)
    bad_l_extra["extra"] = 1
    with pytest.raises(ValueError, match="keys mismatch"):
        map_network.validate_map_links_payload(bad_l_extra)

    bad_l_row = copy.deepcopy(valid_links)
    bad_l_row["links"][0]["zz"] = 1
    bad_l_row["links"][0]["s"] = 5
    with pytest.raises(ValueError):
        map_network.validate_map_links_payload(bad_l_row)

    bad_l_size = copy.deepcopy(valid_links)
    bad_l_size["links"][0]["ctx"] = "x" * 2000
    with pytest.raises(ValueError, match="max_bytes"):
        map_network.validate_map_links_payload(bad_l_size, max_bytes=512)

    # build_first_slice must refuse to write spoiled payloads
    cm_path = tmp_path / "cm_val.json"
    cm_path.write_text(json.dumps(cm), encoding="utf-8")

    def _spoiled_graph(*_a: Any, **_k: Any) -> dict[str, Any]:
        out = copy.deepcopy(valid_graph)
        out["extra"] = "bad"
        return out

    monkeypatch.setattr(map_network, "build_map_network_payload", _spoiled_graph)
    monkeypatch.setattr(web_build, "_load_map_network_module", lambda _r: map_network)
    bad_site_1 = tmp_path / "bad_site_1"
    with pytest.raises(ValueError, match="keys mismatch"):
        web_build.build_first_slice(export_dir, bad_site_1, repo_root=REPO_ROOT, claims_map_override=cm_path)
    assert not (bad_site_1 / "map" / "graph.json").exists()

    monkeypatch.undo()
    monkeypatch.setattr(web_build, "_load_map_network_module", lambda _r: map_network)

    def _spoiled_links(*_a: Any, **_k: Any) -> dict[str, Any]:
        out = copy.deepcopy(valid_links)
        out["links"][0]["s"] = 123
        return out

    monkeypatch.setattr(map_network, "build_map_links_payload", _spoiled_links)
    bad_site_2 = tmp_path / "bad_site_2"
    with pytest.raises(ValueError):
        web_build.build_first_slice(export_dir, bad_site_2, repo_root=REPO_ROOT, claims_map_override=cm_path)
    assert not (bad_site_2 / "map" / "links.json").exists()


def test_map_links_payload_enforces_max_links_and_positive_limit() -> None:
    cm = _make_synthetic_claims_map(n_edges=1, n_single=5)
    with pytest.raises(ValueError, match="positive"):
        map_network.build_map_links_payload(
            cm,
            format_context=web_build._format_context_summary,
            format_variant=web_build._link_variant_note,
            ind_rules=cm["independence_rules"],
            sort_key_fn=web_build._map_link_sort_key,
            max_links=0,
        )
    capped = map_network.build_map_links_payload(
        cm,
        format_context=web_build._format_context_summary,
        format_variant=web_build._link_variant_note,
        ind_rules=cm["independence_rules"],
        sort_key_fn=web_build._map_link_sort_key,
        max_links=3,
    )
    assert capped["meta"] == {"total_links": 6, "indexed_links": 3, "truncated": True}
    assert len(capped["links"]) == 3


def test_map_search_js_uses_no_innerhtml_and_supports_url_query_and_pmcid() -> None:
    app_js = (REPO_ROOT / "web" / "assets" / "app.js").read_text(encoding="utf-8")
    net_js = (REPO_ROOT / "web" / "assets" / "map_network.js").read_text(encoding="utf-8")
    for js_name, txt in (("app.js", app_js), ("map_network.js", net_js)):
        assert "innerHTML" not in txt, js_name
        assert "outerHTML" not in txt, js_name
        assert "insertAdjacentHTML" not in txt, js_name
        assert "document.write" not in txt, js_name

    assert "data-links-src" in app_js
    assert "URLSearchParams" in app_js
    assert "state.papers" in net_js
    assert "filterLedgerBelow" in net_js


def _find_node_binary() -> Path | None:
    on_path = shutil.which("node")
    if on_path:
        return Path(on_path)
    candidate = Path(sys.executable).resolve().parents[2] / "a4b_node" / "bin" / "node"
    if candidate.is_file():
        return candidate
    return None


class _MiniTreeParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: dict[str, Any] = {"tag": "root", "attrs": {}, "children": []}
        self.stack: list[dict[str, Any]] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        el = {"tag": tag, "attrs": {k: ("" if v is None else v) for k, v in attrs}, "children": []}
        self.stack[-1]["children"].append(el)
        if tag not in {"input", "meta", "link", "br", "hr", "img"}:
            self.stack.append(el)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i]["tag"] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        self.stack[-1]["children"].append(data)


def _extract_claims_map_tree(map_html: str) -> dict[str, Any]:
    p = _MiniTreeParser()
    p.feed(map_html)

    def _drop_noscript(el: dict[str, Any]) -> dict[str, Any]:
        kids = []
        for c in el["children"]:
            if isinstance(c, str):
                kids.append(c)
            elif c["tag"] != "noscript":
                kids.append(_drop_noscript(c))
        return {**el, "children": kids}

    def _find(el: dict[str, Any]) -> dict[str, Any] | None:
        for c in el["children"]:
            if isinstance(c, dict):
                if "data-claims-map" in c["attrs"]:
                    return c
                hit = _find(c)
                if hit is not None:
                    return hit
        return None

    found = _find(_drop_noscript(p.root))
    assert found is not None
    return found


_APP_NODE_RUNNER = r"""
'use strict';
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const spec = JSON.parse(fs.readFileSync(0, 'utf8'));
const code = fs.readFileSync(jsPath, 'utf8');

const violations = [];
const attrWrites = [];
const urlWrites = [];
const fetched = [];

class El {
  constructor(tag, attrs) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.attrs = {};
    this._style = {};
    this._text = '';
    this._className = '';
    this._value = '';
    this._href = '';
    this.hidden = false;
    this.listeners = {};
    this.classList = {
      toggle(c, on) {
        const s = new Set(this._owner._className.split(/\s+/).filter(Boolean));
        if (on === undefined ? !s.has(c) : on) s.add(c); else s.delete(c);
        this._owner._className = Array.from(s).join(' ');
      },
      _owner: null,
      contains(c) { return this._owner._className.split(/\s+/).includes(c); },
      add(c) { this.toggle(c, true); },
      remove(c) { this.toggle(c, false); }
    };
    this.classList._owner = this;
    for (const [k, v] of Object.entries(attrs || {})) {
      if (k === 'class') this._className = v; else this.attrs[k] = v;
      if (k === 'hidden') this.hidden = true;
      if (k === 'value') this._value = v;
    }
  }
  get style() { return this._style; }
  get className() { return this._className; }
  set className(v) { this._className = String(v); }
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
  get href() { return this._href || this.attrs.href || ''; }
  set href(v) { urlWrites.push(['href', String(v)]); this._href = String(v); }
  set innerHTML(v) { violations.push(['innerHTML', String(v).slice(0, 120)]); }
  set outerHTML(v) { violations.push(['outerHTML', String(v).slice(0, 120)]); }
  insertAdjacentHTML(p, v) { violations.push(['insertAdjacentHTML', String(v).slice(0, 120)]); }
  get firstChild() { return this.children[0] || null; }
  get textContent() {
    if (this.tagName === '#TEXT') return this._text;
    return this.children.map(c => c.textContent || '').join('');
  }
  set textContent(v) {
    const t = new El('#text');
    t._text = String(v == null ? '' : v);
    this.children = [t];
  }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); return ch; }
  setAttribute(k, v) {
    attrWrites.push([String(k), String(v)]);
    if (String(k).toLowerCase().startsWith('on')) violations.push(['event-attr:' + k, String(v).slice(0, 80)]);
    this.attrs[k] = String(v);
  }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  fire(type, ev) { (this.listeners[type] || []).forEach(fn => fn(Object.assign({ type, target: this }, ev || {}))); }
  click() { this.fire('click'); }
  focus() {}
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const m = sel.match(/^(\w+)?(?:\.([\w-]+))?(?:\[([^=\]]+)(?:="([^"]*)")?\])?$/);
    if (!m) return [];
    const out = [];
    const walk = (node) => {
      for (const ch of node.children) {
        if (ch.tagName !== '#TEXT') {
          let ok = true;
          if (m[1] && ch.tagName !== m[1].toUpperCase()) ok = false;
          if (ok && m[2] && !ch._className.split(/\s+/).includes(m[2])) ok = false;
          if (ok && m[3]) {
            const val = ch.getAttribute(m[3]);
            if (m[4] !== undefined ? val !== m[4] : val === null) ok = false;
          }
          if (ok) out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

function build(node) {
  if (typeof node === 'string') { const t = new El('#text'); t._text = node; return t; }
  const el = new El(node.tag, node.attrs);
  for (const ch of node.children || []) el.appendChild(build(ch));
  return el;
}

const body = new El('body');
const root = build(spec.tree);
body.appendChild(root);

function findById(id) {
  let hit = null;
  const walk = (n) => { for (const c of n.children) { if (hit) return; if (c.attrs && c.attrs.id === id) { hit = c; return; } walk(c); } };
  walk(body);
  return hit;
}

const document = {
  documentElement: { dataset: { theme: 'light' }, setAttribute() {}, getAttribute() { return null; } },
  body,
  createElement: (tag) => new El(tag),
  createTextNode: (t) => { const n = new El('#text'); n._text = String(t); return n; },
  getElementById: (id) => findById(id),
  querySelectorAll: (sel) => body.querySelectorAll(sel),
  querySelector: (sel) => body.querySelectorAll(sel)[0] || null,
  addEventListener: () => {},
  write: (s) => violations.push(['document.write', String(s).slice(0, 120)]),
  writeln: (s) => violations.push(['document.writeln', String(s).slice(0, 120)])
};

const sandbox = {
  document,
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { search: spec.search || '', hash: spec.hash || '' } },
  navigator: {},
  setTimeout: (fn) => { if (typeof fn !== 'function') violations.push(['string-timer', String(fn)]); return 0; },
  clearTimeout: () => {},
  URLSearchParams,
  console
};
sandbox.location = sandbox.window.location;
if (spec.fetch_mode !== 'none') {
  sandbox.fetch = (src) => {
    fetched.push(String(src));
    if (spec.fetch_mode === 'reject') return Promise.reject(new Error('network'));
    if (spec.fetch_mode === 'http404') return Promise.resolve({ ok: false, status: 404, json: () => Promise.reject(new Error('404')) });
    if (spec.fetch_mode === 'badjson') return Promise.resolve({ ok: true, status: 200, json: () => Promise.reject(new SyntaxError('bad')) });
    return Promise.resolve({ ok: true, status: 200, json: () => Promise.resolve(JSON.parse(spec.links_text)) });
  };
}

const ctx = vm.createContext(sandbox);
vm.runInContext(code, ctx);

function snapshot() {
  const count = findById('claims-map-count');
  const empty = root.querySelector('[data-cmap-empty]');
  const dyn = root.querySelector('[data-cmap-dynamic]');
  const staticRows = root.querySelectorAll('[data-cmap-link]');
  const input = findById('claims-map-filter');
  const dynRows = dyn && !dyn.hidden ? dyn.children.filter(c => c.tagName === 'DETAILS').map(d => ({
    summary: (d.children.filter(c => c.tagName === 'SUMMARY')[0] || { textContent: '' }).textContent,
    detail: (d.children.filter(c => c.tagName === 'DIV')[0] || { textContent: '' }).textContent
  })) : [];
  return {
    count: count ? count.textContent : null,
    empty_hidden: empty ? empty.hidden : null,
    empty_text: empty ? empty.textContent : null,
    dyn_hidden: dyn ? dyn.hidden : null,
    dyn_count: dynRows.length,
    dyn_rows: dynRows,
    static_visible: staticRows.filter(r => !r.hidden).length,
    input_value: input ? input.value : null
  };
}

async function settle() {
  for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));
}

setImmediate(async () => {
  await settle();
  const out = [];
  for (const [verb, arg] of spec.actions || []) {
    await settle();
    if (verb === 'snapshot') { /* noop */ }
    else if (verb === 'type') {
      const i = findById('claims-map-filter');
      i.value = String(arg);
      i.fire('input');
      await settle();
    } else if (verb === 'tab') {
      const b = root.querySelectorAll('[data-cmap-tab="' + arg + '"]')[0];
      if (b) b.click();
      await settle();
    } else if (verb === 'more') {
      const dyn = root.querySelector('[data-cmap-dynamic]');
      const b = dyn ? dyn.children.filter(c => c.tagName === 'BUTTON')[0] : null;
      if (b) b.click();
    }
    out.push(snapshot());
  }
  const polluted = vm.runInContext('(function(){var o={};return ["polluted"].filter(function(k){return k in o;});})()', ctx);
  process.stdout.write(JSON.stringify({ results: out, violations, attrWrites, urlWrites, fetched, polluted }));
});
"""


def _run_app_js(
    tmp_path: Path,
    tree: dict[str, Any],
    links_text: str | None,
    actions: list[list[Any]],
    *,
    search: str = "",
    hash_str: str = "",
    fetch_mode: str = "ok",
) -> dict[str, Any]:
    node_bin = _find_node_binary()
    assert node_bin is not None
    runner_path = tmp_path / "app_runner.js"
    runner_path.write_text(_APP_NODE_RUNNER, encoding="utf-8")
    spec = {"tree": tree, "links_text": links_text, "actions": actions, "search": search, "hash": hash_str, "fetch_mode": fetch_mode}
    proc = subprocess.run(
        [str(node_bin), str(runner_path), str(REPO_ROOT / "web" / "assets" / "app.js")],
        input=json.dumps(spec),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_app_js_search_truncation_row_text_failure_modes_and_xss_in_node(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    # Build 260 links: includes undirected association, disagreement, 12-paper link, year 1992, and hostile text
    cm = _make_synthetic_claims_map(n_edges=3, n_single=257)
    cm["independence_rules"] = {"different_datasets": "rule datasets text", "different_paper_ids": "rule paper ids text"}
    cm["links"][10]["directed"] = False
    cm["links"][10]["predicate_family"] = "associated_with"
    cm["links"][10]["predicate_family_label"] = "associated with"
    cm["links"][10]["papers"][0]["year"] = 1992
    cm["links"][10]["directions_agree"] = False
    cm["links"][12]["papers"] = [
        {
            "paper_id": f"PMC88{k:05d}",
            "year": 2023,
            "dataset_ids": [],
            "claims": [{**cm["links"][12]["papers"][0]["claims"][0], "claim_id": f"PMC88{k:05d}.c01"}],
        }
        for k in range(12)
    ]
    cm["links"][12]["n_papers"] = 12
    cm["links"][12]["n_claims"] = 12
    cm["links"][256]["papers"][0]["paper_id"] = "PMC7777777"
    tail_tgt = next(n for n in cm["nodes"] if n["id"] == cm["links"][256]["target"])
    tail_tgt["label"] = 'ZZZ_Hostile<img src=x onerror=alert(1)>'

    html_str = web_build._render_claims_map_body(
        {"claims_map": cm, "observed_disease_edges": [], "excluded_entries": [], "counts": {"papers_in_export": 1}},
        links_src="links.json",
        graph_src="graph.json",
    )
    tree = _extract_claims_map_tree(html_str)
    full_payload = map_network.build_map_links_payload(
        cm,
        format_context=web_build._format_context_summary,
        format_variant=web_build._link_variant_note,
        ind_rules=cm["independence_rules"],
        sort_key_fn=web_build._map_link_sort_key,
    )
    full_json = json.dumps(full_payload)

    # 1. Core search, ?q=, #q= ignored, >10 pids, 200 row cap + Show more, tabs, direction/status labels, B3 row text
    res = _run_app_js(
        tmp_path,
        tree,
        full_json,
        [
            ["snapshot", None],       # 0: initial ?q=PMC7777777
            ["type", "pmc8800011"],   # 1: 12th paper via pids
            ["type", "1992"],         # 2: B3 year
            ["type", "rule paper ids text"],  # 3: B3 rule
            ["type", "single-paper"], # 4: B3 status
            ["type", "association"],  # 5: B3 undirected label
            ["type", "directions disagree"],  # 6: B3 disagreement
            ["type", ""],
            ["tab", "undirected"],    # 8: undirected tab
            ["tab", "edge"],          # 9: edge tab
            ["tab", "all"],
            ["type", "hubgene"],      # 11: broad query >200 rows -> capped at 200
            ["more", None],           # 12: Show more -> >200 rows
            ["type", "no_such_zzz"],  # 13: zero matches
        ],
        search="?q=" + quote('PMC7777777"><img src=x>'),
        hash_str="#q=HASH_IGNORED",
    )
    snaps = res["results"]
    assert res["violations"] == []
    assert res["polluted"] == []
    assert snaps[0]["input_value"] == 'PMC7777777"><img src=x>'
    assert "HASH_IGNORED" not in (snaps[0]["input_value"] or "")
    # ?q= triggered search -> 0 matches for hostile suffix, never reflected into count
    assert '"><img' not in (snaps[0]["count"] or "")
    assert snaps[1]["dyn_count"] == 1 and "PMC8800000" in snaps[1]["dyn_rows"][0]["detail"]
    assert snaps[2]["dyn_count"] >= 1
    assert snaps[3]["dyn_count"] >= 1
    assert snaps[4]["dyn_count"] == 200
    assert "200 of 257 matching links" in (snaps[4]["count"] or "")
    assert snaps[5]["dyn_count"] == 1
    assert snaps[6]["dyn_count"] == 1 and "x Directions disagree" in snaps[6]["dyn_rows"][0]["summary"]
    assert snaps[8]["dyn_count"] == 1
    assert snaps[9]["dyn_count"] == 3 and "+ Edge (" in snaps[9]["dyn_rows"][0]["summary"]
    assert snaps[11]["dyn_count"] == 200
    assert snaps[12]["dyn_count"] == 260
    assert "No matching links across all 260 indexed links." in (snaps[13]["empty_text"] or "")

    # Verify hostile ?q= alone triggers search for real tail paper ID
    q_hit = _run_app_js(tmp_path, tree, full_json, [["snapshot", None]], search="?q=PMC7777777")
    assert q_hit["results"][0]["dyn_count"] == 1
    assert "ZZZ_Hostile<img" in q_hit["results"][0]["dyn_rows"][0]["summary"]
    assert q_hit["violations"] == []

    # 2. B1: truncated links.json reports partial search and links Papers/sqlite on 0 match
    trunc_payload = map_network.build_map_links_payload(
        cm,
        format_context=web_build._format_context_summary,
        format_variant=web_build._link_variant_note,
        ind_rules=cm["independence_rules"],
        sort_key_fn=web_build._map_link_sort_key,
        max_links=230,
    )
    res_b1 = _run_app_js(
        tmp_path,
        tree,
        json.dumps(trunc_payload),
        [["type", "hubgene"], ["type", "pmc7777777"], ["type", ""]],
    )
    b1_s, b1_miss, b1_clear = res_b1["results"]
    assert "searched first 230 of 260 links" in (b1_s["count"] or "")
    assert "No matching links in the first 230 of 260 links." in (b1_miss["empty_text"] or "")
    assert "Browse all papers" in (b1_miss["empty_text"] or "")
    assert "a4b_map.sqlite" in (b1_miss["empty_text"] or "")
    assert "searches all" not in (b1_clear["count"] or "")
    assert "first 230 of 260 links" in (b1_clear["count"] or "")

    # 3. F1: failed fetch modes + bad payload shape name preview and never claim full search
    for mode, body in (("http404", None), ("reject", None), ("badjson", None), ("none", None), ("ok", '{"v":1,"links":"bad"}')):
        r_fail = _run_app_js(tmp_path, tree, body, [["type", "gene"], ["type", ""]], fetch_mode=mode)
        q_s, clr_s = r_fail["results"]
        assert "preview" in (q_s["count"] or "").lower(), mode
        assert "searches all" not in (clr_s["count"] or ""), mode

    # 4. Hostile __proto__ JSON payload causes zero prototype pollution or attribute/URL violations
    hostile_json = (
        '{"__proto__":{"polluted":1},"v":1,'
        '"meta":{"total_links":"<b>9</b>","indexed_links":{"__proto__":1},"truncated":"yes"},'
        '"links":[{"__proto__":{"polluted":1},"s":"<img src=x>","sk":"","t":"T","tk":"","p":"p","dir":true,'
        '"st":"claim","u":0,"da":true,"d":"javascript:alert(1)","np":1,"nc":1,"ctx":"c","var":"","rule":"r",'
        '"more_p":2,"papers":[{"id":"__proto__","y":"<b>2019</b>","ds":[],"more_ds":0,"c":[]}]}]}'
    )
    r_hostile = _run_app_js(tmp_path, tree, hostile_json, [["type", "t"]])
    assert r_hostile["violations"] == []
    assert r_hostile["polluted"] == []
    assert all(href in ("#map-download", "../papers/index.html") for _, href in r_hostile["urlWrites"])
    assert all(k in ("data-cmap-status", "data-cmap-undirected", "type", "aria-selected", "aria-pressed") for k, _ in r_hostile["attrWrites"])


def test_map_network_js_paper_dropdown_filters_ledger_and_respects_visibility(tmp_path: Path) -> None:
    node_bin = _find_node_binary()
    if node_bin is None:
        pytest.skip("Node.js binary not installed on this runner")

    js_path = REPO_ROOT / "web" / "assets" / "map_network.js"
    payload = {
        "v": 1,
        "meta": {"total_nodes": 3, "total_links": 2, "shown_nodes": 3, "shown_links": 2, "components": 1, "multi_paper_nodes": 1, "edges_2plus": 0, "truncated": False},
        "nodes": [
            [0, "AlphaNode", "disease", "MONDO:0001", 1, 2, 2, 2, 0, 0.0, 0.0],
            [1, "BetaGene", "gene", "ENSG0001", 1, 1, 1, 1, 0, 30.0, 0.0],
            [2, "GammaGene", "gene", "ENSG0002", 1, 1, 1, 1, 0, -30.0, 0.0],
        ],
        "links": [
            [0, 1, 0, 1, 0, 1, 1, 1, "regulates", "papers", ["PMC1111111"]],
            [0, 2, 0, 1, 0, 1, 1, 1, "regulates", "papers", ["PMC2222222"]],
        ],
        "papers": [
            ["PMC1111111", [1]],
            ["PMC2222222", [2]],
        ],
    }
    harness = r"""
const fs = require('fs');
const vm = require('vm');
const jsPath = process.argv[2];
const payloadJson = process.argv[3];
const code = fs.readFileSync(jsPath, 'utf8');
const attrWrites = [];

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
  get textContent() { return this.children.length === 0 ? this._text : this.children.map(c => c.textContent || '').join(''); }
  set textContent(v) { this.children = []; this._text = String(v == null ? '' : v); }
  appendChild(ch) { this.children.push(ch); return ch; }
  removeChild(ch) { const i = this.children.indexOf(ch); if (i >= 0) this.children.splice(i, 1); }
  setAttribute(k, v) { attrWrites.push([k, String(v)]); this.attrs[k] = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; }
  addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); }
  click() { (this.listeners.click || []).forEach(fn => fn({ target: this })); }
  focus() {}
  scrollIntoView() {}
  getContext() { return { save(){}, restore(){}, setTransform(){}, fillRect(){}, beginPath(){}, moveTo(){}, lineTo(){}, stroke(){}, arc(){}, fill(){}, closePath(){}, strokeText(){}, fillText(){}, setLineDash(){}, measureText(s){ return { width: String(s).length * 6 }; } }; }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  querySelectorAll(sel) {
    const m = sel.match(/^\[([^=\]]+)(?:="([^"]*)")?\]$/);
    const out = [];
    const walk = (n) => {
      for (const ch of n.children) {
        if (m) {
          const v = ch.getAttribute(m[1]);
          if (m[2] !== undefined ? v === m[2] : v !== null) out.push(ch);
        } else if (sel === 'button.map-search-item' && ch.tagName === 'BUTTON' && ch.className === 'map-search-item') {
          out.push(ch);
        }
        walk(ch);
      }
    };
    walk(this);
    return out;
  }
}

const stage = new El('div');
stage.setAttribute('data-map-network', '');
stage.setAttribute('data-graph-src', 'graph.json');
const staticFallback = new El('div'); staticFallback.setAttribute('data-map-static-fallback', '');
const statusEl = new El('div'); statusEl.setAttribute('data-map-status', '');
const searchInput = new El('input'); searchInput.setAttribute('data-map-search', '');
const searchResults = new El('div'); searchResults.setAttribute('data-map-search-results', '');
const canvas = new El('canvas'); canvas.setAttribute('data-map-canvas', '');
const tooltip = new El('div'); tooltip.setAttribute('data-map-tooltip', '');
const inspector = new El('aside'); inspector.setAttribute('data-map-inspector', '');
const kindGene = new El('button'); kindGene.setAttribute('data-map-kind-toggle', 'gene');
[staticFallback, statusEl, searchInput, searchResults, canvas, tooltip, inspector, kindGene].forEach(c => stage.appendChild(c));
attrWrites.length = 0;

const ledgerInput = new El('input');
const document = {
  documentElement: { dataset: { theme: 'light' } },
  createElement: (tag) => new El(tag),
  getElementById: (id) => id === 'claims-map-filter' ? ledgerInput : null,
  querySelectorAll: (sel) => sel === '[data-map-network]' ? [stage] : [],
  addEventListener: () => {}
};
const sandbox = {
  window: { matchMedia: () => ({ matches: false }), addEventListener: () => {}, location: { hash: '' } },
  document,
  navigator: {},
  fetch: () => Promise.resolve({ ok: true, json: () => Promise.resolve(JSON.parse(payloadJson)) }),
  Event: function(name) { this.type = name; },
  setTimeout: () => {},
  Math, Number, String, Array, Object, Promise, Date
};
vm.runInNewContext(code, sandbox);
setImmediate(() => {
  searchInput.value = 'PMC2222222';
  (searchInput.listeners.input || []).forEach(fn => fn());
  const visibleItems = searchResults.querySelectorAll('button.map-search-item').length;
  searchResults.querySelector('button.map-search-item').click();
  const pickedInspector = inspector.textContent;
  const pickedLedger = ledgerInput.value;

  // Hide genes -> paper referencing only a gene node must not be offered
  kindGene.click();
  searchInput.value = 'PMC2222222';
  (searchInput.listeners.input || []).forEach(fn => fn());
  const hiddenGeneItems = searchResults.querySelectorAll('button.map-search-item').length;

  process.stdout.write(JSON.stringify({ visibleItems, pickedInspector, pickedLedger, hiddenGeneItems, attrWrites }));
});
"""
    net_runner = tmp_path / "net_runner.js"
    net_runner.write_text(harness, encoding="utf-8")
    proc = subprocess.run(
        [str(node_bin), str(net_runner), str(js_path), json.dumps(payload)],
        capture_output=True,
        text=True,
        check=True,
    )
    res = json.loads(proc.stdout)
    assert res["visibleItems"] == 1
    assert "GammaGene" in res["pickedInspector"]
    assert res["pickedLedger"] == "PMC2222222"
    assert res["hiddenGeneItems"] == 0
    assert not any(k.lower().startswith("on") for k, _ in res["attrWrites"])
